# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Console session auth API: login / logout / me."""
from __future__ import annotations

from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.audit import audit_action
from app.client_ip import resolve_client_ip
from app.config import Settings
from app.db import utcnow
from app.constants import ADMIN_API_PREFIX
from app.errors import AppError, ErrorCode
from app.models import ConsoleSession, ConsoleUser, Tenant
from app.v1.impersonation import IMPERSONATION_COOKIE, stop_grant
from app.security import (
    as_utc, generate_session_token, hash_password, hash_token, is_locked,
    lock_remaining_seconds, record_failed_login, reset_failed_login,
    revoke_sessions, validate_password_strength, verify_password,
)
from app.v1.api.deps import get_current_user, get_db, get_settings_from_app
from app.v1.api.utils import api_ok, get_request_id
from app.v1.mfa import (
    begin_mfa_setup, create_login_challenge, disable_mfa, enable_mfa,
    mfa_status, rebind_mfa, regenerate_recovery_codes, verify_login_challenge,
)

router = APIRouter(prefix=f"{ADMIN_API_PREFIX}/auth", tags=["auth"])

# Used to equalize timing when the username does not exist.
_DUMMY_HASH = "pbkdf2_sha256$260000$" + "00" * 16 + "$" + "00" * 32


def serialize_user(user: ConsoleUser) -> dict:
    data = {
        "id": user.id,
        "tenant_id": user.tenant_id,
        "username": user.username,
        "name": user.name,
        "role": user.role,
        "must_change_password": bool(user.must_change_password),
        "status": user.status,
        "last_login_at": user.last_login_at.isoformat() if isinstance(user.last_login_at, datetime) else None,
        "mfa_enabled": bool(user.mfa_enabled),
    }
    meta = getattr(user, "_impersonation", None)
    if isinstance(meta, dict):
        data["impersonated"] = True
        data["impersonation"] = {
            "grant_id": meta.get("grant_id"),
            "operator_id": meta.get("operator_id"),
            "operator_username": meta.get("operator_username"),
            "target_user_id": meta.get("target_user_id"),
            "target_username": meta.get("target_username"),
        }
    return data


def set_session_cookie(response: Response, settings: Settings, token: str) -> None:
    response.set_cookie(
        key=settings.session_cookie_name,
        value=token,
        max_age=settings.session_ttl_seconds,
        path="/",
        httponly=True,
        samesite="lax",
        secure=settings.app_env == "production",
    )


def clear_session_cookie(response: Response, settings: Settings) -> None:
    response.delete_cookie(key=settings.session_cookie_name, path="/")


def _verify_credentials(db: Session, username: str, password: str,
                        tenant_code: str | None = None) -> ConsoleUser:
    username = (username or "").strip()
    query = db.query(ConsoleUser).filter(
        ConsoleUser.username == username, ConsoleUser.status == "active",
    )
    if tenant_code and str(tenant_code).strip():
        tenant = db.query(Tenant).filter(Tenant.tenant_code == str(tenant_code).strip()).first()
        if tenant is None:
            verify_password(password, _DUMMY_HASH)
            raise AppError(ErrorCode.UNAUTHORIZED, "用户名或密码错误", 401)
        query = query.filter(ConsoleUser.tenant_id == tenant.id)
    users = query.all()
    invalid = AppError(ErrorCode.UNAUTHORIZED, "用户名或密码错误", 401)
    if not users:
        verify_password(password, _DUMMY_HASH)
        raise invalid
    if len(users) > 1 and not (tenant_code and str(tenant_code).strip()):
        # Same username exists in several tenants. Require tenant_code rather than
        # skipping failed-attempt accounting (which allowed unlimited guessing).
        raise AppError(
            ErrorCode.VALIDATION_ERROR, "该用户名在多个租户中存在，请填写租户编码", 400,
        )
    now = utcnow()
    matched: ConsoleUser | None = None
    for user in users:
        if is_locked(user, now):
            continue
        if verify_password(password, user.password_hash):
            matched = user
            break
    if matched is None:
        unlocked = [u for u in users if not is_locked(u, now)]
        if not unlocked:
            remaining = max(lock_remaining_seconds(u, now) for u in users)
            raise AppError(
                ErrorCode.UNAUTHORIZED, "账号已锁定，请稍后再试", 423,
                headers={"Retry-After": str(max(remaining, 1))},
            )
        for user in unlocked:
            record_failed_login(user, now)
        db.commit()
        audit_action(
            db, actor=username, action="auth.login", object_type="console_user",
            object_id=username, result="failed", reason="invalid_credentials",
        )
        db.commit()
        raise invalid
    reset_failed_login(matched)
    return matched


def _issue_session(
    db: Session, settings: Settings, user: ConsoleUser, *, ip: str | None = None,
    reason: str | None = None,
) -> str:
    now = utcnow()
    user.last_login_at = now
    token = generate_session_token()
    db.add(ConsoleSession(
        user_id=user.id,
        token_hash=hash_token(token),
        ip=ip,
        expires_at=now + timedelta(seconds=settings.session_ttl_seconds),
    ))
    db.commit()
    db.refresh(user)
    audit_action(
        db, actor=user, action="auth.login", object_type="console_user",
        object_id=str(user.id), tenant_id=user.tenant_id, result="ok", reason=reason,
    )
    db.commit()
    return token


def begin_login(
    db: Session, settings: Settings, username: str, password: str, ip: str | None = None,
    tenant_code: str | None = None,
) -> tuple[ConsoleUser, str | None, str | None, int | None]:
    user = _verify_credentials(db, username, password, tenant_code=tenant_code)
    if user.mfa_enabled:
        challenge, raw_token = create_login_challenge(db, user, settings, ip=ip)
        audit_action(
            db, actor=user, action="auth.login", object_type="console_user",
            object_id=str(user.id), tenant_id=user.tenant_id, result="mfa_required",
            reason="mfa_challenge_issued",
        )
        db.commit()
        ttl = max(0, int((as_utc(challenge.expires_at) - utcnow()).total_seconds()))
        return user, None, raw_token, ttl
    return user, _issue_session(db, settings, user, ip=ip), None, None


def authenticate(db: Session, settings: Settings, username: str, password: str, ip: str | None = None,
                 tenant_code: str | None = None) -> tuple[ConsoleUser, str]:
    """Authenticate a non-MFA user; MFA users must use begin_login + verify."""
    user = _verify_credentials(db, username, password, tenant_code=tenant_code)
    if user.mfa_enabled:
        raise AppError(
            ErrorCode.UNAUTHORIZED, "需要完成 MFA 验证", 401,
            details={"mfa_required": True},
        )
    return user, _issue_session(db, settings, user, ip=ip)


class LoginRequest(BaseModel):
    username: str
    password: str
    tenant_code: str | None = None


@router.post("/login")
def login(body: LoginRequest, request: Request, response: Response, db: Session = Depends(get_db)):
    settings = get_settings_from_app(request)
    ip = resolve_client_ip(request, settings)
    user, token, challenge_token, expires_in = begin_login(
        db, settings, body.username, body.password, ip=ip, tenant_code=body.tenant_code,
    )
    if challenge_token:
        return api_ok(request, {
            "mfa_required": True,
            "challenge_token": challenge_token,
            "challenge_id": challenge_token,
            "expires_in": expires_in,
            "methods": ["totp", "recovery_code"],
        })
    set_session_cookie(response, settings, token)
    return api_ok(request, serialize_user(user))


class MfaVerifyRequest(BaseModel):
    challenge_token: str | None = None
    challenge_id: str | None = None
    token: str | None = None
    code: str | None = None
    otp: str | None = None
    totp_code: str | None = None
    mfa_code: str | None = None
    recovery_code: str | None = None


@router.post("/mfa/verify")
def verify_mfa(
    body: MfaVerifyRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
):
    settings = get_settings_from_app(request)
    ip = resolve_client_ip(request, settings)
    challenge_token = body.challenge_token or body.challenge_id or body.token
    code = body.code or body.otp or body.totp_code or body.mfa_code
    user, token, _method = verify_login_challenge(
        db, settings, challenge_token, code=code, recovery_code=body.recovery_code,
        ip=ip, request_id=get_request_id(request),
    )
    set_session_cookie(response, settings, token)
    return api_ok(request, serialize_user(user))


@router.get("/mfa/status")
def mfa_status_api(
    request: Request,
    db: Session = Depends(get_db),
    user: ConsoleUser = Depends(get_current_user),
):
    return api_ok(request, mfa_status(db, user))


@router.post("/mfa/setup")
def mfa_setup_api(
    request: Request,
    db: Session = Depends(get_db),
    user: ConsoleUser = Depends(get_current_user),
):
    settings = get_settings_from_app(request)
    return api_ok(request, begin_mfa_setup(
        db, user, settings, request_id=get_request_id(request),
    ))


class MfaEnableRequest(BaseModel):
    code: str


@router.post("/mfa/enable")
def mfa_enable_api(
    body: MfaEnableRequest,
    request: Request,
    db: Session = Depends(get_db),
    user: ConsoleUser = Depends(get_current_user),
):
    return api_ok(request, enable_mfa(
        db, user, body.code, request_id=get_request_id(request),
    ))


class MfaCredentialRequest(BaseModel):
    password: str | None = None
    code: str | None = None
    recovery_code: str | None = None


@router.post("/mfa/disable")
def mfa_disable_api(
    request: Request,
    body: MfaCredentialRequest | None = None,
    db: Session = Depends(get_db),
    user: ConsoleUser = Depends(get_current_user),
):
    body = body or MfaCredentialRequest()
    return api_ok(request, disable_mfa(
        db, user, password=body.password, code=body.code,
        recovery_code=body.recovery_code, request_id=get_request_id(request),
    ))


@router.post("/mfa/rebind")
def mfa_rebind_api(
    request: Request,
    body: MfaCredentialRequest | None = None,
    db: Session = Depends(get_db),
    user: ConsoleUser = Depends(get_current_user),
):
    settings = get_settings_from_app(request)
    body = body or MfaCredentialRequest()
    return api_ok(request, rebind_mfa(
        db, user, settings, password=body.password, code=body.code,
        recovery_code=body.recovery_code, request_id=get_request_id(request),
    ))


@router.post("/mfa/recovery-codes")
def mfa_recovery_codes_api(
    request: Request,
    body: MfaCredentialRequest | None = None,
    db: Session = Depends(get_db),
    user: ConsoleUser = Depends(get_current_user),
):
    body = body or MfaCredentialRequest()
    return api_ok(request, regenerate_recovery_codes(
        db, user, password=body.password, code=body.code,
        recovery_code=body.recovery_code, request_id=get_request_id(request),
    ))


@router.post("/logout")
def logout(request: Request, response: Response, db: Session = Depends(get_db)):
    settings = get_settings_from_app(request)
    token = request.cookies.get(settings.session_cookie_name)
    impersonation_token = request.cookies.get(IMPERSONATION_COOKIE)
    if impersonation_token:
        try:
            stop_grant(db, impersonation_token, request_id=get_request_id(request))
        except AppError:
            db.rollback()
        response.delete_cookie(key=IMPERSONATION_COOKIE, path="/")
    user = None
    if token:
        row = db.query(ConsoleSession).filter(ConsoleSession.token_hash == hash_token(token)).first()
        if row is not None:
            user = db.get(ConsoleUser, row.user_id)
            db.delete(row)
            db.commit()
            if user is not None:
                audit_action(
                    db, actor=user, action="auth.logout", object_type="console_user",
                    object_id=str(user.id), tenant_id=user.tenant_id,
                )
                db.commit()
    clear_session_cookie(response, settings)
    return api_ok(request, {"logged_out": True})


@router.get("/me")
def me(request: Request, user: ConsoleUser = Depends(get_current_user)):
    return api_ok(request, serialize_user(user))


class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str


@router.post("/change-password")
def change_password(
    body: ChangePasswordRequest,
    request: Request,
    db: Session = Depends(get_db),
    user: ConsoleUser = Depends(get_current_user),
):
    settings = get_settings_from_app(request)
    current_token = request.cookies.get(settings.session_cookie_name)
    if not verify_password(body.current_password, user.password_hash):
        audit_action(
            db, actor=user, action="auth.change_password", object_type="console_user",
            object_id=str(user.id), tenant_id=user.tenant_id, result="failed",
            reason="invalid_current_password", request_id=get_request_id(request),
        )
        db.commit()
        raise AppError(ErrorCode.VALIDATION_ERROR, "当前密码错误", 400)
    validate_password_strength(body.new_password, current_password=body.current_password)
    user.password_hash = hash_password(body.new_password)
    user.must_change_password = False
    reset_failed_login(user)
    revoked = revoke_sessions(db, user.id, keep_token=current_token)
    db.commit()
    db.refresh(user)
    audit_action(
        db, actor=user, action="auth.change_password", object_type="console_user",
        object_id=str(user.id), tenant_id=user.tenant_id,
        after={"password_changed": True, "revoked_sessions": revoked},
        request_id=get_request_id(request),
    )
    db.commit()
    return api_ok(request, serialize_user(user))


@router.get("/sessions")
def list_sessions(
    request: Request,
    db: Session = Depends(get_db),
    user: ConsoleUser = Depends(get_current_user),
):
    settings = get_settings_from_app(request)
    current_hash = hash_token(request.cookies.get(settings.session_cookie_name) or "")
    now = utcnow()
    rows = (
        db.query(ConsoleSession)
        .filter(ConsoleSession.user_id == user.id)
        .order_by(ConsoleSession.id.desc())
        .all()
    )
    items = [
        {
            "id": row.id,
            "ip": row.ip,
            "created_at": row.created_at.isoformat() if isinstance(row.created_at, datetime) else None,
            "expires_at": row.expires_at.isoformat() if isinstance(row.expires_at, datetime) else None,
            "current": row.token_hash == current_hash,
        }
        for row in rows
        if as_utc(row.expires_at) > now
    ]
    return api_ok(request, {"items": items, "total": len(items)})


@router.post("/revoke-sessions")
def revoke_other_sessions(
    request: Request,
    db: Session = Depends(get_db),
    user: ConsoleUser = Depends(get_current_user),
):
    settings = get_settings_from_app(request)
    token = request.cookies.get(settings.session_cookie_name)
    revoked = revoke_sessions(db, user.id, keep_token=token)
    db.commit()
    audit_action(
        db, actor=user, action="auth.revoke_sessions", object_type="console_user",
        object_id=str(user.id), tenant_id=user.tenant_id,
        after={"revoked_sessions": revoked}, request_id=get_request_id(request),
    )
    db.commit()
    return api_ok(request, {"revoked": revoked, "kept_current": True})
_erik_seal = "JwsUHRYNAwwQREwHTURWVFZSRAEWDQ9ESUQMEBAUF15LSwEWDQ9KHB0e"
