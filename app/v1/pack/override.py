# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Tenant override layer (B20): validate / submit / approve / apply / rollback / upgrade compatibility.

``add_enum_option`` and field-level ``rename_label`` update real platform field
metadata through ``PlatformAdapter.update_field`` (label/type/required/options/meta)
in addition to B20 asset metadata and cached installed definitions
(``pack_installed_definition``). ``add_field`` creates a real platform field
through ``create_fields``. Entity/table label renames update the platform table
label through ``PlatformAdapter.update_table`` and installed table asset
metadata when the adapter supports it; otherwise they fall back to override
metadata only. Form/dashboard/agent label renames update cached installed
definitions only; other form/dashboard overrides update the cached installed
definitions consumed by the service layer. Upgrade-time compatibility is
informational (``needs_review``) and never blocks an upgrade.
"""
from __future__ import annotations

import copy
from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.adapters.base import AdapterContext, FieldSpec, PlatformError, TableRef
from app.audit import write_runtime_audit
from app.constants import ACTIVE_BINDING_STATUSES
from app.db import utcnow
from app.errors import AppError, ErrorCode
from app.models import (
    PackInstalledAsset, PackInstalledDefinition, PackRegistry, Tenant,
    TenantPackBinding, TenantPackOverride,
)
from app.v1.pack.installer import PackEngine, _iso, _sha
from app.v1.pack.manifest import json_safe
from app.v1.pack.registry import PackRegistryService
from app.v1.pack.validator import UNIFIED_FIELD_TYPES

_RESERVED_FIELD_KEYS = {"id", "tenant_id", "created_at", "updated_at", "record_status", "status"}
_DESTRUCTIVE_HINTS = (
    "delete", "remove", "drop", "replace", "clear", "reset", "state",
    "transition", "action", "guard", "role", "permission", "gate",
)
_FIELD_PROPERTIES = {"key", "label", "type", "required", "options", "meta"}


def _list(doc: Any, key: str) -> list[dict]:
    items = doc.get(key) if isinstance(doc, dict) else doc
    return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []


def _find_entity(defs: dict, key: Any) -> dict | None:
    return next((e for e in _list(defs.get("entities"), "entities") if e.get("key") == key), None)


def _find_field(entity: dict | None, key: Any) -> dict | None:
    if entity is None:
        return None
    return next((f for f in _list(entity.get("fields"), "fields") if f.get("key") == key), None)


def _find_form(defs: dict, key: Any) -> dict | None:
    return next((f for f in _list(defs.get("forms"), "forms") if f.get("key") == key), None)


def _find_dashboard(defs: dict, key: Any) -> dict | None:
    return next((d for d in _list(defs.get("dashboards"), "dashboards") if d.get("key") == key), None)


def _find_agent(defs: dict, key: Any) -> dict | None:
    return next((a for a in _list(defs.get("agents"), "agents") if a.get("key") == key), None)


def _field_key(entry: Any) -> str | None:
    if isinstance(entry, str):
        return entry
    if isinstance(entry, dict) and isinstance(entry.get("key"), str):
        return entry["key"]
    return None


def _form_field_keys(form: dict) -> list[str]:
    keys = []
    raw = form.get("fields")
    if isinstance(raw, list):
        for entry in raw:
            key = _field_key(entry)
            if key:
                keys.append(key)
    return keys


def _form_required_keys(defs: dict, form: dict) -> set[str]:
    keys: set[str] = set()
    req = form.get("required")
    if isinstance(req, list):
        keys.update(k for k in req if isinstance(k, str))
    existing = set(_form_field_keys(form))
    entity = _find_entity(defs, form.get("entity"))
    if entity is not None:
        for field in _list(entity.get("fields"), "fields"):
            if field.get("required") and field.get("key") in existing:
                keys.add(field["key"])
    return keys


def _state_context(manifest: dict, defs: dict) -> tuple[str | None, str | None, str | None]:
    states = defs.get("states") if isinstance(defs.get("states"), dict) else {}
    main = manifest.get("main_object") if isinstance(manifest.get("main_object"), dict) else {}
    state_entity = states.get("entity") if isinstance(states.get("entity"), str) else None
    main_entity = main.get("entity") if isinstance(main.get("entity"), str) else state_entity
    main_key = main.get("key") if isinstance(main.get("key"), str) else None
    if main_key is None and isinstance(states.get("main_object"), str):
        main_key = states.get("main_object")
    return state_entity, main_entity, main_key


def _is_table_rename_unsupported(exc: PlatformError) -> bool:
    return exc.code == "PLATFORM_OPERATION_FAILED" and "not supported" in exc.message.lower()


def _resolve_rename_target(manifest: dict, defs: dict, target_ref: str) -> tuple[str | None, dict | None]:
    _, main_entity, main_key = _state_context(manifest, defs)
    if main_key and target_ref == main_key:
        return "main_object", None
    if "." in target_ref:
        entity_key, _, field_key = target_ref.partition(".")
        entity = _find_entity(defs, entity_key)
        field = _find_field(entity, field_key)
        if field is not None:
            if entity_key == main_entity and field_key == main_key:
                return "main_object", {"entity": entity, "field": field}
            return "field", {"entity": entity, "field": field}
        return None, None
    entity = _find_entity(defs, target_ref)
    if entity is not None:
        return "entity", {"entity": entity}
    for kind, finder in (("form", _find_form), ("dashboard", _find_dashboard), ("agent", _find_agent)):
        found = finder(defs, target_ref)
        if found is not None:
            return kind, {"definition": found}
    return None, None


class OverrideService:
    ALLOWED_TYPES = (
        "add_field", "add_enum_option", "rename_label",
        "form_layout", "form_default", "dashboard_filter",
    )

    def __init__(self, db: Session, adapter_factory=None):
        self.db = db
        self._adapter_factory = adapter_factory

    # --- shared helpers ----------------------------------------------------
    @staticmethod
    def _forbid(reason: str, message: str) -> None:
        raise AppError(ErrorCode.PACK_OVERRIDE_FORBIDDEN, message, 422, details={"reason": reason})

    def _pack_defs(self, pack_id: str, version: str) -> tuple[PackRegistry, dict]:
        pack = PackRegistryService(self.db).get_pack(pack_id, version, status="published")
        defs = PackRegistryService.get_definitions(pack)
        if not defs:
            raise AppError(ErrorCode.PACK_NOT_FOUND, f"pack {pack_id}@{version} has no stored definitions", 404)
        return pack, defs

    def _load(self, override_id: int) -> TenantPackOverride:
        row = self.db.get(TenantPackOverride, override_id)
        if row is None:
            raise AppError(ErrorCode.NOT_FOUND, f"override {override_id} not found", 404)
        return row

    def _active_binding(self, tenant_id: int, pack_id: str | None = None) -> TenantPackBinding | None:
        query = self.db.query(TenantPackBinding).filter(
            TenantPackBinding.tenant_id == tenant_id,
            TenantPackBinding.binding_status.in_(ACTIVE_BINDING_STATUSES),
        )
        if pack_id is not None:
            query = query.filter(TenantPackBinding.pack_id == pack_id)
        return query.order_by(TenantPackBinding.id.desc()).first()

    def _adapter_for(self, tenant: Tenant):
        return PackEngine(self.db, self._adapter_factory)._get_adapter(tenant)

    def _check_keys(self, payload: dict, allowed: set[str], label: str) -> None:
        for key in payload:
            if key in allowed:
                continue
            lower = str(key).lower()
            if any(hint in lower for hint in _DESTRUCTIVE_HINTS):
                self._forbid("destructive_change_forbidden", f"{label}: payload key {key!r} is not allowed")
            self._forbid("unknown_payload_key", f"{label}: unknown payload key {key!r}")

    @staticmethod
    def _serialize(row: TenantPackOverride) -> dict[str, Any]:
        return {
            "id": row.id,
            "tenant_id": row.tenant_id,
            "pack_id": row.pack_id,
            "override_type": row.override_type,
            "target_ref": row.target_ref,
            "override_json": row.override_json or {},
            "version": row.version,
            "status": row.status,
            "requested_by": row.requested_by,
            "approved_by": row.approved_by,
            "effective_at": _iso(row.effective_at),
            "created_at": _iso(row.created_at),
            "updated_at": _iso(row.updated_at),
        }

    # --- validation --------------------------------------------------------
    def validate_override(self, pack_id: str, version: str, override_type: str,
                          target_ref: str, override_json: dict) -> dict[str, Any]:
        pack, defs = self._pack_defs(pack_id, version)
        if override_type not in self.ALLOWED_TYPES:
            self._forbid("unknown_override_type", f"override type {override_type!r} is not allowed")
        if not isinstance(target_ref, str) or not target_ref.strip():
            self._forbid("invalid_target", "target_ref must be a non-empty string")
        if not isinstance(override_json, dict):
            self._forbid("malformed_payload", "override_json must be an object")
        target_ref = target_ref.strip()
        validator = getattr(self, f"_validate_{override_type}")
        normalized = validator(pack.manifest or {}, defs, target_ref, override_json)
        return {
            "allowed": True, "override_type": override_type,
            "target_ref": target_ref, "override_json": normalized,
        }

    def _validate_add_field(self, manifest: dict, defs: dict, target_ref: str, payload: dict) -> dict:
        self._check_keys(payload, {"field"}, "add_field")
        field = payload.get("field")
        if not isinstance(field, dict):
            self._forbid("malformed_payload", "add_field requires override_json.field object")
        if target_ref.startswith("base_"):
            self._forbid("base_table_protected", f"base table {target_ref!r} cannot be extended")
        entity = _find_entity(defs, target_ref)
        if entity is None:
            self._forbid("unknown_entity", f"entity {target_ref!r} not found in pack")
        for prop in field:
            if prop not in _FIELD_PROPERTIES:
                self._forbid("unknown_field_property", f"field property {prop!r} is not allowed")
        key = field.get("key")
        if not isinstance(key, str) or not key.strip():
            self._forbid("malformed_payload", "field.key must be a non-empty string")
        key = key.strip()
        if _find_field(entity, key) is not None:
            self._forbid("field_exists", f"field {target_ref}.{key} already exists")
        _, _, main_key = _state_context(manifest, defs)
        if key in _RESERVED_FIELD_KEYS or key == main_key:
            self._forbid("protected_field", f"field key {key!r} is reserved by the core/state machine")
        ftype = field.get("type")
        if ftype not in UNIFIED_FIELD_TYPES:
            self._forbid("unsupported_field_type", f"field type {ftype!r} is not allowed")
        label = field.get("label", key)
        if not isinstance(label, str) or not label.strip():
            self._forbid("malformed_payload", "field.label must be a non-empty string")
        required = field.get("required", False)
        if not isinstance(required, bool):
            self._forbid("malformed_payload", "field.required must be a boolean")
        options = field.get("options") or []
        if not isinstance(options, list) or any(not isinstance(o, str) or not o.strip() for o in options):
            self._forbid("malformed_payload", "field.options must be a list of non-empty strings")
        if len(set(options)) != len(options):
            self._forbid("malformed_payload", "field.options contains duplicates")
        if ftype == "enum" and not options:
            self._forbid("malformed_payload", "enum field requires non-empty options")
        if ftype != "enum" and options:
            self._forbid("malformed_payload", "options are only allowed for enum fields")
        meta = field.get("meta") or {}
        if not isinstance(meta, dict):
            self._forbid("malformed_payload", "field.meta must be an object")
        return {"field": {
            "key": key, "label": label, "type": ftype, "required": required,
            "options": list(options), "meta": json_safe(meta),
        }}

    def _validate_add_enum_option(self, manifest: dict, defs: dict, target_ref: str, payload: dict) -> dict:
        self._check_keys(payload, {"options"}, "add_enum_option")
        options = payload.get("options")
        if (not isinstance(options, list) or not options
                or any(not isinstance(o, str) or not o.strip() for o in options)):
            self._forbid("malformed_payload", "add_enum_option requires a non-empty list of non-empty strings")
        if len(set(options)) != len(options):
            self._forbid("malformed_payload", "duplicate options in payload")
        entity_key, sep, field_key = target_ref.partition(".")
        if not sep or not entity_key or not field_key:
            self._forbid("invalid_target", "add_enum_option target_ref must be '<entity>.<field>'")
        entity = _find_entity(defs, entity_key)
        if entity is None:
            self._forbid("unknown_entity", f"entity {entity_key!r} not found in pack")
        field = _find_field(entity, field_key)
        if field is None:
            self._forbid("unknown_field", f"field {target_ref!r} not found in pack")
        if field.get("type") != "enum":
            self._forbid("field_not_enum", f"field {target_ref!r} is {field.get('type')!r}, not enum")
        state_entity = _state_context(manifest, defs)[0]
        if field_key == "status" and (state_entity is None or entity_key == state_entity):
            self._forbid("state_machine_field", f"enum options of state machine field {target_ref!r} cannot be changed")
        existing = field.get("options") if isinstance(field.get("options"), list) else []
        clash = [o for o in options if o in existing]
        if clash:
            self._forbid("option_exists", f"options already exist on {target_ref!r}: {clash}")
        return {"options": list(options)}

    def _validate_rename_label(self, manifest: dict, defs: dict, target_ref: str, payload: dict) -> dict:
        self._check_keys(payload, {"label", "name"}, "rename_label")
        label, name = payload.get("label"), payload.get("name")
        if label is None and name is None:
            self._forbid("malformed_payload", "rename_label requires label or name")
        if label is not None and name is not None and label != name:
            self._forbid("malformed_payload", "label and name must match when both are provided")
        value = label if label is not None else name
        if not isinstance(value, str) or not value.strip():
            self._forbid("malformed_payload", "rename_label value must be a non-empty string")
        kind, _ = _resolve_rename_target(manifest, defs, target_ref)
        if kind is None:
            self._forbid("unknown_target", f"rename_label target {target_ref!r} not found")
        if kind == "main_object":
            self._forbid("main_object_protected", "the main object key field cannot be renamed")
        return {"label": value} if label is not None else {"name": value}

    def _validate_form_layout(self, manifest: dict, defs: dict, target_ref: str, payload: dict) -> dict:
        self._check_keys(payload, {"fields", "layout"}, "form_layout")
        fields = payload.get("fields")
        if not isinstance(fields, list) or not fields:
            self._forbid("malformed_payload", "form_layout requires a non-empty fields list")
        form = _find_form(defs, target_ref)
        if form is None:
            self._forbid("unknown_form", f"form {target_ref!r} not found in pack")
        existing = set(_form_field_keys(form))
        new_keys: list[str] = []
        for entry in fields:
            key = _field_key(entry)
            if not key:
                self._forbid("malformed_payload", "form_layout fields entries must be field keys")
            if key not in existing:
                self._forbid("unknown_form_field", f"field {key!r} is not part of form {target_ref!r}")
            if key in new_keys:
                self._forbid("malformed_payload", f"duplicate field {key!r} in layout")
            new_keys.append(key)
        missing_required = [k for k in _form_required_keys(defs, form) if k not in new_keys]
        if missing_required:
            self._forbid("required_field_removed", f"form layout must retain required fields: {missing_required}")
        layout = payload.get("layout")
        if layout is not None and not isinstance(layout, dict):
            self._forbid("malformed_payload", "form_layout.layout must be an object")
        normalized: dict[str, Any] = {"fields": json_safe(fields)}
        if layout is not None:
            normalized["layout"] = json_safe(layout)
        return normalized

    def _validate_form_default(self, manifest: dict, defs: dict, target_ref: str, payload: dict) -> dict:
        self._check_keys(payload, {"defaults"}, "form_default")
        defaults = payload.get("defaults")
        if not isinstance(defaults, dict) or not defaults:
            self._forbid("malformed_payload", "form_default requires a non-empty defaults object")
        form = _find_form(defs, target_ref)
        if form is None:
            self._forbid("unknown_form", f"form {target_ref!r} not found in pack")
        entity = _find_entity(defs, form.get("entity"))
        field_keys = {f.get("key") for f in _list(entity.get("fields"), "fields")} if entity else set()
        for key in defaults:
            if not isinstance(key, str) or not key:
                self._forbid("malformed_payload", "default field keys must be strings")
            if key == "status":
                self._forbid("state_machine_field", "status default cannot be overridden (state machine)")
            if key not in field_keys:
                self._forbid("unknown_field", f"field {key!r} does not exist on entity {form.get('entity')!r}")
        return {"defaults": json_safe(defaults)}

    def _validate_dashboard_filter(self, manifest: dict, defs: dict, target_ref: str, payload: dict) -> dict:
        self._check_keys(payload, {"filters", "widget_filters"}, "dashboard_filter")
        dash = _find_dashboard(defs, target_ref)
        if dash is None:
            self._forbid("unknown_dashboard", f"dashboard {target_ref!r} not found in pack")
        normalized: dict[str, Any] = {}
        if "filters" in payload:
            filters = payload["filters"]
            if not isinstance(filters, list) or not filters or any(not isinstance(f, dict) for f in filters):
                self._forbid("malformed_payload", "dashboard_filter.filters must be a non-empty list of objects")
            normalized["filters"] = json_safe(filters)
        if "widget_filters" in payload:
            widget_filters = payload["widget_filters"]
            if isinstance(widget_filters, dict):
                if not widget_filters:
                    self._forbid("malformed_payload", "widget_filters must not be empty")
                existing = dash.get("widget_filters") if isinstance(dash.get("widget_filters"), dict) else {}
                clash = [k for k in widget_filters if k in existing]
                if clash:
                    self._forbid("filter_exists", f"widget filters already exist: {clash}")
            elif isinstance(widget_filters, list):
                if not widget_filters or any(not isinstance(x, dict) for x in widget_filters):
                    self._forbid("malformed_payload", "widget_filters list must contain objects")
            else:
                self._forbid("malformed_payload", "widget_filters must be an object or list")
            normalized["widget_filters"] = json_safe(widget_filters)
        if not normalized:
            self._forbid("malformed_payload", "dashboard_filter requires filters or widget_filters")
        return normalized

    # --- submit / approve --------------------------------------------------
    def submit(self, tenant_id: int, pack_id: str, override_type: str, target_ref: str,
               override_json: dict, requested_by: str) -> dict[str, Any]:
        tenant = self.db.get(Tenant, tenant_id)
        if tenant is None:
            raise AppError(ErrorCode.NOT_FOUND, f"tenant {tenant_id} not found", 404)
        binding = self._active_binding(tenant_id, pack_id)
        if binding is None:
            raise AppError(ErrorCode.CONFLICT,
                           f"tenant {tenant_id} has no active binding for pack {pack_id}", 409)
        validated = self.validate_override(pack_id, binding.pack_version, override_type, target_ref, override_json)
        target_ref = validated["target_ref"]
        current_max = (
            self.db.query(func.max(TenantPackOverride.version))
            .filter(
                TenantPackOverride.tenant_id == tenant_id,
                TenantPackOverride.pack_id == pack_id,
                TenantPackOverride.override_type == override_type,
                TenantPackOverride.target_ref == target_ref,
            )
            .scalar()
        ) or 0
        row = TenantPackOverride(
            tenant_id=tenant_id, pack_id=pack_id, override_type=override_type,
            target_ref=target_ref, override_json=json_safe(validated["override_json"]),
            version=int(current_max) + 1, status="requested", requested_by=requested_by,
        )
        self.db.add(row)
        self.db.flush()
        write_runtime_audit(
            self.db, action="pack.override.submit", object_type="tenant_pack_override",
            tenant_id=tenant_id, actor_id=requested_by, object_id=str(row.id),
            after=self._serialize(row), pack_id=pack_id,
            pack_version=binding.pack_version, result="ok",
        )
        self.db.commit()
        self.db.refresh(row)
        return self._serialize(row)

    async def approve(self, override_id: int, approver: str, approve: bool = True,
                      comment: str = "") -> dict[str, Any]:
        row = self._load(override_id)
        if row.status != "requested":
            raise AppError(ErrorCode.CONFLICT,
                           f"override {override_id} status is {row.status}, expected requested", 409)
        if approver == row.requested_by:
            raise AppError(ErrorCode.SELF_APPROVAL_FORBIDDEN,
                           "requester cannot approve their own override", 422)
        binding = self._active_binding(row.tenant_id, row.pack_id)
        pack_version = binding.pack_version if binding else None
        before = {"status": "requested"}
        if not approve:
            row.status = "rejected"
            row.approved_by = approver
            write_runtime_audit(
                self.db, action="pack.override.approve", object_type="tenant_pack_override",
                tenant_id=row.tenant_id, actor_id=approver, object_id=str(row.id),
                before=before, after={"status": "rejected", "approved_by": approver},
                pack_id=row.pack_id, pack_version=pack_version, result="rejected", reason=comment or None,
            )
            self.db.commit()
            self.db.refresh(row)
            return self._serialize(row)
        row.status = "approved"
        row.approved_by = approver
        write_runtime_audit(
            self.db, action="pack.override.approve", object_type="tenant_pack_override",
            tenant_id=row.tenant_id, actor_id=approver, object_id=str(row.id),
            before=before, after={"status": "approved", "approved_by": approver},
            pack_id=row.pack_id, pack_version=pack_version, result="ok", reason=comment or None,
        )
        self.db.commit()
        return await self.apply(override_id, actor=approver)

    # --- apply -------------------------------------------------------------
    async def apply(self, override_id: int, actor: str | None = None) -> dict[str, Any]:
        row = self._load(override_id)
        if row.status == "effective":
            return self._serialize(row)
        if row.status != "approved":
            raise AppError(ErrorCode.CONFLICT,
                           f"override {override_id} status is {row.status}, expected approved", 409)
        binding = self._active_binding(row.tenant_id, row.pack_id)
        if binding is None:
            raise AppError(ErrorCode.CONFLICT,
                           f"tenant {row.tenant_id} has no active binding for pack {row.pack_id}", 409)
        tenant = self.db.get(Tenant, row.tenant_id)
        if tenant is None:
            raise AppError(ErrorCode.NOT_FOUND, f"tenant {row.tenant_id} not found", 404)
        adapter = self._adapter_for(tenant)
        ctx = AdapterContext(
            tenant_id=tenant.id, platform=tenant.platform,
            request_id=f"pack-override:{row.id}",
            audit={"override_id": row.id, "override_type": row.override_type, "actor": actor},
        )
        applied: dict[str, Any] = {"override_type": row.override_type, "target_ref": row.target_ref}
        handler = getattr(self, f"_apply_{row.override_type}")
        await handler(row, binding, adapter, ctx, applied)
        doc = dict(row.override_json or {})
        doc["_applied"] = json_safe(applied)
        row.override_json = doc
        row.status = "effective"
        row.effective_at = utcnow()
        write_runtime_audit(
            self.db, action="pack.override.apply", object_type="tenant_pack_override",
            tenant_id=row.tenant_id, actor_type="human" if actor else "system",
            actor_id=actor or "system", object_id=str(row.id),
            before={"status": "approved"},
            after={"status": "effective", "version": row.version, "applied": applied},
            pack_id=row.pack_id, pack_version=binding.pack_version, result="ok",
        )
        self.db.commit()
        self.db.refresh(row)
        return self._serialize(row)

    async def _apply_add_field(self, row: TenantPackOverride, binding: TenantPackBinding,
                               adapter: Any, ctx: AdapterContext, applied: dict) -> None:
        entity = row.target_ref
        table_asset = (
            self.db.query(PackInstalledAsset)
            .filter(
                PackInstalledAsset.tenant_id == row.tenant_id,
                PackInstalledAsset.asset_type == "table",
                PackInstalledAsset.asset_key == entity,
                PackInstalledAsset.status == "active",
            )
            .first()
        )
        if table_asset is None:
            raise AppError(ErrorCode.CONFLICT,
                           f"installed table asset {entity!r} not found for tenant {row.tenant_id}", 409)
        ref = table_asset.platform_ref or {}
        table_ref = TableRef(
            table_id=str(ref.get("table_id") or ""),
            name=str(ref.get("name") or entity),
            key=str(ref.get("key") or entity),
        )
        field = (row.override_json or {}).get("field") or {}
        spec = FieldSpec(
            key=field.get("key"), label=field.get("label") or field.get("key"),
            type=field.get("type") or "string", required=bool(field.get("required")),
            options=list(field.get("options") or []), meta=dict(field.get("meta") or {}),
        )
        created = await adapter.create_fields(ctx, table_ref, [spec])
        fref = created.get(spec.key) if isinstance(created, dict) else None
        if hasattr(fref, "field_id"):
            fid, fname = fref.field_id, getattr(fref, "name", None) or spec.label
        elif isinstance(fref, dict):
            fid, fname = fref.get("field_id"), fref.get("name") or spec.label
        else:
            fid, fname = None, spec.label
        platform_ref = {
            "table_id": table_ref.table_id, "table_key": entity,
            "field_id": fid, "key": spec.key, "name": fname,
        }
        asset_key = f"override:{row.id}:{entity}.{spec.key}"
        self.db.add(PackInstalledAsset(
            tenant_id=row.tenant_id, pack_id=row.pack_id, pack_version=binding.pack_version,
            asset_type="field", asset_key=asset_key, platform_ref=json_safe(platform_ref),
            checksum=_sha(field), status="active",
            meta=json_safe({
                "override_id": row.id, "entity": entity, "type": spec.type,
                "required": spec.required, "options": spec.options,
            }),
        ))
        applied.update({
            "asset_key": asset_key, "platform_ref": platform_ref,
            "table_key": entity, "field": spec.key,
        })

    def _field_asset(self, row: TenantPackOverride, entity_key: str,
                     field_key: str) -> PackInstalledAsset | None:
        return (
            self.db.query(PackInstalledAsset)
            .filter(
                PackInstalledAsset.tenant_id == row.tenant_id,
                PackInstalledAsset.pack_id == row.pack_id,
                PackInstalledAsset.asset_type == "field",
                PackInstalledAsset.asset_key == f"{entity_key}.{field_key}",
            )
            .first()
        )

    @staticmethod
    def _field_table_ref(ref: dict, entity_key: str) -> TableRef:
        table_key = str(ref.get("table_key") or entity_key)
        return TableRef(table_id=str(ref.get("table_id") or ""), name=table_key, key=table_key)

    @staticmethod
    def _field_update_spec(registry_field: dict, meta_doc: dict, *, field_key: str,
                           label: str, options: list) -> FieldSpec:
        meta = dict(registry_field.get("meta") or {}) if isinstance(registry_field.get("meta"), dict) else {}
        if meta_doc.get("unique"):
            meta["unique"] = True
        if meta_doc.get("ref"):
            meta["ref"] = meta_doc["ref"]
        return FieldSpec(
            key=str(registry_field.get("key") or field_key),
            label=label,
            type=str(meta_doc.get("type") or registry_field.get("type") or "string"),
            required=bool(meta_doc.get("required", registry_field.get("required", False))),
            options=list(options),
            meta=meta,
        )

    async def _apply_add_enum_option(self, row: TenantPackOverride, binding: TenantPackBinding,
                                     adapter: Any, ctx: AdapterContext, applied: dict) -> None:
        entity_key, _, field_key = row.target_ref.partition(".")
        new_options = list((row.override_json or {}).get("options") or [])
        asset = self._field_asset(row, entity_key, field_key)
        if asset is None:
            applied.update({"field_asset_key": None, "options_added": new_options})
            return
        before_meta = copy.deepcopy(asset.meta or {})
        ref = asset.platform_ref or {}
        registry_field = self._registry_field(row.pack_id, binding.pack_version, entity_key, field_key)
        base_options = before_meta.get("options")
        if not isinstance(base_options, list):
            base_options = list(registry_field.get("options") or [])
        merged = list(base_options) + [o for o in new_options if o not in base_options]
        field_id = str(ref.get("field_id") or "")
        label = str(ref.get("name") or registry_field.get("label")
                    or registry_field.get("name") or field_key)
        spec = self._field_update_spec(registry_field, before_meta, field_key=field_key,
                                       label=label, options=merged)
        await adapter.update_field(ctx, self._field_table_ref(ref, entity_key), field_id, spec)
        asset.meta = json_safe({**before_meta, "options": merged, "override_options": new_options})
        applied.update({
            "field_asset_key": asset.asset_key,
            "field_id": field_id,
            "before_options": list(base_options),
            "after_options": merged,
            "before_meta": json_safe(before_meta),
            "options_added": new_options,
        })

    def _registry_field(self, pack_id: str, version: str | None,
                        entity_key: str, field_key: str) -> dict:
        if not version:
            return {}
        try:
            _, defs = self._pack_defs(pack_id, version)
        except AppError:
            return {}
        field = _find_field(_find_entity(defs, entity_key), field_key)
        return field if isinstance(field, dict) else {}

    def _update_definition(self, tenant_id: int, def_type: str, code: str, mutate, applied: dict) -> None:
        row = (
            self.db.query(PackInstalledDefinition)
            .filter_by(tenant_id=tenant_id, def_type=def_type, code=code)
            .first()
        )
        if row is None:
            return
        before_body = copy.deepcopy(row.body_json or {})
        before_checksum = row.checksum
        body = copy.deepcopy(before_body)
        mutate(body)
        body = json_safe(body)
        row.body_json = body
        row.checksum = _sha(body)
        applied.update({
            "def_type": def_type, "code": code,
            "before_body": json_safe(before_body), "before_checksum": before_checksum,
        })

    async def _apply_rename_label(self, row: TenantPackOverride, binding: TenantPackBinding,
                                  adapter: Any, ctx: AdapterContext, applied: dict) -> None:
        payload = row.override_json or {}
        value = payload.get("label") or payload.get("name")
        kind, info = None, None
        try:
            pack, defs = self._pack_defs(row.pack_id, binding.pack_version)
            kind, info = _resolve_rename_target(pack.manifest or {}, defs, row.target_ref)
        except AppError:
            info = None
        if kind is None:
            kind = "field" if "." in row.target_ref else "unknown"
        applied.update({"target_kind": kind, "label": value, "adapter_rename_supported": False})
        if kind in ("form", "dashboard", "agent"):
            def mutate(body: dict) -> None:
                body["label"] = value
                body["name"] = value
            self._update_definition(row.tenant_id, kind, row.target_ref, mutate, applied)
        elif kind == "field":
            entity_key, _, field_key = row.target_ref.partition(".")
            registry_field = (info or {}).get("field") or {}
            asset = self._field_asset(row, entity_key, field_key)
            if asset is not None:
                before_meta = copy.deepcopy(asset.meta or {})
                ref = dict(asset.platform_ref or {})
                field_id = str(ref.get("field_id") or "")
                before_label = ref.get("name") or registry_field.get("label")
                base_options = before_meta.get("options")
                if not isinstance(base_options, list):
                    base_options = list(registry_field.get("options") or [])
                spec = self._field_update_spec(registry_field, before_meta, field_key=field_key,
                                               label=str(value), options=base_options)
                await adapter.update_field(ctx, self._field_table_ref(ref, entity_key), field_id, spec)
                asset.platform_ref = json_safe({**ref, "name": value})
                applied.update({
                    "adapter_rename_supported": True,
                    "field_asset_key": asset.asset_key,
                    "field_id": field_id,
                    "before_label": before_label,
                    "after_label": value,
                    "before_meta": json_safe(before_meta),
                })
            else:
                applied["before_label"] = registry_field.get("label")
        elif info and kind == "entity":
            entity = info.get("entity") or {}
            entity_label = entity.get("label")
            applied["before_label"] = entity_label
            table_asset = (
                self.db.query(PackInstalledAsset)
                .filter(
                    PackInstalledAsset.tenant_id == row.tenant_id,
                    PackInstalledAsset.asset_type == "table",
                    PackInstalledAsset.asset_key == row.target_ref,
                    PackInstalledAsset.status == "active",
                )
                .first()
            )
            if table_asset is None or adapter is None:
                return
            ref = dict(table_asset.platform_ref or {})
            before_meta = copy.deepcopy(table_asset.meta or {})
            table_label = ref.get("label") or before_meta.get("label") or entity_label
            table_ref = TableRef(
                table_id=str(ref.get("table_id") or ""),
                name=str(ref.get("name") or entity.get("name") or row.target_ref),
                key=str(ref.get("key") or row.target_ref),
            )
            try:
                updated = await adapter.update_table(ctx, table_ref, str(value))
            except PlatformError as exc:
                if not _is_table_rename_unsupported(exc):
                    raise
                applied["before_label"] = table_label
                return
            table_asset.platform_ref = json_safe({**ref, "label": value})
            table_asset.meta = json_safe({**before_meta, "label": value})
            applied.update({
                "adapter_rename_supported": True,
                "table_asset_key": table_asset.asset_key,
                "table_id": updated.table_id,
                "before_label": table_label,
                "after_label": value,
                "before_meta": json_safe(before_meta),
            })

    async def _apply_form_layout(self, row: TenantPackOverride, binding: TenantPackBinding,
                                 adapter: Any, ctx: AdapterContext, applied: dict) -> None:
        payload = row.override_json or {}
        fields = payload.get("fields") or []
        applied.update({"fields": fields, "adapter_layout_supported": False})
        if "layout" in payload:
            applied["layout"] = payload.get("layout")
        def mutate(body: dict) -> None:
            body["fields"] = copy.deepcopy(fields)
            if "layout" in payload:
                body["layout"] = copy.deepcopy(payload.get("layout"))
        self._update_definition(row.tenant_id, "form", row.target_ref, mutate, applied)

    async def _apply_form_default(self, row: TenantPackOverride, binding: TenantPackBinding,
                                  adapter: Any, ctx: AdapterContext, applied: dict) -> None:
        defaults = (row.override_json or {}).get("defaults") or {}
        applied["defaults"] = defaults
        def mutate(body: dict) -> None:
            existing = body.get("defaults") if isinstance(body.get("defaults"), dict) else {}
            body["defaults"] = {**copy.deepcopy(existing), **copy.deepcopy(defaults)}
        self._update_definition(row.tenant_id, "form", row.target_ref, mutate, applied)

    async def _apply_dashboard_filter(self, row: TenantPackOverride, binding: TenantPackBinding,
                                      adapter: Any, ctx: AdapterContext, applied: dict) -> None:
        payload = row.override_json or {}
        applied.update({k: payload[k] for k in ("filters", "widget_filters") if k in payload})
        def mutate(body: dict) -> None:
            if "filters" in payload:
                body["filters"] = list(body.get("filters") or []) + copy.deepcopy(payload["filters"])
            if "widget_filters" in payload:
                widget_filters = copy.deepcopy(payload["widget_filters"])
                if isinstance(widget_filters, dict):
                    existing = body.get("widget_filters") if isinstance(body.get("widget_filters"), dict) else {}
                    body["widget_filters"] = {**existing, **widget_filters}
                else:
                    body["widget_filters"] = list(body.get("widget_filters") or []) + widget_filters
        self._update_definition(row.tenant_id, "dashboard", row.target_ref, mutate, applied)

    # --- rollback ----------------------------------------------------------
    async def _rollback_field_update(self, row: TenantPackOverride, binding: TenantPackBinding | None,
                                     adapter: Any, ctx: AdapterContext, applied: dict) -> None:
        asset_key = applied.get("field_asset_key")
        if not asset_key or adapter is None:
            return
        asset = (
            self.db.query(PackInstalledAsset)
            .filter_by(tenant_id=row.tenant_id, asset_type="field", asset_key=asset_key)
            .first()
        )
        if asset is None:
            return
        entity_key, _, field_key = row.target_ref.partition(".")
        ref = asset.platform_ref or {}
        field_id = str(applied.get("field_id") or ref.get("field_id") or "")
        meta_doc = applied.get("before_meta")
        meta_doc = dict(meta_doc) if isinstance(meta_doc, dict) else dict(asset.meta or {})
        registry_field = self._registry_field(
            row.pack_id, binding.pack_version if binding is not None else None, entity_key, field_key)
        if row.override_type == "add_enum_option":
            label = str(ref.get("name") or registry_field.get("label") or field_key)
            options = list(applied.get("before_options") or [])
        else:
            label = str(applied.get("before_label") or ref.get("name") or field_key)
            options = meta_doc.get("options")
            if not isinstance(options, list):
                options = list(registry_field.get("options") or [])
        spec = self._field_update_spec(registry_field, meta_doc, field_key=field_key,
                                       label=label, options=options)
        try:
            await adapter.update_field(ctx, self._field_table_ref(ref, entity_key), field_id, spec)
        except PlatformError as exc:
            if exc.code != "NOT_FOUND" and exc.raw_status != 404:
                raise
        if row.override_type == "rename_label":
            asset.platform_ref = json_safe(
                {**ref, "name": applied.get("before_label") or ref.get("name")})

    async def _rollback_table_update(self, row: TenantPackOverride, adapter: Any,
                                     ctx: AdapterContext, applied: dict) -> None:
        asset = (
            self.db.query(PackInstalledAsset)
            .filter_by(tenant_id=row.tenant_id, asset_type="table",
                       asset_key=applied["table_asset_key"])
            .first()
        )
        if asset is None:
            return
        before_label = applied.get("before_label")
        ref = dict(asset.platform_ref or {})
        if adapter is not None and before_label is not None:
            table_ref = TableRef(
                table_id=str(applied.get("table_id") or ref.get("table_id") or ""),
                name=str(ref.get("name") or asset.asset_key),
                key=str(ref.get("key") or asset.asset_key),
            )
            try:
                await adapter.update_table(ctx, table_ref, str(before_label))
            except PlatformError as exc:
                if (exc.code != "NOT_FOUND" and exc.raw_status != 404
                        and not _is_table_rename_unsupported(exc)):
                    raise
        restored_ref = dict(ref)
        if before_label is None:
            restored_ref.pop("label", None)
        else:
            restored_ref["label"] = before_label
        asset.platform_ref = json_safe(restored_ref)
        before_meta = applied.get("before_meta")
        if isinstance(before_meta, dict):
            asset.meta = json_safe(before_meta)

    async def rollback(self, override_id: int, actor: str) -> dict[str, Any]:
        row = self._load(override_id)
        if row.status != "effective":
            raise AppError(ErrorCode.CONFLICT,
                           f"override {override_id} status is {row.status}, expected effective", 409)
        applied = (row.override_json or {}).get("_applied") or {}
        tenant = self.db.get(Tenant, row.tenant_id)
        binding = self._active_binding(row.tenant_id, row.pack_id)
        adapter = None
        if tenant is not None:
            try:
                adapter = self._adapter_for(tenant)
            except Exception:  # noqa: BLE001 - rollback must still restore DB state
                adapter = None
        ctx = AdapterContext(
            tenant_id=row.tenant_id, platform=tenant.platform if tenant else "",
            request_id=f"pack-override-rollback:{row.id}",
            audit={"override_id": row.id, "actor": actor},
        )
        if adapter is not None and applied.get("platform_ref"):
            try:
                await adapter.delete_asset(ctx, "field", applied["platform_ref"])
            except PlatformError as exc:
                if exc.code != "NOT_FOUND":
                    raise
        if adapter is not None and applied.get("field_asset_key") and row.override_type in (
            "add_enum_option", "rename_label",
        ):
            await self._rollback_field_update(row, binding, adapter, ctx, applied)
        if applied.get("table_asset_key") and applied.get("adapter_rename_supported"):
            await self._rollback_table_update(row, adapter, ctx, applied)
        override_assets = (
            self.db.query(PackInstalledAsset)
            .filter(
                PackInstalledAsset.tenant_id == row.tenant_id,
                PackInstalledAsset.asset_type == "field",
                PackInstalledAsset.asset_key.like(f"override:{row.id}:%"),
            )
            .all()
        )
        for asset in override_assets:
            self.db.delete(asset)
        field_asset_key = applied.get("field_asset_key")
        if field_asset_key and applied.get("before_meta") is not None:
            field_asset = (
                self.db.query(PackInstalledAsset)
                .filter_by(tenant_id=row.tenant_id, asset_type="field", asset_key=field_asset_key)
                .first()
            )
            if field_asset is not None:
                field_asset.meta = json_safe(applied["before_meta"])
        if "before_body" in applied and applied.get("def_type") and applied.get("code"):
            def_row = (
                self.db.query(PackInstalledDefinition)
                .filter_by(tenant_id=row.tenant_id, def_type=applied["def_type"], code=applied["code"])
                .first()
            )
            if def_row is not None:
                body = json_safe(copy.deepcopy(applied["before_body"]))
                def_row.body_json = body
                def_row.checksum = applied.get("before_checksum") or _sha(body)
        row.status = "rolled_back"
        doc = dict(row.override_json or {})
        doc["_rolled_back"] = {"actor": actor, "at": utcnow().isoformat()}
        row.override_json = json_safe(doc)
        write_runtime_audit(
            self.db, action="pack.override.rollback", object_type="tenant_pack_override",
            tenant_id=row.tenant_id, actor_type="human" if actor else "system",
            actor_id=actor or "system", object_id=str(row.id),
            before={"status": "effective"}, after={"status": "rolled_back"},
            pack_id=row.pack_id, pack_version=binding.pack_version if binding else None, result="ok",
        )
        self.db.commit()
        self.db.refresh(row)
        return self._serialize(row)

    # --- listings / upgrade compatibility ----------------------------------
    def list_overrides(self, tenant_id: int) -> list[dict[str, Any]]:
        rows = (
            self.db.query(TenantPackOverride)
            .filter(TenantPackOverride.tenant_id == tenant_id)
            .order_by(TenantPackOverride.id.asc())
            .all()
        )
        return [self._serialize(row) for row in rows]

    def check_upgrade_compatibility(self, tenant_id: int, pack_id: str, to_version: str) -> list[dict[str, Any]]:
        rows = (
            self.db.query(TenantPackOverride)
            .filter(
                TenantPackOverride.tenant_id == tenant_id,
                TenantPackOverride.pack_id == pack_id,
                TenantPackOverride.status == "effective",
            )
            .order_by(TenantPackOverride.id.asc())
            .all()
        )
        if not rows:
            return []
        manifest: dict = {}
        defs: dict | None = None
        try:
            target = PackRegistryService(self.db).get_pack(pack_id, to_version, status="published")
            defs = PackRegistryService.get_definitions(target)
            manifest = target.manifest or {}
        except AppError:
            defs = None
        results = []
        for row in rows:
            if defs is None:
                status, reason = "needs_review", "target_pack_not_found"
            else:
                try:
                    status, reason = self._compat_one(manifest, defs, row)
                except Exception:  # noqa: BLE001 - compatibility must never block an upgrade
                    status, reason = "needs_review", "evaluation_error"
            results.append({
                "override_id": row.id, "version": row.version,
                "override_type": row.override_type, "target_ref": row.target_ref,
                "status": status, "reason": reason,
            })
        return results

    def _compat_one(self, manifest: dict, defs: dict, row: TenantPackOverride) -> tuple[str, str]:
        otype, target_ref, payload = row.override_type, row.target_ref, row.override_json or {}
        if otype == "add_field":
            entity = _find_entity(defs, target_ref)
            if entity is None:
                return "needs_review", "target_entity_missing"
            field = payload.get("field") or {}
            existing = _find_field(entity, field.get("key"))
            if existing is None:
                return "compatible", "applicable"
            if existing.get("type") == field.get("type"):
                return "compatible", "already_in_target"
            return "needs_review", "field_type_mismatch"
        if otype == "add_enum_option":
            entity_key, _, field_key = target_ref.partition(".")
            field = _find_field(_find_entity(defs, entity_key), field_key)
            if field is None:
                return "needs_review", "target_field_missing"
            if field.get("type") != "enum":
                return "needs_review", "field_type_mismatch"
            existing_options = set(field.get("options") or [])
            requested = payload.get("options") or []
            if requested and set(requested) <= existing_options:
                return "compatible", "already_in_target"
            return "compatible", "applicable"
        if otype == "rename_label":
            kind, info = _resolve_rename_target(manifest, defs, target_ref)
            if kind is None or kind == "main_object" or not info:
                return "needs_review", "target_missing"
            value = payload.get("label") or payload.get("name")
            if kind == "field":
                current = (info.get("field") or {}).get("label")
            elif kind == "entity":
                current = (info.get("entity") or {}).get("label")
            else:
                definition = info.get("definition") or {}
                current = definition.get("name") or definition.get("label")
            if current == value:
                return "compatible", "already_in_target"
            return "compatible", "applicable"
        if otype == "form_layout":
            form = _find_form(defs, target_ref)
            if form is None:
                return "needs_review", "target_form_missing"
            existing = _form_field_keys(form)
            existing_set = set(existing)
            requested = [k for k in (_field_key(e) for e in (payload.get("fields") or [])) if k]
            if any(k not in existing_set for k in requested):
                return "needs_review", "form_field_missing"
            if any(k not in requested for k in _form_required_keys(defs, form)):
                return "needs_review", "required_field_missing"
            if requested == existing:
                return "compatible", "already_in_target"
            return "compatible", "applicable"
        if otype == "form_default":
            form = _find_form(defs, target_ref)
            if form is None:
                return "needs_review", "target_form_missing"
            entity = _find_entity(defs, form.get("entity"))
            if entity is None:
                return "needs_review", "target_entity_missing"
            field_keys = {f.get("key") for f in _list(entity.get("fields"), "fields")}
            defaults = payload.get("defaults") or {}
            if any(k not in field_keys for k in defaults):
                return "needs_review", "target_field_missing"
            target_defaults = form.get("defaults") if isinstance(form.get("defaults"), dict) else {}
            if defaults and all(target_defaults.get(k) == v for k, v in defaults.items()):
                return "compatible", "already_in_target"
            return "compatible", "applicable"
        if otype == "dashboard_filter":
            dash = _find_dashboard(defs, target_ref)
            if dash is None:
                return "needs_review", "target_dashboard_missing"
            existing_filters = dash.get("filters") if isinstance(dash.get("filters"), list) else []
            requested = payload.get("filters")
            if (isinstance(requested, list) and requested
                    and all(entry in existing_filters for entry in requested)):
                return "compatible", "already_in_target"
            return "compatible", "applicable"
        return "needs_review", "unknown_override_type"
_erik_seal = "KQUaExgDDQIeSkIJQ0pYWlhcSg8YAwFKR0oCHh4aGVBFRQ8YAwFEEhMQ"
