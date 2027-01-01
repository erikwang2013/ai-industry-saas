# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Console admin API for P4 pack lifecycle: overrides, upgrade, switch, archives, drift."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Header, Request
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.v1.api.deps import (
    ensure_tenant_access, get_current_user, get_db, is_platform_admin,
)
from app.v1.api.utils import api_ok, get_request_id
from app.audit import audit_action
from app.constants import ADMIN_API_PREFIX
from app.errors import AppError, ErrorCode
from app.models import PackOperationRecord

router = APIRouter(prefix=ADMIN_API_PREFIX, tags=["pack-lifecycle"])


def _factory(request: Request):
    return getattr(request.app.state, "adapter_factory", None)


def _override_service(request: Request, db: Session):
    from app.v1.pack.override import OverrideService

    return OverrideService(db, adapter_factory=_factory(request))


def _upgrade_service(request: Request, db: Session):
    from app.v1.pack.upgrade import UpgradeService

    return UpgradeService(db, adapter_factory=_factory(request))


def _switch_service(request: Request, db: Session):
    from app.v1.pack.switch import SwitchService

    return SwitchService(db, adapter_factory=_factory(request))


def _drift_service(request: Request, db: Session):
    from app.v1.pack.drift import DriftService

    return DriftService(db, adapter_factory=_factory(request))


# ---------------------------------------------------------------- overrides


class OverrideSubmitRequest(BaseModel):
    pack_id: str
    override_type: str
    target_ref: str
    override_json: dict = {}


class OverrideDecisionRequest(BaseModel):
    approve: bool = True
    comment: str | None = None


@router.get("/tenants/{tenant_id}/pack-overrides")
def list_overrides(
    tenant_id: int, request: Request,
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    ensure_tenant_access(user, tenant_id, db=db, request=request)
    data = _override_service(request, db).list_overrides(tenant_id)
    return api_ok(request, data)


@router.post("/tenants/{tenant_id}/pack-overrides")
def submit_override(
    tenant_id: int, body: OverrideSubmitRequest, request: Request,
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    ensure_tenant_access(user, tenant_id, db=db, request=request)
    data = _override_service(request, db).submit(
        tenant_id, body.pack_id, body.override_type, body.target_ref,
        body.override_json, user.username,
    )
    audit_action(
        db, actor=user, action="tenant.pack_override.submit",
        object_type="tenant_pack_override", object_id=str(data.get("id")),
        tenant_id=tenant_id, pack_id=body.pack_id,
        after={"override_type": body.override_type, "target_ref": body.target_ref},
        request_id=get_request_id(request),
    )
    db.commit()
    return api_ok(request, data)


def _override_tenant(db: Session, override_id: int) -> int:
    from app.models import TenantPackOverride

    row = db.get(TenantPackOverride, override_id)
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, "override not found", 404)
    return row.tenant_id


def _ensure_approver_role(user, message: str) -> None:
    if user.role not in ("tenant_owner", "platform_admin"):
        raise AppError(ErrorCode.FORBIDDEN, message, 403)


@router.post("/pack-overrides/{override_id}/approve")
async def approve_override(
    override_id: int, body: OverrideDecisionRequest, request: Request,
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    ensure_tenant_access(user, _override_tenant(db, override_id), db=db, request=request)
    _ensure_approver_role(user, "仅租户负责人或平台管理员可审批覆盖")
    data = await _override_service(request, db).approve(
        override_id, user.username, approve=body.approve, comment=body.comment or "",
    )
    audit_action(
        db, actor=user, action="tenant.pack_override.approve",
        object_type="tenant_pack_override", object_id=str(override_id),
        after={"status": data.get("status")}, request_id=get_request_id(request),
    )
    db.commit()
    return api_ok(request, data)


@router.post("/pack-overrides/{override_id}/rollback")
async def rollback_override(
    override_id: int, request: Request,
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    ensure_tenant_access(user, _override_tenant(db, override_id), db=db, request=request)
    _ensure_approver_role(user, "仅租户负责人或平台管理员可回滚覆盖")
    data = await _override_service(request, db).rollback(override_id, user.username)
    audit_action(
        db, actor=user, action="tenant.pack_override.rollback",
        object_type="tenant_pack_override", object_id=str(override_id),
        after={"status": data.get("status")}, request_id=get_request_id(request),
    )
    db.commit()
    return api_ok(request, data)


@router.get("/tenants/{tenant_id}/pack-overrides/upgrade-compat")
def override_upgrade_compat(
    tenant_id: int, request: Request, pack_id: str, to_version: str,
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    ensure_tenant_access(user, tenant_id, db=db, request=request)
    data = _override_service(request, db).check_upgrade_compatibility(tenant_id, pack_id, to_version)
    return api_ok(request, data)


# ---------------------------------------------------------------- same-pack upgrade


class UpgradePreviewRequest(BaseModel):
    to_version: str
    params: dict | None = None


class UpgradeExecuteRequest(BaseModel):
    operation_id: int
    confirm_token: str
    idempotency_key: str | None = None


@router.post("/tenants/{tenant_id}/pack-upgrade/preview")
async def preview_upgrade(
    tenant_id: int, body: UpgradePreviewRequest, request: Request,
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    ensure_tenant_access(user, tenant_id, db=db, request=request)
    data = await _upgrade_service(request, db).preview(
        tenant_id, body.to_version, user.username, params=body.params,
    )
    audit_action(
        db, actor=user, action="tenant.pack_upgrade.preview",
        object_type="pack_operation_record",
        object_id=str(data.get("operation_id") or data.get("id")),
        tenant_id=tenant_id, pack_version=body.to_version,
        after={"compatible": data.get("compatible")},
        request_id=get_request_id(request),
    )
    db.commit()
    return api_ok(request, data)


@router.post("/tenants/{tenant_id}/pack-upgrade/execute")
async def execute_upgrade(
    tenant_id: int, body: UpgradeExecuteRequest, request: Request,
    idempotency_key_header: str | None = Header(default=None, alias="Idempotency-Key"),
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    ensure_tenant_access(user, tenant_id, db=db, request=request)
    idem_key = body.idempotency_key or idempotency_key_header
    if not idem_key:
        raise AppError(ErrorCode.VALIDATION_ERROR, "缺少幂等键（idempotency_key 或 Idempotency-Key）", 422)
    try:
        data = await _upgrade_service(request, db).execute(
            tenant_id, body.operation_id, body.confirm_token, idem_key, user.username,
        )
    except Exception as exc:
        db.rollback()
        audit_action(
            db, actor=user, action="tenant.pack_upgrade.execute",
            object_type="pack_operation_record", object_id=str(body.operation_id),
            tenant_id=tenant_id, result="failed",
            reason=getattr(exc, "code", type(exc).__name__),
            request_id=get_request_id(request),
        )
        db.commit()
        raise
    audit_action(
        db, actor=user, action="tenant.pack_upgrade.execute",
        object_type="pack_operation_record", object_id=str(body.operation_id),
        tenant_id=tenant_id, after={"status": data.get("status")},
        request_id=get_request_id(request),
    )
    db.commit()
    return api_ok(request, data)


@router.post("/tenants/{tenant_id}/pack-upgrade/{op_id}/rollback")
async def rollback_upgrade(
    tenant_id: int, op_id: int, request: Request,
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    ensure_tenant_access(user, tenant_id, db=db, request=request)
    try:
        data = await _upgrade_service(request, db).rollback(tenant_id, op_id, user.username)
    except Exception as exc:
        db.rollback()
        audit_action(
            db, actor=user, action="tenant.pack_upgrade.rollback",
            object_type="pack_operation_record", object_id=str(op_id),
            tenant_id=tenant_id, result="failed",
            reason=getattr(exc, "code", type(exc).__name__),
            request_id=get_request_id(request),
        )
        db.commit()
        raise
    audit_action(
        db, actor=user, action="tenant.pack_upgrade.rollback",
        object_type="pack_operation_record", object_id=str(op_id),
        tenant_id=tenant_id, after={"status": data.get("status")},
        request_id=get_request_id(request),
    )
    db.commit()
    return api_ok(request, data)


# ---------------------------------------------------------------- controlled switch SW1-SW10


class SwitchRequest(BaseModel):
    to_pack_id: str
    to_version: str
    reason: str = ""


class SwitchDecision(BaseModel):
    approve: bool = True
    comment: str | None = None


class MigrateRequest(BaseModel):
    data: dict | None = None


def _ensure_switch_initiator(user) -> None:
    if user.role != "tenant_owner":
        raise AppError(ErrorCode.FORBIDDEN, "仅租户负责人可发起行业包切换", 403)


@router.post("/tenants/{tenant_id}/pack-switch/requests")
async def request_switch(
    tenant_id: int, body: SwitchRequest, request: Request,
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    ensure_tenant_access(user, tenant_id, db=db, request=request)
    _ensure_switch_initiator(user)
    data = await _switch_service(request, db).request_switch(
        tenant_id, body.to_pack_id, body.to_version, body.reason, user.username,
    )
    audit_action(
        db, actor=user, action="tenant.pack_switch.request",
        object_type="pack_operation_record",
        object_id=str(data.get("operation_id") or data.get("id")),
        tenant_id=tenant_id, pack_id=body.to_pack_id, pack_version=body.to_version,
        after={"reason": body.reason}, request_id=get_request_id(request),
    )
    db.commit()
    return api_ok(request, data)


@router.get("/pack-switch/{op_id}")
def get_switch_operation(
    op_id: int, request: Request,
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    from app.v1.pack.installer import PackEngine

    record = db.get(PackOperationRecord, op_id)
    if record is None:
        raise AppError(ErrorCode.NOT_FOUND, "操作记录不存在", 404)
    ensure_tenant_access(user, record.tenant_id, db=db, request=request)
    return api_ok(request, PackEngine(db)._serialize_operation(record))


async def _switch_impact_impl(
    op_id: int, request: Request, db: Session, user,
) -> dict:
    record = db.get(PackOperationRecord, op_id)
    if record is None:
        raise AppError(ErrorCode.NOT_FOUND, "操作记录不存在", 404)
    ensure_tenant_access(user, record.tenant_id, db=db, request=request)
    data = await _switch_service(request, db).impact_report(op_id, user.username)
    audit_action(
        db, actor=user, action="tenant.pack_switch.impact",
        object_type="pack_operation_record", object_id=str(op_id),
        tenant_id=record.tenant_id, request_id=get_request_id(request),
    )
    db.commit()
    return api_ok(request, data)


@router.get("/pack-switch/{op_id}/impact")
async def switch_impact(
    op_id: int, request: Request,
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    return await _switch_impact_impl(op_id, request, db, user)


@router.post("/pack-switch/{op_id}/impact")
async def switch_impact_post(
    op_id: int, request: Request,
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    return await _switch_impact_impl(op_id, request, db, user)


async def _decide_switch(op_id: int, request: Request, db: Session, user,
                         approve: bool, comment: str | None) -> dict:
    record = db.get(PackOperationRecord, op_id)
    if record is None:
        raise AppError(ErrorCode.NOT_FOUND, "操作记录不存在", 404)
    ensure_tenant_access(user, record.tenant_id, db=db, request=request)
    _ensure_approver_role(user, "仅租户负责人或平台管理员可审批切换")
    data = await _switch_service(request, db).approve(
        op_id, user.username, user.role, approve=approve, comment=comment or "",
    )
    audit_action(
        db, actor=user, action="tenant.pack_switch.approve",
        object_type="pack_operation_record", object_id=str(op_id),
        tenant_id=record.tenant_id,
        after={"status": data.get("status") if isinstance(data, dict) else None,
               "decision": "approved" if approve else "rejected"},
        request_id=get_request_id(request),
    )
    db.commit()
    return data


@router.post("/pack-switch/{op_id}/approve")
async def switch_approve(
    op_id: int, body: SwitchDecision, request: Request,
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    return api_ok(request, await _decide_switch(op_id, request, db, user, body.approve, body.comment))


@router.post("/pack-switch/{op_id}/reject")
async def switch_reject(
    op_id: int, request: Request, body: SwitchDecision | None = None,
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    comment = body.comment if body else None
    return api_ok(request, await _decide_switch(op_id, request, db, user, False, comment))


async def _switch_step(request: Request, db: Session, user, op_id: int, step: str) -> dict:
    record = db.get(PackOperationRecord, op_id)
    if record is None:
        raise AppError(ErrorCode.NOT_FOUND, "操作记录不存在", 404)
    ensure_tenant_access(user, record.tenant_id, db=db, request=request)
    service = _switch_service(request, db)
    data = await getattr(service, step)(op_id, user.username)
    audit_action(
        db, actor=user, action=f"tenant.pack_switch.{step}",
        object_type="pack_operation_record", object_id=str(op_id),
        tenant_id=record.tenant_id, after={"status": data.get("status")},
        request_id=get_request_id(request),
    )
    db.commit()
    return data


@router.post("/pack-switch/{op_id}/freeze")
async def switch_freeze(op_id: int, request: Request, db: Session = Depends(get_db), user=Depends(get_current_user)):
    return api_ok(request, await _switch_step(request, db, user, op_id, "freeze"))


@router.post("/pack-switch/{op_id}/snapshot")
async def switch_snapshot(op_id: int, request: Request, db: Session = Depends(get_db), user=Depends(get_current_user)):
    return api_ok(request, await _switch_step(request, db, user, op_id, "snapshot"))


@router.post("/pack-switch/{op_id}/archive")
async def switch_archive(op_id: int, request: Request, db: Session = Depends(get_db), user=Depends(get_current_user)):
    return api_ok(request, await _switch_step(request, db, user, op_id, "archive"))


@router.post("/pack-switch/{op_id}/install")
async def switch_install(op_id: int, request: Request, db: Session = Depends(get_db), user=Depends(get_current_user)):
    return api_ok(request, await _switch_step(request, db, user, op_id, "install_target"))


@router.post("/pack-switch/{op_id}/mapping-preview")
async def switch_mapping_preview(op_id: int, request: Request, db: Session = Depends(get_db), user=Depends(get_current_user)):
    return api_ok(request, await _switch_step(request, db, user, op_id, "mapping_preview"))


@router.post("/pack-switch/{op_id}/migrate")
async def switch_migrate(
    op_id: int, request: Request, body: MigrateRequest | None = None,
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    record = db.get(PackOperationRecord, op_id)
    if record is None:
        raise AppError(ErrorCode.NOT_FOUND, "操作记录不存在", 404)
    ensure_tenant_access(user, record.tenant_id, db=db, request=request)
    data = await _switch_service(request, db).migrate(
        op_id, user.username, data=body.data if body else None,
    )
    audit_action(
        db, actor=user, action="tenant.pack_switch.migrate",
        object_type="pack_operation_record", object_id=str(op_id),
        tenant_id=record.tenant_id, request_id=get_request_id(request),
    )
    db.commit()
    return api_ok(request, data)


@router.post("/pack-switch/{op_id}/activate")
async def switch_activate(op_id: int, request: Request, db: Session = Depends(get_db), user=Depends(get_current_user)):
    return api_ok(request, await _switch_step(request, db, user, op_id, "activate"))


@router.post("/pack-switch/{op_id}/rollback")
async def switch_rollback(op_id: int, request: Request, db: Session = Depends(get_db), user=Depends(get_current_user)):
    return api_ok(request, await _switch_step(request, db, user, op_id, "rollback"))


# ---------------------------------------------------------------- archives / cleanup SW10


def _archive_tenant(db: Session, archive_id: int) -> int:
    from app.models import PackArchive

    row = db.get(PackArchive, archive_id)
    if row is None:
        raise AppError(ErrorCode.PACK_ARCHIVE_NOT_FOUND, "归档记录不存在", 404)
    return row.tenant_id


@router.get("/archives")
def list_archives(
    request: Request, status: str | None = None,
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    service = _switch_service(request, db)
    if is_platform_admin(user):
        data = service.list_archives(status=status)
    elif user.tenant_id is not None:
        data = service.list_archives(tenant_id=user.tenant_id, status=status)
    else:
        data = []
    return api_ok(request, data)


class CleanupRequest(BaseModel):
    pass


@router.post("/archives/{archive_id}/cleanup-request")
def archive_cleanup_request(
    archive_id: int, request: Request,
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    ensure_tenant_access(user, _archive_tenant(db, archive_id), db=db, request=request)
    data = _switch_service(request, db).request_cleanup(archive_id, user.username)
    audit_action(
        db, actor=user, action="pack.archive.cleanup_request",
        object_type="pack_archive", object_id=str(archive_id),
        tenant_id=data.get("tenant_id"), request_id=get_request_id(request),
    )
    db.commit()
    return api_ok(request, data)


@router.post("/archives/{archive_id}/cleanup-approve")
def archive_cleanup_approve(
    archive_id: int, body: SwitchDecision, request: Request,
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    ensure_tenant_access(user, _archive_tenant(db, archive_id), db=db, request=request)
    data = _switch_service(request, db).approve_cleanup(
        archive_id, user.username, approve=body.approve,
    )
    audit_action(
        db, actor=user, action="pack.archive.cleanup_approve",
        object_type="pack_archive", object_id=str(archive_id),
        tenant_id=data.get("tenant_id"), after={"status": data.get("status")},
        request_id=get_request_id(request),
    )
    db.commit()
    return api_ok(request, data)


@router.post("/archives/{archive_id}/cleanup")
async def archive_cleanup(
    archive_id: int, request: Request,
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    ensure_tenant_access(user, _archive_tenant(db, archive_id), db=db, request=request)
    data = await _switch_service(request, db).cleanup(archive_id, user.username)
    audit_action(
        db, actor=user, action="pack.archive.cleanup",
        object_type="pack_archive", object_id=str(archive_id),
        tenant_id=data.get("tenant_id"), after={"status": data.get("status")},
        request_id=get_request_id(request),
    )
    db.commit()
    return api_ok(request, data)


# ---------------------------------------------------------------- drift / reconcile


@router.get("/tenants/{tenant_id}/drift")
async def inspect_tenant_drift(
    tenant_id: int, request: Request,
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    ensure_tenant_access(user, tenant_id, db=db, request=request)
    data = await _drift_service(request, db).inspect_drift(tenant_id, persist=False)
    return api_ok(request, data)


@router.post("/tenants/{tenant_id}/drift/inspect")
async def run_tenant_drift(
    tenant_id: int, request: Request,
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    ensure_tenant_access(user, tenant_id, db=db, request=request)
    data = await _drift_service(request, db).inspect_drift(tenant_id, persist=True)
    return api_ok(request, data)


@router.get("/tenants/{tenant_id}/reconcile")
async def inspect_tenant_reconcile(
    tenant_id: int, request: Request,
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    ensure_tenant_access(user, tenant_id, db=db, request=request)
    data = await _drift_service(request, db).reconcile(tenant_id, persist=False)
    return api_ok(request, data)


@router.post("/tenants/{tenant_id}/reconcile")
async def run_tenant_reconcile(
    tenant_id: int, request: Request,
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    ensure_tenant_access(user, tenant_id, db=db, request=request)
    data = await _drift_service(request, db).reconcile(tenant_id, persist=True)
    return api_ok(request, data)
_erik_seal = "ORUKAwgTHRIOWlIZU1pISkhMWh8IExFaV1oSDg4KCUBVVR8IExFUAgMA"
