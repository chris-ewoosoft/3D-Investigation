"""Loopback-only LiteLLM backend. The supervisor owns processes and GPU admission."""
from __future__ import annotations

import base64
import io
import json
import logging
import os
import time
from collections import Counter
from collections.abc import Generator, Iterator
from pathlib import Path
from threading import Lock
from typing import Any, cast

import httpx

logger = logging.getLogger(__name__)
_ENDPOINT = "http://127.0.0.1:4400/v1/chat/completions"
_LIMIT = 8 * 1024 * 1024
_IMAGE_FORMATS = {"png": "PNG", "jpeg": "JPEG", "jpg": "JPEG", "gif": "GIF", "webp": "WEBP", "bmp": "BMP"}
_PIXELS = 4096 * 4096
_EDGE = 512


class IncompleteGenerationError(RuntimeError):
    """A truncated stream must not look like a completed action."""


def _kind(messages: list[dict[str, Any]], structured: bool) -> tuple[str, int]:
    images = 0
    remaining = _LIMIT
    for message in messages:
        parts = message.get("content")
        if isinstance(parts, list):
            for part in parts:
                if part.get("type") == "image_url":
                    url = part["image_url"]["url"]
                    if not isinstance(url, str) or not url.startswith("data:image/"):
                        msg = "Local vision requires inline image data"
                        raise ValueError(msg)
                    images += 1
                    remaining -= len(url)
                    if remaining < 0 or images > 8:
                        msg = "Local vision input exceeds the batch limit"
                        raise ValueError(msg)
    if images and structured:
        msg = "No validated vision planner"
        raise ValueError(msg)
    if images:
        return "vision", images
    return ("planner" if structured else "text"), 0


def _pixels(uri: str) -> str:
    """Decode only declared raster formats. Strip all metadata before either engine sees the image."""
    from PIL import Image, ImageOps

    mime, _, data = uri.removeprefix("data:image/").partition(";base64,")
    try:
        image_format = _IMAGE_FORMATS[mime.lower()]
        decoded = base64.b64decode(data, validate=True)
        with Image.open(io.BytesIO(decoded), formats=[image_format]) as image:
            if image.width * image.height > _PIXELS:
                msg = "Local vision image exceeds the pixel limit"
                raise ValueError(msg)
            image.thumbnail((_EDGE, _EDGE), Image.Resampling.LANCZOS)
            clean = ImageOps.exif_transpose(image).convert("RGB")
            clean.info.clear()
            output = io.BytesIO()
            clean.save(output, format="PNG")
    except (KeyError, OSError, SyntaxError, Image.DecompressionBombError) as error:
        msg = "Invalid or unsupported local image"
        raise ValueError(msg) from error
    return "data:image/png;base64," + base64.b64encode(output.getvalue()).decode("ascii")


def _normalized_images(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    normalized = []
    for message in messages:
        parts = message.get("content")
        if isinstance(parts, list):
            content = [
                {"type": "image_url", "image_url": {"url": _pixels(part["image_url"]["url"])}}
                if part.get("type") == "image_url" else part for part in parts
            ]
            message = {**message, "content": content}
        normalized.append(message)
    return normalized


def _gpu_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]] | None:
    """Qwen3.5 accepts just one leading system instruction, including the final prose directive."""
    instructions = [m.get("content") for m in messages if m.get("role") == "system"]
    if not instructions:
        return messages
    if not all(isinstance(content, str) for content in instructions):
        return None
    turns = [m for m in messages if m.get("role") != "system"]
    return [{"role": "system", "content": "\n\n".join(cast(list[str], instructions))}, *turns]


def _events(response: httpx.Response) -> Iterator[dict[str, Any]]:
    size = 0
    for line in response.iter_lines():
        size += len(line)
        if size > _LIMIT:
            msg = "Inference stream too large"
            raise IncompleteGenerationError(msg)
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if data == "[DONE]":
            return
        chunk = json.loads(data)
        if "error" in chunk:
            break
        if chunk.get("choices"):
            delta = chunk["choices"][0].get("delta", {})
            delta["content"] = delta.get("content") or ""
            yield chunk
    msg = "Inference stream interrupted"
    raise IncompleteGenerationError(msg)


def _document(response: httpx.Response) -> dict[str, Any]:
    data = bytearray()
    for block in response.iter_bytes():
        if len(data) + len(block) > _LIMIT:
            msg = "Inference response too large"
            raise IncompleteGenerationError(msg)
        data.extend(block)
    parsed: dict[str, Any] = json.loads(data)
    if not parsed.get("choices"):
        msg = "Inference response missing choices"
        raise IncompleteGenerationError(msg)
    return parsed


class LocalGateway:
    """OpenAI-compatible port. No redirects, remote URLs, proxies or ambient credentials."""

    model_description = "LiteLLM local (automatic CPU/GPU)"
    supports_json_schema = True

    def __init__(self, key: str, *, vision: bool) -> None:
        self.is_vision_supported = vision
        self._key = key
        self._state = os.getenv("AI_GPU_STATE")
        self._lock = Lock()
        self._counts: Counter[str] = Counter()
        self._cooldown = 0.0

    def snapshot(self) -> dict[str, int]:
        with self._lock:
            return dict(self._counts)

    def _record(self, event: str) -> None:
        with self._lock:
            self._counts[event] += 1
        logger.info("local_inference event=%s", event)

    def ready(self) -> bool:
        try:
            with httpx.Client(trust_env=False, timeout=2) as client:
                if not client.get("http://127.0.0.1:4400/v1/models", headers=self._headers()).is_success:
                    return False
                ports = (4401, 4402) if self.is_vision_supported else (4401,)
                return all(client.get(f"http://127.0.0.1:{port}/health").is_success for port in ports)
        except httpx.TransportError:
            return False

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._key}"}

    def _gpu(self, kind: str, tokens: int) -> bool:
        if not self._state or time.monotonic() < self._cooldown:
            return False
        state = Path(self._state)
        try:
            policy = json.loads(state.read_text(encoding="utf-8"))
            if not 0 <= time.time() - policy["sampled"] < 4:
                return False
            if tokens < policy["thresholds"][kind]:
                return False
            state.with_suffix(".demand").write_text(f"{kind} {tokens}", encoding="ascii")
            return policy["ready"] is True
        except (OSError, ValueError, KeyError, TypeError):
            return False

    def generate(self, messages: list[dict[str, Any]], temperature: float = 0.2,
                 max_tokens: int = 1500, stream: bool = False,
                 stop: list[str] | None = None, **kwargs: Any) -> Any:
        fmt = kwargs.get("response_format")
        kind, images = _kind(messages, fmt is not None)
        if kind == "vision" and not self.is_vision_supported:
            msg = "Vision disabled"
            raise ValueError(msg)
        if images:
            messages = _normalized_images(messages)
        body: dict[str, Any] = dict(messages=messages, temperature=temperature,
                                    max_tokens=max_tokens, stream=stream)
        if stop:
            body["stop"] = stop
        if fmt:
            body["response_format"] = fmt
        results = self._generate(kind, body, images)
        if stream:
            return results
        try:
            return next(results)
        finally:
            results.close()

    def _generate(self, kind: str, body: dict[str, Any], images: int) -> Generator[dict[str, Any]]:
        cpu = "cpu-vision" if kind == "vision" else "cpu-text"
        gpu_messages = _gpu_messages(body["messages"])
        eligible = gpu_messages is not None and images <= 1 and self._gpu(kind, body["max_tokens"])
        route = "gpu-auto" if eligible else cpu
        with httpx.Client(trust_env=False, timeout=httpx.Timeout(120, connect=3)) as client:
            while True:
                committed = False
                self._record(f"{route}.{kind}")
                try:
                    messages = body["messages"] if route == cpu else gpu_messages
                    with client.stream("POST", _ENDPOINT, headers=self._headers(),
                                       json={**body, "model": route, "messages": messages}) as response:
                        response.raise_for_status()
                        if body["stream"]:
                            for chunk in _events(response):
                                committed = True
                                yield chunk
                        else:
                            yield _document(response)
                        return
                except (httpx.HTTPError, IncompleteGenerationError, json.JSONDecodeError) as error:
                    self._record(f"{route}.error")
                    if committed or route == cpu:
                        raise
                    if isinstance(error, httpx.HTTPStatusError) and error.response.status_code not in {
                        408, 429, 500, 502, 503, 504,
                    }:
                        raise
                    self._cooldown = time.monotonic() + 60
                    self._record("gpu_fallback")
                    route = cpu
