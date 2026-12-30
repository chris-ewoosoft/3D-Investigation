"""User-visible text and structured model response contracts."""
from __future__ import annotations

import os
import sys
import threading
import types
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from ai_assistant.agents.completion import (
    _VisibleTextFilter,
    streaming_text_completion,
    structured_completion,
)


class _FakeRuntime:
    """Minimal LLMRuntime double exposing ``llm`` and ``llm_lock``.

    The loop reaches the backend through the protocol method ``generate``;
    ``create_chat_completion`` stays alongside it because the real backend's
    ``generate`` delegates there.
    """

    def __init__(self, response: dict | None = None, *, has_llm: bool = True) -> None:
        self.llm = None if not has_llm else MagicMock()
        if self.llm is not None and response is not None:
            self.llm.generate.return_value = response
            self.llm.create_chat_completion.return_value = response
        self.llm_lock = threading.Lock()


class StreamingTextCompletionTests(unittest.TestCase):
    def test_remote_text_never_dispatches_or_displays_generated_tool_calls(self):
        for message in ({"tool_calls": [{"function": {"name": "write_file"}}], "content": "saved"},
                        {"content": 42}):
            response = {"choices": [{"message": message}]}
            with patch.dict(os.environ, {"AGENT_HYBRID_POLICY": "cloud_allowed"}):
                answer = streaming_text_completion(
                    [], 64, 0.1, _FakeRuntime(None, has_llm=False),
                    lambda: "openai", lambda *args, **kwargs: response,
                    lambda *_: None, self.fail, lambda: False,
                )
            self.assertEqual(answer, "")

    def test_local_stream_emits_plain_deltas_and_filters_split_think_tags(self) -> None:
        runtime = _FakeRuntime()

        def chunks():
            yield {"choices": [{"delta": {"content": "<thi"}}]}
            yield {"choices": [{"delta": {"content": "nk>secret"}}]}
            yield {"choices": [{"delta": {"content": "</think>Visible "}}]}
            yield {"choices": [{"delta": {"content": "answer"}}]}

        runtime.llm.generate.return_value = chunks()
        deltas: list[str] = []
        answer = streaming_text_completion(
            [{"role": "user", "content": "hi"}],
            64,
            0.1,
            runtime,
            lambda: "llama_cpp",
            MagicMock(),
            lambda *_args: None,
            deltas.append,
            lambda: False,
        )
        self.assertEqual(answer, "Visible answer")
        self.assertEqual("".join(deltas), answer)
        self.assertTrue(runtime.llm.generate.call_args.kwargs["stream"])
        sent_messages = runtime.llm.generate.call_args.kwargs["messages"]
        self.assertIn("response mode", sent_messages[-1]["content"])

    def test_remote_response_falls_back_to_one_complete_delta(self) -> None:
        response = {
            "choices": [{"message": {"content": "remote answer"}}],
            "usage": {"prompt_tokens": 2, "completion_tokens": 3},
        }
        deltas: list[str] = []
        usage: list[tuple[int, int]] = []
        with patch.dict(os.environ, {"AGENT_HYBRID_POLICY": "cloud_allowed"}):
            answer = streaming_text_completion(
                [], 64, 0.1, _FakeRuntime(None, has_llm=False),
                lambda: "openai", lambda *args, **kwargs: response,
                lambda first, second: usage.append((first, second)),
                deltas.append, lambda: False,
            )
        self.assertEqual(answer, "remote answer")
        self.assertEqual(deltas, ["remote answer"])
        self.assertEqual(usage, [(2, 3)])

    def test_cancelled_remote_response_does_not_emit_a_delta(self) -> None:
        response = {"choices": [{"message": {"content": "late"}}], "usage": {}}
        deltas: list[str] = []
        with patch.dict(os.environ, {"AGENT_HYBRID_POLICY": "cloud_allowed"}):
            answer = streaming_text_completion(
                [], 64, 0.1, _FakeRuntime(None, has_llm=False),
                lambda: "openai", lambda *args, **kwargs: response,
                lambda *_args: None, deltas.append, lambda: True,
            )
        self.assertEqual(answer, "late")
        self.assertEqual(deltas, [])

    def test_cancel_stops_before_later_chunks(self) -> None:
        runtime = _FakeRuntime()
        runtime.llm.generate.return_value = iter([
            {"choices": [{"delta": {"content": "first"}}]},
            {"choices": [{"delta": {"content": "second"}}]},
        ])
        checks = iter([False, True])
        answer = streaming_text_completion(
            [], 64, 0.1, runtime, lambda: "llama_cpp", MagicMock(),
            lambda *_args: None, lambda _delta: None,
            lambda: next(checks, True),
        )
        self.assertEqual(answer, "first")

    def test_visible_filter_flushes_partial_non_tag_suffix(self) -> None:
        filter_ = _VisibleTextFilter()
        self.assertEqual(filter_.feed(""), "")
        self.assertEqual(filter_.feed("hello <th"), "hello ")
        self.assertEqual(filter_.feed("ere"), "<there")
        self.assertEqual(filter_.finish(), "")

    def test_local_stream_handles_empty_chunks_threshold_flush_and_partial_tag_tail(self) -> None:
        runtime = _FakeRuntime()
        runtime.llm.generate.return_value = iter([
            {"choices": []},
            {"choices": [{"delta": {"content": "x" * 40}}]},
            {"choices": [{"delta": {"content": "<thi"}}]},
        ])
        deltas: list[str] = []
        answer = streaming_text_completion(
            [], 64, 0.1, runtime, lambda: "llama_cpp", MagicMock(),
            lambda *_args: None, deltas.append, lambda: False,
        )
        self.assertEqual(answer, "x" * 40 + "<thi")
        self.assertEqual("".join(deltas), answer)

    def test_unclosed_think_block_emits_nothing(self) -> None:
        runtime = _FakeRuntime()
        runtime.llm.generate.return_value = iter([
            {"choices": [{"delta": {"content": "<think>secret"}}]},
        ])
        deltas: list[str] = []
        answer = streaming_text_completion(
            [], 64, 0.1, runtime, lambda: "llama_cpp", MagicMock(),
            lambda *_args: None, deltas.append, lambda: False,
        )
        self.assertEqual(answer, "")
        self.assertEqual(deltas, [])


class StructuredCompletionTests(unittest.TestCase):
    """Coverage for the planner/critic JSON decoder."""

    def test_remote_path(self) -> None:
        response = {
            "choices": [{"message": {"content": "  {\"passed\": true}  "}}],
            "usage": {"prompt_tokens": 12, "completion_tokens": 4},
        }
        # The structured decoder now runs the same ADR 0018 gate as the
        # constrained one, so exercising the remote branch means opting in.
        with (
            patch.dict(os.environ, {"AGENT_HYBRID_POLICY": "cloud_allowed"}),
            patch("ai_assistant.agents.completion.record_token_usage") as tok,
            patch("ai_assistant.agents.completion.record_llm_request") as req,
        ):
            out = structured_completion(
                [], 64, 0.0, {"type": "object"},
                _FakeRuntime(response),
                backend_mode_fn=lambda: "openai",
                openai_compatible_fn=lambda *a, **kw: response,
            )
        self.assertIn("passed", out)
        tok.assert_called_once_with(12, 4)
        self.assertEqual(req.call_args.args[:2], ("structured", True))

    def test_llama_path_with_fake_grammar(self) -> None:
        fake_grammar = SimpleNamespace(
            LlamaGrammar=SimpleNamespace(from_json_schema=MagicMock(return_value=object()))
        )
        fake_grammar_module = types.ModuleType("llama_cpp.llama_grammar")
        fake_grammar_module.LlamaGrammar = fake_grammar.LlamaGrammar
        response = {"choices": [{"message": {"content": '{"decision":"continue"}'}}]}
        runtime = _FakeRuntime(response)
        with patch.dict(sys.modules, {
            "llama_cpp": SimpleNamespace(__path__=[]),
            "llama_cpp.llama_grammar": fake_grammar_module,
        }):
            out = structured_completion(
                [], 64, 0.0, {"type": "object"},
                runtime,
                backend_mode_fn=lambda: "llama_cpp",
                openai_compatible_fn=lambda *a, **kw: response,
            )
        self.assertIn("decision", out)

    def test_llama_path_decoder_error_wrapped(self) -> None:
        runtime = _FakeRuntime({})
        runtime.llm.generate.side_effect = ValueError("bad completion")
        fake_grammar_module = types.ModuleType("llama_cpp.llama_grammar")
        fake_grammar_module.LlamaGrammar = SimpleNamespace(
            from_json_schema=MagicMock(return_value=object())
        )
        # Keep this exception-boundary test independent of an installed
        # llama-cpp package. Its module-level stdout/stderr suppressors own
        # process handles, while this test only needs a grammar sentinel.
        with (
            patch.dict(sys.modules, {
                "llama_cpp": SimpleNamespace(__path__=[]),
                "llama_cpp.llama_grammar": fake_grammar_module,
            }),
            self.assertRaises(RuntimeError),
        ):
            structured_completion(
                [], 64, 0.0, {"type": "object"},
                runtime,
                backend_mode_fn=lambda: "llama_cpp",
                openai_compatible_fn=lambda *a, **kw: {},
            )


if __name__ == "__main__":
    unittest.main()
