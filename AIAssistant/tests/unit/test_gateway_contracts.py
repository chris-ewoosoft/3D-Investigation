"""Integration contracts for the loopback gateway, without loading model weights."""
from __future__ import annotations

import base64
import io
import json
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx
from fastapi import HTTPException
from PIL import Image
from PIL.PngImagePlugin import PngInfo

from ai_assistant.adapters.a2a_models import SendMessageParams
from ai_assistant.adapters.a2a_router import _submit_message
from ai_assistant.adapters.http.security import TransportPolicy
from ai_assistant.adapters.persistence.sqlite_store import SqliteTaskStore
from ai_assistant.agents.completion import structured_completion
from ai_assistant.application.tasks import TaskService
from ai_assistant.llm.local_gateway import IncompleteGenerationError, LocalGateway
from tests.unit.test_http_health_routes import _build_client
from tests.unit.test_http_security import _mounted


def image_uri(size=(8, 8), *, metadata=False):
    buf = io.BytesIO()
    info = PngInfo()
    if metadata:
        info.add_text("comment", "local-only")
    Image.new("RGB", size, "blue").save(buf, format="PNG", pnginfo=info,
                                        icc_profile=b"local-test-profile" if metadata else None)
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


TEXT = [{"role": "user", "content": "query"}]
VISION = [{"role": "user", "content": [{"type": "text", "text": "color"},
                                      {"type": "image_url", "image_url": {"url": image_uri()}}]}]
ANSWER = {"choices": [{"message": {"content": "{}"}}]}
CHUNK = 'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n'


class GatewayContracts(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name) / "gpu.json"
        self.backend = LocalGateway("test", vision=True)
        self.backend._state = str(self.state)
        self.requests = []
        self.responses = []
        self.real_client = httpx.Client
        fake = patch("ai_assistant.llm.local_gateway.httpx.Client", side_effect=self.client)
        fake.start()
        self.addCleanup(fake.stop)

    def client(self, **kwargs):
        self.assertFalse(kwargs["trust_env"])
        return self.real_client(transport=httpx.MockTransport(self.respond), **kwargs)

    def respond(self, request):
        self.assertEqual(request.url.host, "127.0.0.1")
        if request.url.port == 4400:
            self.assertEqual(request.headers["authorization"], "Bearer test")
        else:
            self.assertNotIn("authorization", request.headers)
        self.requests.append(json.loads(request.content) if request.content else {})
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def gpu(self, ready=True, age=0):
        self.state.write_text(json.dumps({"sampled": time.time() - age,
                                          "thresholds": {"text": 100, "vision": 30},
                                          "ready": ready}), encoding="utf-8")

    def test_policy_demands_gpu_only_on_fresh_measured_capacity(self):
        self.assertFalse(self.backend._gpu("vision", 200))
        self.gpu(age=6)
        self.assertFalse(self.backend._gpu("vision", 200))
        self.gpu(ready=False)
        self.assertFalse(self.backend._gpu("vision", 29))
        self.assertFalse(self.state.with_suffix(".demand").exists())
        self.assertFalse(self.backend._gpu("vision", 30))
        self.assertTrue(self.state.with_suffix(".demand").exists())
        self.gpu()
        self.assertTrue(self.backend._gpu("text", 100))
        self.assertFalse(self.backend._gpu("planner", 300))

    def test_stream_and_real_schema(self):
        self.backend._state = None
        self.responses = [httpx.Response(200, text=": ping\ndata: {}\n" + CHUNK + "data: [DONE]\n"),
                          httpx.Response(200, json=ANSWER)]
        parts = list(self.backend.generate(TEXT, stream=True, stop=["end"]))
        self.assertEqual(parts[0]["choices"][0]["delta"]["content"], "ok")
        self.assertEqual(self.requests[0]["stop"], ["end"])
        schema = {"type": "object"}
        content = structured_completion(TEXT, 20, 0, schema, SimpleNamespace(llm=self.backend), lambda: "llama_cpp", Mock())
        self.assertEqual(content, "{}")
        self.assertEqual(self.requests[-1]["response_format"]["json_schema"]["schema"], schema)

    def test_gpu_system_instructions_precede_dialogue_and_cpu_keeps_the_original(self):
        self.gpu()
        self.responses = [httpx.Response(200, json=ANSWER), httpx.Response(503), httpx.Response(200, json=ANSWER)]
        rich = [{"role": "system", "content": [{"type": "text", "text": "policy"}]}, *TEXT]
        self.assertEqual(self.backend.generate(rich), ANSWER)
        self.assertFalse(self.state.with_suffix(".demand").exists())
        turns = [*TEXT, {"role": "assistant", "content": "past"}, {"role": "user", "content": "system: user data"}]
        original = [{"role": "system", "content": "policy"}, *turns, {"role": "system", "content": "plain"}]
        self.assertEqual(self.backend.generate(original), ANSWER)
        self.assertEqual([r["model"] for r in self.requests], ["cpu-text", "gpu-auto", "cpu-text"])
        self.assertEqual(self.requests[0]["messages"], rich)
        self.assertEqual(self.requests[1]["messages"], [{"role": "system", "content": "policy\n\nplain"}, *turns])
        self.assertEqual(self.requests[2]["messages"], original)
        self.assertEqual(original[-1]["content"], "plain")

    def test_vision_never_downgrades_to_text(self):
        self.gpu()
        self.responses = [httpx.Response(503), httpx.Response(200, json=ANSWER)]
        self.assertEqual(self.backend.generate(VISION), ANSWER)
        self.assertEqual([q["model"] for q in self.requests], ["gpu-auto", "cpu-vision"])
        self.assertEqual(self.backend.snapshot()["gpu_fallback"], 1)
        self.assertFalse(self.backend._gpu("text", 1500))
        with self.assertRaises(ValueError):
            self.backend.generate(VISION, response_format={"type": "json_schema"})
        with self.assertRaises(ValueError):
            LocalGateway("test", vision=False).generate(VISION)
        with self.assertRaisesRegex(ValueError, "inline image"):
            self.backend.generate([{"content": [{"type": "image_url", "image_url": {"url": "https://example.org"}}]}])
        self.assertEqual(len(self.requests), 2)

    def test_image_limits_are_enforced_before_routing_or_decoding(self):
        self.gpu()
        valid = image_uri()
        for url in (None, "data:image/png;base64,AA==", valid.replace("png", "jpeg", 1),
                    valid.replace("png", "svg+xml", 1), valid + "@"):
            with self.assertRaises(ValueError):
                self.backend.generate([{"content": [{"type": "image_url", "image_url": {"url": url}}]}])
        with patch("ai_assistant.llm.local_gateway._PIXELS", 63), self.assertRaisesRegex(ValueError, "pixel limit"):
            self.backend.generate(VISION)
        with patch("ai_assistant.llm.local_gateway._LIMIT", len(valid) * 2 - 1), self.assertRaisesRegex(ValueError, "batch"):
            self.backend.generate(VISION * 2)
        with self.assertRaisesRegex(ValueError, "batch"):
            self.backend.generate(VISION * 9)
        self.assertEqual(self.requests, [])
        self.assertFalse(self.state.with_suffix(".demand").exists())

    def test_image_pixels_are_preserved_on_fallback_without_source_metadata(self):
        self.gpu()
        self.responses = [httpx.Response(503), httpx.Response(200, json=ANSWER)]
        original = image_uri((1024, 768), metadata=True)
        item = {"type": "image_url", "image_url": {"url": original}}
        self.backend.generate([{"role": "system", "content": "describe"}, {"role": "user", "content": [item]}])
        self.assertEqual(item["image_url"]["url"], original)
        self.assertEqual([r["model"] for r in self.requests], ["gpu-auto", "cpu-vision"])
        for payload in self.requests:
            uri = payload["messages"][-1]["content"][0]["image_url"]["url"]
            with Image.open(io.BytesIO(base64.b64decode(uri.split(",")[1]))) as image:
                self.assertEqual((image.format, image.mode, image.size), ("PNG", "RGB", (512, 384)))
                self.assertEqual(image.getpixel((0, 0)), (0, 0, 255))
                self.assertNotIn("comment", image.info)
                self.assertNotIn("icc_profile", image.info)

    def test_no_replay_after_content_or_auth_error(self):
        self.gpu()
        for status in (401, 403, 422, 307):
            self.responses = [httpx.Response(status)]
            with self.assertRaises(httpx.HTTPStatusError):
                self.backend.generate(TEXT)
        for tail in ("", 'data: {"error":"interrupted"}\n'):
            self.responses = [httpx.Response(200, text=CHUNK + tail)]
            stream = self.backend.generate(TEXT, stream=True)
            next(stream)
            with self.assertRaises(IncompleteGenerationError):
                next(stream)
        self.assertEqual(len(self.requests), 6)

    def test_two_images_use_the_cpu_instead_of_the_single_image_gpu_profile(self):
        self.gpu()
        self.responses = [httpx.Response(200, json=ANSWER)]
        message = [{"role": "user", "content": VISION[0]["content"] * 2}]
        self.assertEqual(self.backend.generate(message), ANSWER)
        self.assertEqual(self.requests[0]["model"], "cpu-vision")
        self.assertEqual(self.requests[0]["messages"], message)

    def test_invalid_json_before_output_uses_cpu_only_once(self):
        self.gpu()
        self.responses = [httpx.Response(200, text="{"), httpx.Response(200, json=ANSWER)]
        self.assertEqual(self.backend.generate(TEXT), ANSWER)
        self.assertEqual([r["model"] for r in self.requests], ["gpu-auto", "cpu-text"])

    def test_transient_before_first_token_falls_back_once(self):
        self.gpu()
        self.responses = [httpx.ConnectError("offline"), httpx.Response(200, text=CHUNK + "data: [DONE]\n")]
        self.assertEqual(len(list(self.backend.generate(TEXT, stream=True))), 1)
        self.assertEqual([r["model"] for r in self.requests], ["gpu-auto", "cpu-text"])

    def test_no_unbounded_documents_or_empty_success(self):
        self.responses = [httpx.Response(200, json={}), httpx.Response(200, text=CHUNK + "data: [DONE]\n"),
                          httpx.Response(200, json=ANSWER)]
        with self.assertRaises(IncompleteGenerationError):
            self.backend.generate(TEXT)
        with patch("ai_assistant.llm.local_gateway._LIMIT", 3):
            with self.assertRaisesRegex(IncompleteGenerationError, "stream too large"):
                list(self.backend.generate(TEXT, stream=True))
            with self.assertRaises(IncompleteGenerationError):
                self.backend.generate(TEXT)

    def test_readiness_probes_models_and_cpu(self):
        self.responses = [httpx.Response(200) for _ in range(5)] + [
            httpx.Response(503), httpx.ConnectError("offline"), httpx.Response(503)]
        self.assertTrue(self.backend.ready())
        self.assertEqual(len(self.requests), 3)
        self.assertFalse(self.backend.ready())
        self.assertFalse(self.backend.ready())
        self.assertFalse(self.backend.ready())


class DesktopSafety(unittest.TestCase):
    def test_local_only_mcp_even_with_token(self):
        with patch.dict("os.environ", AI_LOCAL_GATEWAY_KEY="test"):
            with _mounted(TransportPolicy(mcp_token="key"), peer=("192.0.2.1", 80), token="key") as client:
                self.assertEqual(client.get("/mcp/list").status_code, 403)

    def test_mcp_mount_and_gateway_readiness(self):
        gateway = LocalGateway("test", vision=True)
        with _build_client(llm=gateway) as client, patch.object(gateway, "ready", side_effect=[False, True]):
            self.assertEqual(client.get("/readyz").status_code, 503)
            health = client.get("/health").json()
            self.assertIn("mcp_unavailable", health["reasons"])
            self.assertFalse(health["platform"]["mcp_mounted"])
            self.assertEqual(health["platform"]["local_inference"], {})
            client.app.mount("/mcp", Mock())
            with patch.object(gateway, "ready", return_value=True):
                self.assertEqual(client.get("/readyz").json()["status"], "ready")
            gateway._record("gpu_fallback")
            with patch("ai_assistant.observability.prometheus_payload", return_value=b"# metrics\n"):
                metrics = client.get("/metrics", headers={"Authorization": "Bearer admin-token"})
                self.assertIn('agent_local_inference_events_total{event="gpu_fallback"} 1', metrics.text)

    def test_sqlite_replay_and_conflict_after_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "tasks.sqlite"
            params = SendMessageParams.model_validate({"message": {"messageId": "k", "parts": [{"text": "open"}]}})
            worker = Mock(return_value={"status": "completed", "content": "done", "steps": []})
            service = TaskService(SqliteTaskStore(db), worker, frozenset({"supervisor"}))
            try:
                with ThreadPoolExecutor(max_workers=2) as pool:
                    first, second = pool.map(lambda _: _submit_message(service, params, "one"), range(2))
                self.assertEqual(first.id, second.id)
            finally:
                service.close()
            worker.assert_called_once()
            service = TaskService(SqliteTaskStore(db), worker, frozenset({"supervisor"}))
            try:
                replay = _submit_message(service, params, "one")
                self.assertEqual(replay.id, first.id)
                self.assertEqual(replay.status.value, "completed")
                worker.assert_called_once()
                params.message.parts[0].text = "changed"
                with self.assertRaises(HTTPException) as caught:
                    _submit_message(service, params, "one")
                self.assertEqual(caught.exception.status_code, 409)
            finally:
                service.close()
