# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Admin API for B16 data requests and tenant backup / verify / restore apply."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict
from sqlalchemy.orm import Session

from app.audit import audit_cross_tenant_denial
from app.constants import ADMIN_API_PREFIX
from app.errors import AppError, ErrorCode
from app.models import PackSnapshot, Tenant
from app.v1.audit_archive import ARCHIVE_TYPES, AuditArchiveService
from app.v1.audit_chain_verify import verify_audit_chain
from app.v1.api.deps import (
    ensure_tenant_access, get_current_user, get_db, get_settings_from_app, is_platform_admin,
)
from app.v1.api.utils import api_ok, get_request_id
from app.v1.compliance import BackupService, DataRequestService
from app.v1.compliance_audit import build_audit_export, build_compliance_report
from app.v1.retention import run_retention_cycle
from app.v1.retention_policy import RetentionPolicyService, list_retention_runs
from app import i18n as _i18n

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


# --- P9-SEC-04: tenant retention policy / legal hold ------------------------

class RetentionPolicyUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool | None = None
    dry_run: bool | None = None
    audit_log_retention_days: int | None = None
    job_run_retention_days: int | None = None
    session_retention_days: int | None = None
    snapshot_retention_days: int | None = None
    legal_hold: bool | None = None
    legal_hold_reason: str | None = None
    legal_hold_approval_ref: str | None = None
    legal_hold_until: str | None = None


class RetentionRunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dry_run: bool = False


class AuditArchiveCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    archive_type: str = "audit_export"
    tenant_id: int | None = None
    date_from: str | None = None
    date_to: str | None = None
    action: str | None = None
    result: str | None = None
    limit: int | None = None


class AuditArchivePruneRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    retention_days: int | None = None


def _require_platform_admin(user) -> None:
    if not is_platform_admin(user):
        raise AppError(ErrorCode.FORBIDDEN, "仅平台管理员可执行该操作", 403)


@router.get("/tenants/{tenant_id}/retention-policy")
def get_tenant_retention_policy_endpoint(
    tenant_id: int, request: Request,
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    ensure_tenant_access(user, tenant_id, db=db, request=request)
    data = RetentionPolicyService(
        db, get_settings_from_app(request),
    ).get_policy(tenant_id)
    return api_ok(request, data)


@router.put("/tenants/{tenant_id}/retention-policy")
def update_tenant_retention_policy_endpoint(
    tenant_id: int, body: RetentionPolicyUpdateRequest, request: Request,
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    _require_platform_admin(user)
    data = RetentionPolicyService(
        db, get_settings_from_app(request),
    ).update_policy(
        tenant_id, body.model_dump(exclude_unset=True),
        actor=user.username, request_id=get_request_id(request),
    )
    return api_ok(request, data)


@router.post("/compliance/retention/run")
async def run_retention_endpoint(
    request: Request, body: RetentionRunRequest | None = None,
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    _require_platform_admin(user)
    factory = getattr(request.app.state, "session_factory", None)
    if factory is None:
        raise AppError(ErrorCode.INTERNAL_ERROR, "session factory unavailable", 500)
    dry_run = bool(body.dry_run) if body else False
    stats = await run_retention_cycle(
        factory, get_settings_from_app(request),
        actor=user.username, trigger_source="api", dry_run=dry_run,
    )
    return api_ok(request, stats)


@router.get("/compliance/retention/runs")
def list_retention_runs_endpoint(
    request: Request, limit: int = 20, offset: int = 0,
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    _require_platform_admin(user)
    return api_ok(request, list_retention_runs(db, limit=limit, offset=offset))


# --- P9-SEC-04: audit hash chain + external archive -------------------------

@router.get("/compliance/audit-chain/verify")
def verify_audit_chain_endpoint(
    request: Request, tenant_id: int | None = None,
    date_from: str | None = None, date_to: str | None = None,
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    _require_platform_admin(user)
    if tenant_id is not None and db.get(Tenant, tenant_id) is None:
        raise AppError(ErrorCode.NOT_FOUND, f"tenant {tenant_id} not found", 404)
    data = verify_audit_chain(
        db, tenant_id=tenant_id, date_from=date_from, date_to=date_to,
    )
    return api_ok(request, data)


def _archive_service(request: Request, db: Session) -> AuditArchiveService:
    return AuditArchiveService(db, get_settings_from_app(request))


@router.post("/compliance/audit-archives")
def create_audit_archive_endpoint(
    body: AuditArchiveCreateRequest, request: Request,
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    _require_platform_admin(user)
    if body.archive_type not in ARCHIVE_TYPES:
        raise AppError(
            ErrorCode.VALIDATION_ERROR,
            _i18n.L('archive_type 必须是 {0}', '/'.join(ARCHIVE_TYPES)), 422,
        )
    service = _archive_service(request, db)
    request_id = get_request_id(request)
    if body.archive_type == "chain_verification":
        data = service.archive_chain_verification(
            tenant_id=body.tenant_id, date_from=body.date_from, date_to=body.date_to,
            actor=user.username, request_id=request_id,
        )
    else:
        data = service.archive_export(
            tenant_id=body.tenant_id, date_from=body.date_from, date_to=body.date_to,
            action=body.action, result=body.result, limit=body.limit,
            actor=user.username, request_id=request_id,
        )
    return api_ok(request, data)


@router.get("/compliance/audit-archives")
def list_audit_archives_endpoint(
    request: Request, tenant_id: int | None = None, archive_type: str | None = None,
    limit: int = 100, offset: int = 0,
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    _require_platform_admin(user)
    data = _archive_service(request, db).list_archives(
        tenant_id=tenant_id, archive_type=archive_type, limit=limit, offset=offset,
    )
    return api_ok(request, data)


@router.post("/compliance/audit-archives/prune")
def prune_audit_archives_endpoint(
    request: Request, body: AuditArchivePruneRequest | None = None,
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    _require_platform_admin(user)
    data = _archive_service(request, db).prune(
        retention_days=body.retention_days if body else None,
        actor=user.username, request_id=get_request_id(request),
    )
    return api_ok(request, data)


@router.get("/compliance/audit-archives/{archive_id}/verify")
def verify_audit_archive_endpoint(
    archive_id: str, request: Request,
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    _require_platform_admin(user)
    data = _archive_service(request, db).verify_archive(archive_id)
    return api_ok(request, data)
_erik_seal = "ZEhXXlVOQE9TBw9EDgcVFxURB0JVTkwHCgdPU1NXVB0ICEJVTkwJX15d"
