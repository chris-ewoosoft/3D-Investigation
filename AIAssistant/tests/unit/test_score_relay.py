"""Collector JSON score conversion and independent retry policy."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from ai_assistant.bootstrap.score_relay import factory


class ScoreRelayTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (directory / "langfuse").write_text("Authorization: example")
        (directory / "langsmith").write_text("Langsmith-Agent-Id: example\nLangsmith-Agent-Environment: production")
        self.client = self.enterContext(TestClient(factory(directory)))
        self.span = {
            "name": "agent.session", "traceId": "a" * 32, "spanId": "b" * 16,
            "attributes": [{"key": "agent.ai.plan_completion", "value": {"doubleValue": 0.5}}],
        }
        self.batch = {"resourceSpans": [{"scopeSpans": [{"spans": [self.span]}]}]}
        self.post = self.enterContext(patch("ai_assistant.bootstrap.score_relay.httpx.post"))

    def test_provider_ids_and_duplicate_delivery(self):
        self.assertEqual(self.client.get("/livez").status_code, 200)
        ids = set()
        for provider in ("langfuse", "langsmith"):
            for status in (201, 409):
                self.post.return_value = httpx.Response(status)
                self.assertEqual(self.client.post(f"/{provider}/v1/traces", json=self.batch).status_code, 200)
                data = self.post.call_args.kwargs["json"]
                ids.add(data["id"])
                if provider == "langfuse":
                    self.assertEqual(data["value"], 0.5)
                    self.assertEqual(data["traceId"], "a" * 32)
                    self.assertEqual(data["observationId"], "b" * 16)
                else:
                    self.assertEqual(data["score"], 0.5)
                    self.assertEqual(data["run_id"], "00000000-0000-0000-bbbb-bbbbbbbbbbbb")
                    self.assertEqual(data["address"], "lrn:agents/example/environments/production")
        self.assertEqual(len(ids), 1)

    def test_isolated_retry(self):
        for status, expected in [(404, 503), (429, 503), (502, 503), (403, 400)]:
            self.post.return_value = httpx.Response(status)
            self.assertEqual(self.client.post("/langsmith/v1/traces", json=self.batch).status_code, expected)
        self.post.side_effect = httpx.ConnectTimeout("test")
        self.assertEqual(self.client.post("/langfuse/v1/traces", json=self.batch).status_code, 503)

    def test_generation_update_is_bound_to_original_trace(self):
        url = "/generation/v1/traces"
        self.span["name"] = "agent.llm.response_stream"
        self.span.pop("attributes")
        update = self.enterContext(patch("ai_assistant.bootstrap.score_relay.httpx.patch"))
        update.return_value = httpx.Response(202)
        metadata = {"OTEL_TRACE_ID": "a" * 32, "OTEL_SPAN_ID": "b" * 16,
                    "otel.span.langfuse.observation.completion_start_time": "2026-01-01T00:00:00Z",
                    "cost_usd": 0.0002, "ls_provider": "llama_cpp"}
        run = {"name": self.span["name"], "extra": {"metadata": metadata},
               "prompt_tokens": 100, "completion_tokens": 50}

        def send():
            self.post.return_value = httpx.Response(200, json={"runs": [run]})
            return self.client.post(url, json=self.batch).status_code

        self.assertEqual(send(), 200)
        change = update.call_args.kwargs["json"]
        self.assertEqual(change["events"][0]["name"], "new_token")
        self.assertEqual(change["extra"]["metadata"]["usage_metadata"]["total_cost"], 0.0002)
        self.assertEqual(change["extra"]["metadata"]["usage_metadata"]["total_tokens"], 150)
        run["events"] = change["events"]
        metadata["usage_metadata"] = {}
        self.assertEqual(send(), 200)
        for key in ("OTEL_TRACE_ID", "OTEL_SPAN_ID"):
            with patch.dict(metadata, {key: "0"}):
                self.assertEqual(send(), 400)
        run["name"] = "agent.reason"
        self.assertEqual(send(), 400)
        update.assert_called_once()

    def test_generation_lookup_race(self):
        self.span["name"] = "agent.llm.completion"
        for response in (httpx.Response(200, json={"runs": []}), httpx.Response(503)):
            self.post.return_value = response
            self.assertEqual(self.client.post("/generation/v1/traces", json=self.batch).status_code, 503)
        self.post.side_effect = httpx.ReadTimeout("test")
        self.assertEqual(self.client.post("/generation/v1/traces", json=self.batch).status_code, 503)

    def test_only_numeric_plan_progress(self):
        for bad in (-1, 2, "0.5", True):
            self.span["attributes"][0]["value"]["doubleValue"] = bad
            self.assertEqual(self.client.post("/langfuse/v1/traces", json=self.batch).status_code, 422)
        self.span["attributes"] = [{"key": "input.value", "value": {"doubleValue": 1}}]
        self.assertEqual(self.client.post("/langsmith/v1/traces", json=self.batch).status_code, 422)
        self.post.assert_not_called()
