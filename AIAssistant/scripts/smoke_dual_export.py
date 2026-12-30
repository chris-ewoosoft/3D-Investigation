"""Exercise the real Collector against two synthetic OTLP sinks (Docker Desktop)."""

from __future__ import annotations

import gzip
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.request import Request, urlopen

import yaml
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

from ai_assistant.bootstrap.score_relay import Batch, Generation, Span
from ai_assistant.observability.generation import first_token, model_usage
from ai_assistant.observability.tracing import (
    attach_inbound_traceparent,
    current_traceparent,
    http_server_span,
    shutdown_observability,
)
from ai_assistant.observability.tracing import span as agent_span

ROOT = Path(__file__).resolve().parents[1]
CFG = ROOT / "observability/otel-collector"
LF = "/api/public/otel/v1/traces"
LS = "/otel/v1/traces"


def docker(*args: str) -> str:
    executable = shutil.which("docker")
    if executable is None:
        message = "Docker Desktop is required"
        raise RuntimeError(message)
    # Fixed test commands and local Docker output, no shell.
    return subprocess.check_output([executable, *args], text=True, timeout=40).strip()  # noqa: S603


def fixture() -> bytes:
    request = ExportTraceServiceRequest()
    group = request.resource_spans.add()
    for key, value in (
        ("service.name", "ai-assistant"),
        ("deployment.environment", "production"),
        ("secret", "CANARY"),
    ):
        group.resource.attributes.add(key=key).value.string_value = value
    group.schema_url = "CANARY"
    scope = group.scope_spans.add()
    scope.schema_url = "CANARY"
    scope.scope.name = "3d-reconstruction.agent"
    scope.scope.version = "CANARY"
    scope.scope.attributes.add(key="secret").value.string_value = "CANARY"
    now = time.time_ns()
    for i, name in enumerate(
        ("agent.session", "agent.llm.completion", "agent.tool.CANARY", "agent.CANARY", "agent.respond"), 1
    ):
        span = scope.spans.add(
            name=name,
            trace_id=b"T" * 16,
            span_id=bytes([i]) * 8,
            start_time_unix_nano=now,
            end_time_unix_nano=now + 5000,
            trace_state="key=CANARY",
        )
        span.parent_span_id = b"H" * 8 if i == 1 else bytes([1]) * 8
        if i == 5:
            span.links.add().attributes.add(key="secret").value.string_value = "CANARY"
        span.attributes.add(key="prompt").value.string_value = "CANARY"
        if i == 1:
            span.attributes.add(key="tool_name").value.string_value = "CANARY"
        if i == 2:
            span.attributes.add(key="agent.ai.prompt").value.string_value = "answers"
        if i == 3:
            span.attributes.add(key="tool_name").value.string_value = "application_action:viewer.load_2d"
        span.events.add(name="CANARY")
        span.status.code = 2
        span.status.message = "CANARY"
    for field in ("service", "environment", "scope"):
        other = request.resource_spans.add()
        other.CopyFrom(group)
        if field == "scope":
            other.scope_spans[0].scope.name = "CANARY"
        else:
            other.resource.attributes[int(field == "environment")].value.string_value = "CANARY"
    return request.SerializeToString()


class DualExport(unittest.TestCase):
    def test_export(self) -> None:
        received: dict[str, list[tuple[dict[str, str], bytes]]] = {LF: [], LS: []}

        scores: dict[str, list[bytes]] = {"/langfuse/v1/traces": [], "/langsmith/v1/traces": [],
                                         "/generation/v1/traces": []}

        class Sink(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers["Content-Length"]))
                if self.headers.get("Content-Encoding") == "gzip":
                    body = gzip.decompress(body)
                if self.path in scores:
                    scores[self.path].append(body)
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(b"{}")
                    return
                received[self.path].append((dict(self.headers.items()), body))
                retry = self.path == LF and len(received[LF]) == 1
                self.send_response(503 if retry else 200)
                self.send_header("Content-Type", "application/x-protobuf")
                self.end_headers()

        server = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), Sink))
        with tempfile.TemporaryDirectory() as tmp:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.addCleanup(server.shutdown)
            config = yaml.safe_load((CFG / "dual.yaml").read_text())
            for provider, path in (("langfuse", LF), ("langsmith", LS)):
                exporter = config["exporters"]["otlphttp/" + provider]
                self.assertTrue(exporter["endpoint"].startswith("https://"))
                self.assertEqual("/" + exporter["endpoint"].split("/", 3)[3] + "/v1/traces", path)
                exporter["endpoint"] = f"http://host.docker.internal:{server.server_port}" + path.removesuffix(
                    "/v1/traces"
                )
            score_config = yaml.safe_load((CFG / "scores.yaml").read_text())
            for exporter in score_config["exporters"].values():
                exporter["endpoint"] = exporter["endpoint"].replace(
                    "score-relay:8091", f"host.docker.internal:{server.server_port}"
                )
            for section in ("processors", "exporters"):
                config[section].update(score_config[section])
            config["service"]["pipelines"].update(score_config["service"]["pipelines"])
            test_config = Path(tmp) / "dual.yaml"
            test_config.write_text(yaml.safe_dump(config))
            image = yaml.safe_load((ROOT / "compose.observability.yaml").read_text())["services"]["otel-collector"][
                "image"
            ]
            container = docker(
                "run",
                "-d",
                "-e", "AGENT_CLOUD_TRACE_CONTENT=1",
                "--rm",
                "-p",
                "127.0.0.1::4318",
                "-v",
                f"{CFG}/config.yaml:/base.yaml:ro",
                "-v",
                f"{test_config}:/dual.yaml:ro",
                "-v",
                f"{CFG}/langfuse.example.yaml:/run/secrets/langfuse:ro",
                "-v",
                f"{CFG}/langsmith.example.yaml:/run/secrets/langsmith:ro",
                image,
                "--config=/base.yaml",
                "--config=/dual.yaml",
            )
            self.addCleanup(docker, "rm", "-f", container)
            port = docker("port", container, "4318/tcp")
            time.sleep(1)
            try:
                req = Request(f"http://{port}/v1/traces", fixture(), {"Content-Type": "application/x-protobuf"})
                with urlopen(req, timeout=5) as response:  # noqa: S310 - fixed HTTP loopback URL
                    self.assertEqual(response.status, 200)
                for _ in range(100):
                    if len(received[LF]) >= 2 and received[LS]:
                        break
                    time.sleep(0.1)
                self.assertEqual([len(received[LF]), len(received[LS])], [2, 1])
            except Exception:
                print(docker("logs", container))
                raise
            self._verify_fixture(received)

            # Exercise the application's actual SDK resource, scope and shutdown flush.
            env = {
                "AGENT_MODEL_PRICES_USD": '{"demo":[1,2]}',
                "AGENT_OBSERVABILITY": "1",
                "AGENT_OTLP_ENDPOINT": f"http://{port}/v1/traces",
                "AGENT_TRACE_PAYLOADS": "0",
                "AGENT_CLOUD_TRACE_CONTENT": "1",
                "OTEL_RESOURCE_ATTRIBUTES": "deployment.environment=production",
                "OTEL_SERVICE_NAME": "ai-assistant",
                "LANGSMITH_TRACING": "false",
            }
            with patch.dict(os.environ, env, clear=True):
                try:
                    with http_server_span("POST") as finish:
                        with agent_span("agent.session", trace_inputs={"task": "Build", "session_id": "CANARY"}) as root_run:
                            parked_parent = current_traceparent()
                            root_run["outputs"] = {
                                "answer": "Done", "topic": "rag_search", "total_plan_steps": 2,
                                "completed_plan_steps": 1, "tool_call_count": 1, "tool_result_count": 1,
                                "inline_answers": 0, "memory_recalled": True,
                            }
                            for name in ("route", "build_plan", "schedule", "execute", "await_ack", "respond"):
                                with agent_span(
                                    f"agent.{name}", trace_inputs={"user_request": "Build", "params": "CANARY"},
                                ) as node:
                                    if name == "build_plan":
                                        node["outputs"] = {"plan": ["Load", "View"], "state_update": "CANARY"}
                            with agent_span(
                                "agent.tool.application_action:viewer.load_2d",
                                run_type="tool",
                                trace_inputs={"tool": "application_action:viewer.load_2d"},
                                trace_metadata={"tool_name": "application_action:viewer.load_2d"},
                                tool_name="application_action:viewer.load_2d",
                            ) as tool_run:
                                tool_run["outputs"] = {"success": True}
                            with agent_span(
                                "agent.llm.response_stream", run_type="llm", trace_inputs={}, prompt_name="response"
                            ) as run:
                                model_usage("demo", False, 100, 50, False)
                                first_token(0.125)
                                run["outputs"] = {"answer_chars": 4, "error": "CANARY"}
                        finish("/CANARY", 200)
                    with attach_inbound_traceparent(parked_parent):
                        with agent_span("agent.resume", trace_inputs={
                            "tool_results": [{"tool": "application_action", "success": True, "result": {"raw": "CANARY"}}]
                        }) as resumed:
                            resumed["outputs"] = {"status": "completed"}
                finally:
                    shutdown_observability()
            self._verify_application_spans(received, scores)

    def _verify_fixture(self, received: dict[str, list[tuple[dict[str, str], bytes]]]) -> None:
        for path, requests in received.items():
            for headers, body in requests:
                self.assertEqual("Authorization" in headers, path == LF)
                self.assertEqual("X-Api-Key" in headers, path == LS)
                self.assertNotIn(b"CANARY", body)
                self.assertEqual(len(ExportTraceServiceRequest.FromString(body).resource_spans), 1)
                if path == LF:
                    self.assertEqual(headers["X-Langfuse-Ingestion-Version"], "4")
                    self.assertEqual(headers["Langfuse-Project-Id"], "replace-me")
                else:
                    self.assertEqual(headers["Langsmith-Agent-Environment"], "production")
                    self.assertEqual(headers["Langsmith-Agent-Id"], "replace-me")
                spans = ExportTraceServiceRequest.FromString(body).resource_spans[0].scope_spans[0].spans
                self.assertEqual([s.name for s in spans], ["agent.session", "agent.llm.completion", "agent.tool"])
                for span, kind, observation in zip(
                    spans, ["CHAIN", "LLM", "TOOL"], ["agent", "generation", "tool"], strict=True
                ):
                    self.assertEqual(span.trace_id, b"T" * 16)
                    self.assertEqual(span.status.code, 2)
                    attrs = {a.key: a.value.string_value for a in span.attributes}
                    self.assertEqual(attrs["langsmith.span.kind"], kind)
                    self.assertEqual(attrs["langfuse.observation.type"], observation)
                    if span.name == "agent.llm.completion":
                        self.assertEqual(attrs["langsmith.metadata.prompt_name"], "answers")
                        self.assertEqual(attrs["langfuse.observation.prompt.name"], "answers")
                    if span.name == "agent.tool":
                        expected = "application_action:viewer.load_2d"
                        self.assertEqual(attrs["langsmith.metadata.tool_name"], expected)
                        self.assertEqual(attrs["langfuse.observation.metadata.tool_name"], expected)
                    else:
                        self.assertNotIn("langsmith.metadata.tool_name", attrs)
                        self.assertNotIn("langfuse.observation.metadata.tool_name", attrs)
                self.assertFalse(any(spans[0].parent_span_id))
                self.assertEqual(spans[1].parent_span_id, spans[0].span_id)

    def _verify_application_spans(self, received, scores):
        for _ in range(100):
            if len(received[LF]) >= 3 and len(received[LS]) >= 2 and all(scores.values()):
                break
            time.sleep(0.1)
        self.assertEqual([len(received[LF]), len(received[LS])], [3, 2])
        ids = set()
        for requests in received.values():
            body = requests[-1][1]
            self.assertNotIn(b"CANARY", body)
            spans = ExportTraceServiceRequest.FromString(body).resource_spans[0].scope_spans[0].spans
            by_name = {s.name: s for s in spans}
            self.assertEqual(set(by_name), {
                "agent.session", "agent.tool", "agent.llm.response_stream", "agent.resume",
                "agent.route", "agent.build_plan", "agent.schedule", "agent.execute", "agent.await_ack", "agent.respond",
            })
            attrs = {a.key: a.value.string_value for a in by_name["agent.build_plan"].attributes}
            self.assertEqual(json.loads(attrs["input.value"])["user_request"], "Build")
            self.assertEqual(json.loads(attrs["output.value"])["plan"], ["Load", "View"])
            root = by_name["agent.session"]
            self.assertFalse(any(root.parent_span_id))
            self.assertEqual(by_name["agent.llm.response_stream"].parent_span_id, root.span_id)
            self.assertEqual(by_name["agent.resume"].parent_span_id, root.span_id)
            self.assertEqual(by_name["agent.resume"].trace_id, root.trace_id)
            ack = {a.key: a.value.string_value for a in by_name["agent.resume"].attributes}
            self.assertTrue(json.loads(ack["input.value"])["tool_results"][0]["success"])
            generation = {a.key: a.value for a in by_name["agent.llm.response_stream"].attributes}
            session = {a.key: a.value for a in root.attributes}
            tool_attrs = {a.key: a.value for a in by_name["agent.tool"].attributes}
            self.assertEqual(tool_attrs["langsmith.metadata.tool_name"].string_value, "application_action:viewer.load_2d")
            self.assertEqual(
                tool_attrs["langfuse.observation.metadata.tool_name"].string_value,
                "application_action:viewer.load_2d",
            )
            self.assertEqual(
                json.loads(tool_attrs["input.value"].string_value)["tool"],
                "application_action:viewer.load_2d",
            )
            self.assertEqual(generation["gen_ai.request.model"].string_value, "demo")
            self.assertEqual(generation["gen_ai.system"].string_value, "llama_cpp")
            self.assertEqual(generation["gen_ai.usage.input_tokens"].int_value, 100)
            self.assertEqual(generation["gen_ai.usage.output_tokens"].int_value, 50)
            self.assertEqual(generation["langfuse.observation.prompt.name"].string_value, "response")
            self.assertIn("langfuse.observation.completion_start_time", generation)
            self.assertEqual(generation["langsmith.metadata.ttft_ms"].double_value, 125)
            cost = json.loads(generation["langfuse.observation.cost_details"].string_value)
            self.assertAlmostEqual(cost["total"], 0.0002)
            self.assertEqual(session["langsmith.metadata.topic"].string_value, "rag_search")
            self.assertEqual(session["langsmith.metadata.plan_completion"].double_value, 0.5)
            self.assertIn("production", session["langsmith.span.tags"].string_value)
            self.assertEqual(len(session["langfuse.trace.tags"].array_value.values), 2)
            ids.add(root.trace_id)
        self.assertEqual(len(ids), 1)
        generation_batches = scores.pop("/generation/v1/traces")
        self.assertEqual(len(generation_batches), 1)
        generation_batch = Batch[Generation].model_validate_json(generation_batches[0])
        self.assertEqual(generation_batch.resource_spans[0].scope_spans[0].spans[0].name, "agent.llm.response_stream")
        self.assertNotIn(b"synthetic", generation_batches[0])
        self.assertNotIn(b"CANARY", generation_batches[0])
        for batches in scores.values():
            self.assertEqual(len(batches), 1)
            self.assertNotIn(b"CANARY", batches[0])
            self.assertNotIn(b"agent.cloud", batches[0])
            self.assertNotIn(b"Build", batches[0])
            batch = Batch[Span].model_validate_json(batches[0])
            item = batch.resource_spans[0].scope_spans[0].spans[0]
            self.assertIn(bytes.fromhex(item.trace_id), ids)
            self.assertEqual(item.attributes[0].value.double_value, 0.5)


if __name__ == "__main__":
    unittest.main()
