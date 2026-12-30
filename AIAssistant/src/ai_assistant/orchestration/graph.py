"""LangGraph orchestration graph for 3D-Reconstruction AI Assistant.

The scheduler validates four kinds of actions and resumes Qt acknowledgements.
This module owns the topology but does **not**
import LangGraph directly.  The framework dependency is confined to
``internal/langgraph_engine.py`` (ADR 0003/0012); this module
reaches the engine through :class:`LangGraphEngine`, so swapping
the framework or running a mock engine in tests never touches this file.
"""
from __future__ import annotations

import json
import logging
import threading
from collections.abc import Callable
from contextvars import ContextVar
from typing import Any, cast

from ai_assistant.domain.governance import redact_value
from ai_assistant.domain.parallel import PARALLEL_MAX_DEFAULT
from ai_assistant.internal.langgraph_engine import (
    END,
    START,
    CompiledGraph,
    LangGraphEngine,
)
from ai_assistant.observability import span
from ai_assistant.tools.action_manifest import trace_tool_name

from .helpers import completed_plan_steps, current_user_request
from .intents import DIRECT, MAX_ACTIONS
from .nodes import ToolContext
from .state import (
    AgentState,
    Completion,
    Executor,
    NeedsApproval,
    SelectSpecialist,
    Step,
    StepType,
    VerifyResult,
    has_step_type,
)
from .workflow import Workflow

logger = logging.getLogger("ai_assistant.orchestration.graph")

_TRACE_TEXT_LIMIT = 4_000
_TRACE_COLLECTION_LIMIT = 50


def _bound_trace_value(value: Any) -> Any:
    """Keep trace payloads readable and bounded after governance redaction."""
    if isinstance(value, str):
        if len(value) <= _TRACE_TEXT_LIMIT:
            return value
        return value[:_TRACE_TEXT_LIMIT] + "... [truncated]"
    if isinstance(value, dict):
        items = list(value.items())
        bounded = {
            str(key): _bound_trace_value(item)
            for key, item in items[:_TRACE_COLLECTION_LIMIT]
        }
        if len(items) > _TRACE_COLLECTION_LIMIT:
            bounded["_trace_truncated_items"] = len(items) - _TRACE_COLLECTION_LIMIT
        return bounded
    if isinstance(value, list):
        bounded_list = [_bound_trace_value(item) for item in value[:_TRACE_COLLECTION_LIMIT]]
        if len(value) > _TRACE_COLLECTION_LIMIT:
            bounded_list.append({"_trace_truncated_items": len(value) - _TRACE_COLLECTION_LIMIT})
        return bounded_list
    return value


def _trace_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Apply the shared secret/PII policy and trace-specific size limits."""
    return cast(dict[str, Any], _bound_trace_value(redact_value(payload)))


def _first_user_request(state: AgentState) -> str:
    return current_user_request(state)


def _last_step(steps: list[Step], step_type: StepType, tool_name: str = "") -> Step | None:
    return next(
        (step for step in reversed(steps)
         if has_step_type(step, step_type)
         and (not tool_name or step.get("tool") == tool_name)),
        None,
    )


def _add_plan_trace_inputs(
    inputs: dict[str, Any], state: AgentState, messages: list[dict[str, str]], user_request: str,
) -> None:
    inputs["user_request"] = user_request
    inputs["message_count"] = len(messages)
    if state.get("prior_plan"):
        inputs["prior_plan"] = state.get("prior_plan")


def _add_response_trace_inputs(
    inputs: dict[str, Any], steps: list[Step], messages: list[dict[str, str]], user_request: str,
) -> None:
    inputs["user_request"] = user_request
    inputs["recent_messages"] = messages[-8:]
    inputs["message_count"] = len(messages)
    last_observation = _last_step(steps, "tool_result")
    last_reflection = _last_step(steps, "reflection")
    if last_observation:
        inputs["last_observation"] = last_observation
    if last_reflection:
        inputs["last_reflection"] = last_reflection


def _traced_step(step: Step, details: Any) -> Step:
    """Copy a step with its tool identity qualified for trace payloads."""
    traced = dict(step)
    traced["tool"] = trace_tool_name(str(traced.get("tool") or ""), details)
    return cast(Step, traced)


def _add_tool_trace_inputs(
    inputs: dict[str, Any], steps: list[Step], tool_name: str, tool_params: dict[str, Any],
) -> None:
    call_steps = [step for step in steps if has_step_type(step, "tool_call")]
    result_count = sum(1 for step in steps if has_step_type(step, "tool_result"))
    inputs["tool_calls"] = [
        _traced_step(step, step.get("params"))
        for step in call_steps[result_count:]
    ]
    if tool_name:
        inputs["tool_name"] = trace_tool_name(tool_name, tool_params)
    if tool_params:
        inputs["tool_params"] = tool_params


def _add_ack_trace_inputs(
    inputs: dict[str, Any], steps: list[Step], tool_name: str, user_request: str,
) -> None:
    inputs["user_request"] = user_request
    last_call = _last_step(steps, "tool_call", tool_name)
    last_result = _last_step(steps, "tool_result", tool_name)
    last_verification = _last_step(steps, "verification", tool_name)
    call_params = last_call.get("params") if last_call else None
    if tool_name:
        inputs["tool_name"] = trace_tool_name(tool_name, call_params)
    if last_call:
        inputs["tool_call"] = _traced_step(last_call, call_params)
    if last_result:
        inputs["tool_result"] = _traced_step(last_result, last_result.get("result"))
    if last_verification:
        inputs["verification"] = _traced_step(last_verification, call_params)


def _build_node_trace_inputs(
    name: str,
    state: AgentState,
    plan: list[str],
    current_step: str | None,
    current_step_index: int | None,
    done_count: int,
    tool_name: str,
    tool_params: dict[str, Any],
) -> dict[str, Any]:
    steps = list(state.get("steps") or [])
    messages = list(state.get("messages") or [])
    user_request = _first_user_request(state)
    inputs: dict[str, Any] = {
        "node": name,
        "iteration": state.get("iteration", 0),
        "routing_plan": state.get("routing_plan", ""),
        "specialist": state.get("routing_plan") or "supervisor",
        "done": state.get("done", False),
    }
    if plan:
        inputs["plan_id"] = (state.get("plan_spec") or {}).get("plan_id", "")
        inputs["plan"] = plan
        inputs["current_step"] = current_step
        inputs["current_step_index"] = current_step_index
        inputs["completed_plan_steps"] = done_count
        inputs["total_plan_steps"] = len(plan)

    if name == "route":
        _add_plan_trace_inputs(inputs, state, messages, user_request)
    elif name == "build_plan":
        inputs["user_request"] = user_request
        if state.get("plan_spec"):
            inputs["plan_spec"] = state.get("plan_spec")
    elif name == "respond":
        _add_response_trace_inputs(inputs, steps, messages, user_request)
    elif name == "execute":
        _add_tool_trace_inputs(inputs, steps, tool_name, tool_params)
    elif name == "await_ack":
        _add_ack_trace_inputs(inputs, steps, tool_name, user_request)
    return _trace_payload(inputs)


def _trace_plan_outputs(result: dict[str, Any], outputs: dict[str, Any]) -> None:
    gen_plan = result.get("plan")
    outputs["plan"] = gen_plan
    outputs["plan_verified"] = result.get("plan_verified", False)
    plan_spec = result.get("plan_spec")
    if plan_spec:
        outputs["plan_spec"] = plan_spec
    if gen_plan:
        outputs["plan_step_count"] = len(gen_plan)


def _trace_answer_outputs(
    result: dict[str, Any],
    new_steps: list[Step],
    plan: list[str],
    outputs: dict[str, Any],
) -> None:
    tool_call_steps = [step for step in new_steps if has_step_type(step, "tool_call")]
    step_answer_step = next((s for s in reversed(new_steps) if has_step_type(s, "step_answer")), None)
    final_answer_step = next((s for s in reversed(new_steps) if has_step_type(s, "final_answer")), None)

    if tool_call_steps:
        calls: list[dict[str, Any]] = []
        for tool_call_step in tool_call_steps:
            tc_info: dict[str, Any] = {
                "tool": trace_tool_name(str(tool_call_step.get("tool") or ""),
                                       tool_call_step.get("params")),
                "params": tool_call_step.get("params"),
            }
            if "plan_step_index" in tool_call_step:
                idx = tool_call_step.get("plan_step_index")
                tc_info["plan_step_index"] = idx
                if plan and isinstance(idx, int) and 0 <= idx < len(plan):
                    tc_info["step"] = plan[idx]
            calls.append(tc_info)
        outputs["tool_calls"] = calls
    if result.get("pending_tool"):
        outputs["decision"] = "pending_tool"
        outputs["pending_tool"] = result.get("pending_tool")
    elif tool_call_steps:
        outputs["decision"] = "tool_call"
    elif step_answer_step:
        outputs["decision"] = "step_answer"
        outputs["step_answer"] = step_answer_step.get("content")
    elif final_answer_step:
        outputs["decision"] = "final_answer"
        outputs["final_answer"] = final_answer_step.get("content")


def _trace_tool_outputs(
    result: dict[str, Any],
    new_steps: list[Step],
    outputs: dict[str, Any],
) -> None:
    tool_res_steps = [step for step in new_steps if has_step_type(step, "tool_result")]
    if tool_res_steps:
        tool_results: list[dict[str, Any]] = [
            {
                "tool": trace_tool_name(str(step.get("tool") or ""), step.get("result")),
                "result": step.get("result", {}),
                "success": (
                    "error" not in (step.get("result") or {})
                    and bool(step.get("success", True))
                ),
                "plan_step_index": step.get("plan_step_index"),
                "batch_id": step.get("batch_id"),
            }
            for step in tool_res_steps
        ]
        outputs["tool_results"] = tool_results
        outputs["success"] = all(item["success"] for item in tool_results)
        if len(tool_results) == 1:
            outputs["tool_name"] = tool_results[0]["tool"]
            outputs["tool_result"] = tool_results[0]["result"]
    elif result.get("pending_tool"):
        pending = result["pending_tool"]
        status = "pending_ui_action" if pending.get("ui_ack") else "pending_approval"
        outputs["pending_status"] = status
        outputs["pending_tool"] = pending


def _trace_ack_outputs(
    new_steps: list[Step],
    outputs: dict[str, Any],
) -> None:
    reflect_step = next((s for s in reversed(new_steps) if has_step_type(s, "reflection")), None)
    if reflect_step:
        ref_res = reflect_step.get("result") or reflect_step.get("critique")
        outputs["reflection"] = ref_res


def _build_node_trace_outputs(
    name: str,
    result: dict[str, Any],
    state: AgentState,
    plan: list[str],
) -> dict[str, Any]:
    steps_before = list(state.get("steps") or [])
    messages_before = list(state.get("messages") or [])
    new_steps = [s for s in result.get("steps", [])[len(steps_before):]] if result.get("steps") else []
    new_messages = (
        result.get("messages", [])[len(messages_before):]
        if result.get("messages") else []
    )
    outputs: dict[str, Any] = {
        "node": name,
        "done": result.get("done", state.get("done", False)),
        "state_update": {
            key: value for key, value in result.items()
            if key not in {"steps", "messages", "plan_spec"}
        },
        "new_steps": new_steps,
        "new_messages": new_messages,
        "new_step_count": len(new_steps),
    }
    if name in {"route", "build_plan"}:
        _trace_plan_outputs(result, outputs)
    elif name == "respond":
        _trace_answer_outputs(result, new_steps, plan, outputs)
    elif name == "execute":
        _trace_answer_outputs(result, new_steps, plan, outputs)
        _trace_tool_outputs(result, new_steps, outputs)
    elif name == "await_ack":
        _trace_ack_outputs(new_steps, outputs)
    return _trace_payload(outputs)


_Handler = Callable[[AgentState], dict[str, Any]]
_active_nodes: ContextVar[dict[str, _Handler]] = ContextVar("agent_run_nodes")
_topology_lock = threading.Lock()
_topology: tuple[Any, CompiledGraph[AgentState]] | None = None


def _dispatch(name: str) -> _Handler:
    def invoke(state: AgentState) -> dict[str, Any]:
        return _active_nodes.get()[name](state)
    return invoke


class LocalAgentGraph:
    """Bounded intent graph. Desktop resumes always enter through await_ack."""

    def __init__(
        self,
        complete: Completion,
        execute: Executor,
        needs_approval: NeedsApproval,
        emit: Callable[[dict[str, Any]], None] | None = None,
        stream_event_sink: Callable[[dict[str, Any]], None] | None = None,
        select_specialist: SelectSpecialist | None = None,
        verify_result: VerifyResult | None = None,
        plan_complete: Completion | None = None,
        response_stream_complete: Completion | None = None,
        cancel_checker: Callable[[], bool] | None = None,
        # Concurrent retrieval. Approval-gated calls always run individually.
        max_parallel: int = PARALLEL_MAX_DEFAULT,
        warm_delegations: Callable[[list[tuple[str, dict[str, Any]]]], None] | None = None,
        # Persistence is an adapter concern: the composition root injects the
        # checkpointer (see bootstrap). ``None`` runs stateless, which is what
        # tests and single-shot runs want.
        checkpointer: Any | None = None,
        batch_complete: Completion | None = None,
    ) -> None:
        self._complete = complete
        self._execute = execute
        self._needs_approval = needs_approval
        self._emit = emit
        self._stream_event_sink = stream_event_sink
        self._select_specialist = select_specialist
        self._verify_result = verify_result
        self._plan_complete = plan_complete or complete
        self._response_stream_complete = response_stream_complete
        self._cancel_checker = cancel_checker or (lambda: False)
        self._max_parallel = max_parallel
        self._warm_delegations = warm_delegations
        self._emitted_steps = 0
        self._batch_complete = batch_complete or complete
        self._checkpointer = checkpointer
        self._handlers = self._nodes()
        self._graph = self._compiled(checkpointer)

    def _traced(self, name: str, handler: Callable[[AgentState], dict[str, Any]]) -> Callable[[AgentState], dict[str, Any]]:
        def invoke(state: AgentState) -> dict[str, Any]:
            iteration = state.get("iteration", 0)
            specialist = state.get("routing_plan") or "supervisor"
            plan = list(state.get("plan") or [])
            steps_before = list(state.get("steps") or [])

            done_count = completed_plan_steps(steps_before, plan) if plan else 0
            current_step = plan[done_count] if plan and done_count < len(plan) else None
            current_step_index = done_count if plan and done_count < len(plan) else None

            last_tool_call = next((s for s in reversed(steps_before) if has_step_type(s, "tool_call")), None)
            tool_name = last_tool_call.get("tool", "") if last_tool_call else ""
            tool_params = last_tool_call.get("params", {}) if last_tool_call else {}
            ready = state.get("ready", [])
            if name == "execute" and ready:
                action = (state.get("plan_spec") or {})["actions"][ready[0]]
                current_step, current_step_index = action["text"], ready[0]
                tool_name, tool_params = action["tool"], action["params"]

            trace_metadata: dict[str, Any] = {
                "case": state.get("case", ""),
                "plan_id": (state.get("plan_spec") or {}).get("plan_id", ""),
                "ready_steps": ready,
                "iteration": iteration,
                "routing_plan": state.get("routing_plan", ""),
                "specialist": specialist,
                "node": name,
            }
            if plan:
                trace_metadata["plan"] = json.dumps(plan, ensure_ascii=False)[:500]
                if current_step is not None:
                    trace_metadata["current_step"] = str(current_step)
                    trace_metadata["current_step_index"] = current_step_index
            if tool_name:
                trace_metadata["tool_name"] = trace_tool_name(tool_name, tool_params)
            trace_metadata = _trace_payload(trace_metadata)

            trace_inputs = _build_node_trace_inputs(
                name=name, state=state, plan=plan,
                current_step=current_step, current_step_index=current_step_index,
                done_count=done_count, tool_name=tool_name, tool_params=tool_params,
            )

            if self._stream_event_sink:
                self._stream_event_sink({
                    "_stream_event": "status",
                    "node": name,
                    "phase": "started",
                    "iteration": iteration,
                })

            with span(
                f"agent.{name}",
                trace_inputs=trace_inputs,
                trace_metadata=trace_metadata,
                **trace_metadata,
            ) as trace_context:
                result = handler(state)
                if trace_context is not None:
                    trace_context["outputs"] = _build_node_trace_outputs(
                        name=name, result=result, state=state, plan=plan,
                    )
            if self._stream_event_sink:
                self._stream_event_sink({
                    "_stream_event": "status",
                    "node": name,
                    "phase": "completed",
                    "iteration": result.get("iteration", iteration),
                })
            if self._emit and result.get("steps"):
                steps = result["steps"]
                for step in steps[self._emitted_steps:]:
                    self._emit(step)
                self._emitted_steps = len(steps)
            return result

        return invoke

    def run(
        self,
        messages: list[dict[str, str]],
        session_id: str,
        temperature: float,
        steps: list[dict[str, Any]] | None = None,
        iteration: int = 0,
        resume_with_reflection: bool = False,
        required_ui_actions: list[dict[str, Any]] | None = None,
        enforce_plan_completion: bool = False,
        approval_granted: bool = False,
        approval_scope: str = "",
        granted_fingerprint: str = "",
        prior_plan: list[str] | None = None,
        task: str = "",
    ) -> AgentState:
        self._emitted_steps = len(steps or [])
        if task:
            resolved_task = task
        elif not resume_with_reflection:
            resolved_task = next(
                (m.get("content", "") for m in reversed(messages) if m.get("role") == "user"),
                "",
            )
        else:
            resolved_task = next(
                (m.get("content", "") for m in messages if m.get("role") == "user"),
                "",
            )
        restored_plan = next(
            (step.get("steps") for step in reversed(steps or []) if has_step_type(step, "plan")),
            None,
        )
        prior_plan_review = next(
            (step.get("result", {}) for step in reversed(steps or []) if has_step_type(step, "plan_reflection")),
            None,
        )

        config = {"configurable": {"thread_id": session_id}, "recursion_limit": MAX_ACTIONS * 3 + 6}

        input_state: dict[str, Any] = {
            "ready": [],
            "case": "",
            "failed": False,
            "task": resolved_task,
            "messages": messages,
            "steps": steps or [],
            "iteration": iteration,
            "temperature": temperature,
            "done": False,
            "pending_tool": None,
            "plan": restored_plan,
            "plan_spec": next((step.get("spec") for step in reversed(steps or []) if has_step_type(step, "plan")), None),
            "approval_granted": approval_granted,
            "approval_scope": approval_scope,
            "granted_fingerprint": granted_fingerprint,
            "cancelled": False,
            # A parked call is spent when its result arrives (including failed ACKs).
            "tool_call_count": sum(has_step_type(step, "tool_result") for step in steps or []),
            "resume_with_reflection": resume_with_reflection,
            "plan_verified": bool(prior_plan_review and prior_plan_review.get("passed") is True),
            # Procedural memory seed (ADR 0043 §7): always present so the
            # schema channel is filled; ``None`` means "no remembered recipe".
            "prior_plan": prior_plan,
            # The route is a constant: no caller ever passed one (review 21).
            "routing_plan": "supervisor",
            "enforce_plan_completion": enforce_plan_completion,
            "max_tool_calls": MAX_ACTIONS,
        }

        if required_ui_actions is not None:
            input_state["required_ui_actions"] = required_ui_actions
        elif not resume_with_reflection or self._checkpointer is None:
            input_state["required_ui_actions"] = []
        else:
            try:
                prior = self._graph.get_state(config)
                prior_values = prior.values if prior else {}
            except Exception as error:
                logger.warning(
                    "[run] Không thể đọc checkpoint trước đó để khôi phục required_ui_actions (session=%s): %s",
                    session_id,
                    error,
                )
                prior_values = {}
            input_state["required_ui_actions"] = prior_values.get("required_ui_actions", [])

        # Only immutable topology is shared. Credentials, callbacks, sinks
        # and model leases are scoped to the current invocation.
        token = _active_nodes.set(self._handlers)
        try:
            return self._graph.invoke(input_state, config)
        finally:
            _active_nodes.reset(token)

    def _nodes(self) -> dict[str, _Handler]:
        tools = ToolContext(self._execute, self._verify_result, self._cancel_checker,
                            self._warm_delegations, self._max_parallel)
        workflow = Workflow(tools, self._plan_complete, self._response_stream_complete or self._complete,
                            self._batch_complete, self._needs_approval, self._select_specialist)
        handlers = {"route": workflow.route, "build_plan": workflow.build_plan,
                    "schedule": workflow.schedule, "execute": workflow.execute,
                    "await_ack": workflow.await_ack, "respond": workflow.respond}
        return {name: self._traced(name, self._guard(handler)) for name, handler in handlers.items()}

    def _compiled(self, checkpointer: Any) -> CompiledGraph[AgentState]:
        # Checkpointers may be unhashable or compare equal across runtimes.
        # Reuse only the last instance and only on an identity match.
        global _topology
        with _topology_lock:
            if _topology is None or _topology[0] is not checkpointer:
                _topology = checkpointer, self._compile()
            return _topology[1]

    def _compile(self) -> CompiledGraph[AgentState]:
        engine = LangGraphEngine(AgentState)
        for name in self._handlers:
            engine.add_node(name, _dispatch(name))
        engine.add_conditional_edges(START, lambda s: "await_ack" if s["resume_with_reflection"] else "route",
                                     {"await_ack": "await_ack", "route": "route"})
        engine.add_conditional_edges("route", self._after_route,
                                     {"build_plan": "build_plan", "respond": "respond", "execute": "execute", "end": END})
        for name in ("build_plan", "execute", "await_ack"):
            engine.add_conditional_edges(name, self._after_action,
                                         {"end": END, "schedule": "schedule", "respond": "respond"})
        engine.add_conditional_edges("schedule", self._after_schedule,
                                     {"end": END, "execute": "execute", "respond": "respond"})
        engine.add_conditional_edges("respond", lambda _: "end", {"end": END})
        return engine.compile(checkpointer=self._checkpointer)

    def _guard(self, handler: Callable[[AgentState], dict[str, Any]]) -> Callable[[AgentState], dict[str, Any]]:
        def invoke(state: AgentState) -> dict[str, Any]:
            if self._cancel_checker():
                return {"done": True, "cancelled": True, "steps": [*state["steps"], {"type": "cancelled"}]}
            return handler(state)
        return invoke

    @staticmethod
    def _after_route(state: AgentState) -> str:
        if state["done"]:
            return "end"
        if state["case"] == "multi":
            return "build_plan"
        return "respond" if state["case"] == DIRECT else "execute"

    @staticmethod
    def _after_schedule(state: AgentState) -> str:
        if state["done"]:
            return "end"
        return "execute" if state["ready"] else "respond"

    @staticmethod
    def _after_action(state: AgentState) -> str:
        if state["done"]:
            return "end"
        actions = (state.get("plan_spec") or {}).get("actions", [])
        return "schedule" if len(actions) > 1 else "respond"


__all__ = [
    "AgentState",
    "LocalAgentGraph",
]
