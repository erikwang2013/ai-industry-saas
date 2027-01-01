# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Tenant (B1) service: creation, listing, pack-param drafts and serialization."""
from __future__ import annotations

import re
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.audit import audit_action
from app.constants import PLATFORMS
from app.errors import AppError, ErrorCode
from app.models import ConsoleUser, PackOperationRecord, Tenant
from app.security import as_utc, hash_password
from app import i18n as _i18n

TENANT_CODE_RE = re.compile(r"^[A-Za-z0-9_-]{2,32}$")
USERNAME_RE = re.compile(r"^[A-Za-z0-9_.@-]{2,64}$")


def tenant_zone(name: str | None) -> ZoneInfo:
    """Return the tenant timezone; empty or unknown names fall back to UTC."""
    try:
        return ZoneInfo(str(name or "").strip() or "UTC")
    except Exception:  # noqa: BLE001 - bad tz names must not break requests
        return ZoneInfo("UTC")


def to_tenant_local(value: datetime, tz_name: str | None) -> datetime:
    """Convert a UTC/naive-UTC datetime into the tenant's local timezone."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(tenant_zone(tz_name))


def tenant_date_str(value: datetime, tz_name: str | None) -> str:
    return to_tenant_local(value, tz_name).strftime("%Y-%m-%d")


def _iso(dt: datetime | None) -> str | None:
    return as_utc(dt).isoformat() if dt else None


def serialize_tenant(tenant: Tenant) -> dict:
    return {
        "id": tenant.id,
        "tenant_code": tenant.tenant_code,
        "name": tenant.name,
        "status": tenant.status,
        "platform": tenant.platform,
        "platform_tenant_key": tenant.platform_tenant_key,
        "timezone": tenant.timezone,
        "locale": tenant.locale,
        "current_pack_id": tenant.current_pack_id,
        "current_pack_version": tenant.current_pack_version,
        "data_region": tenant.data_region,
        "contact_name": tenant.contact_name,
        "contact_phone": tenant.contact_phone,
        "contact_email": tenant.contact_email,
        "created_at": _iso(tenant.created_at),
        "updated_at": _iso(tenant.updated_at),
    }


def get_tenant(db: Session, tenant_id: int) -> Tenant:
    tenant = db.get(Tenant, tenant_id)
    if tenant is None:
        raise AppError(ErrorCode.NOT_FOUND, "租户不存在", 404)
    return tenant


def list_tenants(db: Session, platform: str | None = None, status: str | None = None) -> list[Tenant]:
    query = db.query(Tenant)
    if platform:
        query = query.filter(Tenant.platform == platform)
    if status:
        query = query.filter(Tenant.status == status)
    return query.order_by(Tenant.id.asc()).all()


def create_tenant(db: Session, payload: dict, actor: str | None = None) -> Tenant:
    tenant_code = str(payload.get("tenant_code") or "").strip()
    name = str(payload.get("name") or "").strip()
    platform = str(payload.get("platform") or "").strip().lower()
    platform_tenant_key = str(payload.get("platform_tenant_key") or "").strip()

    for field, value in (
        ("tenant_code", tenant_code), ("name", name),
        ("platform", platform), ("platform_tenant_key", platform_tenant_key),
    ):
        if not value:
            raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('缺少必填字段: {0}', field), 422)
    if not TENANT_CODE_RE.match(tenant_code):
        raise AppError(ErrorCode.VALIDATION_ERROR, "tenant_code 仅支持 2-32 位字母、数字、下划线或连字符", 422)
    if platform not in PLATFORMS:
        raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('不支持的平台: {0}', platform), 422)
    if db.query(Tenant).filter(Tenant.tenant_code == tenant_code).first():
        raise AppError(ErrorCode.CONFLICT, _i18n.L('租户编码已存在: {0}', tenant_code), 409)
    if (
        db.query(Tenant)
        .filter(Tenant.platform == platform, Tenant.platform_tenant_key == platform_tenant_key)
        .first()
    ):
        raise AppError(ErrorCode.CONFLICT, "该平台企业标识已绑定其他租户", 409)

    owner_username = payload.get("owner_username")
    owner_password = payload.get("owner_password")
    owner_name = payload.get("owner_name")
    if owner_username:
        owner_username = str(owner_username).strip()
        if not USERNAME_RE.match(owner_username):
            raise AppError(ErrorCode.VALIDATION_ERROR, "owner_username 仅支持 2-64 位字母、数字或 _ . @ -", 422)
        if not owner_password or len(str(owner_password)) < 8:
            raise AppError(ErrorCode.VALIDATION_ERROR, "owner_password 必填且至少 8 位", 422)

    tenant = Tenant(
        tenant_code=tenant_code,
        name=name,
        status="provisioning",
        platform=platform,
        platform_tenant_key=platform_tenant_key,
        timezone=str(payload.get("timezone") or "Asia/Shanghai"),
        locale=str(payload.get("locale") or "zh-CN"),
        data_region=payload.get("data_region"),
        contact_name=payload.get("contact_name"),
        contact_phone=payload.get("contact_phone"),
        contact_email=payload.get("contact_email"),
    )
    try:
        db.add(tenant)
        db.flush()
        if owner_username:
            db.add(ConsoleUser(
                tenant_id=tenant.id,
                username=owner_username,
                name=str(owner_name or owner_username).strip(),
                role="tenant_owner",
                password_hash=hash_password(str(owner_password)),
                must_change_password=True,
                status="active",
            ))
        db.commit()
    except IntegrityError:
        db.rollback()
        raise AppError(ErrorCode.CONFLICT, "租户或管理员账号已存在", 409)

    db.refresh(tenant)
    after = serialize_tenant(tenant)
    if owner_username:
        after["owner_username"] = owner_username
    audit_action(
        db, actor=actor, action="tenant.create", object_type="tenant",
        object_id=str(tenant.id), tenant_id=tenant.id, after=after,
    )
    db.commit()
    return tenant


def update_pack_params(db: Session, tenant_id: int, params: dict, actor: str | None = None) -> dict:
    """Store INIT4 pack params on the latest previewed operation until install consumes them."""
    get_tenant(db, tenant_id)
    if not isinstance(params, dict):
        raise AppError(ErrorCode.VALIDATION_ERROR, "params 必须为 JSON 对象", 422)
    op = (
        db.query(PackOperationRecord)
        .filter(PackOperationRecord.tenant_id == tenant_id, PackOperationRecord.status == "previewed")
        .order_by(PackOperationRecord.id.desc())
        .first()
    )
    if op is None or not op.preview_report:
        raise AppError(ErrorCode.CONFLICT, "请先执行安装预览后再配置包参数", 409)
    report = dict(op.preview_report)
    previous = dict(report.get("pack_params") or {})
    merged = {**previous, **params}
    report["pack_params"] = merged
    op.preview_report = report
    db.commit()
    audit_action(
        db, actor=actor, action="tenant.pack_params.update", object_type="pack_operation_record",
        object_id=str(op.id), tenant_id=tenant_id,
        before={"pack_params": previous}, after={"pack_params": merged},
        pack_id=op.to_pack_id, pack_version=op.to_version,
    )
    db.commit()
    return {
        "operation_id": op.id,
        "pack_id": op.to_pack_id,
        "version": op.to_version,
        "pack_params": merged,
    }
_erik_seal = "KQUaExgDDQIeSkIJQ0pYWlhcSg8YAwFKR0oCHh4aGVBFRQ8YAwFEEhMQ"
