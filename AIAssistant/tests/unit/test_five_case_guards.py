"""Failure, authority, evidence and resource boundaries of the five-case graph."""
from __future__ import annotations

import json
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from ai_assistant.agents.models import AgentApproveRequest, AgentExecuteRequest, AgentUiActionResultRequest
from ai_assistant.agents.response import _close_trace
from ai_assistant.agents.service import AgentService
from ai_assistant.domain.errors import AuthorizationError, NotFoundError
from ai_assistant.orchestration.answers import _chunks, _decode, evidence
from ai_assistant.orchestration.intents import MAX_ACTIONS, RAG, UI, WEB, compile_request
from ai_assistant.orchestration.workflow import Workflow, _progress, _ready, _resume_spec
from ai_assistant.tools.builtin.desktop_tools import tool_application_action
from ai_assistant.tools.factory import create_tool_registry
from tests.contract.test_five_cases import ACTIONS, DESKTOP, DIRECT, Harness
from tests.contract.test_five_cases import RAG as INTERNAL
from tests.contract.test_five_cases import WEB as PUBLIC
from tests.unit.test_agent_service_guards import _LeasedRuntime


class IntentTests(unittest.TestCase):
    def test_single_desktop_workflow_uses_two_acknowledgements(self):
        task = "Chạy quy trình tái tạo 3D từ ảnh"
        run = Harness([task])
        state = run.finish()
        self.assertEqual(state["case"], UI)
        self.assertFalse(state["plan"])
        self.assertFalse(state["failed"])
        self.assertEqual(run.acks, list(ACTIONS[:2]))
        self.assertEqual(run.models, [])
        self.assertEqual([step["intent_id"] for step in state["plan_spec"]["actions"]], [0, 0])
        self.assertEqual([p["workflow_id"] for _, p in run.calls], ["reconstruction.load_and_start"] * 2)
        self.assertIn(ACTIONS[1], state["steps"][-1]["content"])
        run = Harness([task])
        self.assertTrue(run.ack(run.turn(), success=False)["failed"])
        self.assertEqual(len(run.calls), 1)

    def test_expanded_workflow_dependencies_and_preflight(self):
        task = "reconstruction.load_and_start"
        run = Harness(["Quantum computing", task, DESKTOP[2]])
        state = run.finish()
        self.assertEqual(state["case"], "multi")
        self.assertEqual(run.models.count("route"), 1)
        self.assertEqual(run.acks, list(ACTIONS[:3]))
        actions, error = compile_request(task + " rồi " + DIRECT[0], self.fail)
        self.assertFalse(error)
        self.assertEqual(actions[-1]["depends_on"], [0, 1])
        self.assertEqual([a["intent_id"] for a in actions], [0, 0, 1])
        self.assertTrue(compile_request(";".join([task] * (MAX_ACTIONS // 2 + 1)), self.fail)[1])
        fake = {"workflows": [{"id": task, "actions": ["unknown"]}]}
        with patch("ai_assistant.orchestration.intents.manifest", return_value=fake):
            self.assertTrue(compile_request(task, lambda *_: "{}")[1])

    def test_repeated_conjunctions_keep_compound_subjects(self):
        requests = [*DIRECT, *PUBLIC, *INTERNAL, *DESKTOP]
        actions, error = compile_request(" và ".join(requests), self.fail)
        self.assertFalse(error)
        self.assertEqual([act["text"] for act in actions], requests)
        text = "So sánh AI Agent và Agentic AI và giải thích RAG"
        self.assertEqual(len(compile_request(text, self.fail)[0]), 2)

    def test_source_and_authority(self):
        for q in ("Thời tiết Hà Nội hôm nay", "Giá vàng hôm nay", "Tỷ giá USD/VND", "Lịch thi đấu tối nay",
                  "What games are scheduled tonight?", "Verify online whether this event exists"):
            self.assertEqual(compile_request(q, self.fail)[0][0]["kind"], WEB)
        for q in ("Dịch câu này sang tiếng Anh", "Translate this sentence into Vietnamese"):
            self.assertEqual(compile_request(q, self.fail)[0][0]["kind"], "direct")
        for q, kind in [("So sánh AI Agent và Agentic AI", "direct"), ("Tỉ giá USD/VND", WEB),
                        ("Cách tải ảnh 2D?", "direct"), ("Đổi ngôn ngữ sang tiếng Anh", UI),
                        ("Chính sách công ty mới nhất", RAG), ("AI Agent so với Agentic", "direct")]:
            with self.subTest(q=q):
                actions, error = compile_request(q, self.fail)
                self.assertFalse(error)
                self.assertEqual([a["kind"] for a in actions], [kind])
        self.assertEqual(actions[0]["tool"], "answer_direct")

    def test_unavailable_clause_is_identified_before_side_effects(self):
        run = Harness([DESKTOP[0], "Chạy lệnh shell", DIRECT[0]])
        state = run.finish()
        self.assertIn("thứ 2", state["steps"][-1]["content"])
        self.assertFalse(run.calls)

    def test_file_requests_never_enter_classification(self):
        for task in ("Read file README.md", "Find files in src", "Đọc tệp cấu hình", "Liệt kê thư mục"):
            self.assertFalse(compile_request(task, self.fail)[0])

    def test_no_partial_execution(self):
        for q in ["chạy lệnh shell", "Tải ảnh 2D?", "Đừng tải ảnh 2D", "không tải ảnh 2D",
                  "đổi ngôn ngữ", "write file test", "execute command", "Tải ảnh 2D bất kỳ"]:
            run = Harness([DESKTOP[0], q])
            self.assertTrue(run.finish()["failed"], q)
            self.assertEqual(run.calls, [])
            self.assertEqual(run.models, [])

    def test_invalid_fallback(self):
        for raw in ['[]', 'not json', '{}', '{"steps":["x"]}', '{"steps":["x"],"step_kinds":[]}',
                    '{"steps":["x"],"step_kinds":["application_action"]}',
                    '{"steps":["x"],"step_kinds":["run_command"]}',
                    '{"steps":["unrelated"],"step_kinds":["direct"]}']:
            actions, error = compile_request("x", lambda *_: raw)
            self.assertFalse(actions)
            self.assertTrue(error)
        self.assertTrue(compile_request("", self.fail)[1])

    def test_one_call_for_uncertainty_and_explicit_source_wins(self):
        run = Harness(["Quantum computing", INTERNAL[0]])
        run.kinds[1] = "web_search"
        state = run.finish()
        self.assertEqual(run.models.count("route"), 1)
        self.assertEqual(state["plan_spec"]["step_kinds"], ["direct", RAG])
        self.assertEqual(run.calls, [(RAG, {"query": INTERNAL[0]})])

    def test_limit_is_preflighted(self):
        self.assertEqual(len(compile_request(";".join([DIRECT[0]] * MAX_ACTIONS), self.fail)[0]), MAX_ACTIONS)
        run = Harness([DESKTOP[0]] * (MAX_ACTIONS + 1))
        self.assertTrue(run.finish()["failed"])
        self.assertEqual(run.calls, [])

    def test_sequence_creates_a_barrier(self):
        actions, error = compile_request("Tải ảnh chụp và NLP là gì? rồi Tái tạo 3D", self.fail)
        self.assertFalse(error)
        self.assertEqual(actions[-1]["depends_on"], [0, 1])

    def test_mixed_normalized_desktop_plan_resumes_after_ack(self):
        run = Harness(["Tải giúp tôi ảnh 2d", "mô hình 3d", "Quantum computing"])
        run.kinds = [UI, UI, "direct"]
        pending = run.turn()
        self.assertEqual(pending["plan"], ["Tải ảnh 2D", "Tải mô hình 3D", "Quantum computing"])
        self.assertEqual(pending["pending_tool"]["params"]["action"], "viewer.load_2d")
        pending = run.ack(pending)
        self.assertEqual(pending["pending_tool"]["params"]["action"], "viewer.load_3d")
        done = run.ack(pending)
        self.assertFalse(done["failed"])
        self.assertEqual(done["steps"][-1]["type"], "final_answer")
        self.assertEqual(run.acks, ["viewer.load_2d", "viewer.load_3d"])


class SynthesisTests(unittest.TestCase):
    def test_evidence_bounds_and_incomplete_batches(self):
        from ai_assistant.orchestration.answers import _decode, evidence
        hits = [{"text": str(i) * 990, "source_path": f"{i}.md"} for i in range(4)]
        rows = evidence(RAG, {"hits": hits})
        self.assertEqual([r["source"] for r in rows], ["0.md", "1.md", "2.md"])
        self.assertEqual([len(r["text"]) for r in rows], [800] * 3)
        for invalid in ([{"id": 0, "answer": "a"}] * 2, [{"id": 0, "answer": 3}]):
            self.assertFalse(_decode(json.dumps({"answers": invalid}), [0]))

    def test_failed_verification_and_no_evidence_never_generate(self):
        for override in ({"verify_result": lambda *_: {"passed": False}},
                         {"execute": lambda *_: {"found": False}}):
            run = Harness([INTERNAL[0]], **override)
            self.assertTrue(run.finish()["failed"])
            self.assertFalse(run.models)

    def test_public_and_internal_context_are_separate(self):
        sent = []

        def answer(messages, _temperature):
            items = json.loads(messages[-1]["content"])["items"]
            sent.append([item["question"] for item in items])
            return json.dumps({"answers": [{"id": i["id"], "answer": "ok"} for i in items]})

        state = Harness([PUBLIC[0], INTERNAL[0], PUBLIC[1]], batch_complete=answer).finish()
        self.assertEqual(sent, [[PUBLIC[0], PUBLIC[1]], [INTERNAL[0]]])
        self.assertIn("https://example.org/evidence", state["steps"][-1]["content"])

    def test_web_dates_and_links_are_checked_before_generation(self):
        row = {"url": "https://example.org/rate", "text": "Test rate", "published_at": "2026-12-29"}
        data = {"results": [row], "retrieved_at": "2026-12-28T18:00:00+00:00"}
        self.assertTrue(evidence(WEB, data, PUBLIC[0]))
        for url in ("https://", "https://[", "http://user@site", "http://not valid",
                    "ftp://example.org/file", "//example.org/file", "file://private/internal.txt"):
            self.assertFalse(evidence(WEB, {"results": [dict(row, url=url)]}))
        for date in ("2023-10-01", "not-a-date"):
            old = dict(data, results=[dict(row, published_at=date)])
            self.assertTrue(evidence(WEB, old, "Exchange rate in 2023"))
            run = Harness([PUBLIC[0]], execute=lambda *_: old)
            self.assertTrue(run.finish()["failed"])
            self.assertEqual(run.models, [])

    def test_empty_stale_or_unusable(self):
        row = {"url": "https://example.org/a", "text": "outdated"}
        for flag in ("stale", "expired", "access_denied"):
            self.assertFalse(evidence(WEB, {flag: True, "results": [row]}))
        for flag in ("stale", "access_denied"):
            self.assertFalse(evidence(RAG, {"hits": [{**row, flag: True}]}))
        self.assertFalse(evidence(WEB, {"results": [{"url": "file:x", "snippet": "private"}]}))
        self.assertFalse(evidence(RAG, {}))
        self.assertEqual(evidence(RAG, {"hits": [None, {}, {"text": "abc"}, {"text": "abc"}]}),
                         [{"source": "", "text": "abc", "date": ""}])
        for result in [{"found": False, "hits": [{"text": "x"}]}, {"results": []}, {"error": "timeout"},
                       {"success": False, "hits": [{"text": "x"}]}]:
            for q in (PUBLIC[0], INTERNAL[0]):
                run = Harness([q], execute=lambda *_: result, verify_result=None)
                state = run.finish()
                self.assertTrue(state["failed"])
                self.assertEqual(run.models, [])

    def test_wrong_batch_ids_are_not_success(self):
        for raw in ['""', 'oops', '{}', '{"answers":null}', '{"answers":[]}',
                    '{"answers":[null]}', '{"answers":[{"id":false,"answer":"a"}]}',
                    '{"answers":[{"id":1,"answer":"other"}]}',
                    '{"answers":[{"id":0,"answer":" "}]}']:
            self.assertEqual(_decode(raw, [0]), {})
        run = Harness(DIRECT, batch_complete=lambda *_: '{"answers":[]}')
        self.assertTrue(run.finish()["failed"])
        self.assertTrue(Harness([DIRECT[0]], response_stream_complete=lambda *_: "").finish()["failed"])
        self.assertTrue(Harness([PUBLIC[0]], response_stream_complete=lambda *_: "Context too long").finish()["failed"])

    def test_chunking_bounds_requests(self):
        prompts = []

        def capture(messages, temperature):
            prompts.append(messages[0]["content"])
            return '{"answers":[]}'

        Harness([*DIRECT, *PUBLIC], batch_complete=capture).finish()
        self.assertIn("concrete steps", prompts[0])
        self.assertIn("only the supplied evidence", prompts[1])
        self.assertEqual([len(g) for g in _chunks([{}] * 10)], [8, 2])
        self.assertEqual([len(g) for g in _chunks([{"text": "x" * 5000}] * 2)], [1, 1])

    def test_failure_blocks_only_dependent_steps(self):
        run = Harness([DESKTOP[0], DESKTOP[1], PUBLIC[0]])
        state = run.ack(run.turn(), success=False)
        self.assertTrue(state["failed"])
        self.assertEqual([name for name, _ in run.calls], [UI, WEB])
        self.assertIn("Bị chặn", state["steps"][-1]["content"])
        outcomes = _progress(state["steps"])
        self.assertEqual([o["status"] for o in outcomes.values()], ["failed", "blocked", "completed"])
        self.assertEqual(outcomes[1]["attempt"], 0)
        self.assertIsNone(outcomes[1]["result_ref"])
        self.assertIn("https://", state["steps"][-1]["content"])

    def test_approval_waits_and_does_not_redispatch(self):
        self.assertEqual(_ready([{"kind": WEB, "depends_on": []}] * 2, [], lambda _: True), [0])
        run = Harness([PUBLIC[0]], needs_approval=lambda _: True)
        state = run.turn()
        self.assertIn("approval_preview", state["pending_tool"])
        self.assertEqual(run.calls, [])
        result = {"results": [{"url": "https://example.org/a", "snippet": "verified"}]}
        steps = [*state["steps"], {"type": "tool_result", "tool": WEB, "result": result}]
        done = run.turn(steps=steps, resume_with_reflection=True)
        self.assertEqual(run.calls, [])
        self.assertEqual(done["plan_spec"]["model_usage"]["requests"], 1)
        self.assertIn("https://example.org/a", done["steps"][-1]["content"])


class ExecutionTests(unittest.TestCase):
    def test_ack_identity_and_budget(self):
        run = Harness([DESKTOP[0]])
        state = run.turn()
        call = state["steps"][-1]
        self.assertIsNone(_resume_spec(state, dict(call, tool="web_search")))
        result = {"success": True, "action": call["params"]["action"]}
        steps = [*state["steps"], {"type": "tool_result", "tool": UI, "request_id": "wrong", "result": result}]
        self.assertTrue(run.turn(steps=steps, resume_with_reflection=True)["failed"])
        state["iteration"] = MAX_ACTIONS * 2
        engine = Workflow(None, None, None, None, lambda _: False, None)
        self.assertTrue(engine.schedule(state)["failed"])

    def test_dependency_and_approval_boundaries(self):
        actions, _ = compile_request("Giá vàng hôm nay rồi Thời tiết hôm nay", self.fail)
        self.assertEqual(_ready(actions, [], lambda _: False), [0])
        actions, _ = compile_request("Giá vàng hôm nay và Thời tiết hôm nay", self.fail)
        self.assertEqual(_ready(actions, [], lambda _: True), [0])
        self.assertEqual(_ready(actions, [], lambda _: False), [0, 1])

    def test_approval_and_ack_are_different_capabilities(self):
        registry = create_tool_registry()
        registry.register(replace(registry.get(UI), requires_approval=True))
        sent = []

        def approved(name, params, token):
            sent.append((name, params["action"]))
            return tool_application_action(params)

        gateway = SimpleNamespace(execute_approved=approved, issue_approval_grant=lambda *_: None,
                                  execute=self.fail)
        service = AgentService(llm_runtime=_LeasedRuntime(), tool_gateway=gateway, tool_registry=registry)
        state = service.execute(AgentExecuteRequest(task=" rồi ".join(DESKTOP[:2]), session_id="s"), owner="s")
        self.assertEqual(sent, [])
        ids = set()
        for i, expected in enumerate(ACTIONS[:2]):
            self.assertEqual(state["status"], "pending_approval")
            approval = state["action_id"]
            with self.assertRaises(NotFoundError):
                service.ui_action_result(AgentUiActionResultRequest(session_id="s", request_id=approval, success=True))
            state = service.approve(AgentApproveRequest(action_id=approval, session_id="s", approved=True))
            self.assertEqual(state["status"], "pending_ui_action")
            request = state["request_id"]
            ids.update((approval, request))
            self.assertEqual(state["ui_action"]["action"], expected)
            self.assertEqual(len(_progress(state["steps"])), i)
            with self.assertRaises(NotFoundError):
                service.approve(AgentApproveRequest(action_id=request, session_id="s", approved=True))
            state = service.ui_action_result(AgentUiActionResultRequest(session_id="s", request_id=request,
                                                                         success=True))
        self.assertEqual(len(ids), 4)
        self.assertEqual(state["status"], "completed")
        self.assertEqual(sent, [(UI, a) for a in ACTIONS[:2]])
        self.assertEqual([s["type"] for s in state["steps"]].count("tool_result"), 2)

    def test_rollout_switches_apply_to_every_clause_and_resume(self):
        for case in ("direct", WEB, RAG, UI, "multi"):
            with patch.dict("os.environ", AGENT_GRAPH_DISABLED_CASES=case):
                run = Harness([DESKTOP[0], DIRECT[0], PUBLIC[0], INTERNAL[0]])
                self.assertTrue(run.finish()["failed"])
                self.assertEqual(run.calls, [])
        run = Harness(DESKTOP[:2])
        pending = run.turn()
        with patch.dict("os.environ", AGENT_GRAPH_DISABLED_CASES=UI):
            self.assertTrue(run.ack(pending)["failed"])
        self.assertEqual(len(run.calls), 1)

    def test_metrics_include_every_model_group_and_ack(self):
        run = Harness(["Quantum computing", PUBLIC[0], *DESKTOP[:2], INTERNAL[0]])
        state = run.finish()
        context = {}
        _close_trace(context, MagicMock(), "completed", state, 12)
        outputs = context["outputs"]
        self.assertEqual(outputs["topic"], "multi")
        self.assertEqual(outputs["model_request_count"], 4)
        self.assertGreater(outputs["model_input_chars"], 0)
        self.assertEqual(outputs["desktop_ack_count"], 2)
        self.assertEqual(outputs["intent_count"], 5)
        self.assertEqual(outputs["action_count"], 5)
        self.assertEqual(Harness([DIRECT[0]]).finish()["plan_spec"]["model_usage"]["requests"], 1)

    def test_cancel_during_lookup_skips_more_calls_and_generation(self):
        for width in (1, 3):
            run = Harness(PUBLIC, max_parallel=width, cancel_checker=lambda: bool(run.calls))
            self.assertTrue(run.finish()["cancelled"])
            if width == 1:
                self.assertEqual(len(run.calls), 1)
            self.assertEqual(run.models, [])

    def test_failure_cannot_be_overridden_by_plugin_payload(self):
        for success, payload in [(False, {"success": True}), (True, {"success": False}),
                                 (True, {"action": ACTIONS[1]}), (True, {"error": "error"})]:
            gateway = SimpleNamespace(execute=lambda name, params: tool_application_action(params))
            svc = AgentService(llm_runtime=_LeasedRuntime(), tool_gateway=gateway)
            state = svc.execute(AgentExecuteRequest(session_id="s", task=DESKTOP[0]), owner="s")
            ack = AgentUiActionResultRequest(session_id="s", request_id=state["request_id"],
                                             success=success, result=payload)
            response = svc.ui_action_result(ack)
            self.assertEqual(response["status"], "failed")
            observation = next(s for s in response["steps"] if s["type"] == "tool_result")
            self.assertIs(observation["result"]["success"], False)

    def test_resume_requires_matching_call_and_untampered_plan(self):
        run = Harness([DESKTOP[0]])
        state = run.turn()
        call = state["steps"][-1]
        self.assertIsNone(_resume_spec({}, {}))
        self.assertIsNone(_resume_spec({"task": "other"}, call))
        self.assertIsNone(_resume_spec(state, dict(call, plan_step_index=10)))
        self.assertIsNone(_resume_spec(state, dict(call, params={"action": ACTIONS[1]})))
        for name, wrong in (("version", 1), ("actions", []), ("goal", "other"), ("steps", []),
                            ("step_kinds", [RAG]), ("requires_plan", True)):
            edited = dict(state["plan_spec"], **{name: wrong})
            self.assertIsNone(_resume_spec(dict(state, plan_spec=edited), call))
        self.assertTrue(run.turn(steps=[], resume_with_reflection=True)["failed"])
        self.assertTrue(run.ack(state, action=ACTIONS[1])["failed"])
        self.assertTrue(run.ack(state, success=None)["failed"])
        self.assertEqual(len(run.calls), 1)

    def test_stale_entries_never_complete_current_plan(self):
        self.assertFalse(_progress([{"type": "reflection", "plan_step_index": 0, "result": {"passed": True}},
                                    {"type": "plan"}]))
        run = Harness([DESKTOP[0]])
        state = run.turn()
        state["steps"].append({"type": "reflection", "plan_step_index": 0, "result": {"passed": True}})
        self.assertTrue(run.ack(state)["failed"])

    def test_timeout_and_cancellation(self):
        run = Harness(DESKTOP[:2])
        state = run.turn()
        spec = next(s["spec"] for s in state["steps"] if s["type"] == "plan")
        spec["started_at"] = 0
        self.assertTrue(run.ack(state)["failed"])
        self.assertEqual(len(run.calls), 1)
        run = Harness(DESKTOP[:2], cancel_checker=lambda: True)
        self.assertTrue(run.turn()["cancelled"])
        self.assertFalse(run.calls)
        run = Harness(DESKTOP[:2], cancel_checker=iter([False, False, True]).__next__)
        self.assertTrue(run.turn()["cancelled"])

    def test_no_ack_no_completion(self):
        run = Harness([DESKTOP[0]], execute=lambda *_: {"success": True})
        result = run.finish()
        self.assertTrue(result["failed"])
        self.assertIn("Chưa xác nhận", result["steps"][-1]["content"])
        self.assertEqual(run.models, [])

    def test_parallel_disabled_and_budget_exhausted(self):
        run = Harness(PUBLIC[:2], max_parallel=1)
        state = run.finish()
        self.assertFalse(state["failed"])
        self.assertEqual(len(run.calls), 2)
        state.update(ready=[0], max_tool_calls=0)
        self.assertTrue(Workflow(None, None, None, None, None, None).execute(state)["failed"])

    def test_agent_service_and_qt_ack(self):
        gateway = SimpleNamespace(execute=lambda name, params: tool_application_action(params))
        svc = AgentService(llm_runtime=_LeasedRuntime(), tool_gateway=gateway)
        task = "Tải ảnh chụp rồi tái tạo 3D"
        with patch("ai_assistant.agents.completion.structured_completion", side_effect=AssertionError):
            state = svc.execute(AgentExecuteRequest(session_id="test", task=task), owner="test")
            for name in ACTIONS[:2]:
                self.assertEqual(state["status"], "pending_ui_action", state)
                self.assertEqual(state["ui_action"]["action"], name)
                ack = AgentUiActionResultRequest(session_id="test", request_id=state["request_id"], success=True)
                with self.assertRaises(AuthorizationError):
                    svc.ui_action_result(ack.model_copy(update={"session_id": "other"}))
                state = svc.ui_action_result(ack)
                with self.assertRaises(NotFoundError):
                    svc.ui_action_result(ack)
        self.assertEqual(state["status"], "completed")
        self.assertEqual([s["plan_step_index"] for s in state["steps"] if s["type"] == "reflection"], [0, 1])
        self.assertNotIn("write_file", json.dumps(state))
