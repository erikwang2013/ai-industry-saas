# 平台限流与熔断（适配器异常）

## 检测

- 告警：`AiisPlatformAdapterRateLimited`、`AiisPlatformAdapterCircuitOpen`（critical）、
  `AiisPlatformAdapterCircuitRejected`、`AiisPlatformAdapterErrorRate`。
- `/metrics`：`aiis_platform_adapter_circuit_state{platform}`（0=closed，1=half_open，2=open）、
  `aiis_platform_adapter_rate_limited_total`、`aiis_platform_adapter_circuit_rejected_total`、
  `aiis_platform_adapter_errors_total`、`aiis_platform_adapter_requests_total`。
- 日志/错误封包：`PLATFORM_RATE_LIMITED`（HTTP 429 + `Retry-After`）、`PLATFORM_CIRCUIT_OPEN`（HTTP 503）、
  `PLATFORM_OPERATION_FAILED`。诊断 API `channels`/`features` 辅助确认渠道健康。

## 止血开关

- 降低外呼压力：调低 `PLATFORM_RATE_LIMIT_RPS` / `PLATFORM_RATE_LIMIT_BURST`、`PLATFORM_TENANT_RATE_LIMIT_RPS`、`PLATFORM_GLOBAL_QUOTA_PER_MINUTE`（或通过 `PLATFORM_QUOTA_OVERRIDES` 针对平台/租户限流），重启/重载生效。
- 熔断恢复窗口：`PLATFORM_CIRCUIT_BREAKER_THRESHOLD`（默认 5）、`PLATFORM_CIRCUIT_BREAKER_RECOVERY_SECONDS`（默认 30s）；确认平台侧已恢复后可等待半开探测自动闭合，不要盲目把阈值调至 0（关闭保护）。
- 需要停止某平台回调/外呼扩散：`PUT /admin/api/v1/feature-switches/callbacks` `{"enabled": false, "reason": "platform circuit open"}`；涉及通知外发用 `FEATURE_NOTIFICATIONS_ENABLED=false`（或开关 `notifications`）。
- 关停对应业务：`FEATURE_FORMS_ENABLED`（表单/附件/日历）、`FEATURE_AI_ENABLED`（LLM 费用/故障）等按 `app/feature_switches.py` 选择。

## 诊断命令

```bash
curl -sS http://127.0.0.1:8000/metrics | grep -E 'platform_adapter_(requests_total|errors_total|rate_limited_total|circuit_(state|opened_total|rejected_total))'
# 平台健康与限流配置核对（只读，不打印密钥）
env | grep -E '^(PLATFORM_|DINGTALK_|FEISHU_|WECOM_)' | sed -E 's/(SECRET|KEY|TOKEN)=.*/\1=***/'
# 复核应用日志中的 PLATFORM_* 错误类型与平台名（脱敏后贴入事件记录）
```

- 检查平台开放平台状态页/公告与凭据引用（`DINGTALK_APP_KEY_REF` 等指向的 secret 是否过期/轮换）。
- 核对是否单租户突发流量触发租户桶/平台全局桶；查询 `erik_runtime_audit_log` 是否有批量操作。

## 恢复

1. 平台侧恢复或调整限流参数后，观察 `circuit_state` 从 `2` → `1` → `0`，`circuit_rejected_total` 不再增长。
2. 渐进放开业务开关与配额，优先恢复低风险只读路径；观察错误率与延迟。
3. 对失败的业务操作按审计/操作记录补跑或通知租户重试；确认无重复副作用（幂等键）。

## 复盘要点

- 记录触发平台、限流/熔断时间线、受影响租户与失败调用量、参数变更前后值。
- 行动项示例：平台级配额、退避参数、熔断阈值压测、告警阈值与 runbook 更新。
