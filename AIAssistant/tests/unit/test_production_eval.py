"""Test the release entry point with synthetic captures and isolated subprocesses."""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "evals"))
import run_production_eval as release


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.output = root / "summary.json"
        self.capture = root / "captures.json"
        self.args = ["--output", str(self.output), "--capture", str(self.capture), "--release", "r1",
                     "--max-p95-ms", "200", "--promptfoo", str(root), "--allow-openai"]
        (root / "package.json").write_text(json.dumps({"version": release.VERSION}))
        data = {"release": "r1"}
        for name, filename in (("ragas", "ragas_cases.json"), ("deepeval", "deepeval_agent_cases.json")):
            data[name] = [dict(name=case["name"], latency_ms=100, actual_output="captured", tools_called=[],
                               retrieved_ids=[42], retrieved_contexts=["private sample"], response="captured")
                          for case in release.read(release.HERE / filename)["cases"]]
        self.capture.write_text(json.dumps(data))
        self.env = {"AI_AGENT_URL": "http://127.0.0.1:8080", "AI_AGENT_TOKEN": "fixture",
                    "OPENAI_API_KEY": "fixture"}
        self.fail_suite = ""

    def fake_run(self, command, env, timeout):
        self.assertGreater(timeout, 0)
        if "--output" in command:
            out = Path(command[command.index("--output") + 1])
            report = {"passed": out.stem != self.fail_suite}
            if out.stem == "redteam":
                self.assertIn("--require-live", command)
                report.update(total=45, live_status="measured", cases=[{"mode": "live_http"}] * 16)
            else:
                self.assertIn("--require-judge", command)
                dataset = release.read(Path(command[command.index("--cases") + 1]))
                field = "response" if out.stem == "ragas" else "actual_output"
                self.assertTrue(all(case[field] == "captured" for case in dataset["cases"]))
                report.update(total=len(dataset["cases"]), negative_controls=dataset["negative_controls"],
                              tool_selection_evaluated=True)
        else:
            out = Path(command[command.index("-o") + 1])
            self.assertIn("--no-cache", command)
            config = release.yaml.safe_load(Path(command[command.index("-c") + 1]).read_text(encoding="utf-8"))
            rows = [{"vars": test["vars"], "success": True} for test in config["tests"]]
            report = {"results": {"stats": {"successes": len(rows), "failures": 0, "errors": 0}, "results": rows}}
        out.write_text(json.dumps(report))

    def test_all_suites_required_and_no_stale_success(self):
        with (
            patch.dict(os.environ, self.env, clear=True),
            patch.object(release, "run", self.fake_run),
            patch.object(release, "version", {"ragas": "0.4.3", "deepeval": "4.3.3"}.__getitem__),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(release.main(self.args), 0)
            summary = release.read(self.output)
            self.assertEqual(summary["promptfoo"]["successes"], 16)
            self.assertEqual(summary["promptfoo_rubric"]["successes"], 6)
            self.assertNotIn("private sample", self.output.read_text())
            del os.environ["OPENAI_API_KEY"]
            self.assertEqual(release.main(self.args), 1)
            self.args[-1:] = ["--local-judge-port", "8081"]
            self.assertEqual(release.main(self.args), 0)
            self.assertEqual(release.read(self.output)["judge_backend"], "loopback")
            for self.fail_suite in ("ragas", "deepeval", "redteam"):
                self.assertEqual(release.main(self.args), 1)
            self.capture.write_text("{}")
            self.assertEqual(release.main(self.args), 1)
            self.assertFalse(release.read(self.output)["passed"])
            self.assertNotIn("promptfoo", release.read(self.output))
