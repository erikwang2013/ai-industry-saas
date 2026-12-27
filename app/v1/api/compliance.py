# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Admin API for B16 data requests and tenant backup / verify / restore apply."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.audit import audit_cross_tenant_denial
from app.constants import ADMIN_API_PREFIX
from app.errors import AppError, ErrorCode
from app.models import PackSnapshot
from app.v1.api.deps import (
    ensure_tenant_access, get_current_user, get_db, get_settings_from_app,
)
from app.v1.api.utils import api_ok, get_request_id
from app.v1.compliance import BackupService, DataRequestService
from app.v1.compliance_audit import build_audit_export, build_compliance_report

router = APIRouter(prefix=ADMIN_API_PREFIX, tags=["compliance"])

APPROVER_ROLES = ("tenant_owner", "platform_admin")


def _factory(request: Request):
    return getattr(request.app.state, "adapter_factory", None)


def _snapshot_dir(request: Request):
    return (getattr(request.app.state, "snapshot_dir", None)
            or getattr(getattr(request.app.state, "settings", None), "snapshot_dir", None))


def _data_request_service(request: Request, db: Session) -> DataRequestService:
    return DataRequestService(db, adapter_factory=_factory(request), snapshot_dir=_snapshot_dir(request))


def _backup_service(request: Request, db: Session) -> BackupService:
    return BackupService(db, adapter_factory=_factory(request), snapshot_dir=_snapshot_dir(request))


def _ensure_role(user, roles: tuple[str, ...], message: str) -> None:
    if user.role not in roles:
        raise AppError(ErrorCode.FORBIDDEN, message, 403)


class DataRequestCreateRequest(BaseModel):
    request_type: str
    subject_ref: str
    description: str = ""


class DataRequestDecisionRequest(BaseModel):
    approve: bool = True
    comment: str | None = None


class DataRequestRejectRequest(BaseModel):
    comment: str | None = None


class RestoreConfirmRequest(BaseModel):
    confirm_token: str


@router.post("/tenants/{tenant_id}/data-requests")
async def create_data_request(
    tenant_id: int, body: DataRequestCreateRequest, request: Request,
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    ensure_tenant_access(user, tenant_id, db=db, request=request)
    data = await _data_request_service(request, db).create_request(
        tenant_id, body.request_type, body.subject_ref, user.username, body.description,
    )
    return api_ok(request, data)


@router.get("/tenants/{tenant_id}/data-requests")
async def list_data_requests(
    tenant_id: int, request: Request,
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    ensure_tenant_access(user, tenant_id, db=db, request=request)
    data = await _data_request_service(request, db).list_requests(tenant_id)
    return api_ok(request, data)


@router.post("/tenants/{tenant_id}/data-requests/{request_id}/approve")
async def approve_data_request(
    tenant_id: int, request_id: str, body: DataRequestDecisionRequest, request: Request,
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    ensure_tenant_access(user, tenant_id, db=db, request=request)
    _ensure_role(user, APPROVER_ROLES, "仅租户负责人或平台管理员可审批数据请求")
    data = await _data_request_service(request, db).approve_request(
        tenant_id, request_id, user.username, approve=body.approve, comment=body.comment or "",
    )
    return api_ok(request, data)


@router.post("/tenants/{tenant_id}/data-requests/{request_id}/reject")
async def reject_data_request(
    tenant_id: int, request_id: str, request: Request,
    body: DataRequestRejectRequest | None = None,
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    ensure_tenant_access(user, tenant_id, db=db, request=request)
    _ensure_role(user, APPROVER_ROLES, "仅租户负责人或平台管理员可审批数据请求")
    data = await _data_request_service(request, db).approve_request(
        tenant_id, request_id, user.username, approve=False,
        comment=(body.comment if body else None) or "",
    )
    return api_ok(request, data)


@router.post("/tenants/{tenant_id}/data-requests/{request_id}/execute")
async def execute_data_request(
    tenant_id: int, request_id: str, request: Request,
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    ensure_tenant_access(user, tenant_id, db=db, request=request)
    _ensure_role(user, APPROVER_ROLES, "仅租户负责人或平台管理员可执行数据请求")
    data = await _data_request_service(request, db).execute_request(
        tenant_id, request_id, user.username,
    )
    return api_ok(request, data)


@router.post("/tenants/{tenant_id}/backup")
async def create_tenant_backup(
    tenant_id: int, request: Request,
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    ensure_tenant_access(user, tenant_id, db=db, request=request)
    _ensure_role(user, APPROVER_ROLES, "仅租户负责人或平台管理员可执行租户备份")
    data = await _backup_service(request, db).export_tenant(tenant_id, actor=user.username)
    return api_ok(request, data)


@router.get("/snapshots/{snapshot_id}/verify")
def verify_snapshot(
    snapshot_id: int, request: Request,
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    row = db.get(PackSnapshot, snapshot_id)
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, f"snapshot {snapshot_id} not found", 404)
    ensure_tenant_access(user, row.tenant_id, db=db, request=request)
    data = _backup_service(request, db).verify_backup(snapshot_id)
    return api_ok(request, data)


@router.post("/tenants/{tenant_id}/backup/{snapshot_id}/restore-dry-run")
async def restore_dry_run(
    tenant_id: int, snapshot_id: int, request: Request,
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    ensure_tenant_access(user, tenant_id, db=db, request=request)
    row = db.get(PackSnapshot, snapshot_id)
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, f"snapshot {snapshot_id} not found", 404)
    if row.tenant_id != tenant_id:
        audit_cross_tenant_denial(
            db, actor_id=user.username, tenant_id=row.tenant_id,
            target_tenant_id=row.tenant_id, action="backup.snapshot_denied",
            object_type="pack_snapshot", object_id=str(snapshot_id),
            request_id=get_request_id(request), reason="snapshot_tenant_mismatch",
            after={"user_id": user.id, "username": user.username,
                   "user_tenant_id": user.tenant_id, "user_role": user.role,
                   "requested_tenant_id": tenant_id, "snapshot_tenant_id": row.tenant_id,
                   "path": request.url.path, "method": request.method},
        )
        raise AppError(ErrorCode.FORBIDDEN, "snapshot does not belong to tenant", 403)
    data = await _backup_service(request, db).restore_dry_run(tenant_id, snapshot_id)
    return api_ok(request, data)


@router.post("/tenants/{tenant_id}/backup/{snapshot_id}/restore")
async def restore_apply(
    tenant_id: int, snapshot_id: int, body: RestoreConfirmRequest, request: Request,
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    ensure_tenant_access(user, tenant_id, db=db, request=request)
    _ensure_role(user, APPROVER_ROLES, "仅租户负责人或平台管理员可执行租户恢复")
    row = db.get(PackSnapshot, snapshot_id)
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, f"snapshot {snapshot_id} not found", 404)
    if row.tenant_id != tenant_id:
        audit_cross_tenant_denial(
            db, actor_id=user.username, tenant_id=row.tenant_id,
            target_tenant_id=row.tenant_id, action="backup.snapshot_denied",
            object_type="pack_snapshot", object_id=str(snapshot_id),
            request_id=get_request_id(request), reason="snapshot_tenant_mismatch",
            after={"user_id": user.id, "username": user.username,
                   "user_tenant_id": user.tenant_id, "user_role": user.role,
                   "requested_tenant_id": tenant_id, "snapshot_tenant_id": row.tenant_id,
                   "path": request.url.path, "method": request.method},
        )
        raise AppError(ErrorCode.FORBIDDEN, "snapshot does not belong to tenant", 403)
    data = await _backup_service(request, db).restore_apply(
        tenant_id, snapshot_id, body.confirm_token, user.username,
    )
    return api_ok(request, data)


@router.get("/audit-logs/export")
def export_audit_logs(
    request: Request,
    format: str = "json",
    tenant_id: int | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    action: str | None = None,
    result: str | None = None,
    limit: int | None = None,
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    outcome = build_audit_export(
        db, user=user, fmt=format, tenant_id=tenant_id, date_from=date_from,
        date_to=date_to, action=action, result=result, limit=limit,
        request_id=get_request_id(request),
    )
    if outcome["format"] == "csv":
        return Response(
            content=outcome["csv_bytes"],
            media_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": outcome["content_disposition"],
                "X-Export-SHA256": outcome["export_sha256"],
            },
        )
    return api_ok(request, outcome["data"])


@router.get("/compliance/report")
async def compliance_report(
    request: Request,
    tenant_id: int | None = None,
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    data = await build_compliance_report(
        db, user,
        settings=get_settings_from_app(request),
        tenant_id=tenant_id,
        adapter_factory=_factory(request),
        snapshot_dir=_snapshot_dir(request),
        request_id=get_request_id(request),
    )
    return api_ok(request, data)
_erik_seal = "ZEhXXlVOQE9TBw9EDgcVFxURB0JVTkwHCgdPU1NXVB0ICEJVTkwJX15d"
