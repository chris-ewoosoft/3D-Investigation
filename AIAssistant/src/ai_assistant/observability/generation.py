"""Bounded generation attributes for the current agent invocation."""
from __future__ import annotations

import json
import math
import os
import re
from contextvars import ContextVar
from datetime import datetime, timezone
from typing import Any

active_generation: ContextVar[Any] = ContextVar("active_generation", default=None)


def model_identity(model: str, remote: bool) -> str:
    span = active_generation.get()
    if span is None:
        return ""
    provider = "openai_compatible" if remote else "llama_cpp"
    # A deployment alias avoids exposing local model paths or backend descriptions.
    alias = os.getenv("AGENT_TRACE_MODEL", "") or model.partition(" ")[0]
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:+-]{0,127}", alias):
        alias = provider
    span.set_attribute("agent.ai.provider", provider)
    span.set_attribute("agent.ai.model", alias)
    return alias


def model_usage(model: str, remote: bool, inputs: int, outputs: int, estimated: bool) -> None:
    alias = model_identity(model, remote)
    span = active_generation.get()
    if span is None:
        return
    if estimated:
        span.set_attribute("agent.ai.estimated_tokens", inputs + outputs)
        return
    span.set_attribute("agent.ai.input", inputs)
    span.set_attribute("agent.ai.output", outputs)
    try:
        rates = json.loads(os.getenv("AGENT_MODEL_PRICES_USD", "{}"))[alias]
        if not isinstance(rates, list) or len(rates) != 2:
            return
        if not all(type(rate) in (float, int) and math.isfinite(rate) and rate >= 0 for rate in rates):
            return
        cost = (inputs * rates[0] + outputs * rates[1]) / 1_000_000
        if math.isfinite(cost):
            span.set_attribute("agent.ai.cost", cost)
    except (ValueError, TypeError, KeyError, OverflowError, RecursionError):
        # Pricing is optional and cannot block inference.
        return


def first_token(seconds: float) -> None:
    span = active_generation.get()
    if span is not None:
        span.set_attribute("agent.ai.first_token", datetime.now(timezone.utc).isoformat())
        span.set_attribute("agent.ai.ttft_ms", seconds * 1000)
