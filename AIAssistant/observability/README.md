# AI Assistant Observability Stack

End-to-end OpenTelemetry routing and Grafana LGTM observability stack:

```text
ai-assistant (OTLP/HTTP)
  ├── Traces  (/v1/traces)  ──► otel-collector:4318 ──(OTLP/gRPC)──► tempo:4317
  │                                                                   └─► metrics_generator (remote_write) ─► prometheus:9090
  ├── Metrics (/v1/metrics) ──► otel-collector:4318 ──(scrape :8889)► prometheus:9090 ─► alertmanager:9093
  └── Logs    (/v1/logs)    ──► otel-collector:4318 ──(OTLP/HTTP)──► loki:3100/otlp
                                                                          │
Grafana (:3000) ◄── PromQL (Prometheus) + LogQL (Loki) + TraceQL (Tempo) ─┘
```

## Quick Start

From `AIAssistant/`:

```powershell
# Desktop-local mode (Qt/Python server running on host -> localhost:4318)
# Includes in-app GPU/VRAM (nvidia-smi TTL-cached), Disk, SQLite/RAG cache sizes, Tempo + TraceQL, and Alertmanager
docker compose -f compose.observability.yaml up -d

# Docker Desktop with WSL2 and cgroup v2. Keep this overlay on subsequent starts.
docker compose -f compose.observability.yaml -f compose.observability.desktop.yaml up -d node-exporter cadvisor desktop-cgroups prometheus

# Full-container mode (ai-assistant + OTel Collector + Prometheus + Alertmanager + Loki + Tempo + Grafana)
docker compose -f compose.yaml -f compose.observability.yaml -f compose.observability.app.yaml up -d

# Linux production exporters (adds node-exporter, cAdvisor; add `--profile gpu` for DCGM exporter)
docker compose -f compose.yaml -f compose.observability.yaml -f compose.observability.app.yaml -f compose.observability.linux.yaml --profile gpu up -d
```

Check health from host:

```powershell
curl http://127.0.0.1:13133/   # OTel Collector health_check
curl http://127.0.0.1:9090/-/healthy
curl http://127.0.0.1:9093/-/healthy
curl http://127.0.0.1:3100/ready
curl http://127.0.0.1:3200/ready
curl http://127.0.0.1:3000/api/health
```

## Endpoints (loopback only)

| Service | URL | Purpose |
|---------|-----|---------|
| Grafana | http://127.0.0.1:3000 | Provisioned dashboard (`AI Assistant — Production Observability`) & Explore |
| Prometheus | http://127.0.0.1:9090 | PromQL queries, remote-write receiver (Tempo span-metrics/service-graphs), recording rules & alerts (`alerts.yml`) |
| Alertmanager | http://127.0.0.1:9093 | Alert routing, grouping, and inhibition (`alertmanager.yml`) |
| Loki | http://127.0.0.1:3100 | Native OTLP log ingestion (`/otlp/v1/logs`), LogQL API & alert rules (`ai-assistant-logs.yml`) |
| Tempo | http://127.0.0.1:3200 | Native OTLP trace ingestion (internal `:4317`/`:4318`), TraceQL search & metrics, `metrics_generator` |
| OTel Collector | http://127.0.0.1:4318 / :4317 | OTLP HTTP & gRPC receivers |

## Single-host production deployment

The base stack uses a null receiver for desktop development. For production,
supply a unique `GRAFANA_ADMIN_PASSWORD` and set `ALERT_WEBHOOK_URL_FILE`
to an absolute path outside Git. The file must contain the HTTPS URL of an
Alertmanager-compatible receiver on one line, readable by the container.
The overlay requires both settings and mounts that file as a Compose secret.
Grafana only uses the initial password on a fresh database. Rotate the
existing admin password separately when reusing a Grafana volume.

```sh
docker compose -f compose.yaml -f compose.observability.yaml -f compose.observability.app.yaml -f compose.observability.production.yaml config --quiet
docker compose -f compose.yaml -f compose.observability.yaml -f compose.observability.app.yaml -f compose.observability.production.yaml up -d
```

For Linux exporters, insert `-f compose.observability.linux.yaml` before the
production overlay. Enable `--profile gpu` only on NVIDIA hosts. The production
overlay sets `deployment.environment=production`, disables node payloads and
checks for the production heartbeat even when other environments are healthy.
For a host process, set `OTEL_RESOURCE_ATTRIBUTES=deployment.environment=production`,
`AGENT_TRACE_PAYLOADS=0`, `AGENT_OBSERVABILITY=1` and
`AGENT_OTLP_ENDPOINT=http://127.0.0.1:4318/v1/traces` in its environment.
Use `DEPLOYMENT_ENVIRONMENT=staging` with the app overlay for a staging container.
A missing environment defaults to `local`.

Keep backend ports on loopback. Provide authenticated TLS ingress if access
is needed from another host. Verify firing and resolved notifications with
your on-call receiver before rollout and monitor Alertmanager externally.
An Alertmanager outage can prevent its own alert from reaching the receiver.
Use a separate stack per security boundary. Dashboard filters are not tenant isolation.

## Verification

From `AIAssistant/`, run against the matching Compose ports. Export any custom
port variables in the shell. Allow at least one ruler interval after startup.

```sh
docker run --rm -v "${PWD}/observability/prometheus:/etc/prometheus:ro" -w /etc/prometheus --entrypoint promtool prom/prometheus:v3.2.1 test rules test-rules.yml
python observability/check_queries.py  # append --production with the production overlay
```

The rule fixture covers healthy, idle and failing environments, probe exclusion,
a missing production heartbeat, overlapping receiver labels and partial exporter
metrics. The read-only script runs dashboard queries with default, all-service
and production filters, tests trace correlations and checks loaded rule health.
A successful empty result checks execution only. Verify real traffic in addition.
The service map uses linked client/server spans and virtual client nodes. Host,
container and DCGM series are scoped to the stack. Only application series
carry the service and deployment filters.

## Retention and availability

Prometheus enforces both time (`PROMETHEUS_RETENTION_TIME`, default `35d`) and size
(`PROMETHEUS_RETENTION_SIZE`, default `5GB`) TSDB retention caps, and enables
`--web.enable-remote-write-receiver` so Tempo's `metrics_generator` pushes
`traces_spanmetrics_*` and `traces_service_graph_*` with exemplars directly into Prometheus.
Tempo persists blocks and WAL across container restarts using the `tempo_data` named
volume at `/var/tempo` (initialized for non-root UID `10001` by `tempo-init`) with
`compactor.compaction.block_retention: 168h` (matching Loki's `168h` retention) and
`usage_report.reporting_enabled: false`.

Note: `grafana/tempo:2.7.2` uses a distroless image without `wget`/`curl`/`--health`,
so `otel-collector` waits on `tempo: service_started` (protected by `sending_queue` +
`retry_on_failure`), while Prometheus scrapes `tempo:3200/metrics` (`up{job="tempo"}`)
and raises `TempoDown` if Tempo stops responding.

## Correlation

- **Loki → Tempo:** Derived fields link both structured metadata `trace_id` and text `trace_id=<32-hex>` directly to Tempo.
- **Tempo → Loki:** `tracesToLogsV2` filters Loki structured metadata by `trace_id` with service and environment tags; `lokiSearch` links log search to Tempo.
- **Tempo → Prometheus:** `tracesToMetrics` filters spans by `$${__tags}` (`service_name`, `deployment_environment`) across HTTP request rate, 5xx rate, HTTP p95, Node p95, LLM p95, and Tool error ratio.
- **Tempo → Service Map / Node Graph:** `serviceMap` reads `traces_service_graph_*` from Prometheus and powers the Grafana `nodeGraph` panel.
- **Prometheus → Tempo:** `exemplarTraceIdDestinations` links `trace_id` exemplars to Tempo (Prometheus runs with `--enable-feature=exemplar-storage`).

## Key Metrics & Alerts (PromQL, LogQL, TraceQL)

Duration histograms use explicit second-based buckets (`HISTOGRAM_BUCKETS` in
`src/ai_assistant/observability/metrics.py` and `span_metrics.histogram_buckets` in
`observability/tempo/tempo-config.yaml`, with agent latency extended to `300s` for multi-step
agentic/LLM runs) across direct `/metrics`, OTel `MeterProvider` views, and Tempo:

- **HTTP (RED & SLO):** `agent_http_requests_total` (`method`, `status`, `route`),
  `agent_http_request_duration_seconds`, `agent_http_in_flight_requests`,
  `agent_http_throttled_total` (`surface="http"|"run_budget"`), availability (`1 - 5xx`), 4xx/5xx ratios, p50/p95/p99
- **Agent & Tools:** `agent_requests_total`, `agent_request_duration_seconds`,
  `agent_tool_calls_total`, `agent_tool_duration_seconds`,
  `agent_schema_errors_total`, `agent_step_action_guard_total`,
  `agent_approval_decisions_total`, `agent_recovery_seconds` (SLO `< 2s`)
- **LLM (agent + `/v1/chat/completions`):** `agent_llm_requests_total`,
  `agent_llm_request_duration_seconds`, `agent_llm_ttft_seconds`, `agent_tokens_total`
  (including local streaming token estimates when the backend omits `usage`)
- **Tempo Derived Metrics (PromQL via `metrics_generator`):**
  `traces_spanmetrics_calls_total`, `traces_spanmetrics_latency_bucket`
  (labeled natively by `service`, `span_name`, `status_code`, plus bounded dimensions
  `http.method`, `http.route`, `http.status_code`, `node`, `specialist`, `tool_name`),
  `traces_service_graph_request_total`, `traces_service_graph_request_failed_total`
- **Process & Runtime (OTel observable; requires `psutil`):**
  `agent_process_resident_memory_bytes`, `agent_process_cpu_seconds_total`,
  `agent_process_uptime_seconds`, `agent_process_threads`, `agent_process_open_fds`
- **GPU & VRAM (in-app TTL-cached `nvidia-smi` OR Linux `dcgm-exporter`):**
  `agent_gpu_memory_used_bytes`, `agent_gpu_memory_total_bytes`,
  `agent_gpu_utilization_ratio`, `agent_gpu_temperature_celsius`, `agent_gpu_power_watts`
- **Container & Disk / Storage / I/O:** `container_memory_working_set_bytes`,
  `container_cpu_cfs_throttled_periods_total` (cAdvisor), `agent_disk_total_bytes`,
  `agent_disk_used_bytes`, `agent_disk_free_bytes`, `agent_storage_file_bytes`
  (`checkpoints`, `memory`, `tasks`, `rag_cache`), `agent_disk_read_bytes_total`,
  `agent_disk_write_bytes_total`
- **Observability Pipeline & Backend Health:** `otelcol_*`, `prometheus_tsdb_*`,
  `tempo_distributor_spans_received_total`, `tempo_ingester_live_traces`,
  `tempo_discarded_spans_total`, `tempo_ingester_flush_failed_retries_total`,
  `tempo_metrics_generator_registry_active_series`,
  `loki_distributor_lines_received_total`, `loki_discarded_samples_total`,
  `loki_ingester_memory_streams`, `up`

HTTP availability excludes `/health`, `/livez`, `/readyz` and `/metrics`. A service
with active traffic and no error series has zero errors. An idle service has
no availability sample. HTTP status records the response start once, including
an inferred 500 for an unhandled exception before headers. A failure after
headers marks the server span as errored and keeps the original HTTP code.
Tune traffic floors, latency, memory, disk and GPU thresholds in `alerts.yml`
against the workload and capacity of each deployment.

### Reading the production dashboard

- Check App telemetry and heartbeat first. A missing source, an idle service and
  zero errors have different meanings. The three intake ages use the most
  recent positive counter change in the last hour across the collector, with
  15s resolution. Refusals and failed sends describe separate stages. Sampling
  and retries prevent an exact end-to-end loss estimate.
- The request objective is 99.9% over 30 days. Only 5xx consume budget.
  Availability for 24h, 7d and 30d requires traffic and heartbeat coverage
  for at least 99% of five-minute intervals across the selection. Long rules
  run every 15m. The dashboard reads the most recent sample within 17m.
  The heartbeat coverage panel shows the fraction of five-minute checks
  with a heartbeat for each window, independently of HTTP availability.
  Negative remaining budget means overspend. Size the Prometheus volume and
  retention size cap for more than 30 days at measured ingestion rates.
  The default 35d time limit alone cannot guarantee that history.
- The 5m span statistics use Tempo spanmetrics histograms in Prometheus.
  Histogram estimates depend on the configured buckets. TraceQL panels use
  sampled spans and the dashboard time range.
- Token, span and API fee estimates are marked **Partial** when fewer than
  99% of 30-second windows contain a successful scrape of the corresponding
  target. Gaps can distort counter extrapolation. Exclude partial estimates
  from billing and SLO decisions. Missing counters stay unavailable.
  The audit failure chart shows zero only for a tool with a successfully
  parsed positive audit and no matching failures in that interval. The
  503 chart requires observed response activity for a zero per route.
- For a single observed completion, HTTP, agent, LLM, tool and recovery
  duration panels use duration sum divided by count. Multiple samples
  use histogram estimates, with finite bounds up to 3600s. Deploy both
  the application and Tempo when changing bucket boundaries.
- Model rates use `agent_model_tokens_total`. Local models have zero external
  API fees, excluding hardware and energy. For remote inference set the billing model regex to
  a single tariff and enter prompt and completion USD per million tokens.
  A negative price disables the remote estimate. Token increases are extrapolated
  and exclude surcharges and discounts. Retry counts include user retries
  and agent revisions. Timeouts count observed inference exceptions.
- The Desktop overlay monitors the Docker Linux VM, including eth interfaces
  in its host network namespace. Application disk metrics still describe
  the actual data directory on Windows. Containers use 12-character IDs.
  The textfile collector reads cgroup v2 OOM kills without the Docker socket
  or kernel log. Check `node_textfile_scrape_error == 0` and sample age below
  45 seconds. Without quotas use the working set and CPU cores panels.
  Limit ratios are undefined for unlimited containers. The disk forecast
  requires 1296 samples in 6h at a 15s scrape interval. Current process and
  application disk gauges expire after 90s.
- NVIDIA driver counters provide separate hardware and software thermal
  slowdown durations where supported. They can overlap.
- Native Linux host and container panels use the Linux overlay. The optional
  GPU profile loads `dcgm-counters.csv`. DRAM active cycles require profiling
  support. Memory busy time is a utilization measure. Thermal violation time
  converts [DCGM microseconds](https://docs.nvidia.com/datacenter/dcgm/3.0/dcgm-api/dcgm-api-field-ids.html)
  to seconds. Unsupported counters stay unavailable.

Prometheus `alerts.yml` defines five rule groups:

- `ai-assistant-budget` records burn by service and environment. Fast burn
  requires both 5m and 1h above 14.4× for 2m. Slow burn requires 30m and
  6h above 6× for 15m. Each requires 100 requests in its longer window.
- `ai-assistant-long-windows` records requests, failures and burn for 24h, 7d and 30d.
- `ai-assistant-recording`: HTTP availability/4xx/5xx/p50/p95/p99, LLM error/p95/TTFT/tokens, tool error/p95, process CPU, Tempo spanmetrics rate/error/p95, GPU VRAM ratio, disk free ratio
- `ai-assistant-slo`: throttle/4xx/503/5xx (with min-traffic guards), split probe/HTTP/agent p95, LLM error/TTFT, tool/schema error, cancel recovery > 2s, trace error ratio, `AIAssistantTelemetryAbsent`, Collector/Tempo/Loki health, refusals, discards, rule evaluation and notification failures
- `ai-assistant-infrastructure`: `ProcessMemoryHigh`, `ProcessOpenFdsHigh`, `ContainerMemoryNearLimit`, `ContainerCpuThrottlingHigh`, `HostExporterDown`, `ContainerOOM`, `GpuThermalThrottling`, `HighGpuVramUsage`, `HighGpuTemperature`, `LowDiskSpace`, `DiskFillingFast`

## TraceQL Metrics & Query Patterns

Tempo enables `local-blocks` (`filter_server_spans: false`, `flush_to_storage: true`) so
internal `agent.*` spans (`route`, `build_plan`, `schedule`, `execute`, `await_ack`, `respond`, `tool_batch`)
are indexed for TraceQL metrics in Grafana:

```traceql
# Span rate & error rate by agent node
{ resource.service.name =~ "ai-assistant" && name =~ "agent\\..*" } | rate() by (span:name)
{ resource.service.name =~ "ai-assistant" && status = error } | rate() by (span:name)

# Latency percentiles (seconds) & avg/max by specialist
{ resource.service.name =~ "ai-assistant" } | quantile_over_time(span:duration, 0.95) by (span:name)
{ resource.service.name =~ "ai-assistant" } | avg_over_time(span:duration) by (span.specialist)

# Flatten error/slow spans or tool executions
{ resource.service.name =~ "ai-assistant" && (status = error || duration > 5s) } | select(span.node, span.specialist, span.tool_name, span.iteration, span.http.route, span.http.status_code)
```

Tempo 2.7.2 rejects division between TraceQL rate pipelines. The dashboard
computes the weighted five-minute span error ratio in PromQL using
`traces_spanmetrics_calls_total`. The per-environment recording rule is
`ai_assistant:trace_error_ratio:5m`. Server and child spans both contribute.
A newly ingested log can precede the corresponding trace during batching
and the 5s sampling window. Retry after export if the first lookup is empty.
The recent-traces textbox accepts one extra predicate such as
`span.http.status_code >= 500`. Service, environment and minimum duration
are interpolated directly by the panel.

## LogQL, Trace Sampling & Privacy Hardening

- **Trace payload scrubbing:** Node span payloads are scrubbed via `scrub_pii()`
  and disabled with `AGENT_TRACE_PAYLOADS=0`. For production `ai-assistant`
  spans the collector retains only HTTP method, route, status, node, specialist,
  tool name and iteration attributes. Avoid sensitive exception messages,
  event bodies and log fields at source.
- **Collector filtering & sampling:** `filter/drop_probes` drops `/health`, `/livez`, `/readyz`
  and `/metrics` spans; `tail_sampling` defaults to 100%. Reducing sampling biases span-derived
  rates and ratios. Size the decision window and memory for long agent runs
  before changing it. HTTP SLOs use unsampled application counters.
- **Log redaction:** `transform/redact_logs` scrubs secrets, emails, and IPv4
  addresses before records reach Loki.
- **Loki cardinality, severity mapping & ruler:** `ignore_defaults: true` keeps only
  `service.name` and `deployment.environment` indexed (moving `service.instance.id`
  to structured metadata). The ruler sends alerts via Alertmanager API v2. Because OpenTelemetry Python maps `WARNING` → `WARN` and
  `CRITICAL` → `FATAL`, Grafana LogQL panels/variables match `WARN|WARNING` and
  `ERROR|CRITICAL|FATAL`. `observability/loki/rules/fake/ai-assistant-logs.yml` defines
  production LogQL alerts: `HighErrorLogRate`, `UnhandledExceptionBurst`,
  `AuthFailureSpike`, `ModelIntegrityErrorDetected`, `SandboxIsolationViolation`,
  `CheckpointBackendUnavailable`, `ToolFailureLogSpike`, `OtlpExportDegraded`, and
  `HighLogIngestionVolume`. Tool queries extract only audit fields and exclude parser errors.
- **Dashboard variables:** `service`, `env` (`deployment.environment`), `node`,
  `level`, `search`, `trace_id`, `min_duration`, and `traceql_filter`.
- **Prometheus label hygiene:** `metric_relabel_configs` drops pure duplicate/SDK
  noise labels (`exported_instance`, `exported_job`, `telemetry_sdk_*`) while
  retaining `service_instance_id` for multi-replica collision safety.
- **Production note:** For multi-replica horizontal scale, run Tempo & Loki in
  distributed mode backed by object storage (S3/GCS) with auth/TLS, and use the production webhook overlay.

## Optional direct `/metrics` scrape

The default pipeline pushes metrics through OpenTelemetry Collector → Prometheus.
For an alternative scrape of `ai-assistant:8080/metrics`, mount a read-only secret file
containing `AI_ADMIN_TOKEN` at `/etc/prometheus/secrets/ai_admin_token` and uncomment
the `ai-assistant-direct` job in `prometheus/prometheus.yml`.

Do not count the same instance through both pipelines in SLO queries.
