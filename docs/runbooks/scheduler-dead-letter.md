# 调度死信堆积（SchedulerTask dead/failed/pending 延迟）

## 检测

- 告警：`AiisSchedulerQueueDead`、`AiisSchedulerQueueAlert`、`AiisSchedulerQueuePendingAgeHigh`（>15min）、
  `AiisSchedulerQueueLagCritical`（>1h，critical）、`AiisSchedulerStopped`、`AiisSchedulerStale`、
  `AiisSchedulerLoopStalled`、`AiisJobRunFailed`、`AiisJobAlertActive`、`AiisSchedulerSloBreach`。
- `/metrics`：`aiis_scheduler_queue_tasks{status}`、`aiis_scheduler_queue_dead`、`aiis_scheduler_queue_alert`、
  `aiis_scheduler_queue_oldest_pending_age_seconds`、`aiis_scheduler_running/loops_total/last_run_timestamp_seconds`、
  `aiis_job_run_state_total{status="failed"}`、`aiis_job_alert_total`。
- `/healthz` 的 `scheduler.running/last_error/last_run_at/interval_seconds`；诊断 API `scheduler.queue/jobs`。
- 调度日志与 `SchedulerTask.last_error`（单租户异常隔离，不会阻塞其他租户）。

## 止血开关

- 先判断调度循环是否存活：`/healthz` `scheduler.running=false` 时检查 `SCHEDULER_ENABLED` 与进程；
  循环卡死/多实例锁冲突时暂停新增调度压力（`SCHEDULER_ENABLED=false`），避免死信继续增长。
- 单租户故障扩散：对该租户关闭相关业务开关（如 `FEATURE_NOTIFICATIONS_ENABLED=false`、`FEATURE_CALLBACKS_ENABLED=false`）或修复该租户平台凭据；调度本身按租户隔离失败。
- 调整重试/并发前先确认原因：`SCHEDULER_TENANT_CONCURRENCY`、`SCHEDULER_MAX_ATTEMPTS`、`SCHEDULER_RETRY_BASE_SECONDS`、
  `SCHEDULER_TASK_TIMEOUT_SECONDS`、`SCHEDULER_TASK_LEASE_TTL_SECONDS`（默认 300s，过期锁可被回收）。

## 诊断命令

```bash
python -m app.cli scheduler status
python -m app.cli scheduler tasks --status dead --limit 50
python -m app.cli scheduler tasks --status pending --limit 50
python -m app.cli scheduler tasks --alert-flag true --limit 50
# 立即手动跑一轮（观察单租户错误）
python -m app.cli scheduler run
# 手工重跑指定 failed/dead 任务（写审计 scheduler_task.retry；确认任务幂等后再执行）
python -m app.cli scheduler retry <task_id>
curl -sS http://127.0.0.1:8000/metrics | grep -E 'aiis_scheduler_|aiis_job_'
```

- 检查 `erik_job_run_state` 中 `scheduler:global` 全局锁是否长期占用/过期（`scheduler status` 输出
  `lock_owner/lock_expires_at/error/payload_summary`）。
- 常见根因：平台适配器熔断/限流、通知渠道故障、租户凭据失效、任务超时/异常、外部依赖慢、死信重试耗尽、全局锁竞争。
- 演练回归：`python -m app.cli drill fault --scenario scheduler_error`。

## 恢复

1. 修复根因（平台/渠道/租户配置/代码异常）并确认 `/healthz` `scheduler.last_error` 清空、`loops` 增长。
2. 观察 pending 年龄下降、`aiis_scheduler_queue_dead` 不再增长；优先处理 `alert_flag=true` 与 dead 任务。
3. 使用 `python -m app.cli scheduler retry <task_id>` 手工重跑（CLI 写审计 `scheduler_task.retry`）；批量恢复按租户/任务类型分批，确认幂等去重（`dedupe_key`）。
4. 如死信已无业务价值，通过审计确认后按保留期策略清理（`python -m app.cli retention run` 会清理终态任务，先确认保留期配置 `JOB_RUN_RETENTION_DAYS`）。
5. 恢复后核对 `scheduler_success`/`scheduler_dead_letter` SLO 与错误预算燃烧率。

## 复盘要点

- 统计死信/失败任务类型分布、最早等待时间、根因租户/平台、实际恢复耗时。
- 行动项示例：任务超时/重试参数、死信告警阈值、幂等与补偿机制、定时运行 `drill fault --scenario scheduler_error`。
