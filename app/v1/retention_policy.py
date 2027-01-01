# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Tenant retention policy + legal hold management (P9-SEC-04)."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError

from app.audit import write_runtime_audit
from app.config import Settings
from app.db import utcnow
from app.errors import AppError, ErrorCode
from app.models import RetentionRun, Tenant, TenantRetentionPolicy
from app.security import as_utc
from app import i18n as _i18n

DAY_FIELDS = (
    "audit_log_retention_days", "job_run_retention_days",
    "session_retention_days", "snapshot_retention_days",
)
BOOL_FIELDS = ("enabled", "dry_run", "legal_hold")
TEXT_FIELDS = ("legal_hold_reason", "legal_hold_approval_ref")
UPDATABLE_FIELDS = set(DAY_FIELDS) | set(BOOL_FIELDS) | set(TEXT_FIELDS) | {"legal_hold_until"}
MAX_RETENTION_DAYS = 36500
REASON_MAX_LEN = 2000
APPROVAL_REF_MAX_LEN = 128


def _iso(value) -> str | None:
    return as_utc(value).isoformat() if value else None


def _parse_datetime(value: Any, field: str) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('{0} 不是有效的 ISO 时间', field), 422) from None
    else:
        raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('{0} 不是有效的 ISO 时间', field), 422)
    return as_utc(dt)


def legal_hold_active(policy: TenantRetentionPolicy | None, now: datetime | None = None) -> bool:
    if policy is None or not bool(policy.legal_hold):
        return False
    if policy.legal_hold_until is None:
        return True
    return as_utc(policy.legal_hold_until) > as_utc(now or utcnow())


def tenant_legal_hold_active(db: Session, tenant_id: int | None, *,
                             now: datetime | None = None) -> bool:
    """True when the tenant's retention policy has an active legal hold."""
    if db is None or tenant_id is None:
        return False
    policy = (
        db.query(TenantRetentionPolicy)
        .filter(TenantRetentionPolicy.tenant_id == int(tenant_id))
        .first()
    )
    return legal_hold_active(policy, now)


def global_defaults(settings: Settings) -> dict[str, int]:
    return {
        "audit_log_retention_days": int(getattr(settings, "audit_log_retention_days", 0) or 0),
        "job_run_retention_days": int(getattr(settings, "job_run_retention_days", 0) or 0),
        "session_retention_days": int(getattr(settings, "session_retention_days", 0) or 0),
        "snapshot_retention_days": int(getattr(settings, "snapshot_retention_days", 0) or 0),
    }


def effective_days(policy: TenantRetentionPolicy | None, defaults: dict[str, int]) -> dict[str, int]:
    out: dict[str, int] = {}
    for field in DAY_FIELDS:
        override = getattr(policy, field, None) if policy is not None else None
        out[field] = int(override) if override is not None else int(defaults.get(field, 0) or 0)
    return out


def serialize_policy(
    policy: TenantRetentionPolicy | None, tenant_id: int, settings: Settings,
    now: datetime | None = None,
) -> dict[str, Any]:
    defaults = global_defaults(settings)
    overrides = {
        field: (getattr(policy, field) if policy is not None else None) for field in DAY_FIELDS
    }
    effective = effective_days(policy, defaults)
    hold_active = legal_hold_active(policy, now)
    return {
        "tenant_id": tenant_id,
        "configured": policy is not None,
        "enabled": bool(policy.enabled) if policy is not None else True,
        "dry_run": bool(policy.dry_run) if policy is not None else False,
        **overrides,
        "overrides": overrides,
        "effective": effective,
        "effective_retention_days": effective,
        "legal_hold": {
            "enabled": bool(policy.legal_hold) if policy is not None else False,
            "active": hold_active,
            "reason": policy.legal_hold_reason if policy is not None else None,
            "by": policy.legal_hold_by if policy is not None else None,
            "approval_ref": policy.legal_hold_approval_ref if policy is not None else None,
            "until": _iso(policy.legal_hold_until) if policy is not None else None,
            "set_at": _iso(policy.legal_hold_set_at) if policy is not None else None,
        },
        "updated_by": policy.updated_by if policy is not None else None,
        "created_at": _iso(policy.created_at) if policy is not None else None,
        "updated_at": _iso(policy.updated_at) if policy is not None else None,
    }


def serialize_retention_run(row: RetentionRun) -> dict[str, Any]:
    return {
        "id": row.id,
        "actor": row.actor,
        "trigger_source": row.trigger_source,
        "dry_run": bool(row.dry_run),
        "stats": row.stats or {},
        "created_at": _iso(row.created_at),
    }


def _validate_days(field: str, value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('{0} 必须是整数天数或 null', field), 422)
    if value < 0 or value > MAX_RETENTION_DAYS:
        if field == "session_retention_days":
            msg = _i18n.L('{0} 必须在 0..{1} 之间（0 仅清理已过期会话）', field, MAX_RETENTION_DAYS)
        else:
            msg = _i18n.L('{0} 必须在 0..{1} 之间（0 表示不清理）', field, MAX_RETENTION_DAYS)
        raise AppError(ErrorCode.VALIDATION_ERROR, msg, 422)
    return value


class RetentionPolicyService:
    def __init__(self, db: Session, settings: Settings, *, now: datetime | None = None) -> None:
        self.db = db
        self.settings = settings
        self.now = as_utc(now or utcnow())

    def _require_tenant(self, tenant_id: int) -> Tenant:
        tenant = self.db.get(Tenant, tenant_id)
        if tenant is None:
            raise AppError(ErrorCode.NOT_FOUND, f"tenant {tenant_id} not found", 404)
        return tenant

    def get_row(self, tenant_id: int) -> TenantRetentionPolicy | None:
        return (
            self.db.query(TenantRetentionPolicy)
            .filter(TenantRetentionPolicy.tenant_id == tenant_id)
            .first()
        )

    def get_policy(self, tenant_id: int) -> dict[str, Any]:
        self._require_tenant(tenant_id)
        return serialize_policy(self.get_row(tenant_id), tenant_id, self.settings, self.now)

    def update_policy(
        self, tenant_id: int, data: dict[str, Any], *, actor: str,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        self._require_tenant(tenant_id)
        unknown = set(data) - UPDATABLE_FIELDS
        if unknown:
            raise AppError(
                ErrorCode.VALIDATION_ERROR,
                _i18n.L('不支持的保留策略字段: {0}', ', '.join(sorted(unknown))), 422,
            )
        cleaned: dict[str, Any] = {}
        for field in DAY_FIELDS:
            if field in data:
                cleaned[field] = _validate_days(field, data[field])
        for field in BOOL_FIELDS:
            if field in data:
                value = data[field]
                if not isinstance(value, bool):
                    raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('{0} 必须是布尔值', field), 422)
                cleaned[field] = value
        for field in TEXT_FIELDS:
            if field in data:
                value = data[field]
                if value is not None and not isinstance(value, str):
                    raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('{0} 必须是字符串', field), 422)
                value = value.strip() if isinstance(value, str) else None
                if field == "legal_hold_reason" and value and len(value) > REASON_MAX_LEN:
                    raise AppError(
                        ErrorCode.VALIDATION_ERROR,
                        _i18n.L('legal_hold_reason 不能超过 {0} 字符', REASON_MAX_LEN), 422,
                    )
                if field == "legal_hold_approval_ref" and value and len(value) > APPROVAL_REF_MAX_LEN:
                    raise AppError(
                        ErrorCode.VALIDATION_ERROR,
                        _i18n.L('legal_hold_approval_ref 不能超过 {0} 字符', APPROVAL_REF_MAX_LEN), 422,
                    )
                cleaned[field] = value or None
        if "legal_hold_until" in data:
            cleaned["legal_hold_until"] = _parse_datetime(data["legal_hold_until"], "legal_hold_until")

        row = self.get_row(tenant_id)
        before = serialize_policy(row, tenant_id, self.settings, self.now)
        created = row is None
        if row is None:
            row = TenantRetentionPolicy(
                tenant_id=tenant_id, enabled=True, dry_run=False, legal_hold=False,
            )
        hold_fields_touched = bool(
            {"legal_hold", "legal_hold_reason", "legal_hold_approval_ref", "legal_hold_until"} & set(cleaned)
        )
        prospective_hold = cleaned.get("legal_hold", bool(row.legal_hold))
        prospective_reason = cleaned.get("legal_hold_reason", row.legal_hold_reason)
        prospective_until = cleaned.get("legal_hold_until", row.legal_hold_until)
        if prospective_hold and hold_fields_touched:
            if not (prospective_reason or "").strip():
                raise AppError(
                    ErrorCode.VALIDATION_ERROR,
                    "启用 legal hold 时必须填写 legal_hold_reason", 422,
                )
            if prospective_until is not None and as_utc(prospective_until) <= self.now:
                raise AppError(
                    ErrorCode.VALIDATION_ERROR,
                    "legal_hold_until 必须晚于当前时间", 422,
                )
        for field, value in cleaned.items():
            if field == "legal_hold":
                if value and not row.legal_hold:
                    row.legal_hold_set_at = self.now
                    row.legal_hold_by = actor
                elif not value:
                    row.legal_hold_set_at = None
                    row.legal_hold_by = None
                row.legal_hold = value
            else:
                setattr(row, field, value)
        if row.legal_hold and hold_fields_touched:
            row.legal_hold_by = actor
            row.legal_hold_set_at = row.legal_hold_set_at or self.now
        row.updated_by = actor
        self.db.add(row)
        try:
            self.db.flush()
        except IntegrityError:
            # Concurrent first-time create: reload the winner row and re-apply the update.
            self.db.rollback()
            if created:
                return self.update_policy(tenant_id, data, actor=actor, request_id=request_id)
            raise
        self.db.refresh(row)
        after = serialize_policy(row, tenant_id, self.settings, self.now)
        write_runtime_audit(
            self.db,
            action="retention.policy.update",
            object_type="tenant_retention_policy",
            tenant_id=tenant_id,
            actor_type="human",
            actor_id=actor,
            object_id=str(tenant_id),
            before=None if created else before,
            after=after,
            request_id=request_id,
            result="ok",
            reason=after["legal_hold"]["reason"] if after["legal_hold"]["enabled"] else None,
        )
        self.db.commit()
        return after


def list_retention_runs(db: Session, *, limit: int = 20, offset: int = 0) -> dict[str, Any]:
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1 or limit > 200:
        raise AppError(ErrorCode.VALIDATION_ERROR, "limit 必须在 1..200 之间", 422)
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise AppError(ErrorCode.VALIDATION_ERROR, "offset 必须 >= 0", 422)
    query = db.query(RetentionRun)
    total = query.count()
    rows = query.order_by(RetentionRun.id.desc()).offset(offset).limit(limit).all()
    return {"items": [serialize_retention_run(row) for row in rows], "total": total}
_erik_seal = "d1tETUZdU1xAFBxXHRQGBAYCFFFGXV8UGRRcQEBERw4bG1FGXV8aTE1O"
