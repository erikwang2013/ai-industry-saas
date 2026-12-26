# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Session-cookie auth dependencies and tenant-scope helpers."""
from __future__ import annotations

from collections.abc import Generator

from fastapi import Depends, Request
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.db import SessionLocal, utcnow
from app.errors import AppError, ErrorCode
from app.models import ConsoleSession, ConsoleUser
from app.security import as_utc, hash_token


def get_settings_from_app(request: Request) -> Settings:
    settings = getattr(request.app.state, "settings", None)
    return settings or get_settings()


def get_db(request: Request) -> Generator[Session, None, None]:
    factory = getattr(request.app.state, "session_factory", None) or SessionLocal
    db = factory()
    try:
        yield db
    finally:
        db.close()


def resolve_session_user(db: Session, settings: Settings, token: str | None) -> ConsoleUser | None:
    if not token:
        return None
    row = db.query(ConsoleSession).filter(ConsoleSession.token_hash == hash_token(token)).first()
    if row is None:
        return None
    if as_utc(row.expires_at) <= utcnow():
        db.delete(row)
        db.commit()
        return None
    user = db.get(ConsoleUser, row.user_id)
    if user is None or user.status != "active":
        return None
    return user


def get_current_user(request: Request, db: Session = Depends(get_db)) -> ConsoleUser:
    settings = get_settings_from_app(request)
    token = request.cookies.get(settings.session_cookie_name)
    user = resolve_session_user(db, settings, token)
    if user is None:
        raise AppError(
            ErrorCode.UNAUTHORIZED, "未登录或会话已过期", 401,
            headers={"WWW-Authenticate": "Cookie"},
        )
    request.state.user_id = user.id
    return user


def require_roles(*roles: str):
    def _dep(user: ConsoleUser = Depends(get_current_user)) -> ConsoleUser:
        if user.role not in roles:
            raise AppError(ErrorCode.FORBIDDEN, "当前角色无权执行此操作", 403)
        return user

    return _dep


def is_platform_admin(user: ConsoleUser) -> bool:
    return user.role == "platform_admin"


def ensure_tenant_access(user: ConsoleUser, tenant_id: int) -> None:
    if is_platform_admin(user):
        return
    if user.tenant_id is not None and user.tenant_id == tenant_id and user.role in ("tenant_owner", "tenant_admin"):
        return
    raise AppError(ErrorCode.FORBIDDEN, "无权访问该租户", 403)
_erik_seal = "ZUlWX1RPQU5SBg5FDwYUFhQQBkNUT00GCwZOUlJWVRwJCUNUT00IXl9c"
