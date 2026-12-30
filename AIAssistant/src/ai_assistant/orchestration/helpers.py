"""Helper utilities shared across orchestration nodes."""
from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from typing import Any

from .state import Step, has_step_type


def current_user_request(state: Mapping[str, Any]) -> str:
    """Return the active run's user task, never an older history turn.

    Short-term memory prepends prior ``user``/``assistant`` turns before the
    current task, while tool/validation/resume steps append synthetic ``user``
    turns after it. Prefer the explicit ``task`` state channel recorded at
    graph entry; fall back to the first ``user`` message only when a caller
    built a bare single-turn state without ``task``.
    """
    task = state.get("task")
    if isinstance(task, str) and task:
        return task
    messages = state.get("messages") or []
    return next(
        (m.get("content", "") for m in messages if m.get("role") == "user"),
        "",
    )


def _current_attempt(steps: list[Step]) -> list[Step]:
    """Indexes restart at zero after replanning. Keep old observations for audit only."""
    for index in range(len(steps) - 1, -1, -1):
        if has_step_type(steps[index], "plan"):
            return steps[index + 1:]
    return steps


def completed_plan_steps(steps: list[Step], plan: list[str] | None) -> int:
    """Count consecutive accepted plan steps without double-counting retries."""
    if not plan:
        return 0
    reflections = [
        step for step in _current_attempt(steps)
        if has_step_type(step, "reflection") and (step.get("result") or {}).get("passed") is True
        and step.get("tool") in {"application_action", "step_answer"}
    ]
    indexed = [step for step in reflections if isinstance(step.get("plan_step_index"), int)]
    if not indexed:
        return min(len(reflections), len(plan))
    accepted = {
        step["plan_step_index"] for step in indexed
        if 0 <= step["plan_step_index"] < len(plan)
    }
    completed = 0
    while completed in accepted:
        completed += 1
    return completed


_PROJECT_ROLE_ALIASES: dict[str, tuple[str, ...]] = {
    "devmanager": ("dev manager", "development manager", "quan ly phat trien"),
    "project manager": ("project manager", "pm", "quan ly du an"),
    "teamlead": ("team lead", "truong nhom", "leader"),
    "hrmanager": ("hr manager", "human resources manager", "quan ly nhan su"),
    "ky su": ("engineer", "developer", "kỹ sư"),
}


def project_role_rag_query(text: str, normalize_fn: Callable[[str], str]) -> str:
    """Augment role lookup queries with aliases for better RAG coverage."""
    normalized = normalize_fn(text)
    aliases: list[str] = []
    for role, role_aliases in _PROJECT_ROLE_ALIASES.items():
        if role in normalized or any(alias in normalized for alias in role_aliases):
            aliases.extend(alias for alias in role_aliases if alias not in normalized)
    if not aliases:
        return text
    # Append RAG-coverage aliases only; do NOT bias queries toward fixed
    # answer headings like "Nhiệm vụ/Vai trò".
    return f"{text}. {'; '.join(aliases)}."


def is_web_search_query(step_text: str, normalize_fn: Callable[[str], str]) -> bool:
    """Whether step_text asks for external, real-time, pricing or current information."""
    normalized = normalize_fn(step_text)
    if re.search(r"\bgia\b.*\bbao nhieu\b", normalized):
        return True
    if re.search(r"^(?:bang\s+)?gia\s+(?![dđ]inh\b|su\b)", normalized):
        return True
    web_markers = (
        "bao nhieu tien", "gia ca", "gia ban", "bang gia",
        "thoi tiet", "tin tuc", "moi nhat", "hom nay", "hien tai", "hien nay",
        "ti gia", "chung khoan", "thi truong",
        "tim tren mang", "tim kiem web", "tra cuu web",
        "price", "how much", "weather", "latest", "news", "today", "current",
    )
    return any(marker in normalized for marker in web_markers)
