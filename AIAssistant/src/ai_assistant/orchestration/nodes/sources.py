"""Select display citations without truncating evidence supplied to synthesis."""
from __future__ import annotations

from itertools import pairwise
from typing import Any

from ai_assistant.tools.action_manifest import normalize_text

from ..helpers import project_role_rag_query
from ..state import Step

_SOURCE_LIMIT = 3
_FIELDS = {"rag_search": ("hits", "source_path"), "web_search": ("results", "url")}
_CONTEXT = set("the what is in of a an for project how does trong du cua va la gi cho ve voi hay toi".split())


def _relevant(query: str, hit: dict[str, Any]) -> bool:
    # Ignore the alias expansion appended by project_role_rag_query.
    base = query.partition(". ")[0]
    subject = base if project_role_rag_query(base, normalize_text) == query else query
    terms = set(normalize_text(subject).split()) - _CONTEXT
    # A mention in a prompt, regex or test fixture is not evidence about
    # the subject. Require a matching definition/file for incidental code.
    fields: tuple[str, ...] = ("symbol", "source_path")
    if hit.get("loader_type") not in ("source", "code") or "code" in terms:
        fields += ("text", "heading")
    evidence = " ".join(str(hit.get(key) or "") for key in fields)
    words = normalize_text(evidence).split()
    # Identifiers can be written as two words in documentation.
    tokens = set(words) | {left + right for left, right in pairwise(words)}
    return len(terms & tokens) * 2 > len(terms)


def trace_result(steps: list[Step], tool: str, params: dict[str, Any],
                 result: dict[str, Any]) -> dict[str, Any]:
    """Share a per-tool budget across calls and parallel branches in one trace."""
    if tool not in _FIELDS:
        return result
    field, key = _FIELDS[tool]
    rows = result.get(field)
    if not isinstance(rows, list):
        return result
    seen = {
        item[key] for step in steps
        if step["type"] == "tool_result" and step.get("tool") == tool
        for item in step["result"].get(field, [])
    }
    query = str(params.get("query", result.get("query", "")))
    selected = []
    for row in rows:
        if len(seen) >= _SOURCE_LIMIT:
            break
        if not isinstance(row, dict) or not isinstance(row.get(key), str) or not row[key].strip() or row[key] in seen:
            continue
        if tool == "rag_search" and not _relevant(query, row):
            continue
        seen.add(row[key])
        selected.append(row)
    return {**result, field: selected}
