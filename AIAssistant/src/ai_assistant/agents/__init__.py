"""Agents package: re-exports load lazily from their owning submodules.

Importing ``ai_assistant.agents.completion`` must stay framework-free: the
model-in-loop eval runs it without pydantic/langgraph installed, so the
pydantic-backed request models cannot load at package import time.
"""
from __future__ import annotations

import importlib
from typing import Any

_LAZY_ATTRIBUTES: dict[str, tuple[str, str]] = {
    "PLANNER_JSON_SCHEMA": (".completion", "PLANNER_JSON_SCHEMA"),
    "AgentApproveRequest": (".models", "AgentApproveRequest"),
    "AgentCancelRequest": (".models", "AgentCancelRequest"),
    "AgentExecuteRequest": (".models", "AgentExecuteRequest"),
    "AgentUiActionResultRequest": (".models", "AgentUiActionResultRequest"),
    "MemoryPendingStore": (".pending_store", "MemoryPendingStore"),
    "RunDeps": (".deps", "RunDeps"),
    "build_agent_system_prompt": (".prompts", "build_agent_system_prompt"),
    "run_langgraph_agent": (".runner", "run_langgraph_agent"),
    "structured_completion": (".completion", "structured_completion"),
}

__all__ = [
    "PLANNER_JSON_SCHEMA",
    "AgentApproveRequest",
    "AgentCancelRequest",
    # Models
    "AgentExecuteRequest",
    "AgentUiActionResultRequest",
    # In-memory pending store (the file-backed adapter is injected; ADR 0003)
    "MemoryPendingStore",
    # Dependency bundle (ADR 0013)
    "RunDeps",
    # Prompts
    "build_agent_system_prompt",
    # Completion
    # Runner
    "run_langgraph_agent",
    "structured_completion",
]


def __getattr__(name: str) -> Any:
    """Load a re-exported name from its owning submodule on first access."""
    try:
        module_suffix, attr = _LAZY_ATTRIBUTES[name]
    except KeyError:
        msg = f"module {__name__!r} has no attribute {name!r}"
        raise AttributeError(msg) from None
    return getattr(importlib.import_module(module_suffix, __name__), attr)
