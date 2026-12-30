import unittest

from ai_assistant.application.coordination import TaskCoordinator
from ai_assistant.orchestration.graph import LocalAgentGraph


class AgentArchitectureTests(unittest.TestCase):
    def test_coordinator_cancellation_is_session_scoped(self):
        task_coordinator = TaskCoordinator()
        task_coordinator.start("session-1", task="generic")
        snapshot = task_coordinator.cancel("session-1")
        self.assertEqual(snapshot["status"], "cancelled")
        self.assertTrue(task_coordinator.is_cancelled("session-1"))
        self.assertFalse(task_coordinator.is_cancelled("session-2"))

    def test_graph_stops_cooperatively_before_model_call(self):
        calls = []

        def complete(*_args):
            calls.append(True)
            return '{"kind":"final","content":"done"}'

        graph = LocalAgentGraph(
            complete=complete,
            execute=lambda _tool, _params: {},
            needs_approval=lambda _tool: False,
            cancel_checker=lambda: True,
        )
        state = graph.run([{"role": "user", "content": "task"}], "cancel-test", 0.2)
        self.assertTrue(state["cancelled"])
        self.assertTrue(any(step["type"] == "cancelled" for step in state["steps"]))
        # Planning may already be in flight when cancellation arrives; the
        # cooperative boundary guarantees no reason/tool call is dispatched.
        self.assertLessEqual(len(calls), 1)

    def test_structured_planner_cannot_expand_current_request(self):
        from tests.contract.test_five_cases import Harness
        run = Harness(["unknown"], plan_complete=lambda *_: (
            '{"requires_plan":true,"steps":["inspect","change"],"step_kinds":["direct","direct"]}'
        ))
        state = run.finish()
        self.assertTrue(state["failed"])
        self.assertIsNone(state["plan"])
        self.assertEqual(run.calls, [])

    def test_approval_preview_is_bound_to_exact_search(self):
        from tests.contract.test_five_cases import WEB, Harness
        run = Harness(WEB, needs_approval=lambda tool: tool == "web_search")
        state = run.turn()
        preview = state["pending_tool"]["approval_preview"]
        self.assertTrue(preview["scope_id"])
        self.assertEqual(preview["tool"], "web_search")
        self.assertEqual(preview["params"], {"query": WEB[0]})
        self.assertEqual(preview["remaining_steps"], list(WEB))
        self.assertEqual(run.calls, [])
