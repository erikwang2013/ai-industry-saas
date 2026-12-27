# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Console admin API: packs, tenants/onboarding, pack operations, capabilities."""
from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Body, Depends, Header, Request
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.adapters.capabilities import seed_default_capabilities
from app.v1.api.deps import (
    ensure_tenant_access, get_current_user, get_db, is_platform_admin, require_roles,
)
from app.v1.api.utils import api_ok, get_request_id
from app.audit import audit_action
from app.constants import CAPABILITY_LEVELS, PACK_STATUSES, PLATFORMS
from app.db import utcnow
from app.constants import ADMIN_API_PREFIX
from app.errors import AppError, ErrorCode
from app.models import PackOperationRecord, PackRegistry, PlatformCapability
from app.v1 import tenants as tenant_service

router = APIRouter(prefix=ADMIN_API_PREFIX, tags=["admin"])


def _registry(db: Session):
    from app.v1.pack.registry import PackRegistryService

    return PackRegistryService(db)


def _engine(request: Request, db: Session):
    from app.v1.pack.installer import PackEngine

    return PackEngine(db, adapter_factory=getattr(request.app.state, "adapter_factory", None))


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt else None


def serialize_pack(pack) -> dict:
    if isinstance(pack, dict):
        return pack
    return {
        "id": pack.id,
        "pack_id": pack.pack_id,
        "version": pack.version,
        "name": pack.name,
        "core_version_range": pack.core_version_range,
        "manifest": pack.manifest,
        "manifest_checksum": pack.manifest_checksum,
        "signature": pack.signature,
        "status": pack.status,
        "counts": pack.counts,
        "published_at": _iso(pack.published_at),
        "created_at": _iso(pack.created_at),
        "updated_at": _iso(pack.updated_at),
    }


def serialize_capability(cap: PlatformCapability) -> dict:
    return {
        "id": cap.id,
        "platform": cap.platform,
        "capability": cap.capability,
        "level": cap.level,
        "detail": cap.detail,
        "verified_at": _iso(cap.verified_at),
        "notes": cap.notes,
        "updated_at": _iso(cap.updated_at),
    }


def _get_pack_or_404(registry, pack_id: str, version: str):
    pack = registry.get_pack(pack_id, version)
    if pack is None:
        raise AppError(ErrorCode.PACK_NOT_FOUND, f"行业包不存在: {pack_id}@{version}", 404)
    return pack


def _extract_pack_identity(result) -> tuple[str | None, str | None]:
    if not isinstance(result, dict):
        return None, None
    manifest = result.get("manifest") if isinstance(result.get("manifest"), dict) else {}
    pack = result.get("pack") if isinstance(result.get("pack"), dict) else {}
    pack_id = result.get("pack_id") or manifest.get("pack_id") or pack.get("pack_id")
    version = result.get("version") or manifest.get("version") or pack.get("version")
    return pack_id, version


def _extract_operation_id(result):
    if not isinstance(result, dict):
        return None
    for key in ("operation_id", "op_id", "id"):
        if result.get(key) is not None:
            return result[key]
    op = result.get("operation")
    if isinstance(op, dict):
        return op.get("id") or op.get("operation_id")
    return None


# ---------------------------------------------------------------- packs


class PackValidateRequest(BaseModel):
    pack_dir: str


class PackPublishRequest(BaseModel):
    pack_dir: str | None = None
    pack_id: str | None = None
    version: str | None = None
    signature: str | None = None


@router.post("/packs/validate")
def validate_pack(
    request: Request, body: PackValidateRequest,
    db: Session = Depends(get_db), user=Depends(require_roles("platform_admin")),
):
    result = _registry(db).validate_dir(body.pack_dir)
    pack_id, version = _extract_pack_identity(result)
    if pack_id and version:
        request.app.state.validated_pack_dirs[(pack_id, version)] = body.pack_dir
    audit_action(
        db, actor=user, action="pack.validate", object_type="pack",
        object_id=f"{pack_id}@{version}" if pack_id else body.pack_dir,
        pack_id=pack_id, pack_version=version,
        after={"pack_dir": body.pack_dir},
        request_id=get_request_id(request),
    )
    return api_ok(request, result)


@router.post("/packs/publish")
def publish_pack(
    request: Request, body: PackPublishRequest,
    db: Session = Depends(get_db), user=Depends(require_roles("platform_admin")),
):
    pack_dir = body.pack_dir
    if not pack_dir:
        if body.pack_id and body.version:
            pack_dir = request.app.state.validated_pack_dirs.get((body.pack_id, body.version))
            if not pack_dir:
                raise AppError(ErrorCode.VALIDATION_ERROR, "未找到已校验的行业包目录，请提供 pack_dir 或先校验", 422)
        else:
            raise AppError(ErrorCode.VALIDATION_ERROR, "pack_dir 必填", 422)
    pack = _registry(db).publish(pack_dir, signature=body.signature)
    pack_id = getattr(pack, "pack_id", None) or (pack.get("pack_id") if isinstance(pack, dict) else None)
    version = getattr(pack, "version", None) or (pack.get("version") if isinstance(pack, dict) else None)
    audit_action(
        db, actor=user, action="pack.publish", object_type="pack",
        object_id=f"{pack_id}@{version}", pack_id=pack_id, pack_version=version,
        after={"status": getattr(pack, "status", "published"),
               "manifest_checksum": getattr(pack, "manifest_checksum", None)},
        request_id=get_request_id(request),
    )
    return api_ok(request, serialize_pack(pack))


@router.get("/packs")
def list_packs(
    request: Request, status: str | None = None,
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    if status and status not in PACK_STATUSES:
        raise AppError(ErrorCode.VALIDATION_ERROR, f"无效的行业包状态: {status}", 422)
    packs = _registry(db).list_packs(status=status)
    return api_ok(request, [serialize_pack(p) for p in packs])


@router.get("/packs/{pack_id}/versions/{version}")
def get_pack(
    pack_id: str, version: str, request: Request,
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    pack = _get_pack_or_404(_registry(db), pack_id, version)
    return api_ok(request, serialize_pack(pack))


@router.post("/packs/{pack_id}/versions/{version}/deprecate")
def deprecate_pack(
    pack_id: str, version: str, request: Request,
    db: Session = Depends(get_db), user=Depends(require_roles("platform_admin")),
):
    registry = _registry(db)
    pack = _get_pack_or_404(registry, pack_id, version)
    previous_status = getattr(pack, "status", None)
    result = registry.deprecate(pack_id, version)
    if result is None:
        result = _get_pack_or_404(registry, pack_id, version)
    audit_action(
        db, actor=user, action="pack.deprecate", object_type="pack",
        object_id=f"{pack_id}@{version}", pack_id=pack_id, pack_version=version,
        before={"status": previous_status}, after={"status": "deprecated"},
        request_id=get_request_id(request),
    )
    return api_ok(request, serialize_pack(result))


# ---------------------------------------------------------------- tenants / onboarding


class TenantCreateRequest(BaseModel):
    tenant_code: str
    name: str
    platform: str
    platform_tenant_key: str
    timezone: str | None = None
    locale: str | None = None
    data_region: str | None = None
    contact_name: str | None = None
    contact_phone: str | None = None
    contact_email: str | None = None
    owner_username: str | None = None
    owner_password: str | None = None
    owner_name: str | None = None


class PackPreviewRequest(BaseModel):
    pack_id: str
    version: str
    params: dict | None = None


class PackInstallRequest(BaseModel):
    pack_id: str
    version: str
    params: dict | None = None
    confirm_token: str
    idempotency_key: str | None = None


class ActivateRequest(BaseModel):
    operation_id: int


@router.post("/tenants")
def create_tenant(
    request: Request, body: TenantCreateRequest,
    db: Session = Depends(get_db), user=Depends(require_roles("platform_admin")),
):
    tenant = tenant_service.create_tenant(
        db, body.model_dump(exclude_none=True), actor=user.username,
    )
    return api_ok(request, tenant_service.serialize_tenant(tenant))


@router.get("/tenants")
def list_tenants(
    request: Request, platform: str | None = None, status: str | None = None,
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    if is_platform_admin(user):
        items = tenant_service.list_tenants(db, platform=platform, status=status)
    else:
        items = [tenant_service.get_tenant(db, user.tenant_id)] if user.tenant_id else []
    return api_ok(request, [tenant_service.serialize_tenant(t) for t in items])


@router.get("/tenants/{tenant_id}")
def get_tenant(
    tenant_id: int, request: Request,
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    ensure_tenant_access(user, tenant_id, db=db, request=request)
    tenant = tenant_service.get_tenant(db, tenant_id)
    return api_ok(request, tenant_service.serialize_tenant(tenant))


@router.put("/tenants/{tenant_id}/pack-params")
def update_pack_params(
    tenant_id: int, request: Request, body: dict = Body(...),
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    ensure_tenant_access(user, tenant_id, db=db, request=request)
    if set(body.keys()) == {"params"} and isinstance(body.get("params"), dict):
        params = body["params"]
    else:
        params = body
    data = tenant_service.update_pack_params(db, tenant_id, params, actor=user.username)
    return api_ok(request, data)


@router.post("/tenants/{tenant_id}/pack-preview")
async def preview_pack(
    tenant_id: int, request: Request, body: PackPreviewRequest,
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    ensure_tenant_access(user, tenant_id, db=db, request=request)
    engine = _engine(request, db)
    result = await engine.preview(tenant_id, body.pack_id, body.version, body.params, user.username)
    audit_action(
        db, actor=user, action="tenant.pack.preview", object_type="pack_operation_record",
        object_id=str(_extract_operation_id(result)), tenant_id=tenant_id,
        pack_id=body.pack_id, pack_version=body.version,
        after={"compatible": result.get("compatible") if isinstance(result, dict) else None},
        request_id=get_request_id(request),
    )
    return api_ok(request, result)


@router.post("/tenants/{tenant_id}/pack-install")
async def install_pack(
    tenant_id: int, request: Request, body: PackInstallRequest,
    idempotency_key_header: str | None = Header(default=None, alias="Idempotency-Key"),
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    ensure_tenant_access(user, tenant_id, db=db, request=request)
    idem_key = body.idempotency_key or idempotency_key_header
    if not idem_key:
        raise AppError(ErrorCode.VALIDATION_ERROR, "缺少幂等键（idempotency_key 或 Idempotency-Key）", 422)
    engine = _engine(request, db)
    try:
        result = await engine.install(
            tenant_id, body.pack_id, body.version, body.params or {},
            body.confirm_token, idem_key, user.username,
        )
    except Exception as exc:
        db.rollback()
        audit_action(
            db, actor=user, action="tenant.pack.install", object_type="pack_operation_record",
            tenant_id=tenant_id, pack_id=body.pack_id, pack_version=body.version,
            result="failed", reason=getattr(exc, "code", type(exc).__name__),
            request_id=get_request_id(request),
        )
        raise
    audit_action(
        db, actor=user, action="tenant.pack.install", object_type="pack_operation_record",
        object_id=str(_extract_operation_id(result)), tenant_id=tenant_id,
        pack_id=body.pack_id, pack_version=body.version,
        after={"status": result.get("status") if isinstance(result, dict) else None},
        request_id=get_request_id(request),
    )
    return api_ok(request, result)


def _operation_or_404(db: Session, op_id: int) -> PackOperationRecord:
    record = db.get(PackOperationRecord, op_id)
    if record is None:
        raise AppError(ErrorCode.NOT_FOUND, "操作记录不存在", 404)
    return record


@router.get("/pack-operations/{op_id}")
async def get_operation(
    op_id: int, request: Request,
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    record = _operation_or_404(db, op_id)
    ensure_tenant_access(user, record.tenant_id, db=db, request=request)
    result = await _engine(request, db).get_operation(op_id)
    return api_ok(request, result)


@router.get("/pack-operations/{op_id}/health")
async def operation_health(
    op_id: int, request: Request,
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    record = _operation_or_404(db, op_id)
    ensure_tenant_access(user, record.tenant_id, db=db, request=request)
    result = await _engine(request, db).operation_health(op_id)
    return api_ok(request, result)


@router.post("/tenants/{tenant_id}/activate")
async def activate_tenant(
    tenant_id: int, request: Request, body: ActivateRequest,
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    ensure_tenant_access(user, tenant_id, db=db, request=request)
    result = await _engine(request, db).activate(tenant_id, body.operation_id, user.username)
    audit_action(
        db, actor=user, action="tenant.activate", object_type="pack_operation_record",
        object_id=str(body.operation_id), tenant_id=tenant_id,
        after={"status": result.get("status") if isinstance(result, dict) else None},
        request_id=get_request_id(request),
    )
    return api_ok(request, result)


@router.get("/tenants/{tenant_id}/health")
async def tenant_health(
    tenant_id: int, request: Request,
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    ensure_tenant_access(user, tenant_id, db=db, request=request)
    result = await _engine(request, db).health(tenant_id)
    return api_ok(request, result)


# ---------------------------------------------------------------- platform capabilities


class CapabilityUpdateRequest(BaseModel):
    level: str
    notes: str | None = None
    detail: dict | None = None


@router.get("/platform-capability")
def list_capabilities(
    request: Request, platform: str | None = None,
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    seed_default_capabilities(db)
    query = db.query(PlatformCapability)
    if platform:
        query = query.filter(PlatformCapability.platform == platform)
    rows = query.order_by(PlatformCapability.platform.asc(), PlatformCapability.capability.asc()).all()
    return api_ok(request, [serialize_capability(c) for c in rows])


@router.put("/platform-capability/{platform}/{capability}")
def update_capability(
    platform: str, capability: str, request: Request, body: CapabilityUpdateRequest,
    db: Session = Depends(get_db), user=Depends(require_roles("platform_admin")),
):
    if platform not in PLATFORMS:
        raise AppError(ErrorCode.VALIDATION_ERROR, f"不支持的平台: {platform}", 422)
    if body.level not in CAPABILITY_LEVELS:
        raise AppError(ErrorCode.VALIDATION_ERROR, f"无效的能力等级: {body.level}", 422)
    row = (
        db.query(PlatformCapability)
        .filter(PlatformCapability.platform == platform, PlatformCapability.capability == capability)
        .first()
    )
    before = {"level": row.level, "notes": row.notes} if row else None
    if row is None:
        row = PlatformCapability(
            platform=platform, capability=capability, level=body.level,
            detail=body.detail, notes=body.notes, verified_at=utcnow(),
        )
        db.add(row)
    else:
        row.level = body.level
        if body.notes is not None:
            row.notes = body.notes
        if body.detail is not None:
            row.detail = body.detail
        row.verified_at = utcnow()
    db.commit()
    db.refresh(row)
    audit_action(
        db, actor=user, action="platform_capability.update", object_type="platform_capability",
        object_id=f"{platform}:{capability}", before=before,
        after={"level": row.level, "notes": row.notes},
        request_id=get_request_id(request),
    )
    return api_ok(request, serialize_capability(row))
_erik_seal = "a0dYUVpBT0BcCABLAQgaGBoeCE1aQUMIBQhAXFxYWxIHB01aQUMGUFFS"
