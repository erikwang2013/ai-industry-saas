# 容灾与降级（DR / PITR）

目标（基线，可按租户等级调整）：

- **控制面 RPO ≤ 24h**（默认每日自动备份；开启 WAL 归档/异地拷贝后可降到分钟级）。
- **租户快照 RPO ≤ 24h**（`BACKUP_INTERVAL_SECONDS`，默认 86400）。
- **RTO ≤ 1h**（隔离演练通过后，按 `db drill` 报告的 `rto_estimate_seconds` 评估）。

## 检测

- 告警：`AiisBackupControlPlaneFailed`、`AiisBackupControlPlaneStale`、`AiisBackupSloBreach`、
  `AiisServiceDown`、`AiisHighHttpErrorRate`。
- `/metrics`：`aiis_backup_control_plane_total{result="failure"}`、
  `aiis_backup_control_plane_last_success_timestamp_seconds`、`aiis_slo_met{slo="backup_success"}`。
- 诊断：`GET /admin/api/v1/ops/diagnostics` 的 `backups.control_plane`（含 `offsite` 字段）、
  `backups.tenant_snapshots`；Console `/console/diagnostics`。
- 日志出现 `offsite backup:`、`control-plane backup:`、`backup_error`。

## 备份与异地（容灾第一层）

1. 控制面库自动备份（维护锁内执行，`CONTROL_PLANE_BACKUP_ENABLED=true`）：
   - SQLite：在线备份到 `CONTROL_PLANE_BACKUP_DIR/runtime-<ts>.db`；
   - PostgreSQL：`pg_dump` 到同目录 `runtime-<ts>.dump`（密码只走 `PGPASSWORD`）。
   - 保留 `CONTROL_PLANE_BACKUP_RETENTION_DAYS`（默认 30）天。
2. 异地拷贝钩子：`CONTROL_PLANE_BACKUP_OFFSITE_CMD`（可选）。每次控制面备份成功后执行该 shell 命令，
   环境变量提供 `AIIS_BACKUP_FILE`（刚生成的备份文件路径）与 `AIIS_BACKUP_BACKEND`（sqlite/postgresql）。
   非零退出记为该次备份的 offsite 失败（`control_plane_backup.offsite.status=failed`），不影响本地备份结果。
   ```bash
   # 示例：rclone 同步到对象存储/异地主机（密钥用环境变量或 rclone 配置注入）
   CONTROL_PLANE_BACKUP_OFFSITE_CMD='rclone copy "$AIIS_BACKUP_FILE" remote:aiis-backups/control-plane/'
   # 示例：scp 到异地跳板机
   CONTROL_PLANE_BACKUP_OFFSITE_CMD='scp -q "$AIIS_BACKUP_FILE" backup@dr-host:/srv/aiis/'
   ```
   建议异地保留策略与本地一致或更长，并开启服务端加密与对象锁（WORM）。
3. 租户快照（平台/适配器数据）由 `run_backup_cycle` 每日导出到 `SNAPSHOT_DIR`（带校验和），
   生产环境要求真实 `SNAPSHOT_ENCRYPTION_KEY`；把 `SNAPSHOT_DIR` 挂到快照存储或同样异地同步。
4. PostgreSQL 时间点恢复（PITR，可选）：
   - 主库开启 `wal_level=replica`、`archive_mode=on`、`archive_command` 归档 WAL 到异地；
   - 每日 `pg_basebackup` 基线 + WAL 归档，可恢复到任意分钟；
   - 恢复在隔离实例完成并验证后，再切换 `DATABASE_URL` 或提升备库。
   - 未开启 WAL 归档时，RPO 以最近一次 `runtime-<ts>.dump` 为准。

## 止血开关

- 按故障面关功能（环境变量或 Console `/console/switches` 运行时开关，立即生效）：
  `FEATURE_FORMS_ENABLED`、`FEATURE_CALLBACKS_ENABLED`、`FEATURE_NOTIFICATIONS_ENABLED`、
  `FEATURE_AI_ENABLED`、`FEATURE_IMPORTS_ENABLED`、`FEATURE_DASHBOARDS_ENABLED`；关闭后对应路由返回
  `503 FEATURE_DISABLED`（带 `Retry-After`），核心认证与管理面保持可用。
- 停调度：`SCHEDULER_ENABLED=false` 或运行时开关，避免恢复/切换期间重复执行任务；多副本部署用
  `SCHEDULER_ENABLED=true` 时依赖全局锁与队列租约，无需全停即可降级为单副本。
- 限流与熔断：`RATE_LIMIT_ENABLED` / 平台配额 `PLATFORM_QUOTA_OVERRIDES` 调低来源配额；
  适配器熔断器自动打开，健康检查与 `AiisPlatformAdapterCircuitOpen` 告警可见。
- 维护模式：`run_maintenance_cycle` 持有 `maintenance:global` 全局锁，备份/清理期间不会并发执行。
- 恢复阶段默认只读思路：关闭写入类功能开关 + 停调度，保留登录/诊断/健康检查用于验证。

## 诊断命令

```bash
# 1) 列出/校验控制面备份（含最近 offsite 结果见诊断 API）
python -m app.cli db backups --dir "${CONTROL_PLANE_BACKUP_DIR:-data/control-plane-backups}" --verify
# 2) 隔离全链路演练：备份→校验→恢复→完整性检查→RPO/RTO 报告（不触碰生产库）
python -m app.cli db drill --dry-run
python -m app.cli db drill --work-dir /tmp/aiis-drill --keep-workdir
python -m app.cli db drill --target-url 'postgresql://drill:***@db.internal/aiis_drill' --dry-run
# 3) 故障注入演练：DB 不可用 / 调度异常 / 通知通道故障
python -m app.cli drill fault --scenario db_unavailable
# 4) 租户快照校验与恢复演练（只读，签发一次性确认令牌）
python -m app.cli tenant list
python -m app.cli tenant backup <tenant_id>
python -m app.cli tenant verify-backup <snapshot_id>
python -m app.cli tenant restore-dry-run <tenant_id> <snapshot_id>
# 5) 健康与指标
curl -fsS https://<host>/healthz
# 默认 Ingress 对公网屏蔽 /metrics：在集群内通过 port-forward 查看
kubectl -n ai-industry-saas port-forward svc/ai-industry-saas 8000:8000
curl -fsS http://127.0.0.1:8000/metrics | grep -E 'aiis_(backup|slo)_'
```

## 恢复

1. 判定故障层级：控制面库损坏/不可用 → 按 [backup-restore-failure.md](backup-restore-failure.md) 恢复；
   平台/租户配置误删 → 用租户快照恢复（`tenant restore <tenant_id> <snapshot_id> --confirm-token <token>`，令牌先由 `tenant restore-dry-run` 签发）。
2. 关闭写入入口与调度（见上），记录时间线与当前版本/`alembic_version`。
3. 在隔离环境执行 `db drill` 验证备份可恢复、校验通过；保留 JSON 报告。
4. 恢复控制面库：
   - SQLite：`python -m app.cli db restore --input <backup.db> --target-url "sqlite:///data/runtime.db" --confirm-restore --allow-overwrite`
   - PostgreSQL：`python -m app.cli db restore --input <backup.dump> --target-url 'postgresql://...' --confirm-restore --allow-overwrite`
   - 或按 PITR 在隔离实例回放到目标时间点后切换 `DATABASE_URL`。
5. 启动服务并执行 `alembic upgrade head`（Compose migrate 服务 / Helm migrate-job），观察 `/healthz` 返回 200、
   诊断 `database.status=ok`、关键表与租户抽样；核对 `erik_record_lock`、审计哈希链（`python -m app.cli audit verify-chain`）。
6. 逐项重新开启功能开关与调度，观察错误率、SLO 与备份指标恢复。
7. 若异地备份也受影响，按最近可用备份重建并评估数据缺口，对外披露。

## 复盘要点

- 记录实际 RPO（最近可用备份/回放点与故障时刻差值）、RTO（开始恢复到业务可用）、丢失数据范围。
- 核对 offsite 钩子是否成功执行、异地副本是否可下载可解密、密钥是否可用。
- 行动项示例：缩短备份间隔、开启 PostgreSQL WAL 归档、修正异地权限、`db drill`/`drill fault` 演练排期、
  按租户等级设定 RPO/RTO 目标。
