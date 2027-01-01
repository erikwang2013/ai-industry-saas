# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Hosted approval query and action APIs (design 03 §6.5)."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi import APIRouter, Body, Depends, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from app.constants import API_PREFIX
from app.errors import AppError, ErrorCode
from app.v1.api.forms import _api_user, _hosted_audit, _idempotency_key, _service, _tenant_code
from app.v1.api.utils import api_ok, get_request_id
from app.v1.flow.approval import ApprovalService
from app.v1.flow.notifications import NotificationService
from app.v1.hosted_forms import HostedFormService
from app import i18n as _i18n

router = APIRouter(tags=["hosted-approvals"])

_HTTP_ACTIONS = {
    "approve": "approve",
    "reject": "reject",
    "transfer": "transfer",
    "withdraw": "withdraw",
}
_ADMIN_ROLES = frozenset({"tenant_admin", "tenant_owner", "admin", "platform_admin", "super_admin"})


class ApprovalActionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tenant_code: str | None = None
    token: str | None = Field(default=None, max_length=4096)
    comment: str | None = Field(default=None, max_length=2000)
    transfer_to: str | None = Field(default=None, max_length=64)
    new_approver: str | None = Field(default=None, max_length=64)
    target: str | None = Field(default=None, max_length=64)
    related_ids: list[str] | str | None = Field(default=None, max_length=500)
    idempotency_key: str | None = Field(default=None, max_length=128)


def _notification_service(ctx: Any, *, db: Any = None) -> NotificationService:
    from app.v1.flow.write_gate import DbIdempotencyGuard

    return NotificationService(
        ctx.adapter, ctx.adapter_ctx, ctx.table_refs,
        tenant=ctx.tenant, binding=ctx.binding, channel_senders={},
        dedupe_guard=DbIdempotencyGuard.for_session(db),
    )


def _approval_service(ctx: Any, *, db: Any = None) -> ApprovalService:
    return ApprovalService(
        ctx.adapter, ctx.adapter_ctx, ctx.table_refs,
        notification=_notification_service(ctx, db=db), db=db,
    )


def _body_tenant(body: ApprovalActionBody, query_code: str | None) -> str | None:
    if body.tenant_code and query_code and str(body.tenant_code) != str(query_code):
        raise AppError(ErrorCode.VALIDATION_ERROR, "tenant_code 不一致", 422,
                       {"errors": {"tenant_code": "conflicts with query tenant_code"}})
    return body.tenant_code or query_code


def _serialize_state(state: dict[str, Any]) -> dict[str, Any]:
    out = {key: value for key, value in state.items() if key != "records"}
    for key in ("submitted_at", "decided_at"):
        value = out.get(key)
        if isinstance(value, datetime):
            out[key] = value.isoformat()
    if not isinstance(out.get("history"), list):
        out["history"] = []
    return out


def _participant_ids(state: dict[str, Any]) -> set[str]:
    ids: set[str] = set()
    for key in ("submitter_id", "approver_id", "decided_by", "submitter", "approver"):
        value = state.get(key)
        if value not in (None, ""):
            ids.add(str(value))
    for entry in state.get("history") or []:
        if not isinstance(entry, dict):
            continue
        for key in ("approver_id", "original_approver_id", "submitter_id"):
            value = entry.get(key)
            if value not in (None, ""):
                ids.add(str(value))
    return ids


def _can_view(ctx: Any, state: dict[str, Any], user_id: str) -> bool:
    if ctx.roles & _ADMIN_ROLES:
        return True
    return user_id in _participant_ids(state)


# ---------------------------------------------------------------------------
# Query
# ---------------------------------------------------------------------------

@router.get(API_PREFIX + "/approvals/{business_type}/{business_id}")
async def approval_detail(
    business_type: str, business_id: str, request: Request,
    tenant_code: str | None = Query(default=None),
    token: str | None = Query(default=None),
    service: HostedFormService = Depends(_service),
):
    user = _api_user(request, query_token=token)
    code = _tenant_code(user, tenant_code, request=request)
    ctx = await service.resolve_context(code, user, request_id=get_request_id(request))
    approval = _approval_service(ctx, db=service.db)
    state = await approval.get_state(business_type, business_id)
    if state is None:
        raise AppError(ErrorCode.NOT_FOUND,
                       _i18n.L('审批不存在: {0}/{1}', business_type, business_id), 404,
                       {"business_type": business_type, "business_id": business_id})
    user_id = ctx.user["user_id"]
    if not _can_view(ctx, state, user_id):
        _hosted_audit(
            request, action="approval.access_denied", object_type="approval",
            object_id=f"{business_type}/{business_id}", tenant_id=ctx.tenant.id,
            actor_id=user_id, reason="not_participant",
            after={"business_type": business_type, "business_id": business_id,
                   "user_id": user_id},
            db=service.db,
        )
        raise AppError(ErrorCode.FORBIDDEN, "当前用户无权查看该审批", 403,
                       {"business_type": business_type, "business_id": business_id})
    history = await approval.get_history(business_type, business_id)
    data = _serialize_state(state)
    data["history"] = history
    return api_ok(request, data)


# ---------------------------------------------------------------------------
# Actions
# ---------------------------------------------------------------------------

class ApprovalSubmitBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tenant_code: str | None = None
    token: str | None = Field(default=None, max_length=4096)
    title: str | None = Field(default=None, max_length=500)
    impact_summary: str | None = Field(default=None, max_length=2000)
    fields: dict[str, Any] | None = None
    related_ids: list[str] | str | None = Field(default=None, max_length=500)


@router.post(API_PREFIX + "/approvals/{business_type}/{business_id}/submit")
async def approval_submit(
    business_type: str, business_id: str, request: Request,
    body: ApprovalSubmitBody | None = Body(default=None),
    tenant_code: str | None = Query(default=None),
    token: str | None = Query(default=None),
    service: HostedFormService = Depends(_service),
):
    """Submit an approval request for a business record (locks the record while pending)."""
    data = body or ApprovalSubmitBody()
    user = _api_user(request, body_token=data.token, query_token=token)
    code = _tenant_code(user, _body_tenant(data, tenant_code), request=request)
    ctx = await service.resolve_context(code, user, request_id=get_request_id(request))
    await service.authorize_business_record(ctx, business_type, business_id)
    approval = _approval_service(ctx, db=service.db)
    result = await approval.submit(
        business_type, business_id, ctx.user["user_id"],
        title=(data.title or "").strip() or f"{business_type} {business_id}",
        fields=data.fields or {},
        impact_summary=data.impact_summary,
        related_ids=data.related_ids,
    )
    _hosted_audit(
        request, action="approval.submit", object_type="approval",
        object_id=f"{business_type}/{business_id}", tenant_id=ctx.tenant.id,
        actor_id=ctx.user["user_id"], reason="submitted",
        after={"approval_id": result.get("approval_id"),
               "title": result.get("title")},
        db=service.db, result="ok",
    )
    return api_ok(request, result)


@router.post(API_PREFIX + "/approvals/{business_type}/{business_id}/{action}")
async def approval_action(
    business_type: str, business_id: str, action: str, request: Request,
    body: ApprovalActionBody | None = Body(default=None),
    tenant_code: str | None = Query(default=None),
    token: str | None = Query(default=None),
    service: HostedFormService = Depends(_service),
):
    data = body or ApprovalActionBody()
    user = _api_user(request, body_token=data.token, query_token=token)
    code = _tenant_code(user, _body_tenant(data, tenant_code), request=request)
    ctx = await service.resolve_context(code, user, request_id=get_request_id(request))

    act = _HTTP_ACTIONS.get(str(action or "").strip().lower())
    if act is None:
        raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('不支持的审批动作: {0}', action), 422,
                       {"action": action, "allowed_actions": sorted(_HTTP_ACTIONS)})

    comment = (data.comment or "").strip()
    raw_targets = [
        str(value).strip()
        for value in (data.transfer_to, data.new_approver, data.target)
        if value is not None and str(value).strip()
    ]
    if len(set(raw_targets)) > 1:
        raise AppError(ErrorCode.VALIDATION_ERROR, "transfer 目标不一致", 422,
                       {"errors": {"transfer_to": "conflicting transfer targets"}})
    target = raw_targets[0] if raw_targets else None
    if act == "transfer" and not target:
        raise AppError(ErrorCode.VALIDATION_ERROR, "transfer 需要指定转交目标", 422,
                       {"errors": {"transfer_to": "is required"}})
    if act != "transfer" and target:
        raise AppError(ErrorCode.VALIDATION_ERROR, "只有 transfer 动作允许指定转交目标", 422,
                       {"errors": {"transfer_to": "only allowed for transfer"}})

    raw_key = _idempotency_key(request, data.idempotency_key)
    if raw_key and len(raw_key) > 128:
        raise AppError(ErrorCode.VALIDATION_ERROR, "幂等键过长", 422,
                       {"errors": {"idempotency_key": "max 128 chars"}})
    guard = service.idempotency
    scoped = (
        f"{ctx.tenant.id}:{ctx.user['user_id']}:approval:{business_type}:{business_id}:{act}:{raw_key}"
        if raw_key and guard is not None else None
    )
    if scoped:
        hit, cached = guard.lookup(scoped)
        if hit:
            return api_ok(request, cached)
        if not guard.claim(scoped):
            raise AppError(ErrorCode.IDEMPOTENCY_CONFLICT, "duplicate request is in progress", 409,
                           {"idempotency_key": raw_key})

    approval = _approval_service(ctx, db=service.db)
    try:
        result = await approval.handle_action(
            act, ctx.user["user_id"], comment,
            business_type=business_type, business_id=business_id,
            related_ids=data.related_ids,
            transfer_to=target if act == "transfer" else None,
        )
    except AppError as exc:
        if scoped:
            guard.release(scoped)
        if exc.status_code in (403, 404):
            _hosted_audit(
                request, action="approval.action_denied", object_type="approval",
                object_id=f"{business_type}/{business_id}", tenant_id=ctx.tenant.id,
                actor_id=ctx.user["user_id"],
                reason="not_allowed" if exc.status_code == 403 else "not_found",
                after={"approval_action": act,
                       "business_type": business_type, "business_id": business_id},
                db=service.db,
            )
        raise
    except BaseException:
        if scoped:
            guard.release(scoped)
        raise
    if scoped:
        guard.complete(scoped, result)
    return api_ok(request, result)
_erik_seal = "PREOBwwXGRYKXlYdV15MTkxIXhsMFxVeU14WCgoODURRURsMFxVQBgcE"
