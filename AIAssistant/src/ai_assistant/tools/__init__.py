"""Tools package: re-exports load lazily from their owning submodules.

Importing ``ai_assistant.tools.action_manifest`` must not pull pydantic in
through the registry/schema when the package root is imported; the
model-in-loop eval runs with only the runtime lock and imports that module.
"""
from __future__ import annotations

import importlib
from typing import Any

_LAZY_ATTRIBUTES: dict[str, tuple[str, str]] = {
    "ToolRegistry": (".registry", "ToolRegistry"),
    "action_catalog": (".action_manifest", "action_catalog"),
    "action_ids": (".action_manifest", "action_ids"),
    "action_intents": (".action_manifest", "action_intents"),
    "build_tool_models": (".schema", "build_tool_models"),
    "canonical_action": (".action_manifest", "canonical_action"),
    "create_tool_registry": (".factory", "create_tool_registry"),
    "grammar_schema": (".schema", "grammar_schema"),
    "reload_manifest": (".action_manifest", "reload_manifest"),
    "validate_action_params": (".action_manifest", "validate_action_params"),
    "validate_tool_call": (".validation", "validate_tool_call"),
}

__all__ = [
    "ToolRegistry",
    "action_catalog",
    "action_ids",
    "action_intents",
    "build_tool_models",
    "canonical_action",
    "create_tool_registry",
    "grammar_schema",
    "reload_manifest",
    "validate_action_params",
    "validate_tool_call",
]


def __getattr__(name: str) -> Any:
    """Load a re-exported name from its owning submodule on first access."""
    try:
        module_suffix, attr = _LAZY_ATTRIBUTES[name]
    except KeyError:
        msg = f"module {__name__!r} has no attribute {name!r}"
        raise AttributeError(msg) from None
    return getattr(importlib.import_module(module_suffix, __name__), attr)
