# SLO 错误预算耗尽 / 燃烧率告警

## 检测

- 告警：`AiisSloErrorBudgetExhausted`（critical）、`AiisSloFastBurn`（critical，燃烧率 >=14.4x）、
  `AiisSloSlowBurn`（warning，>=6x）、`AiisHttpSlowRequests`、`AiisSchedulerSloBreach`、
  `AiisBackupSloBreach`、`AiisNotificationSloBreach`、`AiisAlertStorm`（去重抑制告警风暴）。
- 指标：`aiis_slo_current{slo}`、`aiis_slo_target{slo}`、`aiis_slo_met{slo}`、
  `aiis_slo_error_budget_remaining_ratio{slo}`、`aiis_slo_burn_rate{slo}`、`aiis_slo_data_available{slo}`。
- 管理 API `GET /admin/api/v1/ops/slo`（platform_admin，只读）；CLI `python -m app.cli slo report`。
- 默认 SLO：`http_availability=0.99`、`http_latency`（平均延迟 vs `SLO_LATENCY_TARGET_MS` 的近似比例，目标 `0.95`）、
  `scheduler_success=0.99`、`scheduler_dead_letter`（死信率 <= `SLO_SCHEDULER_DEAD_LETTER_TARGET`，默认 0.01）、
  `notification_delivery=0.95`、`backup_success=0.99`；窗口 `SLO_WINDOW_SECONDS`（默认 30 天）。

## 止血开关

- 预算耗尽即进入**变更冻结**：暂停非紧急发布/迁移/高风险开关调整，优先稳定服务。
- 依据越界 SLO 定位并止血：
  - `http_latency`/`http_availability`：限流（`RATE_LIMIT_*`）、关闭高耗功能（`FEATURE_AI_ENABLED=false`、`FEATURE_DASHBOARDS_ENABLED=false`）、回滚最近发布。
  - `scheduler_success`/`scheduler_dead_letter`：见 [scheduler-dead-letter.md](scheduler-dead-letter.md)。
  - `notification_delivery`：见 [notification-outage.md](notification-outage.md)，必要时 `notifications` 开关暂停外发。
  - `backup_success`：见 [backup-restore-failure.md](backup-restore-failure.md)。
- 临时放宽 SLO 目标（`SLO_*_TARGET`）仅用于确认告警口径问题，必须记录原因并在复盘后恢复，禁止用其掩盖故障。
- 关闭错误预算计算（`SLO_ERROR_BUDGET_ENABLED=false`）仅限指标不可信时短期使用。

## 诊断命令

```bash
curl -sS http://127.0.0.1:8000/metrics | grep -E '^aiis_slo_'
# 平台管理员查看结构化 SLO 报告（含每项 current/target/burn_rate/burn_rate_state/detail）
curl -sS -b cookies.txt http://127.0.0.1:8000/admin/api/v1/ops/slo | python -m json.tool
# CLI 报告（cron 可用）：同时按 ALERT_DEDUPE_WINDOW_SECONDS 记录去重告警计数，越界时退出码 1
python -m app.cli slo report
# 相关诊断
curl -sS http://127.0.0.1:8000/healthz
curl -sS -b cookies.txt http://127.0.0.1:8000/admin/api/v1/ops/diagnostics
```

- 判断数据是否可用：`aiis_slo_data_available{slo}=0` 表示该 SLO 无数据（如无请求/无终态任务/进程重启后进程内计数清零），
  不是越界；诊断 API `/ops/slo` 的 `sections` 与 `errors` 可区分降级与真实越界。
- 检查燃烧率状态：`critical >=14.4x`、`warning >=6x`、`elevated >1x`；核对 `burn_rate_state`。
- 去重计数：`aiis_alert_emitted_total{alert,severity}`、`aiis_alert_deduped_total{alert}`（仅 `slo report` 写入；
  `/metrics` 与 API 只读不写入）。

## 恢复

1. 止血后观察越界项 `aiis_slo_current` 回到 `aiis_slo_target` 以上、`error_budget_remaining_ratio` 回升、
   `burn_rate_state` 回到 `ok`；`AiisSloErrorBudgetExhausted`/`FastBurn`/`SlowBurn` 告警消除。
2. 预算恢复前保持发布冻结，完成事故复盘与行动项排期后再解冻。
3. 如为多 worker/重启导致进程内指标不具代表性：以 `scheduler_*`（DB 口径）与诊断为准，并结合外部 Prometheus 历史数据评估。

## 复盘要点

- 记录越界 SLO、燃烧率峰值、错误预算剩余比例、受影响请求/任务/通知/备份数量与持续时间。
- 行动项示例：补充对应子场景 Runbook、调整 SLO 目标/窗口、补充针对该 SLI 的演练与测试。
