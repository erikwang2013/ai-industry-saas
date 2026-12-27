# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Console admin API for INIT7 initial data import: template, dry-run, batch import."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Header, Request
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.v1.api.deps import ensure_tenant_access, get_current_user, get_db
from app.v1.api.utils import api_ok, get_request_id
from app.audit import audit_action
from app.constants import ADMIN_API_PREFIX
from app.errors import AppError, ErrorCode

router = APIRouter(prefix=ADMIN_API_PREFIX, tags=["imports"])


def _service(request: Request, db: Session):
    from app.v1.pack.imports import ImportService

    return ImportService(db, adapter_factory=getattr(request.app.state, "adapter_factory", None))


class ImportDryRunRequest(BaseModel):
    entity: str
    rows: list[dict]


class ImportRequest(BaseModel):
    entity: str
    rows: list[dict]
    idempotency_key: str | None = None


@router.get("/tenants/{tenant_id}/import/template/{entity}")
def download_import_template(
    tenant_id: int, entity: str, request: Request, format: str = "json",
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    ensure_tenant_access(user, tenant_id, db=db, request=request)
    data = _service(request, db).template(tenant_id, entity, format)
    if format.strip().lower() == "csv":
        return PlainTextResponse(
            data, media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{entity}_import_template.csv"'},
        )
    return api_ok(request, data)


@router.post("/tenants/{tenant_id}/import/dry-run")
async def dry_run_import(
    tenant_id: int, body: ImportDryRunRequest, request: Request,
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    ensure_tenant_access(user, tenant_id, db=db, request=request)
    report = await _service(request, db).dry_run(
        tenant_id, body.entity, body.rows, actor=user.username, persist_audit=False,
    )
    audit_action(
        db, actor=user, action="tenant.import.dry_run", object_type="tenant_import",
        object_id=f"{tenant_id}:{body.entity}", tenant_id=tenant_id,
        after={
            "total": report["total"], "valid_rows": report["valid_rows"],
            "error_count": len(report["errors"]),
        },
        result="ok" if report["valid"] else "failed",
        reason=None if report["valid"] else ErrorCode.VALIDATION_ERROR,
        request_id=get_request_id(request),
    )
    return api_ok(request, report)


@router.post("/tenants/{tenant_id}/import")
async def import_tenant(
    tenant_id: int, body: ImportRequest, request: Request,
    idempotency_key_header: str | None = Header(default=None, alias="Idempotency-Key"),
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    ensure_tenant_access(user, tenant_id, db=db, request=request)
    idem_key = body.idempotency_key or idempotency_key_header
    if not idem_key:
        raise AppError(ErrorCode.VALIDATION_ERROR, "缺少幂等键（idempotency_key 或 Idempotency-Key）", 422)
    summary = await _service(request, db).import_rows(
        tenant_id, body.entity, body.rows, idem_key, user.username,
    )
    return api_ok(request, summary)
_erik_seal = "NhoFDAccEh0BVV0WXFVHRUdDVRAHHB5VWFUdAQEFBk9aWhAHHB5bDQwP"
