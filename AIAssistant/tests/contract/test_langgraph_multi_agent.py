"""Explicit request contracts across routing, retrieval and Desktop resume."""
import unittest

from ai_assistant.domain.memory import summarize_messages as _summarize_messages
from tests.contract.test_five_cases import DESKTOP, DIRECT, RAG, WEB, Harness


class LangGraphMultiAgentTests(unittest.TestCase):
    def test_context_compactor_keeps_task_and_stays_bounded(self):
        messages = [
            {"role": "system", "content": "SYSTEM " + "x" * 9000},
            {"role": "user", "content": "original task"},
        ]
        messages.extend(
            {"role": "user", "content": "observation " + "y" * 5000}
            for _ in range(8)
        )
        compacted = _summarize_messages(messages)
        self.assertLessEqual(sum(len(item["content"]) for item in compacted), 32000)
        self.assertIn("original task", "\n".join(item["content"] for item in compacted))

    def test_internal_request_is_grounded_before_model(self):
        order = []
        run = Harness(["Teamlead trong dự án là ai?"])
        def execute(tool, params):
            order.append(tool)
            return {"found": True, "hits": [{"text": "Teamlead evidence", "source_path": "roles.md"}]}
        def answer(messages, _):
            order.append("model")
            self.assertIn("Teamlead evidence", messages[-1]["content"])
            return "Teamlead"
        run.options.update(execute=execute, response_stream_complete=answer)
        self.assertEqual(run.finish()["steps"][-1]["content"], "Teamlead")
        self.assertEqual(order, ["rag_search", "model"])

    def test_mixed_plan_preserves_answers_and_desktop_ack(self):
        run = Harness([RAG[0], DIRECT[0], DESKTOP[4]])
        state = run.finish()
        self.assertEqual([name for name, _ in run.calls], ["rag_search", "application_action"])
        self.assertEqual(run.acks, ["viewer.load_2d"])
        answer = state["steps"][-1]["content"]
        self.assertLess(answer.index("Result 0"), answer.index("Result 1"))
        self.assertIn("viewer.load_2d", answer)

    def test_oversized_observation_is_compacted_and_private_data_stays_off_web(self):
        run = Harness([RAG[0], WEB[0]])
        def execute(tool, params):
            if tool == "rag_search":
                return {"found": True, "hits": [{"text": "PRIVATE-" + "x" * 40000}]}
            self.assertEqual(params["query"], WEB[0])
            return {"found": True, "results": [{"url": "https://example.org", "snippet": "Gold"}]}
        batches = []
        def generate(messages, temp):
            batches.append(messages[-1]["content"])
            return run.generate(messages, temp)
        run.options.update(execute=execute, batch_complete=generate)
        self.assertFalse(run.finish()["failed"])
        self.assertLess(len(batches[0]), 2000)
        self.assertNotIn("PRIVATE-", batches[1])

    def test_one_delegation_and_verification_per_query(self):
        run = Harness(WEB, select_specialist=lambda *_: {"specialist": "research", "idempotency_key": "key"})
        steps = run.finish()["steps"]
        self.assertEqual(sum(s["type"] == "delegation" for s in steps), 3)
        self.assertEqual(sum(s["type"] == "verification" for s in steps), 3)

    def test_unrelated_ui_ack_blocks_the_next_step(self):
        run = Harness(DESKTOP)
        state = run.ack(run.turn(), action="admin.logout")
        self.assertTrue(state["failed"])
        self.assertEqual(len(run.calls), 1)
        self.assertFalse(state["pending_tool"])
