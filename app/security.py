# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Password hashing, session tokens and login lockout helpers."""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import secrets
import struct
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlencode

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import Settings
from app.db import utcnow
from app.errors import AppError, ErrorCode
from app.models import ConsoleSession, ConsoleUser
from app import i18n as _i18n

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
            ErrorCode.VALIDATION_ERROR, _i18n.L('密码至少 {0} 位', MIN_PASSWORD_LENGTH), 422,
        )
    if len(password) > MAX_PASSWORD_LENGTH:
        raise AppError(
            ErrorCode.VALIDATION_ERROR, _i18n.L('密码不能超过 {0} 位', MAX_PASSWORD_LENGTH), 422,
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
    try:
        db.commit()
    except IntegrityError:
        # Another replica created the bootstrap admin concurrently.
        db.rollback()
        return None
    db.refresh(user)
    return user


# --- TOTP MFA (RFC 6238, stdlib only) ---
TOTP_DIGITS = 6
TOTP_PERIOD_SECONDS = 30
TOTP_WINDOW_STEPS = 1
TOTP_SECRET_BYTES = 20
RECOVERY_CODE_COUNT = 8
RECOVERY_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
RECOVERY_CODE_RAW_LENGTH = 10


def _epoch_seconds(value: datetime | float | int | None) -> float:
    if value is None:
        return time.time()
    if isinstance(value, datetime):
        return as_utc(value).timestamp()
    return float(value)


def generate_totp_secret() -> str:
    return base64.b32encode(secrets.token_bytes(TOTP_SECRET_BYTES)).decode("ascii").rstrip("=")


def decode_totp_secret(secret: str) -> bytes:
    if not isinstance(secret, str):
        raise ValueError("invalid TOTP secret")
    raw = "".join(secret.split()).upper()
    if not raw:
        raise ValueError("invalid TOTP secret")
    raw += "=" * (-len(raw) % 8)
    try:
        decoded = base64.b32decode(raw, casefold=True)
    except (ValueError, TypeError, binascii.Error) as exc:
        raise ValueError("invalid TOTP secret") from exc
    if not decoded:
        raise ValueError("invalid TOTP secret")
    return decoded


def totp_time_step(for_time: datetime | float | int | None = None, period: int = TOTP_PERIOD_SECONDS) -> int:
    return int(_epoch_seconds(for_time) // period)


def _hotp(secret: bytes, counter: int, digits: int = TOTP_DIGITS) -> str:
    digest = hmac.new(secret, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    binary = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return f"{binary % (10 ** digits):0{digits}d}"


def totp_code(
    secret: str,
    for_time: datetime | float | int | None = None,
    *,
    period: int = TOTP_PERIOD_SECONDS,
    digits: int = TOTP_DIGITS,
    step_offset: int = 0,
) -> str:
    key = decode_totp_secret(secret)
    step = totp_time_step(for_time, period) + step_offset
    return _hotp(key, step, digits)


def verify_totp_step(
    secret: str,
    code: str,
    *,
    now: datetime | float | int | None = None,
    window: int = TOTP_WINDOW_STEPS,
    period: int = TOTP_PERIOD_SECONDS,
    digits: int = TOTP_DIGITS,
) -> int | None:
    """Return the matched counter step within +/-window, or None."""
    if not isinstance(code, str):
        return None
    candidate = "".join(code.split())
    if len(candidate) != digits or not candidate.isdigit():
        return None
    try:
        key = decode_totp_secret(secret)
    except ValueError:
        return None
    current = totp_time_step(now, period)
    for offset in range(-window, window + 1):
        step = current + offset
        if step < 0:
            continue
        if hmac.compare_digest(_hotp(key, step, digits), candidate):
            return step
    return None


def verify_totp(
    secret: str,
    code: str,
    *,
    now: datetime | float | int | None = None,
    window: int = TOTP_WINDOW_STEPS,
    period: int = TOTP_PERIOD_SECONDS,
    digits: int = TOTP_DIGITS,
) -> bool:
    return verify_totp_step(
        secret, code, now=now, window=window, period=period, digits=digits,
    ) is not None


def build_otpauth_uri(secret: str, account_name: str, issuer: str) -> str:
    label = quote(f"{issuer}:{account_name}", safe=":")
    query = urlencode({
        "secret": secret,
        "issuer": issuer,
        "algorithm": "SHA1",
        "digits": TOTP_DIGITS,
        "period": TOTP_PERIOD_SECONDS,
    })
    return f"otpauth://totp/{label}?{query}"


def normalize_recovery_code(code: str) -> str:
    return "".join(ch for ch in str(code or "").upper() if ch.isalnum())


def generate_recovery_code() -> str:
    raw = "".join(secrets.choice(RECOVERY_CODE_ALPHABET) for _ in range(RECOVERY_CODE_RAW_LENGTH))
    return f"{raw[:5]}-{raw[5:]}"


def generate_recovery_codes(count: int = RECOVERY_CODE_COUNT) -> list[str]:
    return [generate_recovery_code() for _ in range(count)]


def hash_recovery_code(code: str) -> str:
    return hashlib.sha256(normalize_recovery_code(code).encode("utf-8")).hexdigest()


def verify_recovery_code(code: str, stored_hash: str) -> bool:
    normalized = normalize_recovery_code(code)
    if not normalized or not isinstance(stored_hash, str):
        return False
    return hmac.compare_digest(hash_recovery_code(normalized), stored_hash)
_erik_seal = "ORUKAwgTHRIOWlIZU1pISkhMWh8IExFaV1oSDg4KCUBVVR8IExFUAgMA"
