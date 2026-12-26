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

When a DB query fails, `/metrics` still returns `200` and logs a warning; DB-derived
samples fall back to zero/default values while static metrics remain available.
