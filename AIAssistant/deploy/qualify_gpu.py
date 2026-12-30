"""Run local CPU/GPU comparisons before publishing an admission profile."""
from __future__ import annotations

import base64
import hashlib
import io
import json
import math
import os
import statistics
import time
from pathlib import Path
from typing import Any

import httpx
from gpu_runtime import GPU, STARTUP_LIMIT, bundle_digest, device_id
from PIL import Image


def check_candidate(root: Path) -> Path:
    model = root / "Models/gpu/qwen35-08b/model"
    lines = (root / "deploy/qwen35-08b.sha256").read_text(encoding="ascii").splitlines()
    pins = {line.split()[1]: line.split()[0] for line in lines}
    if set(pins) != {entry.name for entry in model.iterdir()}:
        msg = "Unrecognized or missing model assets"
        raise SystemExit(msg)
    for name, digest in pins.items():
        with (model / name).open("rb") as data:
            if hashlib.file_digest(data, "sha256").hexdigest() != digest:
                msg = f"Invalid GPU artifact: {name}"
                raise SystemExit(msg)
    return model


def fixture(kind: str, index: int) -> tuple[dict[str, Any], str]:
    expected = "READY"
    content: Any = "Reply with exactly the word READY. /no_think"
    parameters: dict[str, Any] = {}
    if kind == "planner":
        expected = ("viewer.load_2d", "viewer.load_3d")[index % 2]
        content = f"Choose {expected}. Respond as JSON. /no_think"
        parameters["response_format"] = {"type": "json_schema", "json_schema": {
            "name": "action", "strict": True, "schema": {"type": "object", "additionalProperties": False,
            "properties": {"action": {"type": "string", "enum": ["viewer.load_2d", "viewer.load_3d"]}},
            "required": ["action"]}}}
    if kind == "vision":
        expected = ("red", "blue")[index % 2]
        buf = io.BytesIO()
        Image.new("RGB", (256, 256), expected).save(buf, format="PNG")
        url = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
        content = [{"type": "image_url", "image_url": {"url": url}},
                   {"type": "text", "text": "What color is the image? Answer with one English word."}]
    return {"temperature": 0, "max_tokens": 64, "messages": [{"role": "user", "content": content}],
            **parameters}, expected


def score(client: httpx.Client, kind: str, model: str, n: int, sample: Any) -> dict[str, Any]:
    elapsed = []
    for i in range(n + 1):
        request, expected = fixture(kind, i)
        sample()
        started = time.monotonic()
        r = client.post("http://127.0.0.1:4400/v1/chat/completions", json={"model": model, **request})
        r.raise_for_status()
        output = r.json()["choices"][0]["message"]["content"]
        duration = time.monotonic() - started
        sample()
        if kind == "planner":
            correct = json.loads(output) == {"action": expected}
        else:
            correct = output.strip().lower().strip(".!") == expected.lower()
        if not correct:
            msg = f"{kind} synthetic quality failure on {model}, expected {expected!r}, received {output[:100]!r}"
            raise ValueError(msg)
        if i:
            elapsed.append(round(duration * 1000))
    return {"median_ms": statistics.median(elapsed), "p95_ms": sorted(elapsed)[math.ceil(n * 0.95) - 1],
            "samples_ms": elapsed}


def qualify(gpu: GPU, root: Path, master: str, *, samples: int = 20) -> None:
    """Measure both aliases through LiteLLM. Never admit fallback output as a GPU success."""
    model = check_candidate(root)
    marker = root / "Models/.local-runtime/vllm-0.36.0/installed.sha256"
    lock = hashlib.sha256((root / "deploy/vllm-linux.lock").read_bytes()).hexdigest()
    if marker.read_text(encoding="ascii").strip() != lock:
        msg = "Run Install-LocalGPU.ps1 to validate the pinned CUDA runtime"
        raise SystemExit(msg)
    digest = bundle_digest(model, gpu.config)
    reserve, fraction = 1024, 0.60
    initial, load = gpu.sample()
    # This candidate is calibrated on the 6 GiB laptop. A different GPU must
    # supply its own measured runtime limits and device-specific proof.
    total = gpu.total_memory()
    budget = math.ceil(total * fraction)
    if not total or initial < budget + reserve or load >= 70:
        msg = "Insufficient idle VRAM for the calibration plus Viewer reserve"
        raise SystemExit(msg)
    gpu.profile = {"model": model.resolve().as_posix(), "fraction": fraction}
    low = initial

    def sample() -> None:
        nonlocal low
        free, _ = gpu.sample()
        low = min(low, free)
        if free < reserve:
            msg = "Stopping qualification to preserve Viewer reserve"
            raise SystemExit(msg)

    if not gpu.compose("up", "-d", "--no-build"):
        msg = "Could not start the pinned vLLM container"
        raise SystemExit(msg)
    gpu.active = True
    started = time.monotonic()
    print(f"Waiting for vLLM in {gpu.project}", flush=True)
    while not gpu.healthy():
        sample()
        # The first installation compiles kernels once into versioned Linux volumes.
        if time.monotonic() - started > STARTUP_LIMIT * 4 or not gpu.running():
            msg = "GPU did not reach authenticated readiness"
            raise SystemExit(msg)
        time.sleep(2)
    print(f"Authenticated vLLM ready in {time.monotonic()-started:.2f}s", flush=True)
    thresholds, results = {}, {}
    with httpx.Client(trust_env=False, timeout=120, headers={"Authorization": "Bearer " + master}) as client:
        for kind in ("text", "planner", "vision"):
            cpu = "cpu-vision" if kind == "vision" else "cpu-text"
            try:
                results[kind] = {route: score(client, kind, route, samples, sample) for route in ("gpu-auto", cpu)}
                if results[kind]["gpu-auto"]["p95_ms"] < results[kind][cpu]["p95_ms"]:
                    thresholds[kind] = 64
            except (httpx.HTTPError, KeyError, ValueError, TypeError) as exc:
                results[kind] = {"failed": type(exc).__name__}
                if isinstance(exc, httpx.HTTPStatusError):
                    results[kind]["status"] = exc.response.status_code
                elif isinstance(exc, ValueError):
                    print(str(exc)[:200], flush=True)
            print(kind, results[kind], flush=True)
    report = {"passed": bool(thresholds), "gpu_uuid": device_id(), "fraction": fraction, "digest": digest,
              "thresholds": thresholds, "peak_mib": max(initial - low, budget), "qt_reserve_mib": reserve,
              "results": results, "timestamp": time.time(), "runtime_lock": lock}
    dest = model.parent / "qualification.json"
    tmp = dest.with_suffix(".tmp")
    tmp.write_text(json.dumps(report, indent=2), encoding="utf-8")
    os.replace(tmp, dest)
    if not thresholds:
        msg = "No GPU workload met the local admission criteria"
        raise SystemExit(msg)
    print("Qualified GPU workloads:", sorted(thresholds), flush=True)
