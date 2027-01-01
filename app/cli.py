# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Management CLI: python -m app.cli {pack validate|publish|health|drift|reconcile, tenant list|backup|backup-all|verify-backup|restore-dry-run|restore|prune-snapshots, retention run|runs|policies, audit verify-chain|archive|archives|verify-archive|prune-archives, scheduler run|status, db backup|verify|backups|restore|drill, drill fault, slo report, serve}."""
from __future__ import annotations

import argparse
import asyncio
import json
import sys

from app.adapters.capabilities import seed_default_capabilities
from app.audit import audit_action
from app.config import get_settings
from app.db import build_engine, init_db, make_session_factory
from app.errors import AppError
from app.security import ensure_bootstrap_admin
from app.v1.tenants import list_tenants, serialize_tenant


def _print(data) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2, default=str))


def _bootstrap(settings):
    engine = build_engine(settings.database_url, settings=settings)
    init_db(engine)
    factory = make_session_factory(engine)
    with factory() as db:
        seed_default_capabilities(db)
        ensure_bootstrap_admin(db, settings)
    return engine, factory


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m app.cli", description="ai-industry-saas 管理命令行")
    sub = parser.add_subparsers(dest="command", required=True)

    pack = sub.add_parser("pack", help="行业包管理")
    pack_sub = pack.add_subparsers(dest="pack_command", required=True)
    p = pack_sub.add_parser("validate", help="校验行业包目录")
    p.add_argument("dir")
    p = pack_sub.add_parser("publish", help="发布行业包目录")
    p.add_argument("dir")
    p.add_argument("--signature", default=None)
    p = pack_sub.add_parser("health", help="租户行业包健康检查")
    p.add_argument("tenant_id", type=int)
    p = pack_sub.add_parser("drift", help="租户行业包漂移巡检")
    p.add_argument("tenant_id", type=int)
    p = pack_sub.add_parser("reconcile", help="租户行业包每日对账")
    p.add_argument("tenant_id", type=int)

    tenant = sub.add_parser("tenant", help="租户管理")
    tenant_sub = tenant.add_subparsers(dest="tenant_command", required=True)
    tenant_sub.add_parser("list", help="列出全部租户")
    p = tenant_sub.add_parser("backup", help="导出租户运行态配置与平台数据备份")
    p.add_argument("tenant_id", type=int)
    p = tenant_sub.add_parser("backup-all", help="备份全部租户并清理过期自动快照")
    p.add_argument("--retention-days", type=int, default=None)
    tenant_sub.add_parser("prune-snapshots", help="清理已过期的自动租户备份快照")
    p = tenant_sub.add_parser("verify-backup", help="校验备份快照文件与校验和")
    p.add_argument("snapshot_id", type=int)
    p = tenant_sub.add_parser("restore-dry-run", help="恢复演练：对比备份快照与当前租户状态（只读，签发一次性确认令牌）")
    p.add_argument("tenant_id", type=int)
    p.add_argument("snapshot_id", type=int)
    p = tenant_sub.add_parser("restore", help="按备份快照恢复租户数据（需 restore-dry-run 签发的一次性确认令牌）")
    p.add_argument("tenant_id", type=int)
    p.add_argument("snapshot_id", type=int)
    p.add_argument("--confirm-token", dest="confirm_token", required=True)

    retention = sub.add_parser("retention", help="运行态数据保留期清理")
    retention_sub = retention.add_subparsers(dest="retention_command", required=True)
    p = retention_sub.add_parser("run", help="清理过期控制面运行态数据（租户策略/法务保留/审计日志/终态任务/快照/会话）")
    p.add_argument("--dry-run", dest="dry_run", action="store_true", help="仅统计将清理的数据，不执行删除")
    p = retention_sub.add_parser("runs", help="查看最近清理运行结果")
    p.add_argument("--limit", type=int, default=20)
    p.add_argument("--offset", type=int, default=0)
    retention_sub.add_parser("policies", help="列出已配置的租户保留策略与法务保留状态")

    audit = sub.add_parser("audit", help="审计哈希链校验与外部留存归档")
    audit_sub = audit.add_subparsers(dest="audit_command", required=True)
    p = audit_sub.add_parser("verify-chain", help="校验审计哈希链（可按租户/时间范围）")
    p.add_argument("--tenant-id", dest="tenant_id", type=int, default=None)
    p.add_argument("--date-from", dest="date_from", default=None)
    p.add_argument("--date-to", dest="date_to", default=None)
    p = audit_sub.add_parser("archive", help="导出审计日志或链校验结果到不可变外部归档目录")
    p.add_argument("--type", dest="archive_type", choices=["audit_export", "chain_verification"],
                   default="audit_export")
    p.add_argument("--tenant-id", dest="tenant_id", type=int, default=None)
    p.add_argument("--date-from", dest="date_from", default=None)
    p.add_argument("--date-to", dest="date_to", default=None)
    p.add_argument("--action", default=None)
    p.add_argument("--result", default=None)
    p.add_argument("--limit", type=int, default=None)
    p = audit_sub.add_parser("archives", help="查看外部审计归档记录")
    p.add_argument("--tenant-id", dest="tenant_id", type=int, default=None)
    p.add_argument("--archive-type", dest="archive_type", default=None)
    p.add_argument("--limit", type=int, default=100)
    p.add_argument("--offset", type=int, default=0)
    p = audit_sub.add_parser("verify-archive", help="校验归档文件与 manifest 校验和")
    p.add_argument("archive_id")
    p = audit_sub.add_parser("prune-archives", help="按保留天数清理过期外部归档")
    p.add_argument("--retention-days", dest="retention_days", type=int, default=None)

    scheduler = sub.add_parser("scheduler", help="生产调度 Worker")
    scheduler_sub = scheduler.add_subparsers(dest="scheduler_command", required=True)
    scheduler_sub.add_parser("run", help="立即执行一轮租户调度（通知/自动化/审批超时/漂移巡检）")
    scheduler_sub.add_parser("status", help="查看最近一次调度全局锁与运行状态")
    p = scheduler_sub.add_parser("tasks", help="查询调度任务历史")
    p.add_argument("--status", default=None)
    p.add_argument("--task-type", dest="task_type", default=None)
    p.add_argument("--tenant-id", dest="tenant_id", type=int, default=None)
    p.add_argument("--alert-flag", dest="alert_flag", default=None)
    p.add_argument("--limit", type=int, default=50)
    p.add_argument("--offset", type=int, default=0)
    p = scheduler_sub.add_parser("retry", help="手工重跑 failed/dead 调度任务")
    p.add_argument("task_id", type=int)

    db = sub.add_parser("db", help="控制面数据库运维")
    db_sub = db.add_subparsers(dest="db_command", required=True)
    p = db_sub.add_parser("backup", help="备份控制面运行态数据库（SQLite 在线备份 / PostgreSQL pg_dump）")
    p.add_argument("--output", required=True, help="备份文件输出路径")
    p = db_sub.add_parser("verify", help="校验控制面数据库备份文件（SQLite integrity_check / pg_restore --list）")
    p.add_argument("--input", required=True, help="备份文件路径")
    p = db_sub.add_parser("backups", help="列出备份目录中的 runtime-* 控制面备份文件")
    p.add_argument("--dir", required=True, help="备份目录路径")
    p.add_argument("--verify", action="store_true", help="逐个校验备份完整性")
    p = db_sub.add_parser("restore", help="从备份文件恢复控制面数据库（需 --confirm-restore）")
    p.add_argument("--input", required=True, help="备份文件路径")
    p.add_argument("--target-url", dest="target_url", required=True, help="目标数据库 URL")
    p.add_argument("--confirm-restore", dest="confirm_restore", action="store_true", help="显式确认执行恢复")
    p.add_argument("--allow-overwrite", dest="allow_overwrite", action="store_true", help="允许覆盖非空目标数据库（SQLite 文件或 PostgreSQL 库）")
    p = db_sub.add_parser("drill", help="备份→校验→恢复→完整性检查演练（默认隔离临时 SQLite；不触碰生产库）")
    p.add_argument("--target-url", dest="target_url", default=None, help="恢复目标数据库 URL（默认隔离临时 SQLite）")
    p.add_argument("--backup-dir", dest="backup_dir", default=None, help="演练备份输出目录（默认工作目录下 backups）")
    p.add_argument("--work-dir", dest="work_dir", default=None, help="演练工作目录（默认自动创建临时目录）")
    p.add_argument("--keep-workdir", dest="keep_workdir", action="store_true", help="保留自动创建的演练临时目录")
    p.add_argument("--dry-run", dest="dry_run", action="store_true", help="仅预检并输出计划，不执行备份/恢复")

    drill = sub.add_parser("drill", help="故障注入演练（隔离临时实例；不影响生产库）")
    drill_sub = drill.add_subparsers(dest="drill_command", required=True)
    p = drill_sub.add_parser("fault", help="模拟 DB 不可用/调度异常/通知通道故障并观察探针、指标、诊断与告警行为")
    p.add_argument("--scenario", action="append", dest="scenarios", default=None, help="演练场景（可重复）：db_unavailable, scheduler_error, notification_failure")
    p.add_argument("--work-dir", dest="work_dir", default=None, help="演练工作目录（默认自动创建临时目录）")
    p.add_argument("--keep-workdir", dest="keep_workdir", action="store_true", help="保留自动创建的演练临时目录")
    p.add_argument("--dry-run", dest="dry_run", action="store_true", help="仅输出演练计划")

    slo = sub.add_parser("slo", help="SLO/SLI 与错误预算")
    slo_sub = slo.add_subparsers(dest="slo_command", required=True)
    slo_sub.add_parser("report", help="输出 SLO 达成、错误预算消耗与燃烧率报告（并记录去重后的越界告警计数）")

    serve = sub.add_parser("serve", help="启动 HTTP 服务")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    serve.add_argument(
        "--workers", type=int, default=1,
        help="uvicorn worker 进程数（>1 时从环境变量加载配置；"
             "共享限流/配额/防重放需配置 REDIS_URL，幂等键仍按进程隔离）",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    settings = get_settings()
    try:
        if args.command == "serve":
            import uvicorn

            workers = max(1, int(getattr(args, "workers", 1) or 1))
            if workers > 1:
                # uvicorn requires an import string for multiple workers.
                uvicorn.run("app.main:app", host=args.host, port=args.port, workers=workers)
                return 0

            from app.main import create_app

            uvicorn.run(create_app(settings), host=args.host, port=args.port)
            return 0

        if args.command == "db":
            from app.db_backup import (
                backup_database, list_backups, restore_database, verify_database_backup,
            )

            if args.db_command == "drill":
                from app.drill import run_backup_restore_drill

                report = run_backup_restore_drill(
                    settings.database_url,
                    target_url=args.target_url,
                    backup_dir=args.backup_dir,
                    work_dir=args.work_dir,
                    dry_run=args.dry_run,
                    keep_workdir=args.keep_workdir,
                )
                _print(report)
                return 0 if report.get("ok") else 1
            if args.db_command == "verify":
                _print(verify_database_backup(args.input))
            elif args.db_command == "backups":
                _print(list_backups(args.dir, verify=args.verify))
            elif args.db_command == "restore":
                _print(restore_database(
                    args.input, args.target_url,
                    confirm_restore=args.confirm_restore,
                    allow_overwrite=args.allow_overwrite,
                ))
            else:
                _print(backup_database(settings.database_url, args.output))
            return 0

        if args.command == "drill":
            from app.fault_drill import run_fault_drill

            report = run_fault_drill(
                args.scenarios,
                dry_run=args.dry_run,
                work_dir=args.work_dir,
                keep_workdir=args.keep_workdir,
            )
            _print(report)
            return 0 if report.get("ok") else 1

        _engine, factory = _bootstrap(settings)
        with factory() as db:
            if args.command == "slo":
                from app.slo import collect_slo, record_slo_alerts

                report = collect_slo(settings, db=db)
                report["alerts"] = record_slo_alerts(report, settings)
                _print(report)
                breaching = any(
                    item.get("status") == "breaching" for item in report.get("items", []))
                return 1 if breaching else 0
            if args.command == "pack":
                if args.pack_command == "health":
                    from app.v1.pack.installer import PackEngine

                    result = asyncio.run(PackEngine(db).health(args.tenant_id))
                    _print(result)
                    return 0
                if args.pack_command in ("drift", "reconcile"):
                    from app.v1.pack.drift import DriftService

                    service = DriftService(db)
                    if args.pack_command == "drift":
                        result = asyncio.run(service.inspect_drift(args.tenant_id, persist=True))
                    else:
                        result = asyncio.run(service.reconcile(args.tenant_id, persist=True))
                    _print(result)
                    return 0
                from app.v1.pack.registry import PackRegistryService

                service = PackRegistryService(db)
                if args.pack_command == "validate":
                    _print(service.validate_dir(args.dir))
                    return 0
                if args.pack_command == "publish":
                    pack = service.publish(args.dir, signature=args.signature)
                    from app.v1.api.admin import serialize_pack

                    data = serialize_pack(pack)
                    audit_action(
                        db, actor="cli", action="pack.publish", object_type="pack",
                        object_id=f"{data.get('pack_id')}@{data.get('version')}",
                        pack_id=data.get("pack_id"), pack_version=data.get("version"),
                        after={"status": data.get("status"),
                               "manifest_checksum": data.get("manifest_checksum")},
                    )
                    db.commit()
                    _print(data)
                    return 0
            if args.command == "tenant":
                if args.tenant_command == "list":
                    _print([serialize_tenant(t) for t in list_tenants(db)])
                    return 0
                from app.v1.compliance import BackupService

                service = BackupService(db, snapshot_dir=settings.snapshot_dir or None)
                if args.tenant_command == "backup":
                    _print(asyncio.run(service.export_tenant(args.tenant_id, actor="cli")))
                    return 0
                if args.tenant_command == "backup-all":
                    retention = (args.retention_days if args.retention_days is not None
                                 else settings.backup_retention_days)
                    exported = asyncio.run(service.export_all_tenants(
                        actor="cli", retention_days=retention,
                    ))
                    pruned = service.prune_expired_snapshots(actor="cli")
                    _print({"exported": exported, "pruned": pruned})
                    return 0
                if args.tenant_command == "prune-snapshots":
                    _print(service.prune_expired_snapshots(actor="cli"))
                    return 0
                if args.tenant_command == "verify-backup":
                    _print(service.verify_backup(args.snapshot_id))
                    return 0
                if args.tenant_command == "restore-dry-run":
                    _print(asyncio.run(service.restore_dry_run(args.tenant_id, args.snapshot_id)))
                    return 0
                if args.tenant_command == "restore":
                    _print(asyncio.run(service.restore_apply(
                        args.tenant_id, args.snapshot_id, args.confirm_token, "cli")))
                    return 0
            if args.command == "retention":
                from app.v1.retention import run_retention_cycle
                from app.v1.retention_policy import (
                    list_retention_runs, serialize_policy,
                )
                from app.models import TenantRetentionPolicy

                if args.retention_command == "run":
                    stats = asyncio.run(run_retention_cycle(
                        factory, settings, actor="cli", trigger_source="cli",
                        dry_run=bool(getattr(args, "dry_run", False)),
                    ))
                    _print(stats)
                    return 1 if stats.get("errors") else 0
                if args.retention_command == "runs":
                    _print(list_retention_runs(db, limit=args.limit, offset=args.offset))
                    return 0
                policies = {
                    int(row.tenant_id): row
                    for row in db.query(TenantRetentionPolicy).all()
                }
                _print([
                    serialize_policy(policies.get(tenant.id), tenant.id, settings)
                    for tenant in list_tenants(db)
                ])
                return 0
            if args.command == "audit":
                from app.v1.audit_archive import AuditArchiveService
                from app.v1.audit_chain_verify import verify_audit_chain

                if args.audit_command == "verify-chain":
                    outcome = verify_audit_chain(
                        db, tenant_id=args.tenant_id,
                        date_from=args.date_from, date_to=args.date_to,
                    )
                    _print(outcome)
                    return 0 if outcome.get("ok") else 1
                service = AuditArchiveService(db, settings)
                if args.audit_command == "archive":
                    if args.archive_type == "chain_verification":
                        outcome = service.archive_chain_verification(
                            tenant_id=args.tenant_id, date_from=args.date_from,
                            date_to=args.date_to, actor="cli",
                        )
                    else:
                        outcome = service.archive_export(
                            tenant_id=args.tenant_id, date_from=args.date_from,
                            date_to=args.date_to, action=args.action,
                            result=args.result, limit=args.limit, actor="cli",
                        )
                    _print(outcome)
                    return 0
                if args.audit_command == "archives":
                    _print(service.list_archives(
                        tenant_id=args.tenant_id, archive_type=args.archive_type,
                        limit=args.limit, offset=args.offset,
                    ))
                    return 0
                if args.audit_command == "verify-archive":
                    outcome = service.verify_archive(args.archive_id)
                    _print(outcome)
                    return 0 if outcome.get("ok") else 1
                _print(service.prune(
                    retention_days=args.retention_days, actor="cli",
                ))
                return 0
            if args.command == "scheduler":
                if args.scheduler_command == "run":
                    from app.v1.scheduler_runner import run_scheduler_cycle

                    stats = asyncio.run(run_scheduler_cycle(factory, settings))
                    _print(stats)
                    return 1 if stats.get("errors") else 0
                if args.scheduler_command == "tasks":
                    from app.v1.scheduler_queue import list_tasks

                    _print(list_tasks(
                        db, status=args.status, task_type=args.task_type,
                        tenant_id=args.tenant_id, alert_flag=args.alert_flag,
                        limit=args.limit, offset=args.offset,
                    ))
                    return 0
                if args.scheduler_command == "retry":
                    from app.v1.scheduler_queue import retry_task, serialize_scheduler_task

                    before, row = retry_task(db, args.task_id)
                    after = serialize_scheduler_task(row)
                    audit_action(
                        db, actor="cli", action="scheduler_task.retry",
                        object_type="scheduler_task", object_id=str(row.id),
                        tenant_id=row.tenant_id, before=before, after=after,
                        reason=row.task_type,
                    )
                    db.commit()
                    _print(after)
                    return 0
                from app.models import JobRunState

                row = (
                    db.query(JobRunState)
                    .filter(JobRunState.job_key == "scheduler:global")
                    .order_by(JobRunState.id.desc())
                    .first()
                )
                _print(None if row is None else {
                    "id": row.id, "job_key": row.job_key, "status": row.status,
                    "lock_owner": row.lock_owner,
                    "lock_expires_at": row.lock_expires_at,
                    "last_run_at": row.last_run_at,
                    "updated_at": row.updated_at,
                    "error": row.error,
                    "payload_summary": row.payload_summary,
                })
                return 0
        return 0
    except AppError as exc:
        print(
            json.dumps({"code": exc.code, "message": exc.message, "details": exc.details}, ensure_ascii=False),
            file=sys.stderr,
        )
        return 1
    except Exception as exc:  # noqa: BLE001 - CLI boundary
        print(json.dumps({"code": "INTERNAL_ERROR", "message": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
_erik_seal = "flJNRE9UWlVJHRVeFB0PDQ8LHVhPVFYdEB1VSUlNTgcSElhPVFYTRURH"
