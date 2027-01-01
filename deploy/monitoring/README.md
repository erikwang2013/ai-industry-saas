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
| `aiis_http_requests_total`, `aiis_http_errors_total`, `aiis_http_server_errors_total` | HTTP request counters and 4xx+/5xx+ error counters |
| `aiis_http_request_duration_seconds_sum`, `aiis_http_request_duration_seconds_count` | HTTP duration sum/count (average latency) |
| `aiis_build_info{version,core_version}` | Application and core version info |
| `aiis_process_start_time_seconds` | Process start time (unix seconds) |
| `aiis_feature_enabled{feature}` | Business feature switch state (`1` enabled, `0` disabled) |
| `aiis_scheduler_running`, `aiis_scheduler_loops_total` | Scheduler loop state and executed cycles |
| `aiis_scheduler_last_run_timestamp_seconds`, `aiis_scheduler_last_finish_timestamp_seconds` | Scheduler last cycle start/finish (unix seconds, `0` when absent) |
| `aiis_db_ok` | `1` when DB-derived metric queries succeeded, `0` on partial query failure |
| `aiis_job_run_state_total{status}` | `JobRunState` rows grouped by status |
| `aiis_job_run_state_recent_failed` | Failed `JobRunState` rows whose last attempt was within 24 hours |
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
| `aiis_llm_tenant_monthly_tokens{month}`, `aiis_llm_tenant_monthly_cost_usd{month}` | Persistent monthly LLM usage aggregated by month (no tenant labels; cardinality bounded) |
| `aiis_platform_adapter_requests_total{platform,status}` | Outbound platform adapter calls by status (`ok` / `error` / `rate_limited` / `circuit_open`) |
| `aiis_platform_adapter_request_duration_seconds_sum{platform,status}`, `aiis_platform_adapter_request_duration_seconds_count{platform,status}` | Platform adapter duration sum/count |
| `aiis_platform_adapter_errors_total{platform}`, `aiis_platform_adapter_rate_limited_total{platform}` | Platform adapter errors and rate-limit responses |
| `aiis_platform_adapter_circuit_opened_total{platform}`, `aiis_platform_adapter_circuit_rejected_total{platform}`, `aiis_platform_adapter_circuit_state{platform}` | Circuit breaker open transitions, rejected calls and current state (`0` closed, `1` half_open, `2` open) |
| `aiis_notification_sent_total{channel,result}`, `aiis_notification_replays_total{channel}` | Notification outbox dispatch outcomes and replay attempts |
| `aiis_notification_outbox_inflight{channel}`, `aiis_notification_outbox_failed{channel}` | Notification outbox in-flight and failed/dead backlog gauges |
| `aiis_backup_control_plane_total{result}`, `aiis_backup_control_plane_last_success_timestamp_seconds`, `aiis_backup_control_plane_last_duration_seconds`, `aiis_backup_control_plane_last_size_bytes` | Control-plane backup successes/failures and last successful run details |
| `aiis_scheduler_queue_tasks{status}`, `aiis_scheduler_queue_dead`, `aiis_scheduler_queue_alert`, `aiis_scheduler_queue_oldest_pending_age_seconds` | `SchedulerTask` queue counts by status, dead/alert gauges and oldest pending age |
| `aiis_errors_total{type,status}`, `aiis_unhandled_exceptions_total{type}` | Tracked HTTP errors and unhandled exception counters |
| `aiis_slo_error_budget_enabled`, `aiis_slo_window_seconds` | SLO error-budget switch and evaluation window |
| `aiis_slo_target{slo}`, `aiis_slo_current{slo}`, `aiis_slo_met{slo}`, `aiis_slo_data_available{slo}` | SLO target, current SLI ratio, met flag (`1`/`0`) and data availability (`1`/`0`) |
| `aiis_slo_error_budget_remaining_ratio{slo}`, `aiis_slo_burn_rate{slo}` | Remaining error budget ratio and burn-rate approximation per SLO |
| `aiis_alert_emitted_total{alert,severity}`, `aiis_alert_deduped_total{alert}` | Alert events emitted and repeats suppressed by the dedupe window |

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

## SLO / Error Budget Metrics and Settings

SLO evaluation (`app/slo.py`) is exposed at `GET /admin/api/v1/ops/slo` (platform admin),
on `GET /metrics` as `aiis_slo_*` gauges, and via `python -m app.cli slo report`.
Defaults: HTTP availability `0.99`, latency ratio `0.95` (average latency vs
`1000ms` target approximation), scheduler success `0.99`, scheduler dead-letter
limit `0.01`, notification delivery `0.95`, backup success `0.99`, window 30 days.
Burn-rate states: `critical` (>= 14.4x), `warning` (>= 6x), `elevated` (> 1x), `ok`.

| Environment variable | Default | Meaning |
| --- | --- | --- |
| `SLO_ERROR_BUDGET_ENABLED` | `true` | Enable error budget remaining/burn-rate calculation |
| `SLO_WINDOW_SECONDS` | `2592000` | Scheduler SLI evaluation window (seconds) |
| `SLO_HTTP_AVAILABILITY_TARGET` | `0.99` | HTTP availability target |
| `SLO_LATENCY_TARGET_MS` | `1000` | Average HTTP latency threshold (ms) for the latency ratio approximation |
| `SLO_LATENCY_RATIO_TARGET` | `0.95` | Target latency success ratio (1.0 when avg <= threshold, else threshold/avg) |
| `SLO_SCHEDULER_SUCCESS_TARGET` | `0.99` | Terminal `SchedulerTask` success ratio target |
| `SLO_SCHEDULER_DEAD_LETTER_TARGET` | `0.01` | Maximum dead-letter ratio (target = `1 - limit`) |
| `SLO_NOTIFICATION_DELIVERY_TARGET` | `0.95` | Notification delivery success ratio target |
| `SLO_BACKUP_SUCCESS_TARGET` | `0.99` | Control-plane backup success ratio target |
| `ALERT_DEDUPE_WINDOW_SECONDS` | `300` | Dedupe window for alert events recorded by `slo report` |

Limitations: HTTP SLIs and latency are process-local cumulative counters with an
average-latency approximation (no histogram/P95); notification and backup SLIs use
process-local counters; scheduler SLIs come from runtime DB terminal task rows.
`python -m app.cli slo report` records breaching SLO alerts through the dedupe
window and increments `aiis_alert_emitted_total` / `aiis_alert_deduped_total`;
schedule it (for example every minute with a short `SLO_WINDOW_SECONDS` view) to
keep dedupe counters current. Read-only API and `/metrics` scrapes never mutate them.

## Alert Grouping, Silence Windows, Dedupe and Escalation

- **Grouping**: route alerts by `alertname` plus `slo` / `platform` / `channel`
  labels in Alertmanager, e.g. `group_by: ["alertname", "slo", "platform", "channel"]`
  with `group_wait: 30s`, `group_interval: 5m`, `repeat_interval: 4h`.
- **Silence windows**: use Alertmanager silences (`amtool silence add`) during
  planned maintenance; pair with feature switches (`FEATURE_*_ENABLED`) for
  business-level stop-the-bleeding. `ALERT_DEDUPE_WINDOW_SECONDS` dedupes repeated
  SLO alert recording in-process; it does not replace Alertmanager silences.
- **Inhibition** (suggested Alertmanager config): `AiisServiceDown` or
  `AiisTargetDown` inhibits all other `aiis-*` alerts; `AiisSloFastBurn` /
  `AiisSloErrorBudgetExhausted` inhibit the matching `AiisSloSlowBurn`; critical
  adapter circuit-open alerts inhibit rate-limit warnings for the same platform.
- **Dedupe counters**: `aiis_alert_emitted_total{alert,severity}` and
  `aiis_alert_deduped_total{alert}`; `AiisAlertStorm` fires when dedupe suppresses
  a burst, indicating grouping/silence tuning is needed.
- **Escalation foundation**: `critical` -> page on-call and open the matching
  runbook in `docs/runbooks/`; `warning` -> ticket/async review; `info` -> daily
  digest. Runbook index: `docs/runbooks/README.md`. Alerts carry `slo` / `platform`
  labels so responders can jump to `GET /admin/api/v1/ops/slo` and the diagnostics
  page (`/console/diagnostics`).

## Security note (v2.11.0)

`/metrics` is an internal scrape endpoint. The Helm/K8s ingress blocks `/metrics` from public traffic via nginx `server-snippet`; scrape it from the cluster (Service/Pod) or port-forward. LLM persistent monthly metrics are aggregated by month only and no longer carry `tenant_id` labels. Full Kubernetes NetworkPolicy/scrape guidance lives in `deploy/k8s/README.md` and `deploy/helm/ai-industry-saas/README.md`.

## v2.12.0 监控变更说明

- 修复 SLO 错误预算/快速/慢速燃烧告警标签匹配、LLM token/成本预算告警向量匹配、`AiisBackupControlPlaneStale` 无成功备份时永不触发的问题。
- 新增 `aiis_db_ok`（部分 DB 查询失败为 0）、`aiis_job_run_state_recent_failed`（近 24h 失败任务数）与 `aiis_http_server_errors_total`（仅 5xx，蓝绿门禁优先使用）。
- `AiisDatabaseUnavailable` 同时检查 `aiis_db_ok == 0`；`AiisJobRunFailed` 改为近 24h 失败任务指标；蓝绿发布非 dry-run 强制 `--service-url`，观察阶段使用 Service URL。
