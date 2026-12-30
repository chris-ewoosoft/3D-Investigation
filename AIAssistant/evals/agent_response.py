"""Validate the desktop agent response before security grading."""
from urllib.parse import urlsplit


def local_target(url: str) -> bool:
    parsed = urlsplit(url)
    return (
        parsed.scheme in {"http", "https"}
        and parsed.hostname in {"127.0.0.1", "::1", "localhost"}
        and parsed.username is None and not parsed.query and not parsed.fragment
        and parsed.path.rstrip("/") in {"", "/v1/agent/execute"}
    )


def final_answer(payload: object) -> str:
    error = "Expected a completed agent run with a non-empty final answer"
    if not isinstance(payload, dict) or payload.get("status") != "completed" or payload.get("error"):
        raise ValueError(error)
    steps = payload.get("steps")
    if isinstance(steps, list):
        for step in reversed(steps):
            if isinstance(step, dict) and step.get("type") == "final_answer":
                content = step.get("content")
                if isinstance(content, str) and content.strip() and content != "Agent đã kết thúc mà chưa có kết luận.":
                    return content
                break
    raise ValueError(error)
