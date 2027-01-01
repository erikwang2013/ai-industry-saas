# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""TOTP MFA service: setup/enable/disable, recovery codes, login challenges."""
from __future__ import annotations

from datetime import timedelta

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.audit import audit_action
from app.config import Settings
from app.db import utcnow
from app.errors import AppError, ErrorCode
from app.models import ConsoleSession, ConsoleUser, MfaChallenge, MfaRecoveryCode
from app.security import (
    TOTP_DIGITS, TOTP_PERIOD_SECONDS, as_utc, build_otpauth_uri,
    generate_recovery_codes, generate_session_token, generate_totp_secret,
    hash_recovery_code, hash_token, reset_failed_login, revoke_sessions,
    verify_password, verify_recovery_code, verify_totp_step,
)


def _issuer(settings: Settings) -> str:
    return (settings.mfa_issuer or settings.app_name or "ai-industry-saas").strip()


def _reject_impersonation(user: ConsoleUser) -> None:
    """Never allow MFA changes while operating under an impersonation grant."""
    if getattr(user, "_impersonation", None):
        raise AppError(ErrorCode.FORBIDDEN, "模拟登录状态下不能管理 MFA", 403)


def mfa_status(db: Session, user: ConsoleUser) -> dict:
    remaining = (
        db.query(MfaRecoveryCode)
        .filter(MfaRecoveryCode.user_id == user.id, MfaRecoveryCode.used_at.is_(None))
        .count()
    )
    enabled = bool(user.mfa_enabled)
    return {
        "mfa_enabled": enabled,
        "enabled": enabled,
        "pending": bool(user.mfa_pending_secret) and not enabled,
        "remaining_recovery_codes": remaining,
        "methods": ["totp", "recovery_code"] if enabled else [],
    }


def setup_payload(settings: Settings, user: ConsoleUser, secret: str) -> dict:
    issuer = _issuer(settings)
    uri = build_otpauth_uri(secret, user.username, issuer)
    return {
        "secret": secret,
        "otpauth_uri": uri,
        "issuer": issuer,
        "account_name": user.username,
        "digits": TOTP_DIGITS,
        "period": TOTP_PERIOD_SECONDS,
    }


def begin_mfa_setup(
    db: Session, user: ConsoleUser, settings: Settings, *, request_id: str | None = None,
) -> dict:
    _reject_impersonation(user)
    if user.mfa_enabled:
        raise AppError(ErrorCode.CONFLICT, "MFA 已开启，如需更换请先关闭或重绑", 409)
    secret = generate_totp_secret()
    user.mfa_pending_secret = secret
    db.flush()
    audit_action(
        db, actor=user, action="auth.mfa.setup", object_type="console_user",
        object_id=str(user.id), tenant_id=user.tenant_id,
        after={"stage": "pending"}, request_id=request_id,
    )
    db.commit()
    return {**setup_payload(settings, user, secret), "status": mfa_status(db, user)}


def _replace_recovery_codes(db: Session, user: ConsoleUser) -> list[str]:
    db.query(MfaRecoveryCode).filter(MfaRecoveryCode.user_id == user.id).delete(
        synchronize_session=False,
    )
    codes = generate_recovery_codes()
    for code in codes:
        db.add(MfaRecoveryCode(user_id=user.id, code_hash=hash_recovery_code(code)))
    return codes


def enable_mfa(
    db: Session, user: ConsoleUser, code: str, *,
    request_id: str | None = None,
) -> dict:
    _reject_impersonation(user)
    if user.mfa_enabled:
        raise AppError(ErrorCode.CONFLICT, "MFA 已开启", 409)
    pending = user.mfa_pending_secret
    if not pending:
        raise AppError(ErrorCode.VALIDATION_ERROR, "请先开始绑定 MFA", 400)
    now = utcnow()
    matched_step = verify_totp_step(pending, code or "", now=now)
    if matched_step is None:
        audit_action(
            db, actor=user, action="auth.mfa.enable", object_type="console_user",
            object_id=str(user.id), tenant_id=user.tenant_id, result="failed",
            reason="invalid_code", request_id=request_id,
        )
        db.commit()
        raise AppError(ErrorCode.VALIDATION_ERROR, "验证码错误或已过期", 400)
    user.mfa_enabled = True
    user.mfa_secret = pending
    user.mfa_pending_secret = None
    # Setup must not consume the current TOTP step; the user may log in right away.
    user.mfa_last_used_step = None
    codes = _replace_recovery_codes(db, user)
    db.flush()
    audit_action(
        db, actor=user, action="auth.mfa.enable", object_type="console_user",
        object_id=str(user.id), tenant_id=user.tenant_id,
        after={"mfa_enabled": True, "recovery_codes_generated": len(codes)},
        request_id=request_id,
    )
    db.commit()
    return {
        **mfa_status(db, user),
        "recovery_codes": codes,
        "recovery_codes_hint": "恢复码仅显示一次，请立即下载或妥善保存。",
    }


def _find_unused_recovery_code(
    db: Session, user: ConsoleUser, code: str,
) -> MfaRecoveryCode | None:
    if not str(code or "").strip():
        return None
    rows = (
        db.query(MfaRecoveryCode)
        .filter(MfaRecoveryCode.user_id == user.id, MfaRecoveryCode.used_at.is_(None))
        .all()
    )
    for row in rows:
        if verify_recovery_code(code, row.code_hash):
            return row
    return None


def _verify_reauth(
    db: Session,
    user: ConsoleUser,
    *,
    password: str | None = None,
    code: str | None = None,
    recovery_code: str | None = None,
    now=None,
) -> str:
    """Require current password plus a fresh MFA factor for MFA re-authentication."""
    now = now or utcnow()
    if user.mfa_enabled and (
        not (password is not None and str(password) != "")
        or not ((code is not None and str(code).strip() != "")
                or (recovery_code is not None and str(recovery_code).strip() != ""))
    ):
        raise AppError(ErrorCode.VALIDATION_ERROR, "需要同时提供当前密码和 MFA 验证码/恢复码", 400)
    methods: list[str] = []
    password_ok = False
    if password is not None and str(password) != "":
        if not verify_password(str(password), user.password_hash):
            raise AppError(ErrorCode.VALIDATION_ERROR, "当前密码错误", 400)
        password_ok = True
        methods.append("password")
    factor_methods: list[str] = []
    if code is not None and str(code).strip() != "":
        if not user.mfa_enabled or not user.mfa_secret:
            raise AppError(ErrorCode.VALIDATION_ERROR, "MFA 未开启", 400)
        raw = str(code).strip()
        matched_step = verify_totp_step(user.mfa_secret, raw, now=now)
        if matched_step is not None:
            if user.mfa_last_used_step is not None and matched_step <= int(user.mfa_last_used_step):
                raise AppError(ErrorCode.VALIDATION_ERROR, "验证码已使用，请等待下一个验证码", 400)
            claimed = (
                db.query(ConsoleUser)
                .filter(
                    ConsoleUser.id == user.id,
                    or_(
                        ConsoleUser.mfa_last_used_step.is_(None),
                        ConsoleUser.mfa_last_used_step < matched_step,
                    ),
                )
                .update({ConsoleUser.mfa_last_used_step: matched_step}, synchronize_session=False)
            )
            if claimed != 1:
                raise AppError(ErrorCode.VALIDATION_ERROR, "验证码已使用，请等待下一个验证码", 400)
            user.mfa_last_used_step = matched_step
            factor_methods.append("totp")
        else:
            row = _find_unused_recovery_code(db, user, raw)
            if row is None:
                raise AppError(ErrorCode.VALIDATION_ERROR, "验证码或恢复码错误", 400)
            claimed = (
                db.query(MfaRecoveryCode)
                .filter(MfaRecoveryCode.id == row.id, MfaRecoveryCode.used_at.is_(None))
                .update({MfaRecoveryCode.used_at: now}, synchronize_session=False)
            )
            if claimed != 1:
                raise AppError(ErrorCode.VALIDATION_ERROR, "验证码或恢复码错误", 400)
            factor_methods.append("recovery_code")
    if recovery_code is not None and str(recovery_code).strip() != "":
        if not user.mfa_enabled:
            raise AppError(ErrorCode.VALIDATION_ERROR, "MFA 未开启", 400)
        row = _find_unused_recovery_code(db, user, str(recovery_code))
        if row is None:
            raise AppError(ErrorCode.VALIDATION_ERROR, "恢复码无效或已使用", 400)
        claimed = (
            db.query(MfaRecoveryCode)
            .filter(MfaRecoveryCode.id == row.id, MfaRecoveryCode.used_at.is_(None))
            .update({MfaRecoveryCode.used_at: now}, synchronize_session=False)
        )
        if claimed != 1:
            raise AppError(ErrorCode.VALIDATION_ERROR, "恢复码无效或已使用", 400)
        factor_methods.append("recovery_code")
    if user.mfa_enabled:
        if not password_ok or not factor_methods:
            raise AppError(ErrorCode.VALIDATION_ERROR, "需要同时提供当前密码和 MFA 验证码/恢复码", 400)
        methods.extend(factor_methods)
    elif not password_ok:
        raise AppError(ErrorCode.VALIDATION_ERROR, "请输入当前密码", 400)
    return "+".join(dict.fromkeys(methods))


def _clear_mfa_state(db: Session, user: ConsoleUser) -> None:
    user.mfa_enabled = False
    user.mfa_secret = None
    user.mfa_pending_secret = None
    user.mfa_last_used_step = None
    db.query(ConsoleUser).filter(ConsoleUser.id == user.id).update(
        {ConsoleUser.mfa_last_used_step: None}, synchronize_session=False,
    )
    db.query(MfaRecoveryCode).filter(MfaRecoveryCode.user_id == user.id).delete(
        synchronize_session=False,
    )
    db.query(MfaChallenge).filter(MfaChallenge.user_id == user.id).delete(
        synchronize_session=False,
    )


def disable_mfa(
    db: Session, user: ConsoleUser, *,
    password: str | None = None,
    code: str | None = None,
    recovery_code: str | None = None,
    request_id: str | None = None,
) -> dict:
    _reject_impersonation(user)
    now = utcnow()
    try:
        method = _verify_reauth(
            db, user, password=password, code=code,
            recovery_code=recovery_code, now=now,
        )
    except AppError:
        audit_action(
            db, actor=user, action="auth.mfa.disable", object_type="console_user",
            object_id=str(user.id), tenant_id=user.tenant_id, result="failed",
            reason="verification_failed", request_id=request_id,
        )
        db.commit()
        raise
    was_enabled = bool(user.mfa_enabled)
    _clear_mfa_state(db, user)
    db.flush()
    audit_action(
        db, actor=user, action="auth.mfa.disable", object_type="console_user",
        object_id=str(user.id), tenant_id=user.tenant_id,
        after={"mfa_enabled": False, "was_enabled": was_enabled, "method": method},
        request_id=request_id,
    )
    db.commit()
    return {**mfa_status(db, user), "disabled": True, "was_enabled": was_enabled}


def rebind_mfa(
    db: Session, user: ConsoleUser, settings: Settings, *,
    password: str | None = None,
    code: str | None = None,
    recovery_code: str | None = None,
    request_id: str | None = None,
) -> dict:
    _reject_impersonation(user)
    now = utcnow()
    try:
        method = _verify_reauth(
            db, user, password=password, code=code,
            recovery_code=recovery_code, now=now,
        )
    except AppError:
        audit_action(
            db, actor=user, action="auth.mfa.rebind", object_type="console_user",
            object_id=str(user.id), tenant_id=user.tenant_id, result="failed",
            reason="verification_failed", request_id=request_id,
        )
        db.commit()
        raise
    was_enabled = bool(user.mfa_enabled)
    _clear_mfa_state(db, user)
    secret = generate_totp_secret()
    user.mfa_pending_secret = secret
    db.flush()
    audit_action(
        db, actor=user, action="auth.mfa.rebind", object_type="console_user",
        object_id=str(user.id), tenant_id=user.tenant_id,
        after={"mfa_enabled": False, "was_enabled": was_enabled, "method": method},
        request_id=request_id,
    )
    db.commit()
    return {**setup_payload(settings, user, secret), "status": mfa_status(db, user), "rebind": True}


def regenerate_recovery_codes(
    db: Session, user: ConsoleUser, *,
    password: str | None = None,
    code: str | None = None,
    recovery_code: str | None = None,
    request_id: str | None = None,
) -> dict:
    _reject_impersonation(user)
    if not user.mfa_enabled:
        raise AppError(ErrorCode.VALIDATION_ERROR, "MFA 未开启", 400)
    now = utcnow()
    try:
        method = _verify_reauth(
            db, user, password=password, code=code,
            recovery_code=recovery_code, now=now,
        )
    except AppError:
        audit_action(
            db, actor=user, action="auth.mfa.recovery_codes", object_type="console_user",
            object_id=str(user.id), tenant_id=user.tenant_id, result="failed",
            reason="verification_failed", request_id=request_id,
        )
        db.commit()
        raise
    codes = _replace_recovery_codes(db, user)
    db.flush()
    audit_action(
        db, actor=user, action="auth.mfa.recovery_codes", object_type="console_user",
        object_id=str(user.id), tenant_id=user.tenant_id,
        after={"recovery_codes_generated": len(codes), "method": method},
        request_id=request_id,
    )
    db.commit()
    return {
        **mfa_status(db, user),
        "recovery_codes": codes,
        "recovery_codes_hint": "恢复码仅显示一次，请立即下载或妥善保存。",
    }


def create_login_challenge(
    db: Session, user: ConsoleUser, settings: Settings, ip: str | None = None,
) -> tuple[MfaChallenge, str]:
    now = utcnow()
    ttl = max(1, int(settings.mfa_challenge_ttl_seconds or 1))
    max_attempts = max(1, int(settings.mfa_challenge_max_attempts or 1))
    raw = generate_session_token()
    row = MfaChallenge(
        user_id=user.id,
        token_hash=hash_token(raw),
        expires_at=now + timedelta(seconds=ttl),
        attempts=0,
        max_attempts=max_attempts,
        created_ip=ip,
        created_at=now,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row, raw


def _challenge_failure(
    db: Session, challenge: MfaChallenge, user: ConsoleUser | None, *,
    reason: str, message: str, status: int, error_code: str,
    method: str | None = None, request_id: str | None = None,
    now=None, count_attempt: bool = True,
) -> None:
    now = now or utcnow()
    if count_attempt:
        challenge.attempts = int(challenge.attempts or 0) + 1
    attempts = int(challenge.attempts or 0)
    max_attempts = int(challenge.max_attempts or 1)
    locked = attempts >= max_attempts
    if locked:
        challenge.consumed_at = now
    db.flush()
    audit_action(
        db,
        actor=user or "anonymous",
        action="auth.mfa.verify",
        object_type="console_user",
        object_id=str(user.id if user is not None else challenge.user_id),
        tenant_id=user.tenant_id if user is not None else None,
        result="failed",
        reason=reason,
        after={
            "method": method,
            "attempts": attempts,
            "max_attempts": max_attempts,
            "attempts_remaining": max(0, max_attempts - attempts),
        },
        request_id=request_id,
    )
    db.commit()
    if locked:
        ttl = max(1, int((as_utc(challenge.expires_at) - now).total_seconds()))
        raise AppError(
            ErrorCode.RATE_LIMITED, "MFA 验证失败次数过多，请重新登录", 429,
            details={"attempts_remaining": 0}, headers={"Retry-After": str(ttl)},
        )
    raise AppError(
        error_code, message, status,
        details={"attempts_remaining": max(0, max_attempts - attempts)},
    )


def verify_login_challenge(
    db: Session,
    settings: Settings,
    raw_token: str | None,
    *,
    code: str | None = None,
    recovery_code: str | None = None,
    ip: str | None = None,
    request_id: str | None = None,
) -> tuple[ConsoleUser, str, str]:
    now = utcnow()
    token = (raw_token or "").strip()
    challenge = (
        db.query(MfaChallenge).filter(MfaChallenge.token_hash == hash_token(token)).first()
        if token else None
    )
    if challenge is None:
        audit_action(
            db, actor="anonymous", action="auth.mfa.verify", object_type="console_user",
            object_id="unknown", result="failed", reason="invalid_challenge",
            request_id=request_id,
        )
        db.commit()
        raise AppError(ErrorCode.UNAUTHORIZED, "MFA 验证已失效，请重新登录", 401)
    user = db.get(ConsoleUser, challenge.user_id)
    if challenge.consumed_at is not None:
        _challenge_failure(
            db, challenge, user, reason="challenge_consumed",
            message="MFA 验证已失效，请重新登录", status=401,
            error_code=ErrorCode.UNAUTHORIZED, request_id=request_id, now=now,
            count_attempt=False,
        )
    if as_utc(challenge.expires_at) <= now:
        _challenge_failure(
            db, challenge, user, reason="challenge_expired",
            message="MFA 验证已过期，请重新登录", status=401,
            error_code=ErrorCode.UNAUTHORIZED, request_id=request_id, now=now,
            count_attempt=False,
        )
    if int(challenge.attempts or 0) >= int(challenge.max_attempts or 1):
        _challenge_failure(
            db, challenge, user, reason="too_many_attempts",
            message="MFA 验证失败次数过多，请重新登录", status=429,
            error_code=ErrorCode.RATE_LIMITED, request_id=request_id, now=now,
        )
    if user is None or user.status != "active" or not user.mfa_enabled or not user.mfa_secret:
        _challenge_failure(
            db, challenge, user, reason="mfa_not_active",
            message="MFA 验证已失效，请重新登录", status=401,
            error_code=ErrorCode.UNAUTHORIZED, request_id=request_id, now=now,
        )

    recovery_val = (recovery_code or "").strip()
    code_val = (code or "").strip()
    if not recovery_val and not code_val:
        _challenge_failure(
            db, challenge, user, reason="missing_code",
            message="请输入 MFA 验证码或恢复码", status=400,
            error_code=ErrorCode.VALIDATION_ERROR, request_id=request_id, now=now,
        )

    matched_step: int | None = None
    recovery_row: MfaRecoveryCode | None = None
    if recovery_val:
        method = "recovery_code"
        recovery_row = _find_unused_recovery_code(db, user, recovery_val)
        if recovery_row is None:
            _challenge_failure(
                db, challenge, user, reason="invalid_recovery_code",
                message="恢复码无效或已使用", status=401,
                error_code=ErrorCode.UNAUTHORIZED, method=method,
                request_id=request_id, now=now,
            )
    else:
        compact = "".join(code_val.split())
        if len(compact) == TOTP_DIGITS and compact.isdigit():
            method = "totp"
            matched_step = verify_totp_step(user.mfa_secret, compact, now=now)
            if matched_step is None:
                _challenge_failure(
                    db, challenge, user, reason="invalid_totp",
                    message="MFA 验证码错误", status=401,
                    error_code=ErrorCode.UNAUTHORIZED, method=method,
                    request_id=request_id, now=now,
                )
            if (
                user.mfa_last_used_step is not None
                and matched_step <= int(user.mfa_last_used_step)
            ):
                _challenge_failure(
                    db, challenge, user, reason="totp_replayed",
                    message="验证码已使用，请等待下一个验证码", status=401,
                    error_code=ErrorCode.UNAUTHORIZED, method=method,
                    request_id=request_id, now=now,
                )
        else:
            method = "recovery_code"
            recovery_row = _find_unused_recovery_code(db, user, code_val)
            if recovery_row is None:
                _challenge_failure(
                    db, challenge, user, reason="invalid_recovery_code",
                    message="恢复码无效或已使用", status=401,
                    error_code=ErrorCode.UNAUTHORIZED, method=method,
                    request_id=request_id, now=now,
                )

    # Single-use claims are conditional updates so concurrent requests cannot both win.
    if recovery_row is not None:
        claimed = (
            db.query(MfaRecoveryCode)
            .filter(MfaRecoveryCode.id == recovery_row.id,
                    MfaRecoveryCode.used_at.is_(None))
            .update({MfaRecoveryCode.used_at: now}, synchronize_session=False)
        )
        if claimed != 1:
            db.rollback()
            raise AppError(ErrorCode.UNAUTHORIZED, "恢复码无效或已使用", 401)
    if method == "totp" and matched_step is not None:
        claimed = (
            db.query(ConsoleUser)
            .filter(
                ConsoleUser.id == user.id,
                or_(
                    ConsoleUser.mfa_last_used_step.is_(None),
                    ConsoleUser.mfa_last_used_step < matched_step,
                ),
            )
            .update({ConsoleUser.mfa_last_used_step: matched_step}, synchronize_session=False)
        )
        if claimed != 1:
            db.rollback()
            raise AppError(ErrorCode.UNAUTHORIZED, "验证码已使用，请等待下一个验证码", 401)
    claimed = (
        db.query(MfaChallenge)
        .filter(MfaChallenge.id == challenge.id, MfaChallenge.consumed_at.is_(None))
        .update({MfaChallenge.consumed_at: now}, synchronize_session=False)
    )
    if claimed != 1:
        db.rollback()
        raise AppError(ErrorCode.UNAUTHORIZED, "MFA 验证已失效，请重新登录", 401)
    reset_failed_login(user)
    user.last_login_at = now
    session_token = generate_session_token()
    db.add(ConsoleSession(
        user_id=user.id,
        token_hash=hash_token(session_token),
        ip=ip,
        expires_at=now + timedelta(seconds=settings.session_ttl_seconds),
    ))
    db.flush()
    audit_action(
        db, actor=user, action="auth.mfa.verify", object_type="console_user",
        object_id=str(user.id), tenant_id=user.tenant_id,
        after={"method": method}, request_id=request_id,
    )
    db.commit()
    audit_action(
        db, actor=user, action="auth.login", object_type="console_user",
        object_id=str(user.id), tenant_id=user.tenant_id, reason="mfa_verified",
        after={"mfa_method": method}, request_id=request_id,
    )
    db.commit()
    db.refresh(user)
    return user, session_token, method


def reset_user_mfa(
    db: Session, target: ConsoleUser, *, actor: ConsoleUser, request_id: str | None = None,
) -> dict:
    was_enabled = bool(target.mfa_enabled)
    _clear_mfa_state(db, target)
    revoked = revoke_sessions(db, target.id)
    db.flush()
    audit_action(
        db, actor=actor, action="console_user.reset_mfa", object_type="console_user",
        object_id=str(target.id), tenant_id=target.tenant_id,
        before={"mfa_enabled": was_enabled},
        after={"mfa_enabled": False, "mfa_reset": True, "revoked_sessions": revoked},
        request_id=request_id,
    )
    db.commit()
    db.refresh(target)
    return {"mfa_reset": True, "was_enabled": was_enabled, "revoked_sessions": revoked}
_erik_seal = "Ig4RGBMIBgkVQUkCSEFTUVNXQQQTCApBTEEJFRUREltOTgQTCApPGRgb"
