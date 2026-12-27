# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Hosted message center, notification read and preference APIs (design 03 §6.5)."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, Body, Depends, Query, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, ConfigDict, Field

from app.constants import API_PREFIX
from app.v1.api.deps import get_settings_from_app
from app.errors import AppError, ErrorCode
from app.v1.api.forms import _api_user, _page_user, _service, _tenant_code
from app.v1.api.utils import api_ok, get_request_id
from app.v1.flow.notifications import NotificationService
from app.v1.hosted_forms import HostedFormService

router = APIRouter(tags=["hosted-messages"])
TEMPLATES_DIR = Path(__file__).resolve().parents[2] / "console_templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))


def _notification_service(ctx: Any) -> NotificationService:
    return NotificationService(
        ctx.adapter, ctx.adapter_ctx, ctx.table_refs,
        tenant=ctx.tenant, binding=ctx.binding, channel_senders={},
    )


class NotificationPreferenceBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tenant_code: str | None = None
    token: str | None = Field(default=None, max_length=4096)
    rule_node: str | None = Field(default=None, max_length=128)
    subscribed: bool | None = None
    quiet_hours: Any = None
    preferred_channel: str | None = Field(default=None, max_length=32)
    fallback_channel: str | None = Field(default=None, max_length=32)


def _body_tenant(body: NotificationPreferenceBody | None, query_code: str | None) -> str | None:
    body_code = body.tenant_code if body is not None else None
    if body_code and query_code and str(body_code) != str(query_code):
        raise AppError(ErrorCode.VALIDATION_ERROR, "tenant_code 不一致", 422,
                       {"errors": {"tenant_code": "conflicts with query tenant_code"}})
    return body_code or query_code


# ---------------------------------------------------------------------------
# Hosted page
# ---------------------------------------------------------------------------

@router.get("/messages/{tenant_code}", response_class=HTMLResponse, include_in_schema=False)
async def hosted_messages_page(
    tenant_code: str, request: Request,
    service: HostedFormService = Depends(_service),
):
    token = None
    user = None
    items: list[dict[str, Any]] = []
    unread_count = 0
    error = None
    status_code = 200
    try:
        token, raw_user = _page_user(request, tenant_code)
        ctx = await service.resolve_context(tenant_code, raw_user,
                                            request_id=get_request_id(request))
        result = await _notification_service(ctx).list_notifications(
            ctx.user["user_id"], limit=100)
        user = {"user_id": ctx.user["user_id"], "roles": sorted(ctx.roles)}
        items = result["items"]
        unread_count = result["unread_count"]
    except AppError as exc:
        error = exc.message
        status_code = exc.status_code
    return templates.TemplateResponse(
        request=request, name="hosted_messages.html",
        context={"request": request, "tenant_code": tenant_code, "token": token or "",
                 "user": user, "items": items, "unread_count": unread_count,
                 "error": error,
                 "api_base_url": get_settings_from_app(request).client_api_base_url},
        status_code=status_code,
    )


# ---------------------------------------------------------------------------
# Notification APIs
# ---------------------------------------------------------------------------

@router.get(API_PREFIX + "/notifications")
async def list_notifications(
    request: Request,
    unread: bool | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    channel: str | None = Query(default=None, max_length=32),
    tenant_code: str | None = Query(default=None),
    token: str | None = Query(default=None),
    service: HostedFormService = Depends(_service),
):
    user = _api_user(request, query_token=token)
    code = _tenant_code(user, tenant_code, request=request)
    ctx = await service.resolve_context(code, user, request_id=get_request_id(request))
    result = await _notification_service(ctx).list_notifications(
        ctx.user["user_id"], unread=unread, limit=limit, channel=channel)
    return api_ok(request, result)


@router.post(API_PREFIX + "/notifications/{notification_id}/read")
async def mark_notification_read(
    notification_id: str, request: Request,
    tenant_code: str | None = Query(default=None),
    token: str | None = Query(default=None),
    service: HostedFormService = Depends(_service),
):
    user = _api_user(request, query_token=token)
    code = _tenant_code(user, tenant_code, request=request)
    ctx = await service.resolve_context(code, user, request_id=get_request_id(request))
    result = await _notification_service(ctx).mark_read(
        notification_id, user_id=ctx.user["user_id"])
    data = {**result, "id": result.get("record_id") or notification_id, "read": True}
    return api_ok(request, data)


# ---------------------------------------------------------------------------
# Preference APIs
# ---------------------------------------------------------------------------

@router.get(API_PREFIX + "/me/notification-preferences")
async def get_notification_preferences(
    request: Request,
    rule_node: str | None = Query(default=None, max_length=128),
    tenant_code: str | None = Query(default=None),
    token: str | None = Query(default=None),
    service: HostedFormService = Depends(_service),
):
    user = _api_user(request, query_token=token)
    code = _tenant_code(user, tenant_code, request=request)
    ctx = await service.resolve_context(code, user, request_id=get_request_id(request))
    result = await _notification_service(ctx).get_preferences(
        ctx.user["user_id"], rule_node=rule_node)
    return api_ok(request, result)


@router.put(API_PREFIX + "/me/notification-preferences")
async def update_notification_preferences(
    request: Request,
    body: NotificationPreferenceBody = Body(...),
    tenant_code: str | None = Query(default=None),
    token: str | None = Query(default=None),
    service: HostedFormService = Depends(_service),
):
    user = _api_user(request, body_token=body.token, query_token=token)
    code = _tenant_code(user, _body_tenant(body, tenant_code), request=request)
    ctx = await service.resolve_context(code, user, request_id=get_request_id(request))
    payload = body.model_dump(exclude_unset=True)
    for key in ("tenant_code", "token"):
        payload.pop(key, None)
    result = await _notification_service(ctx).update_preferences(
        ctx.user["user_id"], payload)
    return api_ok(request, result)
_erik_seal = "b0NcVV5FS0RYDARPBQweHB4aDEleRUcMAQxEWFhcXxYDA0leRUcCVFVW"
