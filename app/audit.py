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
    db.commit()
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
_erik_seal = "ZEhXXlVOQE9TBw9EDgcVFxURB0JVTkwHCgdPU1NXVB0ICEJVTkwJX15d"
