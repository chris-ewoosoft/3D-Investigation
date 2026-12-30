"""End-to-end contracts for the four intents and the multi-request scheduler."""
from __future__ import annotations

import itertools
import json
import unittest
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from ai_assistant.orchestration.graph import LocalAgentGraph
from ai_assistant.orchestration.helpers import completed_plan_steps

DIRECT = ("NLP là gì?", "RAG sử dụng như nào?")
WEB = ("Giá vàng hôm nay", "Tỷ giá hối đoái USD/VND", "Thời tiết Hà Nội hôm nay")
RAG = ("Chính sách nghỉ phép của công ty", "Thời gian làm việc", "Đãi ngộ và lương thưởng",
       "Chính sách bảo hiểm của công ty")
DESKTOP = ("Tải ảnh chụp", "Tái tạo 3D", "Xem mô hình 3D", "Ẩn mô hình 3D", "Tải ảnh 2D")
GROUPS = (DIRECT, WEB, RAG, DESKTOP)
KINDS = ("direct", "web_search", "rag_search", "application_action")
ACTIONS = ("reconstruction.load_images", "reconstruction.start_reconstruction",
           "reconstruction.view_3d_model", "reconstruction.close_3d_model", "viewer.load_2d")


class Harness:
    """The graph and manifest are real. No network, GPU or desktop is touched."""

    def __init__(self, clauses, **options):
        self.clauses = list(clauses)
        self.task = " ; ".join(clauses)
        self.calls = []
        self.models = []
        self.events = []
        self.acks = []
        self.options = options
        self.kinds = [next((kind for kind, group in zip(KINDS, GROUPS, strict=True) if c in group),
                           "direct") for c in clauses]

    def planner(self, messages, temp):
        self.models.append("route")
        return json.dumps({"requires_plan": len(self.clauses) > 1, "steps": self.clauses,
                           "step_kinds": self.kinds}, ensure_ascii=False)

    def generate(self, messages, temp):
        self.models.append("answer")
        text = messages[-1]["content"]
        if text.startswith('{"items":'):
            return json.dumps({"answers": [{"id": i["id"], "answer": "Result " + str(i["id"])}
                                           for i in json.loads(text)["items"]]})
        return "Trả lời."

    def execute(self, name, params):
        self.calls.append((name, dict(params)))
        if name == "application_action":
            params["request_id"] = "qt-" + str(len(self.calls))
            return {"pending_ui_ack": True, "action": params["action"]}
        q = params["query"]
        if name == "web_search":
            return {"found": True, "retrieved_at": "2026-12-29T00:00:00Z",
                    "results": [{"url": "https://example.org/evidence", "title": q, "snippet": q}]}
        return {"found": True, "hits": [{"text": q, "source_path": "policy.md"}]}

    def turn(self, **kwargs):
        defaults = dict(complete=self.generate, execute=self.execute, needs_approval=lambda t: False,
                        plan_complete=self.planner,
                        response_stream_complete=self.generate,
                        verify_result=lambda *args: {"passed": True}, stream_event_sink=self.events.append)
        graph = LocalAgentGraph(**{**defaults, **self.options})
        messages = kwargs.pop("messages", [{"role": "system", "content": "Respond in Vietnamese"},
                                           {"role": "user", "content": self.task}])
        return graph.run(messages, "test", 0.1, task=self.task, enforce_plan_completion=True, **kwargs)

    def ack(self, state, **over):
        pending = state["pending_tool"]
        action = pending["params"]["action"]
        self.acks.append(action)
        result = {"success": True, "action": action, **over}
        steps = [*state["steps"], {"type": "tool_result", "tool": "application_action",
                                  "request_id": pending["params"]["request_id"], "result": result},
                 {"type": "verification", "tool": "application_action", "result": {"passed": True}}]
        return self.turn(steps=json.loads(json.dumps(steps)), messages=state["messages"],
                         iteration=state["iteration"], resume_with_reflection=True)

    def finish(self):
        state = self.turn()
        while state["pending_tool"] and len(self.acks) <= len(self.clauses):
            state = self.ack(state)
        return state


class FiveCaseTests(unittest.TestCase):
    def check_plan(self, clauses):
        run = Harness(clauses)
        state = run.finish()
        steps = state["steps"]
        self.assertEqual(completed_plan_steps(steps, state["plan"]), len(clauses))
        self.assertEqual(state["plan"], list(clauses))
        self.assertEqual(run.acks, [ACTIONS[DESKTOP.index(c)] for c in clauses if c in DESKTOP])
        self.assertEqual(Counter(t for t, _ in run.calls), Counter(k for k in run.kinds if k != "direct"))
        self.assertEqual(len(run.models), len(set(run.kinds) - {"application_action"}))
        self.assertEqual(steps[-1]["type"], "final_answer")
        for kind in ("tool_call", "tool_result", "reflection"):
            self.assertCountEqual([s["plan_step_index"] for s in steps if s["type"] == kind], range(len(clauses)))
        self.assertEqual(steps[-1]["content"].count("Result "), len(clauses) - len(run.acks))
        for action in run.acks:
            self.assertIn(action, steps[-1]["content"])
        return state

    def test_fourteen(self):
        self.check_plan(DIRECT + WEB + RAG + DESKTOP)

    def test_all_group_orders(self):
        for order in itertools.permutations(GROUPS):
            with self.subTest(order=[group[0] for group in order]):
                self.check_plan(sum(order, ()))

    def test_all_fifteen_nonempty_subsets(self):
        for width in range(1, len(GROUPS) + 1):
            for groups in itertools.combinations(GROUPS, width):
                with self.subTest(groups=[g[0] for g in groups]):
                    self.check_plan(sum((g[:2] for g in groups), ()))

    def test_concurrent_runs_use_their_own_model_and_stream(self):
        barrier = Barrier(4)

        def run(index):
            def generate(messages, temperature):
                barrier.wait(timeout=30)
                return f"answer-{index}"

            item = Harness([DIRECT[0]], response_stream_complete=generate)
            state = item.finish()
            self.assertEqual(state["steps"][-1]["content"], f"answer-{index}")
            self.assertEqual([e["node"] for e in item.events], ["route", "route", "respond", "respond"])

        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(run, range(24)))

    def test_every_ordered_pair_and_repeated_kind(self):
        for left, right in itertools.product(GROUPS, repeat=2):
            with self.subTest(left=left[0], right=right[0]):
                self.check_plan([left[0], right[int(left == right)]])
        for group in GROUPS:
            self.check_plan(group)

    def test_interleaved(self):
        self.check_plan([DIRECT[0], WEB[0], RAG[0], DIRECT[1], WEB[1], DESKTOP[0], RAG[1], DESKTOP[1]])

    def test_single_request_paths(self):
        for kind, group in zip(KINDS, GROUPS, strict=True):
            for clause in group:
                with self.subTest(clause=clause):
                    run = Harness([clause])
                    state = run.finish()
                    self.assertIsNone(state["plan"])
                    self.assertEqual(run.models, [] if kind == "application_action" else ["answer"])
                    self.assertEqual([t for t, _ in run.calls], [] if kind == "direct" else [kind])
                    self.assertEqual(state["steps"][-1]["type"], "final_answer")
                    self.assertEqual(run.events[0]["node"], "route")
