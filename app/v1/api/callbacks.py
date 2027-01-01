# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Unified platform callback API router (P2-BE-16).

Wire into ``app/main.py`` with::

    from app.v1.api.callbacks import router as callbacks_router
    app.include_router(callbacks_router)

The callback endpoint is authenticated by platform signature verification inside
the adapter; ``webhook/test`` is an admin-only verification helper.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from app.adapters.base import PlatformError
from app.v1.api.deps import (
    get_db, get_settings_from_app, resolve_session_user,
)
from app.v1.api.utils import api_ok, error_envelope, get_request_id
from app.constants import API_PREFIX
from app.errors import AppError, ErrorCode
from app.i18n import resolve_request_lang
from app.v1.flow.callbacks import CallbackService, verify_platform_callback

router = APIRouter(prefix=f"{API_PREFIX}/platform", tags=["callbacks"])


def _adapter_factory(request: Request):
    state = request.app.state
    factory = getattr(state, "adapter_factory", None)
    if factory is not None:
        return factory
    adapter = getattr(state, "adapter", None)
    if adapter is not None:
        return lambda _platform: adapter
    return None


def get_callback_service(request: Request, db: Session = Depends(get_db)) -> CallbackService:
    state = request.app.state
    return CallbackService(
        db,
        _adapter_factory(request),
        handlers=getattr(state, "callback_handlers", None),
        approval_service=getattr(state, "approval_service", None),
        approval_service_factory=getattr(state, "approval_service_factory", None),
        notification_service=getattr(state, "notification_service", None),
        notification_service_factory=getattr(state, "notification_service_factory", None),
        automation_engine=getattr(state, "automation_engine", None),
        automation_definitions=getattr(state, "automation_definitions", None),
    )


def require_admin(request: Request, db: Session = Depends(get_db)):
    settings = get_settings_from_app(request)
    token = request.cookies.get(settings.session_cookie_name)
    user = resolve_session_user(db, settings, token)
    # Returned rather than raised: routers mounted on a bare FastAPI() lack the
    # app's AppError handler, so the endpoint converts it via _error_response.
    if user is None:
        return AppError(ErrorCode.UNAUTHORIZED, "未登录或会话已过期", 401,
                        headers={"WWW-Authenticate": "Cookie"})
    if user.role != "platform_admin":
        return AppError(ErrorCode.FORBIDDEN, "当前角色无权执行此操作", 403)
    return user


def _error_response(request: Request, exc: AppError) -> JSONResponse:
    rid = get_request_id(request)
    headers = {**exc.headers, "X-Request-ID": rid or ""}
    return JSONResponse(
        status_code=exc.status_code,
        content=error_envelope(exc.code, exc.message, rid, exc.details or None, lang=resolve_request_lang(request)),
        headers=headers,
    )


def _platform_error_response(request: Request, exc: PlatformError) -> JSONResponse:
    rid = get_request_id(request)
    code = exc.code if str(exc.code).startswith("PLATFORM_") else ErrorCode.PLATFORM_OPERATION_FAILED
    status = 502
    headers = {"X-Request-ID": rid or ""}
    if exc.code == "PLATFORM_RATE_LIMITED":
        status = 429
        retry_after = getattr(exc, "retry_after", None)
        headers["Retry-After"] = str(max(1, int(retry_after))) if retry_after else "5"
    elif exc.code == "PLATFORM_CIRCUIT_OPEN":
        status = 503
        headers["Retry-After"] = "5"
    elif exc.code == "PLATFORM_AUTH_FAILED":
        status = 401
    return JSONResponse(
        status_code=status,
        content=error_envelope(code, exc.message or exc.code, rid, {"raw_status": exc.raw_status}, lang=resolve_request_lang(request)),
        headers=headers,
    )


@router.post("/{platform}/callback")
async def platform_callback(platform: str, request: Request,
                            service: CallbackService = Depends(get_callback_service)):
    raw_body = await request.body()
    # Platforms like WeCom pass signature timestamp/nonce in the query string.
    headers = {**{k.lower(): v for k, v in request.query_params.items()},
               **{k.lower(): v for k, v in request.headers.items()}}
    try:
        result = await service.handle(platform, headers, raw_body)
    except AppError as exc:
        return _error_response(request, exc)
    except PlatformError as exc:
        return _platform_error_response(request, exc)
    status_code = 200
    if isinstance(result, dict):
        if result.get("status") == "failed":
            # Non-2xx so the platform retries failed deliveries.
            status_code = 500
        elif result.get("duplicate") and result.get("status") in ("pending", "running"):
            status_code = 409
    return JSONResponse(status_code=status_code, content=result)


@router.post("/{platform}/webhook/test")
async def webhook_test(platform: str, request: Request,
                       db: Session = Depends(get_db),
                       _admin=Depends(require_admin)):
    if isinstance(_admin, AppError):
        return _error_response(request, _admin)
    raw_body = await request.body()
    headers = {**{k.lower(): v for k, v in request.query_params.items()},
               **{k.lower(): v for k, v in request.headers.items()}}
    try:
        event = await verify_platform_callback(
            platform, headers, raw_body, _adapter_factory(request)
        )
    except AppError as exc:
        return _error_response(request, exc)
    except PlatformError as exc:
        return _platform_error_response(request, exc)
    event_data = {
        "event_id": event.event_id,
        "event_type": event.event_type,
        "tenant_id": event.tenant_id,
        "payload": event.payload,
    }
    return api_ok(request, {
        "ok": True, "platform": platform, **event_data, "event": event_data,
    })


__all__ = ["router", "get_callback_service", "require_admin"]
_erik_seal = "JgoVHBcMAg0RRU0GTEVXVVdTRQAXDA5FSEUNEREVFl9KSgAXDA5LHRwf"
