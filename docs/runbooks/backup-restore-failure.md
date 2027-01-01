# 备份/恢复失败

## 检测

- 告警：`AiisBackupControlPlaneFailed`（1h 内有失败）、`AiisBackupControlPlaneStale`（>24h 无成功）、
  `AiisBackupSloBreach`（`backup_success` 低于目标）、`AiisBackupControlPlaneSlow`（单次耗时 >300s）。
- `/metrics`：`aiis_backup_control_plane_total{result="failure"}` 增长，
  `aiis_backup_control_plane_last_success_timestamp_seconds` 陈旧，`aiis_slo_met{slo="backup_success"} 0`。
- 诊断 API `backups.control_plane.error` / `backups.tenant_snapshots.error`，Console `/console/diagnostics`。
- 日志出现 `backup_error` / `control_plane_backup.error` / `pg_dump`/`pg_restore` 错误。

## 止血开关

- 备份失败不阻塞业务；先避免失败循环放大 IO/告警：必要时临时 `CONTROL_PLANE_BACKUP_ENABLED=false`（或 `BACKUP_ENABLED=false`）并记录原因，修复后立即恢复。
- 恢复前如涉及生产目标：先关闭写入入口（`FEATURE_FORMS_ENABLED=false`、`FEATURE_CALLBACKS_ENABLED=false`、`FEATURE_NOTIFICATIONS_ENABLED=false`）并暂停调度 `SCHEDULER_ENABLED=false`（或运行时开关），避免恢复期间写入丢失。
- 任何恢复操作必须 `--confirm-restore`，且先恢复到隔离目标验证，不直接覆盖生产库。

## 诊断命令

```bash
# 1) 列出并校验备份目录（SQLite integrity_check / pg_restore --list）
python -m app.cli db backups --dir "${CONTROL_PLANE_BACKUP_DIR:-data/control-plane-backups}" --verify
# 2) 单文件校验
python -m app.cli db verify --input data/control-plane-backups/runtime-<ts>.db
# 3) 隔离环境全链路演练（备份→校验→恢复→完整性/关键表→JSON 报告，含 RPO/RTO 估计）
python -m app.cli db drill --dry-run
python -m app.cli db drill --work-dir /tmp/aiis-drill --keep-workdir
# PostgreSQL：使用独立临时库 URL（报告中密码脱敏）
python -m app.cli db drill --target-url 'postgresql://drill:***@db.internal/aiis_drill' --dry-run
# 4) 手工备份到新路径
python -m app.cli db backup --output /var/backups/aiis/runtime-manual.db
```

- 常见原因：磁盘满/权限不足（`df -h`、目录属主）、`pg_dump`/`pg_restore` 未安装（`command -v pg_dump pg_restore`）、SQLite 锁/损坏、备份格式与目标后端不匹配、目标非空（需人工确认后 `--allow-overwrite` 或换目标）、PostgreSQL 缺 `--target-url`。
- 报告 `steps[].error` 与 `preflight.checks` 给出失败步骤；`rpo_estimate_seconds`/`rto_estimate_seconds` 为估算值。

## 恢复

1. 修复根因（扩容/清理磁盘、安装客户端工具、修正 `CONTROL_PLANE_BACKUP_DIR` 权限）。
2. 在隔离环境执行 `python -m app.cli db drill` 验证可通过；保留报告 JSON 归档。
3. 生产恢复（仅当确认数据损坏）：
   - SQLite：`python -m app.cli db restore --input <backup.db> --target-url "sqlite:///data/runtime.db" --confirm-restore --allow-overwrite`
   - PostgreSQL：`python -m app.cli db restore --input <backup.dump> --target-url 'postgresql://...' --confirm-restore --allow-overwrite`
   - 恢复前确保源备份已 `db verify` 通过，恢复后检查 `/healthz`、诊断 `database.status=ok`、关键表与租户抽样。
4. 重新开启自动备份与调度，观察下一条 `aiis_backup_control_plane_total{result="success"}` 与 `AiisBackupControlPlaneStale` 消除。

## 复盘要点

- 记录失败步骤、最近可用备份时间、实际 RPO/RTO（来自演练报告与恢复日志）。
- 行动项示例：配置 `CONTROL_PLANE_BACKUP_OFFSITE_CMD` 做异地拷贝并验证 `control_plane_backup.offsite`、磁盘告警、定期 `db drill` 与 `drill fault` 演练排期；容灾/PITR/降级见 [disaster-recovery.md](disaster-recovery.md)。

## v2.11.0 补充检查

- 生产镜像已安装 PostgreSQL 16 客户端（`pg_dump`/`pg_restore`），PostgreSQL 密码只通过 `PGPASSWORD` 环境变量传递，不出现在命令行参数。
- 备份导出若某表失败会写入 `TABLE_EXPORT_FAILED`，`verify_backup` 返回 `ok=false` 并阻止恢复；修复平台/适配器问题后重新导出，不要绕过校验直接恢复。
- 恢复确认令牌改为条件 UPDATE 原子占用，重复提交只允许一个请求成功；失败后需重新 dry-run 获取新令牌。
- 生产启动默认 `DB_AUTO_INIT=false`，部署/升级前确认 Compose migrate 服务或 Helm/K8s `migrate-job` 已执行 `alembic upgrade head`（含 0012）。

## v2.12.0 补充检查

- 异地备份钩子失败会写入 `aiis_backup_control_plane_total{result="failure"}` 并记录 `backup.offsite` 审计，诊断 API `backups.control_plane.offsite` 可查看最近状态；`CONTROL_PLANE_BACKUP_OFFSITE_CMD` 已接入 Compose `.env` 与 Helm/K8s ConfigMap。
- 清理过期快照/归档改为先删除记录提交再删文件；PostgreSQL 恢复命令已补 `--allow-overwrite`。
