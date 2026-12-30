"""Matched text latency on the legacy embedded backend and the managed CPU route."""
from __future__ import annotations

import argparse
import json
import math
import os
import statistics
import subprocess
import sys
import time
from pathlib import Path

from local_stack import PINS, RUNTIME, TEXT, verify

PROMPT = [{"role": "user", "content": "Reply with exactly the word READY. /no_think"}]
BASELINE = RUNTIME / "benchmark-embedded.json"
REPORT = RUNTIME / "benchmark-comparison.json"


def measure(generate, count: int) -> dict:
    times = []
    for i in range(count + 1):
        start = time.perf_counter()
        answer = generate(messages=PROMPT, temperature=0, max_tokens=24, stream=False)
        elapsed_ms = round(1000 * (time.perf_counter() - start), 2)
        if "READY" not in answer["choices"][0]["message"]["content"]:
            msg = "Unexpected text response"
            raise SystemExit(msg)
        if i:
            times.append(elapsed_ms)
    return {"model_sha256": PINS[TEXT], "n": count, "threads": 4, "context": 8192, "samples_ms": times,
            "median_ms": statistics.median(times), "p95_ms": sorted(times)[math.ceil(0.95 * count) - 1]}


def legacy(count: int) -> None:
    from llama_cpp import Llama

    verify(TEXT)
    llm = Llama(model_path=str(TEXT), n_gpu_layers=0, n_threads=4, n_ctx=8192, verbose=False)
    try:
        result = measure(llm.create_chat_completion, count)
        BASELINE.write_text(json.dumps(result), encoding="utf-8")
        print("Embedded CPU p95 (ms)", result["p95_ms"], flush=True)
    finally:
        llm.close()


def managed() -> None:
    from ai_assistant.llm.local_gateway import LocalGateway

    before = json.loads(BASELINE.read_text(encoding="utf-8"))
    backend = LocalGateway(os.environ["AI_LOCAL_GATEWAY_KEY"], vision=True)
    after = measure(backend.generate, before["n"])
    if before["model_sha256"] != after["model_sha256"] or after["n"] < 20:
        msg = "Incomparable measurements"
        raise SystemExit(msg)
    ratio = after["p95_ms"] / before["p95_ms"]
    result = {"embedded": before, "gateway": after, "p95_ratio": ratio, "passed": ratio <= 1.10}
    REPORT.write_text(json.dumps(result, indent=2), encoding="utf-8")
    print("Gateway CPU p95 (ms)", after["p95_ms"], "ratio", round(ratio, 3), flush=True)
    if not result["passed"]:
        msg = "CPU p95 exceeded baseline by more than 10%"
        raise SystemExit(msg)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=int, default=30)
    parser.add_argument("--managed", action="store_true")
    args = parser.parse_args()
    if args.managed:
        managed()
    else:
        if not 20 <= args.samples <= 500:
            parser.error("Use 20 to 500 measured requests")
        legacy(args.samples)
        raise SystemExit(subprocess.run(  # noqa: S603 -- the sibling launcher is fixed
            [sys.executable, str(Path(__file__).with_name("local_stack.py")), "--benchmark"],
            check=False,
        ).returncode)
