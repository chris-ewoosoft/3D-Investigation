"""One bounded PromQL request per service alert. Keep raw units out of comparisons."""

from __future__ import annotations

import math
import operator
from dataclasses import dataclass, replace

import httpx

from ai_assistant.domain.notifications import MetricRow, ServiceAlert


@dataclass(frozen=True)
class Rule:
    hold: str
    op: str
    limit: float
    unit: str
    sources: tuple[str, ...]

    def row(self, name: str, value: str = "N/A", failed: bool | None = None) -> MetricRow:
        if failed is None:
            return (f"📈 {name}", value, f"{self.op} {self.limit}{self.unit}", self.hold, "⚪")
        return (f"📈 {name}", value, f"{self.op} {self.limit}{self.unit}", self.hold, "❌" if failed else "✅")


# Unfiltered counterparts to the alert predicates. Ratios are percentage points.
# Multi-source rules keep the worst sample, burn rates use the lower of both windows.
RULES = {
    "HighThrottleRate": Rule("2m", ">", 0.5, "/s", (
        'sum by (service_name, deployment_environment, surface) (rate(agent_http_throttled_total[5m]))',
    )),
    "High4xxErrorRatio": Rule("5m", ">", 10, "%", (
        '(ai_assistant:http_errors_4xx_ratio:5m) * 100',
    )),
    "High503Rate": Rule("2m", ">", 0.1, "/s", (
        # A missing status label means zero only if this service has a measured HTTP rate.
        'sum by (service_name, deployment_environment) (ai_assistant:http_requests:rate5m{status="503"}) '
        'or 0 * sum by (service_name, deployment_environment) (ai_assistant:http_requests:rate5m)',
    )),
    "High5xxErrorRatio": Rule("5m", ">", 1, "%", (
        '(ai_assistant:http_errors_5xx_ratio:5m) * 100',
    )),
    "HighProbeP95Latency": Rule("3m", ">", 0.5, "s", (
        'histogram_quantile( 0.95, sum by (service_name, deployment_environment, le, route) (rate(agent_http_request_duration_seconds_bucket{route=~"/health|/livez|/readyz|/metrics"}[5m])) )',
    )),
    "HighHttpP95Latency": Rule("5m", ">", 10, "s", (
        'histogram_quantile( 0.95, sum by (service_name, deployment_environment, le, route) (rate(agent_http_request_duration_seconds_bucket{route!~"/health|/livez|/readyz|/metrics|/v1/agent/execute|/v1/chat/completions|unmatched"}[5m])) )',
    )),
    "HighAgentP95Latency": Rule("5m", ">", 120, "s", (
        'histogram_quantile( 0.95, sum by (service_name, deployment_environment, le, route) (rate(agent_http_request_duration_seconds_bucket{route=~"/v1/agent/execute|/v1/chat/completions"}[5m])) )',
    )),
    "HighLlmTtftP95": Rule("5m", ">", 10, "s", (
        'histogram_quantile( 0.95, sum by (service_name, deployment_environment, le, mode) (rate(agent_llm_ttft_seconds_bucket[5m])) )',
    )),
    "HighToolErrorRate": Rule("5m", ">", 10, "%", (
        '(ai_assistant:tool_error_ratio:5m) * 100',
    )),
    "HighSchemaErrorRate": Rule("5m", ">", 0.05, "/s", (
        'sum by (service_name, deployment_environment, tool) (rate(agent_schema_errors_total[5m]))',
    )),
    "HighCancelRecoveryLatency": Rule("5m", ">", 2, "s", (
        'histogram_quantile( 0.95, sum by (service_name, deployment_environment, le) (rate(agent_recovery_seconds_bucket[5m])) )',
    )),
    "HighLlmErrorRate": Rule("5m", ">", 10, "%", (
        '(ai_assistant:llm_error_ratio:5m) * 100',
    )),
    "HighTraceErrorRatio": Rule("5m", ">", 5, "%", (
        '(ai_assistant:trace_error_ratio:5m) * 100',
    )),
    "AIAssistantTelemetryAbsent": Rule("2m", ">", 0, "", (
        # Prefer live uptime. A previously observed environment can disappear independently.
        '0 * max by (service_name, deployment_environment) (agent_process_uptime_seconds{service_name="ai-assistant"}) '
        'or max by (service_name, deployment_environment) '
        '(present_over_time(agent_process_uptime_seconds{service_name="ai-assistant"}[1h])) '
        'or absent_over_time(agent_process_uptime_seconds{service_name="ai-assistant"}[1h])',
    )),
    "OTelCollectorDown": Rule("1m", "==", 0, "", (
        'up{job=~"otel-collector-metrics|otel-collector-self"}',
    )),
    "OTelCollectorExportFailures": Rule("2m", ">", 0, "/s", (
        'sum(rate(otelcol_exporter_send_failed_spans[5m]))',
        'sum(rate(otelcol_exporter_send_failed_metric_points[5m]))',
        'sum(rate(otelcol_exporter_send_failed_log_records[5m]))',
    )),
    "OTelCollectorRefusals": Rule("2m", ">", 0, "/s", (
        'sum by (receiver) (rate(otelcol_receiver_refused_spans[5m]))',
        'sum by (receiver) (rate(otelcol_receiver_refused_metric_points[5m]))',
        'sum by (receiver) (rate(otelcol_receiver_refused_log_records[5m]))',
    )),
    "AlertmanagerDown": Rule("1m", "==", 0, "", (
        'up{job="alertmanager"}',
    )),
    "AlertDeliveryFailures": Rule("2m", ">", 0, "/s", (
        'sum(rate(alertmanager_notifications_failed_total[5m]))',
        'sum(rate(prometheus_notifications_errors_total[5m]))',
        'sum(rate(loki_prometheus_notifications_errors_total[5m]))',
        'sum(rate(prometheus_notifications_dropped_total[5m]))',
        'sum(rate(loki_prometheus_notifications_dropped_total[5m]))',
    )),
    "RuleEvaluationFailures": Rule("2m", ">", 0, "/s", (
        'sum by (job) (rate({__name__=~"(loki_)?prometheus_rule_evaluation_failures_total"}[5m]))',
    )),
    "OTelCollectorMemoryHigh": Rule("5m", ">", 320, "MiB", (
        '(otelcol_process_memory_rss) / 1048576',
    )),
    "OTelCollectorQueueHigh": Rule("5m", ">", 80, "%", (
        '((otelcol_exporter_queue_size / clamp_min(otelcol_exporter_queue_capacity, 1))) * 100',
    )),
    "TracePipelineLoss": Rule("2m", ">", 0, "/s", (
        'sum(rate(otelcol_processor_tail_sampling_sampling_trace_dropped_too_early[5m]))',
        'sum(rate(tempo_metrics_generator_registry_series_limited_total[5m]))',
        'sum(rate(tempo_metrics_generator_registry_collections_failed_total[5m]))',
        'sum(rate(tempo_metrics_generator_processor_local_blocks_failed_flushes_total[5m]))',
    )),
    "TempoDown": Rule("1m", "==", 0, "", (
        'up{job="tempo"}',
    )),
    "TempoDiscardedSpans": Rule("2m", ">", 0, "/s", (
        'sum by (reason) (rate(tempo_discarded_spans_total[5m]))',
    )),
    "TempoIngesterFlushFailures": Rule("2m", ">", 0, "/s", (
        'sum(rate(tempo_ingester_flush_failed_retries_total[5m]))',
    )),
    "TempoMetricsGeneratorSeriesHigh": Rule("5m", ">", 80000, "", (
        'max(tempo_metrics_generator_registry_active_series)',
    )),
    "LokiDown": Rule("1m", "==", 0, "", (
        'up{job="loki"}',
    )),
    "LokiDiscardedSamples": Rule("2m", ">", 0, "/s", (
        'sum by (reason) (rate(loki_discarded_samples_total[5m]))',
    )),
    "ProcessMemoryHigh": Rule("5m", ">", 6, "GiB", (
        '(max by (service_name, deployment_environment) (agent_process_resident_memory_bytes and (time() - timestamp(agent_process_resident_memory_bytes) < 90))) / 1073741824',
    )),
    "ProcessOpenFdsHigh": Rule("5m", ">", 1024, "", (
        'max by (service_name, deployment_environment) (agent_process_open_fds and (time() - timestamp(agent_process_open_fds) < 90))',
    )),
    "ContainerMemoryNearLimit": Rule("3m", ">", 90, "%", (
        '(container_memory_working_set_bytes{name!=""} / clamp_min(container_spec_memory_limit_bytes{name!=""}, 1) and container_spec_memory_limit_bytes{name!=""} > 0) * 100',
    )),
    "ContainerCpuThrottlingHigh": Rule("5m", ">", 25, "%", (
        '(rate(container_cpu_cfs_throttled_periods_total{name!=""}[5m]) / clamp_min(rate(container_cpu_cfs_periods_total{name!=""}[5m]), 1e-9) and rate(container_cpu_cfs_periods_total{name!=""}[5m]) > 0) * 100',
    )),
    "HostExporterDown": Rule("5m", "==", 0, "", (
        'up{job=~"node-exporter|cadvisor"}',
    )),
    "ContainerOOM": Rule("0m", ">", 0, "", (
        '(sum by (instance, name) (increase(container_oom_events_total{name!=""}[10m])) or (sum by (instance, name) (increase(desktop_container_oom_kills_total[10m])) and on(instance) (time() - desktop_cgroups_sample_timestamp_seconds < 45)))',
    )),
    "GpuThermalThrottling": Rule("5m", ">", 0, "", (
        'agent_gpu_thermal_hw',
        'agent_gpu_thermal_sw',
        'rate(DCGM_FI_DEV_THERMAL_VIOLATION[5m]) > bool 100000',
    )),
    "HighGpuVramUsage": Rule("3m", ">", 90, "%", (
        '(ai_assistant:gpu_vram_usage_ratio) * 100',
    )),
    "HighGpuTemperature": Rule("2m", ">", 85, "°C", (
        'agent_gpu_temperature_celsius',
        'DCGM_FI_DEV_GPU_TEMP',
    )),
    "LowDiskSpace": Rule("5m", "<", 15, "%", (
        '(ai_assistant:disk_free_ratio) * 100',
    )),
    "DiskFillingFast": Rule("15m", "<", 0, "B", (
        '(predict_linear(agent_disk_free_bytes{target="data"}[6h], 24 * 3600) and (count_over_time(agent_disk_free_bytes{target="data"}[6h]) >= 1296) and (time() - timestamp(agent_disk_free_bytes{target="data"}) < 90))',
        '(predict_linear(node_filesystem_avail_bytes{fstype!~"tmpfs|overlay|squashfs"}[6h], 24 * 3600) and (count_over_time(node_filesystem_avail_bytes{fstype!~"tmpfs|overlay|squashfs"}[6h]) >= 1296) and (time() - timestamp(node_filesystem_avail_bytes{fstype!~"tmpfs|overlay|squashfs"}) < 90))',
    )),
    "AvailabilityBudgetFastBurn": Rule("2m", ">", 14.4, "×", (
        'min without (window) (label_replace(ai_assistant:slo_burn:1h, "window", "long", "", "") '
        'or label_replace(ai_assistant:slo_burn:5m, "window", "short", "", "")) '
        'and ai_assistant:slo_burn:1h and ai_assistant:slo_burn:5m and ai_assistant:slo_requests:1h >= 100',
    )),
    "AvailabilityBudgetSlowBurn": Rule("15m", ">", 6, "×", (
        'min without (window) (label_replace(ai_assistant:slo_burn:6h, "window", "long", "", "") '
        'or label_replace(ai_assistant:slo_burn:30m, "window", "short", "", "")) '
        'and ai_assistant:slo_burn:6h and ai_assistant:slo_burn:30m and ai_assistant:slo_requests:6h >= 100',
    )),
    "ProductionTelemetryAbsent": Rule("2m", ">", 0, "", (
        'absent(agent_process_uptime_seconds{service_name="ai-assistant",deployment_environment="production"}) or (0 * max(agent_process_uptime_seconds{service_name="ai-assistant",deployment_environment="production"}))',
    )),
}
COMPARE = {">": operator.gt, "<": operator.lt, "==": operator.eq}
WORST = {">": max, "<": min, "==": min}


def snapshot_query() -> str:
    parts = []
    for name, rule in RULES.items():
        aggregate = WORST[rule.op].__name__
        for index, source in enumerate(rule.sources):
            parts.append(
                f'label_replace({aggregate} by (service_name, service, deployment_environment) '
                f'({source}), "snapshot", "{name}:{index}", "", "")'
            )
    return " or ".join(parts)


def snapshot(url: str, service: str, environment: str) -> dict[str, float]:
    values: dict[str, float] = {}
    with httpx.Client(timeout=2, trust_env=False) as client:
        result = client.post(url.rstrip("/") + "/api/v1/query", data={"query": snapshot_query(), "timeout": "1s"})
        result.raise_for_status()
        for row in result.json()["data"]["result"]:
            labels = row["metric"]
            name = labels["snapshot"].split(":")[0]
            if name == "ProductionTelemetryAbsent" and environment != "production":
                continue
            if environment and labels.get("deployment_environment", environment) != environment:
                continue
            if service and labels.get("service_name", labels.get("service", service)) != service:
                continue
            value = float(row["value"][1])
            if math.isfinite(value):
                values[name] = WORST[RULES[name].op](value, values.get(name, value))
    return values


def enrich(alert: ServiceAlert, url: str) -> ServiceAlert:
    try:
        values = snapshot(url, alert.service, alert.environment)
    except (httpx.HTTPError, httpx.InvalidURL, KeyError, ValueError, TypeError, IndexError, AttributeError, OverflowError):
        values = {}
    rows = {}
    if alert.status == "firing" and alert.value and alert.name in RULES:
        rows[alert.name] = RULES[alert.name].row(alert.name, alert.value, True)
    for name, value in values.items():
        rule = RULES[name]
        failed = COMPARE[rule.op](value, rule.limit)
        rows.setdefault(name, rule.row(name, f"{value:.6g}{rule.unit}", failed))
    for name, rule in RULES.items():
        rows.setdefault(name, rule.row(name))
    return replace(alert, rows=tuple(rows.values()))
