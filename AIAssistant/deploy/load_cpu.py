"""Bounded inference-only load on three independent clients, with no user data."""
from __future__ import annotations

import json
import math
import os
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

import httpx
import psutil
from qualify_gpu import fixture

from ai_assistant.llm.local_gateway import LocalGateway


def check(backend: LocalGateway, kind: str, index: int) -> None:
    payload, expected = fixture(kind, index)
    if kind == "stream":
        chunks = backend.generate(**payload, stream=True)
        output = "".join(c["choices"][0]["delta"]["content"] for c in chunks)
    else:
        output = backend.generate(**payload)["choices"][0]["message"]["content"]
    if kind == "planner":
        valid = json.loads(output) == {"action": expected}
    else:
        valid = output.strip().lower().strip(".!") == expected.lower()
    if not valid:
        msg = f"Incorrect {kind} response"
        raise ValueError(msg)


def summary(samples: list[int]) -> dict:
    if not samples:
        return {"count": 0, "p50_ms": None, "p95_ms": None, "p99_ms": None}
    ordered = sorted(samples)
    return {"count": len(samples), **{
        f"p{p}_ms": ordered[math.ceil(len(samples) * p / 100) - 1] for p in (50, 95, 99)
    }}


def exercise(master: str, children: dict, duration: int, model: str, runtime: Path) -> int:
    os.environ.pop("AI_GPU_STATE", None)
    backend = LocalGateway(master, vision=True)
    timings: dict[str, list[int]] = {kind: [] for kind in ("text", "stream", "planner", "vision")}
    for kind in timings:
        check(backend, kind, 0)
    stopped = Event()
    started = time.monotonic()
    failures = []
    memory = []

    def worker(kinds: tuple[str, ...]) -> None:
        # One writer per kind. Never enqueue more than one operation per client.
        i = 0
        while not stopped.is_set() and time.monotonic() - started < duration:
            kind = kinds[i % len(kinds)]
            before = time.monotonic()
            try:
                check(backend, kind, i // len(kinds))
            except (httpx.HTTPError, RuntimeError, ValueError, TypeError, LookupError, AttributeError) as error:
                failures.append({"kind": kind, "error": type(error).__name__})
                stopped.set()
                return
            elapsed = time.monotonic() - before
            timings[kind].append(round(elapsed * 1000))
            i += 1
            stopped.wait(max(0.0, 1.0 - elapsed))

    with ThreadPoolExecutor(max_workers=3) as pool:
        jobs = [pool.submit(worker, kinds) for kinds in (("text", "stream"), ("planner",), ("vision",))]
        try:
            while not all(job.done() for job in jobs):
                rss = {}
                for port, process in children.items():
                    p = psutil.Process(process.pid)
                    rss[port] = round(sum(item.memory_info().rss for item in [p, *p.children(recursive=True)]) / 2**20)
                point = {"seconds": round(time.monotonic() - started), "rss_mib": rss,
                         "completed": sum(len(values) for values in timings.values())}
                memory.append(point)
                if len(memory) % 6 == 1:
                    print("CPU load", point, flush=True)
                if stopped.wait(5):
                    break
            for job in jobs:
                job.result()
        finally:
            stopped.set()

    ready = backend.ready() and all(proc.poll() is None for proc in children.values())
    results = {kind: summary(group) for kind, group in timings.items()}
    passed = ready and not failures and all(timings.values())
    report = {"model": model, "duration_s": duration, "clients": 3, "ready_after": ready,
              "failures": failures, "passed": passed, "results": results, "memory": memory}
    path = runtime / "cpu-load.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(report, indent=2), encoding="utf-8")
    tmp.replace(path)
    print("CPU load result", results, failures, flush=True)
    return int(not passed)
