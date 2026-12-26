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

LLM usage counters are process-local (in-memory): they reset on restart and are not
shared across multiple workers/replicas. Monthly budget enforcement (`LLM_MONTHLY_TOKEN_BUDGET`,
`LLM_MONTHLY_COST_BUDGET_USD`) uses the same process-local counters and rejects calls with
`LLM_BUDGET_EXCEEDED` once the current UTC month reaches the configured budget.

When a DB query fails, `/metrics` still returns `200` and logs a warning; DB-derived
samples fall back to zero/default values while static metrics remain available.
