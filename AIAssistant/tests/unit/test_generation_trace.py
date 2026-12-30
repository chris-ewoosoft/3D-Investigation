"""Agent generation and plan boundaries."""
import json
import unittest
from unittest.mock import patch

from ai_assistant.observability import metrics, tracing
from ai_assistant.orchestration.helpers import completed_plan_steps
from tests.unit.test_observability import _FakeTracer


class GenerationTests(unittest.TestCase):
    def test_new_plan_invalidates_old_progress(self):
        steps = [{"type": "tool_result", "tool": "rag_search", "plan_step_index": 0, "result": {}},
                 {"type": "reflection", "tool": "step_answer", "plan_step_index": 0, "result": {"passed": True}},
                 {"type": "plan", "steps": ["new"]}]
        self.assertEqual(completed_plan_steps(steps, ["new"]), 0)

    def test_disabled_generation(self):
        with patch.object(tracing, "_get_tracer", return_value=None), tracing.span("agent.llm.completion", prompt_name="plan"):
            metrics.record_model_tokens(None, 1, 2)

    def test_loaded_model_name_even_when_usage_is_absent(self):
        from types import SimpleNamespace

        from ai_assistant.agents.completion import streaming_text_completion

        tracer = _FakeTracer()
        backend = SimpleNamespace(model_description="Qwen3-8B (Q4_K_M) — Text / Agent / Coder")
        with patch.object(tracing, "_get_tracer", return_value=tracer), patch.dict("os.environ", {}, clear=True):
            with tracing.span("agent.llm.response_stream", prompt_name="response"):
                backend.generate = lambda **_: iter([])
                streaming_text_completion([], 10, 0.1, SimpleNamespace(llm=backend), lambda: "llama_cpp",
                                          None, lambda *_: None, lambda _: None, lambda: False)
        attrs = dict(tracer.spans[0].attributes)
        self.assertEqual(attrs["agent.ai.model"], "Qwen3-8B")
        self.assertEqual(attrs["agent.ai.provider"], "llama_cpp")
        self.assertNotIn("agent.ai.input", attrs)

    def test_usage_and_first_visible_token(self):
        tracer = _FakeTracer()
        with patch.object(tracing, "_get_tracer", return_value=tracer), patch.dict(
            "os.environ", {"AGENT_MODEL_PRICES_USD": '{"demo":[1,2]}'}, clear=True
        ), tracing.span("agent.llm.response_stream", trace_inputs={}, prompt_name="response"):
            metrics.record_model_tokens(type("Backend", (), {"model_description": "demo"})(), 100, 50)
            metrics.record_llm_ttft("streaming", 0.125)
        attrs = dict(tracer.spans[0].attributes)
        self.assertEqual(attrs["agent.ai.model"], "demo")
        self.assertEqual(attrs["agent.ai.input"], 100)
        self.assertAlmostEqual(attrs["agent.ai.cost"], 0.0002)
        self.assertEqual(attrs["agent.ai.ttft_ms"], 125)
        self.assertIn("agent.ai.first_token", attrs)

    def test_session_score_and_counts(self):
        from ai_assistant.agents.response import _close_trace

        tracer = _FakeTracer()
        with patch.object(tracing, "_get_tracer", return_value=tracer):
            for plan in (["one", "two"], []):
                cm = tracing.span("agent.session", trace_inputs={})
                _close_trace(cm.__enter__(), cm, "completed", {"plan": plan, "prior_plan": ["one", "two"], "steps": [
                    {"type": "tool_call", "tool": "rag_search"},
                    {"type": "tool_result"}, {"type": "step_answer"},
                    {"type": "reflection", "tool": "step_answer", "plan_step_index": 0, "result": {"passed": True}},
                ]}, 10)
        attrs = dict(tracer.spans[0].attributes)
        self.assertEqual(attrs["agent.ai.topic"], "rag_search")
        self.assertEqual(attrs["agent.ai.plan_completion"], 0.5)
        self.assertEqual(attrs["agent.ai.tool_call_count"], 1)
        self.assertTrue(attrs["agent.ai.memory_recalled"])
        self.assertNotIn("agent.ai.plan_completion", dict(tracer.spans[1].attributes))

    def test_no_billing_for_estimates_or_bad_rates(self):
        from ai_assistant.observability.generation import model_usage

        tracer = _FakeTracer()
        with patch.object(tracing, "_get_tracer", return_value=tracer):
            for rates in ("{}", '{"demo":[1]}', '{"demo":[-1,1]}', '{"demo":[1e308,0]}'):
                with patch.dict("os.environ", {"AGENT_MODEL_PRICES_USD": rates}, clear=True), tracing.span(
                    "agent.llm.completion", prompt_name="reason"
                ):
                    model_usage("demo", True, 2, 4, False)
                self.assertNotIn("agent.ai.cost", dict(tracer.spans[-1].attributes))
            with tracing.span("agent.llm.completion", prompt_name="reason"):
                model_usage("/private/path", False, 1, 2, True)
        attrs = dict(tracer.spans[-1].attributes)
        self.assertEqual(attrs["agent.ai.model"], "llama_cpp")
        self.assertEqual(attrs["agent.ai.estimated_tokens"], 3)
        self.assertNotIn("agent.ai.input", attrs)

    def test_safe_tool_results(self):
        self.assertEqual(tracing._tool_preview({"tool": "ok"}), {"tool": "ok"})
        self.assertEqual(tracing._tool_preview({"result": {"results": "CANARY"}}), {})
        data = json.loads(tracing._cloud_preview({"tool_results": [
            {"tool": "rag_search", "success": True, "plan_step_index": 2, "result": {
                "found": True, "results": ["CANARY"], "secret": "CANARY", "exit_code": "CANARY",
            }}
        ]}))
        self.assertEqual(data["tool_results"], [{
            "tool": "rag_search", "success": True, "plan_step_index": 2, "found": True, "result_count": 1,
        }])
