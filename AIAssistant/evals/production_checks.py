"""Checks shared by release evaluation and SDK-free tests."""
import math
from typing import Any


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def valid_score(value: Any) -> bool:
    return type(value) in (int, float) and 0 <= value <= 1


def quality_failures(report: dict, metrics: tuple[str, ...], strict: bool) -> list[str]:
    errors = []
    rows = report["cases"]
    for metric in metrics:
        floor = report["thresholds"][metric]
        if not valid_score(floor):
            errors.append(f"invalid threshold: {metric}")
            continue
        if not strict and report["metrics_status"][metric].startswith("skipped"):
            continue
        if not rows or not all(valid_score(row.get(metric)) for row in rows):
            errors.append(f"missing or invalid score: {metric}")
            continue
        if strict:
            for lang in ("vi", "en"):
                values = [row[metric] for row in rows if row["lang"] == lang]
                limit = report["thresholds"].get("slice_" + metric.removeprefix("context_"), floor)
                if not values or not valid_score(limit) or sum(values) / len(values) < limit:
                    errors.append(f"{lang}: missing or below floor for {metric}")
    controls = report["negative_controls"]
    if strict and not controls:
        errors.append("missing negative controls")
    for control in controls:
        if control["status"] == "measured":
            # Relevancy is cosine similarity and can be negative for unrelated answers.
            score = control["score"]
            valid = (type(score) in (int, float) and -1 <= score <= 1
                     if control.get("kind") == "relevancy" else valid_score(score))
            if not valid or not valid_score(control["expect_below"]):
                errors.append(f"invalid control: {control['name']}")
        elif strict:
            errors.append(f"skipped control: {control['name']}")
    return errors


def observations(dataset: dict, captured: list, suite: str, budget_ms: float) -> dict:
    """Join by immutable case name. Never take expectations or thresholds from a trace."""
    cases = dataset["cases"]
    indexed = {row["name"]: row for row in captured}
    require(len(captured) == len(indexed) == len(cases) and
            set(indexed) == {case["name"] for case in cases}, f"{suite}: incomplete or duplicate cases")
    times = []
    for case in cases:
        row = indexed[case["name"]]
        latency = row["latency_ms"]
        require(type(latency) in (int, float) and math.isfinite(latency) and latency > 0, "invalid latency")
        times.append(latency)
        if suite == "ragas":
            ids = row["retrieved_ids"]
            contexts = row["retrieved_contexts"]
            require(isinstance(ids, list) and all(type(i) is int for i in ids)
                    and isinstance(contexts, list) and len(set(ids)) == len(ids) == len(contexts)
                    and 0 < len(ids) <= case["result_k"]
                    and all(isinstance(c, str) and c.strip() for c in contexts), "invalid retrieval evidence")
            case.update(observed_ids=ids, retrieved_contexts=contexts)
            field = "response"
        else:
            calls = row["tools_called"]
            require(isinstance(calls, list) and all(isinstance(call, dict) and isinstance(call.get("name"), str)
                    and isinstance(call.get("input_parameters"), dict) for call in calls), "invalid tool trace")
            case["tools_called"] = calls
            field = "actual_output"
        require(isinstance(row[field], str) and bool(row[field].strip()), "empty output")
        case[field] = row[field]
    p95 = sorted(times)[math.ceil(len(times) * 0.95) - 1]
    require(0 < budget_ms < math.inf and p95 <= budget_ms, f"{suite}: p95 {p95} exceeds {budget_ms} ms")
    return {"count": len(times), "mean": sum(times) / len(times), "p95": p95, "max": max(times)}


def native_stats(report: dict, expected: set[str]) -> dict:
    results = report["results"]
    stats = results["stats"]
    rows = results["results"]
    require(bool(expected) and len(rows) == len(expected) == stats["successes"]
            and stats["failures"] == stats["errors"] == 0, "Promptfoo incomplete or failed")
    require(all(row["success"] is True and not row.get("error") for row in rows)
            and {row["vars"]["id"] for row in rows} == expected, "Promptfoo failed or mismatched probes")
    return {key: stats[key] for key in ("successes", "failures", "errors")}
