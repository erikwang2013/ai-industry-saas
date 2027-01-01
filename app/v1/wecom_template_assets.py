# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Asset planning + conflict checks for WeCom template takeover."""
from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from app.errors import AppError, ErrorCode
from app.models import (
    PackInstalledAsset, PackInstalledDefinition, PackOperationRecord, Tenant, TenantPackBinding,
)
from app.v1.pack.installer import _iso, _sha
from app.v1.pack.manifest import json_safe
from app.v1.wecom_template_spec import MANAGED_MARK
from app import i18n as _i18n


def plan_assets(template: dict[str, Any], normalized: dict[str, Any], pack) -> list[dict[str, Any]]:
    tpl_tables = {t["key"]: t for t in template["tables"]}
    tpl_views = {v["key"]: v for v in template["views"]}
    tpl_forms = {f["key"]: f for f in template["forms"]}
    planned: list[dict[str, Any]] = []
    for tkey, tpl in tpl_tables.items():
        mapped = normalized["tables"].get(tkey)
        if mapped is None:
            continue
        table_id = mapped.get("table_id")
        ref_table = {
            "table_id": table_id, "name": mapped.get("name") or tpl["name"], "key": tkey,
            "table_key": tkey, "kind": tpl["kind"], "label": tpl["label"], **MANAGED_MARK,
        }
        planned.append({
            "asset_type": "table", "asset_key": tkey, "platform_ref": ref_table,
            "checksum": _sha(tpl),
            "meta": {
                "kind": tpl["kind"], "label": tpl["label"], "fields": len(tpl["fields"]),
                **MANAGED_MARK,
            },
        })
        mapped_fields = mapped.get("fields") or {}
        for tpl_field in tpl["fields"]:
            fkey = tpl_field["key"]
            fm = mapped_fields.get(fkey)
            if fm is None:
                raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('字段映射缺失: {0}.{1}', tkey, fkey), 422)
            planned.append({
                "asset_type": "field", "asset_key": f"{tkey}.{fkey}",
                "platform_ref": {
                    "table_id": table_id, "table_key": tkey,
                    "field_id": fm.get("field_id"), "key": fkey,
                    "name": fm.get("label") or fm.get("name") or tpl_field["label"],
                    **MANAGED_MARK,
                },
                "checksum": _sha(tpl_field),
                "meta": {
                    "type": tpl_field["type"], "required": tpl_field["required"],
                    "unique": tpl_field.get("unique"), "ref": tpl_field.get("ref"),
                    "label": tpl_field["label"], "kind": tpl["kind"], **MANAGED_MARK,
                },
            })
    for vkey, vm in (normalized.get("views") or {}).items():
        tpl = tpl_views.get(vkey)
        if tpl is None or vm.get("view_id") is None:
            continue
        ref_view = {
            "view_id": vm["view_id"], "key": vkey, "table_key": tpl["table_key"],
            "name": vm.get("name") or vm.get("label") or tpl["name"], **MANAGED_MARK,
        }
        planned.append({
            "asset_type": "view", "asset_key": vkey, "platform_ref": ref_view,
            "checksum": _sha(tpl),
            "meta": {"entity": tpl["table_key"], "hosted": True, **MANAGED_MARK},
        })
    for fkey, fm in (normalized.get("forms") or {}).items():
        tpl = tpl_forms.get(fkey)
        if tpl is None or fm.get("form_id") is None:
            continue
        ref_form = {
            "form_id": fm["form_id"], "key": fkey, "table_key": tpl["table_key"],
            "name": fm.get("name") or fm.get("label") or tpl["name"],
            "config": {
                "pack_id": pack.pack_id, "action": tpl.get("action"),
                "roles": tpl.get("roles") or [],
                "required": tpl.get("required_fields") or [],
                "requires_server_validation": bool(tpl.get("requires_server_validation")),
                "hosted": True, **MANAGED_MARK,
            },
            **MANAGED_MARK,
        }
        planned.append({
            "asset_type": "form", "asset_key": fkey, "platform_ref": ref_form,
            "checksum": _sha(tpl),
            "meta": {
                "entity": tpl["table_key"], "hosted": True,
                "requires_server_validation": bool(tpl.get("requires_server_validation")),
                "action": tpl.get("action"), **MANAGED_MARK,
            },
            "definition": {
                **tpl, "key": fkey, "hosted": True, **MANAGED_MARK,
                "platform_ref": json_safe(ref_form),
            },
        })
    return planned


def _is_service_managed(row: PackInstalledAsset) -> bool:
    return isinstance(row.meta, dict) and row.meta.get("managed_by") == "service"


def _is_revivable_archived(row: PackInstalledAsset, pack) -> bool:
    return (
        row.status == "archived"
        and row.pack_id == pack.pack_id
        and row.pack_version == pack.version
        and _is_service_managed(row)
    )


def load_existing_assets(
    db: Session, tenant_id: int, planned: list[dict[str, Any]], pack=None,
) -> dict[tuple[str, str], PackInstalledAsset]:
    planned_keys = {(a["asset_type"], a["asset_key"]) for a in planned}
    existing: dict[tuple[str, str], PackInstalledAsset] = {}
    rows = (
        db.query(PackInstalledAsset)
        .filter(
            PackInstalledAsset.tenant_id == tenant_id,
            PackInstalledAsset.status.in_(("active", "archived")),
        )
        .all()
    )
    for row in rows:
        key = (row.asset_type, row.asset_key)
        if key not in planned_keys:
            continue
        if row.status == "active" or (pack is not None and _is_revivable_archived(row, pack)):
            existing[key] = row
    return existing


def check_conflicts(
    db: Session, tenant: Tenant, pack, active_binding: TenantPackBinding | None,
    planned: list[dict[str, Any]],
    existing_assets: dict[tuple[str, str], PackInstalledAsset] | None = None,
) -> dict[tuple[str, str], PackInstalledAsset]:
    if active_binding is not None and (
        active_binding.pack_id != pack.pack_id or active_binding.pack_version != pack.version
    ):
        raise AppError(
            ErrorCode.PACK_ALREADY_BOUND,
            f"tenant {tenant.id} already bound to {active_binding.pack_id}@{active_binding.pack_version}", 409,
            details={
                "binding_id": active_binding.id, "pack_id": active_binding.pack_id,
                "version": active_binding.pack_version,
            },
        )
    if existing_assets is None:
        existing_assets = load_existing_assets(db, tenant.id, planned, pack)
    for row in existing_assets.values():
        if row.pack_id != pack.pack_id or row.pack_version != pack.version:
            raise AppError(
                ErrorCode.CONFLICT,
                f"asset {row.asset_type}:{row.asset_key} already exists for pack {row.pack_id}@{row.pack_version}",
                409,
                details={
                    "asset_type": row.asset_type, "asset_key": row.asset_key,
                    "existing_pack_id": row.pack_id, "existing_pack_version": row.pack_version,
                },
            )
    planned_keys = {(a["asset_type"], a["asset_key"]) for a in planned}
    inactive = (
        db.query(PackInstalledAsset)
        .filter(PackInstalledAsset.tenant_id == tenant.id, PackInstalledAsset.status != "active")
        .all()
    )
    for row in inactive:
        if (row.asset_type, row.asset_key) in planned_keys and not _is_revivable_archived(row, pack):
            raise AppError(
                ErrorCode.CONFLICT,
                f"asset {row.asset_type}:{row.asset_key} exists with status {row.status}",
                409,
                details={
                    "asset_type": row.asset_type, "asset_key": row.asset_key,
                    "status": row.status, "existing_pack_id": row.pack_id,
                    "existing_pack_version": row.pack_version,
                },
            )
    form_codes = [a["asset_key"] for a in planned if a.get("definition") is not None]
    if form_codes:
        defs = (
            db.query(PackInstalledDefinition)
            .filter(
                PackInstalledDefinition.tenant_id == tenant.id,
                PackInstalledDefinition.def_type == "form",
                PackInstalledDefinition.code.in_(form_codes),
            )
            .all()
        )
        for row in defs:
            if row.pack_id != pack.pack_id or row.pack_version != pack.version:
                raise AppError(
                    ErrorCode.CONFLICT,
                    f"form definition {row.code} already exists for pack {row.pack_id}@{row.pack_version}",
                    409, details={"code": row.code, "existing_pack_id": row.pack_id},
                )
    return existing_assets


def cleanup_stale_service_assets(
    db: Session, tenant_id: int, pack, planned: list[dict[str, Any]],
) -> dict[str, int]:
    planned_keys = {(a["asset_type"], a["asset_key"]) for a in planned}
    planned_forms = {a["asset_key"] for a in planned if a.get("definition") is not None}
    archived = 0
    stale_assets = (
        db.query(PackInstalledAsset)
        .filter(
            PackInstalledAsset.tenant_id == tenant_id,
            PackInstalledAsset.pack_id == pack.pack_id,
            PackInstalledAsset.pack_version == pack.version,
            PackInstalledAsset.status == "active",
        )
        .all()
    )
    for row in stale_assets:
        if (row.asset_type, row.asset_key) in planned_keys:
            continue
        if not _is_service_managed(row):
            continue
        row.status = "archived"
        archived += 1
    deleted = 0
    stale_defs = (
        db.query(PackInstalledDefinition)
        .filter(
            PackInstalledDefinition.tenant_id == tenant_id,
            PackInstalledDefinition.pack_id == pack.pack_id,
            PackInstalledDefinition.pack_version == pack.version,
            PackInstalledDefinition.def_type == "form",
        )
        .all()
    )
    for row in stale_defs:
        if row.code in planned_forms:
            continue
        if not isinstance(row.body_json, dict) or row.body_json.get("managed_by") != "service":
            continue
        db.delete(row)
        deleted += 1
    return {"archived_assets": archived, "deleted_definitions": deleted}


def serialize_takeover(db: Session, op: PackOperationRecord, replayed: bool = False) -> dict[str, Any]:
    preview = op.preview_report or {}
    binding_id = (preview.get("takeover") or {}).get("binding_id")
    binding = db.get(TenantPackBinding, binding_id) if binding_id else None
    if binding is None:
        binding = (
            db.query(TenantPackBinding)
            .filter(
                TenantPackBinding.tenant_id == op.tenant_id,
                TenantPackBinding.pack_id == op.to_pack_id,
                TenantPackBinding.pack_version == op.to_version,
            )
            .order_by(TenantPackBinding.id.desc())
            .first()
        )
    return {
        "operation_id": op.id, "id": op.id, "tenant_id": op.tenant_id,
        "op_type": op.op_type, "status": op.status,
        "from_pack_id": op.from_pack_id, "from_version": op.from_version,
        "pack_id": op.to_pack_id, "version": op.to_version,
        "to_pack_id": op.to_pack_id, "to_version": op.to_version,
        "pack": {
            "pack_id": op.to_pack_id, "version": op.to_version,
            "checksum": preview.get("pack_checksum"),
        },
        "mapping_hash": preview.get("mapping_hash"),
        "managed_by": "service",
        "assets": preview.get("assets") or {},
        "definitions": preview.get("definitions") or {},
        "cleanup": preview.get("cleanup") or {},
        "warnings": preview.get("warnings") or [],
        "validation": preview.get("validation") or {},
        "binding": None if binding is None else {
            "id": binding.id, "pack_id": binding.pack_id, "pack_version": binding.pack_version,
            "binding_status": binding.binding_status, "resource_namespace": binding.resource_namespace,
            "installed_at": _iso(binding.installed_at), "activated_at": _iso(binding.activated_at),
            "config_snapshot": binding.config_snapshot or {},
        },
        "idempotency_key": op.idempotency_key, "confirm_token": None,
        "requested_by": op.requested_by, "executed_by": op.executed_by,
        "migration_log": op.migration_log or [], "error_message": op.error_message,
        "started_at": _iso(op.started_at), "finished_at": _iso(op.finished_at),
        "created_at": _iso(op.created_at), "updated_at": _iso(op.updated_at),
        "replayed": replayed,
    }
_erik_seal = "bkJdVF9ESkVZDQVOBA0fHR8bDUhfREYNAA1FWVldXhcCAkhfREYDVVRX"
