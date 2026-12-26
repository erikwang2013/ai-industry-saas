# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Console admin API: audit query, platform credentials, jobs, tenant agent runs."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.constants import ADMIN_API_PREFIX
from app.v1.api.deps import get_current_user, get_db, require_roles
from app.v1.api.utils import api_ok, get_request_id
from app.v1.console_admin import ConsoleAdminService

router = APIRouter(prefix=ADMIN_API_PREFIX, tags=["console-admin"])


def _service(request: Request, db: Session) -> ConsoleAdminService:
    return ConsoleAdminService(db, adapter_factory=getattr(request.app.state, "adapter_factory", None))


class CredentialCreateRequest(BaseModel):
    platform: str
    credential_key: str
    secret_ref: str
    tenant_id: int | None = None
    scope: dict | None = None
    status: str = "active"


class CredentialUpdateRequest(BaseModel):
    secret_ref: str | None = None
    scope: dict | None = None
    status: str | None = None


@router.get("/audit-logs")
def list_audit_logs(
    request: Request,
    tenant_id: int | None = None,
    action: str | None = None,
    object_type: str | None = None,
    object_id: str | None = None,
    result: str | None = None,
    actor_id: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    limit: int = 100,
    offset: int = 0,
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    data = _service(request, db).list_audit_logs(
        user, tenant_id=tenant_id, action=action, object_type=object_type,
        object_id=object_id, result=result, actor_id=actor_id,
        date_from=date_from, date_to=date_to, limit=limit, offset=offset,
    )
    return api_ok(request, data)


@router.get("/platform-credentials")
def list_credentials(
    request: Request,
    platform: str | None = None,
    tenant_id: int | None = None,
    status: str | None = None,
    db: Session = Depends(get_db),
    user=Depends(require_roles("platform_admin")),
):
    data = _service(request, db).list_credentials(
        user, platform=platform, tenant_id=tenant_id, status=status,
    )
    return api_ok(request, data)


@router.post("/platform-credentials")
def create_credential(
    request: Request,
    body: CredentialCreateRequest,
    db: Session = Depends(get_db),
    user=Depends(require_roles("platform_admin")),
):
    data = _service(request, db).create_credential(
        user, body.model_dump(exclude_none=False), request_id=get_request_id(request),
    )
    return api_ok(request, data)


@router.put("/platform-credentials/{credential_id}")
def update_credential(
    credential_id: int,
    request: Request,
    body: CredentialUpdateRequest,
    db: Session = Depends(get_db),
    user=Depends(require_roles("platform_admin")),
):
    data = _service(request, db).update_credential(
        credential_id, user, body.model_dump(exclude_unset=True),
        request_id=get_request_id(request),
    )
    return api_ok(request, data)


@router.delete("/platform-credentials/{credential_id}")
def delete_credential(
    credential_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user=Depends(require_roles("platform_admin")),
):
    data = _service(request, db).delete_credential(
        credential_id, user, request_id=get_request_id(request),
    )
    return api_ok(request, data)


@router.get("/jobs")
def list_jobs(
    request: Request,
    status: str | None = None,
    alert_flag: bool | None = None,
    job_key: str | None = None,
    tenant_id: int | None = None,
    limit: int = 100,
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    data = _service(request, db).list_jobs(
        user, status=status, alert_flag=alert_flag, job_key=job_key,
        tenant_id=tenant_id, limit=limit,
    )
    return api_ok(request, data)


@router.post("/jobs/{job_id}/retry")
def retry_job(
    job_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user=Depends(require_roles("platform_admin")),
):
    data = _service(request, db).retry_job(
        job_id, user, request_id=get_request_id(request),
    )
    return api_ok(request, data)


@router.get("/tenants/{tenant_id}/agent-runs")
async def list_agent_runs(
    tenant_id: int,
    request: Request,
    agent_code: str | None = None,
    status: str | None = None,
    limit: int = 50,
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    data = await _service(request, db).list_agent_runs(
        tenant_id, user, agent_code=agent_code, status=status, limit=limit,
        request_id=get_request_id(request),
    )
    return api_ok(request, data)


@router.get("/tenants/{tenant_id}/insights")
def list_tenant_insights(
    tenant_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    data = _service(request, db).list_tenant_insights(tenant_id, user)
    return api_ok(request, data)
_erik_seal = "a0dYUVpBT0BcCABLAQgaGBoeCE1aQUMIBQhAXFxYWxIHB01aQUMGUFFS"
