"""Best-effort service snapshots for task failures, before notification fan-out."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from dataclasses import replace

import httpx

from ai_assistant.domain.notifications import AgentAlert, AgentNotification, MetricValue
from ai_assistant.ports import NotificationPort


def queries(service: str, environment: str, error: str) -> dict[tuple[str, str, str], str]:
    scope = f"service_name={json.dumps(service)},deployment_environment={json.dumps(environment)}"

    def p95(metric: str, extra: str = "") -> str:
        return f"histogram_quantile(0.95, sum by (le) (rate({metric}{{{scope}{extra}}}[5m])))"

    data = {
        ("HTTP", "5xx", "%"): f"ai_assistant:http_errors_5xx_ratio:5m{{{scope}}}",
        ("Agent", "P95", "s"): p95(
            "agent_http_request_duration_seconds_bucket", ',route=~"/v1/agent/execute|/v1/chat/completions"'
        ),
    }
    if "TOOL" in error:
        group, counter = "Tool", "agent_tool_calls_total"
    elif error.startswith(("MODEL", "LLM")):
        group, counter = "LLM", "agent_llm_requests_total"
        data[("LLM", "TTFT P95", "s")] = p95("agent_llm_ttft_seconds_bucket")
    else:
        return data
    total = f"sum(rate({counter}{{{scope}}}[5m]))"
    errors = f'sum(rate({counter}{{{scope},outcome="error"}}[5m]))'
    data[(group, "Errors", "%")] = f"({errors} or 0 * {total}) / ({total} > 0)"
    return data


class MetricsNotifier:
    """Keep the original notification port usable when telemetry is unavailable."""

    def __init__(self, target: NotificationPort, url: str, service: str, environment: str):
        self.target = target
        self.url = url.rstrip("/") + "/api/v1/query"
        self.service = service
        self.environment = environment

    def notify(self, notification: AgentNotification) -> bool:
        return self.target.notify(notification)

    def stream(self, task_id: str, delta: str) -> bool:
        return self.target.stream(task_id, delta)

    def alert(self, alert: AgentAlert) -> bool:
        metrics = []
        with httpx.Client(timeout=0.4, trust_env=False) as client:
            for (group, label, unit), query in queries(self.service, self.environment, alert.error_type).items():
                metric = MetricValue(label, None, unit, group)
                try:
                    result = client.get(self.url, params={"query": query, "timeout": "300ms"})
                    result.raise_for_status()
                    (row,) = result.json()["data"]["result"]
                    value = float(row["value"][1]) * (100 if unit == "%" else 1)
                    if math.isfinite(value):
                        metric = replace(metric, value=value)
                except (httpx.HTTPError, httpx.InvalidURL, KeyError, ValueError, TypeError, IndexError, OverflowError):
                    pass
                metrics.append(metric)
        return self.target.alert(
            replace(alert, metrics=tuple(metrics), metric_scope=f"{self.service} / {self.environment}")
        )


def with_metrics(target: NotificationPort | None, env: Mapping[str, str]) -> NotificationPort | None:
    url = env.get("ALERT_PROMETHEUS_URL", "").strip()
    service = env.get("OTEL_SERVICE_NAME", "").strip()
    attrs = dict(item.partition("=")[::2] for item in env.get("OTEL_RESOURCE_ATTRIBUTES", "").split(","))
    environment = attrs.get("deployment.environment", "").strip()
    if target and url and service and environment:
        return MetricsNotifier(target, url, service, environment)
    return target
