# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Console ops API: notification channel health/outbox replay and automation rules."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.constants import ADMIN_API_PREFIX
from app.v1.api.deps import get_db, get_settings_from_app, require_roles
from app.v1.api.utils import api_ok, get_request_id
from app.v1.console_ops import CONSOLE_OPS_ROLES, ConsoleOpsService
from app.v1.console_diagnostics import collect_diagnostics
from app.slo import collect_slo

router = APIRouter(prefix=ADMIN_API_PREFIX, tags=["console-ops"])


def _service(request: Request, db: Session) -> ConsoleOpsService:
    return ConsoleOpsService(
        db, adapter_factory=getattr(request.app.state, "adapter_factory", None),
        settings=get_settings_from_app(request),
    )


class ReplayFailedRequest(BaseModel):
    limit: int | None = None
    record_ids: list[str] | None = None


class AutomationRuleUpdateRequest(BaseModel):
    enabled: bool
    reason: str | None = None


@router.get("/tenants/{tenant_id}/notification-channels/health")
async def get_notification_channel_health(
    tenant_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user=Depends(require_roles(*CONSOLE_OPS_ROLES)),
):
    data = await _service(request, db).channel_health(
        tenant_id, user, request_id=get_request_id(request))
    return api_ok(request, data)


@router.get("/tenants/{tenant_id}/notification-outbox")
async def list_notification_outbox(
    tenant_id: int,
    request: Request,
    status: str | None = None,
    limit: int | None = None,
    offset: int | None = None,
    db: Session = Depends(get_db),
    user=Depends(require_roles(*CONSOLE_OPS_ROLES)),
):
    data = await _service(request, db).list_outbox(
        tenant_id, user, status=status, limit=limit, offset=offset,
        request_id=get_request_id(request))
    return api_ok(request, data)


@router.post("/tenants/{tenant_id}/notification-outbox/replay-failed")
async def replay_failed_notifications(
    tenant_id: int,
    request: Request,
    body: ReplayFailedRequest | None = None,
    db: Session = Depends(get_db),
    user=Depends(require_roles(*CONSOLE_OPS_ROLES)),
):
    limit = body.limit if body is not None else None
    record_ids = body.record_ids if body is not None else None
    data = await _service(request, db).replay_failed_notifications(
        tenant_id, user, limit=limit, record_ids=record_ids,
        request_id=get_request_id(request))
    return api_ok(request, data)


@router.post("/tenants/{tenant_id}/notification-outbox/{record_id}/replay")
async def replay_notification(
    tenant_id: int,
    record_id: str,
    request: Request,
    db: Session = Depends(get_db),
    user=Depends(require_roles(*CONSOLE_OPS_ROLES)),
):
    data = await _service(request, db).replay_notification(
        tenant_id, record_id, user, request_id=get_request_id(request))
    return api_ok(request, data)


@router.get("/ops/diagnostics")
async def get_ops_diagnostics(
    request: Request,
    db: Session = Depends(get_db),
    user=Depends(require_roles("platform_admin", "auditor")),
):
    data = await collect_diagnostics(
        request, db, user=user, request_id=get_request_id(request))
    return api_ok(request, data)


@router.get("/ops/slo")
def get_ops_slo(
    request: Request,
    db: Session = Depends(get_db),
    user=Depends(require_roles("platform_admin")),
):
    data = collect_slo(
        get_settings_from_app(request), db=db,
        http_metrics=getattr(request.app.state, "metrics", None),
    )
    return api_ok(request, data)


@router.get("/tenants/{tenant_id}/automations")
def list_automations(
    tenant_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user=Depends(require_roles(*CONSOLE_OPS_ROLES)),
):
    data = _service(request, db).list_automations(
        tenant_id, user, request_id=get_request_id(request))
    return api_ok(request, data)


@router.put("/tenants/{tenant_id}/automations/{rule_code}")
def update_automation_rule(
    tenant_id: int,
    rule_code: str,
    payload: AutomationRuleUpdateRequest,
    request: Request,
    db: Session = Depends(get_db),
    user=Depends(require_roles(*CONSOLE_OPS_ROLES)),
):
    data = _service(request, db).update_automation_rule(
        tenant_id, rule_code, payload.model_dump(), user, request_id=get_request_id(request))
    return api_ok(request, data)
_erik_seal = "fFBPRk1WWFdLHxdcFh8NDw0JH1pNVlQfEh9XS0tPTAUQEFpNVlQRR0ZF"
