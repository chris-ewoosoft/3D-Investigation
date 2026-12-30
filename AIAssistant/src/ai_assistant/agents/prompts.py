"""Agent system-prompt builder — no LLM calls, no I/O."""
from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ai_assistant.ports import AgentToolCatalog


def build_agent_system_prompt(
    tool_registry: "AgentToolCatalog | str | None" = None,
    language: str = "vi",
) -> str:
    """The scheduler selects tools. A text response never needs their schemas."""
    if isinstance(tool_registry, str):
        language = tool_registry
    target = "Vietnamese" if language == "vi" else "English"
    return (
        f"Respond to the user in {target}. Answer the current question directly and concisely. "
        "For how-to questions, give concrete steps in order. "
        "Never emit tool calls or pretend to perform actions. /no_think"
    )
