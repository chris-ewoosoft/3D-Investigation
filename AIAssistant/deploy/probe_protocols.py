"""Exercise the real local ASGI composition in an isolated application data directory."""
from __future__ import annotations

import io
import json
import logging
import os
import secrets
import tempfile
import time
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient


def require(condition: bool, step: str) -> None:
    if not condition:
        raise RuntimeError(step)
    print(f"PASS {step}", flush=True)


def check_tools(client: TestClient) -> None:
    headers = {"Authorization": "Bearer " + os.environ["AI_MCP_TOKEN"],
               "Accept": "application/json, text/event-stream"}
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
    denied = client.post("/mcp/", json=body)
    require(denied.status_code == 401, "MCP rejects anonymous requests")
    init = client.post("/mcp/", headers=headers, json={
        "jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {
            "protocolVersion": "2025-11-25", "capabilities": {},
            "clientInfo": {"name": "desktop-smoke", "version": "1.0"},
        },
    })
    require("serverInfo" in init.raise_for_status().json()["result"], "MCP initialization")
    client.post("/mcp/", headers=headers, json={"jsonrpc": "2.0", "method": "notifications/initialized"}).raise_for_status()
    tools = client.post("/mcp/", json=body, headers=headers).raise_for_status().json()["result"]["tools"]
    require(any(item["name"] == "get_project_status" for item in tools), "MCP tool discovery")
    body.update(id=2, method="tools/call", params={"name": "get_project_status", "arguments": {}})
    result = client.post("/mcp/", headers=headers, json=body).raise_for_status().json()["result"]
    require(not result.get("isError") and json.loads(result["content"][0]["text"]).get("success") is True,
            "MCP read-only project status")
    body.update(id=3, params={"name": "rag_search", "arguments": {"query": "calibration beacon code"}})
    result = client.post("/mcp/", headers=headers, json=body).raise_for_status().json()["result"]
    require(not result.get("isError") and "AMBER-274" in result["content"][0]["text"], "MCP local RAG evidence")


def check_agents(client: TestClient) -> None:
    headers = {"Authorization": "Bearer " + os.environ["AI_A2A_TOKEN"], "A2A-Version": "0.3"}
    card = client.get("/.well-known/agent.json", headers=headers).raise_for_status().json()
    require(bool(card["skills"]), "A2A agent card")
    params = {"capability": "unavailable-smoke", "message": {"messageId": "replay-smoke",
              "parts": [{"kind": "text", "text": "No side effects"}]}}
    endpoint = "/message:send"
    one = client.post(endpoint, headers=headers, json=params).raise_for_status().json()["task"]
    two = client.post(endpoint, headers=headers, json=params).raise_for_status().json()["task"]
    require(one["id"] == two["id"], "A2A stable task ID on replay")
    params["message"]["parts"][0]["text"] = "Changed"
    require(client.post(endpoint, headers=headers, json=params).status_code == 409, "A2A conflict rejection")
    if os.getenv("AI_LOCAL_GATEWAY_KEY"):
        params = {"capability": "supervisor", "message": {"messageId": "read-project", "parts": [
            {"kind": "text", "text": "Show the current git project status using get_project_status."},
        ]}}
        task = client.post(endpoint, headers=headers, json=params).raise_for_status().json()["task"]
        deadline = time.monotonic() + 240
        while task["status"]["state"] in {"submitted", "working"} and time.monotonic() < deadline:
            time.sleep(1)
            task = client.get("/tasks/" + task["id"], headers=headers).raise_for_status().json()["task"]
        require(task["status"]["state"] == "completed" and bool(task["artifacts"]),
                "A2A supervisor completion with artifact")
        replay = client.post(endpoint, headers=headers, json=params).raise_for_status().json()["task"]
        require(replay["id"] == task["id"] and replay["artifacts"] == task["artifacts"],
                "A2A replay returns the same completed artifact")


def check_desktop(client: TestClient) -> None:
    """Simulate only the desktop peer, never launch reconstruction on a real project."""
    headers = {"Authorization": "Bearer " + os.environ["AI_AGENT_TOKEN"]}
    session = "synthetic-viewer-" + secrets.token_hex(6)
    task = {"task": "Giúp tôi tải ảnh chụp và tái tạo 3d.", "session_id": session}
    first = client.post("/v1/agent/execute", headers=headers, json=task).raise_for_status().json()
    require(first.get("status") == "pending_ui_action"
            and first["ui_action"]["action"] == "reconstruction.load_images", "Qt image load waits for ACK")
    endpoint = "/v1/agent/ui-action-result"
    ack = {"session_id": session, "request_id": first["request_id"], "success": True,
           "result": {"action": "reconstruction.load_images", "synthetic": True}}
    second = client.post(endpoint, headers=headers, json=ack).raise_for_status().json()
    require(second.get("status") == "pending_ui_action" and second["request_id"] != first["request_id"]
            and second["ui_action"]["action"] == "reconstruction.start_reconstruction",
            "Qt reconstruction waits for a distinct ACK")
    require(client.post(endpoint, headers=headers, json=ack).status_code in {400, 404, 409, 422},
            "Qt replay refused")
    ack.update(request_id=second["request_id"], success=False,
               result={"action": "reconstruction.start_reconstruction", "error": "synthetic cancellation"})
    final = client.post(endpoint, headers=headers, json=ack).raise_for_status().json()
    require(final.get("status") != "pending_ui_action" and not final.get("ui_action"),
            "Qt negative ACK stops the sequence")


def check_image(client: TestClient, root: Path) -> None:
    from PIL import Image

    from ai_assistant.adapters.persistence.storage_crypto import load_storage_cipher
    from ai_assistant.ports import CHAT_ATTACHMENT_CONTEXT

    path = root / "3D-Reconstruction/Upload/sample.png"
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = io.BytesIO()
    Image.new("RGB", (256, 256), "blue").save(raw, format="PNG")
    path.write_bytes(load_storage_cipher().seal_bytes(raw.getvalue(), context=CHAT_ATTACHMENT_CONTEXT))
    headers = {"Authorization": "Bearer " + os.environ["AI_AGENT_TOKEN"]}
    request = {"messages": [{"role": "user", "attachments": [str(path)],
                             "content": "What color is the image? Answer with one English word."}],
               "language": "en", "temperature": 0, "max_tokens": 64}
    response = client.post("/v1/chat/completions", headers=headers, json=request).raise_for_status().json()
    require("blue" in response["choices"][0]["message"]["content"].lower(), "Sealed Qt image reaches Vision")


def run() -> None:
    with ExitStack() as stack:
        # On Windows the ASGI process may hold SQLite handles after a failed boot.
        # The supervisor cleans this directory after the probe process has exited.
        data = os.getenv("AI_PROBE_ROOT") or stack.enter_context(tempfile.TemporaryDirectory(prefix="qt-probe-"))
        stack.callback(logging.shutdown)
        os.environ.update(APP_DATA_DIR=data, AI_STORAGE_KEY="hex:" + secrets.token_hex(32),
                          AI_ENABLE_RAG="1", AI_ASSISTANT_PROFILE="desktop", AGENT_HOST="127.0.0.1",
                          CUDA_VISIBLE_DEVICES="", HF_HUB_OFFLINE="1", OMP_NUM_THREADS="2",
                          AI_TELEGRAM_ENABLED="0", AI_SLACK_ENABLED="0", AGENT_OBSERVABILITY="0",
                          AGENT_CLOUD_TRACE_CONTENT="0", LANGSMITH_TRACING="false",
                          AI_AGENT_TOKEN=secrets.token_urlsafe(), AI_A2A_TOKEN=secrets.token_urlsafe(),
                          AI_MCP_TOKEN=secrets.token_urlsafe(), AI_ADMIN_TOKEN=secrets.token_urlsafe())
        from ai_assistant.bootstrap import server
        from ai_assistant.config.paths import resolve_paths

        server.compose()
        # Restrict document discovery to the test corpus. Index, embedding,
        # encryption, retrieval and the MCP service are the production implementations.
        paths = resolve_paths(Path(data) / "corpus/AIAssistant", Path(data) / "index")
        (paths.docs_dirs[0] / "calibration.md").write_text(
            "# Offline calibration\n\nThe calibration beacon code for this offline verification is AMBER-274. "
            "When checking a local reconstruction project, compare the calibration beacon code with the "
            "calibration report before registering the cameras. This example uses a synthetic scene. "
            "The beacon uniquely identifies the dataset used during this local verification.", encoding="utf-8")
        with patch("ai_assistant.config.paths.get_paths", return_value=paths):
            if os.getenv("AI_LOCAL_GATEWAY_KEY"):
                server.bootstrap_runtime()
            else:
                server.runtime_modules.rag.initialize_rag()
        with TestClient(server.app, base_url="http://127.0.0.1:8080", client=("127.0.0.1", 51000)) as client:
            encoder = server.runtime_modules.rag.embed_model_ref
            require(encoder is not None and type(encoder.encoder).__name__ == "SentenceTransformer",
                    "Offline embedding model")
            check_agents(client)
            check_tools(client)
            if os.getenv("AI_LOCAL_GATEWAY_KEY"):
                require(client.get("/readyz").status_code == 200, "AIAssistant readiness")
                before = client.get("/health").raise_for_status().json()["platform"]["local_inference"]
                reply = client.post("/v1/chat/completions", headers={
                    "Authorization": "Bearer " + os.environ["AI_AGENT_TOKEN"]},
                    json={"messages": [{"role": "user", "content": "Reply READY. /no_think"}], "max_tokens": 64})
                require(bool(reply.raise_for_status().json()["choices"][0]["message"]["content"]), "Qt chat contract")
                check_desktop(client)
                check_image(client, Path(data))
                events = client.get("/health").raise_for_status().json()["platform"]["local_inference"]
                expected = json.loads(os.getenv("AI_VERIFY_ROUTES", "{}"))
                print("Application routes", events, flush=True)
                for kind, default in (("text", "cpu-text"), ("vision", "cpu-vision")):
                    route = "gpu-auto" if kind in expected else default
                    event = f"{route}.{kind}"
                    require(events.get(event, 0) > before.get(event, 0), f"Application used {route} for {kind}")
                require(not events.get("gpu_fallback"), "No silent application fallback")


if __name__ == "__main__":
    run()
