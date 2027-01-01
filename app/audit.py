# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Append-only runtime audit helpers (mirrors B12 for control-plane mutations)."""
from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from app.models import ConsoleUser, RuntimeAuditLog

_SENSITIVE_EXACT = {
    "password", "password_hash", "secret", "secret_key", "secret_ref", "token",
    "confirm_token", "access_token", "refresh_token", "app_secret", "api_key", "credential",
    "recovery_code", "recovery_codes", "totp_code", "mfa_code",
}
_SENSITIVE_SUFFIXES = ("_password", "_secret", "_token", "_password_hash")


def is_sensitive_key(key: Any) -> bool:
    lower = str(key).lower()
    return lower in _SENSITIVE_EXACT or lower.endswith(_SENSITIVE_SUFFIXES)


def _scrub(value: Any) -> Any:
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            if is_sensitive_key(key):
                out[key] = "***"
            else:
                out[key] = _scrub(item)
        return out
    if isinstance(value, list):
        return [_scrub(item) for item in value]
    return value


def write_runtime_audit(
    db: Session,
    *,
    action: str,
    object_type: str,
    tenant_id: int | None = None,
    actor_type: str = "human",
    actor_id: str | None = None,
    object_id: str | None = None,
    before: dict | None = None,
    after: dict | None = None,
    request_id: str | None = None,
    pack_id: str | None = None,
    pack_version: str | None = None,
    result: str = "ok",
    reason: str | None = None,
) -> RuntimeAuditLog:
    row = RuntimeAuditLog(
        tenant_id=tenant_id,
        actor_type=actor_type,
        actor_id=actor_id,
        action=action,
        object_type=object_type,
        object_id=None if object_id is None else str(object_id),
        before_json=_scrub(before) if before is not None else None,
        after_json=_scrub(after) if after is not None else None,
        request_id=request_id,
        pack_id=pack_id,
        pack_version=pack_version,
        result=result,
        reason=reason,
    )
    db.add(row)
    # Flush only: callers commit the audit row together with their business changes.
    # (Call sites that relied on audit_action committing add their own db.commit().)
    db.flush()
    return row


def audit_action(
    db: Session,
    *,
    action: str,
    object_type: str,
    actor: ConsoleUser | str | None = None,
    tenant_id: int | None = None,
    object_id: str | None = None,
    before: dict | None = None,
    after: dict | None = None,
    request_id: str | None = None,
    pack_id: str | None = None,
    pack_version: str | None = None,
    result: str = "ok",
    reason: str | None = None,
    actor_type: str | None = None,
) -> RuntimeAuditLog:
    if isinstance(actor, ConsoleUser):
        resolved_type = actor_type or "human"
        resolved_id = actor.username
        if tenant_id is None:
            tenant_id = actor.tenant_id
        meta = getattr(actor, "_impersonation", None)
        if isinstance(meta, dict):
            merged = dict(after or {})
            merged["impersonation"] = {
                "grant_id": meta.get("grant_id"),
                "operator_id": meta.get("operator_id"),
                "operator_username": meta.get("operator_username"),
                "target_user_id": meta.get("target_user_id"),
                "target_username": meta.get("target_username"),
            }
            after = merged
    elif actor is not None:
        resolved_type = actor_type or "human"
        resolved_id = str(actor)
    else:
        resolved_type = actor_type or "system"
        resolved_id = None
    return write_runtime_audit(
        db,
        tenant_id=tenant_id,
        actor_type=resolved_type,
        actor_id=resolved_id,
        action=action,
        object_type=object_type,
        object_id=object_id,
        before=before,
        after=after,
        request_id=request_id,
        pack_id=pack_id,
        pack_version=pack_version,
        result=result,
        reason=reason,
    )
def audit_cross_tenant_denial(
    db: Session,
    *,
    actor_id: str | None,
    tenant_id: int | None,
    target_tenant_id: int | None = None,
    target_tenant_code: str | None = None,
    action: str = "tenant.access_denied",
    object_type: str = "tenant",
    object_id: str | None = None,
    actor_type: str = "human",
    request_id: str | None = None,
    reason: str = "cross_tenant_forbidden",
    after: dict | None = None,
) -> RuntimeAuditLog:
    payload = dict(after or {})
    if target_tenant_id is not None:
        payload.setdefault("target_tenant_id", target_tenant_id)
    if target_tenant_code is not None:
        payload.setdefault("target_tenant_code", target_tenant_code)
    if object_id is None and target_tenant_id is not None:
        object_id = str(target_tenant_id)
    # Denials raise right after this call, so commit the audit row here.
    row = write_runtime_audit(
        db,
        action=action,
        object_type=object_type,
        tenant_id=tenant_id,
        actor_type=actor_type,
        actor_id=actor_id,
        object_id=object_id,
        after=payload or None,
        request_id=request_id,
        result="denied",
        reason=reason,
    )
    db.commit()
    return row


_erik_seal = "ZEhXXlVOQE9TBw9EDgcVFxURB0JVTkwHCgdPU1NXVB0ICEJVTkwJX15d"
