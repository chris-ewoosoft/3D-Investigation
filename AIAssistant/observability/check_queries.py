"""Read-only execution check for the provisioned dashboard and rules on loopback.

Run from AIAssistant with a healthy Compose stack. Empty result sets are valid
here. Use promtool test rules and a traffic canary for data-level assertions.
"""
from __future__ import annotations

import argparse
import json
import os
import time
from collections import Counter
from pathlib import Path
from typing import Any

import requests
import yaml

ROOT = Path(__file__).resolve().parent
PROVISIONING = ROOT / "grafana/provisioning"
PORTS = {
    "prometheus": int(os.getenv("PROMETHEUS_PORT", "9090")),
    "loki": int(os.getenv("LOKI_PORT", "3100")),
    "tempo": int(os.getenv("TEMPO_PORT", "3200")),
}


def fetch(backend: str, path: str, **params: Any) -> dict[str, Any]:
    url = f"http://127.0.0.1:{PORTS[backend]}/{path}"
    response = requests.get(url, params=params, timeout=20)
    response.raise_for_status()
    result = response.json()
    if result.get("status", "success") != "success":
        raise ValueError(result.get("error", "Query failed"))
    return result


def execute(backend: str, query: str, instant: bool) -> None:
    now = int(time.time())
    window = {"start": now - 300, "end": now}
    if backend == "tempo":
        if "_over_time(" in query or "rate()" in query:
            path = "api/metrics/query" if instant else "api/metrics/query_range"
            fetch(backend, path, q=query, **window, step="30s")
        else:
            fetch(backend, "api/search", q=query, **window, limit=1)
    elif backend == "loki":
        if instant:
            fetch(backend, "loki/api/v1/query", query=query)
        else:
            fetch(backend, "loki/api/v1/query_range", query=query, **window, step=30, limit=1)
    else:
        fetch(backend, "api/v1/query", query=query)


def check_rules(backend: str, path: str, rules: Path) -> int:
    expected = yaml.safe_load(rules.read_text(encoding="utf-8"))["groups"]
    groups = fetch(backend, path)["data"]["groups"]
    active = {(g["name"], r["name"]): r["health"] for g in groups for r in g["rules"]}
    required = {(g["name"], r.get("record") or r["alert"]) for g in expected for r in g["rules"]}
    unhealthy = [key for key in required if active.get(key) != "ok"]
    if unhealthy:
        message = f"{backend} rules missing or unhealthy: {unhealthy}"
        raise RuntimeError(message)
    return len(required)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--production", action="store_true", help="Require the production heartbeat rule")
    args = parser.parse_args()
    dashboard = json.loads((PROVISIONING / "dashboards/json/ai-assistant-overview.json").read_text(encoding="utf-8"))
    variables = {v["name"]: v["current"]["value"] for v in dashboard["templating"]["list"]}
    variables.update(__auto="1m", __range="5m", __interval="15s")
    totals: Counter[str] = Counter()
    for selection in ({}, {"service": ".+", "prompt_usd": "1", "completion_usd": "2"}, {"env": "production", "node": "tool", "min_duration": "2s"}):
        for panel in dashboard["panels"]:
            for target in panel.get("targets", []):
                if target.get("queryType") == "serviceMap":
                    continue  # Grafana generates this query internally.
                backend = panel["datasource"]["type"]
                query = target.get("expr") or target["query"]
                for name, value in (variables | selection).items():
                    query = query.replace("$" + name, value).replace("${" + name + ":raw}", value)
                try:
                    execute(backend, query, panel["type"] == "stat")
                except (ValueError, requests.RequestException) as exc:
                    message = f"Panel {panel['id']} {target['refId']} failed: {query}"
                    raise RuntimeError(message) from exc
                totals[backend] += 1
    config = yaml.safe_load((PROVISIONING / "datasources/datasources.yml").read_text(encoding="utf-8"))
    tempo = next(d["jsonData"] for d in config["datasources"] if d["type"] == "tempo")
    tags = 'service_name="ai-assistant",deployment_environment="production"'
    for target in tempo["tracesToMetrics"]["queries"]:
        execute("prometheus", target["query"].replace("$${__tags}", tags), True)
    logs = tempo["tracesToLogsV2"]["query"].replace("$${__tags}", tags).replace("$${__span.traceId}", "a" * 32)
    execute("loki", logs, False)
    print("Dashboard queries", dict(totals), "and trace correlations passed")
    print("Prometheus rules", check_rules("prometheus", "api/v1/rules", ROOT / "prometheus/alerts.yml"))
    if args.production:
        print("Production rules", check_rules("prometheus", "api/v1/rules", ROOT / "prometheus/production.yml"))
    print("Loki rules", check_rules("loki", "prometheus/api/v1/rules", ROOT / "loki/rules/fake/ai-assistant-logs.yml"))


if __name__ == "__main__":
    main()

