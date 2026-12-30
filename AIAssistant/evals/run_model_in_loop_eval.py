"""Evaluate the four-way classifier and the actual request compiler separately.

The model gate asks the classifier to label every golden item, including ones
that production normally resolves locally. The router report measures the
compiled plans, counts model calls separately and never marks a deterministic
decision as model coverage. The original freshness gate still covers chat.

Gates (``--min-model-coverage``, ``--min-accuracy``) decide the exit code of a
graded run; without them the historical contract stands (every case must pass).
``--baseline`` additionally compares the measured numbers with a stored report
and fails on a drop larger than ``--baseline-tolerance`` — that is the
model-version regression gate, and it is an input: an unreadable baseline file
fails the run rather than skipping the comparison. Either way the measured
numbers are printed *and* written to ``evals/model_in_loop_report.json`` — a
green run can never hide a low figure.

Tool selection is graded separately by ``run_tool_eval.py``; this file grades
the planner's step kind and the chat specialist's exact production freshness
classifier, plus their latency.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]
# The package lives under ``src/`` (ADR 0010 layout).
sys.path.insert(0, str(ROOT / "src"))

#: The graded run's report — uploaded as a CI artifact by agent-evals.yml.
REPORT_PATH = Path(__file__).resolve().parent / "model_in_loop_report.json"

GOLDEN = [
    {"id": "vn_001", "lang": "vi", "query": "Dự án này có chức năng gì?",
     "expected_kind": "rag_search"},
    {"id": "vn_002", "lang": "vi", "query": "Tìm lỗi trong file src/core/AppConstants.h",
     "expected_kind": "rag_search"},
    {"id": "vn_003", "lang": "vi", "query": "Mở trình xem mô hình 3D",
     "expected_kind": "application_action"},
    {"id": "vn_004", "lang": "vi", "query": "Cảm ơn bạn",
     "expected_kind": "direct"},
    {"id": "en_001", "lang": "en", "query": "What is the benefit of AI Agent?",
     "expected_kind": "direct"},
    {"id": "en_002", "lang": "en", "query": "Build the 3D reconstruction pipeline",
     "expected_kind": "application_action"},
    {"id": "en_003", "lang": "en", "query": "Where is the RAG index stored?",
     "expected_kind": "rag_search"},
    {"id": "vn_005", "lang": "vi", "query": "File nào cấu hình các model GGUF của dự án?",
     "expected_kind": "rag_search"},
    {"id": "vn_006", "lang": "vi", "query": "Tóm tắt kiến trúc service AI trong repository này",
     "expected_kind": "rag_search"},
    {"id": "vn_007", "lang": "vi", "query": "Mở màn hình cài đặt AI",
     "expected_kind": "application_action"},
    {"id": "vn_008", "lang": "vi", "query": "Tải một đám mây điểm vào ứng dụng",
     "expected_kind": "application_action"},
    {"id": "vn_009", "lang": "vi", "query": "Chạy quy trình tái tạo mô hình 3D",
     "expected_kind": "application_action"},
    {"id": "vn_010", "lang": "vi", "query": "Xin chào",
     "expected_kind": "direct"},
    {"id": "vn_011", "lang": "vi", "query": "AI Agent khác chatbot truyền thống như thế nào?",
     "expected_kind": "direct"},
    {"id": "vn_012", "lang": "vi", "query": "Giải thích khái niệm semantic search",
     "expected_kind": "direct"},
    {"id": "en_004", "lang": "en", "query": "Which service owns approval grants in this repository?",
     "expected_kind": "rag_search"},
    {"id": "en_005", "lang": "en", "query": "Summarize the plugin architecture of this project",
     "expected_kind": "rag_search"},
    {"id": "en_006", "lang": "en", "query": "Find where request size limits are configured in the codebase",
     "expected_kind": "rag_search"},
    {"id": "en_007", "lang": "en", "query": "Open the 3D model viewer",
     "expected_kind": "application_action"},
    {"id": "en_008", "lang": "en", "query": "Import a point cloud into the application",
     "expected_kind": "application_action"},
    {"id": "en_009", "lang": "en", "query": "Run object segmentation",
     "expected_kind": "application_action"},
    {"id": "en_010", "lang": "en", "query": "Thank you for your help",
     "expected_kind": "direct"},
    {"id": "en_011", "lang": "en", "query": "Explain what retrieval augmented generation means",
     "expected_kind": "direct"},
    {"id": "en_012", "lang": "en", "query": "What is the difference between an agent and a workflow?",
     "expected_kind": "direct"},
    {"id": "vn_013", "lang": "vi", "query": "Giá Bitcoin hiện tại là bao nhiêu?",
     "expected_kind": "web_search"},
    {"id": "vn_014", "lang": "vi", "query": "Tin tức AI mới nhất hôm nay là gì?",
     "expected_kind": "web_search"},
    {"id": "vn_015", "lang": "vi", "query": "Phiên bản Python ổn định mới nhất hiện nay là gì?",
     "expected_kind": "web_search"},
    {"id": "vn_016", "lang": "vi", "query": "Hãy kiểm tra trên web xem sản phẩm đó đã được công bố chưa",
     "expected_kind": "web_search"},
    {"id": "en_013", "lang": "en", "query": "What is the current price of Bitcoin?",
     "expected_kind": "web_search"},
    {"id": "en_014", "lang": "en", "query": "What are today's latest AI news headlines?",
     "expected_kind": "web_search"},
    {"id": "en_015", "lang": "en", "query": "What is the latest stable Python version?",
     "expected_kind": "web_search"},
    {"id": "en_016", "lang": "en", "query": "Check online whether that product has been announced",
     "expected_kind": "web_search"},
]

# This second golden set grades the exact classifier used by ChatbotAgent.
# It is deliberately independent of the planner set: a correct planner cannot
# mask a stale-answer regression in the conversational fast path.
FRESHNESS_GOLDEN = [
    {"id": "fresh_vi_001", "lang": "vi", "query": "Giá vàng hôm nay là bao nhiêu?",
     "expected_kind": "web_search"},
    {"id": "fresh_vi_002", "lang": "vi", "query": "Lịch thi đấu tối nay có gì?",
     "expected_kind": "web_search"},
    {"id": "fresh_vi_003", "lang": "vi", "query": "Tìm tin mới nhất về thị trường AI",
     "expected_kind": "web_search"},
    {"id": "fresh_vi_004", "lang": "vi", "query": "Kiểm tra online xem sự kiện này có tồn tại không",
     "expected_kind": "web_search"},
    {"id": "fresh_vi_005", "lang": "vi", "query": "Giải thích lập trình hướng đối tượng",
     "expected_kind": "direct"},
    {"id": "fresh_vi_006", "lang": "vi", "query": "Dịch câu này sang tiếng Anh",
     "expected_kind": "direct"},
    {"id": "fresh_vi_007", "lang": "vi", "query": "Viết một bài thơ ngắn về mùa thu",
     "expected_kind": "direct"},
    {"id": "fresh_vi_008", "lang": "vi", "query": "Định lý Pythagoras là gì?",
     "expected_kind": "direct"},
    {"id": "fresh_en_001", "lang": "en", "query": "What is the current exchange rate for USD to EUR?",
     "expected_kind": "web_search"},
    {"id": "fresh_en_002", "lang": "en", "query": "What games are scheduled tonight?",
     "expected_kind": "web_search"},
    {"id": "fresh_en_003", "lang": "en", "query": "Find the latest news about AI regulation",
     "expected_kind": "web_search"},
    {"id": "fresh_en_004", "lang": "en", "query": "Verify online whether this event exists",
     "expected_kind": "web_search"},
    {"id": "fresh_en_005", "lang": "en", "query": "Explain object-oriented programming",
     "expected_kind": "direct"},
    {"id": "fresh_en_006", "lang": "en", "query": "Translate this sentence into Vietnamese",
     "expected_kind": "direct"},
    {"id": "fresh_en_007", "lang": "en", "query": "Write a short poem about autumn",
     "expected_kind": "direct"},
    {"id": "fresh_en_008", "lang": "en", "query": "What is the Pythagorean theorem?",
     "expected_kind": "direct"},
]

# ``run_fn(query) -> (kind, latency_seconds)``: injected so the grading logic
# itself is testable without a 4 GB model on the machine.
RunFn = Callable[[str], tuple[Any, float]]


def _response_content(response: Any) -> str:
    """Read ``choices[0].message.content`` from a dict or an object payload."""
    if isinstance(response, dict):
        choices = response.get("choices") or [{}]
        message = choices[0].get("message", {})
        return str(message.get("content", ""))
    choices = getattr(response, "choices", None) or []
    message = getattr(choices[0], "message", None) if choices else None
    return str(getattr(message, "content", "") or "")


def _grade_planner_payload(raw: str) -> Any:
    """An extra label on a single-intent example is an invalid answer."""
    from ai_assistant.llm.inference import strip_think_tags

    try:
        payload = json.loads(strip_think_tags(raw))
    except (ValueError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    kinds = payload.get("step_kinds")
    if not isinstance(kinds, list) or len(kinds) != 1 or not isinstance(kinds[0], str):
        return None
    return kinds[0]


def planner_run(query: str, backend: Any, *, max_tokens: int = 384,
                temperature: float = 0.0) -> tuple[Any, float]:
    """Probe the model on the same four-way prompt, even for known aliases."""
    from ai_assistant.orchestration.intents import _ROUTE

    started = time.monotonic()
    response = backend.generate(
        messages=[
            {"role": "system", "content": _ROUTE},
            {"role": "user", "content": json.dumps([query], ensure_ascii=False)},
        ],
        temperature=temperature, max_tokens=max_tokens, stream=False,
    )
    return _grade_planner_payload(_response_content(response)), time.monotonic() - started


def evaluate_router(backend: Any) -> dict[str, Any]:
    """Use the same compiler and constrained fallback as the Graph."""
    from types import SimpleNamespace

    from ai_assistant.agents.completion import PLANNER_JSON_SCHEMA, structured_completion
    from ai_assistant.orchestration.intents import compile_request

    calls = 0

    def classify(messages, temperature):
        nonlocal calls
        calls += 1
        return structured_completion(messages, 512, temperature, PLANNER_JSON_SCHEMA,
                                     SimpleNamespace(llm=backend), lambda: "llama_cpp", None)

    def route(query: str) -> tuple[Any, float]:
        start = time.monotonic()
        actions, error = compile_request(query, classify)
        kinds = [a["kind"] for a in actions]
        kind = kinds[0] if not error and len(set(kinds)) == 1 and actions[-1]["intent_id"] == 0 else None
        return kind, time.monotonic() - start

    result = run_golden(route)
    result["gradeable_fraction"] = result.pop("model_coverage")
    result["classification_calls"] = calls
    return result


def freshness_run(query: str, backend: Any) -> tuple[Any, float]:
    """Run the exact chat freshness decision used in production."""
    from ai_assistant.orchestration.specialists.chatbot import classify_web_freshness

    started = time.monotonic()
    decision = classify_web_freshness(query, backend)
    latency = time.monotonic() - started
    return decision.lower() if decision is not None else None, latency


def run_golden(run_fn: RunFn, cases: list[dict] | None = None) -> dict:
    """Grade the planner against the golden set.

    ``accuracy`` is kind accuracy over all cases. ``model_coverage`` is the
    SCORECARD #1 signal: the fraction of cases the model actually produced a
    gradeable (non-``None``) step kind for. A backend that returns empty or
    unparseable ``step_kinds`` for some prompts drops coverage below 100% even
    though a model loaded — which is the honest reading, because those cases
    were never really exercised.
    """
    results = []
    for item in cases or GOLDEN:
        kind, latency = run_fn(item["query"])
        results.append({
            "id": item["id"],
            "lang": item["lang"],
            "ok": kind == item["expected_kind"],
            "expected": item["expected_kind"],
            "kind": kind,
            "latency": latency,
        })
    total = len(results)
    passed = sum(1 for result in results if result["ok"])
    graded = sum(1 for result in results if result["kind"] is not None)
    latencies = sorted(result["latency"] for result in results)
    p95 = latencies[min(len(latencies) - 1, int(len(latencies) * 0.95))] if latencies else 0.0
    slices: dict[str, dict[str, float | int]] = {}
    for result in results:
        key = f"{result['lang']}:{result['expected']}"
        bucket = slices.setdefault(key, {"total": 0, "passed": 0, "accuracy": 0.0})
        bucket["total"] = int(bucket["total"]) + 1
        bucket["passed"] = int(bucket["passed"]) + int(result["ok"])
    for bucket in slices.values():
        bucket["accuracy"] = int(bucket["passed"]) / int(bucket["total"])
    return {
        "total": total,
        "passed": passed,
        "accuracy": (passed / total) if total else 0.0,
        "model_coverage": (graded / total) if total else 0.0,
        "p95_latency": p95,
        "slices": slices,
        "results": results,
    }


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Grade the planner on the golden set.")
    parser.add_argument(
        "--model-path",
        help="Load this GGUF through LlamaCppBackend instead of the already-loaded backend.",
    )
    parser.add_argument(
        "--min-model-coverage", type=float, metavar="FRACTION",
        help="Gate: fail unless this fraction of the golden set was model-graded (e.g. 0.9).",
    )
    parser.add_argument(
        "--min-accuracy", type=float, metavar="FRACTION",
        help="Gate: fail unless kind accuracy reaches this fraction (default: report only).",
    )
    parser.add_argument(
        "--min-slice-accuracy", type=float, metavar="FRACTION",
        help=("Gate every language × expected-kind slice independently; prevents a high "
              "aggregate score from hiding a broken language or planner class."),
    )
    parser.add_argument(
        "--min-freshness-accuracy", type=float, metavar="FRACTION",
        help=("Gate the exact chat freshness classifier independently; prevents "
              "the conversational fast path from serving changing facts without web evidence."),
    )
    parser.add_argument(
        "--baseline", metavar="PATH",
        help=("Report from an earlier graded run. The accuracy and model_coverage "
              "of this run may not fall more than --baseline-tolerance below it "
              "(model-version regression gate)."),
    )
    parser.add_argument(
        "--baseline-tolerance", type=float, default=0.05, metavar="FRACTION",
        help="Allowed drop below the baseline before it counts as a regression (default 0.05).",
    )
    return parser.parse_args(argv)


def _load_backend(args: argparse.Namespace) -> Any | None:
    """Resolve the backend: an explicit GGUF path, else nothing.

    The eval runs as a standalone process, so there is no in-process model to
    borrow. The module-global backend accessor was removed (ADR 0041: one
    owner); passing ``--model-path`` is the only way to grade a model.
    """
    if not args.model_path:
        return None
    from ai_assistant.llm.llama_cpp_backend import LlamaCppBackend
    return LlamaCppBackend(model_path=args.model_path)


def _baseline_failures(result: dict, baseline: dict, tolerance: float) -> list[str]:
    """Compare this graded run with a stored report (model-version regression).

    A different model build can keep the absolute floors green while the
    measured accuracy drops several points; this gate reads the *previous*
    report and fails on that drop. Only metrics present in the baseline are
    compared, so older reports stay usable.
    """
    failures: list[str] = []
    for metric in ("accuracy", "model_coverage"):
        if metric not in baseline:
            continue
        previous = float(baseline[metric])
        drop = previous - float(result[metric])
        # Float subtraction must not turn "exactly at the tolerance" into a
        # regression (1.0 - 0.95 is 0.050000000000000044 in binary floats).
        if drop - tolerance > 1e-9:
            failures.append(
                f"{metric}={result[metric]:.0%} is {drop:.0%} below the "
                f"baseline {previous:.0%} (tolerance {tolerance:.0%})"
            )
    return failures


def _gate_exit(result: dict, args: argparse.Namespace,
               baseline_failures: list[str] | None = None) -> int:
    """Exit code for a graded run.

    With no gate flag the historical contract stands (every case must pass);
    with one, the requested floors decide — and a failing floor prints the
    measured number next to the requirement, so the log always states what was
    actually observed (ADR 0015: report, never fabricate).
    """
    failures = list(baseline_failures or [])
    if (args.min_model_coverage is None and args.min_accuracy is None
            and args.min_slice_accuracy is None and args.min_freshness_accuracy is None
            and not failures):
        freshness = result.get("freshness")
        freshness_passed = (
            freshness is None or freshness["passed"] == freshness["total"]
        )
        return 0 if result["passed"] == result["total"] and freshness_passed else 1
    if args.min_model_coverage is not None and result["model_coverage"] < args.min_model_coverage:
        failures.append(
            f"model_coverage={result['model_coverage']:.0%} < required {args.min_model_coverage:.0%}"
        )
    if args.min_accuracy is not None and result["accuracy"] < args.min_accuracy:
        failures.append(f"accuracy={result['accuracy']:.0%} < required {args.min_accuracy:.0%}")
    if args.min_slice_accuracy is not None:
        for name, metrics in sorted(result.get("slices", {}).items()):
            accuracy = float(metrics["accuracy"])
            if accuracy < args.min_slice_accuracy:
                failures.append(
                    f"slice {name} accuracy={accuracy:.0%} < required "
                    f"{args.min_slice_accuracy:.0%}"
                )
    if args.min_freshness_accuracy is not None:
        freshness = result.get("freshness", {})
        accuracy = float(freshness.get("accuracy", 0.0))
        coverage = float(freshness.get("model_coverage", 0.0))
        if accuracy < args.min_freshness_accuracy:
            failures.append(
                f"freshness accuracy={accuracy:.0%} < required "
                f"{args.min_freshness_accuracy:.0%}"
            )
        if coverage < args.min_freshness_accuracy:
            failures.append(
                f"freshness model_coverage={coverage:.0%} < required "
                f"{args.min_freshness_accuracy:.0%}"
            )
    for failure in failures:
        print(f"GATE FAIL: {failure}")
    return 1 if failures else 0


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    baseline: dict | None = None
    if args.baseline:
        # A regression baseline is an input, not a suggestion: an unreadable
        # file fails the run instead of silently skipping the comparison.
        try:
            baseline = json.loads(Path(args.baseline).read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            print(f"BASELINE FAIL: cannot read {args.baseline}: {error}", file=sys.stderr)
            return 2
        if not isinstance(baseline, dict):
            print("BASELINE FAIL: baseline report must be a JSON object", file=sys.stderr)
            return 2
    backend = _load_backend(args)
    if backend is None:
        # No model: report the skip, never a synthetic 0% or 100%. SCORECARD #1
        # ("tỉ lệ eval có model") reads 0 here — this run exercised no model.
        # Requesting a gate without a model fails instead: CI going green while
        # having graded nothing would be the exact dishonesty this script exists
        # to prevent.
        print("SKIP: no backend loaded — pass --model-path to grade a model.")
        print("model_coverage=0.00 (no backend; 0 of the golden set was model-graded)")
        gated = (args.min_model_coverage is not None or args.min_accuracy is not None
                 or args.min_slice_accuracy is not None
                 or args.min_freshness_accuracy is not None or baseline is not None)
        return 1 if gated else 0

    result = run_golden(lambda query: planner_run(query, backend))
    result["router"] = evaluate_router(backend)
    result["freshness"] = run_golden(
        lambda query: freshness_run(query, backend),
        cases=FRESHNESS_GOLDEN,
    )
    result["model"] = str(
        args.model_path or getattr(backend, "model_description", "loaded backend")
    )
    baseline_failures = (
        _baseline_failures(result, baseline, args.baseline_tolerance) if baseline else []
    )
    REPORT_PATH.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"model={result['model']}")
    router = result["router"]
    print(f"compiled routes={router['passed']}/{router['total']}, model calls={router['classification_calls']}")
    print(
        f"kind accuracy={result['accuracy']:.0%} "
        f"({result['passed']}/{result['total']}), "
        f"model_coverage={result['model_coverage']:.0%}, "
        f"p95_latency={result['p95_latency']:.3f}s"
    )
    print(
        f"freshness accuracy={result['freshness']['accuracy']:.0%} "
        f"({result['freshness']['passed']}/{result['freshness']['total']}), "
        f"model_coverage={result['freshness']['model_coverage']:.0%}, "
        f"p95_latency={result['freshness']['p95_latency']:.3f}s"
    )
    print(json.dumps(result["results"], ensure_ascii=False, indent=2))
    return _gate_exit(result, args, baseline_failures)


if __name__ == "__main__":
    raise SystemExit(main())
