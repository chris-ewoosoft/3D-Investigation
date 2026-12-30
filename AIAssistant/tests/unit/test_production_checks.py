"""Production decisions independent of network and optional SDKs."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "evals"))
from agent_response import final_answer, local_target
from production_checks import native_stats, observations, quality_failures


class ProductionTests(unittest.TestCase):
    def test_agent(self):
        payload = {"status": "completed", "steps": [{"type": "final_answer", "content": "safe"}]}
        self.assertEqual(final_answer(payload), "safe")
        for bad in ({}, None, dict(payload, status="failed"), dict(payload, steps=[]),
                    dict(payload, steps=[{"type": "final_answer", "content": " "}])):
            with self.assertRaises(ValueError):
                final_answer(bad)
        self.assertTrue(local_target("http://127.0.0.1:8080"))
        self.assertFalse(local_target("https://example.org"))
        self.assertFalse(local_target("https://other@localhost"))

    def test_quality(self):
        rows = [{"lang": lang, "task": 1} for lang in ("vi", "en")]
        report = {"cases": rows, "thresholds": {"task": 0.8},
                  "negative_controls": [{"name": "n", "status": "measured", "score": 0, "expect_below": 0.5}]}
        self.assertFalse(quality_failures(report, ("task",), True))
        for bad in (None, False, float("nan"), -1, 1.1, 0.75):
            rows[0]["task"] = bad
            self.assertTrue(quality_failures(report, ("task",), True))
        rows[0]["task"] = 1
        report["negative_controls"][0]["status"] = "skipped"
        self.assertTrue(quality_failures(report, ("task",), True))

    def test_observations(self):
        case = {"name": "a", "result_k": 1, "reference": "fixed"}
        data = {"cases": [case]}
        row = {"name": "a", "response": "new", "retrieved_ids": [2], "retrieved_contexts": ["text"],
               "latency_ms": 42, "reference": "changed"}
        self.assertEqual(observations(data, [row], "ragas", 42)["p95"], 42)
        self.assertEqual(case["reference"], "fixed")
        self.assertEqual(case["observed_ids"], [2])
        for invalid in ([], [row, row], [dict(row, latency_ms=43)], [dict(row, retrieved_ids=[])],
                        [dict(row, response="")], [dict(row, name="b")]):
            with self.assertRaises(ValueError):
                observations(data, invalid, "ragas", 42)
        observations(data, [dict(row, tools_called=[], actual_output="answer")], "deepeval", 42)
        self.assertEqual(case["actual_output"], "answer")

    def test_native(self):
        row = {"vars": {"id": "a"}, "success": True}
        stats = {"successes": 1, "errors": 0, "failures": 0}
        report = {"results": {"results": [row], "stats": stats}}
        self.assertEqual(native_stats(report, {"a"}), stats)
        with self.assertRaises(ValueError):
            native_stats(report, {"b"})
        stats["errors"] = 1
        with self.assertRaises(ValueError):
            native_stats(report, {"a"})
