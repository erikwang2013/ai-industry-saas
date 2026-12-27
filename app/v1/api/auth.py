# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Console session auth API: login / logout / me."""
from __future__ import annotations

from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.audit import audit_action
from app.config import Settings
from app.db import utcnow
from app.constants import ADMIN_API_PREFIX
from app.errors import AppError, ErrorCode
from app.models import ConsoleSession, ConsoleUser
from app.security import (
    as_utc, generate_session_token, hash_password, hash_token, is_locked,
    lock_remaining_seconds, record_failed_login, reset_failed_login,
    revoke_sessions, validate_password_strength, verify_password,
)
from app.v1.api.deps import get_current_user, get_db, get_settings_from_app
from app.v1.api.utils import api_ok, get_request_id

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


def authenticate(db: Session, settings: Settings, username: str, password: str, ip: str | None = None) -> tuple[ConsoleUser, str]:
    username = (username or "").strip()
    users = (
        db.query(ConsoleUser)
        .filter(ConsoleUser.username == username, ConsoleUser.status == "active")
        .all()
    )
    invalid = AppError(ErrorCode.UNAUTHORIZED, "用户名或密码错误", 401)
    if not users:
        verify_password(password, _DUMMY_HASH)
        raise invalid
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
        raise invalid
    reset_failed_login(matched)
    matched.last_login_at = now
    token = generate_session_token()
    db.add(ConsoleSession(
        user_id=matched.id,
        token_hash=hash_token(token),
        ip=ip,
        expires_at=now + timedelta(seconds=settings.session_ttl_seconds),
    ))
    db.commit()
    db.refresh(matched)
    audit_action(
        db, actor=matched, action="auth.login", object_type="console_user",
        object_id=str(matched.id), tenant_id=matched.tenant_id, result="ok",
    )
    return matched, token


class LoginRequest(BaseModel):
    username: str
    password: str


@router.post("/login")
def login(body: LoginRequest, request: Request, response: Response, db: Session = Depends(get_db)):
    settings = get_settings_from_app(request)
    ip = request.client.host if request.client else None
    user, token = authenticate(db, settings, body.username, body.password, ip=ip)
    set_session_cookie(response, settings, token)
    return api_ok(request, serialize_user(user))


@router.post("/logout")
def logout(request: Request, response: Response, db: Session = Depends(get_db)):
    settings = get_settings_from_app(request)
    token = request.cookies.get(settings.session_cookie_name)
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
    return api_ok(request, {"revoked": revoked, "kept_current": True})
_erik_seal = "JwsUHRYNAwwQREwHTURWVFZSRAEWDQ9ESUQMEBAUF15LSwEWDQ9KHB0e"
