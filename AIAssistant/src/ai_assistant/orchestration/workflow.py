"""Step-based LangGraph scheduling for Desktop, Direct, Web and RAG."""
from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Any, cast
from uuid import uuid4

from ai_assistant.domain.approvals import build_approval_preview, derive_approval_scope
from ai_assistant.domain.tools import tool_result_succeeded
from ai_assistant.settings import disabled_graph_cases

from .answers import evidence, synthesize
from .helpers import current_user_request
from .intents import DIRECT, MAX_ACTIONS, UI, WEB, compile_request, split_request
from .nodes.sources import trace_result
from .nodes.tool import ToolContext, _execute_one, _run_batch
from .state import AgentState, Completion, NeedsApproval, SelectSpecialist, Step, has_step_type


def _meter(usage: dict[str, int], complete: Completion) -> Completion:
    """Count logical requests across ACKs. Provider spans own actual token and cost data."""
    def measured(messages: list[dict[str, Any]], temperature: float) -> str:
        usage["requests"] += 1
        usage["input_chars"] += sum(len(m["content"]) for m in messages)
        return complete(messages, temperature)
    return measured


def _enabled(spec: dict[str, Any]) -> bool:
    kinds = set(spec["step_kinds"])
    if spec["requires_plan"]:
        kinds.add("multi")
    return not kinds.intersection(disabled_graph_cases())


def _finish(text: str, steps: list[Step], *, failed: bool = False) -> dict[str, Any]:
    return {"steps": [*steps, {"type": "final_answer", "content": text}],
            "done": True, "failed": failed, "pending_tool": None}


def _progress(steps: list[Step]) -> dict[int, dict[str, Any]]:
    """One terminal outcome per action, confined to the current plan."""
    outcomes: dict[int, dict[str, Any]] = {}
    for entry in steps:
        if has_step_type(entry, "plan"):
            outcomes.clear()
        if has_step_type(entry, "reflection") and "plan_step_index" in entry:
            outcomes[entry["plan_step_index"]] = entry["result"]
    return outcomes


def _record(steps: list[Step], index: int, name: str, passed: bool, text: str, *, blocked: bool = False) -> None:
    verdict = {"passed": passed, "decision": "continue" if passed else "stop",
               "status": "blocked" if blocked else "completed" if passed else "failed", "reason": text,
               "result_ref": None if blocked else index, "attempt": 0 if blocked else 1}
    steps.append({"type": "reflection", "tool": UI if name == UI else "step_answer",
                  "plan_step_index": index, "result": verdict})


def _ready(actions: list[dict[str, Any]], steps: list[Step], needs_approval: NeedsApproval) -> list[int]:
    outcomes = _progress(steps)
    ready = []
    for i, action in enumerate(actions):
        if i in outcomes:
            continue
        deps = action["depends_on"]
        if any(d in outcomes and not outcomes[d]["passed"] for d in deps):
            _record(steps, i, action["kind"], False, "Bị chặn do bước trước chưa thành công.", blocked=True)
            outcomes[i] = {"passed": False}
        elif all(d in outcomes for d in deps):
            ready.append(i)
    if not ready:
        return []
    first = actions[ready[0]]["kind"]
    if first == UI or needs_approval(first):
        return ready[:1]
    return [i for i in ready if actions[i]["kind"] == first]


def _call(action: dict[str, Any], iteration: int) -> Step:
    return {"type": "tool_call", "tool": action["tool"], "params": dict(action["params"]),
            "iteration": iteration, "plan_step_index": action["step_id"]}


def _approval(state: AgentState, steps: list[Step], call: Step) -> dict[str, Any]:
    spec = state["plan_spec"]
    scope = derive_approval_scope(state["plan"], spec, state["approval_scope"])
    params = call["params"]
    if call["tool"] == UI:
        # The approval and the subsequent Qt acknowledgement have distinct IDs.
        params["request_id"] = uuid4().hex
    remaining = [s for i, s in enumerate(state["plan"] or []) if i not in _progress(steps)]
    preview = build_approval_preview(scope_id=scope, spec=spec, tool_name=call["tool"],
                                     parameters=params, remaining_steps=remaining)
    return {"done": True, "steps": steps, "approval_scope": scope,
            "pending_tool": {"tool": call["tool"], "params": params,
                             "approval_scope": scope, "approval_preview": preview}}


def _action_summary(action: str, passed: bool) -> str:
    return ("Đã thực hiện " if passed else "Chưa xác nhận thành công ") + action + "."


def _resume_spec(state: AgentState, call: Step) -> dict[str, Any] | None:
    """Revalidate the entire plan on every resume, including after a process restart."""
    spec = state.get("plan_spec") or call.get("spec")
    if not spec or spec.get("version") != 2:
        return None
    task = current_user_request(state)
    actions, error = compile_request(task, lambda *_: json.dumps(spec.get("classification")))
    if error or actions != spec.get("actions"):
        return None
    if (spec.get("goal") != task or spec.get("steps") != [a["text"] for a in actions]
            or spec.get("step_kinds") != [a["kind"] for a in actions]
            or spec.get("requires_plan") != (actions[-1]["intent_id"] > 0)
            or not _enabled(spec)):
        return None
    i = call.get("plan_step_index", -1)
    if not 0 <= i < len(actions):
        return None
    action = actions[i]
    params = {k: v for k, v in call["params"].items() if k != "request_id"}
    if action["tool"] != call["tool"] or params != action["params"]:
        return None
    return spec


def can_approve(action: dict[str, Any]) -> bool:
    """Re-check a persisted call before issuing a grant or touching the gateway."""
    steps = action["steps"]
    if not steps or not has_step_type(steps[-1], "tool_call"):
        return False
    call = steps[-1]
    if action["tool"] != call.get("tool") or action["params"] != call.get("params"):
        return False
    plan = next((s.get("spec") for s in reversed(steps) if has_step_type(s, "plan")), None)
    state = cast(AgentState, {"task": action["task"], "plan_spec": plan})
    spec = _resume_spec(state, call)
    if not spec or time.time() - spec["started_at"] > 3600:
        return False
    return _ready(spec["actions"], list(steps), lambda _: True) == [call["plan_step_index"]]


@dataclass
class Workflow:
    tools: ToolContext
    classify: Completion
    stream: Completion
    batch: Completion
    needs_approval: NeedsApproval
    select: SelectSpecialist | None

    def route(self, state: AgentState) -> dict[str, Any]:
        task = current_user_request(state)
        usage = {"requests": 0, "input_chars": 0}
        actions, error = compile_request(task, _meter(usage, self.classify))
        if error:
            return {**_finish(error, state["steps"], failed=True), "plan_spec": {"model_usage": usage}}
        intents = {a["intent_id"]: a for a in actions}
        classification = {"steps": [text for text, _ in split_request(task)],
                          "step_kinds": [a["kind"] for a in intents.values()]}
        spec = {"plan_id": uuid4().hex, "version": 2, "goal": task, "actions": actions,
                "classification": classification, "model_usage": usage,
                "steps": [a["text"] for a in actions], "step_kinds": [a["kind"] for a in actions],
                "requires_plan": len(intents) > 1, "started_at": time.time()}
        if not _enabled(spec):
            return {**_finish("Loại yêu cầu đang tạm tắt.", state["steps"], failed=True), "plan_spec": spec}
        return {"plan_spec": spec, "ready": [0], "max_tool_calls": len(actions),
                "case": "multi" if len(intents) > 1 else actions[0]["kind"]}

    def build_plan(self, state: AgentState) -> dict[str, Any]:
        spec = state["plan_spec"] or {}
        plan = spec["steps"]
        hints = [{"tool": a["tool"], "action": a["params"].get("action")} for a in spec["actions"]]
        steps: list[Step] = [*state["steps"], {"type": "plan", "steps": plan, "spec": spec, "tool_hints": hints},
                             {"type": "plan_reflection", "result": {"passed": True, "reason": "Validated actions."}}]
        return {"plan": plan, "plan_verified": True, "steps": steps}

    def schedule(self, state: AgentState) -> dict[str, Any]:
        spec = state["plan_spec"] or {}
        steps = list(state["steps"])
        ready = _ready(spec["actions"], steps, self.needs_approval)
        if time.time() - spec["started_at"] > 3600 or state["iteration"] >= MAX_ACTIONS * 2:
            return _finish("Đã hết ngân sách thực thi. Các bước còn lại chưa được thực hiện.", steps, failed=True)
        return {"ready": ready, "steps": steps, "max_tool_calls": len(spec["actions"])}

    def _fetch(self, state: AgentState, calls: list[Step]) -> list[dict[str, Any]]:
        if len(calls) == 1 or self.tools.max_parallel <= 1:
            results = []
            for call in calls:
                if self.tools.cancel_checker():
                    break
                results.append(_execute_one(self.tools, call["tool"], call["params"]))
            return results
        return _run_batch(self.tools, [(call["tool"], call["params"]) for call in calls])

    def _check(self, steps: list[Step], call: Step, result: dict[str, Any]) -> bool:
        name, params = call["tool"], call["params"]
        check = (self.tools.verify_result(name, params, result) if self.tools.verify_result
                 else {"passed": tool_result_succeeded(result)})
        steps.append({"type": "verification", "tool": name, "plan_step_index": call["plan_step_index"],
                      "result": check})
        return check.get("passed") is True and tool_result_succeeded(result)

    def execute(self, state: AgentState) -> dict[str, Any]:
        spec = state["plan_spec"] or {}
        actions = [spec["actions"][i] for i in state["ready"]]
        iteration = state["iteration"] + 1
        steps = list(state["steps"])
        kind = actions[0]["kind"]
        spent = state["tool_call_count"] + len(actions)
        if spent > state["max_tool_calls"]:
            return _finish("Đã hết ngân sách gọi công cụ.", steps, failed=True)
        calls = [_call(a, iteration) for a in actions]
        if not state["plan"]:
            calls[0]["spec"] = spec
        for call in calls:
            if self.select and kind != DIRECT:
                info = self.select(kind, call["params"])
                steps.append({"type": "delegation", "agent": info["specialist"], "tool": kind,
                              "idempotency_key": info["idempotency_key"], "iteration": iteration})
            steps.append(call)
        if kind != DIRECT and self.needs_approval(kind):
            return {**_approval(state, steps, calls[0]), "iteration": iteration}
        update = {"steps": steps, "iteration": iteration, "tool_call_count": spent}
        if kind == DIRECT:
            self._answer(state, steps, kind, calls, [])
            return update
        results = self._fetch(state, calls)
        if len(results) < len(calls) or (kind != UI and self.tools.cancel_checker()):
            steps.append({"type": "cancelled"})
            return {**update, "done": True, "cancelled": True}
        if kind == UI:
            call, result = calls[0], results[0]
            if result.get("pending_ui_ack"):
                return {**update, "pending_tool": {"tool": UI, "params": call["params"], "ui_ack": True},
                        "done": True}
            steps.append({"type": "tool_result", "tool": UI, "plan_step_index": call["plan_step_index"],
                          "result": result})
            self._check(steps, call, result)
            _record(steps, call["plan_step_index"], UI, False, _action_summary(call["params"]["action"], False))
        else:
            self._answer(state, steps, kind, calls, results)
        return update

    def _answer(self, state: AgentState, steps: list[Step], kind: str, calls: list[Step],
                results: list[dict[str, Any]], *, approved: bool = False) -> None:
        items = []
        sources: dict[int, list[dict[str, str]]] = {}
        for n, call in enumerate(calls):
            index = call["plan_step_index"]
            params = call["params"]
            item: dict[str, Any] = {"id": index, "question": params.get("question") or params["query"]}
            if kind != DIRECT:
                result = results[n]
                if not approved:
                    steps.append({"type": "tool_result", "tool": kind, "plan_step_index": index,
                                  "result": trace_result(steps, kind, params, result)})
                rows = evidence(kind, result, item["question"])
                if not self._check(steps, call, result) or not rows:
                    _record(steps, index, kind, False, "Không có bằng chứng đủ tin cậy cho yêu cầu này.")
                    continue
                item.update(evidence=rows, retrieved_at=result.get("retrieved_at"))
                sources[index] = rows
            items.append(item)
        usage = (state["plan_spec"] or {})["model_usage"]
        answers = synthesize(state, kind, items, _meter(usage, self.stream), _meter(usage, self.batch))
        for item in items:
            index = item["id"]
            text = answers.get(index, "")
            if kind == DIRECT:
                steps.append({"type": "tool_result", "tool": "answer_direct", "plan_step_index": index,
                              "result": {"success": bool(text), "content": text}})
            if text:
                if kind == WEB:
                    urls = dict.fromkeys(r["source"] for r in sources[index] if r["source"] not in text)
                    text = "\n".join([text, *urls])
                steps.append({"type": "step_answer", "content": text, "plan_step_index": index})
            _record(steps, index, kind, bool(text), text or "Không nhận được câu trả lời hợp lệ.")

    def await_ack(self, state: AgentState) -> dict[str, Any]:
        steps = list(state["steps"])
        call = next((s for s in reversed(steps) if has_step_type(s, "tool_call")), None)
        entry = next((s for s in reversed(steps) if has_step_type(s, "tool_result")), None)
        if not call or not entry or call["tool"] != entry["tool"]:
            return _finish("Thiếu kết quả phù hợp để tiếp tục.", steps, failed=True)
        spec = _resume_spec(state, call)
        if not spec or call["plan_step_index"] in _progress(steps):
            return _finish("Không thể xác minh bước đang chờ.", steps, failed=True)
        index = call["plan_step_index"]
        entry["plan_step_index"] = index
        result = entry["result"]
        if call["tool"] == UI:
            action = call["params"]["action"]
            if (entry.get("action_id") and result.get("pending_ui_ack") is True
                    and result.get("action") == action and tool_result_succeeded(result)):
                # The gateway has only prepared the command. Keep the grant
                # and replace its provisional observation with the actual ACK
                # on the next resume, charging the action once.
                before = steps.index(entry)
                steps = steps[:before] + [s for s in steps[before:] if has_step_type(s, "approval_granted")]
                return {"steps": steps, "done": True, "plan_spec": spec,
                        "case": "multi" if state["plan"] else UI,
                        "pending_tool": {"tool": UI, "params": call["params"], "ui_ack": True}}
            matches = (entry.get("request_id") == call["params"].get("request_id")
                       and result.get("action") == action and result.get("success") is True
                       and self._check(steps, call, result))
            _record(steps, index, UI, matches, _action_summary(action, matches))
        else:
            self._answer({**state, "plan_spec": spec}, steps, call["tool"], [call], [result], approved=True)
        return {"steps": steps, "plan_spec": spec, "max_tool_calls": len(spec["actions"]),
                "case": "multi" if state["plan"] else call["tool"]}

    def respond(self, state: AgentState) -> dict[str, Any]:
        steps = list(state["steps"])
        if state["case"] == DIRECT:
            usage = (state["plan_spec"] or {})["model_usage"]
            answer = synthesize(state, DIRECT, [{"id": 0}], _meter(usage, self.stream), self.batch).get(0)
            return _finish(answer or "Không nhận được câu trả lời.", steps, failed=not answer)
        outcomes = _progress(steps)
        lines = [f"{i + 1}. {title}\n{outcomes[i]['reason']}" for i, title in enumerate(state["plan"] or [])]
        return _finish("\n\n".join(lines or [o["reason"] for o in outcomes.values()]), steps,
                       failed=any(not outcome["passed"] for outcome in outcomes.values()))
