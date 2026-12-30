"""LangGraph wiring builder — extracted from ``runner.py`` (ADR 0013).

The graph wiring was a wall of ten inner closures around one constructor call
inside ``_build_run_graph``. This module owns that wiring as a pure function of
its arguments: same run, same graph. The public entry point is
:func:`build_run_graph`, which takes the per-run context and returns a ready
to-invoke graph.
"""
from __future__ import annotations

import json
import logging
import threading
from collections.abc import Callable
from functools import partial
from typing import Any, cast

from ..domain.context_budget import (
    CONTEXT_COMPLETION_CAP,
    completion_token_budget,
    context_exhausted,
)
from ..domain.governance import has_sensitive_content, redact_value
from ..orchestration.answers import ANSWER_SCHEMA
from ..orchestration.state import CONTEXT_EXHAUSTED_MESSAGE
from ..ports import LLMRuntime
from ..tools.action_manifest import trace_tool_name, validate_action_params
from ..tools.tool_contract import RUNTIME_UNCONFIGURED_RESULT
from .deps import RunDeps

logger = logging.getLogger("ai_assistant.agents.graph_wiring")


def _streaming_response(
    messages: list[dict[str, Any]],
    current_temp: float,
    *,
    deps: RunDeps,
    session_id: str,
    event_sink: Callable[[dict[str, Any]], None] | None,
) -> str:
    """Generate one routed user response while publishing bounded deltas."""
    total_chars = sum(len(message.get("content", "")) for message in messages)
    estimated_tokens = int(total_chars / deps.chars_per_token)
    if context_exhausted(estimated_tokens, deps.llm_n_ctx):
        return CONTEXT_EXHAUSTED_MESSAGE
    max_tokens = min(
        CONTEXT_COMPLETION_CAP,
        completion_token_budget(deps.llm_n_ctx, estimated_tokens),
    )
    from .completion import streaming_text_completion

    def emit_delta(delta: str) -> None:
        if not delta:
            return
        if event_sink is not None:
            event_sink({
                "_stream_event": "delta",
                "message_id": session_id,
                "content": delta,
            })
        deps.lifecycle_notifier.stream_delta(task_id=session_id, delta=delta)

    llm_runtime = cast(LLMRuntime, deps.llm_runtime)
    with deps.span_fn(
        "agent.llm.response_stream", prompt_name="response",
        run_type="llm",
        trace_inputs={
            "estimated_tokens": estimated_tokens,
            "temperature": current_temp,
            "messages_count": len(messages),
        },
        trace_metadata={"max_tokens": max_tokens, "temperature": current_temp},
    ) as trace_context:
        answer = streaming_text_completion(
            messages,
            max_tokens,
            current_temp,
            llm_runtime,
            deps.backend_mode_fn,
            deps.openai_compatible_fn,
            deps.record_token_usage_fn,
            emit_delta,
            lambda: deps.task_coordinator.is_cancelled(session_id),
        )
        trace_context["outputs"] = {"answer_chars": len(answer), "streamed": True}
    return answer


def _resolve_action_id(generate_action_id_fn: Callable[[], str] | None) -> str:
    """Use the injected id factory, else the canonical generator."""
    from .ids import generate_action_id
    return generate_action_id_fn() if generate_action_id_fn else generate_action_id()


def _remote_dispatch(
    *,
    deps: RunDeps,
    delegation: Any,
    task: str,
    session_id: str,
    tool_name: str,
    params: dict[str, Any],
    approval_token: str,
) -> dict[str, Any]:
    """Egress policy, then the gateway gate, then the transport.

    The remote leg never reaches the local executor, so nothing about it is
    left to chance: a payload carrying a credential is refused outright —
    masking it would hand the peer a falsified payload to run, and sending it
    as-is would put the secret on the wire — and every other call clears the
    same validation, scope, classification and single-use approval grant the
    local path clears, spending that grant, before it leaves (ADR 0002/0010).
    """
    if has_sensitive_content(params):
        return {
            "success": False,
            "error_code": "data_policy_denied",
            "error": "Tham số nhạy cảm không được gửi đến agent A2A từ xa.",
        }
    gate = (deps.tool_gateway.preflight(tool_name, params, approval_token)
            if deps.tool_gateway is not None
            else dict(RUNTIME_UNCONFIGURED_RESULT))
    if not gate.get("success"):
        return gate
    traced_tool = trace_tool_name(tool_name, params)
    remote_payload = {"tool": tool_name, "parameters": params,
                      "session_id": session_id,
                      "idempotency_key": delegation.idempotency_key}
    trace_inputs = {"tool": traced_tool, "parameters": redact_value(params)}
    trace_metadata = {
        "session_id": session_id,
        "specialist": str(delegation.specialist),
        "tool_name": traced_tool,
    }
    with deps.span_fn(
        f"agent.a2a_delegate.{traced_tool}",
        run_type="tool",
        trace_inputs=trace_inputs,
        trace_metadata=trace_metadata,
        tool_name=traced_tool,
    ) as trace_context:
        result: dict[str, Any] = deps.a2a_router.route(
            delegation.specialist.value, task, remote_payload,
        )
        trace_context["outputs"] = {
            "source": result.get("source", "local"),
            "success": "error" not in result,
        }
    deps.audit_agent_fn("tool_transport", delegation, source=result.get("source", "local"))
    return result


def _execute_tool(
    *,
    deps: RunDeps,
    task: str,
    session_id: str,
    tool_name: str,
    params: dict[str, Any],
    tools_requiring_approval: set[str],
    approval_token: str,
    action_id_fn: Callable[[], str],
    delegate_fn: Callable[[str, dict[str, Any]], Any],
) -> dict[str, Any]:
    """Supervisor authorisation, UI-action canonicalisation, then one gateway call.

    ADR 0002/0003: ``ToolExecutionService`` is the only execution path, reached
    through the injected gateway. When no gateway is wired we surface a
    structured error instead of calling the registry directly and bypassing
    policy checks. The remote A2A leg is no exception: it clears the same
    gateway through :meth:`~ai_assistant.ports.ToolGateway.preflight` before
    dispatching, so validation, scope, classification and the approval grant
    cannot be skipped by leaving the process.
    """
    delegation = delegate_fn(tool_name, params)
    allowed, reason = deps.authorise_delegation_fn(delegation, tool_name in tools_requiring_approval)
    if not allowed:
        deps.audit_agent_fn("tool_denied", delegation, reason=reason)
        return {"error": reason or "Tool call denied by supervisor policy."}
    if tool_name == "application_action":
        canonical_params, error = validate_action_params(params)
        if error is not None or canonical_params is None:
            return {"error": error or "Invalid UI action parameters"}
        canonical_params["request_id"] = action_id_fn() or _resolve_action_id(None)
        params.clear()
        params.update(canonical_params)
    spec = deps.tool_registry.get(tool_name)
    if spec is None or spec.handler is None:
        return {"error": f"Tool không tồn tại hoặc không có handler: {tool_name}"}

    traced_tool = trace_tool_name(tool_name, params)
    import time
    tool_started = time.monotonic()
    if delegation.remote_endpoint and deps.a2a_router is not None:
        result = _remote_dispatch(deps=deps, delegation=delegation, task=task,
                                  session_id=session_id, tool_name=tool_name,
                                  params=params, approval_token=approval_token)
    else:
        with deps.span_fn(
            f"agent.tool.{traced_tool}",
            run_type="tool",
            trace_inputs={"tool": traced_tool, "params": redact_value(params)},
            trace_metadata={
                "session_id": session_id,
                "tool": traced_tool,
                "tool_name": traced_tool,
            },
            tool_name=traced_tool,
        ) as trace_context:
            if deps.tool_gateway is None:
                result = dict(RUNTIME_UNCONFIGURED_RESULT)
            else:
                result = (deps.tool_gateway.execute_approved(tool_name, params, approval_token)
                          if approval_token
                          else deps.tool_gateway.execute(tool_name, params))
            trace_context["outputs"] = {"success": "error" not in result}
    deps.audit_agent_fn("tool_completed", delegation, success="error" not in result)
    deps.record_tool_fn(tool_name, "error" not in result, time.monotonic() - tool_started)
    return result


def _action_id_factory(generate_action_id_fn: Callable[[], str] | None) -> Callable[[], str]:
    """Bind the injected id factory (or the canonical generator) into a callable."""
    def _action_id() -> str:
        return _resolve_action_id(generate_action_id_fn)
    return _action_id


def build_run_graph(
    *,
    deps: RunDeps,
    task: str,
    session_id: str,
    approval_token: str,
    action_id_fn: Callable[[], str],
    event_sink: Callable[[dict[str, Any]], None] | None,
) -> Any:
    """Bind per-run generation, approval, delegation and execution callbacks."""
    tool_registry = deps.tool_registry
    llm_runtime = cast(LLMRuntime, deps.llm_runtime)
    tools_requiring_approval = {spec.name for spec in tool_registry.get_all() if spec.requires_approval}

    def execute(tool_name: str, params: dict[str, Any]) -> dict[str, Any]:
        return _execute_tool(
            deps=deps, task=task, session_id=session_id, tool_name=tool_name, params=params,
            tools_requiring_approval=tools_requiring_approval,
            approval_token=approval_token, action_id_fn=action_id_fn,
            delegate_fn=_delegation_for,
        )

    _delegation_cache: dict[str, Any] = {}
    # Parallel branches (ADR 0044 §6) reach this cache concurrently: without
    # the lock, two branches of one group can both miss, both pay for the same
    # classification and overwrite each other's entry.
    _delegation_lock = threading.Lock()

    def _delegation_for(tool_name: str, params: dict[str, Any]) -> Any:
        """One supervisor classification per distinct call (review finding 14).

        Warm the cache before submitting parallel calls. The executor and
        verifier use the same delegation and idempotency key."""
        key = json.dumps({"tool": tool_name, "params": params},
                         ensure_ascii=False, sort_keys=True, default=str)
        with _delegation_lock:
            cached = _delegation_cache.get(key)
            if cached is None:
                cached = deps.delegate_fn(task, session_id, tool_name, params,
                                          prefer_code=False)
                _delegation_cache[key] = cached
        return cached

    def warm_delegations(calls: list[tuple[str, dict[str, Any]]]) -> None:
        """Classify a whole batch before it fans out (ADR 0044 §6).

        Branches then only read a warm entry; the sequential precompute also
        keeps the cost model of a group identical to the sequential path it
        replaces.
        """
        for tool_name, params in calls:
            _delegation_for(tool_name, params)

    def select_specialist(tool_name: str, params: dict[str, Any]) -> dict[str, Any]:
        delegation = _delegation_for(tool_name, params)
        deps.audit_agent_fn("tool_delegated", delegation)
        return {
            "specialist": str(delegation.specialist),
            "idempotency_key": delegation.idempotency_key,
            "remote_endpoint": delegation.remote_endpoint,
        }

    def verify_tool_result(tool_name: str, params: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
        delegation = _delegation_for(tool_name, params)
        verification = deps.verify_result_fn(delegation, result)
        deps.audit_agent_fn("tool_verified", delegation, **verification)
        return verification

    from .completion import PLANNER_JSON_SCHEMA, structured_completion

    def structured(prompt: str, schema: dict[str, Any], msgs: list[dict[str, Any]], temp: float) -> str:
        estimated = int(sum(len(m["content"]) for m in msgs) / deps.chars_per_token)
        if context_exhausted(estimated, deps.llm_n_ctx):
            return CONTEXT_EXHAUSTED_MESSAGE
        limit = min(2048 if prompt == "answers" else 512, completion_token_budget(deps.llm_n_ctx, estimated))
        with deps.span_fn(
            "agent.llm.completion", run_type="llm", prompt_name=prompt,
            trace_inputs={"messages_count": len(msgs)},
            trace_metadata={"max_tokens": limit, "temperature": temp},
        ) as trace_context:
            answer = structured_completion(
                msgs, limit, temp, schema, llm_runtime, deps.backend_mode_fn, deps.openai_compatible_fn,
            )
            trace_context["outputs"] = {"answer_chars": len(answer)}
            return answer

    return deps.local_agent_graph(
        complete=partial(_streaming_response, deps=deps, session_id=session_id, event_sink=event_sink),
        execute=execute,
        needs_approval=lambda tn: tn in tools_requiring_approval,
        max_parallel=deps.parallel_max,
        warm_delegations=warm_delegations,
        emit=event_sink,
        stream_event_sink=event_sink,
        select_specialist=select_specialist,
        verify_result=verify_tool_result,
        plan_complete=partial(structured, "plan", PLANNER_JSON_SCHEMA),
        batch_complete=partial(structured, "answers", ANSWER_SCHEMA),
        cancel_checker=lambda: deps.task_coordinator.is_cancelled(session_id),
        checkpointer=deps.checkpointer,
    )


__all__ = [
    "_action_id_factory",
    "_execute_tool",
    "_remote_dispatch",
    "build_run_graph",
]
