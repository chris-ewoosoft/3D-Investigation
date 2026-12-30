"""Bounded execution for the scheduler, with ordered results and isolated tracing."""
from __future__ import annotations

import contextvars
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Callable, cast

from ai_assistant.config.logging import get_agent_logger
from ai_assistant.domain.governance import redact_value
from ai_assistant.domain.parallel import PARALLEL_MAX_DEFAULT
from ai_assistant.domain.tools import describe_tool_result
from ai_assistant.observability import span

from ..state import Executor, VerifyResult

logger = get_agent_logger("tool")


@dataclass
class ToolContext:
    """Dependencies for one invocation of the scheduler."""

    execute: Executor
    verify_result: VerifyResult | None
    cancel_checker: Callable[[], bool]
    #: Precompute the supervisor delegation of a group's calls, in the
    #: dispatching thread, so branches only read a warm cache (ADR 0044 §6).
    warm_delegations: Callable[[list[tuple[str, dict[str, Any]]]], None] | None = None
    #: Fan-out width for one group; ``<= 1`` keeps the sequential path.
    max_parallel: int = PARALLEL_MAX_DEFAULT


def _execute_one(ctx: ToolContext, tool_name: str,
                 params: dict[str, Any]) -> dict[str, Any]:
    """Run one call, containing its failure and logging only its shape.

    Shared by the sequential path and every batch branch: an exception becomes
    ``{"error": ...}`` (a branch that explodes must not kill the group, and the
    circuit breaker must be able to see the failure), and ADR 0032 keeps the
    log to the *shape* of what the tool returned.
    """
    logger.info("[NODE: tool] Thực thi: %s, params: %s", tool_name, str(redact_value(params))[:200])
    logger.debug("\n--- [LOG: TOOL NODE] Thuc thi: %s ---", tool_name)
    try:
        result = ctx.execute(tool_name, params)
        summary = describe_tool_result(result)
    except Exception as error:
        result = {"error": f"Tool exception: {error}"}
        logger.exception("[NODE: tool] Exception khi thực thi '%s'", tool_name)
        logger.debug("[LOG: TOOL NODE] Loi: %s", describe_tool_result(result))
        return result
    logger.info("[NODE: tool] Kết quả: %s", summary)
    logger.debug("[LOG: TOOL NODE] Ket qua: %s", summary)
    return result


def _run_batch(ctx: ToolContext, calls: list[tuple[str, dict[str, Any]]]) -> list[dict[str, Any]]:
    """Execute the group concurrently, one bounded branch per member.

    The cancel gate runs in the dispatching thread, in group order, so *which*
    branches start is deterministic; every submitted branch is joined before
    this returns, so no thread outlives the state update. Each branch runs in
    a copy of the caller's context (``traceparent``/OTel context follows its
    own branch) and through the same executor the sequential path uses — there
    is no second gateway and no second executor.
    """
    if ctx.warm_delegations is not None:
        ctx.warm_delegations(calls)
    results: list[dict[str, Any] | None] = [None] * len(calls)
    cancelled = False
    with span(
        "agent.tool_batch",
        trace_inputs={"branches": len(calls), "calls": [c[0] for c in calls]},
        trace_metadata={"branches": len(calls)},
    ) as trace_context:
        pool = ThreadPoolExecutor(max_workers=min(ctx.max_parallel, len(calls)))
        futures: dict[int, Any] = {}
        try:
            for index, (name, params) in enumerate(calls):
                if ctx.cancel_checker():
                    cancelled = True
                    results[index] = {"error": "Tool batch branch cancelled."}
                    continue
                branch_context = contextvars.copy_context()
                futures[index] = pool.submit(branch_context.run, _execute_one, ctx, name, params)
            for index, future in futures.items():
                results[index] = future.result()
        finally:
            pool.shutdown(wait=True)
        cast(dict[str, Any], trace_context)["outputs"] = {
            "cancelled": cancelled,
            "failed_branches": sum(
                1 for result in results if isinstance(result, dict) and "error" in result
            ),
            "result_summaries": [
                describe_tool_result(result) for result in results if isinstance(result, dict)
            ],
        }
    return cast(list[dict[str, Any]], results)
