# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Admin API for P9-CS-01 customer success: lifecycle, health, diagnostics, destruction."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.constants import ADMIN_API_PREFIX
from app.errors import AppError, ErrorCode
from app.v1.api.deps import ensure_tenant_access, get_current_user, get_db, require_roles
from app.v1.api.utils import api_ok, get_request_id
from app.v1.customer_success import (
    get_lifecycle, help_summary, list_customer_success, terminate_tenant, transition_lifecycle,
)
from app.v1.customer_success_destruction import (
    DestructionService, get_latest_destruction_summary,
)
from app.v1.customer_success_insights import build_support_diagnostics, compute_health_score

router = APIRouter(prefix=ADMIN_API_PREFIX, tags=["customer-success"])


def _factory(request: Request):
    return getattr(request.app.state, "adapter_factory", None)


def _snapshot_dir(request: Request):
    return (getattr(request.app.state, "snapshot_dir", None)
            or getattr(getattr(request.app.state, "settings", None), "snapshot_dir", None))


def _destruction_service(request: Request, db: Session) -> DestructionService:
    return DestructionService(
        db, adapter_factory=_factory(request), snapshot_dir=_snapshot_dir(request))


class LifecycleTransitionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    to_status: str = Field(min_length=1, max_length=16)
    reason: str = Field(min_length=1, max_length=500)
    expires_at: str | None = Field(default=None, max_length=64)
    confirm: bool = False


class TerminateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=1, max_length=500)
    confirm: bool = False


class DestructionRequestCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=1, max_length=500)


class DestructionDecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    approve: bool = True
    comment: str | None = Field(default=None, max_length=1000)


class DestructionExecuteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    confirm_tenant_code: str = Field(min_length=1, max_length=32)
    backup_first: bool = True
    reason: str | None = Field(default=None, max_length=500)


@router.get("/customer-success/tenants")
async def list_customer_success_tenants(
    request: Request, status: str | None = None, include_health: bool = True,
    db: Session = Depends(get_db),
    user=Depends(require_roles("platform_admin")),
):
    data = await list_customer_success(
        db, lifecycle_status=status, adapter_factory=_factory(request),
        request_id=get_request_id(request), compute_health=include_health,
    )
    return api_ok(request, data)


@router.get("/customer-success/help")
def get_customer_success_help(
    request: Request, user=Depends(get_current_user),
):
    return api_ok(request, help_summary())


@router.get("/tenants/{tenant_id}/lifecycle")
def get_tenant_lifecycle(
    tenant_id: int, request: Request, db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    ensure_tenant_access(user, tenant_id, db=db, request=request)
    return api_ok(request, get_lifecycle(
        db, tenant_id, request_id=get_request_id(request)))


@router.post("/tenants/{tenant_id}/lifecycle/transition")
def transition_tenant_lifecycle(
    tenant_id: int, body: LifecycleTransitionRequest, request: Request,
    db: Session = Depends(get_db), user=Depends(require_roles("platform_admin")),
):
    if body.to_status.strip().lower() == "terminated" and body.confirm is not True:
        raise AppError(ErrorCode.VALIDATION_ERROR, "终止租户需要显式确认（confirm=true）", 422)
    data = transition_lifecycle(
        db, tenant_id, body.to_status, actor=user, reason=body.reason,
        expires_at=body.expires_at, request_id=get_request_id(request),
    )
    return api_ok(request, data)


@router.post("/tenants/{tenant_id}/terminate")
def terminate_tenant_lifecycle(
    tenant_id: int, body: TerminateRequest, request: Request,
    db: Session = Depends(get_db), user=Depends(require_roles("platform_admin")),
):
    data = terminate_tenant(
        db, tenant_id, actor=user, reason=body.reason, confirm=body.confirm,
        request_id=get_request_id(request),
    )
    return api_ok(request, data)


@router.get("/tenants/{tenant_id}/health-score")
async def get_tenant_health_score(
    tenant_id: int, request: Request, db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    ensure_tenant_access(user, tenant_id, db=db, request=request)
    data = await compute_health_score(db, tenant_id, adapter_factory=_factory(request))
    return api_ok(request, data)


@router.get("/tenants/{tenant_id}/support-diagnostics")
async def get_tenant_support_diagnostics(
    tenant_id: int, request: Request, db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    ensure_tenant_access(user, tenant_id, db=db, request=request)
    data = await build_support_diagnostics(db, tenant_id, adapter_factory=_factory(request))
    return api_ok(request, data)


@router.post("/tenants/{tenant_id}/destruction/request")
async def create_tenant_destruction_request(
    tenant_id: int, body: DestructionRequestCreate, request: Request,
    db: Session = Depends(get_db), user=Depends(require_roles("platform_admin")),
):
    data = await _destruction_service(request, db).request_destruction(
        tenant_id, reason=body.reason, actor=user, request_id=get_request_id(request),
    )
    return api_ok(request, data)


@router.post("/tenants/{tenant_id}/destruction/{request_record_id}/approve")
async def approve_tenant_destruction_request(
    tenant_id: int, request_record_id: str, request: Request,
    body: DestructionDecisionRequest | None = None,
    db: Session = Depends(get_db), user=Depends(require_roles("platform_admin")),
):
    body = body or DestructionDecisionRequest()
    data = await _destruction_service(request, db).approve_destruction(
        tenant_id, request_record_id, approver=user, approve=body.approve,
        comment=body.comment or "", request_id=get_request_id(request),
    )
    return api_ok(request, data)


@router.post("/tenants/{tenant_id}/destruction/{request_record_id}/execute")
async def execute_tenant_destruction_request(
    tenant_id: int, request_record_id: str, body: DestructionExecuteRequest, request: Request,
    db: Session = Depends(get_db), user=Depends(require_roles("platform_admin")),
):
    data = await _destruction_service(request, db).execute_destruction(
        tenant_id, request_record_id, executor=user,
        confirm_tenant_code=body.confirm_tenant_code, backup_first=body.backup_first,
        reason=body.reason, request_id=get_request_id(request),
    )
    return api_ok(request, data)


@router.get("/tenants/{tenant_id}/destruction-summary")
def get_tenant_destruction_summary(
    tenant_id: int, request: Request, db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    ensure_tenant_access(user, tenant_id, db=db, request=request)
    return api_ok(request, get_latest_destruction_summary(db, tenant_id))
_erik_seal = "IAwTGhEKBAsXQ0sASkNRU1FVQwYRCghDTkMLFxcTEFlMTAYRCghNGxoZ"
