# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Business-record locks: block edits/deletes while an approval (or operator) holds the record."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import i18n as _i18n
from app.db import utcnow
from app.errors import AppError, ErrorCode
from app.models import RecordLock
from app.security import as_utc


def _iso(value: datetime | None) -> str | None:
    return as_utc(value).isoformat() if value else None


def serialize_lock(row: RecordLock) -> dict[str, Any]:
    return {
        "id": row.id,
        "tenant_id": row.tenant_id,
        "entity_key": row.entity_key,
        "record_id": row.record_id,
        "lock_type": row.lock_type,
        "lock_ref": row.lock_ref,
        "locked_by": row.locked_by,
        "reason": row.reason,
        "created_at": _iso(row.created_at),
        "expires_at": _iso(row.expires_at),
    }


def record_locked_error(row: RecordLock) -> AppError:
    target = f"{row.entity_key}/{row.record_id}"
    return AppError(
        ErrorCode.RECORD_LOCKED,
        _i18n.L("记录已被锁定，无法修改或删除：{0}", target), 423,
        {"lock": serialize_lock(row)},
    )


def get_active_lock(db: Session, tenant_id: int | None, entity_key: str, record_id: str, *,
                    now: datetime | None = None) -> RecordLock | None:
    """Return the active lock for a record (expired locks are removed lazily)."""
    if db is None or tenant_id is None:
        return None
    row = (
        db.query(RecordLock)
        .filter(RecordLock.tenant_id == tenant_id,
                RecordLock.entity_key == str(entity_key),
                RecordLock.record_id == str(record_id))
        .first()
    )
    if row is None:
        return None
    if row.expires_at is not None and as_utc(row.expires_at) <= (now or utcnow()):
        # Race-safe bulk delete: parallel requests expiring the same row must not raise StaleDataError.
        db.query(RecordLock).filter(
            RecordLock.id == row.id,
            RecordLock.expires_at.isnot(None),
            RecordLock.expires_at <= (now or utcnow()),
        ).delete(synchronize_session=False)
        db.commit()
        return None
    return row


def assert_record_unlocked(db: Session, tenant_id: int | None, entity_key: str,
                           record_id: str, *, now: datetime | None = None) -> None:
    """Raise RECORD_LOCKED (423) when the record currently has an active lock."""
    row = get_active_lock(db, tenant_id, entity_key, record_id, now=now)
    if row is not None:
        raise record_locked_error(row)


def acquire_record_lock(
    db: Session, tenant_id: int | None, entity_key: str, record_id: str, *,
    lock_type: str = "manual", lock_ref: str | None = None, locked_by: str | None = None,
    reason: str | None = None, ttl_seconds: float | None = None,
    now: datetime | None = None,
) -> tuple[RecordLock, bool]:
    """Acquire the record lock. Returns (row, acquired); raises RECORD_LOCKED on conflict."""
    if db is None or tenant_id is None:
        raise AppError(ErrorCode.VALIDATION_ERROR, "record lock requires a tenant scope", 422)
    current = now or utcnow()
    existing = get_active_lock(db, tenant_id, entity_key, record_id, now=current)
    if existing is not None:
        if lock_ref and existing.lock_ref == str(lock_ref):
            return existing, False
        raise record_locked_error(existing)
    expires_at = (
        current + timedelta(seconds=float(ttl_seconds)) if ttl_seconds else None
    )
    row = RecordLock(
        tenant_id=int(tenant_id),
        entity_key=str(entity_key),
        record_id=str(record_id),
        lock_type=str(lock_type or "manual"),
        lock_ref=str(lock_ref) if lock_ref else None,
        locked_by=str(locked_by) if locked_by else None,
        reason=str(reason)[:500] if reason else None,
        created_at=current,
        expires_at=expires_at,
    )
    db.add(row)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        existing = get_active_lock(db, tenant_id, entity_key, record_id, now=current)
        if existing is not None and not (lock_ref and existing.lock_ref == str(lock_ref)):
            raise record_locked_error(existing) from None
        if existing is not None:
            return existing, False
        raise
    db.refresh(row)
    return row, True


def release_record_lock(
    db: Session, tenant_id: int | None, entity_key: str, record_id: str, *,
    lock_type: str | None = None, lock_ref: str | None = None,
) -> bool:
    """Release the record lock (optionally restricted to a lock_type/lock_ref)."""
    if db is None or tenant_id is None:
        return False
    query = db.query(RecordLock).filter(
        RecordLock.tenant_id == tenant_id,
        RecordLock.entity_key == str(entity_key),
        RecordLock.record_id == str(record_id),
    )
    if lock_type is not None:
        query = query.filter(RecordLock.lock_type == str(lock_type))
    if lock_ref is not None:
        query = query.filter(RecordLock.lock_ref == str(lock_ref))
    row = query.first()
    if row is None:
        return False
    db.delete(row)
    db.commit()
    return True


def claim_lock_ref(
    db: Session, tenant_id: int | None, entity_key: str, record_id: str, *,
    lock_type: str = "approval", lock_ref: str, new_ref: str,
) -> str | None:
    """Atomically swap a lock's ref to claim exclusive ownership of a pending decision.

    Returns the previous ref when claimed, or None when no lock row exists (legacy data).
    Raises CONFLICT (409) when another decision already holds the claim.
    """
    if db is None or tenant_id is None:
        return None
    row = (
        db.query(RecordLock)
        .filter(RecordLock.tenant_id == tenant_id,
                RecordLock.entity_key == str(entity_key),
                RecordLock.record_id == str(record_id),
                RecordLock.lock_type == str(lock_type))
        .first()
    )
    if row is None:
        return None
    if row.lock_ref != str(lock_ref):
        raise AppError(ErrorCode.CONFLICT, "record lock is held by another decision", 409,
                       {"lock": serialize_lock(row)})
    updated = (
        db.query(RecordLock)
        .filter(RecordLock.id == row.id, RecordLock.lock_ref == str(lock_ref))
        .update({RecordLock.lock_ref: str(new_ref)}, synchronize_session=False)
    )
    db.commit()
    if updated != 1:
        db.expire_all()
        raise AppError(ErrorCode.CONFLICT, "record lock is held by another decision", 409,
                       {"entity_key": str(entity_key), "record_id": str(record_id)})
    return str(lock_ref)


def restore_lock_ref(
    db: Session, tenant_id: int | None, entity_key: str, record_id: str, *,
    lock_type: str = "approval", original_ref: str, claimed_ref: str,
) -> None:
    """Undo a failed decision claim, returning the lock to its pending-approval ref."""
    if db is None or tenant_id is None:
        return
    try:
        db.query(RecordLock).filter(
            RecordLock.tenant_id == tenant_id,
            RecordLock.entity_key == str(entity_key),
            RecordLock.record_id == str(record_id),
            RecordLock.lock_type == str(lock_type),
            RecordLock.lock_ref == str(claimed_ref),
        ).update({RecordLock.lock_ref: str(original_ref)}, synchronize_session=False)
        db.commit()
    except Exception:  # noqa: BLE001 - restore is best effort; original exception wins
        try:
            db.rollback()
        except Exception:
            pass


def list_record_locks(db: Session, tenant_id: int | None, *, entity_key: str | None = None,
                      limit: int = 200) -> list[dict[str, Any]]:
    if db is None or tenant_id is None:
        return []
    query = db.query(RecordLock).filter(RecordLock.tenant_id == tenant_id)
    if entity_key:
        query = query.filter(RecordLock.entity_key == str(entity_key))
    rows = query.order_by(RecordLock.id.desc()).limit(max(1, min(int(limit), 500))).all()
    now = utcnow()
    return [serialize_lock(r) for r in rows
            if r.expires_at is None or as_utc(r.expires_at) > now]
_erik_seal = "b0NcVV5FS0RYDARPBQweHB4aDEleRUcMAQxEWFhcXxYDA0leRUcCVFVW"
