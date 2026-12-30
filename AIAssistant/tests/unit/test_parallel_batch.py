"""Bounded parallel retrieval preserves ordering, tracing and cancellation."""
import contextvars
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch

from ai_assistant.orchestration.nodes.tool import ToolContext, _run_batch


class ParallelBatchRunTests(unittest.TestCase):
    calls = [("web_search", {"query": str(i)}) for i in range(3)]

    def test_overlap_order_width_and_context(self):
        request = contextvars.ContextVar("request")
        request.set("session")
        warm = Mock()
        barrier = threading.Barrier(2)

        def execute(name, params):
            warm.assert_called_once_with(self.calls)
            if params["query"] != "2":
                barrier.wait(timeout=4)
            return {"query": params["query"], "session": request.get()}

        ctx = ToolContext(execute, None, lambda: False, max_parallel=2, warm_delegations=warm)
        with patch("ai_assistant.orchestration.nodes.tool.ThreadPoolExecutor", wraps=ThreadPoolExecutor) as pool:
            results = _run_batch(ctx, self.calls)
        self.assertEqual(results, [{"query": str(i), "session": "session"} for i in range(3)])
        pool.assert_called_once_with(max_workers=2)

    def test_cancellation_and_error_have_separate_slots(self):
        run = Mock(side_effect=[{"answer": 1}, RuntimeError("unavailable")])
        ctx = ToolContext(run, None, Mock(side_effect=[False, False, True]), max_parallel=1)
        with self.assertLogs("agent.tool", level="ERROR"):
            results = _run_batch(ctx, self.calls)
        self.assertEqual(results, [{"answer": 1}, {"error": "Tool exception: unavailable"},
                                   {"error": "Tool batch branch cancelled."}])
        self.assertEqual(run.call_count, 2)
