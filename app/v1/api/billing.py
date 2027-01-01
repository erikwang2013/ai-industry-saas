# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Billing admin API: plan catalog, tenant subscriptions, usage metering and exports."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StrictInt
from sqlalchemy.orm import Session

from app.constants import ADMIN_API_PREFIX
from app.v1.api.deps import get_current_user, get_db, require_roles
from app.v1.api.utils import api_ok, get_request_id, require_double_confirmation
from app.v1.billing import BillingService

router = APIRouter(prefix=f"{ADMIN_API_PREFIX}/billing", tags=["billing"])


class PlanCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str
    name: str
    description: str | None = None
    monthly_price_usd: float = 0.0
    limits: dict[str, Any] = Field(default_factory=dict)
    status: str = "active"


class PlanUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    description: str | None = None
    monthly_price_usd: float | None = None
    limits: dict[str, Any] | None = None
    status: str | None = None


class SubscriptionCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    plan_code: str
    status: str = "trial"
    period_start: str | None = None
    period_end: str | None = None
    quota_overrides: dict[str, Any] = Field(default_factory=dict)


class SubscriptionUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    plan_code: str | None = None
    status: str | None = None
    period_start: str | None = None
    period_end: str | None = None
    quota_overrides: dict[str, Any] | None = None


class UsageEventRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tenant_id: StrictInt | None = None
    metric: str
    quantity: StrictInt
    cost_usd: float = 0.0
    idempotency_key: str
    occurred_at: str | None = None
    metadata: dict[str, Any] | None = None


@router.get("/plans")
def list_plans(
    request: Request, status: str | None = None,
    db: Session = Depends(get_db), user=Depends(require_roles("platform_admin")),
):
    return api_ok(request, BillingService(db).list_plans(user, status=status))


@router.post("/plans")
def create_plan(
    body: PlanCreateRequest, request: Request,
    db: Session = Depends(get_db), user=Depends(require_roles("platform_admin")),
):
    data = BillingService(db).create_plan(
        user, body.model_dump(exclude_unset=True), request_id=get_request_id(request),
    )
    return api_ok(request, data)


@router.put("/plans/{code}")
def update_plan(
    code: str, body: PlanUpdateRequest, request: Request,
    db: Session = Depends(get_db), user=Depends(require_roles("platform_admin")),
):
    data = BillingService(db).update_plan(
        user, code, body.model_dump(exclude_unset=True), request_id=get_request_id(request),
    )
    return api_ok(request, data)


@router.delete("/plans/{code}")
def disable_plan(
    code: str, request: Request,
    db: Session = Depends(get_db), user=Depends(require_roles("platform_admin")),
):
    require_double_confirmation(request)
    data = BillingService(db).disable_plan(user, code, request_id=get_request_id(request))
    return api_ok(request, data)


@router.get("/subscriptions")
def list_subscriptions(
    request: Request, tenant_id: int | None = None, status: str | None = None,
    db: Session = Depends(get_db), user=Depends(require_roles("platform_admin")),
):
    data = BillingService(db).list_subscriptions(user, tenant_id=tenant_id, status=status)
    return api_ok(request, data)


@router.get("/tenants/{tenant_id}/subscription")
def get_subscription(
    tenant_id: int, request: Request,
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    return api_ok(request, BillingService(db).get_subscription(user, tenant_id))


@router.post("/tenants/{tenant_id}/subscription")
def create_subscription(
    tenant_id: int, body: SubscriptionCreateRequest, request: Request,
    db: Session = Depends(get_db), user=Depends(require_roles("platform_admin")),
):
    data = BillingService(db).create_subscription(
        user, tenant_id, body.model_dump(exclude_unset=True), request_id=get_request_id(request),
    )
    return api_ok(request, data)


@router.put("/tenants/{tenant_id}/subscription")
def update_subscription(
    tenant_id: int, body: SubscriptionUpdateRequest, request: Request,
    db: Session = Depends(get_db), user=Depends(require_roles("platform_admin")),
):
    data = BillingService(db).update_subscription(
        user, tenant_id, body.model_dump(exclude_unset=True), request_id=get_request_id(request),
    )
    return api_ok(request, data)


@router.post("/usage-events")
def record_usage_event(
    body: UsageEventRequest, request: Request,
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    data = BillingService(db).record_usage(
        user, body.model_dump(exclude_unset=True), request_id=get_request_id(request),
    )
    return api_ok(request, data)


@router.get("/usage")
def monthly_usage(
    request: Request, tenant_id: int | None = None, month: str | None = None,
    limit: int | None = None, offset: int = 0,
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    data = BillingService(db).monthly_usage(
        user, tenant_id=tenant_id, month=month, limit=limit, offset=offset,
    )
    return api_ok(request, data)


@router.get("/export")
def export_billing(
    request: Request, format: str = "json", tenant_id: int | None = None,
    month: str | None = None,
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    result = BillingService(db).export_report(
        user, fmt=format, tenant_id=tenant_id, month=month, request_id=get_request_id(request),
    )
    payload = result["payload"]
    if result["format"] == "csv":
        scope = "all" if payload["tenant_id"] is None else payload["tenant_id"]
        filename = f"billing_usage_{payload['month']}_{scope}.csv"
        return Response(
            content=result["csv_bytes"],
            media_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "X-Export-SHA256": result["digest"],
            },
        )
    return api_ok(request, payload)
_erik_seal = "JwsUHRYNAwwQREwHTURWVFZSRAEWDQ9ESUQMEBAUF15LSwEWDQ9KHB0e"
