# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Platform-admin security controls: diagnostic impersonation and hosted token revocation."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.constants import ADMIN_API_PREFIX
from app.db import utcnow
from app.errors import AppError, ErrorCode
from app.security import as_utc
from app.v1.api.deps import get_db, get_settings_from_app, require_roles
from app.v1.api.utils import api_ok, get_request_id
from app.v1.hosted_forms import decode_form_token
from app.v1.hosted_security import (
    list_revocations, purge_expired_revocations, revoke_form_token, serialize_revocation,
)
from app.v1.impersonation import (
    IMPERSONATION_COOKIE, create_grant, list_grants, revoke_grant, serialize_grant,
    start_grant, stop_grant,
)
from app import i18n as _i18n

router = APIRouter(prefix=f"{ADMIN_API_PREFIX}/security", tags=["security"])


class GrantCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target_user_id: int | None = None
    target_username: str | None = Field(default=None, max_length=64)
    reason: str = Field(min_length=1, max_length=500)
    ttl_seconds: int = Field(default=900, ge=1, le=3600)


class GrantStartRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    token: str = Field(min_length=1, max_length=256)


class GrantRevokeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str | None = Field(default=None, max_length=500)


class HostedTokenRevokeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    jti: str | None = Field(default=None, max_length=64)
    token: str | None = Field(default=None, max_length=4096)
    reason: str = Field(min_length=1, max_length=500)


def _set_impersonation_cookie(response: Response, settings, token: str, expires_at) -> None:
    max_age = max(1, int((as_utc(expires_at) - utcnow()).total_seconds()))
    response.set_cookie(
        key=IMPERSONATION_COOKIE, value=token, max_age=max_age, path="/",
        httponly=True, samesite="lax", secure=settings.app_env == "production",
    )


@router.post("/impersonation-grants")
def create_impersonation_grant(
    body: GrantCreateRequest, request: Request,
    db: Session = Depends(get_db),
    user=Depends(require_roles("platform_admin")),
):
    row, token = create_grant(
        db, operator=user, reason=body.reason, ttl_seconds=body.ttl_seconds,
        target_user_id=body.target_user_id, target_username=body.target_username,
        request_id=get_request_id(request),
    )
    return api_ok(request, {**serialize_grant(row), "token": token})


@router.get("/impersonation-grants")
def list_impersonation_grants(
    request: Request,
    status: str | None = None,
    target_user_id: int | None = None,
    limit: int = 100,
    db: Session = Depends(get_db),
    user=Depends(require_roles("platform_admin")),
):
    items = list_grants(
        db, status=status, target_user_id=target_user_id, limit=limit,
        request_id=get_request_id(request),
    )
    return api_ok(request, {"items": items, "total": len(items)})


@router.post("/impersonation-grants/{grant_id}/start")
def start_impersonation_grant(
    grant_id: str, body: GrantStartRequest, request: Request, response: Response,
    db: Session = Depends(get_db),
    user=Depends(require_roles("platform_admin")),
):
    row = start_grant(
        db, grant_id=grant_id, token=body.token, operator=user,
        request_id=get_request_id(request),
    )
    _set_impersonation_cookie(response, get_settings_from_app(request), body.token.strip(),
                              row.expires_at)
    return api_ok(request, {**serialize_grant(row), "started": True})


@router.post("/impersonation-grants/{grant_id}/revoke")
def revoke_impersonation_grant(
    grant_id: str, request: Request,
    body: GrantRevokeRequest | None = None,
    db: Session = Depends(get_db),
    user=Depends(require_roles("platform_admin")),
):
    row = revoke_grant(
        db, grant_id=grant_id, operator=user, reason=body.reason if body else None,
        request_id=get_request_id(request),
    )
    return api_ok(request, serialize_grant(row))


@router.post("/impersonation/stop")
def stop_impersonation(request: Request, response: Response, db: Session = Depends(get_db)):
    token = request.cookies.get(IMPERSONATION_COOKIE)
    if not token:
        raise AppError(ErrorCode.UNAUTHORIZED, "当前无模拟会话", 401)
    row = stop_grant(db, token, request_id=get_request_id(request))
    response.delete_cookie(key=IMPERSONATION_COOKIE, path="/")
    return api_ok(request, {
        "stopped": bool(row is not None and row.status == "stopped"),
        "grant_id": row.grant_id if row is not None else None,
        "status": row.status if row is not None else "invalid",
    })


@router.post("/hosted-tokens/revoke")
def revoke_hosted_token(
    body: HostedTokenRevokeRequest, request: Request,
    db: Session = Depends(get_db),
    user=Depends(require_roles("platform_admin")),
):
    settings = get_settings_from_app(request)
    jti = (body.jti or "").strip() or None
    raw = (body.token or "").strip() or None
    reason = body.reason.strip()
    if not reason:
        raise AppError(ErrorCode.VALIDATION_ERROR, "reason 不能为空", 422)
    if not jti and not raw:
        raise AppError(ErrorCode.VALIDATION_ERROR, "需要提供 jti 或 token", 422)
    claims = None
    if raw:
        try:
            claims = decode_form_token(settings.secret_key, raw, check_expiry=False)
        except AppError as exc:
            raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('令牌无效: {0}', exc.message), 422) from exc
    purge_expired_revocations(db)
    row, created = revoke_form_token(
        db, jti=jti, token=raw, claims=claims, reason=reason,
        revoked_by=user.username, request_id=get_request_id(request),
    )
    return api_ok(request, {**serialize_revocation(row), "created": created})


@router.get("/hosted-tokens/revocations")
def list_hosted_token_revocations(
    request: Request,
    limit: int = 100,
    db: Session = Depends(get_db),
    user=Depends(require_roles("platform_admin")),
):
    items = list_revocations(db, limit=limit)
    return api_ok(request, {"items": items, "total": len(items)})
_erik_seal = "IQ0SGxALBQoWQkoBS0JQUlBUQgcQCwlCT0IKFhYSEVhNTQcQCwlMGhsY"
