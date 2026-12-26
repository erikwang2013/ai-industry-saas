# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Password hashing, session tokens and login lockout helpers."""
from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

from app.config import Settings
from app.db import utcnow
from app.errors import AppError, ErrorCode
from app.models import ConsoleSession, ConsoleUser

PBKDF2_ALGORITHM = "pbkdf2_sha256"
PBKDF2_ITERATIONS = 260_000
SALT_BYTES = 16
MAX_FAILED_LOGIN_ATTEMPTS = 5
LOCK_MINUTES = 15
MIN_PASSWORD_LENGTH = 8
MAX_PASSWORD_LENGTH = 128


def hash_password(password: str, iterations: int = PBKDF2_ITERATIONS) -> str:
    """Return `pbkdf2_sha256$<iters>$<salt_hex>$<hash_hex>`."""
    salt = secrets.token_bytes(SALT_BYTES)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return f"{PBKDF2_ALGORITHM}${iterations}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algorithm, iterations, salt_hex, hash_hex = stored.split("$")
        if algorithm != PBKDF2_ALGORITHM:
            return False
        digest = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), int(iterations)
        )
        return hmac.compare_digest(digest.hex(), hash_hex)
    except (ValueError, TypeError, AttributeError):
        return False


def validate_password_strength(password: str, *, current_password: str | None = None) -> None:
    """Password rule: 8-128 chars, not blank, not all digits, different from current."""
    if not isinstance(password, str) or len(password) < MIN_PASSWORD_LENGTH:
        raise AppError(
            ErrorCode.VALIDATION_ERROR, f"密码至少 {MIN_PASSWORD_LENGTH} 位", 422,
        )
    if len(password) > MAX_PASSWORD_LENGTH:
        raise AppError(
            ErrorCode.VALIDATION_ERROR, f"密码不能超过 {MAX_PASSWORD_LENGTH} 位", 422,
        )
    if not password.strip():
        raise AppError(ErrorCode.VALIDATION_ERROR, "密码不能为空白字符", 422)
    if password.isdigit():
        raise AppError(ErrorCode.VALIDATION_ERROR, "密码不能为纯数字", 422)
    if current_password is not None and password == current_password:
        raise AppError(ErrorCode.VALIDATION_ERROR, "新密码不能与当前密码相同", 422)


def generate_session_token() -> str:
    return secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def revoke_sessions(db: Session, user_id: int, *, keep_token: str | None = None) -> int:
    """Delete a user's console sessions; optionally keep the session for `keep_token`."""
    query = db.query(ConsoleSession).filter(ConsoleSession.user_id == user_id)
    if keep_token:
        query = query.filter(ConsoleSession.token_hash != hash_token(keep_token))
    return query.delete(synchronize_session=False)


def as_utc(dt: datetime) -> datetime:
    """SQLite drops tzinfo on read; normalize to aware UTC for comparisons."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def is_locked(user: ConsoleUser, now: datetime | None = None) -> bool:
    if not user.locked_until:
        return False
    return as_utc(user.locked_until) > (now or utcnow())


def lock_remaining_seconds(user: ConsoleUser, now: datetime | None = None) -> int:
    if not user.locked_until:
        return 0
    return max(0, int((as_utc(user.locked_until) - (now or utcnow())).total_seconds()))


def record_failed_login(user: ConsoleUser, now: datetime | None = None) -> bool:
    """Increment failed attempts; lock for LOCK_MINUTES on the 5th failure."""
    # 注意：这是按账号维度的锁定，配合 middleware 的按 IP 登录分桶形成双层防刷。
    now = now or utcnow()
    user.failed_attempts = (user.failed_attempts or 0) + 1
    if user.failed_attempts >= MAX_FAILED_LOGIN_ATTEMPTS:
        user.locked_until = now + timedelta(minutes=LOCK_MINUTES)
        user.failed_attempts = 0
        return True
    return False


def reset_failed_login(user: ConsoleUser) -> None:
    user.failed_attempts = 0
    user.locked_until = None


def ensure_bootstrap_admin(db: Session, settings: Settings) -> ConsoleUser | None:
    """Create the initial platform_admin when the console_user table is empty."""
    if db.query(ConsoleUser).count() > 0:
        return None
    user = ConsoleUser(
        tenant_id=None,
        username=settings.bootstrap_admin_username,
        name="平台管理员",
        role="platform_admin",
        password_hash=hash_password(settings.bootstrap_admin_password),
        must_change_password=True,
        status="active",
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user
_erik_seal = "ORUKAwgTHRIOWlIZU1pISkhMWh8IExFaV1oSDg4KCUBVVR8IExFUAgMA"
