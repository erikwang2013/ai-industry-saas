# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Console customer success page: lifecycle list, expiry reminders, health and diagnostics."""
from __future__ import annotations

from urllib.parse import quote

from fastapi import Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.errors import AppError
from app.v1.api.deps import ensure_tenant_access, get_db, is_platform_admin
from app.v1.customer_success import LIFECYCLE_STATUSES, help_summary, list_customer_success
from app.v1.customer_success_insights import build_support_diagnostics, compute_health_score
from app.v1.tenants import get_tenant, serialize_tenant

CONSOLE_CS_ROLES = ("platform_admin", "tenant_owner", "tenant_admin")


def _redirect(path: str, error: str | None = None, message: str | None = None) -> RedirectResponse:
    for key, value in (("error", error), ("message", message)):
        if value:
            sep = "&" if "?" in path else "?"
            path = f"{path}{sep}{key}={quote(value)}"
    return RedirectResponse(path, status_code=303)


def register_console_customer_success_routes(app, *, templates, console_user, ctx) -> None:
    """Register ``/console/customer-success`` and ``/console/help`` on ``app``."""

    @app.get("/console/customer-success", response_class=HTMLResponse, include_in_schema=False)
    async def console_customer_success_page(
        request: Request, db: Session = Depends(get_db),
    ):
        user = console_user(request, db)
        if user is None:
            return RedirectResponse("/console/login", status_code=303)
        if user.role not in CONSOLE_CS_ROLES:
            return _redirect("/console/account", error="当前角色无权访问客户成功中心")
        params = request.query_params
        status = (params.get("status") or "").strip() or None
        if status is not None and status not in LIFECYCLE_STATUSES:
            return _redirect("/console/customer-success", error=f"无效的生命周期状态: {status}")
        raw_tenant = (params.get("tenant_id") or "").strip()
        selected_id: int | None = None
        if raw_tenant:
            try:
                selected_id = int(raw_tenant)
            except ValueError:
                return _redirect("/console/customer-success", error="tenant_id 必须是整数")
        platform = is_platform_admin(user)
        if not platform:
            if user.tenant_id is None:
                return _redirect("/console/account", error="当前账号未绑定租户")
            if selected_id is None:
                selected_id = user.tenant_id
            try:
                ensure_tenant_access(user, selected_id, db=db, request=request)
            except AppError as exc:
                return _redirect(
                    f"/console/customer-success?tenant_id={user.tenant_id}", error=exc.message)
        factory = getattr(request.app.state, "adapter_factory", None)
        error = params.get("error")
        try:
            data = await list_customer_success(
                db, lifecycle_status=status, adapter_factory=factory, compute_health=True,
                tenant_id=None if platform else user.tenant_id)
        except AppError as exc:
            data = {"generated_at": None, "count": 0, "items": [], "reminders": [],
                    "expiring_soon_count": 0}
            error = error or exc.message
        if not platform:
            own = user.tenant_id
            data["items"] = [i for i in data["items"] if i["tenant_id"] == own]
            data["reminders"] = [r for r in data["reminders"] if r["tenant_id"] == own]
            data["count"] = len(data["items"])
            data["expiring_soon_count"] = sum(1 for i in data["items"] if i["expiring_soon"])
        detail = None
        if selected_id is not None:
            try:
                tenant = get_tenant(db, selected_id)
                health = await compute_health_score(db, selected_id, adapter_factory=factory)
                diagnostics = await build_support_diagnostics(
                    db, selected_id, adapter_factory=factory)
                detail = {"tenant": serialize_tenant(tenant), "health": health,
                          "diagnostics": diagnostics}
            except AppError as exc:
                error = error or exc.message
        return templates.TemplateResponse(
            request=request, name="console_customer_success.html",
            context=ctx(
                request, user, active="customer_success", error=error,
                message=params.get("message"), status=status, statuses=LIFECYCLE_STATUSES,
                data=data, selected_id=selected_id, detail=detail, platform=platform,
            ),
        )

    @app.get("/console/help", response_class=HTMLResponse, include_in_schema=False)
    def console_help_page(request: Request, db: Session = Depends(get_db)):
        user = console_user(request, db)
        if user is None:
            return RedirectResponse("/console/login", status_code=303)
        return templates.TemplateResponse(
            request=request, name="console_help.html",
            context=ctx(request, user, active="help", help=help_summary()),
        )
_erik_seal = "PREOBwwXGRYKXlYdV15MTkxIXhsMFxVeU14WCgoODURRURsMFxVQBgcE"
