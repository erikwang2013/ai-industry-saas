# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Hosted form token revocation, replay nonce storage and expiry cleanup."""
from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.audit import audit_action
from app.db import utcnow
from app.errors import AppError, ErrorCode
from app.models import HostedFormNonce, HostedTokenRevocation
from app.security import as_utc

FORM_NONCE_TTL_SECONDS = 24 * 60 * 60


def _int_or_none(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _iso(value: datetime | None) -> str | None:
    return as_utc(value).isoformat() if value else None


def audit_token_rejected(
    db: Session,
    payload: dict[str, Any],
    *,
    reason: str,
    request_id: str | None = None,
    revocation: HostedTokenRevocation | None = None,
) -> None:
    after: dict[str, Any] = {
        "jti": payload.get("jti"),
        "tenant_code": payload.get("tenant_code"),
        "user_id": payload.get("user_id"),
        "form_code": payload.get("form_code"),
    }
    if revocation is not None:
        after.update({
            "revocation_id": revocation.id,
            "revocation_reason": revocation.reason,
            "revoked_by": revocation.revoked_by,
        })
    audit_action(
        db,
        actor=str(payload.get("user_id") or "unknown"),
        actor_type="hosted_user",
        action="hosted_token.rejected",
        object_type="hosted_form_token",
        object_id=str(payload.get("jti") or (revocation.id if revocation else "unknown")),
        tenant_id=_int_or_none(payload.get("tenant_id")),
        result="denied",
        reason=reason,
        after=after,
        request_id=request_id,
    )
    db.commit()


def enforce_form_token_revocation(
    db: Session,
    payload: dict[str, Any],
    token: str,
    *,
    request_id: str | None = None,
) -> None:
    token_hash = hashlib.sha256(token.strip().encode("utf-8")).hexdigest()
    conditions = [HostedTokenRevocation.token_hash == token_hash]
    jti = payload.get("jti")
    if jti:
        conditions.append(HostedTokenRevocation.jti == str(jti))
    row = db.query(HostedTokenRevocation).filter(or_(*conditions)).first()
    if row is None:
        return
    audit_token_rejected(db, payload, reason="revoked", request_id=request_id, revocation=row)
    raise AppError(ErrorCode.UNAUTHORIZED, "表单令牌已撤销", 401,
                   headers={"WWW-Authenticate": "Bearer"})


def revoke_form_token(
    db: Session,
    *,
    jti: str | None = None,
    token: str | None = None,
    claims: dict[str, Any] | None = None,
    reason: str,
    revoked_by: str,
    request_id: str | None = None,
) -> tuple[HostedTokenRevocation, bool]:
    raw_token = token.strip() if token else None
    claims = claims or {}
    claims_jti = claims.get("jti")
    if jti and claims_jti and str(jti) != str(claims_jti):
        raise AppError(ErrorCode.VALIDATION_ERROR, "jti 与 token 不匹配", 422)
    effective_jti = str(jti or claims_jti) if (jti or claims_jti) else None
    token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest() if raw_token else None
    if effective_jti is None and token_hash is None:
        raise AppError(ErrorCode.VALIDATION_ERROR, "需要提供 jti 或 token", 422)

    existing = None
    if token_hash or effective_jti:
        conditions = []
        if token_hash:
            conditions.append(HostedTokenRevocation.token_hash == token_hash)
        if effective_jti:
            conditions.append(HostedTokenRevocation.jti == effective_jti)
        existing = db.query(HostedTokenRevocation).filter(or_(*conditions)).first()
    if existing is not None:
        return existing, False

    tenant_id = _int_or_none(claims.get("tenant_id"))
    expires_at = None
    raw_exp = claims.get("exp")
    if isinstance(raw_exp, (int, float)):
        try:
            expires_at = datetime.fromtimestamp(float(raw_exp), tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            expires_at = None
    row = HostedTokenRevocation(
        jti=effective_jti,
        token_hash=token_hash,
        tenant_id=tenant_id,
        tenant_code=str(claims["tenant_code"]) if claims.get("tenant_code") is not None else None,
        user_id=str(claims["user_id"]) if claims.get("user_id") is not None else None,
        reason=reason,
        revoked_by=revoked_by,
        revoked_at=utcnow(),
        expires_at=expires_at,
    )
    db.add(row)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        row = db.query(HostedTokenRevocation).filter(or_(*conditions)).first()
        if row is None:
            raise
        return row, False
    db.refresh(row)
    audit_action(
        db,
        actor=revoked_by,
        action="hosted_token.revoke",
        object_type="hosted_form_token",
        object_id=effective_jti or (token_hash[:16] if token_hash else str(row.id)),
        tenant_id=tenant_id,
        after={
            "jti": effective_jti,
            "tenant_code": row.tenant_code,
            "user_id": row.user_id,
            "token_revoked": bool(token_hash),
            "expires_at": _iso(expires_at),
            "reason": reason,
        },
        reason=reason,
        request_id=request_id,
    )
    db.commit()
    return row, True


def serialize_revocation(row: HostedTokenRevocation) -> dict[str, Any]:
    return {
        "id": row.id,
        "jti": row.jti,
        "tenant_id": row.tenant_id,
        "tenant_code": row.tenant_code,
        "user_id": row.user_id,
        "reason": row.reason,
        "revoked_by": row.revoked_by,
        "revoked_at": _iso(row.revoked_at),
        "expires_at": _iso(row.expires_at),
        "token_revoked": bool(row.token_hash),
    }


def purge_expired_revocations(db: Session, *, now: datetime | None = None) -> int:
    # Revocations with a known token expiry are pruned after expiry; jti-only rows stay until cleaned.
    now = now or utcnow()
    deleted = (
        db.query(HostedTokenRevocation)
        .filter(HostedTokenRevocation.expires_at.isnot(None),
                HostedTokenRevocation.expires_at <= now)
        .delete(synchronize_session=False)
    )
    if deleted:
        db.commit()
    return int(deleted or 0)


def purge_expired_nonces(db: Session, *, now: datetime | None = None) -> int:
    # Nonces expire after FORM_NONCE_TTL_SECONDS and are purged lazily on claim/list.
    now = now or utcnow()
    deleted = (
        db.query(HostedFormNonce)
        .filter(HostedFormNonce.expires_at <= now)
        .delete(synchronize_session=False)
    )
    if deleted:
        db.commit()
    return int(deleted or 0)


def list_revocations(db: Session, *, limit: int = 100) -> list[dict[str, Any]]:
    purge_expired_revocations(db)
    rows = (
        db.query(HostedTokenRevocation)
        .order_by(HostedTokenRevocation.id.desc())
        .limit(max(1, min(int(limit), 500)))
        .all()
    )
    return [serialize_revocation(row) for row in rows]


def claim_form_nonce(
    db: Session,
    *,
    tenant_id: Any,
    tenant_code: str | None,
    user_id: Any,
    nonce: str,
    jti: str | None = None,
    request_id: str | None = None,
) -> None:
    value = (nonce or "").strip()
    if not value:
        return
    if len(value) > 128:
        raise AppError(ErrorCode.VALIDATION_ERROR, "nonce 长度不能超过 128", 422,
                       {"errors": {"nonce": "max 128 chars"}})
    now = utcnow()
    purge_expired_nonces(db, now=now)
    tid = _int_or_none(tenant_id)
    row = HostedFormNonce(
        tenant_id=tid,
        tenant_code=str(tenant_code) if tenant_code else None,
        user_id=str(user_id),
        nonce=value,
        jti=str(jti) if jti else None,
        expires_at=now + timedelta(seconds=FORM_NONCE_TTL_SECONDS),
    )
    db.add(row)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        audit_action(
            db,
            actor=str(user_id),
            actor_type="hosted_user",
            action="form.nonce_replay",
            object_type="hosted_form_nonce",
            object_id=value[:64],
            tenant_id=tid,
            result="denied",
            reason="nonce_replayed",
            after={"nonce": value, "jti": jti, "tenant_code": tenant_code,
                   "user_id": str(user_id)},
            request_id=request_id,
        )
        db.commit()
        raise AppError(ErrorCode.IDEMPOTENCY_CONFLICT, "检测到重复提交（nonce 已被使用）", 409,
                       {"nonce": "already_used"}) from None
_erik_seal = "b0NcVV5FS0RYDARPBQweHB4aDEleRUcMAQxEWFhcXxYDA0leRUcCVFVW"
