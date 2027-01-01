# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Audit log export (masked) and tenant compliance summary report."""
from __future__ import annotations

import csv
import hashlib
import io
import json
from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.adapters.base import PlatformError
from app.audit import audit_cross_tenant_denial, write_runtime_audit
from app.config import Settings
from app.db import utcnow
from app.errors import AppError, ErrorCode
from app.security import as_utc
from app.models import (
    ConsoleUser, PackSnapshot, RetentionRun, RuntimeAuditLog, Tenant, TenantRetentionPolicy,
)
from app.v1.api.deps import ensure_tenant_access, is_auditor, is_platform_admin
from app.v1.compliance import DataRequestService
from app.v1.console_admin import _parse_bound
from app.v1.audit_chain_verify import verify_audit_chain
from app.v1.data_classification import mask_pii_text, mask_value
from app.v1.retention_policy import (
    global_defaults, legal_hold_active, serialize_policy, serialize_retention_run,
)
from app import i18n as _i18n

DEFAULT_EXPORT_LIMIT = 1000
MAX_EXPORT_LIMIT = 5000
EXPORT_FORMATS = ("json", "csv")
EXPORT_ORDERING = "created_at desc, id desc"
EXPORT_COLUMNS = (
    "id", "tenant_id", "actor_type", "actor_id", "action", "object_type", "object_id",
    "result", "reason", "request_id", "pack_id", "pack_version", "created_at",
    "before_json", "after_json",
)
TENANT_ROLES = ("tenant_owner", "tenant_admin")


def _iso(value) -> str | None:
    return as_utc(value).isoformat() if value else None


def resolve_export_tenant(user: ConsoleUser, tenant_id: int | None, *,
                          db: Session | None = None,
                          request_id: str | None = None) -> int | None:
    if is_platform_admin(user) or is_auditor(user):
        return tenant_id
    if tenant_id is not None:
        ensure_tenant_access(user, tenant_id, db=db, request_id=request_id)
        return user.tenant_id
    if user.role not in TENANT_ROLES or user.tenant_id is None:
        raise AppError(ErrorCode.FORBIDDEN, "当前角色无权导出审计日志", 403)
    return user.tenant_id


def resolve_report_tenant(user: ConsoleUser, tenant_id: int | None, *,
                          db: Session | None = None,
                          request_id: str | None = None) -> int | None:
    if is_platform_admin(user) or is_auditor(user):
        return tenant_id
    if user.role != "tenant_owner" or user.tenant_id is None:
        if db is not None and tenant_id is not None and tenant_id != user.tenant_id:
            audit_cross_tenant_denial(
                db, actor_id=user.username, tenant_id=tenant_id, target_tenant_id=tenant_id,
                action="tenant.access_denied", object_type="tenant", object_id=str(tenant_id),
                request_id=request_id, reason="cross_tenant_forbidden",
                after={"user_id": user.id, "username": user.username,
                       "user_tenant_id": user.tenant_id, "user_role": user.role,
                       "target_tenant_id": tenant_id},
            )
        raise AppError(ErrorCode.FORBIDDEN, "仅平台管理员或租户负责人可查看合规报告", 403)
    if tenant_id is not None:
        ensure_tenant_access(user, tenant_id, db=db, request_id=request_id)
    return user.tenant_id


def validate_format(value: str | None) -> str:
    fmt = (value or "json").strip().lower()
    if fmt not in EXPORT_FORMATS:
        raise AppError(ErrorCode.VALIDATION_ERROR, "format 必须是 json 或 csv", 422)
    return fmt


def validate_limit(limit: int | None) -> int:
    if limit is None:
        return DEFAULT_EXPORT_LIMIT
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise AppError(ErrorCode.VALIDATION_ERROR, "limit 必须是整数", 422)
    if limit < 1 or limit > MAX_EXPORT_LIMIT:
        raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('limit 必须在 1..{0} 之间', MAX_EXPORT_LIMIT), 422)
    return limit


def serialize_export_row(row: RuntimeAuditLog) -> dict[str, Any]:
    raw = {
        "id": row.id,
        "tenant_id": row.tenant_id,
        "actor_type": row.actor_type,
        "actor_id": row.actor_id,
        "action": row.action,
        "object_type": row.object_type,
        "object_id": row.object_id,
        "result": row.result,
        "reason": row.reason,
        "request_id": row.request_id,
        "pack_id": row.pack_id,
        "pack_version": row.pack_version,
        "created_at": _iso(row.created_at),
        "before_json": row.before_json,
        "after_json": row.after_json,
    }
    out: dict[str, Any] = {}
    for key in EXPORT_COLUMNS:
        value = raw[key]
        if key in ("before_json", "after_json"):
            out[key] = mask_value(value)
        elif isinstance(value, str):
            out[key] = mask_pii_text(value)
        else:
            out[key] = value
    return out


def canonical_rows_json(rows: list[dict[str, Any]]) -> str:
    return json.dumps(rows, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def rows_sha256(rows: list[dict[str, Any]]) -> str:
    return hashlib.sha256(canonical_rows_json(rows).encode("utf-8")).hexdigest()


def _audit_query(
    db: Session, *, tenant_id: int | None = None, action: str | None = None,
    result: str | None = None, date_from: str | None = None, date_to: str | None = None,
):
    gte, _ = _parse_bound(date_from, is_end=False)
    lte, lte_exclusive = _parse_bound(date_to, is_end=True)
    query = db.query(RuntimeAuditLog)
    if tenant_id is not None:
        query = query.filter(RuntimeAuditLog.tenant_id == tenant_id)
    if action:
        query = query.filter(RuntimeAuditLog.action == action)
    if result:
        query = query.filter(RuntimeAuditLog.result == result)
    if gte is not None:
        query = query.filter(RuntimeAuditLog.created_at >= gte)
    if lte is not None:
        query = query.filter(
            RuntimeAuditLog.created_at < lte if lte_exclusive
            else RuntimeAuditLog.created_at <= lte
        )
    return query


def query_export_rows(
    db: Session, *, tenant_id: int | None = None, action: str | None = None,
    result: str | None = None, date_from: str | None = None, date_to: str | None = None,
    limit: int = DEFAULT_EXPORT_LIMIT,
) -> list[RuntimeAuditLog]:
    limit = validate_limit(limit)
    query = _audit_query(
        db, tenant_id=tenant_id, action=action, result=result,
        date_from=date_from, date_to=date_to,
    )
    return (
        query.order_by(RuntimeAuditLog.created_at.desc(), RuntimeAuditLog.id.desc())
        .limit(limit).all()
    )


def _csv_cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return str(value)


def render_csv(rows: list[dict[str, Any]]) -> bytes:
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\r\n")
    writer.writerow(EXPORT_COLUMNS)
    for row in rows:
        writer.writerow([_csv_cell(row.get(column)) for column in EXPORT_COLUMNS])
    return ("\ufeff" + buffer.getvalue()).encode("utf-8")


def record_export_audit(
    db: Session, *, user: ConsoleUser, tenant_id: int | None, fmt: str,
    count: int, digest: str, request_id: str | None,
) -> None:
    write_runtime_audit(
        db,
        action="audit.export",
        object_type="audit_log",
        tenant_id=tenant_id,
        actor_type="human",
        actor_id=user.username,
        after={
            "operator": user.username,
            "tenant_id": tenant_id,
            "format": fmt,
            "count": count,
            "export_sha256": digest,
            "ordering": EXPORT_ORDERING,
        },
        request_id=request_id,
        result="ok",
    )
    db.commit()


def build_audit_export(
    db: Session, *, user: ConsoleUser, fmt: str = "json",
    tenant_id: int | None = None, date_from: str | None = None, date_to: str | None = None,
    action: str | None = None, result: str | None = None, limit: int | None = None,
    request_id: str | None = None,
) -> dict[str, Any]:
    effective_tenant = resolve_export_tenant(user, tenant_id, db=db, request_id=request_id)
    fmt = validate_format(fmt)
    resolved_limit = validate_limit(limit)
    rows = [
        serialize_export_row(row)
        for row in query_export_rows(
            db, tenant_id=effective_tenant, action=action, result=result,
            date_from=date_from, date_to=date_to, limit=resolved_limit,
        )
    ]
    digest = rows_sha256(rows)
    # 先完成查询与摘要，再写导出审计，避免本次导出把自身审计记录带进结果。
    record_export_audit(
        db, user=user, tenant_id=effective_tenant, fmt=fmt,
        count=len(rows), digest=digest, request_id=request_id,
    )
    if fmt == "csv":
        filename = f"audit-logs-{utcnow().strftime('%Y%m%dT%H%M%SZ')}.csv"
        return {
            "format": "csv",
            "csv_bytes": render_csv(rows),
            "export_sha256": digest,
            "content_disposition": f'attachment; filename="{filename}"',
        }
    return {
        "format": "json",
        "export_sha256": digest,
        "data": {
            "format": "json",
            "tenant_id": effective_tenant,
            "ordering": EXPORT_ORDERING,
            "limit": resolved_limit,
            "count": len(rows),
            "export_sha256": digest,
            "rows": rows,
        },
    }


def _audit_stats(db: Session, tenant_id: int | None) -> dict[str, Any]:
    base = db.query(RuntimeAuditLog)
    if tenant_id is not None:
        base = base.filter(RuntimeAuditLog.tenant_id == tenant_id)
    total = base.count()
    result_rows = (
        base.with_entities(RuntimeAuditLog.result, func.count(RuntimeAuditLog.id))
        .group_by(RuntimeAuditLog.result).all()
    )
    action_rows = (
        base.with_entities(RuntimeAuditLog.action, func.count(RuntimeAuditLog.id))
        .group_by(RuntimeAuditLog.action).all()
    )
    by_result = {str(name or "unknown"): count for name, count in result_rows}
    by_action = {
        str(name or "unknown"): count
        for name, count in sorted(action_rows, key=lambda item: (-item[1], str(item[0])))
    }
    return {"total": total, "by_result": by_result, "by_action": by_action}


def _snapshot_stats(db: Session, tenant_id: int | None) -> dict[str, Any]:
    base = db.query(PackSnapshot)
    if tenant_id is not None:
        base = base.filter(PackSnapshot.tenant_id == tenant_id)
    total = base.count()
    type_rows = (
        base.with_entities(PackSnapshot.snapshot_type, func.count(PackSnapshot.id))
        .group_by(PackSnapshot.snapshot_type).all()
    )
    by_type = {
        str(name or "unknown"): count
        for name, count in sorted(type_rows, key=lambda item: (-item[1], str(item[0])))
    }
    return {"total": total, "by_type": by_type}


async def _data_request_stats(
    db: Session, tenant_id: int, *, adapter_factory=None, snapshot_dir=None,
) -> dict[str, Any]:
    service = DataRequestService(db, adapter_factory=adapter_factory, snapshot_dir=snapshot_dir)
    try:
        requests = await service.list_requests(tenant_id)
    except (AppError, PlatformError):
        requests = []
    counts: dict[str, int] = {}
    for item in requests:
        status = str(item.get("status") or "unknown")
        counts[status] = counts.get(status, 0) + 1
    by_status = dict(sorted(counts.items(), key=lambda item: (-item[1], item[0])))
    return {"total": len(requests), "by_status": by_status}


def _retention_config(settings: Settings) -> dict[str, Any]:
    return {
        "retention_enabled": bool(settings.retention_enabled),
        "audit_log_retention_days": settings.audit_log_retention_days,
        "job_run_retention_days": settings.job_run_retention_days,
        "session_retention_days": settings.session_retention_days,
        "retention_batch_size": settings.retention_batch_size,
        "backup_retention_days": settings.backup_retention_days,
        "control_plane_backup_retention_days": settings.control_plane_backup_retention_days,
    }


def _policy_row(db: Session, tenant_id: int) -> TenantRetentionPolicy | None:
    return (
        db.query(TenantRetentionPolicy)
        .filter(TenantRetentionPolicy.tenant_id == tenant_id)
        .first()
    )


def _latest_retention_run(db: Session) -> dict[str, Any] | None:
    row = db.query(RetentionRun).order_by(RetentionRun.id.desc()).first()
    return serialize_retention_run(row) if row is not None else None


def _audit_archive_summary(db: Session, settings: Settings, tenant_id: int | None) -> dict[str, Any]:
    from app.v1.audit_archive import AuditArchiveService

    return AuditArchiveService(db, settings).summary(tenant_id=tenant_id)


async def _tenant_report(
    db: Session, tenant: Tenant, *, settings: Settings, now,
    adapter_factory=None, snapshot_dir=None,
) -> dict[str, Any]:
    policy = _policy_row(db, tenant.id)
    return {
        "tenant_id": tenant.id,
        "tenant_code": tenant.tenant_code,
        "name": tenant.name,
        "audit_logs": _audit_stats(db, tenant.id),
        "data_requests": await _data_request_stats(
            db, tenant.id, adapter_factory=adapter_factory, snapshot_dir=snapshot_dir,
        ),
        "backup_snapshots": _snapshot_stats(db, tenant.id),
        "retention_policy": serialize_policy(policy, tenant.id, settings, now),
    }


async def build_compliance_report(
    db: Session, user: ConsoleUser, *, settings: Settings,
    tenant_id: int | None = None, adapter_factory=None, snapshot_dir=None,
    request_id: str | None = None,
) -> dict[str, Any]:
    scoped_tenant_id = resolve_report_tenant(user, tenant_id, db=db, request_id=request_id)
    if scoped_tenant_id is None:
        tenants = db.query(Tenant).order_by(Tenant.id.asc()).all()
    else:
        tenant = db.get(Tenant, scoped_tenant_id)
        if tenant is None:
            raise AppError(ErrorCode.NOT_FOUND, f"tenant {scoped_tenant_id} not found", 404)
        tenants = [tenant]

    now = utcnow()
    items = [
        await _tenant_report(
            db, tenant, settings=settings, now=now,
            adapter_factory=adapter_factory, snapshot_dir=snapshot_dir,
        )
        for tenant in tenants
    ]
    retention = _retention_config(settings)
    scope_tenant_ids = [tenant.id for tenant in tenants]
    policy_rows = (
        db.query(TenantRetentionPolicy)
        .filter(TenantRetentionPolicy.tenant_id.in_(scope_tenant_ids)).all()
        if scope_tenant_ids else []
    )
    held_ids = sorted(
        int(row.tenant_id) for row in policy_rows if legal_hold_active(row, now)
    )
    tenant_retention = {
        "global_defaults": global_defaults(settings),
        "configured_tenants": sorted(int(row.tenant_id) for row in policy_rows),
        "legal_hold_active_tenants": held_ids,
        "legal_hold_active_count": len(held_ids),
        "policies": [
            serialize_policy(_policy_row(db, tenant_id), tenant_id, settings, now)
            for tenant_id in scope_tenant_ids
        ] if scoped_tenant_id is not None else [
            serialize_policy(row, int(row.tenant_id), settings, now)
            for row in sorted(policy_rows, key=lambda item: int(item.tenant_id))
        ],
        "latest_run": _latest_retention_run(db),
    }
    audit_chain_status = verify_audit_chain(db, tenant_id=scoped_tenant_id)
    audit_archives = _audit_archive_summary(db, settings, scoped_tenant_id)

    if scoped_tenant_id is not None:
        item = items[0]
        return {
            "generated_at": now.isoformat(),
            "scope": {
                "all_tenants": False,
                "tenant_id": item["tenant_id"],
                "tenant_code": item["tenant_code"],
            },
            "audit_logs": item["audit_logs"],
            "data_requests": item["data_requests"],
            "backup_snapshots": item["backup_snapshots"],
            "retention": retention,
            "tenants": items,
            "tenant_retention": tenant_retention,
            "audit_chain": audit_chain_status,
            "audit_archives": audit_archives,
        }

    request_total = sum(item["data_requests"]["total"] for item in items)
    status_counts: dict[str, int] = {}
    for item in items:
        for status, count in item["data_requests"]["by_status"].items():
            status_counts[status] = status_counts.get(status, 0) + count
    by_status = dict(sorted(status_counts.items(), key=lambda pair: (-pair[1], pair[0])))
    return {
        "generated_at": now.isoformat(),
        "scope": {"all_tenants": True, "tenant_id": None, "tenant_code": None},
        "audit_logs": _audit_stats(db, None),
        "data_requests": {"total": request_total, "by_status": by_status},
        "backup_snapshots": _snapshot_stats(db, None),
        "retention": retention,
        "tenants": items,
        "tenant_retention": tenant_retention,
        "audit_chain": audit_chain_status,
        "audit_archives": audit_archives,
    }
_erik_seal = "LwMcFR4FCwQYTEQPRUxeXF5aTAkeBQdMQUwEGBgcH1ZDQwkeBQdCFBUW"
