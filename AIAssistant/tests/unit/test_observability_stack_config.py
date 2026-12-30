"""Contract tests for the OpenTelemetry Collector + Grafana LGTM observability stack.

Verifies offline that:
- ``compose.observability.yaml`` wires ``ai-assistant`` to ``otel-collector``
  for traces, metrics, and logs, runs Tempo (with ``tempo-init``) instead of
  Jaeger, enables Prometheus remote-write receiver + exemplar storage, and
  keeps every published port on loopback.
- ``observability/tempo/tempo-config.yaml`` enables local persistent storage,
  ``168h`` retention, ``metrics_generator`` (``span-metrics``, ``service-graphs``,
  and ``local-blocks`` with ``filter_server_spans: false`` for internal
  ``agent.*`` spans and TraceQL metrics), and remote-write to Prometheus.
- OpenTelemetry Collector routes metrics -> Prometheus, logs -> Loki (OTLP),
  and traces -> Tempo (OTLP gRPC).
- Prometheus scrapes Collector, Tempo, and Loki and loads complete production
  recording rules and SLO/infrastructure alerts.
- Loki 3.x enables structured metadata, retention, and complete production
  LogQL alert rules.
- Grafana provisions Prometheus (PromQL), Loki (LogQL), and Tempo (TraceQL)
  with cross-datasource correlation and a non-overlapping dashboard covering
  all three pillars.
"""
from __future__ import annotations

import json
import re
import unittest
from pathlib import Path

import yaml

from ai_assistant.observability.metrics import HISTOGRAM_BUCKETS

ROOT = Path(__file__).resolve().parents[2]
OBS = ROOT / "observability"
AGENT_NODES = ("route", "build_plan", "schedule", "execute", "await_ack", "respond")


class ObservabilityStackConfigTests(unittest.TestCase):
    def test_dual_export_is_opt_in_and_trace_only(self) -> None:
        overlay = yaml.safe_load((ROOT / "compose.observability.dual.yaml").read_text())
        app = overlay["services"]["ai-assistant"]
        self.assertNotIn("secrets", app)
        for key in ("LANGSMITH_TRACING", "LANGCHAIN_TRACING_V2"):
            self.assertEqual(app["environment"][key], "false")
        self.assertEqual(app["environment"]["AGENT_TRACE_PAYLOADS"], "0")
        collector = overlay["services"]["otel-collector"]
        self.assertEqual(collector["secrets"], ["langfuse", "langsmith"])
        self.assertEqual(collector["command"], [
            "--config=/etc/otelcol-contrib/config.yaml", "--config=/etc/otelcol-contrib/dual.yaml",
        ])
        cfg = yaml.safe_load((OBS / "otel-collector/dual.yaml").read_text())
        statements = [
            statement
            for entry in cfg["processors"]["transform/agent_only"]["trace_statements"]
            for statement in entry["statements"]
        ]
        filters = cfg["processors"]["filter/agent_only"]["traces"]["span"]
        span_pattern = next(rule for rule in filters if rule.startswith("not IsMatch(name,")).split('"')[1]
        prompt_pattern = next(s for s in statements if s.startswith('set(cache["prompt"]')).split('"')[-2]
        for name in (*AGENT_NODES, "tool_batch", "tool.web_search", "llm.completion", "llm.response_stream"):
            self.assertIsNotNone(re.fullmatch(span_pattern, f"agent.{name}"), name)
        for name in ("agent.reason", "agent.tool", "agent.execute.secret", "other.route"):
            self.assertIsNone(re.fullmatch(span_pattern, name), name)
        for prompt in ("plan", "answers", "response"):
            self.assertIsNotNone(re.fullmatch(prompt_pattern, prompt), prompt)
        self.assertIsNone(re.fullmatch(prompt_pattern, "plan_reflect"))
        self.assertIn(
            'set(cache["tool_name"], attributes["tool_name"]) where '
            'IsMatch(name, "^agent[.](tool|a2a_delegate)[.]") and IsString(attributes["tool_name"]) '
            'and IsMatch(attributes["tool_name"], "^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$$")',
            statements,
        )
        self.assertTrue(any(
            'set(attributes["langsmith.metadata.tool_name"], cache["tool_name"])' in statement
            for statement in statements
        ))
        self.assertTrue(any(
            'set(attributes["langfuse.observation.metadata.tool_name"], cache["tool_name"])' in statement
            for statement in statements
        ))
        pipelines = cfg["service"]["pipelines"]
        self.assertEqual(set(pipelines), {"traces/agent"})
        self.assertEqual(pipelines["traces/agent"]["processors"], [
            "memory_limiter", "filter/agent_only", "transform/agent_only", "batch/agent",
        ])
        endpoints = {
            "langfuse": "https://cloud.langfuse.com/api/public/otel",
            "langsmith": "https://eu.api.smith.langchain.com/otel",
        }
        self.assertEqual(pipelines["traces/agent"]["exporters"], [f"otlphttp/{p}" for p in endpoints])
        for name, endpoint in endpoints.items():
            exporter = cfg["exporters"][f"otlphttp/{name}"]
            self.assertEqual(exporter["endpoint"], endpoint)
            self.assertEqual(exporter["headers"], "${file:/run/secrets/" + name + "}")
            self.assertTrue(exporter["sending_queue"]["enabled"])
            self.assertGreater(exporter["sending_queue"]["queue_size"], 0)
            self.assertTrue(exporter["retry_on_failure"]["enabled"])
            self.assertEqual(exporter["retry_on_failure"]["max_elapsed_time"], "90s")

    def test_compose_overlay_wires_all_signals_and_loopback_ports(self) -> None:
        compose = yaml.safe_load((ROOT / "compose.observability.yaml").read_text(encoding="utf-8"))
        app_overlay = yaml.safe_load((ROOT / "compose.observability.app.yaml").read_text(encoding="utf-8"))
        services = compose["services"]
        for name in ("otel-collector", "prometheus", "alertmanager", "loki", "tempo", "grafana"):
            self.assertIn(name, services)
        self.assertNotIn("jaeger", services)
        self.assertNotIn("jaeger-init", services)
        self.assertNotIn("ai-assistant", services)

        ai_env = app_overlay["services"]["ai-assistant"]["environment"]
        self.assertEqual(ai_env["AGENT_OBSERVABILITY"], "1")
        self.assertEqual(ai_env["AGENT_OTLP_ENDPOINT"], "http://otel-collector:4318/v1/traces")
        self.assertEqual(ai_env["AGENT_OTLP_METRICS_ENDPOINT"], "http://otel-collector:4318/v1/metrics")
        self.assertEqual(ai_env["AGENT_OTLP_LOGS_ENDPOINT"], "http://otel-collector:4318/v1/logs")
        self.assertEqual(ai_env["OTEL_SERVICE_NAME"], "ai-assistant")

        for name in ("otel-collector", "prometheus", "alertmanager", "loki", "tempo", "grafana"):
            svc = services[name]
            self.assertIn("no-new-privileges:true", svc["security_opt"])
            for port in svc["ports"]:
                self.assertTrue(str(port).startswith("127.0.0.1:"), f"{name} port not loopback: {port}")

        prom_cmd = services["prometheus"]["command"]
        self.assertIn("--enable-feature=exemplar-storage", prom_cmd)
        self.assertIn("--web.enable-remote-write-receiver", prom_cmd)
        self.assertTrue(any("--storage.tsdb.retention.size=" in arg for arg in prom_cmd))

        linux_overlay = yaml.safe_load((ROOT / "compose.observability.linux.yaml").read_text(encoding="utf-8"))
        for svc_name in ("node-exporter", "cadvisor", "dcgm-exporter"):
            self.assertIn(svc_name, linux_overlay["services"])
        self.assertEqual(linux_overlay["services"]["dcgm-exporter"]["profiles"], ["gpu"])
        self.assertTrue(any("/loki/rules:ro" in str(vol) for vol in services["loki"]["volumes"]))

        grafana_env = services["grafana"]["environment"]
        self.assertEqual(grafana_env["GF_AUTH_ANONYMOUS_ENABLED"], "false")
        self.assertEqual(grafana_env["GF_USERS_ALLOW_SIGN_UP"], "false")
        production = yaml.safe_load((ROOT / "compose.observability.production.yaml").read_text(encoding="utf-8"))
        prod = production["services"]
        self.assertEqual(prod["ai-assistant"]["environment"]["AGENT_TRACE_PAYLOADS"], "0")
        self.assertEqual(prod["ai-assistant"]["environment"]["OTEL_RESOURCE_ATTRIBUTES"],
                         "deployment.environment=production")
        self.assertIn("alert_webhook_url", prod["alertmanager"]["secrets"])
        self.assertIn("ALERT_WEBHOOK_URL_FILE:?", production["secrets"]["alert_webhook_url"]["file"])
        self.assertIn("GRAFANA_ADMIN_PASSWORD:?", prod["grafana"]["environment"]["GF_SECURITY_ADMIN_PASSWORD"])
        receiver = yaml.safe_load((OBS / "alertmanager/production.yml").read_text(encoding="utf-8"))
        self.assertEqual(receiver["route"]["receiver"], "ops-webhook")
        webhook = receiver["receivers"][0]["webhook_configs"][0]
        self.assertEqual(webhook["url_file"], "/run/secrets/alert_webhook_url")
        self.assertTrue(webhook["send_resolved"])
        self.assertIn("tempo", services["grafana"]["depends_on"])
        self.assertNotIn("jaeger", services["grafana"]["depends_on"])

        tempo_svc = services["tempo"]
        self.assertEqual(tempo_svc["user"], "10001:10001")
        self.assertTrue(tempo_svc["read_only"])
        self.assertIn("/tmp", tempo_svc["tmpfs"])  # noqa: S108
        self.assertTrue(any("tempo_data:/var/tempo" in str(vol) for vol in tempo_svc["volumes"]))
        self.assertIn("tempo-init", services)
        self.assertIn("busybox", services["tempo-init"]["image"])
        self.assertIn("tempo_data", compose["volumes"])
        self.assertNotIn("jaeger_data", compose["volumes"])
        self.assertEqual(
            tempo_svc["depends_on"]["tempo-init"]["condition"],
            "service_completed_successfully",
        )
        self.assertEqual(
            services["otel-collector"]["depends_on"]["tempo"]["condition"],
            "service_started",
        )

    def _assert_tempo_config(self) -> None:
        tempo = yaml.safe_load((OBS / "tempo" / "tempo-config.yaml").read_text(encoding="utf-8"))
        self.assertTrue(tempo["stream_over_http_enabled"])
        self.assertFalse(tempo["usage_report"]["reporting_enabled"])
        self.assertEqual(tempo["server"]["http_listen_port"], 3200)
        self.assertEqual(tempo["compactor"]["compaction"]["block_retention"], "168h")
        self.assertEqual(
            tempo["query_frontend"].get("metrics", {}).get("max_duration"),
            tempo["compactor"]["compaction"]["block_retention"],
        )

        otlp_protocols = tempo["distributor"]["receivers"]["otlp"]["protocols"]
        self.assertEqual(otlp_protocols["grpc"]["endpoint"], "0.0.0.0:4317")
        self.assertEqual(otlp_protocols["http"]["endpoint"], "0.0.0.0:4318")

        trace_storage = tempo["storage"]["trace"]
        self.assertEqual(trace_storage["backend"], "local")
        self.assertEqual(trace_storage["local"]["path"], "/var/tempo/blocks")
        self.assertEqual(trace_storage["wal"]["path"], "/var/tempo/wal")

        mg = tempo["metrics_generator"]
        self.assertEqual(mg["storage"]["path"], "/var/tempo/generator/wal")
        self.assertEqual(mg["traces_storage"]["path"], "/var/tempo/generator/traces")
        rw = mg["storage"]["remote_write"][0]
        self.assertEqual(rw["url"], "http://prometheus:9090/api/v1/write")
        self.assertTrue(rw["send_exemplars"])

        local_blocks = mg["processor"]["local_blocks"]
        self.assertFalse(local_blocks["filter_server_spans"])
        self.assertTrue(local_blocks["flush_to_storage"])

        span_metrics = mg["processor"]["span_metrics"]
        self.assertEqual(
            tuple(span_metrics["histogram_buckets"]),
            HISTOGRAM_BUCKETS["agent_request_duration"],
        )
        for dim in ("deployment.environment", "http.method", "http.route", "http.status_code", "node", "specialist", "tool_name"):
            self.assertIn(dim, span_metrics["dimensions"])

        enabled_processors = tempo["overrides"]["defaults"]["metrics_generator"]["processors"]
        for proc in ("service-graphs", "span-metrics", "local-blocks"):
            self.assertIn(proc, enabled_processors)

    def test_otel_collector_routes_metrics_logs_and_traces(self) -> None:
        self._assert_tempo_config()
        cfg = yaml.safe_load((OBS / "otel-collector" / "config.yaml").read_text(encoding="utf-8"))
        self.assertIn("health_check", cfg["extensions"])
        self.assertIn("otlp", cfg["receivers"])

        exporters = cfg["exporters"]
        self.assertEqual(exporters["otlp/tempo"]["endpoint"], "tempo:4317")
        self.assertNotIn("otlp/jaeger", exporters)
        self.assertEqual(exporters["prometheus"]["endpoint"], "0.0.0.0:8889")
        self.assertTrue(exporters["prometheus"]["resource_to_telemetry_conversion"]["enabled"])
        self.assertEqual(exporters["otlphttp/loki"]["endpoint"], "http://loki:3100/otlp")

        for processor_name in ("filter/drop_probes", "tail_sampling", "transform/redact_logs"):
            self.assertIn(processor_name, cfg["processors"])

        pipelines = cfg["service"]["pipelines"]
        self.assertEqual(pipelines["traces"]["exporters"], ["otlp/tempo"])
        self.assertIn("filter/drop_probes", pipelines["traces"]["processors"])
        self.assertIn("tail_sampling", pipelines["traces"]["processors"])
        self.assertEqual(pipelines["metrics"]["exporters"], ["prometheus"])
        self.assertEqual(pipelines["logs"]["exporters"], ["otlphttp/loki"])
        self.assertIn("transform/redact_logs", pipelines["logs"]["processors"])
        for signal in ("traces", "metrics", "logs"):
            self.assertIn("otlp", pipelines[signal]["receivers"])

    def test_prometheus_scrapes_backends_and_loads_production_alerts(self) -> None:
        prom = yaml.safe_load((OBS / "prometheus" / "prometheus.yml").read_text(encoding="utf-8"))
        self.assertIn("/etc/prometheus/alerts.yml", prom["rule_files"])
        self.assertEqual(
            prom["alerting"]["alertmanagers"][0]["static_configs"][0]["targets"],
            ["alertmanager:9093"],
        )
        jobs = {job["job_name"]: job for job in prom["scrape_configs"]}
        for job_name, target in (
            ("otel-collector-metrics", "otel-collector:8889"),
            ("otel-collector-self", "otel-collector:8888"),
            ("tempo", "tempo:3200"),
            ("loki", "loki:3100"),
        ):
            self.assertIn(job_name, jobs)
            self.assertEqual(jobs[job_name]["static_configs"][0]["targets"], [target])
        self.assertEqual(
            jobs["otel-collector-metrics"]["metric_relabel_configs"][0]["action"],
            "labeldrop",
        )

        prom_linux = yaml.safe_load((OBS / "prometheus" / "prometheus.linux.yml").read_text(encoding="utf-8"))
        linux_jobs = {job["job_name"] for job in prom_linux["scrape_configs"]}
        for job_name in ("tempo", "loki", "node-exporter", "cadvisor", "dcgm-exporter"):
            self.assertIn(job_name, linux_jobs)

        alerts = yaml.safe_load((OBS / "prometheus" / "alerts.yml").read_text(encoding="utf-8"))
        groups = {g["name"]: g for g in alerts["groups"]}
        for group_name in ("ai-assistant-recording", "ai-assistant-slo", "ai-assistant-infrastructure"):
            self.assertIn(group_name, groups)

        records = {rule["record"] for rule in groups["ai-assistant-recording"]["rules"]}
        for record_name in (
            "ai_assistant:http_requests:rate5m",
            "ai_assistant:http_errors_4xx_ratio:5m",
            "ai_assistant:http_errors_5xx_ratio:5m",
            "ai_assistant:http_availability_ratio:5m",
            "ai_assistant:http_latency_p50_seconds:5m",
            "ai_assistant:http_latency_p95_seconds:5m",
            "ai_assistant:http_latency_p99_seconds:5m",
            "ai_assistant:llm_error_ratio:5m",
            "ai_assistant:llm_latency_p95_seconds:5m",
            "ai_assistant:llm_ttft_p95_seconds:5m",
            "ai_assistant:tokens_per_second:5m",
            "ai_assistant:tool_error_ratio:5m",
            "ai_assistant:tool_latency_p95_seconds:5m",
            "ai_assistant:process_cpu_cores:5m",
            "ai_assistant:trace_span_rate:5m",
            "ai_assistant:trace_error_ratio:5m",
            "ai_assistant:trace_latency_p95_seconds:5m",
            "ai_assistant:gpu_vram_usage_ratio",
            "ai_assistant:disk_free_ratio",
        ):
            self.assertIn(record_name, records)

        rules = {rule["alert"]: rule for rule in groups["ai-assistant-slo"]["rules"]}
        for alert_name in (
            "HighThrottleRate",
            "High4xxErrorRatio",
            "High503Rate",
            "High5xxErrorRatio",
            "HighProbeP95Latency",
            "HighHttpP95Latency",
            "HighAgentP95Latency",
            "HighLlmTtftP95",
            "HighToolErrorRate",
            "HighSchemaErrorRate",
            "HighCancelRecoveryLatency",
            "HighLlmErrorRate",
            "HighTraceErrorRatio",
            "AIAssistantTelemetryAbsent",
            "OTelCollectorDown",
            "OTelCollectorExportFailures",
            "OTelCollectorMemoryHigh",
            "OTelCollectorQueueHigh",
            "TempoDown",
            "TempoDiscardedSpans",
            "TempoIngesterFlushFailures",
            "TempoMetricsGeneratorSeriesHigh",
            "LokiDown",
            "LokiDiscardedSamples",
        ):
            self.assertIn(alert_name, rules)
        self.assertIn("TracePipelineLoss", rules)
        self.assertIn("agent_http_throttled_total", rules["HighThrottleRate"]["expr"])
        self.assertIn("agent_http_requests_total", rules["High503Rate"]["expr"])
        self.assertIn("ai_assistant:http_errors_5xx_ratio:5m", rules["High5xxErrorRatio"]["expr"])
        for rule in groups["ai-assistant-recording"]["rules"]:
            if "sum by" in rule["expr"]:
                self.assertIn("deployment_environment", rule["expr"])
        for name in ("AlertmanagerDown", "OTelCollectorRefusals", "AlertDeliveryFailures", "RuleEvaluationFailures"):
            self.assertIn(name, rules)
        self.assertIn("agent_http_request_duration_seconds_bucket", rules["HighHttpP95Latency"]["expr"])
        self.assertIn("agent_tool_calls_total", rules["HighToolErrorRate"]["expr"])
        self.assertIn("agent_llm_requests_total", rules["HighLlmErrorRate"]["expr"])
        self.assertIn("otelcol_exporter_send_failed_spans[5m]", rules["OTelCollectorExportFailures"]["expr"])
        self.assertIn("Tempo", rules["OTelCollectorExportFailures"]["annotations"]["description"])
        self.assertNotIn("Jaeger", rules["OTelCollectorExportFailures"]["annotations"]["description"])

        infra_rules = {rule["alert"]: rule for rule in groups["ai-assistant-infrastructure"]["rules"]}
        for alert_name in (
            "ProcessMemoryHigh",
            "ProcessOpenFdsHigh",
            "ContainerMemoryNearLimit",
            "ContainerCpuThrottlingHigh",
            "HighGpuVramUsage",
            "HighGpuTemperature",
            "HostExporterDown",
            "ContainerOOM",
            "GpuThermalThrottling",
            "LowDiskSpace",
            "DiskFillingFast",
        ):
            self.assertIn(alert_name, infra_rules)

        am_cfg = yaml.safe_load((OBS / "alertmanager" / "alertmanager.yml").read_text(encoding="utf-8"))
        self.assertIn("route", am_cfg)
        self.assertIn("receivers", am_cfg)

    def test_loki_enables_structured_metadata_retention_and_logql_rules(self) -> None:
        loki = yaml.safe_load((OBS / "loki" / "loki-config.yaml").read_text(encoding="utf-8"))
        self.assertEqual(loki["schema_config"]["configs"][0]["store"], "tsdb")
        self.assertEqual(loki["schema_config"]["configs"][0]["schema"], "v13")
        self.assertTrue(loki["limits_config"]["allow_structured_metadata"])
        self.assertTrue(loki["compactor"]["retention_enabled"])
        self.assertEqual(loki["compactor"]["delete_request_store"], "filesystem")
        otlp_attr_cfg = loki["limits_config"]["otlp_config"]["resource_attributes"]
        self.assertTrue(otlp_attr_cfg["ignore_defaults"])
        indexed = otlp_attr_cfg["attributes_config"][0]["attributes"]
        structured = otlp_attr_cfg["attributes_config"][1]["attributes"]
        self.assertIn("service.name", indexed)
        self.assertIn("deployment.environment", indexed)
        self.assertNotIn("service.instance.id", indexed)
        self.assertIn("service.instance.id", structured)
        self.assertTrue(loki["ruler"]["enable_api"])
        self.assertTrue(loki["ruler"]["enable_alertmanager_v2"])
        self.assertEqual(loki["ruler"]["alertmanager_url"], "http://alertmanager:9093")

        loki_rules = yaml.safe_load((OBS / "loki" / "rules" / "fake" / "ai-assistant-logs.yml").read_text(encoding="utf-8"))
        rule_names = {r["alert"]: r for r in loki_rules["groups"][0]["rules"]}
        for alert_name in (
            "HighErrorLogRate",
            "UnhandledExceptionBurst",
            "AuthFailureSpike",
            "ModelIntegrityErrorDetected",
            "SandboxIsolationViolation",
            "CheckpointBackendUnavailable",
            "ToolFailureLogSpike",
            "OtlpExportDegraded",
            "HighLogIngestionVolume",
        ):
            self.assertIn(alert_name, rule_names)
        self.assertIn("ERROR|CRITICAL|FATAL", rule_names["HighErrorLogRate"]["expr"])
        self.assertIn("tool_event", rule_names["ToolFailureLogSpike"]["expr"])
        self.assertIn('__error__=""', rule_names["ToolFailureLogSpike"]["expr"])
        for rule in rule_names.values():
            self.assertIn("deployment_environment", rule["expr"])
        self.assertIn("bytes_rate", rule_names["HighLogIngestionVolume"]["expr"])

    def test_grafana_provisions_correlated_tempo_datasources_and_dashboard(self) -> None:
        ds_cfg = yaml.safe_load(
            (OBS / "grafana" / "provisioning" / "datasources" / "datasources.yml").read_text(encoding="utf-8")
        )
        datasources = {ds["uid"]: ds for ds in ds_cfg["datasources"]}
        self.assertEqual(set(datasources), {"prometheus-ds", "loki-ds", "tempo-ds"})
        self.assertTrue(datasources["prometheus-ds"]["isDefault"])
        self.assertEqual(
            datasources["prometheus-ds"]["jsonData"]["exemplarTraceIdDestinations"][0]["datasourceUid"],
            "tempo-ds",
        )
        loki_derived = datasources["loki-ds"]["jsonData"]["derivedFields"]
        self.assertGreaterEqual(len(loki_derived), 2)
        for field in loki_derived:
            self.assertEqual(field["datasourceUid"], "tempo-ds")
            self.assertEqual(field["url"], "$${__value.raw}")

        tempo_data = datasources["tempo-ds"]["jsonData"]
        self.assertEqual(datasources["tempo-ds"]["type"], "tempo")
        self.assertEqual(datasources["tempo-ds"]["url"], "http://tempo:3200")
        self.assertTrue(tempo_data["nodeGraph"]["enabled"])
        self.assertEqual(tempo_data["serviceMap"]["datasourceUid"], "prometheus-ds")
        self.assertEqual(tempo_data["lokiSearch"]["datasourceUid"], "loki-ds")
        self.assertTrue(tempo_data["streamingEnabled"]["search"])
        self.assertTrue(tempo_data["streamingEnabled"]["metrics"])
        self.assertEqual(tempo_data["tracesToLogsV2"]["datasourceUid"], "loki-ds")
        self.assertTrue(tempo_data["tracesToLogsV2"]["customQuery"])
        self.assertIn('trace_id="$${__span.traceId}"', tempo_data["tracesToLogsV2"]["query"])
        for key in ("tracesToLogsV2", "tracesToMetrics"):
            self.assertIn({"key": "deployment.environment", "value": "deployment_environment"}, tempo_data[key]["tags"])
        self.assertEqual(tempo_data["tracesToMetrics"]["datasourceUid"], "prometheus-ds")
        self.assertGreaterEqual(len(tempo_data["tracesToMetrics"]["queries"]), 5)
        for query in tempo_data["tracesToMetrics"]["queries"]:
            self.assertIn("$${__tags}", query["query"])

        dash_provider = yaml.safe_load(
            (OBS / "grafana" / "provisioning" / "dashboards" / "dashboards.yml").read_text(encoding="utf-8")
        )
        self.assertEqual(
            dash_provider["providers"][0]["options"]["path"],
            "/etc/grafana/provisioning/dashboards/json",
        )

        dashboard = json.loads(
            (OBS / "grafana" / "provisioning" / "dashboards" / "json" / "ai-assistant-overview.json").read_text(
                encoding="utf-8"
            )
        )
        panel_ids: set[int] = set()
        occupied: set[tuple[int, int]] = set()
        for panel in dashboard["panels"]:
            self.assertNotIn(panel["id"], panel_ids, f"duplicate panel id {panel['id']}")
            panel_ids.add(panel["id"])
            gp = panel["gridPos"]
            self.assertGreaterEqual(gp["x"], 0)
            self.assertLessEqual(gp["x"] + gp["w"], 24)
            for xi in range(gp["x"], gp["x"] + gp["w"]):
                for yi in range(gp["y"], gp["y"] + gp["h"]):
                    self.assertNotIn((xi, yi), occupied, f"panel overlap at {(xi, yi)} for {panel['title']}")
                    occupied.add((xi, yi))

        panel_ds = {
            panel["datasource"]["uid"]
            for panel in dashboard["panels"]
            if "datasource" in panel
        }
        self.assertEqual(panel_ds, {"prometheus-ds", "loki-ds", "tempo-ds"})

        panel_exprs = [
            target.get("expr", "")
            for panel in dashboard["panels"]
            for target in panel.get("targets", [])
            if "expr" in target
        ]
        for expr in panel_exprs:
            self.assertNotIn('deployment_environment=~"$env",deployment_environment', expr)

        for expected_metric in (
            "agent_http_requests_total",
            "agent_http_in_flight_requests",
            "agent_http_request_duration_seconds_bucket",
            "agent_requests_total",
            "agent_request_duration_seconds_bucket",
            "agent_llm_requests_total",
            "agent_llm_request_duration_seconds_bucket",
            "agent_llm_ttft_seconds_bucket",
            "agent_schema_errors_total",
            "agent_step_action_guard_total",
            "agent_recovery_seconds_bucket",
            "agent_process_resident_memory_bytes",
            "agent_process_cpu_seconds_total",
            "agent_process_threads",
            "agent_process_open_fds",
            "agent_gpu_memory_used_bytes",
            "agent_gpu_temperature_celsius",
            "container_memory_working_set_bytes",
            "container_cpu_cfs_throttled_periods_total",
            "agent_disk_free_bytes",
            "agent_storage_file_bytes",
            "agent_disk_read_bytes_total",
            "prometheus_tsdb_head_chunks_storage_size_bytes",
            "otelcol_process_memory_rss",
            "otelcol_exporter_send_failed_spans[5m]",
            "otelcol_exporter_queue_size",
            "tempo_distributor_spans_received_total",
            "tempo_discarded_spans_total",
            "tempo_metrics_generator_registry_active_series",
            "loki_distributor_lines_received_total",
            "loki_discarded_samples_total",
            "traces_spanmetrics_calls_total",
            "traces_spanmetrics_latency_bucket",
            "traces_service_graph_request_total",
            'service_name=~"$service",deployment_environment=~"$env"',
            'severity_text=~"ERROR|CRITICAL|FATAL"',
            'severity_text=~"WARN|WARNING"',
            'severity_text=~"WARN|WARNING|ERROR|CRITICAL|FATAL"',
            "topk(5, sum by (scope_name)",
            "bytes_rate(",
            "tool_event",
            'trace_id=~"$trace_id"',
            "ModelIntegrityError",
        ):
            self.assertTrue(
                any(expected_metric in expr for expr in panel_exprs),
                f"missing dashboard metric expression: {expected_metric}",
            )

        self._check_dashboard_signals(dashboard)
        var_names = {v["name"] for v in dashboard["templating"]["list"]}
        for required_var in (
            "service",
            "env",
            "node",
            "level",
            "search",
            "trace_id",
            "min_duration",
            "traceql_filter",
        ):
            self.assertIn(required_var, var_names)

        level_var = next(v for v in dashboard["templating"]["list"] if v["name"] == "level")
        level_values = {opt["value"] for opt in level_var["options"]}
        self.assertIn("WARN|WARNING", level_values)
        self.assertIn("CRITICAL|FATAL", level_values)

        tempo_targets = [
            target
            for panel in dashboard["panels"]
            if panel.get("datasource", {}).get("uid") == "tempo-ds"
            for target in panel.get("targets", [])
        ]
        self.assertTrue(any(t.get("queryType") == "serviceMap" for t in tempo_targets))
        traceql_queries = [t.get("query", "") for t in tempo_targets if t.get("queryType") == "traceql"]
        for expected_traceql in (
            "| rate()",
            "| count_over_time()",
            "quantile_over_time(span:duration, 0.95)",
            "quantile_over_time(span:duration, 0.99)",
            "avg_over_time(span:duration)",
            "max_over_time(span:duration)",
            "duration > 2s",
            "status = error",
            "| select(",
            "span.tool_name",
            "resource.deployment.environment",
            "${traceql_filter:raw}",
            "duration >= $min_duration",
        ):
            self.assertTrue(
                any(expected_traceql in q for q in traceql_queries),
                f"missing TraceQL expression: {expected_traceql}",
            )
        for expr in panel_exprs:
            if "traces_spanmetrics_" in expr or "agent_" in expr:
                self.assertIn('deployment_environment=~"$env"', expr)
        for q in traceql_queries:
            self.assertNotIn("| rate()) /", q)
            self.assertIn("resource.deployment.environment", q)
            self.assertEqual(q.count("{"), q.count("}"), f"unbalanced braces in TraceQL: {q}")
            self.assertEqual(q.count("("), q.count(")"), f"unbalanced parens in TraceQL: {q}")

    def test_desktop_exporters_and_sparse_dashboard(self) -> None:
        overlay = yaml.safe_load((OBS.parent / "compose.observability.desktop.yaml").read_text(encoding="utf-8"))
        services = overlay["services"]
        health = services["desktop-cgroups"]["healthcheck"]["test"]
        self.assertEqual(health[0], "CMD-SHELL")
        self.assertIn("stat -c %Y /textfile/cgroups.prom", health[1])
        self.assertIn("-lt 45", health[1])
        for name in ("node-exporter", "cadvisor", "desktop-cgroups"):
            self.assertNotIn("ports", services[name])
            self.assertNotIn("/var/run", str(services[name]["volumes"]))
        jobs = yaml.safe_load((OBS / "prometheus/desktop.yml").read_text(encoding="utf-8"))["scrape_configs"]
        self.assertEqual({job["job_name"] for job in jobs}, {"node-exporter", "cadvisor"})
        path = OBS / "grafana/provisioning/dashboards/json/ai-assistant-overview.json"
        panels = {p["id"]: p for p in json.loads(path.read_text(encoding="utf-8"))["panels"]}
        for number in (106, 107):
            self.assertEqual(len(panels[number]["targets"]), 2)
            self.assertEqual(panels[number]["fieldConfig"]["defaults"]["custom"]["thresholdsStyle"]["mode"], "line")
        for number in (5, 10, 68, 69, 77):
            for target in panels[number]["targets"]:
                self.assertIn("_sum{", target["expr"])
                self.assertIn("_count{", target["expr"])
        for number in (20, 98, 112):
            complete, partial = panels[number]["targets"]
            self.assertIn("avg_over_time", complete["expr"])
            self.assertIn(" >= 0.99", complete["expr"])
            self.assertEqual(partial["expr"], complete["expr"].replace(" >= 0.99", " < 0.99"))
            self.assertIn("Partial", partial["legendFormat"])
            self.assertEqual(panels[number]["options"]["textMode"], "value_and_name")
        for number in (12, 18, 24, 27, 111):
            targets = panels[number]["targets"]
            for target in targets[:1] if number == 27 else targets:
                self.assertIn("_count{", target["expr"])
                self.assertIn("_sum{", target["expr"])
                self.assertIn('le!="+Inf"', target["expr"])
        self._check_first_observations(panels)
        self.assertIn('ok="true"', panels[61]["targets"][0]["expr"])
        for number in (20, 98):
            self.assertEqual(panels[number]["fieldConfig"]["defaults"]["unit"], "none")
        self.assertEqual(panels[61]["fieldConfig"]["defaults"]["custom"]["showPoints"], "always")
        self.assertIn("or on(tool)", panels[61]["targets"][0]["expr"])
        self.assertIn("or 0 *", panels[14]["targets"][1]["expr"])
        for index, period in enumerate(("24h", "7d", "30d")):
            coverage = panels[137]["targets"][index]["expr"]
            self.assertIn(f"[{period}:5m]", coverage)
            self.assertIn("count_over_time", coverage)
            self.assertNotIn("vector(0)", coverage)
        self.assertIn('provider="local"', panels[112]["targets"][0]["expr"])
        self.assertIn("desktop_container_oom_kills_total", panels[124]["targets"][0]["expr"])
        self.assertIn("thermal_hw_microseconds", panels[118]["targets"][1]["expr"])
        for number in (131, 132, 133):
            self.assertIn("N/A", panels[number]["fieldConfig"]["defaults"]["noValue"])

    def _check_first_observations(self, panels: dict) -> None:
        for number in (14, 25, 26, 27):
            observed = [t for t in panels[number]["targets"] if "$__interval" in t["expr"]]
            self.assertEqual(len(observed), 2 if number == 25 else 1)
            for target in observed:
                self.assertIn("last_over_time(", target["expr"])
                self.assertIn("unless present_over_time(", target["expr"])
                self.assertIn("{{replica}}", target["legendFormat"])
        recovery = panels[27]["targets"][1]["expr"]
        self.assertIn("agent_recovery_seconds_sum{", recovery)
        self.assertIn("agent_recovery_seconds_count{", recovery)
        self.assertIn("== 1", recovery)

    def test_dashboard_preserves_replica_identity_and_counts(self) -> None:
        path = OBS / "grafana/provisioning/dashboards/json/ai-assistant-overview.json"
        panels = {p["id"]: p for p in json.loads(path.read_text(encoding="utf-8"))["panels"]}
        for number in (29, 30, 31, 48, 49, 50):
            for target in panels[number]["targets"]:
                with self.subTest(panel=number, ref=target["refId"]):
                    self.assertIn("service_instance_id", target["expr"])
                    self.assertIn("{{replica}}", target["legendFormat"])
        self.assertIn("count by", panels[130]["targets"][0]["expr"])
        self.assertIn('up{job="prometheus"}', panels[96]["targets"][0]["expr"])
        self.assertNotIn("* 0", panels[95]["targets"][0]["expr"])
        for number in (102, 103, 104, 105, 137):
            for target in panels[number]["targets"]:
                self.assertIn("timestamp(agent_process_uptime_seconds", target["expr"])
                self.assertIn("< 90", target["expr"])

    def test_dashboard_filters_and_sparse_values(self) -> None:
        path = OBS / "grafana/provisioning/dashboards/json/ai-assistant-overview.json"
        dashboard = json.loads(path.read_text(encoding="utf-8"))
        panels = {p["id"]: p for p in dashboard["panels"]}
        node = next(v for v in dashboard["templating"]["list"] if v["name"] == "node")
        choices = [option["value"] for option in node["options"][1:]]
        self.assertEqual(choices, [*AGENT_NODES, "tool_batch"])
        self.assertEqual(node["query"], "All : .*," + ",".join(f"{n} : {n}" for n in choices))
        self.assertEqual(node["current"]["value"], ".*")
        node_pattern = "agent[.](" + "|".join(choices) + ")"
        for number in (11, 12, 70, 71, 72):
            for target in panels[number]["targets"]:
                query = target.get("expr") or target["query"]
                self.assertIn(node_pattern, query)
                self.assertIn("$node", query)
        for panel in panels.values():
            if panel.get("datasource", {}).get("type") == "loki":
                expr = panel["targets"][0]["expr"]
                for variable in ("$trace_id", "$search", "$level"):
                    self.assertIn(variable, expr, panel["title"])
        for number in (53, 54, 56):
            self.assertIn(panels[97]["targets"][0]["expr"], panels[number]["targets"][0]["expr"])
        loki = yaml.safe_load((OBS / "loki" / "loki-config.yaml").read_text(encoding="utf-8"))
        log_limit = panels[63]["targets"][0].get("maxLines")
        self.assertEqual(log_limit, 10_000)
        self.assertEqual(log_limit, loki["limits_config"].get("max_entries_limit_per_query"))
        # Grafana 11.5 Loki queryUtils.requestSupportsSplitting checks this refId
        # marker. Repainting each day's logs can outlast the 30s refresh cycle.
        self.assertIn("do-not-chunk", panels[63]["targets"][0]["refId"])
        for number in (80, 81, 82, 83, 84):
            self.assertEqual(panels[number]["targets"][0]["limit"], 1000)
        for number in (83, 84):
            self.assertEqual(panels[number]["targets"][0].get("spss"), 20)
        for number in (2, 7):
            self.assertGreaterEqual(panels[number]["fieldConfig"]["defaults"]["decimals"], 3)
        for number in (27, 35, 40, 47):
            self.assertEqual(panels[number]["fieldConfig"]["defaults"]["custom"]["thresholdsStyle"]["mode"], "line")
        for number in (58, 60, 88):
            self.assertEqual(panels[number]["fieldConfig"]["defaults"]["custom"]["showPoints"], "always")
        # Tempo uses the specialist label as the frame refId for both aggregations.
        for number, operation in ((73, "avg"), (138, "max")):
            self.assertEqual(len(panels[number]["targets"]), 1)
            self.assertIn(operation + "_over_time", panels[number]["targets"][0]["query"])
            self.assertIn(operation, panels[number]["title"].lower())

    def _check_dashboard_signals(self, dashboard: dict) -> None:
        panels = {p["id"]: p for p in dashboard["panels"]}
        self.assertEqual(len(panels), len(dashboard["panels"]))
        for number in (65, 66, 68, 69):
            self.assertEqual(panels[number]["datasource"]["type"], "prometheus")
            self.assertTrue(panels[number]["targets"][0]["instant"])
        for number in (102, 103, 104, 105):
            query = panels[number]["targets"][0]["expr"]
            self.assertIn("last_over_time(", query)
            self.assertIn("count_over_time(", query)
        self.assertIn("span.http.status_code != nil", panels[86]["targets"][0]["query"])
        self.assertIn("span.specialist != nil", panels[73]["targets"][0]["query"])
        counters = (OBS / "dcgm-counters.csv").read_text(encoding="utf-8")
        self.assertIn("DCGM_FI_PROF_DRAM_ACTIVE, gauge", counters)
        self.assertIn("DCGM_FI_DEV_THERMAL_VIOLATION, counter", counters)
        self.assertIn("/ 1e6", panels[118]["targets"][0]["expr"])
        for number in (131, 132, 133):
            self.assertIn("idelta(", panels[number]["targets"][0]["expr"])
        for number in (53, 54, 56):
            self.assertIn("count_over_time", panels[number]["targets"][0]["expr"])


if __name__ == "__main__":
    unittest.main()
