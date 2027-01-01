# 事故处置 Runbook 索引

适用于 `ai-industry-saas` 控制面。所有命令在项目根目录执行；管理 API 需平台管理员登录态
（`/admin/api/v1/auth/login` 或 Console `/console/login`）。入口原则：先止血、再定位、后恢复，
每次操作留存请求 ID / 审计 / `/metrics` 快照，事后填写本文末尾模板。

通用观测入口：

- `GET /healthz`（db/scheduler/features 概览，DB 异常返回 503 degraded）
- `GET /metrics`（Prometheus 文本指标，DB 异常仍返回 200）
- `GET /admin/api/v1/ops/diagnostics`（分节诊断：database/versions/scheduler/features/channels/backups）
- `GET /admin/api/v1/ops/slo`（SLO/SLI、错误预算与燃烧率）
- `python -m app.cli slo report`（SLO 报告，并记录去重后的越界告警计数）

| 场景 | Runbook |
| --- | --- |
| 数据库不可用 | [database-unavailable.md](database-unavailable.md) |
| 备份/恢复失败 | [backup-restore-failure.md](backup-restore-failure.md) |
| 容灾与降级（异地备份/PITR/降级开关） | [disaster-recovery.md](disaster-recovery.md) |
| 平台限流与熔断 | [platform-rate-limit-circuit.md](platform-rate-limit-circuit.md) |
| 通知大面积失败 | [notification-outage.md](notification-outage.md) |
| 调度死信堆积 | [scheduler-dead-letter.md](scheduler-dead-letter.md) |
| SLO 错误预算耗尽 | [slo-error-budget-exhausted.md](slo-error-budget-exhausted.md) |
| 安全事件 | [security-incident.md](security-incident.md) |

## Postmortem 模板（各 Runbook 通用）

```markdown
# 事故复盘 <标题>
- 日期/时段（UTC+8）： | 值班人： | 影响租户/功能：
- 严重级别（SEV1/2/3）： | 发现方式（告警名/人工）：
- 时间线：检测 → 止血 → 定位 → 恢复 → 验证（精确到分钟，附请求 ID/指标截图）
- 用户影响：失败请求/通知/任务量，SLO 错误预算消耗与燃烧率
- 根因：直接原因 / 触发条件 / 深层原因（配置、代码、容量、流程）
- 止血与恢复动作：开关、命令、回滚版本
- 做得好 / 待改进：
- 行动项：负责人 + 截止日期 + 验证方式（含新增告警/演练/测试）
```
