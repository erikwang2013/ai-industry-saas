# Monitoring Assets

Prometheus alert rules and a Grafana dashboard for the `ai-industry-saas` `/metrics` endpoint.

## Deployment

1. Scrape the service `/metrics` endpoint with job label `ai-industry-saas`:

```yaml
scrape_configs:
  - job_name: ai-industry-saas
    metrics_path: /metrics
    static_configs:
      - targets: ["127.0.0.1:8000"]
```

2. Load `alerts.yml` in Prometheus (`rule_files`) or as a PrometheusRule resource.
3. Import `grafana-dashboard.json` into Grafana and select the Prometheus datasource
   (panel datasource uid defaults to `prometheus`).

## Metrics

| Metric | Meaning |
| --- | --- |
| `aiis_up` | Service up indicator (always `1` when `/metrics` responds) |
| `aiis_http_requests_total`, `aiis_http_errors_total` | HTTP request and error counters |
| `aiis_http_request_duration_seconds_sum`, `aiis_http_request_duration_seconds_count` | HTTP duration sum/count (average latency) |
| `aiis_build_info{version,core_version}` | Application and core version info |
| `aiis_process_start_time_seconds` | Process start time (unix seconds) |
| `aiis_feature_enabled{feature}` | Business feature switch state (`1` enabled, `0` disabled) |
| `aiis_scheduler_running`, `aiis_scheduler_loops_total` | Scheduler loop state and executed cycles |
| `aiis_scheduler_last_run_timestamp_seconds`, `aiis_scheduler_last_finish_timestamp_seconds` | Scheduler last cycle start/finish (unix seconds, `0` when absent) |
| `aiis_job_run_state_total{status}` | `JobRunState` rows grouped by status |
| `aiis_job_alert_total` | `JobRunState` rows with `alert_flag=true` |
| `aiis_pack_snapshot_total`, `aiis_pack_snapshot_bytes` | Stored snapshot count and total size |
| `aiis_runtime_audit_log_total` | Runtime audit log entries |
| `aiis_tenants_total`, `aiis_packs_published_total`, `aiis_pack_operations_total` | Runtime DB counts |
| `aiis_llm_requests_total{provider,model,status}` | LLM completion calls by status (`ok` / `error`) |
| `aiis_llm_tokens_total{provider,model,type}` | LLM tokens by type (`input` / `output`) |
| `aiis_llm_cost_usd_total{provider,model}` | Estimated LLM cost in USD |
| `aiis_llm_monthly_tokens{provider,model,month}` | Current-month LLM tokens (input + output) per UTC `YYYY-MM` |
| `aiis_llm_monthly_cost_usd{provider,model,month}` | Current-month estimated LLM cost in USD per UTC `YYYY-MM` |
| `aiis_llm_budget_tokens`, `aiis_llm_budget_cost_usd` | Configured monthly LLM budget (`0` = disabled) |
| `aiis_platform_adapter_requests_total{platform,status}` | Outbound platform adapter calls by status (`ok` / `error` / `rate_limited` / `circuit_open`) |
| `aiis_platform_adapter_request_duration_seconds_sum{platform,status}`, `aiis_platform_adapter_request_duration_seconds_count{platform,status}` | Platform adapter duration sum/count |
| `aiis_platform_adapter_errors_total{platform}`, `aiis_platform_adapter_rate_limited_total{platform}` | Platform adapter errors and rate-limit responses |
| `aiis_platform_adapter_circuit_opened_total{platform}`, `aiis_platform_adapter_circuit_rejected_total{platform}`, `aiis_platform_adapter_circuit_state{platform}` | Circuit breaker open transitions, rejected calls and current state (`0` closed, `1` half_open, `2` open) |
| `aiis_notification_sent_total{channel,result}`, `aiis_notification_replays_total{channel}` | Notification outbox dispatch outcomes and replay attempts |
| `aiis_notification_outbox_inflight{channel}`, `aiis_notification_outbox_failed{channel}` | Notification outbox in-flight and failed/dead backlog gauges |
| `aiis_backup_control_plane_total{result}`, `aiis_backup_control_plane_last_success_timestamp_seconds`, `aiis_backup_control_plane_last_duration_seconds`, `aiis_backup_control_plane_last_size_bytes` | Control-plane backup successes/failures and last successful run details |
| `aiis_scheduler_queue_tasks{status}`, `aiis_scheduler_queue_dead`, `aiis_scheduler_queue_alert`, `aiis_scheduler_queue_oldest_pending_age_seconds` | `SchedulerTask` queue counts by status, dead/alert gauges and oldest pending age |
| `aiis_errors_total{type,status}`, `aiis_unhandled_exceptions_total{type}` | Tracked HTTP errors and unhandled exception counters |

LLM usage counters are process-local (in-memory): they reset on restart and are not
shared across multiple workers/replicas. Monthly budget enforcement (`LLM_MONTHLY_TOKEN_BUDGET`,
`LLM_MONTHLY_COST_BUDGET_USD`) uses the same process-local counters and rejects calls with
`LLM_BUDGET_EXCEEDED` once the current UTC month reaches the configured budget.

Platform adapter, notification, backup and error counters are also process-local (in-memory)
and reset on restart; they are not aggregated across multiple workers/replicas. Backup last
success/size falls back to the newest `runtime-*` file in the configured backup directory
when no in-process backup has been recorded yet.

When a DB query fails, `/metrics` still returns `200` and logs a warning; DB-derived
samples fall back to zero/default values while static metrics remain available.
