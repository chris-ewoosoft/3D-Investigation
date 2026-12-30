"""Response contracts and hybrid routing policy for the current agent."""
from __future__ import annotations

import threading
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock

from ai_assistant.agents.completion import PLANNER_JSON_SCHEMA, streaming_text_completion, structured_completion

THINK_TAG = "<think>"
THINK_CLOSE = "</think>"


class _FakeRuntime:
    """Minimal stand-in for the llama.cpp runtime adapter.

    ``generate`` is the protocol method the loop calls (the real backend's
    ``generate`` delegates to ``create_chat_completion``).
    """

    def __init__(self, response: dict) -> None:
        completion = MagicMock(return_value=response)
        self.llm = SimpleNamespace(generate=completion, create_chat_completion=completion)
        self.llm_lock = threading.Lock()


def _llama_response(content) -> dict:
    return {"choices": [{"message": {"content": content}}], "usage": {}}


class StructuredDecoderGuardTests(unittest.TestCase):
    def test_non_string_content_is_a_hard_failure(self):
        import os
        from unittest import mock

        # The remote branch needs the ADR 0018 opt-in: the policy gate is
        # hoisted above the decode wrapper, so a bare local_only default
        # refuses before any decoding happens.
        with mock.patch.dict(os.environ, {"AGENT_HYBRID_POLICY": "cloud_allowed"}):
            with self.assertRaises(RuntimeError) as caught:
                structured_completion(
                    [], 64, 0.0, {"type": "object"}, _FakeRuntime(_llama_response(None)),
                    backend_mode_fn=lambda: "openai",
                    openai_compatible_fn=lambda *a, **kw: _llama_response(None),
                )
        self.assertIn("no text content", str(caught.exception))

    def test_think_tags_are_stripped_from_the_structured_answer(self):
        import os
        from unittest import mock

        with mock.patch.dict(os.environ, {"AGENT_HYBRID_POLICY": "cloud_allowed"}):
            out = structured_completion(
                [], 64, 0.0, {"type": "object"},
                _FakeRuntime(_llama_response("")),
                backend_mode_fn=lambda: "openai",
                openai_compatible_fn=lambda *a, **kw: _llama_response(
                    THINK_TAG + " checking " + THINK_CLOSE + '{"passed": true}'
                ),
            )
        self.assertEqual(out, '{"passed": true}')



class CompletionTests(unittest.TestCase):
    def test_planner_json_schema_structure(self) -> None:
        """PLANNER_JSON_SCHEMA has correct structure."""
        self.assertIn("type", PLANNER_JSON_SCHEMA)
        self.assertEqual(PLANNER_JSON_SCHEMA["type"], "object")

    def test_planner_json_schema_declares_the_execution_contract(self) -> None:
        """Unknown clauses may only be classified, never expanded into tool calls."""
        properties = PLANNER_JSON_SCHEMA["properties"]
        self.assertEqual(
            properties["step_kinds"]["items"]["enum"],
            ["rag_search", "web_search", "direct", "application_action"],
        )
        self.assertEqual(set(properties), {"requires_plan", "steps", "step_kinds"})
        self.assertEqual(set(PLANNER_JSON_SCHEMA["required"]), set(properties))


class HybridPolicyGateTests(unittest.TestCase):
    """Enforce local-only policy before sending any private context."""

    def _call(self, backend: str):
        runtime = _FakeRuntime(_llama_response("x"))
        runtime.llm.generate.return_value = iter([{"choices": [{"delta": {"content": "x"}}]}])
        return streaming_text_completion(
            [{"role": "user", "content": "hi"}], 8, 0.0, runtime, lambda: backend,
            MagicMock(return_value=_llama_response("x")), lambda *_: None, lambda _: None, lambda: False,
        )

    def test_remote_backend_is_blocked_without_cloud_opt_in(self) -> None:
        import os
        from unittest import mock

        with mock.patch.dict(os.environ, {}):
            os.environ.pop("AGENT_HYBRID_POLICY", None)
            with self.assertRaises(RuntimeError) as caught:
                self._call("openai")
        self.assertIn("AGENT_HYBRID_POLICY", str(caught.exception))

    def test_remote_backend_runs_once_cloud_is_opted_in(self) -> None:
        import os
        from unittest import mock

        with mock.patch.dict(os.environ, {"AGENT_HYBRID_POLICY": "cloud_allowed"}):
            result = self._call("openai")
        self.assertEqual(result, "x")

    def _call_structured(self, backend: str):
        return structured_completion(
            [{"role": "user", "content": "hi"}],
            8, 0.0, {"type": "object"},
            _FakeRuntime(_llama_response("x")),
            backend_mode_fn=lambda: backend,
            openai_compatible_fn=MagicMock(return_value=_llama_response("x")),
        )

    def test_structured_remote_backend_is_blocked_without_cloud_opt_in(self):
        """The structured decoder runs the same gate, hoisted above the
        decode wrapper: the refusal must not be relabelled as a decoding
        failure (finding 16)."""
        import os
        from unittest import mock

        with mock.patch.dict(os.environ, {}):
            os.environ.pop("AGENT_HYBRID_POLICY", None)
            with self.assertRaises(RuntimeError) as caught:
                self._call_structured("openai")
        self.assertIn("AGENT_HYBRID_POLICY", str(caught.exception))
        self.assertNotIn("decoding failed", str(caught.exception))

    def test_structured_local_backend_is_unaffected_by_the_policy(self):
        import os
        import sys
        import types
        from unittest import mock
        fake_grammar = SimpleNamespace(
            LlamaGrammar=SimpleNamespace(from_json_schema=lambda schema: object())
        )
        fake_grammar_module = types.ModuleType("llama_cpp.llama_grammar")
        fake_grammar_module.LlamaGrammar = fake_grammar.LlamaGrammar
        with mock.patch.dict(os.environ, {}):
            os.environ.pop("AGENT_HYBRID_POLICY", None)
            with mock.patch.dict(sys.modules, {
                "llama_cpp": types.ModuleType("llama_cpp"),
                "llama_cpp.llama_grammar": fake_grammar_module,
            }):
                self.assertEqual(self._call_structured("llama_cpp"), "x")

    def test_local_backend_is_unaffected_by_the_policy(self) -> None:
        import os
        from unittest import mock

        with mock.patch.dict(os.environ, {}):
            os.environ.pop("AGENT_HYBRID_POLICY", None)
            self.assertEqual(self._call("llama_cpp"), "x")


if __name__ == "__main__":
    unittest.main()
