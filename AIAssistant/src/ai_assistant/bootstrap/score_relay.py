"""Translate Collector span IDs to native feedback and LangSmith generation updates."""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Generic, Literal, TypeVar
from uuid import NAMESPACE_URL, UUID, uuid5

import httpx
import yaml
from fastapi import FastAPI, Response
from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)
Provider = Literal["langfuse", "langsmith"]
URLS = {
    "langfuse": "https://cloud.langfuse.com/api/public/scores",
    "langsmith": "https://eu.api.smith.langchain.com/feedback",
}
KEY = "plan_completion"


class Value(BaseModel):
    double_value: float = Field(alias="doubleValue", ge=0, le=1, strict=True)


class Attribute(BaseModel):
    key: Literal["agent.ai.plan_completion"]
    value: Value


class Identity(BaseModel):
    trace_id: str = Field(alias="traceId", pattern=r"^[a-f0-9]{32}$")
    span_id: str = Field(alias="spanId", pattern=r"^[a-f0-9]{16}$")


class Generation(Identity):
    name: Literal["agent.llm.response_stream", "agent.llm.completion"]


class Span(Identity):
    name: Literal["agent.session", "agent.resume"]
    attributes: list[Attribute] = Field(min_length=1, max_length=1)


T = TypeVar("T", bound=Identity)


class Scope(BaseModel, Generic[T]):
    spans: list[T] = Field(min_length=1, max_length=1)


class Resource(BaseModel, Generic[T]):
    scope_spans: list[Scope[T]] = Field(alias="scopeSpans", min_length=1, max_length=1)


class Batch(BaseModel, Generic[T]):
    resource_spans: list[Resource[T]] = Field(alias="resourceSpans", min_length=1, max_length=1)


def payload(provider: Provider, span: Span, headers: dict[str, str]) -> dict[str, Any]:
    score = span.attributes[0].value.double_value
    # Both providers accept a client ID. Replaying a batch must not add another evaluation.
    identity = str(uuid5(NAMESPACE_URL, f"{KEY}/{span.trace_id}/{span.span_id}"))
    if provider == "langfuse":
        return {"id": identity, "name": KEY, "traceId": span.trace_id, "observationId": span.span_id,
                "dataType": "NUMERIC", "value": score, "environment": "production"}
    agent = headers["langsmith-agent-id"]
    environment = headers["langsmith-agent-environment"]
    return {"id": identity, "key": KEY, "run_id": str(UUID(int=int(span.span_id, 16))),
            "address": f"lrn:agents/{agent}/environments/{environment}",
            "score": score, "feedback_source": {"type": "model"}}


def update_generation(span: Generation, headers: dict[str, str]) -> httpx.Response:
    """Join by the observed OTLP mapping. Never replace another run or its events."""
    runs = "https://eu.api.smith.langchain.com/runs"
    uid = str(UUID(int=int(span.span_id, 16)))
    query = {"id": [uid], "select": ["name", "id", "extra", "events", "prompt_tokens", "completion_tokens"]}
    lookup = httpx.post(f"{runs}/query", headers=headers, json=query, timeout=5, trust_env=False)
    if lookup.status_code != 200:
        return lookup
    rows = lookup.json().get("runs")
    if not rows:
        return httpx.Response(404)
    run = rows[0]
    extra = run.get("extra") or {}
    metadata = extra.get("metadata") or {}
    if (run.get("name") != span.name or metadata.get("OTEL_TRACE_ID") != span.trace_id
            or metadata.get("OTEL_SPAN_ID") != span.span_id):
        return httpx.Response(400)

    # LangSmith accepts only one update per run. Submit timing and cost together.
    patch: dict[str, Any] = {}
    first = metadata.get("otel.span.langfuse.observation.completion_start_time")
    if first and not run.get("events"):
        patch["events"] = [{"name": "new_token", "time": first}]
    if "cost_usd" in metadata and "usage_metadata" not in metadata:
        inputs = run.get("prompt_tokens") or 0
        outputs = run.get("completion_tokens") or 0
        metadata["usage_metadata"] = {
            "input_tokens": inputs, "output_tokens": outputs,
            "total_tokens": inputs + outputs, "total_cost": metadata["cost_usd"],
        }
        patch["extra"] = extra
    if not patch:
        return httpx.Response(204)
    return httpx.patch(f"{runs}/{uid}", headers=headers, json=patch, timeout=5, trust_env=False)


def factory(directory: Path = Path("/run/secrets")) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    secrets = {
        name: {k.lower(): v for k, v in yaml.safe_load((directory / name).read_text()).items()}
        for name in URLS
    }

    @app.get("/livez")
    def live() -> dict[str, bool]:
        return {"ready": True}

    @app.post("/generation/v1/traces")
    def generation(batch: Batch[Generation]) -> Response:
        span = batch.resource_spans[0].scope_spans[0].spans[0]
        try:
            result = update_generation(span, secrets["langsmith"])
        except httpx.TransportError:
            return Response(status_code=503)
        return outcome("generation", result)

    @app.post("/{provider}/v1/traces")
    def export(provider: Provider, batch: Batch[Span]) -> Response:
        span = batch.resource_spans[0].scope_spans[0].spans[0]
        headers = secrets[provider]
        body = payload(provider, span, headers)
        try:
            result = httpx.post(URLS[provider], headers=headers, json=body, timeout=5, trust_env=False)
        except httpx.TransportError:
            return Response(status_code=503)
        return outcome(provider, result)

    def outcome(provider: str, result: httpx.Response) -> Response:
        if result.status_code in (200, 201, 202, 204, 409):
            return Response("{}", media_type="application/json")
        # A run can reach storage after its score. Retry independently per provider.
        logger.warning("Score export to %s returned HTTP %d", provider, result.status_code)
        retry = result.status_code in (404, 408, 429) or result.status_code >= 500
        return Response(status_code=503 if retry else 400)

    return app
