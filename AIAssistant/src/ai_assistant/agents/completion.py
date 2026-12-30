"""Text streaming and typed classification and answer groups for the agent."""
from __future__ import annotations

import json
import logging
import re
import sys
import time
from collections.abc import Callable
from typing import Any, cast

from ai_assistant.observability import record_llm_request, record_llm_ttft, record_token_usage
from ai_assistant.observability.metrics import record_llm_failure, record_model_identity, record_model_tokens
from ai_assistant.ports import LLMBackend, LLMRuntime

logger = logging.getLogger("ai_assistant.agents.completion")

_PLAIN_RESPONSE_DIRECTIVE = (
    "You are now in response mode. Return only the natural-language answer for the user. "
    "Do not emit JSON, a tool call, hidden reasoning, or planning commentary."
)

PLANNER_JSON_SCHEMA = {
    "type": "object",
    "properties": {
        "requires_plan": {"type": "boolean"},
        "steps": {"type": "array", "items": {"type": "string"}},
        "step_kinds": {"type": "array", "items": {
            "type": "string", "enum": ["rag_search", "web_search", "direct", "application_action"],
        }},
    },
    "required": ["requires_plan", "steps", "step_kinds"],
    "additionalProperties": False,
}

def _strip_think_tags(text: str) -> str:
    """Remove <think>...</think> blocks emitted by some reasoning models."""
    return re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL).strip()


def _remote_answer(response: dict[str, Any], record_usage: Callable[[int, int], None]) -> str:
    """A text-only response may never turn into a tool call."""
    usage = response.get("usage", {})
    in_tok, out_tok = usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0)
    if in_tok or out_tok:
        record_usage(in_tok, out_tok)
        record_model_tokens(None, in_tok, out_tok, remote=True)
    message = response.get("choices", [{}])[0].get("message", {})
    content = message.get("content", "")
    return "" if message.get("tool_calls") or not isinstance(content, str) else _strip_think_tags(content)


def _remote_leg_allowed(backend_mode_fn: Callable[[], str]) -> bool:
    """ADR 0018 / ADR 0015: enforce the hybrid policy before any remote call.

    Returns ``True`` when this completion may leave the box. ``backend_mode``
    alone must never be able to leak data out: the gate reads it, but the
    decision is made here, before the transport and before the decode-error
    wrapper, so the refusal is unambiguous.
    """
    if backend_mode_fn() == "llama_cpp":
        return False
    from ai_assistant.llm.inference import cloud_allowed
    if not cloud_allowed("non_sensitive"):
        msg = ("Remote inference blocked by AGENT_HYBRID_POLICY (local_only); "
               "set AGENT_HYBRID_POLICY=cloud_allowed to opt in")
        raise RuntimeError(msg)
    return True


class _VisibleTextFilter:
    """Remove ``<think>`` blocks even when their tags cross stream chunks."""

    _OPEN = "<think>"
    _CLOSE = "</think>"

    def __init__(self) -> None:
        self._buffer = ""
        self._inside = False

    @staticmethod
    def _partial_suffix(text: str, marker: str) -> int:
        for size in range(min(len(text), len(marker) - 1), 0, -1):
            if text.endswith(marker[:size]):
                return size
        return 0

    def feed(self, text: str) -> str:
        self._buffer += text
        visible: list[str] = []
        while self._buffer:
            if self._inside:
                end = self._buffer.find(self._CLOSE)
                if end < 0:
                    keep = self._partial_suffix(self._buffer, self._CLOSE)
                    self._buffer = self._buffer[-keep:] if keep else ""
                    break
                self._buffer = self._buffer[end + len(self._CLOSE):]
                self._inside = False
                continue
            start = self._buffer.find(self._OPEN)
            if start >= 0:
                visible.append(self._buffer[:start])
                self._buffer = self._buffer[start + len(self._OPEN):]
                self._inside = True
                continue
            keep = self._partial_suffix(self._buffer, self._OPEN)
            if keep:
                visible.append(self._buffer[:-keep])
                self._buffer = self._buffer[-keep:]
            else:
                visible.append(self._buffer)
                self._buffer = ""
            break
        return "".join(visible)

    def finish(self) -> str:
        if self._inside:
            self._buffer = ""
            return ""
        tail, self._buffer = self._buffer, ""
        return tail


def _visible_stream_delta(chunk: Any, text_filter: _VisibleTextFilter) -> str:
    """Extract and filter visible text from one llama.cpp stream chunk."""
    choices = chunk.get("choices", []) if isinstance(chunk, dict) else []
    choice = choices[0] if choices else {}
    delta = choice.get("delta", {}).get("content") or choice.get("text", "")
    if not isinstance(delta, str) or not delta:
        return ""
    return text_filter.feed(delta)


def _estimate_tokens_approx(text: str) -> int:
    """Rough char-based fallback when a streaming backend omits ``usage``."""
    return (len(text) + 3) // 4 if text else 0


def _stream_token_usage(
    chunk_usage: dict[str, Any] | None,
    messages: list[dict[str, Any]],
    output_text: str,
) -> tuple[int, int]:
    if isinstance(chunk_usage, dict):
        in_tok = int(chunk_usage.get("prompt_tokens", 0) or 0)
        out_tok = int(chunk_usage.get("completion_tokens", 0) or 0)
        if in_tok or out_tok:
            return in_tok, out_tok
    if not output_text:
        return 0, 0
    prompt_chars = sum(len(str(msg.get("content", ""))) for msg in messages)
    return (prompt_chars + 3) // 4 if prompt_chars else 0, _estimate_tokens_approx(output_text)


def streaming_text_completion(
    messages: list[dict[str, Any]],
    max_tokens: int,
    temperature: float,
    llm_runtime: LLMRuntime,
    backend_mode_fn: Callable[[], str],
    openai_compatible_fn: Callable[..., dict[str, Any]],
    record_token_usage_fn: Callable[[int, int], None],
    delta_sink: Callable[[str], None],
    cancel_checker: Callable[[], bool],
) -> str:
    """Generate user-visible prose and emit bounded deltas as it is produced.

    The scheduler uses structured generation separately for grouped answers.
    """
    response_messages = [*messages, {"role": "system", "content": _PLAIN_RESPONSE_DIRECTIVE}]
    remote_backend = _remote_leg_allowed(backend_mode_fn)
    record_model_identity(None if remote_backend else llm_runtime.llm, remote_backend)
    llm_started = time.monotonic()
    llm_ok = False
    if remote_backend:
        try:
            response = openai_compatible_fn(
                response_messages,
                max_tokens=max_tokens,
                temperature=temperature,
            )
            llm_ok = True
        finally:
            record_llm_failure("streaming", None if llm_ok else sys.exception())
            record_llm_request("streaming", llm_ok, time.monotonic() - llm_started)
        content = _remote_answer(response, record_token_usage_fn)
        if content and not cancel_checker():
            delta_sink(content)
        return content

    backend = cast(LLMBackend, llm_runtime.llm)
    text_filter = _VisibleTextFilter()
    parts: list[str] = []
    pending: list[str] = []
    pending_chars = 0
    last_flush = time.monotonic()
    ttft_recorded = False

    def flush() -> None:
        nonlocal pending_chars, last_flush
        if not pending:
            return
        delta = "".join(pending)
        pending.clear()
        pending_chars = 0
        last_flush = time.monotonic()
        parts.append(delta)
        delta_sink(delta)

    def mark_first_token() -> None:
        nonlocal ttft_recorded
        if not ttft_recorded:
            ttft_recorded = True
            record_llm_ttft("streaming", time.monotonic() - llm_started)

    stream: Any = None
    stream_usage: dict[str, Any] | None = None
    try:
        stream = backend.generate(
            messages=response_messages,
            max_tokens=max_tokens,
            temperature=temperature,
            repeat_penalty=1.1,
            stream=True,
        )
        for chunk in stream:
            if isinstance(chunk, dict) and isinstance(chunk.get("usage"), dict):
                stream_usage = chunk["usage"]
            if cancel_checker():
                break
            visible = _visible_stream_delta(chunk, text_filter)
            if not visible:
                continue
            mark_first_token()
            pending.append(visible)
            pending_chars += len(visible)
            if pending_chars >= 32 or time.monotonic() - last_flush >= 0.03:
                flush()
        tail = text_filter.finish()
        if tail:
            mark_first_token()
            pending.append(tail)
        flush()
        llm_ok = True
    finally:
        close = getattr(stream, "close", None)
        if callable(close):
            close()
        in_tok, out_tok = _stream_token_usage(stream_usage, response_messages, "".join(parts))
        if in_tok or out_tok:
            record_token_usage_fn(in_tok, out_tok)
            usage = stream_usage or {}
            record_model_tokens(backend, in_tok, out_tok, estimated=not (
                int(usage.get("prompt_tokens") or 0) or int(usage.get("completion_tokens") or 0)
            ))
        record_llm_failure("streaming", None if llm_ok else sys.exception())
        record_llm_request("streaming", llm_ok, time.monotonic() - llm_started)
    return "".join(parts)


def structured_completion(messages: list[dict[str, Any]], max_tokens: int, temperature: float,
                          schema: dict[str, Any], llm_runtime: LLMRuntime,
                          backend_mode_fn: Callable[[], str],
                          openai_compatible_fn: Callable[..., dict[str, Any]]) -> str:
    """Generate a typed classification or answer group with a given JSON Schema."""
    # Check policy outside the decode-error handler so refusals stay explicit.
    remote_backend = _remote_leg_allowed(backend_mode_fn)
    record_model_identity(None if remote_backend else llm_runtime.llm, remote_backend)
    llm_started = time.monotonic()
    llm_ok = False
    try:
        if remote_backend:
            response = openai_compatible_fn(
                messages, max_tokens=max_tokens, temperature=temperature,
                response_format={"type": "json_object"},
            )
        else:
            backend = cast(LLMBackend, llm_runtime.llm)
            if getattr(backend, "supports_json_schema", False) is True:
                response = backend.generate(
                    messages=messages, max_tokens=max_tokens, temperature=temperature,
                    response_format={"type": "json_schema", "json_schema": {
                        "name": "agent_plan", "schema": schema, "strict": True,
                    }},
                )
            else:
                from llama_cpp.llama_grammar import LlamaGrammar
                response = backend.generate(
                    messages=messages, max_tokens=max_tokens, temperature=temperature,
                    repeat_penalty=1.1, stream=False,
                    grammar=LlamaGrammar.from_json_schema(json.dumps(schema)),
                )
        llm_ok = True
    except Exception as error:
        record_llm_failure("structured", error)
        msg = f"Structured JSON decoding failed: {error}"
        raise RuntimeError(msg) from error
    finally:
        record_llm_request("structured", llm_ok, time.monotonic() - llm_started)

    usage = response.get("usage", {})
    in_tok, out_tok = usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0)
    if in_tok or out_tok:
        record_token_usage(in_tok, out_tok)
        record_model_tokens(None if remote_backend else backend, in_tok, out_tok, remote=remote_backend)
    content = response.get("choices", [{}])[0].get("message", {}).get("content", "")
    if not isinstance(content, str):
        # RuntimeError (not TypeError): same decoder contract as above.
        msg = "Structured decoder returned no text content"
        raise RuntimeError(msg)  # noqa: TRY004
    content = _strip_think_tags(content)
    logger.info("Structured LLM response length: %d", len(content))
    return content
