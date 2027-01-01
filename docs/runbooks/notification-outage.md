# 通知大面积失败（邮件/短信/企微等渠道）

## 检测

- 告警：`AiisNotificationFailureRate`（失败率 >20%）、`AiisNotificationFailedBacklog`（失败/死信积压）、
  `AiisNotificationSloBreach`。
- `/metrics`：`aiis_notification_sent_total{channel,result="failure"}` 增长、
  `aiis_notification_outbox_failed{channel}` 增长、`aiis_notification_outbox_inflight{channel}` 堆积，
  `aiis_slo_met{slo="notification_delivery"} 0`。
- 诊断 API `channels`（租户渠道健康 `healthy/unhealthy/errors`）与 Console `/console/channels`；
  审计日志 `notification.replay` 可查人工重放记录。

## 止血开关

- 立即暂停外发，保留入队记录待恢复后补发：
  - 运行时：`PUT /admin/api/v1/feature-switches/notifications` `{"enabled": false, "reason": "notification outage"}`；
  - 或 `FEATURE_NOTIFICATIONS_ENABLED=false`（`dispatch_due` 返回 `disabled=true`，已入队保持 pending）。
- 若仅单渠道故障（如 SMTP 不可用），优先关闭/修正对应渠道配置（`SMTP_HOST`/`SMTP_*`、`SMS_API_URL`/`SMS_API_KEY_REF`/`SMS_SENDER`），避免误重放。
- 若为第三方限流导致，配合 [platform-rate-limit-circuit.md](platform-rate-limit-circuit.md) 降低发送速率。

## 诊断命令

```bash
curl -sS http://127.0.0.1:8000/metrics | grep -E 'aiis_notification_|aiis_slo_(current|met|burn_rate).*notification'
curl -sS http://127.0.0.1:8000/healthz | python -m json.tool | grep -A3 notifications
# 平台管理员：租户渠道健康与失败 outbox（替换 <tenant_id> 与 Cookie/会话）
curl -sS -b cookies.txt http://127.0.0.1:8000/admin/api/v1/tenants/<tenant_id>/notification-channels/health
curl -sS -b cookies.txt 'http://127.0.0.1:8000/admin/api/v1/tenants/<tenant_id>/notification-outbox?status=failed&limit=50'
# 命令行检查渠道相关开关与 secret 引用（不打印密钥值）
env | grep -E '^(SMTP_|SMS_|FEATURE_NOTIFICATIONS_)' | sed -E 's/(PASSWORD|KEY|SECRET)=.*/\1=***/'
```

- 检查 SMTP/短信网关连通性、凭据有效期、发件人白名单、模板审批状态（企微模板开关 `FEATURE_WECOM_TEMPLATE_ENABLED`）。
- 查看通知 outbox 失败原因字段与最近重放次数（`aiis_notification_replays_total`）。

## 恢复

1. 修复渠道配置/网关/凭据后，先开启 `notifications` 开关。
2. 小批量重放验证：`POST /admin/api/v1/tenants/<tenant_id>/notification-outbox/<record_id>/replay`，
   确认成功后再批量重放：
   `POST /admin/api/v1/tenants/<tenant_id>/notification-outbox/replay-failed` `{"limit": 50}`（或按 `record_ids` 指定）。
3. 观察 `aiis_notification_sent_total{result="success"}` 增长、`aiis_notification_outbox_failed` 归零，
   SLO 回到目标；重放会写入审计 `notification.replay`。
4. 对超过业务时效的通知评估是否需要业务侧补发/告知租户，避免重复触达。

## 复盘要点

- 统计失败渠道、时间窗、失败原因分布、积压与重放结果、SLO 错误预算消耗。
- 行动项示例：渠道健康探测、失败率分级告警阈值、重放限速与幂等、凭据轮换演练。

## v2.11.0 补充检查

- 通知 outbox 发送前按版本原子占用为 `sending`，并发 worker 遇到冲突会跳过；`sending` 超过 5 分钟会在下一轮按 `pending` 回收，可据此判断是否有 worker 中途崩溃。
- 每轮 outbox 扫描上限为 100 页（每页 100 条），积压超限时下一轮会继续处理；先恢复通道健康，必要时在 Console 重放失败记录。

## v2.12.0 补充检查

- 通知 outbox 写入使用持久化幂等占用（`erik_idempotency_record`）防止多 worker 并发重复入队；检查 `aiis_backup_control_plane_total` 之外无需额外配置，若出现 `in_progress` 重复跳过属正常去重。
- 通知渠道真实通道受 NetworkPolicy 出站限制，Helm/K8s 默认已放行 SMTP 587/465；私有 SMTP 中继需配置 `networkPolicy.extraEgress`。
