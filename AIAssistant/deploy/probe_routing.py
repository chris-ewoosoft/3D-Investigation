"""Verify real default routing, demand admission and CPU recovery on a disposable local stack."""
from __future__ import annotations

import json
import os
import time
from collections.abc import Callable

import httpx
from gpu_runtime import GPU, STARTUP_LIMIT
from qualify_gpu import fixture

from ai_assistant.llm.local_gateway import LocalGateway, _normalized_images


def require(value: bool, label: str) -> None:
    if not value:
        raise SystemExit(label)
    print("PASS", label, flush=True)


def request(backend: LocalGateway, kind: str, target: str) -> None:
    payload, expected = fixture(kind, 1)
    event = f"{target}.{kind}"
    before = backend.snapshot().get(event, 0)
    output = backend.generate(**payload)["choices"][0]["message"]["content"]
    if kind == "planner":
        match = json.loads(output) == {"action": expected}
    else:
        match = output.strip().lower().strip(".!") == expected.lower()
    require(match and backend.snapshot().get(event, 0) == before + 1, event)


def check_visual_engines(gpu: GPU, master: str) -> None:
    """Exercise both calibrated engines explicitly, without modifying the automatic routing policy."""
    with httpx.Client(trust_env=False, timeout=120, headers={"Authorization": "Bearer " + master}) as client:
        for index in (0, 1):
            payload, expected = fixture("vision", index)
            payload["messages"] = _normalized_images(payload["messages"])
            for model in ("gpu-auto", "cpu-vision"):
                gpu.tick()
                require(gpu.active and gpu.healthy(), "Vision comparison retains a healthy GPU")
                result = client.post("http://127.0.0.1:4400/v1/chat/completions", json={**payload, "model": model})
                content = result.raise_for_status().json()["choices"][0]["message"]["content"]
                require(content.lower().strip().strip(".!") == expected, f"{model} recognizes normalized {expected}")


def run(gpu: GPU, master: str, probe_app: Callable[[Callable[[], None]], int]) -> None:
    require(bool(gpu.profiles), "Matching device and model qualification")
    os.environ["AI_GPU_STATE"] = str(gpu.state)
    backend = LocalGateway(master, vision=True)
    gpu.tick()
    workload = next(iter(gpu.profiles[0]["thresholds"]))
    cpu = "cpu-vision" if workload == "vision" else "cpu-text"
    request(backend, workload, cpu)
    require(gpu.request.is_file(), "Cold request signals a measured GPU workload")
    print(f"Waiting for vLLM in {gpu.project}", flush=True)
    started = time.monotonic()
    deadline = started + STARTUP_LIMIT + 30
    while time.monotonic() < deadline:
        gpu.tick()
        if gpu.active and gpu.state.exists() and json.loads(gpu.state.read_text())["ready"]:
            break
        if gpu.active and not gpu.running():
            msg = "vLLM exited before readiness"
            raise SystemExit(msg)
        time.sleep(1)
    require(gpu.active and gpu.healthy(), "vLLM started on demand")
    print(f"Admitted after {time.monotonic() - started:.2f}s", flush=True)
    with httpx.Client(trust_env=False, timeout=5) as client:
        denied = client.post("http://127.0.0.1:4403/v1/chat/completions", json={"model": "qt-gpu"})
        require(denied.status_code == 401, "vLLM rejects anonymous chat")
    for kind in gpu.profile["thresholds"]:
        gpu.tick()
        request(backend, kind, "gpu-auto")
    if "text" in gpu.profile["thresholds"]:
        gpu.tick()
        before = backend.snapshot()["gpu-auto.text"]
        payload, expected = fixture("text", 1)
        payload["messages"] = [{"role": "system", "content": "Follow the requested format."},
                               *payload["messages"], {"role": "system", "content": "Use plain text only."}]
        chunks = backend.generate(**payload, stream=True)
        content = "".join(part["choices"][0]["delta"]["content"] for part in chunks)
        require(content.strip().strip(".!") == expected and backend.snapshot()["gpu-auto.text"] == before + 1,
                "Streamed GPU text")
    require("gpu_fallback" not in backend.snapshot(), "No masked GPU errors")
    check_visual_engines(gpu, master)
    app_status = probe_app(lambda: request(backend, workload, "gpu-auto"))
    require(app_status == 0, "Application protocols with automatic routing")
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline and not gpu.idle():
        time.sleep(1)
    require(gpu.idle(), "GPU has no active or queued requests")
    # Stop this isolated project only AFTER the real admission check. Otherwise
    # the time Docker takes to stop can expire the sample before any GPU call.
    class DropAfterAdmission(LocalGateway):
        def _gpu(self, kind: str, tokens: int) -> bool:
            admitted = super()._gpu(kind, tokens)
            if admitted:
                require(gpu.compose("kill", "inference"), "Injected loss of the disposable inference process")
            return admitted

    failing = DropAfterAdmission(master, vision=True)
    gpu.tick()
    request(failing, workload, cpu)
    require(failing.snapshot().get("gpu_fallback") == 1, "One fallback before output")
    request(failing, workload, cpu)
    require(failing.snapshot().get("gpu_fallback") == 1, "Cooldown prevents a repeated GPU retry")
