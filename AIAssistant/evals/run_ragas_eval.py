"""Full RAGAS 5-metric evaluation suite for AIAssistant.

Covers:
1. Context Precision (``IDBasedContextPrecision`` against production ``hybrid_retrieve``)
2. Context Recall (``IDBasedContextRecall`` against production ``hybrid_retrieve``)
3. Faithfulness (``Faithfulness`` with a configured judge LLM)
4. Response Relevancy (``ResponseRelevancy`` with a configured judge LLM + embeddings)
5. Answer correctness against the reference with the same judge and encoder.

Honesty contract (ADR 0015):
* Precision and recall use captured IDs for release evaluations and
  ``hybrid_retrieve`` with fixture rankings for offline regression.
* Faithfulness and relevancy run through the real RAGAS 0.4 metrics when a
  judge LLM (and embedding encoder for relevancy) is configured. Otherwise
  they are explicitly recorded as ``skipped`` (never fabricated).
* Passing ``--require-judge`` or an explicit judge-metric floor failure
  exits non-zero when those metrics were not measured.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import warnings
from dataclasses import dataclass
from importlib.metadata import version
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
EVAL_DIR = Path(__file__).resolve().parent
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))
if str(EVAL_DIR) not in sys.path:
    sys.path.insert(0, str(EVAL_DIR))

from eval_judge import (
    add_judge_arguments,
    baseline_failures,
    build_judge,
    build_ragas_embeddings,
    build_ragas_llm,
    read_baseline,
)
from production_checks import quality_failures

from ai_assistant.rag.domain import ChunkResult
from ai_assistant.rag.retrieval import hybrid_retrieve

CASES_PATH = EVAL_DIR / "ragas_cases.json"
REPORT_PATH = EVAL_DIR / "ragas_report.json"

_BAD_DATASET_ERROR = "RAGAS dataset must contain a non-empty 'cases' list"


@dataclass(frozen=True)
class RagasClasses:
    single_turn_sample: type[Any]
    precision_cls: type[Any]
    recall_cls: type[Any]
    faithfulness_cls: type[Any]
    relevancy_cls: type[Any]
    answer_correctness_cls: type[Any]


class _StubRetriever:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    def retrieve(self, _query: str) -> list[Any]:
        return [
            SimpleNamespace(
                node=SimpleNamespace(metadata={"chunk_index": int(row["id"])}),
                score=row.get("score"),
            )
            for row in self._rows
        ]


def _load_ragas() -> RagasClasses:
    from ragas import SingleTurnSample

    # RAGAS 0.4.3 emits a migration warning pointing to ``metrics.collections``
    # for ID-based classes even though that namespace does not export them.
    with warnings.catch_warnings():
        warnings.filterwarnings(
            "ignore",
            message=r"Importing (?:IDBasedContext(?:Precision|Recall)|Faithfulness|ResponseRelevancy|AnswerCorrectness).*",
            category=DeprecationWarning,
        )
        from ragas.metrics import (
            AnswerCorrectness,
            Faithfulness,
            IDBasedContextPrecision,
            IDBasedContextRecall,
            ResponseRelevancy,
        )

    return RagasClasses(
        single_turn_sample=SingleTurnSample,
        precision_cls=IDBasedContextPrecision,
        recall_cls=IDBasedContextRecall,
        faithfulness_cls=Faithfulness,
        relevancy_cls=ResponseRelevancy,
        answer_correctness_cls=AnswerCorrectness,
    )


def _run_retrieval(case: dict[str, Any]) -> list[int]:
    all_ids = (
        {int(row["id"]) for row in case["dense"]}
        | {int(chunk_id) for chunk_id in case["sparse"]}
        | {int(chunk_id) for chunk_id in case["reference_ids"]}
    )
    chunks = [
        ChunkResult(
            text=f"evaluation chunk {chunk_id}",
            source_path=f"eval/{chunk_id}",
            loader_type="eval",
            metadata={"chunk_index": chunk_id},
        )
        for chunk_id in range(max(all_ids) + 1)
    ]
    sparse_rows = [{"id": chunk_id, "score": None} for chunk_id in case["sparse"]]
    results = hybrid_retrieve(
        case["user_input"],
        None,
        _StubRetriever(case["dense"]),
        _StubRetriever(sparse_rows),
        chunks,
        similarity_threshold=0.30,
        final_k=int(case["result_k"]),
    )
    return [int(chunk.metadata["chunk_index"]) for chunk in results]


def _load_dataset(path: Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(raw, list):
        return raw, []
    if not isinstance(raw, dict) or not isinstance(raw.get("cases"), list) or not raw["cases"]:
        raise ValueError(_BAD_DATASET_ERROR)
    controls = raw.get("negative_controls") or []
    return list(raw["cases"]), list(controls)


async def _score_case(
    case: dict[str, Any],
    ragas_cls: RagasClasses,
    *,
    faithfulness_metric: Any | None,
    relevancy_metric: Any | None,
    answer_correctness_metric: Any | None = None,
) -> dict[str, Any]:
    retrieved = case["observed_ids"] if "observed_ids" in case else _run_retrieval(case)
    reference_ids = [int(chunk_id) for chunk_id in case["reference_ids"]]
    id_sample = ragas_cls.single_turn_sample(
        retrieved_context_ids=retrieved,
        reference_context_ids=reference_ids,
    )
    precision = float(await ragas_cls.precision_cls().single_turn_ascore(id_sample))
    recall = float(await ragas_cls.recall_cls().single_turn_ascore(id_sample))

    row: dict[str, Any] = {
        "name": case["name"],
        "lang": case.get("lang", "unknown"),
        "retrieved_ids": retrieved,
        "reference_ids": reference_ids,
        "context_precision": precision,
        "context_recall": recall,
        "faithfulness": None,
        "response_relevancy": None,
        "answer_correctness": None,
    }
    if faithfulness_metric is not None or relevancy_metric is not None or answer_correctness_metric is not None:
        text_sample = ragas_cls.single_turn_sample(
            user_input=case["user_input"],
            response=case["response"],
            retrieved_contexts=list(case["retrieved_contexts"]),
            reference=case.get("reference", ""),
        )
        if faithfulness_metric is not None:
            row["faithfulness"] = float(await faithfulness_metric.single_turn_ascore(text_sample))
        if relevancy_metric is not None:
            row["response_relevancy"] = float(await relevancy_metric.single_turn_ascore(text_sample))
        if answer_correctness_metric is not None and case.get("reference"):
            row["answer_correctness"] = float(await answer_correctness_metric.single_turn_ascore(text_sample))
    return row


async def _score_negative_controls(
    controls: list[dict[str, Any]],
    ragas_cls: RagasClasses,
    *,
    faithfulness_metric: Any | None,
    relevancy_metric: Any | None,
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for control in controls:
        kind = control.get("kind")
        metric = faithfulness_metric if kind == "faithfulness" else relevancy_metric
        if metric is None:
            results.append({"name": control["name"], "kind": kind, "status": "skipped", "passed": None})
            continue
        sample = ragas_cls.single_turn_sample(
            user_input=control["user_input"],
            response=control["response"],
            retrieved_contexts=list(control["retrieved_contexts"]),
        )
        score = float(await metric.single_turn_ascore(sample))
        ceiling = float(control.get("expect_below", 0.5))
        results.append({
            "name": control["name"],
            "kind": kind,
            "status": "measured",
            "score": score,
            "expect_below": ceiling,
            "passed": score < ceiling,
        })
    return results


def _mean_or_none(rows: list[dict[str, Any]], field: str) -> float | None:
    values = [float(row[field]) for row in rows if isinstance(row.get(field), (int, float))]
    if not values:
        return None
    return sum(values) / len(values)


def _summarize_by_lang(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    buckets: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        buckets.setdefault(str(row.get("lang", "unknown")), []).append(row)
    return {
        lang: {
            "count": len(items),
            "mean_context_precision": _mean_or_none(items, "context_precision"),
            "mean_context_recall": _mean_or_none(items, "context_recall"),
            "mean_faithfulness": _mean_or_none(items, "faithfulness"),
            "mean_response_relevancy": _mean_or_none(items, "response_relevancy"),
            "mean_answer_correctness": _mean_or_none(items, "answer_correctness"),
        }
        for lang, items in sorted(buckets.items())
    }


def _retrieval_failures(
    report: dict[str, Any], min_precision: float, min_recall: float,
    min_slice_precision: float, min_slice_recall: float,
) -> list[str]:
    failures: list[str] = []
    precision = report.get("mean_context_precision")
    recall = report.get("mean_context_recall")

    if not isinstance(precision, (int, float)) or float(precision) < min_precision:
        failures.append(f"mean_context_precision={precision} < required {min_precision}")
    if not isinstance(recall, (int, float)) or float(recall) < min_recall:
        failures.append(f"mean_context_recall={recall} < required {min_recall}")

    failures.extend(_slice_failures(report, min_slice_precision, min_slice_recall))
    return failures


def _slice_failures(report: dict[str, Any], min_slice_precision: float, min_slice_recall: float) -> list[str]:
    failures = []
    for lang, stats in (report.get("by_lang") or {}).items():
        s_prec = stats.get("mean_context_precision")
        s_rec = stats.get("mean_context_recall")
        if isinstance(s_prec, (int, float)) and float(s_prec) < min_slice_precision:
            failures.append(
                f"lang={lang} mean_context_precision={float(s_prec):.4f} < required {min_slice_precision}"
            )
        if isinstance(s_rec, (int, float)) and float(s_rec) < min_slice_recall:
            failures.append(
                f"lang={lang} mean_context_recall={float(s_rec):.4f} < required {min_slice_recall}"
            )

    return failures


def gate_passes(
    report: dict[str, Any], *, min_precision: float, min_recall: float, min_faithfulness: float,
    min_relevancy: float, require_judge: bool, min_answer_correctness: float = 0.75,
    min_slice_precision: float = 0.85, min_slice_recall: float = 0.90,
) -> tuple[bool, list[str]]:
    failures = _retrieval_failures(report, min_precision, min_recall, min_slice_precision, min_slice_recall)
    faithfulness = report.get("mean_faithfulness")
    relevancy = report.get("mean_response_relevancy")
    answer_correctness = report.get("mean_answer_correctness")
    if faithfulness is None:
        if require_judge:
            failures.append("faithfulness skipped while --require-judge is set")
    elif float(faithfulness) < min_faithfulness:
        failures.append(f"mean_faithfulness={faithfulness:.4f} < required {min_faithfulness}")

    if relevancy is None:
        if require_judge:
            failures.append("response_relevancy skipped while --require-judge is set")
    elif float(relevancy) < min_relevancy:
        failures.append(f"mean_response_relevancy={relevancy:.4f} < required {min_relevancy}")

    if require_judge and answer_correctness is None:
        failures.append("answer_correctness skipped while --require-judge is set")
    if isinstance(answer_correctness, (int, float)) and float(answer_correctness) < min_answer_correctness:
        failures.append(
            f"mean_answer_correctness={float(answer_correctness):.4f} < required {min_answer_correctness}"
        )

    for control in report.get("negative_controls", []):
        if control.get("status") == "measured" and not control.get("passed"):
            failures.append(
                f"negative control {control['name']} scored {control.get('score')} "
                f"(expected < {control.get('expect_below')})"
            )
    return not failures, failures


async def _run(args: argparse.Namespace) -> dict[str, Any]:
    ragas_cls = _load_ragas()
    cases, controls = _load_dataset(Path(args.cases))
    judge = build_judge(args)

    faithfulness_metric: Any | None = None
    relevancy_metric: Any | None = None
    answer_correctness_metric: Any | None = None
    relevancy_skip_reason = ""
    embed_model = str(args.embedding_model or "").strip()
    strictness = max(1, int(args.relevancy_strictness))
    if judge is not None:
        ragas_llm = build_ragas_llm(judge)
        faithfulness_metric = ragas_cls.faithfulness_cls(llm=ragas_llm)
        if embed_model:
            from ragas.run_config import RunConfig

            ragas_embeddings = build_ragas_embeddings(embed_model)
            relevancy_metric = ragas_cls.relevancy_cls(
                llm=ragas_llm,
                embeddings=ragas_embeddings,
                strictness=strictness,
            )
            answer_correctness_metric = ragas_cls.answer_correctness_cls(
                llm=ragas_llm,
                embeddings=ragas_embeddings,
            )
            # Calling single_turn_ascore directly skips ragas.evaluate's setup.
            # AnswerCorrectness builds its AnswerSimilarity scorer only in init.
            config = RunConfig(max_retries=2)
            ragas_embeddings.set_run_config(config)
            answer_correctness_metric.init(config)
            prompt = getattr(relevancy_metric, "question_generation", None)
            base_instruction = getattr(prompt, "instruction", "")
            if prompt is not None and isinstance(base_instruction, str):
                prompt.instruction = (
                    f"{base_instruction}. "
                    "Generate the question in the EXACT same language as the answer "
                    "(e.g., Vietnamese for a Vietnamese answer, English for an English answer) "
                    "and summarize the main purpose of the answer."
                )
        else:
            relevancy_skip_reason = "no --embedding-model configured"
    else:
        relevancy_skip_reason = "no judge LLM configured"

    rows = [
        await _score_case(
            case,
            ragas_cls,
            faithfulness_metric=faithfulness_metric,
            relevancy_metric=relevancy_metric,
            answer_correctness_metric=answer_correctness_metric,
        )
        for case in cases
    ]
    control_rows = await _score_negative_controls(
        controls,
        ragas_cls,
        faithfulness_metric=faithfulness_metric,
        relevancy_metric=relevancy_metric,
    )
    return {
        "frameworks": {"ragas": version("ragas")},
        "judge_mode": judge.name if judge is not None else "none (offline)",
        "config": {
            "relevancy_strictness": strictness,
            "embedding_model": embed_model or None,
        },
        "total": len(rows),
        "metrics_status": {
            "context_precision": "measured",
            "context_recall": "measured",
            "faithfulness": "measured" if faithfulness_metric is not None else "skipped (no judge LLM configured)",
            "response_relevancy": "measured" if relevancy_metric is not None else f"skipped ({relevancy_skip_reason})",
            "answer_correctness": "measured" if answer_correctness_metric is not None else f"skipped ({relevancy_skip_reason})",
        },
        "mean_context_precision": _mean_or_none(rows, "context_precision"),
        "mean_context_recall": _mean_or_none(rows, "context_recall"),
        "mean_faithfulness": _mean_or_none(rows, "faithfulness"),
        "mean_response_relevancy": _mean_or_none(rows, "response_relevancy"),
        "mean_answer_correctness": _mean_or_none(rows, "answer_correctness"),
        "by_lang": _summarize_by_lang(rows),
        "thresholds": {
            "context_precision": args.min_precision,
            "context_recall": args.min_recall,
            "faithfulness": args.min_faithfulness,
            "response_relevancy": args.min_relevancy,
            "answer_correctness": args.min_answer_correctness,
            "slice_precision": args.min_slice_precision,
            "slice_recall": args.min_slice_recall,
            "require_judge": bool(args.require_judge),
        },
        "cases": rows,
        "negative_controls": control_rows,
    }


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", default=str(CASES_PATH), help="Path to RAGAS JSON dataset.")
    parser.add_argument("--output", default=str(REPORT_PATH), help="Path to write JSON report.")
    parser.add_argument("--min-precision", type=float, default=0.90)
    parser.add_argument("--min-recall", type=float, default=0.95)
    parser.add_argument("--min-faithfulness", type=float, default=0.85)
    parser.add_argument("--min-relevancy", type=float, default=0.80)
    parser.add_argument("--min-answer-correctness", type=float, default=0.75)
    parser.add_argument("--min-slice-precision", type=float, default=0.85)
    parser.add_argument("--min-slice-recall", type=float, default=0.90)
    parser.add_argument(
        "--relevancy-strictness",
        type=int,
        default=3,
        help="Number of reverse-generated questions per sample for ResponseRelevancy (default 3).",
    )
    parser.add_argument("--baseline", default="", help="Prior JSON report for regression gating.")
    parser.add_argument("--baseline-tolerance", type=float, default=0.05)
    add_judge_arguments(parser)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    baseline: dict[str, Any] | None = None
    if args.baseline:
        try:
            baseline = read_baseline(args.baseline)
        except (OSError, ValueError, TypeError) as exc:
            print(f"BASELINE FAIL: {exc}", file=sys.stderr)
            return 2
    try:
        report = asyncio.run(_run(args))
    except (ImportError, ValueError, RuntimeError) as exc:
        print(f"RAGAS eval failed to run: {exc}", file=sys.stderr)
        return 2

    passed, failures = gate_passes(
        report,
        min_precision=args.min_precision,
        min_recall=args.min_recall,
        min_faithfulness=args.min_faithfulness,
        min_relevancy=args.min_relevancy,
        require_judge=args.require_judge,
        min_answer_correctness=args.min_answer_correctness,
        min_slice_precision=args.min_slice_precision,
        min_slice_recall=args.min_slice_recall,
    )
    failures.extend(quality_failures(report, tuple(report["metrics_status"]), args.require_judge))
    passed = passed and not failures
    if baseline is not None:
        reg_failures = baseline_failures(
            report,
            baseline,
            (
                "mean_context_precision",
                "mean_context_recall",
                "mean_faithfulness",
                "mean_response_relevancy",
                "mean_answer_correctness",
            ),
            args.baseline_tolerance,
        )
        failures.extend(reg_failures)
        passed = passed and not reg_failures

    report["passed"] = passed
    report["failures"] = failures
    Path(args.output).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if failures:
        for failure in failures:
            print(f"GATE FAIL: {failure}", file=sys.stderr)
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
