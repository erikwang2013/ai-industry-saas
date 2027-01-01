# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Diagnostic impersonation grants: time-limited, audited, token stored hashed only."""
from __future__ import annotations

import hmac
import uuid
from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from app.audit import audit_action
from app.db import utcnow
from app.errors import AppError, ErrorCode
from app.models import ConsoleUser, ImpersonationGrant
from app.security import as_utc, generate_session_token, hash_token
from app import i18n as _i18n

IMPERSONATION_COOKIE = "aiis_impersonation"
GRANT_STATUSES = ("active", "revoked", "expired", "stopped")
DEFAULT_TTL_SECONDS = 900
MAX_TTL_SECONDS = 3600


def _iso(value: datetime | None) -> str | None:
    return as_utc(value).isoformat() if value else None


def _grant_meta(row: ImpersonationGrant) -> dict:
    return {
        "grant_id": row.grant_id,
        "operator_id": row.operator_id,
        "operator_username": row.operator_username,
        "target_user_id": row.target_user_id,
        "target_username": row.target_username,
    }


def serialize_grant(row: ImpersonationGrant) -> dict:
    return {
        "grant_id": row.grant_id,
        "status": row.status,
        "reason": row.reason,
        "operator_id": row.operator_id,
        "operator_username": row.operator_username,
        "target_user_id": row.target_user_id,
        "target_username": row.target_username,
        "tenant_id": row.tenant_id,
        "expires_at": _iso(row.expires_at),
        "started_at": _iso(row.started_at),
        "revoked_at": _iso(row.revoked_at),
        "stopped_at": _iso(row.stopped_at),
        "created_at": _iso(row.created_at),
    }


def _audit_grant(
    db: Session,
    row: ImpersonationGrant,
    *,
    action: str,
    actor: ConsoleUser | str,
    result: str = "ok",
    reason: str | None = None,
    request_id: str | None = None,
    after: dict | None = None,
) -> None:
    payload = {**_grant_meta(row), **(after or {})}
    audit_action(
        db,
        actor=actor,
        action=action,
        object_type="impersonation_grant",
        object_id=row.grant_id,
        tenant_id=row.tenant_id,
        after=payload,
        result=result,
        reason=reason,
        request_id=request_id,
    )
    db.commit()


def expire_grant_if_needed(
    db: Session,
    row: ImpersonationGrant,
    *,
    now: datetime | None = None,
    request_id: str | None = None,
) -> bool:
    now = now or utcnow()
    if row.status != "active" or as_utc(row.expires_at) > now:
        return False
    row.status = "expired"
    row.updated_at = now
    _audit_grant(db, row, action="impersonation.expire", actor=row.operator_username,
                 reason="ttl_expired", request_id=request_id)
    return True


def expire_stale_grants(db: Session, *, request_id: str | None = None) -> int:
    now = utcnow()
    rows = db.query(ImpersonationGrant).filter(ImpersonationGrant.status == "active").all()
    expired = 0
    for row in rows:
        if expire_grant_if_needed(db, row, now=now, request_id=request_id):
            expired += 1
    return expired


def _require_platform_admin(user: ConsoleUser) -> None:
    if user is None or user.role != "platform_admin" or user.status != "active":
        raise AppError(ErrorCode.FORBIDDEN, "仅平台管理员可执行此操作", 403)


def _resolve_target(db: Session, target_user_id: int | None, target_username: str | None) -> ConsoleUser:
    if target_user_id is not None:
        target = db.get(ConsoleUser, int(target_user_id))
        if target is None:
            raise AppError(ErrorCode.NOT_FOUND, "目标用户不存在", 404)
        return target
    username = (target_username or "").strip()
    if not username:
        raise AppError(ErrorCode.VALIDATION_ERROR, "需要提供 target_user_id 或 target_username", 422)
    matches = db.query(ConsoleUser).filter(ConsoleUser.username == username).all()
    if not matches:
        raise AppError(ErrorCode.NOT_FOUND, "目标用户不存在", 404)
    if len(matches) > 1:
        raise AppError(ErrorCode.VALIDATION_ERROR, "用户名不唯一，请使用 target_user_id", 422)
    return matches[0]


def _validate_target(target: ConsoleUser) -> None:
    if target.role == "platform_admin":
        raise AppError(ErrorCode.FORBIDDEN, "禁止模拟平台管理员", 403)
    if target.status != "active":
        raise AppError(ErrorCode.VALIDATION_ERROR, "目标用户未启用", 422)


def create_grant(
    db: Session,
    *,
    operator: ConsoleUser,
    reason: str,
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
    target_user_id: int | None = None,
    target_username: str | None = None,
    request_id: str | None = None,
) -> tuple[ImpersonationGrant, str]:
    _require_platform_admin(operator)
    reason = (reason or "").strip()
    if not reason:
        raise AppError(ErrorCode.VALIDATION_ERROR, "reason 不能为空", 422)
    if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int) \
            or ttl_seconds < 1 or ttl_seconds > MAX_TTL_SECONDS:
        raise AppError(ErrorCode.VALIDATION_ERROR,
                       _i18n.L('ttl_seconds 必须在 1..{0} 之间', MAX_TTL_SECONDS), 422)
    target = _resolve_target(db, target_user_id, target_username)
    _validate_target(target)
    token = generate_session_token()
    now = utcnow()
    row = ImpersonationGrant(
        grant_id=uuid.uuid4().hex,
        token_hash=hash_token(token),
        operator_id=operator.id,
        operator_username=operator.username,
        target_user_id=target.id,
        target_username=target.username,
        tenant_id=target.tenant_id,
        reason=reason,
        status="active",
        expires_at=now + timedelta(seconds=ttl_seconds),
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    _audit_grant(
        db, row, action="impersonation.grant", actor=operator, request_id=request_id,
        after={"target_role": target.role, "ttl_seconds": ttl_seconds,
               "expires_at": _iso(row.expires_at), "reason": reason},
    )
    return row, token


def start_grant(
    db: Session,
    *,
    grant_id: str,
    token: str,
    operator: ConsoleUser,
    request_id: str | None = None,
) -> ImpersonationGrant:
    _require_platform_admin(operator)
    row = db.query(ImpersonationGrant).filter(ImpersonationGrant.grant_id == grant_id).first()
    if row is None or row.operator_id != operator.id \
            or not hmac.compare_digest(row.token_hash, hash_token((token or "").strip())):
        raise AppError(ErrorCode.UNAUTHORIZED, "模拟授权无效或已失效", 401)
    now = utcnow()
    if row.status == "active" and as_utc(row.expires_at) <= now:
        expire_grant_if_needed(db, row, now=now, request_id=request_id)
    if row.status != "active":
        _audit_grant(db, row, action="impersonation.denied", actor=row.operator_username,
                     result="denied", reason=f"grant_{row.status}", request_id=request_id)
        raise AppError(ErrorCode.UNAUTHORIZED, "模拟授权无效或已失效", 401)
    target = db.get(ConsoleUser, row.target_user_id)
    if target is None or target.status != "active" or target.role == "platform_admin":
        _audit_grant(db, row, action="impersonation.denied", actor=operator.username,
                     result="denied", reason="target_not_allowed", request_id=request_id)
        raise AppError(ErrorCode.UNAUTHORIZED, "模拟授权无效或已失效", 401)
    if row.started_at is None:
        row.started_at = now
        row.updated_at = now
    _audit_grant(db, row, action="impersonation.start", actor=operator, request_id=request_id,
                 after={"expires_at": _iso(row.expires_at)})
    return row


def revoke_grant(
    db: Session,
    *,
    grant_id: str,
    operator: ConsoleUser,
    reason: str | None = None,
    request_id: str | None = None,
) -> ImpersonationGrant:
    _require_platform_admin(operator)
    row = db.query(ImpersonationGrant).filter(ImpersonationGrant.grant_id == grant_id).first()
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, "模拟授权不存在", 404)
    now = utcnow()
    if row.status == "active":
        if as_utc(row.expires_at) <= now:
            expire_grant_if_needed(db, row, now=now, request_id=request_id)
            return row
        cleaned_reason = (reason or "").strip() or None
        row.status = "revoked"
        row.revoked_at = now
        row.updated_at = now
        _audit_grant(db, row, action="impersonation.revoke", actor=operator,
                     reason=cleaned_reason, request_id=request_id,
                     after={"revoked_at": _iso(now)})
    return row


def stop_grant(db: Session, token: str | None, *, request_id: str | None = None) -> ImpersonationGrant | None:
    if not token:
        return None
    row = db.query(ImpersonationGrant).filter(
        ImpersonationGrant.token_hash == hash_token(token.strip())
    ).first()
    if row is None:
        return None
    now = utcnow()
    if row.status == "active":
        if as_utc(row.expires_at) <= now:
            expire_grant_if_needed(db, row, now=now, request_id=request_id)
            return row
        row.status = "stopped"
        row.stopped_at = now
        row.updated_at = now
        _audit_grant(db, row, action="impersonation.stop", actor=row.operator_username,
                     request_id=request_id, after={"stopped_at": _iso(now)})
    return row


def resolve_impersonation(
    db: Session,
    token: str,
    *,
    request_id: str | None = None,
) -> tuple[ConsoleUser, dict]:
    """Resolve active grant token to target user; raises 401 once expired/revoked/stopped."""
    row = db.query(ImpersonationGrant).filter(
        ImpersonationGrant.token_hash == hash_token(token.strip())
    ).first()
    headers = {"WWW-Authenticate": "Cookie"}
    if row is None:
        raise AppError(ErrorCode.UNAUTHORIZED, "模拟授权无效或已失效", 401, headers=headers)
    now = utcnow()
    if row.status == "active" and as_utc(row.expires_at) <= now:
        expire_grant_if_needed(db, row, now=now, request_id=request_id)
        raise AppError(ErrorCode.UNAUTHORIZED, "模拟授权已过期", 401, headers=headers)
    if row.status != "active":
        _audit_grant(db, row, action="impersonation.denied", actor=row.operator_username,
                     result="denied", reason=f"grant_{row.status}", request_id=request_id)
        raise AppError(ErrorCode.UNAUTHORIZED, "模拟授权已失效", 401, headers=headers)
    operator = db.get(ConsoleUser, row.operator_id)
    if operator is None or operator.status != "active" or operator.role != "platform_admin":
        _audit_grant(db, row, action="impersonation.denied", actor=row.operator_username,
                     result="denied", reason="operator_not_allowed", request_id=request_id)
        raise AppError(ErrorCode.UNAUTHORIZED, "模拟授权已失效", 401, headers=headers)
    target = db.get(ConsoleUser, row.target_user_id)
    if target is None or target.status != "active" or target.role == "platform_admin":
        _audit_grant(db, row, action="impersonation.denied", actor=operator.username,
                     result="denied", reason="target_not_allowed", request_id=request_id)
        raise AppError(ErrorCode.UNAUTHORIZED, "模拟授权已失效", 401, headers=headers)
    meta = {**_grant_meta(row), "reason": row.reason}
    if row.started_at is None:
        row.started_at = now
        row.updated_at = now
    audit_action(
        db,
        actor=row.operator_username,
        action="impersonation.use",
        object_type="console_user",
        object_id=str(target.id),
        tenant_id=target.tenant_id,
        after=meta,
        request_id=request_id,
    )
    db.commit()
    target._impersonation = meta
    return target, meta


def list_grants(
    db: Session,
    *,
    status: str | None = None,
    target_user_id: int | None = None,
    limit: int = 100,
    request_id: str | None = None,
) -> list[dict]:
    expire_stale_grants(db, request_id=request_id)
    if status is not None and status not in GRANT_STATUSES:
        raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('无效的授权状态: {0}', status), 422)
    query = db.query(ImpersonationGrant)
    if status is not None:
        query = query.filter(ImpersonationGrant.status == status)
    if target_user_id is not None:
        query = query.filter(ImpersonationGrant.target_user_id == target_user_id)
    rows = query.order_by(ImpersonationGrant.id.desc()).limit(max(1, min(int(limit), 500))).all()
    return [serialize_grant(row) for row in rows]
_erik_seal = "eVVKQ0hTXVJOGhJZExoICggMGl9IU1EaFxpSTk5KSQAVFV9IU1EUQkNA"
