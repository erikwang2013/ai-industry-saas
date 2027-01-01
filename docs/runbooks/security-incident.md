# 安全事件（凭据泄露 / 越权 / 数据泄露 / 恶意流量）

## 检测

- 来源：安全告警、审计日志异常（`erik_runtime_audit_log`：`auth.login`、跨租户拒绝、`feature_switch.update`、人工重放、模拟登录 `impersonation`）、
  告警 `AiisUnhandledExceptions`、`AiisTrackedErrorRateHigh`、`AiisPlatformAdapterErrorRate`、`AiisAlertStorm`、登录失败锁定日志。
- 指标：`aiis_errors_total{type,status}`（`CSRF_FAILED`/`RATE_LIMITED`/`FEATURE_DISABLED` 等）、`aiis_unhandled_exceptions_total`、
  `aiis_platform_adapter_*`、`aiis_notification_*`。
- 诊断 API `database/features/channels/backups` 与 Console `/console/audit`、`/console/diagnostics`。

## 止血开关（先隔离，后取证）

- 立即吊销会话与阻断入口：重启服务并轮换 `SECRET_KEY`（使现有会话 Cookie 失效）；如启用了载荷加密，轮换 `API_ENCRYPTION_KEY`；
  轮换平台凭据引用的实际密钥（`DINGTALK_APP_SECRET_REF`、`FEISHU_APP_SECRET_REF`、`WECOM_SECRET_REF`、`SMTP_PASSWORD_REF`、`SMS_API_KEY_REF`、`LLM_API_KEY`）。
- 关闭受影响/高风险功能开关（运行时立即生效）：
  - `PUT /admin/api/v1/feature-switches/ai` `{"enabled": false, "reason": "security incident"}`
  - 按需关闭 `forms`、`dashboards`、`callbacks`、`imports`、`compliance`、`pack_lifecycle`、`wecom_template`、`notifications`。
  - 平台侧异常外呼/回调被利用时同时 `FEATURE_CALLBACKS_ENABLED=false` 与 `FEATURE_NOTIFICATIONS_ENABLED=false`。
- 需要全局停写/隔离时设置 `RATE_LIMIT_REQUESTS` 收紧或停服；暂停自动备份/调度（`CONTROL_PLANE_BACKUP_ENABLED=false`、`SCHEDULER_ENABLED=false`）避免污染证据或扩大影响。
- 撤销可疑的模拟登录授权/会话：检查并撤销 `erik_impersonation_grant`、`erik_console_session`（SQL 操作前先备份并记录操作人）。

## 诊断命令

```bash
# 审计日志查询（通过 Console /console/audit 或 API），关注 actor/action/object/ip/时间窗
curl -sS -b cookies.txt 'http://127.0.0.1:8000/admin/api/v1/audit-logs?limit=100' | python -m json.tool
# 特征开关当前状态（含运行时覆盖）
curl -sS -b cookies.txt http://127.0.0.1:8000/admin/api/v1/feature-switches | python -m json.tool
# 诊断与指标（确认异常类型/错误率，不暴露密钥）
curl -sS -b cookies.txt http://127.0.0.1:8000/admin/api/v1/ops/diagnostics | python -m json.tool
curl -sS http://127.0.0.1:8000/metrics | grep -E 'aiis_errors_total|aiis_unhandled_exceptions_total|aiis_platform_adapter_|aiis_slo_'
# 备份（取证前先保留现场副本）
python -m app.cli db backup --output /secure/incident-$(date +%Y%m%dT%H%M%S).db
```

- 核对 `erik_console_user` 角色（是否出现异常 `platform_admin`）、`erik_console_session` 未过期会话、
  `erik_platform_credential` / `erik_llm_config` 是否被篡改。
- 检查日志中的凭据泄露迹象（禁止打印明文密钥/连接串，工单中一律脱敏）。
- 保留证据：备份副本、审计导出、`/metrics` 快照、相关请求 ID 与日志时间段。

## 恢复

1. 完成取证与根因确认后轮换全部受影响凭据/密钥，清理异常账号、会话、开关覆盖与授权。
2. 校验数据完整性（对照事件前备份：先 `python -m app.cli db drill --dry-run`，必要时按 [backup-restore-failure.md](backup-restore-failure.md) 恢复到隔离目标比对后再决定是否回滚生产）。
3. 分阶段恢复功能开关与服务，加强监控（错误率、登录失败、跨租户拒绝、外呼异常），确认无二次异常。
4. 按适用法规/合同与内部流程完成通报与记录；复盘报告限制分发范围。

## 复盘要点

- 时间线精确到分钟（发现、隔离、取证、轮换、恢复），记录受影响租户/数据范围与合规义务。
- 行动项示例：最小权限复核、凭据轮换周期、审计告警覆盖、速率限制与 WAF 策略、应急演练与双人复核。

## v2.11.0 补充检查

- 平台回调缺少签名头或回调密钥时现在直接返回 401（不再回退无签名 placeholder 解析）；先核对 `DINGTALK_CALLBACK_SECRET` / `FEISHU_CALLBACK_SECRET` / `WECOM_CALLBACK_TOKEN` / `WECOM_ENCODING_AES_KEY` 是否配置，再查签名头与时间窗。
- MFA 关闭/重绑/恢复码必须同时提供当前密码与 MFA 验证码/恢复码；TOTP 步骤会被消费，重复使用返回 400/401；登录挑战、恢复码与 MFA 步骤更新为原子条件更新。
- 审计链写入使用 PostgreSQL advisory lock 并由 Alembic 0012 唯一索引 `uq_runtime_audit_tenant_chain_seq` 兜底；若校验发现重复序号，确认迁移已升级到 0012 并检查并发写入进程。
- 生产环境会拒绝 `REPLACE_ME` 占位符与 memory 适配器；`/metrics` 已从公网 ingress 屏蔽且不再输出 tenant_id 标签。

## v2.12.0 补充检查

- 审批/记录锁相关滥用：管理员可经 `DELETE /admin/api/v1/tenants/{id}/record-locks/{entity_key}/{record_id}?confirm=true` 解锁并留下审计；审批提交现在校验实体角色/记录范围，审批并发决策返回 409。
- 审计查看确认审批成功记录为 `result=ok`；硬删除/管理员删除拒绝路径现在也会写审计。
