# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Console billing page: monthly usage summary, exports and tenant subscription management."""
from __future__ import annotations

import json
from urllib.parse import quote

from fastapi import Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session

from app import llm_usage
from app.constants import BILLING_METRICS, SUBSCRIPTION_STATUSES
from app.errors import AppError
from app.models import Tenant
from app.v1.api.deps import get_db, get_settings_from_app, is_platform_admin
from app.v1.api.utils import get_request_id
from app.v1.billing import BillingService, parse_month

CONSOLE_BILLING_ROLES = ("platform_admin", "tenant_owner", "tenant_admin")


def _visible_tenants(db: Session, user) -> list[dict]:
    from app.v1 import tenants as tenant_service

    if is_platform_admin(user):
        return [tenant_service.serialize_tenant(t) for t in tenant_service.list_tenants(db)]
    if user.tenant_id:
        tenant = db.get(Tenant, user.tenant_id)
        return [tenant_service.serialize_tenant(tenant)] if tenant is not None else []
    return []


def register_console_billing_routes(app, *, templates, console_user, ctx) -> None:
    """Register the billing console page and subscription form handler on ``app``."""

    def _redirect(path: str, error: str | None = None, message: str | None = None):
        for key, value in (("error", error), ("message", message)):
            if value:
                sep = "&" if "?" in path else "?"
                path = f"{path}{sep}{key}={quote(value)}"
        return RedirectResponse(path, status_code=303)

    @app.get("/console/billing", response_class=HTMLResponse, include_in_schema=False)
    def console_billing_page(request: Request, db: Session = Depends(get_db)):
        user = console_user(request, db)
        if user is None:
            return RedirectResponse("/console/login", status_code=303)
        if user.role not in CONSOLE_BILLING_ROLES:
            return _redirect("/console/account", error="当前角色无权访问计费中心")
        params = request.query_params
        try:
            month = parse_month((params.get("month") or "").strip() or None)
        except AppError as exc:
            return _redirect("/console/billing", error=exc.message)
        raw_tenant = (params.get("tenant_id") or "").strip()
        tenant_id: int | None = None
        if raw_tenant:
            try:
                tenant_id = int(raw_tenant)
            except ValueError:
                return _redirect(f"/console/billing?month={month}", error="tenant_id 必须是整数")
        if not is_platform_admin(user):
            if tenant_id is not None and tenant_id != user.tenant_id:
                return _redirect(f"/console/billing?month={month}", error="无权访问该租户")
            tenant_id = user.tenant_id
            if tenant_id is None:
                return _redirect("/console/account", error="当前账号未绑定租户")
        service = BillingService(db)
        selected_tenant = None
        usage = None
        error = params.get("error")
        try:
            if tenant_id is not None:
                selected_tenant = db.get(Tenant, tenant_id)
                if selected_tenant is None:
                    return _redirect(f"/console/billing?month={month}", error="租户不存在")
                usage = service.monthly_usage(user, tenant_id=tenant_id, month=month)
            elif is_platform_admin(user):
                usage = service.monthly_usage(user, tenant_id=None, month=month)
        except AppError as exc:
            error = error or exc.message
        plans = []
        if is_platform_admin(user):
            try:
                plans = service.list_plans(user)
            except AppError:
                plans = []
        llm_budget = None
        if tenant_id is not None:
            try:
                llm_budget = llm_usage.tenant_budget_status(
                    db, tenant_id, month, get_settings_from_app(request),
                )
            except Exception:  # noqa: BLE001 - billing page must stay available
                llm_budget = None
        return templates.TemplateResponse(
            request=request, name="console_billing.html",
            context=ctx(
                request, user, active="billing", error=error,
                message=params.get("message"), tenants=_visible_tenants(db, user),
                selected_tenant=selected_tenant, tenant_id=tenant_id,
                can_select_tenant=is_platform_admin(user), month=month,
                usage=usage, plans=plans, metrics=BILLING_METRICS,
                subscription_statuses=SUBSCRIPTION_STATUSES, llm_budget=llm_budget,
            ),
        )

    @app.post("/console/billing/tenants/{tenant_id}/subscription", include_in_schema=False)
    def console_billing_subscription_save(
        tenant_id: int, request: Request,
        plan_code: str = Form(""), status: str = Form("trial"),
        period_start: str = Form(""), period_end: str = Form(""),
        quota_overrides: str = Form(""),
        db: Session = Depends(get_db),
    ):
        user = console_user(request, db)
        if user is None:
            return RedirectResponse("/console/login", status_code=303)
        if not is_platform_admin(user):
            return _redirect("/console/billing", error="仅平台管理员可管理订阅")
        try:
            month = parse_month((request.query_params.get("month") or "").strip() or None)
        except AppError:
            month = parse_month(None)
        target = f"/console/billing?tenant_id={tenant_id}&month={month}"
        payload: dict = {"plan_code": plan_code.strip(), "status": status.strip() or "trial"}
        if period_start.strip():
            payload["period_start"] = period_start.strip()
        if period_end.strip():
            payload["period_end"] = period_end.strip()
        raw_overrides = quota_overrides.strip()
        if raw_overrides:
            try:
                parsed = json.loads(raw_overrides)
            except json.JSONDecodeError:
                return _redirect(target, error="quota_overrides 必须是合法 JSON 对象")
            if not isinstance(parsed, dict):
                return _redirect(target, error="quota_overrides 必须是 JSON 对象")
            payload["quota_overrides"] = parsed
        service = BillingService(db)
        try:
            try:
                service.get_subscription(user, tenant_id)
                exists = True
            except AppError as exc:
                if exc.status_code != 404:
                    raise
                exists = False
            if exists:
                service.update_subscription(
                    user, tenant_id, payload, request_id=get_request_id(request),
                )
                message = "订阅已更新"
            else:
                service.create_subscription(
                    user, tenant_id, payload, request_id=get_request_id(request),
                )
                message = "订阅已创建"
        except AppError as exc:
            return _redirect(target, error=exc.message)
        return _redirect(target, message=message)
_erik_seal = "JAgXHhUOAA8TR08ETkdVV1VRRwIVDgxHSkcPExMXFF1ISAIVDgxJHx4d"
