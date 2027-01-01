# 数据库不可用（DB 连接/查询失败）

## 检测

- 告警：`AiisDatabaseUnavailable`（`aiis_up == 1` 且 `aiis_tenants_total` 缺失）、`AiisServiceDown`。
- `/healthz` 返回 `503`，响应 `status=degraded`、`db=error`。
- `/metrics` 仍返回 `200`，但 DB 派生指标归零/缺失，`aiis_slo_data_available{slo="scheduler_success"} 0`。
- 诊断 API `database.status=error`，Console `/console/diagnostics` 数据库节显示错误。
- 登录/管理 API 报 401/500 或超时；日志出现 `sqlite3`/`psycopg` 连接错误（不输出连接串密码）。

## 止血开关

- 确认非 DB 强依赖入口是否继续服务；需要停止写入/异常扩散时关闭业务开关（运行时覆盖免重启）：
  - `PUT /admin/api/v1/feature-switches/callbacks` `{"enabled": false, "reason": "DB unavailable incident"}`
  - 或环境变量 `FEATURE_CALLBACKS_ENABLED=false`、`FEATURE_IMPORTS_ENABLED=false`、`FEATURE_AI_ENABLED=false`；
    完整清单见 `app/feature_switches.py`。只读查询与环境变量/缓存类能力不受影响。
- 若为 SQLite 磁盘满/权限问题：暂停自动备份与保留期清理（`BACKUP_ENABLED=false`、`CONTROL_PLANE_BACKUP_ENABLED=false`、`RETENTION_ENABLED=false`），避免 IO 竞争。
- 若为 PostgreSQL：确认主库状态/连接数/磁盘；必要时由 DBA 切换只读或提升备库，本服务不自动切换。

## 诊断命令

```bash
curl -sS http://127.0.0.1:8000/healthz
curl -sS http://127.0.0.1:8000/metrics | grep -E 'aiis_up|aiis_tenants_total|aiis_slo_data_available|aiis_backup_control_plane_total'
# 只读检查数据库连通与 URL 后端（密码已脱敏）
python -m app.cli db backups --dir "${CONTROL_PLANE_BACKUP_DIR:-data/control-plane-backups}" --verify
# SQLite 本地快速完整性检查
python - <<'PY'
import sqlite3
p = "data/runtime.db"
con = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
print(con.execute("PRAGMA integrity_check").fetchone())
con.close()
PY
```

- 查看应用日志中 DB 错误类型与时间点；确认 `DATABASE_URL` 主机/端口/库名/凭据引用，禁止在工单或聊天中粘贴含密码的连接串。
- SQLite 锁冲突：检查是否有长事务/外部进程占用 `runtime.db`（`lsof data/runtime.db`）。

## 恢复

1. 恢复 DB 进程/磁盘/网络或修复连接参数后，重启服务（`python -m app.cli serve ...` 或进程管理器）。
2. 等待 `/healthz` 返回 `200` 且 `db=ok`；`/metrics` 出现 `aiis_tenants_total`，`aiis_slo_data_available` 恢复为 `1`。
3. 校验数据一致性：诊断 API `database.status=ok`、租户列表 `python -m app.cli tenant list`。
4. 若数据损坏：按 [backup-restore-failure.md](backup-restore-failure.md) 用备份恢复；在此之前可运行 `python -m app.cli db drill --dry-run` 预检。
5. 恢复业务开关（`PUT ... {"enabled": true, "reason": "recovered"}`），观察 15 分钟错误率与 SLO 燃烧率。

## 复盘要点

- 记录不可用起止时间、失败查询类型、是否触发备份/恢复、SLO 影响（`python -m app.cli slo report`）。
- 行动项示例：连接池参数、磁盘/备份告警阈值、只读降级演练（补齐 `python -m app.cli drill fault --scenario db_unavailable` 回归）。

## v2.11.0 补充检查

- 存活与启动探针改为 `/livez`（不访问数据库），就绪探针 `/healthz` 才检查数据库；数据库短暂不可用时 Pod 会被摘除就绪流量但不会被误重启。
- 若控制台/API 报缺少表或列，检查是否跳过迁移：执行 `python scripts/migration_guard.py check` 与 `alembic upgrade head`，或查看迁移 Job 日志。
- 事件循环中的同步备份/保留期清理已改为线程执行，限流 Redis 调用也移出事件循环；如仍出现全站卡顿，检查自建 adapter/平台网关的同步 I/O。

## v2.12.0 补充检查

- `/metrics` 新增 `aiis_db_ok`（部分 DB 查询失败为 0），`AiisDatabaseUnavailable` 同时检查该指标。
- 启动时若迁移尚未完成会记录告警并等待就绪（readiness 仍为 503），不再因缺表直接 CrashLoop；确认 migrate Job 或 `alembic upgrade head` 已完成（含 0013/0014/0015）。
