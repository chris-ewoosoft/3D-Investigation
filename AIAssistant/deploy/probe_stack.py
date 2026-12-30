"""Smoke real CPU text, stream, planner and pixels. No model weights are downloaded."""
from __future__ import annotations

import base64
import io
import json
import os
import time

from PIL import Image

from ai_assistant.llm.local_gateway import LocalGateway


def run() -> None:
    backend = LocalGateway(os.environ["AI_LOCAL_GATEWAY_KEY"], vision=True)
    if not backend.ready():
        msg = "Gateway unavailable"
        raise SystemExit(msg)
    text = [{"role": "user", "content": "Reply with exactly the word READY. /no_think"}]
    for idx in range(4):
        start = time.monotonic()
        result = backend.generate(text, temperature=0, max_tokens=24)
        content = result["choices"][0]["message"]["content"]
        print(f"CPU text {idx}: {time.monotonic()-start:.3f}s {content!r}", flush=True)
        if "READY" not in content:
            msg = "Text failed"
            raise SystemExit(msg)
    parts = backend.generate(text, temperature=0, max_tokens=24, stream=True)
    if "READY" not in "".join(chunk["choices"][0]["delta"]["content"] for chunk in parts):
        msg = "Stream failed"
        raise SystemExit(msg)
    print("SSE passed", flush=True)
    schema = {"type": "object", "properties": {"action": {"type": "string", "enum": ["viewer.load_2d"]}},
              "required": ["action"], "additionalProperties": False}
    typed = backend.generate([{"role": "user", "content": "Open this image. Respond as JSON. /no_think"}],
                             temperature=0, max_tokens=64, response_format={"type": "json_schema",
                             "json_schema": {"name": "plan", "schema": schema, "strict": True}})
    if json.loads(typed["choices"][0]["message"]["content"]) != {"action": "viewer.load_2d"}:
        msg = "Planner failed"
        raise SystemExit(msg)
    print("Planner JSON passed", flush=True)
    for color in ("red", "blue"):
        buf = io.BytesIO()
        Image.new("RGB", (256, 256), color).save(buf, format="PNG")
        uri = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()
        image = [{"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": uri}},
            {"type": "text", "text": "What color is the image? Answer with one English word."},
        ]}]
        result = backend.generate(image, temperature=0, max_tokens=25)
        answer = result["choices"][0]["message"]["content"]
        print("CPU vision", color, answer, flush=True)
        if color not in answer.lower():
            msg = "Vision failed"
            raise SystemExit(msg)
    print(backend.snapshot())


if __name__ == "__main__":
    run()
    import probe_protocols
    probe_protocols.run()
