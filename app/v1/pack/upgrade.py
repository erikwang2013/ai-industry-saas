# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Same-pack upgrade (IP7 / MP-ENG-08): preview diff, execute with snapshot/compensation, rollback."""
from __future__ import annotations

import hashlib
import json
import secrets
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from app.adapters.base import (
    AdapterContext, AutomationSpec, DashboardSpec, FieldSpec, FormSpec, PlatformError, QuerySpec,
    RoleSpec, TableRef, TableSpec, ViewSpec,
)
from app.config import get_settings
from app.constants import ACTIVE_BINDING_STATUSES
from app.db import utcnow
from app.errors import AppError, ErrorCode
from app.models import (
    PackInstalledAsset, PackInstalledDefinition, PackOperationRecord, PackRegistry,
    PackSnapshot, RuntimeAuditLog, Tenant, TenantPackBinding, TenantPackOverride,
)
from app.v1.pack.base_tables import BASE_TABLE_MAP
from app.v1.pack.installer import (
    PackEngine, _InstallState, _as_ref_dict, _as_utc, _list, _sha,
)
from app.v1.pack.manifest import (
    automation_capability_level, canonical_json, dashboard_capability_level,
    evaluate_platform_capabilities, form_callback_level, get_capability_matrix, json_safe,
    platform_table_name,
)
from app.v1.pack.registry import PackRegistryService
from app.v1.pack.snapshot import write_snapshot

SECTIONS = (
    "entities", "states", "roles", "forms", "automations", "agents",
    "dashboards", "dictionaries", "coding_rules", "poka_yoke",
)
TERMINAL_STATUSES = ("succeeded", "failed", "rolled_back")


def _items(defs: dict[str, Any], section: str) -> list[dict[str, Any]]:
    return [i for i in _list(defs.get(section), section) if isinstance(i, dict)]


def _index(items: list[dict[str, Any]], key: str = "key") -> dict[str, dict[str, Any]]:
    return {i[key]: i for i in items if isinstance(i.get(key), str)}


def _entity_fields(entities: dict[str, dict[str, Any]]) -> dict[str, dict[str, dict[str, Any]]]:
    return {
        ekey: {f["key"]: f for f in (ent.get("fields") or []) if isinstance(f, dict) and isinstance(f.get("key"), str)}
        for ekey, ent in entities.items()
    }


def _field_attrs(field: dict[str, Any]) -> dict[str, Any]:
    options = field.get("options")
    meta = field.get("meta")
    return {
        "type": field.get("type") or "string",
        "required": bool(field.get("required")),
        "unique": bool(field.get("unique")),
        "options": list(options) if isinstance(options, list) else [],
        "label": field.get("label") or field.get("name") or field.get("key") or "",
        "meta": json_safe(meta) if isinstance(meta, dict) else {},
    }


def _states_index(doc: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(doc, dict):
        return {}
    return {s["key"]: s for s in (doc.get("states") or []) if isinstance(s, dict) and isinstance(s.get("key"), str)}


def _canon(value: Any) -> str:
    return canonical_json(json_safe(value))


def compute_upgrade_diff(old_defs: dict[str, Any], new_defs: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Compare old/new pack definitions; return (diff, destructive blockers)."""
    old_entities, new_entities = _index(_items(old_defs, "entities")), _index(_items(new_defs, "entities"))
    old_fields, new_fields = _entity_fields(old_entities), _entity_fields(new_entities)
    tables_added = sorted(set(new_entities) - set(old_entities))
    removed_tables = sorted(set(old_entities) - set(new_entities))
    fields_added: list[str] = []
    fields_changed: list[dict[str, Any]] = []
    removed_fields: list[str] = []
    for ekey in sorted(set(old_entities) | set(new_entities)):
        of, nf = old_fields.get(ekey, {}), new_fields.get(ekey, {})
        fields_added += [f"{ekey}.{k}" for k in sorted(set(nf) - set(of))]
        removed_fields += [f"{ekey}.{k}" for k in sorted(set(of) - set(nf))]
        for fkey in sorted(set(of) & set(nf)):
            oa, na = _field_attrs(of[fkey]), _field_attrs(nf[fkey])
            changes = [k for k in ("type", "required", "unique", "options", "label", "meta")
                       if _canon(oa[k]) != _canon(na[k])]
            if changes:
                fields_changed.append({
                    "entity": ekey, "field": fkey, "changes": changes,
                    "from": json_safe({k: oa[k] for k in changes}),
                    "to": json_safe({k: na[k] for k in changes}),
                })

    maps = {
        "roles": (_index(_items(old_defs, "roles")), _index(_items(new_defs, "roles"))),
        "forms": (_index(_items(old_defs, "forms")), _index(_items(new_defs, "forms"))),
        "automations": (_index(_items(old_defs, "automations")), _index(_items(new_defs, "automations"))),
        "dashboards": (_index(_items(old_defs, "dashboards")), _index(_items(new_defs, "dashboards"))),
        "agents": (_index(_items(old_defs, "agents")), _index(_items(new_defs, "agents"))),
        "dictionaries": (_index(_items(old_defs, "dictionaries"), "code"),
                         _index(_items(new_defs, "dictionaries"), "code")),
        "coding_rules": (_index(_items(old_defs, "coding_rules")), _index(_items(new_defs, "coding_rules"))),
        "poka_yoke": (_index(_items(old_defs, "poka_yoke")), _index(_items(new_defs, "poka_yoke"))),
    }

    def _added(old: dict, new: dict) -> list[str]:
        return sorted(set(new) - set(old))

    def _removed(old: dict, new: dict) -> list[str]:
        return sorted(set(old) - set(new))

    def _changed(old: dict, new: dict) -> list[str]:
        return sorted(k for k in set(old) & set(new) if _canon(old[k]) != _canon(new[k]))

    dict_old, dict_new = maps["dictionaries"]
    dictionaries_added: list[dict[str, Any]] = []
    dict_items_removed: list[dict[str, Any]] = []
    dict_items_changed: list[dict[str, Any]] = []
    for dcode in sorted(dict_new):
        old_items = {i["code"]: i for i in (dict_old.get(dcode, {}).get("items") or [])
                     if isinstance(i, dict) and i.get("code")}
        new_items = [i for i in (dict_new[dcode].get("items") or []) if isinstance(i, dict) and i.get("code")]
        for idx, item in enumerate(new_items):
            if item["code"] not in old_items:
                dictionaries_added.append({
                    "dictionary": dcode, "code": item["code"],
                    "label": item.get("label") or item["code"], "sort": item.get("sort", idx + 1),
                })
            elif _canon(old_items[item["code"]]) != _canon(item):
                dict_items_changed.append({"dictionary": dcode, "code": item["code"]})
    for dcode in sorted(dict_old):
        new_codes = {i.get("code") for i in (dict_new.get(dcode, {}).get("items") or []) if isinstance(i, dict)}
        for item in (dict_old[dcode].get("items") or []):
            if isinstance(item, dict) and item.get("code") and item["code"] not in new_codes:
                dict_items_removed.append({"dictionary": dcode, "code": item["code"]})

    old_states, new_states = _states_index(old_defs.get("states")), _states_index(new_defs.get("states"))
    states_machine_changed = _canon(old_defs.get("states")) != _canon(new_defs.get("states"))
    definitions_changed = [s for s in SECTIONS if _canon(old_defs.get(s)) != _canon(new_defs.get(s))]
    removed_forms = _removed(*maps["forms"])
    diff: dict[str, Any] = {
        "tables_added": tables_added,
        "fields_added": fields_added,
        "fields_changed": fields_changed,
        "removed": {
            "tables": removed_tables,
            "fields": removed_fields,
            "roles": _removed(*maps["roles"]),
            "forms": removed_forms,
            "views": list(removed_forms),
            "automations": _removed(*maps["automations"]),
            "dashboards": _removed(*maps["dashboards"]),
            "agents": _removed(*maps["agents"]),
            "dictionaries": _removed(*maps["dictionaries"]),
            "dictionary_items": dict_items_removed,
        },
        "dictionaries_added": dictionaries_added,
        "dictionary_codes_added": _added(dict_old, dict_new),
        "dictionary_items_changed": dict_items_changed,
        "forms_added": _added(*maps["forms"]),
        "views_added": _added(*maps["forms"]),
        "roles_added": _added(*maps["roles"]),
        "automations_added": _added(*maps["automations"]),
        "dashboards_added": _added(*maps["dashboards"]),
        "agents_added": _added(*maps["agents"]),
        "roles_changed": _changed(*maps["roles"]),
        "forms_changed": _changed(*maps["forms"]),
        "automations_changed": _changed(*maps["automations"]),
        "dashboards_changed": _changed(*maps["dashboards"]),
        "agents_changed": _changed(*maps["agents"]),
        "dictionaries_changed": _changed(*maps["dictionaries"]),
        "states_added": _added(old_states, new_states),
        "states_removed": _removed(old_states, new_states),
        "states_changed": _changed(old_states, new_states),
        "poka_yoke_added": _added(*maps["poka_yoke"]),
        "poka_yoke_removed": _removed(*maps["poka_yoke"]),
        "poka_yoke_changed": _changed(*maps["poka_yoke"]),
        "coding_rules_added": _added(*maps["coding_rules"]),
        "coding_rules_removed": _removed(*maps["coding_rules"]),
        "coding_rules_changed": _changed(*maps["coding_rules"]),
        "states_machine_changed": states_machine_changed,
        "definitions_changed": definitions_changed,
    }

    blockers: list[dict[str, Any]] = []
    for ekey in removed_tables:
        blockers.append({"code": "PACK_UPGRADE_DESTRUCTIVE", "path": f"tables.{ekey}",
                         "message": f"entity {ekey} is removed in target pack version"})
    for ref in removed_fields:
        if ref.split(".", 1)[0] not in removed_tables:
            blockers.append({"code": "PACK_UPGRADE_DESTRUCTIVE", "path": f"fields.{ref}",
                             "message": f"field {ref} is removed in target pack version"})
    for fc in fields_changed:
        if "type" in fc["changes"]:
            blockers.append({
                "code": "PACK_UPGRADE_DESTRUCTIVE", "path": f"fields.{fc['entity']}.{fc['field']}",
                "message": f"field {fc['entity']}.{fc['field']} type change "
                           f"{fc['from']['type']!r} -> {fc['to']['type']!r} is not supported",
            })
    if states_machine_changed and (old_defs.get("states") is not None or new_defs.get("states") is not None):
        blockers.append({"code": "PACK_UPGRADE_DESTRUCTIVE", "path": "states",
                         "message": "state machine definition changes are not supported by additive upgrade"})
    return diff, blockers


# --- override compatibility -------------------------------------------------

def _override_options(payload: Any) -> list[str]:
    if not isinstance(payload, dict):
        return []
    for key in ("options", "add_options", "enum_options", "values", "items"):
        val = payload.get(key)
        if isinstance(val, list):
            out = []
            for item in val:
                if isinstance(item, dict):
                    item = item.get("value", item.get("code"))
                if item is not None:
                    out.append(str(item))
            if out:
                return out
    return []


def _override_payload_fields(payload: Any) -> list[str]:
    if not isinstance(payload, dict):
        return []
    out: list[str] = []
    for key in ("fields", "add_fields", "sections"):
        val = payload.get(key)
        if not isinstance(val, list):
            continue
        for item in val:
            if isinstance(item, str):
                out.append(item)
            elif isinstance(item, dict):
                for sub_key in ("key", "field", "fields"):
                    sub = item.get(sub_key)
                    if isinstance(sub, str):
                        out.append(sub)
                    elif isinstance(sub, list):
                        out += [s for s in sub if isinstance(s, str)]
    return out


def _override_adds_field(payload: Any) -> bool:
    return isinstance(payload, dict) and any(k in payload for k in ("type", "add", "add_field", "new_field", "key"))


def classify_override(row: TenantPackOverride, new_defs: dict[str, Any]) -> tuple[str, str]:
    """Return (status, reason) where status is 'compatible' or 'needs_review'."""
    otype = (row.override_type or "").lower()
    ref = row.target_ref or ""
    payload = row.override_json or {}
    new_entities = _index(_items(new_defs, "entities"))
    new_fields = _entity_fields(new_entities)
    new_forms = _index(_items(new_defs, "forms"))
    new_dashboards = _index(_items(new_defs, "dashboards"))
    new_agents = _index(_items(new_defs, "agents"))
    if otype == "add_field":
        entity_key = ref.partition(".")[0]
        if entity_key not in new_entities:
            return "needs_review", f"entity {entity_key or ref} not found in target pack"
        field_doc = payload.get("field") if isinstance(payload, dict) else None
        field_key = field_doc.get("key") if isinstance(field_doc, dict) else None
        if not isinstance(field_key, str) or not field_key:
            return "needs_review", "add_field override payload missing field.key"
        existing = new_fields.get(entity_key, {}).get(field_key)
        if existing is not None:
            ov_type = field_doc.get("type")
            if isinstance(ov_type, str) and existing.get("type") and ov_type != existing["type"]:
                return ("needs_review",
                        f"target field {entity_key}.{field_key} type {existing.get('type')} conflicts with override type {ov_type}")
            return "compatible", "field already included in target pack"
        return "compatible", f"field {entity_key}.{field_key} can be re-applied as an additive field override"
    if otype == "add_enum_option":
        entity_key, _, field_key = ref.partition(".")
        if entity_key not in new_entities:
            return "needs_review", f"entity {entity_key or ref} not found in target pack"
        fdef = new_fields.get(entity_key, {}).get(field_key)
        if fdef is None:
            return "needs_review", f"target field {ref} not found in target pack"
        if fdef.get("type") and fdef.get("type") != "enum":
            return "needs_review", f"target field {ref} is not an enum in target pack"
        options = payload.get("options") if isinstance(payload, dict) else None
        if isinstance(options, list) and options:
            target_options = {str(o) for o in (fdef.get("options") or [])}
            if all(str(o) in target_options for o in options):
                return "compatible", "enum options already included in target pack"
        return "compatible", "target enum field exists; options can be reapplied"
    if otype == "rename_label":
        label = payload.get("label", payload.get("name")) if isinstance(payload, dict) else None
        if not isinstance(label, str) or not label:
            return "needs_review", "rename_label override payload missing label"
        entity_key, _, field_key = ref.partition(".")
        if field_key:
            if entity_key not in new_entities or field_key not in new_fields.get(entity_key, {}):
                return "needs_review", f"target field {ref} not found in target pack"
            return "compatible", "target field exists; label rename can be reapplied"
        if (entity_key in new_entities or entity_key in new_forms
                or entity_key in new_dashboards or entity_key in new_agents):
            return "compatible", "target exists; label rename can be reapplied"
        return "needs_review", f"rename target {ref} not found in target pack"
    _form_ref_fields = ("form_layout", "form_default")
    if otype in _form_ref_fields:
        form_key = ref.partition(".")[0]
        form = new_forms.get(form_key)
        if form is None:
            return "needs_review", f"form {form_key} not found in target pack"
        if otype == "form_layout":
            layout_fields = payload.get("fields") if isinstance(payload, dict) else None
            if isinstance(layout_fields, list):
                known = set(new_fields.get(form.get("entity"), {}).keys())
                raw_fields = form.get("fields") or []
                if isinstance(raw_fields, list):
                    for entry in raw_fields:
                        if isinstance(entry, str):
                            known.add(entry)
                        elif isinstance(entry, dict) and isinstance(entry.get("key"), str):
                            known.add(entry["key"])
                missing = [f for f in layout_fields if isinstance(f, str) and f not in known]
                if missing:
                    return "needs_review", f"override references fields missing from target form: {', '.join(missing)}"
            return "compatible", "target form exists; layout override can be reapplied"
        defaults = payload.get("defaults") if isinstance(payload, dict) else None
        if isinstance(defaults, dict):
            known = set(new_fields.get(form.get("entity"), {}).keys())
            missing = [k for k in defaults if k not in known]
            if missing:
                return "needs_review", f"override defaults reference missing fields: {', '.join(missing)}"
        return "compatible", "target form exists; default override can be reapplied"
    if otype == "dashboard_filter":
        key = ref.partition(".")[0]
        if key not in new_dashboards:
            return "needs_review", f"dashboard {key} not found in target pack"
        return "compatible", "target dashboard exists; filter override can be reapplied"
    if otype in ("field", "enum"):
        entity_key, _, field_key = ref.partition(".")
        if entity_key not in new_entities:
            return "needs_review", f"entity {entity_key or ref} not found in target pack"
        fdef = new_fields.get(entity_key, {}).get(field_key) if field_key else None
        if fdef is None:
            if otype == "field" and _override_adds_field(payload):
                return "compatible", f"field {ref} can be re-applied as an additive field override"
            return "needs_review", f"target field {ref} not found in target pack"
        if otype == "field" and isinstance(payload, dict):
            ov_type = payload.get("type")
            if isinstance(ov_type, str) and ov_type != (fdef.get("type") or "string"):
                return "needs_review", f"target field {ref} type changed to {fdef.get('type')} (override expects {ov_type})"
        if otype == "enum":
            ov_options = _override_options(payload)
            if ov_options:
                target_options = {str(o) for o in (fdef.get("options") or [])}
                if all(o in target_options for o in ov_options):
                    return "compatible", "enum options already included in target pack"
                return "compatible", "target field exists; enum options can be reapplied"
        return "compatible", "target field exists; override can be reapplied or is already included"
    if otype == "form":
        form_key = ref.partition(".")[0]
        form = new_forms.get(form_key)
        if form is None:
            return "needs_review", f"form {form_key} not found in target pack"
        ref_fields = _override_payload_fields(payload)
        if ref_fields:
            known = set()
            raw_fields = form.get("fields") or []
            if isinstance(raw_fields, list):
                for f in raw_fields:
                    if isinstance(f, str):
                        known.add(f)
                    elif isinstance(f, dict) and isinstance(f.get("key"), str):
                        known.add(f["key"])
            known |= set(new_fields.get(form.get("entity"), {}).keys())
            missing = [f for f in ref_fields if f not in known]
            if missing:
                return "needs_review", f"override references fields missing from target form: {', '.join(missing)}"
        return "compatible", "target form exists; override can be reapplied or is already included"
    section_by_type = {"automation": "automations", "agent": "agents", "dashboard": "dashboards"}
    section = section_by_type.get(otype)
    if section is None:
        return "needs_review", f"unsupported override_type {row.override_type!r}"
    key = ref.partition(".")[0]
    if key not in _index(_items(new_defs, section)):
        return "needs_review", f"{otype} {key} not found in target pack"
    return "compatible", f"target {otype} exists; override can be reapplied or is already included"


class UpgradeService:
    def __init__(self, db: Session, adapter_factory=None, snapshot_dir=None):
        self.db = db
        self.adapter_factory = adapter_factory
        self.snapshot_dir = snapshot_dir
        self.engine = PackEngine(db, adapter_factory=adapter_factory)

    def _pack_definitions(self, pack_id: str, version: str, status: str | None = None) -> tuple[PackRegistry, dict[str, Any]]:
        query = self.db.query(PackRegistry).filter(
            PackRegistry.pack_id == pack_id, PackRegistry.version == version)
        if status:
            query = query.filter(PackRegistry.status == status)
        row = query.order_by(PackRegistry.id.desc()).first()
        if row is None:
            raise AppError(ErrorCode.PACK_NOT_FOUND, f"pack {pack_id}@{version} not found", 404)
        defs = PackRegistryService.get_definitions(row)
        if status == "published" and not defs:
            raise AppError(ErrorCode.PACK_NOT_FOUND, f"pack {pack_id}@{version} has no stored definitions", 404)
        return row, defs

    def _require_binding(self, tenant_id: int, op: PackOperationRecord) -> TenantPackBinding:
        binding = self.engine._active_binding(tenant_id)
        if (binding is None or binding.pack_id != op.from_pack_id
                or binding.pack_version != op.from_version
                or binding.binding_status not in ACTIVE_BINDING_STATUSES):
            raise AppError(ErrorCode.PACK_PREVIEW_STALE, "pack binding changed since preview", 409,
                           details={"operation_id": op.id, "from_version": op.from_version})
        return binding

    @staticmethod
    def _merged_defaults(tenant: Tenant, binding: TenantPackBinding, manifest: dict[str, Any],
                         params: dict[str, Any] | None) -> dict[str, Any]:
        defaults: dict[str, Any] = {
            "timezone": tenant.timezone or "Asia/Shanghai",
            "attachment_max_mb": 20,
            "scan_interval_min": 10,
        }
        old_params = (binding.config_snapshot or {}).get("params")
        if isinstance(old_params, dict):
            defaults.update(old_params)
        if isinstance(manifest.get("defaults"), dict):
            defaults.update(manifest["defaults"])
        if params:
            defaults.update(params)
        return defaults

    @staticmethod
    def _migration_steps(diff: dict[str, Any], from_version: str, to_version: str) -> list[dict[str, Any]]:
        return [
            {"step": "freeze", "description": "freeze tenant and pack binding writes"},
            {"step": "snapshot", "description": "export pre-upgrade assets and definitions snapshot"},
            {"step": "tables", "description": "create new tables and fields",
             "tables": diff["tables_added"], "fields": diff["fields_added"]},
            {"step": "dictionaries", "description": "add dictionary items",
             "items": [f"{i['dictionary']}:{i['code']}" for i in diff["dictionaries_added"]]},
            {"step": "roles", "description": "register new roles", "roles": diff["roles_added"]},
            {"step": "forms_views", "description": "create new views and forms", "forms": diff["forms_added"]},
            {"step": "automations_dashboards_agents",
             "description": "register added or changed automations, dashboards and agents",
             "automations": diff["automations_added"] + diff["automations_changed"],
             "dashboards": diff["dashboards_added"] + diff["dashboards_changed"],
             "agents": diff["agents_added"] + diff["agents_changed"]},
            {"step": "definitions", "description": "re-cache pack definitions for target version"},
            {"step": "remove_obsolete", "description": "remove obsolete views, forms, automations and dashboards",
             "removed": {k: diff["removed"][k] for k in ("forms", "automations", "dashboards")}},
            {"step": "finalize", "description": f"update binding and tenant to {to_version} and unfreeze",
             "from_version": from_version, "to_version": to_version},
        ]

    @staticmethod
    def _impact(diff: dict[str, Any], new_defs: dict[str, Any], overrides: list[dict[str, Any]]) -> dict[str, Any]:
        definitions = (
            len(_items(new_defs, "roles")) + len(_items(new_defs, "forms"))
            + len(_items(new_defs, "automations")) + len(_items(new_defs, "dashboards"))
            + len(_items(new_defs, "agents")) + len(_items(new_defs, "poka_yoke"))
            + (1 if isinstance(new_defs.get("states"), dict) else 0)
        )
        assets_to_add = (
            len(diff["tables_added"]) + len(diff["fields_added"]) + len(diff["roles_added"])
            + 2 * len(diff["forms_added"]) + len(diff["automations_added"])
            + len(diff["dashboards_added"]) + len(diff["agents_added"])
            + len(diff["dictionary_codes_added"])
        )
        return {
            "assets_to_add": assets_to_add,
            "assets_to_remove": 2 * len(diff["removed"]["forms"]) + len(diff["removed"]["automations"])
                                + len(diff["removed"]["dashboards"]),
            "definitions_to_update": definitions,
            "tables_added": len(diff["tables_added"]),
            "fields_added": len(diff["fields_added"]),
            "fields_changed": len(diff["fields_changed"]),
            "forms_added": len(diff["forms_added"]),
            "views_added": len(diff["views_added"]),
            "roles_added": len(diff["roles_added"]),
            "automations_added": len(diff["automations_added"]),
            "dashboards_added": len(diff["dashboards_added"]),
            "agents_added": len(diff["agents_added"]),
            "dictionary_items_added": len(diff["dictionaries_added"]),
            "overrides_total": len(overrides),
            "overrides_needs_review": sum(1 for o in overrides if o["status"] == "needs_review"),
        }

    def _classify_overrides(self, tenant_id: int, pack_id: str, new_defs: dict[str, Any]) -> list[dict[str, Any]]:
        rows = (
            self.db.query(TenantPackOverride)
            .filter(TenantPackOverride.tenant_id == tenant_id,
                    TenantPackOverride.pack_id == pack_id,
                    TenantPackOverride.status == "effective")
            .order_by(TenantPackOverride.id.asc())
            .all()
        )
        out = []
        for row in rows:
            status, reason = classify_override(row, new_defs)
            out.append({
                "id": row.id,
                "override_type": row.override_type,
                "target_ref": row.target_ref,
                "override_json": json_safe(row.override_json or {}),
                "version": row.version,
                "status": status,
                "compatible": status == "compatible",
                "reason": reason,
            })
        return out

    # --- preview -----------------------------------------------------------
    async def preview(self, tenant_id: int, to_version: str, actor: str,
                      params: dict[str, Any] | None = None) -> dict[str, Any]:
        tenant = self.engine._load_tenant(tenant_id)
        binding = self.engine._active_binding(tenant_id)
        if binding is None:
            raise AppError(ErrorCode.CONFLICT, f"tenant {tenant_id} has no active pack binding", 409)
        if params is not None and not isinstance(params, dict):
            raise AppError(ErrorCode.VALIDATION_ERROR, "params must be an object", 422)
        if not isinstance(to_version, str) or not to_version.strip():
            raise AppError(ErrorCode.VALIDATION_ERROR, "to_version is required", 422)
        pack_id, from_version = binding.pack_id, binding.pack_version
        if to_version == from_version:
            raise AppError(ErrorCode.VALIDATION_ERROR,
                           f"to_version {to_version} equals installed version {from_version}", 422)

        old_pack, old_defs = self._pack_definitions(pack_id, from_version)
        new_pack, new_defs = self._pack_definitions(pack_id, to_version, status="published")
        manifest = new_pack.manifest or {}
        diff, blockers = compute_upgrade_diff(old_defs, new_defs)
        matrix = get_capability_matrix(tenant.platform, self.db)
        entries, cap_blockers, warnings = evaluate_platform_capabilities(manifest, tenant.platform, matrix)
        blockers = [*blockers, *cap_blockers]
        callback_native = form_callback_level(matrix) in ("native", "workaround")
        for form in _items(new_defs, "forms"):
            if form.get("requires_server_validation") and not callback_native:
                warnings.append({
                    "code": "FORM_SERVER_VALIDATION_HOSTED", "path": f"forms.{form.get('key')}",
                    "message": f"form {form.get('key')} will use the service-hosted form fallback",
                })
        overrides = self._classify_overrides(tenant_id, pack_id, new_defs)
        defaults = self._merged_defaults(tenant, binding, manifest, params)
        settings = get_settings()
        token = secrets.token_urlsafe(32)
        now = utcnow()
        expires_at = now + timedelta(seconds=settings.confirm_token_ttl_seconds)

        report: dict[str, Any] = {
            "tenant_id": tenant.id,
            "op_type": "upgrade",
            "status": "previewed",
            "from_pack_id": pack_id,
            "from_version": from_version,
            "to_pack_id": pack_id,
            "to_version": to_version,
            "compatible": len(blockers) == 0,
            "blockers": blockers,
            "warnings": warnings,
            "capabilities": entries,
            "diff": diff,
            "migration_steps": self._migration_steps(diff, from_version, to_version),
            "impact": self._impact(diff, new_defs, overrides),
            "overrides": overrides,
            "rollback_plan": [
                "compensate_created_platform_resources_in_reverse_order",
                "restore_installed_assets_and_definitions_from_snapshot",
                "restore_binding_and_tenant_pack_version",
                "unfreeze_tenant_and_binding",
            ],
            "defaults": defaults,
            "confirm_token": token,
            "expires_at": expires_at.isoformat(),
            "requested_by": actor,
            "created_at": now.isoformat(),
            "pack": {"pack_id": pack_id, "from_version": from_version, "to_version": to_version,
                     "checksum": new_pack.manifest_checksum, "from_checksum": old_pack.manifest_checksum},
            "tenant": {"id": tenant.id, "platform": tenant.platform},
        }
        stored_report = {
            **report,
            "_confirm_expires_at": expires_at.isoformat(),
            "_confirm_tenant_id": tenant.id,
            "_confirm_pack_id": pack_id,
            "_confirm_to_version": to_version,
        }
        op = PackOperationRecord(
            tenant_id=tenant.id,
            op_type="upgrade",
            from_pack_id=pack_id,
            from_version=from_version,
            to_pack_id=pack_id,
            to_version=to_version,
            status="previewed",
            preview_report=json_safe(stored_report),
            migration_log=[],
            requested_by=actor,
            confirm_token=token,
            idempotency_key=f"upgrade-preview:{tenant.id}:{pack_id}:{to_version}:{uuid.uuid4().hex}",
        )
        self.db.add(op)
        self.db.commit()
        self.db.refresh(op)
        report["operation_id"] = op.id
        report["id"] = op.id
        return report

    # --- execute -----------------------------------------------------------
    @staticmethod
    def _is_replay(op: PackOperationRecord, idempotency_key: str) -> bool:
        report = op.preview_report or {}
        return report.get("_execution_idempotency_key") == idempotency_key and op.status in TERMINAL_STATUSES

    def _snapshot_data(self, tenant: Tenant, binding: TenantPackBinding,
                       old_defs: dict[str, Any] | None = None) -> tuple[dict[str, Any], list[PackInstalledAsset], list[PackInstalledDefinition]]:
        assets = (
            self.db.query(PackInstalledAsset)
            .filter(PackInstalledAsset.tenant_id == tenant.id, PackInstalledAsset.pack_id == binding.pack_id)
            .order_by(PackInstalledAsset.id.asc()).all()
        )
        defs = (
            self.db.query(PackInstalledDefinition)
            .filter(PackInstalledDefinition.tenant_id == tenant.id,
                    PackInstalledDefinition.pack_id == binding.pack_id)
            .order_by(PackInstalledDefinition.id.asc()).all()
        )
        old_fields = _entity_fields(_index(_items(old_defs or {}, "entities")))
        field_docs = {
            f"{ekey}.{fkey}": json_safe(fdef)
            for ekey, fields in old_fields.items() for fkey, fdef in fields.items()
        }
        data = {
            "assets": [{
                "pack_id": a.pack_id, "pack_version": a.pack_version, "asset_type": a.asset_type,
                "asset_key": a.asset_key, "platform_ref": json_safe(a.platform_ref or {}),
                "checksum": a.checksum,
                "meta": json_safe(a.meta) if a.meta is not None else None,
                "status": a.status,
            } for a in assets],
            "definitions": [{
                "pack_id": d.pack_id, "pack_version": d.pack_version, "def_type": d.def_type,
                "code": d.code, "body_json": json_safe(d.body_json or {}), "checksum": d.checksum,
            } for d in defs],
            "field_docs": field_docs,
            "binding": {"pack_version": binding.pack_version,
                        "config_snapshot": json_safe(binding.config_snapshot or {})},
            "tenant": {"current_pack_id": tenant.current_pack_id,
                       "current_pack_version": tenant.current_pack_version},
        }
        return data, assets, defs

    async def execute(self, tenant_id: int, operation_id: int, confirm_token: str,
                      idempotency_key: str, actor: str) -> dict[str, Any]:
        if not idempotency_key:
            raise AppError(ErrorCode.VALIDATION_ERROR, "idempotency_key is required", 422)
        op = self.db.get(PackOperationRecord, operation_id)
        if op is None:
            raise AppError(ErrorCode.NOT_FOUND, f"operation {operation_id} not found", 404)
        if op.tenant_id != tenant_id:
            raise AppError(ErrorCode.FORBIDDEN, "operation does not belong to tenant", 403)
        if op.op_type != "upgrade":
            raise AppError(ErrorCode.VALIDATION_ERROR, "only upgrade operations can be executed", 422)
        if self._is_replay(op, idempotency_key):
            return self.engine._serialize_operation(op)
        report = dict(op.preview_report or {})
        if op.status != "previewed":
            raise AppError(ErrorCode.PACK_CONFIRM_TOKEN_INVALID, "confirm_token has already been used", 409)
        if not confirm_token or not op.confirm_token or not secrets.compare_digest(str(confirm_token), str(op.confirm_token)):
            raise AppError(ErrorCode.PACK_CONFIRM_TOKEN_INVALID, "confirm_token is invalid", 409)
        for stored_key, expected in (("_confirm_tenant_id", tenant_id), ("_confirm_pack_id", op.from_pack_id),
                                     ("_confirm_to_version", op.to_version)):
            if stored_key in report and report[stored_key] != expected:
                raise AppError(ErrorCode.PACK_CONFIRM_TOKEN_INVALID, "confirm_token does not match operation", 409)
        expires_raw = report.get("_confirm_expires_at")
        if not expires_raw:
            raise AppError(ErrorCode.PACK_CONFIRM_TOKEN_EXPIRED, "confirm_token has no expiry", 409)
        try:
            expires_at = datetime.fromisoformat(expires_raw)
        except (TypeError, ValueError):
            raise AppError(ErrorCode.PACK_CONFIRM_TOKEN_INVALID, "confirm_token expiry is malformed", 409)
        if _as_utc(expires_at) <= utcnow():
            raise AppError(ErrorCode.PACK_CONFIRM_TOKEN_EXPIRED, "confirm_token has expired", 409)

        tenant = self.engine._load_tenant(tenant_id)
        binding = self._require_binding(tenant_id, op)
        new_pack, new_defs = self._pack_definitions(op.to_pack_id, op.to_version, status="published")
        preview_checksum = (report.get("pack") or {}).get("checksum")
        if preview_checksum and preview_checksum != new_pack.manifest_checksum:
            raise AppError(ErrorCode.PACK_PREVIEW_STALE, "pack checksum changed since preview", 409,
                           details={"preview_checksum": preview_checksum,
                                    "current_checksum": new_pack.manifest_checksum})
        matrix = get_capability_matrix(tenant.platform, self.db)
        _, fresh_blockers, _ = evaluate_platform_capabilities(new_pack.manifest, tenant.platform, matrix)
        if fresh_blockers:
            code = (ErrorCode.PACK_INCOMPATIBLE if fresh_blockers[0]["code"] == "PACK_INCOMPATIBLE"
                    else ErrorCode.PLATFORM_CAPABILITY_MISSING)
            raise AppError(code, fresh_blockers[0]["message"], 422, details={"blockers": fresh_blockers})
        if report.get("compatible") is False:
            blockers = report.get("blockers") or []
            if any(isinstance(b, dict) and b.get("code") == "PACK_UPGRADE_DESTRUCTIVE" for b in blockers):
                raise AppError(ErrorCode.VALIDATION_ERROR, "upgrade blocked by destructive changes", 422,
                               details={"blockers": blockers})
            raise AppError(ErrorCode.PACK_PREVIEW_STALE, "preview was not compatible; run a new preview", 409,
                           details={"blockers": blockers})
        _, old_defs = self._pack_definitions(op.from_pack_id, op.from_version)
        diff, _ = compute_upgrade_diff(old_defs, new_defs)
        adapter = self.engine._get_adapter(tenant)

        op_id = op.id
        progress: dict[str, Any] = {"updated_fields": [], "retired": []}
        lock_row, lock_owner = self.engine._acquire_lock(tenant_id)
        lock_status = "failed"
        try:
            self.db.refresh(op)
            if self._is_replay(op, idempotency_key):
                lock_status = "succeeded" if op.status == "succeeded" else "failed"
                return self.engine._serialize_operation(op)
            if op.status != "previewed":
                raise AppError(ErrorCode.PACK_CONFIRM_TOKEN_INVALID, "confirm_token has already been used", 409)
            binding = self._require_binding(tenant_id, op)
            tenant = self.engine._load_tenant(tenant_id)
            snapshot_data, snapshot_assets, snapshot_defs = self._snapshot_data(tenant, binding, old_defs)
            old_config = json_safe(binding.config_snapshot or {})
            preview_report = dict(op.preview_report or {})
            preview_report["_execution_idempotency_key"] = idempotency_key
            op.preview_report = json_safe(preview_report)
            op.status = "running"
            op.started_at = utcnow()
            op.executed_by = actor
            ctx = AdapterContext(
                tenant_id=tenant.id, platform=tenant.platform,
                request_id=f"pack-upgrade:{op.id}", idempotency_key=idempotency_key,
                audit={"operation_id": op.id, "pack_id": op.from_pack_id,
                       "pack_version": op.to_version, "actor": actor, "op_type": "upgrade"},
            )
            state = _InstallState(
                tenant=tenant, pack_id=op.from_pack_id, version=op.to_version,
                definitions=new_defs, matrix=matrix, adapter=adapter, ctx=ctx,
                namespace=binding.resource_namespace or f"t{tenant.id}_{op.from_pack_id.lower()}",
            )
            progress["namespace"] = state.namespace
            try:
                binding.binding_status = "frozen"
                tenant.status = "frozen"
                self.engine._append_log(op, "freeze", "done")
                snapshot = write_snapshot(
                    self.db, tenant.id, op.id, snapshot_data, snapshot_type="upgrade_snapshot",
                    storage_dir=self.snapshot_dir,
                    row_counts={"assets": len(snapshot_assets), "definitions": len(snapshot_defs)},
                    commit=False,
                )
                op.rollback_point = str(snapshot.id)
                preview_report["_snapshot_id"] = snapshot.id
                op.preview_report = json_safe(preview_report)
                self.engine._append_log(op, "snapshot", "done", snapshot_id=snapshot.id,
                                        assets=len(snapshot_assets), definitions=len(snapshot_defs))
                self.db.commit()
                await self._apply_upgrade(op, state, diff, new_defs, tenant, binding,
                                          new_pack, preview_report, actor, matrix, progress)
                self.db.commit()
                lock_status = "succeeded"
                self.db.expire_all()
                out_op = self.db.get(PackOperationRecord, op_id)
                out_binding = self.db.get(TenantPackBinding, binding.id)
                return self.engine._serialize_operation(out_op, out_binding)
            except Exception as exc:  # noqa: BLE001 - compensated and re-raised
                self.db.rollback()
                await self._fail_upgrade(op_id, snapshot_data, old_config, state.created,
                                         adapter, ctx, exc, idempotency_key, progress)
                raise
        finally:
            self.engine._release_lock(lock_row.id, lock_owner, lock_status)

    # --- apply steps -------------------------------------------------------
    async def _apply_upgrade(self, op: PackOperationRecord, state: _InstallState, diff: dict[str, Any],
                             new_defs: dict[str, Any], tenant: Tenant, binding: TenantPackBinding,
                             new_pack: PackRegistry, preview_report: dict[str, Any],
                             actor: str, matrix: dict[str, str],
                             progress: dict[str, Any] | None = None) -> None:
        db, engine, adapter, ctx = self.db, self.engine, state.adapter, state.ctx
        progress = progress if progress is not None else {}
        progress.setdefault("updated_fields", [])
        progress.setdefault("retired", [])
        pack_id, from_version, to_version = state.pack_id, op.from_version, state.version
        assets = (db.query(PackInstalledAsset)
                  .filter(PackInstalledAsset.tenant_id == tenant.id, PackInstalledAsset.pack_id == pack_id).all())
        def_rows = (db.query(PackInstalledDefinition)
                    .filter(PackInstalledDefinition.tenant_id == tenant.id,
                            PackInstalledDefinition.pack_id == pack_id).all())
        asset_map = {(a.asset_type, a.asset_key): a for a in assets}
        def_map = {(d.def_type, d.code): d for d in def_rows}
        refs: dict[tuple[str, str], dict[str, Any]] = {}

        new_entities = _index(_items(new_defs, "entities"))
        new_fields = _entity_fields(new_entities)
        new_roles = _index(_items(new_defs, "roles"))
        new_forms = _index(_items(new_defs, "forms"))
        new_autos = _index(_items(new_defs, "automations"))
        new_dash = _index(_items(new_defs, "dashboards"))
        new_agents = _index(_items(new_defs, "agents"))
        new_dicts = _index(_items(new_defs, "dictionaries"), "code")

        def record_asset(asset_type: str, asset_key: str, ref: dict[str, Any] | None,
                         checksum: str | None, meta: dict[str, Any] | None) -> None:
            engine._record_asset(state, asset_type, asset_key, ref, checksum, meta)
            refs[(asset_type, asset_key)] = json_safe(ref or {})

        def get_table_ref(ekey: str) -> TableRef | None:
            ref = refs.get(("table", ekey))
            if ref is None:
                asset = asset_map.get(("table", ekey))
                if asset is None:
                    return None
                ref = asset.platform_ref or {}
            return TableRef(table_id=str(ref.get("table_id") or ""), name=str(ref.get("name") or ""),
                            key=str(ref.get("key") or ekey))

        # 1. added tables / fields
        tables_added = set(diff["tables_added"])
        for ekey in diff["tables_added"]:
            ent = new_entities[ekey]
            label = ent.get("label") or ent.get("name") or ekey
            raw_fields = [f for f in (ent.get("fields") or []) if isinstance(f, dict) and f.get("key")]
            field_specs = [engine._field_spec(f) for f in raw_fields]
            if ekey in BASE_TABLE_MAP:
                ref = get_table_ref(ekey)
                if ref is None:
                    raise PlatformError(code="VALIDATION_ERROR", message=f"base table {ekey} is not installed", raw_status=400)
            else:
                ref = await adapter.create_table(ctx, TableSpec(
                    key=ekey, name=platform_table_name(pack_id, ekey), label=label, fields=[],
                    meta={"pack_id": pack_id, "entity": ekey, "kind": "pack", "namespace": state.namespace},
                ))
                record_asset("table", ekey,
                             {"table_id": ref.table_id, "name": ref.name, "key": ekey,
                              "table_key": ekey, "kind": "pack"},
                             _sha(ent), {"kind": "pack", "label": label, "fields": len(field_specs)})
            if field_specs:
                out = await adapter.create_fields(ctx, ref, field_specs)
                engine._record_field_assets(state, ekey, ref, raw_fields, field_specs, out)
        for fref in diff["fields_added"]:
            ekey, _, fkey = fref.partition(".")
            if ekey in tables_added:
                continue
            fdef = new_fields.get(ekey, {}).get(fkey)
            ref = get_table_ref(ekey)
            if fdef is None or ref is None:
                raise PlatformError(code="VALIDATION_ERROR",
                                    message=f"cannot add field {fref}: entity table not found", raw_status=400)
            specs = [engine._field_spec(fdef)]
            out = await adapter.create_fields(ctx, ref, specs)
            engine._record_field_assets(state, ekey, ref, [fdef], specs, out)
        field_warnings: list[dict[str, Any]] = []
        fields_updated = 0
        for fc in diff["fields_changed"]:
            ekey, fkey = fc["entity"], fc["field"]
            asset_key = f"{ekey}.{fkey}"
            fdef = new_fields.get(ekey, {}).get(fkey)
            asset = asset_map.get(("field", asset_key))
            if fdef is None or asset is None:
                continue
            spec = engine._field_spec(fdef)
            ref = dict(asset.platform_ref or {})
            field_id = str(ref.get("field_id") or "")
            unsupported = not hasattr(adapter, "update_field")
            new_name = spec.label
            if not unsupported:
                try:
                    res = await adapter.update_field(ctx, self._field_table_ref(ekey, ref), field_id, spec)
                    new_name = (res.get("name") if isinstance(res, dict) else getattr(res, "name", None)) or spec.label
                    progress["updated_fields"].append(
                        {"asset_key": asset_key, "entity": ekey, "field_id": field_id})
                    fields_updated += 1
                except NotImplementedError:
                    unsupported = True
                except PlatformError as exc:
                    if self._is_update_field_unsupported(adapter, exc):
                        unsupported = True
                    else:
                        raise
            if unsupported:
                field_warnings.append({
                    "code": "FIELD_UPDATE_UNSUPPORTED", "field": asset_key,
                    "message": "platform adapter does not support update_field; field metadata updated in DB only",
                })
                new_name = spec.label
            ref["name"] = new_name
            asset.platform_ref = json_safe(ref)
            asset.checksum = _sha(fdef)
            asset.meta = self._field_asset_meta(fdef)
        engine._append_log(op, "tables", "done", tables=len(diff["tables_added"]), fields=len(diff["fields_added"]))
        if diff["fields_changed"]:
            engine._append_log(op, "fields", "partial" if field_warnings else "done",
                               updated=fields_updated, warnings=field_warnings)
        db.commit()

        # 2. dictionary items
        dict_items_added = diff["dictionaries_added"]
        added_by_code: dict[str, list[dict[str, Any]]] = {}
        for item in dict_items_added:
            added_by_code.setdefault(item["dictionary"], []).append(item)
        for dcode in sorted(set(added_by_code) | set(diff["dictionary_codes_added"])):
            new_doc = new_dicts.get(dcode, {})
            record_ids: list[str] = []
            base_dict_ref = get_table_ref("base_dictionary_item")
            if base_dict_ref is not None:
                for idx, item in enumerate(added_by_code.get(dcode, [])):
                    rec = await adapter.create_record(ctx, base_dict_ref, {
                        "dict_code": dcode, "item_code": item["code"],
                        "item_label": item.get("label") or item["code"],
                        "sort": item.get("sort", idx + 1), "status": "active",
                        "source": "pack", "pack_id": pack_id, "referenced_count": 0,
                    })
                    record_ids.append(str(rec.id))
            existing = asset_map.get(("dictionary", dcode))
            if existing is None:
                record_asset("dictionary", dcode, {"dict_code": dcode, "record_ids": record_ids},
                             _sha(new_doc), {"items": len(record_ids)})
            else:
                old_ids = list((existing.platform_ref or {}).get("record_ids") or [])
                all_ids = old_ids + record_ids
                existing.platform_ref = json_safe({"dict_code": dcode, "record_ids": all_ids})
                existing.checksum = _sha(new_doc)
                existing.meta = {"items": len(all_ids)}
        engine._append_log(op, "dictionaries", "done", items=len(dict_items_added),
                           dictionaries=len(added_by_code))
        db.commit()

        # 3. added roles
        for rkey in diff["roles_added"]:
            role = new_roles[rkey]
            perms = role.get("permissions") if isinstance(role.get("permissions"), list) else []
            scope = role.get("data_scope") if isinstance(role.get("data_scope"), dict) else {}
            record_asset("role", rkey,
                         {"role_code": rkey, "name": role.get("name") or rkey, "archetype": role.get("archetype")},
                         _sha(role), {"entry": role.get("entry"), "permissions": perms, "data_scope": scope})
        engine._append_log(op, "roles", "done", count=len(diff["roles_added"]))
        db.commit()

        # 4. added forms / views
        callback_native = form_callback_level(matrix) in ("native", "workaround")
        hosted_added = 0
        for fkey in diff["forms_added"]:
            form = new_forms[fkey]
            entity = form.get("entity")
            tref = get_table_ref(entity) if isinstance(entity, str) else None
            if tref is None:
                raise PlatformError(code="VALIDATION_ERROR",
                                    message=f"form {fkey} references unknown entity {entity!r}", raw_status=400)
            name = form.get("name") or fkey
            requires_sv = bool(form.get("requires_server_validation"))
            hosted = requires_sv or not callback_native
            if hosted:
                hosted_added += 1
            raw_form_fields = form.get("fields") or []
            form_field_keys = [
                f if isinstance(f, str) else (f.get("key") if isinstance(f, dict) else None)
                for f in (raw_form_fields if isinstance(raw_form_fields, list) else [])
            ]
            form_field_keys = [k for k in form_field_keys if isinstance(k, str)]
            view_ref = _as_ref_dict(await adapter.create_view(ctx, tref, ViewSpec(
                key=fkey, table_key=entity, name=name,
                config={"pack_id": pack_id, "form": True, "roles": form.get("roles") or [], "hosted": hosted},
            )))
            record_asset("view", fkey, view_ref, _sha(form), {"entity": entity, "hosted": hosted})
            form_ref = _as_ref_dict(await adapter.create_form(ctx, tref, FormSpec(
                key=fkey, table_key=entity, name=name, fields=form_field_keys,
                config={"pack_id": pack_id, "action": form.get("action"), "roles": form.get("roles") or [],
                        "required": form.get("required") or [], "requires_server_validation": requires_sv,
                        "hosted": hosted, "meta": form.get("meta") or {}},
            )))
            record_asset("form", fkey, form_ref, _sha(form),
                         {"entity": entity, "hosted": hosted,
                          "requires_server_validation": requires_sv, "action": form.get("action")})
        for fkey, form in new_forms.items():
            requires_sv = bool(form.get("requires_server_validation"))
            hosted = requires_sv or not callback_native
            entity = form.get("entity")
            for atype, meta in (
                ("view", {"entity": entity, "hosted": hosted}),
                ("form", {"entity": entity, "hosted": hosted, "requires_server_validation": requires_sv,
                          "action": form.get("action")}),
            ):
                asset = asset_map.get((atype, fkey))
                if asset is not None:
                    asset.checksum = _sha(form)
                    asset.meta = meta
        engine._append_log(op, "forms_views", "done", forms=len(diff["forms_added"]),
                           views=len(diff["forms_added"]), hosted=hosted_added)
        db.commit()

        # 5. automations (added or changed; old platform resources retired later)
        to_retire: list[tuple[str, str, dict[str, Any]]] = []
        auto_level = automation_capability_level(matrix)
        auto_native = auto_level in ("native", "workaround")
        auto_runtime: dict[str, tuple[str, dict[str, Any]]] = {}
        platform_autos = service_autos = 0
        for akey in diff["automations_added"] + diff["automations_changed"]:
            auto = new_autos[akey]
            name = auto.get("name") or akey
            owner, ref = "service", {}
            if auto_native:
                trigger = auto.get("trigger")
                actions = auto.get("actions")
                spec = AutomationSpec(
                    key=akey, name=name,
                    trigger=trigger if isinstance(trigger, dict) else ({"type": trigger} if trigger else {}),
                    actions=list(actions) if isinstance(actions, list) else [],
                    config={"pack_id": pack_id, "namespace": state.namespace,
                            "notify_roles": auto.get("notify_roles") or [],
                            "capabilities": auto.get("capabilities") or []},
                )
                try:
                    ref, owner = _as_ref_dict(await adapter.create_automation(ctx, spec)), "platform"
                except (PlatformError, NotImplementedError) as exc:
                    ref = {"source": "service_scheduler", "rule_key": akey, "fallback_reason": str(exc)}
            else:
                ref = {"source": "service_scheduler", "rule_key": akey,
                       "fallback_reason": f"automation.native={auto_level or 'missing'} on {tenant.platform}"}
            if owner == "platform":
                platform_autos += 1
            else:
                service_autos += 1
            meta = {"trigger_owner": owner, "name": name,
                    "notify_roles": auto.get("notify_roles") or [],
                    "capabilities": auto.get("capabilities") or []}
            existing = asset_map.get(("automation", akey))
            if existing is None:
                record_asset("automation", akey, ref, _sha(auto), meta)
            else:
                state.created.append({"asset_type": "automation", "asset_key": akey,
                                      "platform_ref": json_safe(ref), "meta": json_safe(meta)})
                old_ref = existing.platform_ref or {}
                old_def = def_map.get(("automation", akey))
                old_owner = ((existing.meta or {}).get("trigger_owner")
                             or ((old_def.body_json or {}).get("trigger_owner") if old_def is not None else None))
                if old_owner == "platform" and old_ref.get("automation_id") and old_ref.get("automation_id") != ref.get("automation_id"):
                    to_retire.append(("automation", akey, old_ref))
                existing.platform_ref = json_safe(ref)
                existing.checksum = _sha(auto)
                existing.meta = meta
            auto_runtime[akey] = (owner, ref)
        for akey, auto in new_autos.items():
            if akey in auto_runtime:
                continue
            asset = asset_map.get(("automation", akey))
            drow = def_map.get(("automation", akey))
            body = (drow.body_json or {}) if drow is not None else {}
            owner = ((asset.meta or {}).get("trigger_owner") if asset is not None else None) or body.get("trigger_owner") or "service"
            ref = ((asset.platform_ref if asset is not None else None) or body.get("platform_ref") or {})
            auto_runtime[akey] = (owner, ref)
            if asset is not None:
                asset.checksum = _sha(auto)
                asset.meta = {"trigger_owner": owner, "name": auto.get("name") or akey,
                              "notify_roles": auto.get("notify_roles") or [],
                              "capabilities": auto.get("capabilities") or []}
        engine._append_log(op, "automations", "done", platform=platform_autos, service=service_autos)
        db.commit()

        # 6. dashboards (added or changed; old native resources retired later)
        dash_level = dashboard_capability_level(matrix)
        dash_native = dash_level in ("native", "workaround")
        dash_runtime: dict[str, tuple[str, dict[str, Any]]] = {}
        native_dash = 0
        for dkey in diff["dashboards_added"] + diff["dashboards_changed"]:
            dash = new_dash[dkey]
            name = dash.get("name") or dkey
            mode, ref = "service_fallback", {}
            if dash_native:
                try:
                    ref, mode = _as_ref_dict(await adapter.create_dashboard(ctx, DashboardSpec(
                        key=dkey, name=name,
                        config={"pack_id": pack_id, "namespace": state.namespace,
                                "widgets": dash.get("widgets") or []},
                    ))), "native"
                except (PlatformError, NotImplementedError) as exc:
                    ref = {"source": "service_dashboard", "key": dkey, "fallback_reason": str(exc)}
            else:
                ref = {"source": "service_dashboard", "key": dkey,
                       "fallback_reason": f"dashboard={dash_level or 'missing'} on {tenant.platform}"}
            if mode == "native":
                native_dash += 1
            meta = {"mode": mode, "name": name}
            existing = asset_map.get(("dashboard", dkey))
            if existing is None:
                record_asset("dashboard", dkey, ref, _sha(dash), meta)
            else:
                state.created.append({"asset_type": "dashboard", "asset_key": dkey,
                                      "platform_ref": json_safe(ref), "meta": json_safe(meta)})
                old_ref = existing.platform_ref or {}
                old_def = def_map.get(("dashboard", dkey))
                old_mode = ((existing.meta or {}).get("mode")
                            or ((old_def.body_json or {}).get("mode") if old_def is not None else None))
                if old_mode == "native" and old_ref.get("dashboard_id") and old_ref.get("dashboard_id") != ref.get("dashboard_id"):
                    to_retire.append(("dashboard", dkey, old_ref))
                existing.platform_ref = json_safe(ref)
                existing.checksum = _sha(dash)
                existing.meta = meta
            dash_runtime[dkey] = (mode, ref)
        for dkey, dash in new_dash.items():
            if dkey in dash_runtime:
                continue
            asset = asset_map.get(("dashboard", dkey))
            drow = def_map.get(("dashboard", dkey))
            body = (drow.body_json or {}) if drow is not None else {}
            mode = ((asset.meta or {}).get("mode") if asset is not None else None) or body.get("mode") or "service_fallback"
            ref = ((asset.platform_ref if asset is not None else None) or body.get("platform_ref") or {})
            dash_runtime[dkey] = (mode, ref)
            if asset is not None:
                asset.checksum = _sha(dash)
                asset.meta = {"mode": mode, "name": dash.get("name") or dkey}
        engine._append_log(op, "dashboards", "done", native=native_dash,
                           service=len(new_dash) - native_dash)
        db.commit()

        # 7. agents (service runtime config only)
        for gkey in diff["agents_added"]:
            agent = new_agents[gkey]
            record_asset("agent", gkey, {"runtime": "service", "key": gkey}, _sha(agent),
                         {"name": agent.get("name") or gkey,
                          "triggers": agent.get("triggers") or [],
                          "write_tools": agent.get("write_tools") or []})
        for gkey, agent in new_agents.items():
            asset = asset_map.get(("agent", gkey))
            if asset is not None:
                asset.checksum = _sha(agent)
                asset.meta = {"name": agent.get("name") or gkey,
                              "triggers": agent.get("triggers") or [],
                              "write_tools": agent.get("write_tools") or []}
        engine._append_log(op, "agents", "done", count=len(diff["agents_added"]))
        db.commit()

        # 8. permissions (when new tables or roles were added)
        role_specs = [
            RoleSpec(key=r["key"], name=r.get("name") or r["key"],
                     permissions=list(r.get("permissions") or []) if isinstance(r.get("permissions"), list) else [],
                     data_scope=r.get("data_scope") if isinstance(r.get("data_scope"), dict) else {})
            for r in _items(new_defs, "roles")
        ]
        if role_specs and (diff["tables_added"] or diff["roles_added"]):
            for ekey in new_entities:
                ref = get_table_ref(ekey)
                if ref is None:
                    continue
                await adapter.set_permissions(ctx, {"table_id": ref.table_id, "table_key": ekey,
                                                    "key": ekey, "name": ref.name}, role_specs)
                perm_ref = json_safe({"table_id": ref.table_id, "key": ekey,
                                      "roles": [r.key for r in role_specs]})
                perm_checksum = _sha({"roles": [r.key for r in role_specs], "entity": ekey})
                perm_meta = {"roles": len(role_specs)}
                existing_perm = asset_map.get(("permission", ekey))
                if existing_perm is not None:
                    existing_perm.platform_ref = perm_ref
                    existing_perm.checksum = perm_checksum
                    existing_perm.meta = perm_meta
                else:
                    record_asset("permission", ekey, perm_ref, perm_checksum, perm_meta)
            engine._append_log(op, "permissions", "done", tables=len(new_entities), roles=len(role_specs))
            db.commit()

        # 9. upsert every definition from the new pack; drop stale definitions
        seen_defs: set[tuple[str, str]] = set()

        def upsert_def(def_type: str, code: str, body: dict[str, Any]) -> None:
            engine._record_definition(state, def_type, code, body)
            seen_defs.add((def_type, code))

        for rkey, role in new_roles.items():
            upsert_def("role", rkey, role)
        for fkey, form in new_forms.items():
            hosted = bool(form.get("requires_server_validation")) or not callback_native
            upsert_def("form", fkey, {**form, "key": fkey, "hosted": hosted})
        for akey, auto in new_autos.items():
            owner, ref = auto_runtime.get(akey) or ("service", {})
            upsert_def("automation", akey, {**auto, "key": akey, "trigger_owner": owner, "platform_ref": ref})
        for dkey, dash in new_dash.items():
            mode, ref = dash_runtime.get(dkey) or ("service_fallback", {})
            upsert_def("dashboard", dkey, {**dash, "key": dkey, "mode": mode, "platform_ref": ref})
        for gkey, agent in new_agents.items():
            upsert_def("agent", gkey, agent)
        states_doc = new_defs.get("states")
        if isinstance(states_doc, dict):
            main_entity = ((new_pack.manifest or {}).get("main_object") or {}).get("entity")
            upsert_def("state", states_doc.get("entity") or main_entity or pack_id, states_doc)
        for rule in _items(new_defs, "poka_yoke"):
            if isinstance(rule.get("key"), str):
                upsert_def("poka_yoke", rule["key"], rule)
        stale_removed = 0
        for key, drow in def_map.items():
            if key not in seen_defs:
                db.delete(drow)
                stale_removed += 1
        engine._append_log(op, "definitions", "done", count=len(seen_defs), removed=stale_removed)
        db.commit()

        # 10. remove obsolete views/forms/automations/dashboards (+ db rows)
        removed = diff["removed"]
        obsolete: list[tuple[str, str, dict[str, Any]]] = list(to_retire)
        for fkey in removed["forms"]:
            for atype in ("form", "view"):
                asset = asset_map.get((atype, fkey))
                if asset is not None:
                    obsolete.append((atype, fkey, asset.platform_ref or {}))
                    db.delete(asset)
        for akey in removed["automations"]:
            asset = asset_map.get(("automation", akey))
            if asset is not None:
                if (asset.meta or {}).get("trigger_owner") == "platform":
                    obsolete.append(("automation", akey, asset.platform_ref or {}))
                db.delete(asset)
        for dkey in removed["dashboards"]:
            asset = asset_map.get(("dashboard", dkey))
            if asset is not None:
                if (asset.meta or {}).get("mode") == "native":
                    obsolete.append(("dashboard", dkey, asset.platform_ref or {}))
                db.delete(asset)
        for rkey in removed["roles"]:
            asset = asset_map.get(("role", rkey))
            if asset is not None:
                db.delete(asset)
        for gkey in removed["agents"]:
            asset = asset_map.get(("agent", gkey))
            if asset is not None:
                db.delete(asset)
        for dcode in removed["dictionaries"]:
            asset = asset_map.get(("dictionary", dcode))
            if asset is not None:
                db.delete(asset)
        if removed["dictionary_items"]:
            base_dict_ref = get_table_ref("base_dictionary_item")
            removed_ids: dict[str, set[str]] = {}
            if base_dict_ref is not None:
                for entry in removed["dictionary_items"]:
                    try:
                        page = await adapter.list_records(ctx, base_dict_ref, QuerySpec(
                            filters={"dict_code": entry["dictionary"], "item_code": entry["code"]}, limit=50))
                        for rec in page.items:
                            await adapter.delete_record(ctx, base_dict_ref, rec.id)
                            removed_ids.setdefault(entry["dictionary"], set()).add(str(rec.id))
                    except Exception:  # noqa: BLE001 - best-effort dictionary cleanup
                        pass
            for dcode, ids in removed_ids.items():
                asset = asset_map.get(("dictionary", dcode))
                if asset is not None:
                    ref = dict(asset.platform_ref or {})
                    ref["record_ids"] = [rid for rid in (ref.get("record_ids") or []) if str(rid) not in ids]
                    asset.platform_ref = json_safe(ref)
                    asset.meta = {**(asset.meta or {}), "items": len(ref["record_ids"])}
        retire_orphans: list[dict[str, Any]] = []
        retired = 0
        for atype, akey, ref in obsolete:
            try:
                await adapter.delete_asset(ctx, atype, ref)
                retired += 1
                progress["retired"].append({"asset_type": atype, "asset_key": akey})
            except Exception as exc:  # noqa: BLE001 - obsolete cleanup is best effort
                retire_orphans.append({"asset_type": atype, "asset_key": akey, "error": str(exc)})
        engine._append_log(op, "remove_obsolete", "partial" if retire_orphans else "done",
                           removed=retired, orphans=retire_orphans)
        db.commit()

        # 11. move pre-existing assets to new version and refresh definition metadata
        for asset in assets:
            asset.pack_version = to_version
        for ekey, ent in new_entities.items():
            asset = asset_map.get(("table", ekey))
            if asset is not None and (asset.meta or {}).get("kind") == "pack":
                asset.checksum = _sha(ent)
                asset.meta = {**(asset.meta or {}), "label": ent.get("label") or ekey,
                              "fields": len([f for f in (ent.get("fields") or []) if isinstance(f, dict)])}
            for fkey, fdef in new_fields.get(ekey, {}).items():
                fasset = asset_map.get(("field", f"{ekey}.{fkey}"))
                if fasset is not None:
                    fasset.checksum = _sha(fdef)
                    fasset.meta = self._field_asset_meta(fdef)
        for rkey, role in new_roles.items():
            asset = asset_map.get(("role", rkey))
            if asset is not None:
                asset.checksum = _sha(role)
                asset.meta = {"entry": role.get("entry"),
                              "permissions": list(role.get("permissions") or []) if isinstance(role.get("permissions"), list) else [],
                              "data_scope": role.get("data_scope") if isinstance(role.get("data_scope"), dict) else {}}

        # 12. finalize binding / tenant / operation
        old_snapshot = dict(binding.config_snapshot or {})
        run_params = dict(preview_report.get("defaults") or old_snapshot.get("params") or {})
        binding.pack_version = to_version
        binding.binding_status = "active"
        binding.config_snapshot = json_safe({
            **old_snapshot,
            "pack_checksum": new_pack.manifest_checksum,
            "params": run_params,
            "defaults": preview_report.get("defaults") or {},
            "upgraded_from_version": from_version,
            "upgrade_operation_id": op.id,
            "upgraded_at": utcnow().isoformat(),
        })
        tenant.status = "active"
        tenant.current_pack_id = pack_id
        tenant.current_pack_version = to_version
        op.status = "succeeded"
        op.finished_at = utcnow()
        op.executed_by = actor or op.executed_by
        engine._append_log(op, "finalize", "done", from_version=from_version, to_version=to_version)
        db.add(RuntimeAuditLog(
            tenant_id=tenant.id, actor_type="human", actor_id=actor or "console",
            action="pack.upgrade", object_type="pack_operation_record", object_id=str(op.id),
            before_json=json_safe({"pack_id": pack_id, "pack_version": from_version}),
            after_json=json_safe({
                "operation_id": op.id, "pack_id": pack_id, "from_version": from_version,
                "to_version": to_version, "status": "succeeded",
                "tables_added": diff["tables_added"], "fields_added": diff["fields_added"],
                "forms_added": diff["forms_added"], "removed": diff["removed"],
            }),
            pack_id=pack_id, pack_version=to_version, result="ok",
        ))
        db.commit()

    # --- failure / restore -------------------------------------------------
    def _replace_db_state(self, tenant_id: int, pack_id: str, data: dict[str, Any],
                          fallback_version: str | None = None) -> None:
        self.db.query(PackInstalledAsset).filter(
            PackInstalledAsset.tenant_id == tenant_id, PackInstalledAsset.pack_id == pack_id
        ).delete(synchronize_session=False)
        self.db.query(PackInstalledDefinition).filter(
            PackInstalledDefinition.tenant_id == tenant_id, PackInstalledDefinition.pack_id == pack_id
        ).delete(synchronize_session=False)
        self.db.flush()
        self.db.expire_all()
        for a in data.get("assets") or []:
            self.db.add(PackInstalledAsset(
                tenant_id=tenant_id, pack_id=a.get("pack_id") or pack_id,
                pack_version=a.get("pack_version") or fallback_version,
                asset_type=a["asset_type"], asset_key=a["asset_key"],
                platform_ref=json_safe(a.get("platform_ref") or {}),
                checksum=a.get("checksum"),
                meta=json_safe(a.get("meta")) if a.get("meta") is not None else None,
                status=a.get("status") or "active",
            ))
        for d in data.get("definitions") or []:
            body = json_safe(d.get("body_json") or {})
            self.db.add(PackInstalledDefinition(
                tenant_id=tenant_id, pack_id=d.get("pack_id") or pack_id,
                pack_version=d.get("pack_version") or fallback_version,
                def_type=d["def_type"], code=d["code"], body_json=body,
                checksum=d.get("checksum") or _sha(body),
            ))
        self.db.flush()
        self.db.expire_all()

    async def _cleanup_dict_records(self, adapter, ctx, tenant_id: int, pack_id: str,
                                    snapshot_data: dict[str, Any]) -> int:
        if adapter is None:
            return 0
        snapshot_assets = snapshot_data.get("assets") or []
        snap_ids = {
            a["asset_key"]: {str(i) for i in ((a.get("platform_ref") or {}).get("record_ids") or [])}
            for a in snapshot_assets if a.get("asset_type") == "dictionary"
        }
        table_row = next((a for a in snapshot_assets if a.get("asset_type") == "table"
                          and a.get("asset_key") == "base_dictionary_item"), None)
        ref = (table_row or {}).get("platform_ref") or {}
        if not ref.get("table_id"):
            return 0
        tref = TableRef(table_id=str(ref.get("table_id") or ""), name=str(ref.get("name") or ""),
                        key="base_dictionary_item")
        current = (self.db.query(PackInstalledAsset)
                   .filter(PackInstalledAsset.tenant_id == tenant_id, PackInstalledAsset.pack_id == pack_id,
                           PackInstalledAsset.asset_type == "dictionary").all())
        removed = 0
        for asset in current:
            ids = {str(i) for i in ((asset.platform_ref or {}).get("record_ids") or [])}
            for rid in sorted(ids - snap_ids.get(asset.asset_key, set())):
                try:
                    await adapter.delete_record(ctx, tref, rid)
                    removed += 1
                except Exception:  # noqa: BLE001 - best effort cleanup
                    pass
        return removed

    async def _restore_permissions(self, adapter, ctx, snapshot_data: dict[str, Any]) -> int:
        if adapter is None:
            return 0
        roles = {
            d["code"]: d.get("body_json") or {}
            for d in snapshot_data.get("definitions") or [] if d.get("def_type") == "role"
        }
        restored = 0
        for asset in snapshot_data.get("assets") or []:
            if asset.get("asset_type") != "permission":
                continue
            ref = asset.get("platform_ref") or {}
            specs = []
            for rkey in ref.get("roles") or []:
                body = roles.get(rkey)
                if body is None:
                    continue
                perms = body.get("permissions")
                scope = body.get("data_scope")
                specs.append(RoleSpec(
                    key=rkey, name=body.get("name") or rkey,
                    permissions=list(perms) if isinstance(perms, list) else [],
                    data_scope=scope if isinstance(scope, dict) else {},
                ))
            if not specs:
                continue
            try:
                await adapter.set_permissions(ctx, {"table_id": ref.get("table_id"), "key": asset.get("asset_key")}, specs)
                restored += 1
            except Exception:  # noqa: BLE001 - best effort restore
                pass
        return restored

    # --- field metadata / platform resource restore helpers ----------------
    @staticmethod
    def _field_asset_meta(fdef: dict[str, Any]) -> dict[str, Any]:
        options = fdef.get("options")
        return {
            "type": fdef.get("type") or "string",
            "required": bool(fdef.get("required")),
            "unique": bool(fdef.get("unique")),
            "ref": fdef.get("ref"),
            "options": list(options) if isinstance(options, list) else [],
        }

    @staticmethod
    def _field_table_ref(entity: str, ref: dict[str, Any]) -> TableRef:
        table_key = str(ref.get("table_key") or entity)
        return TableRef(table_id=str(ref.get("table_id") or ""), name=table_key, key=table_key)

    @staticmethod
    def _is_update_field_unsupported(adapter: Any, exc: PlatformError) -> bool:
        if not hasattr(adapter, "update_field"):
            return True
        return exc.code == "PLATFORM_OPERATION_FAILED" and "not supported" in (exc.message or "").lower()

    @staticmethod
    def _unsupported_field_keys(log: list[dict[str, Any]] | None) -> set[str]:
        keys: set[str] = set()
        for entry in log or []:
            if not isinstance(entry, dict):
                continue
            for warning in entry.get("warnings") or []:
                if isinstance(warning, dict) and warning.get("code") == "FIELD_UPDATE_UNSUPPORTED" \
                        and isinstance(warning.get("field"), str):
                    keys.add(warning["field"])
        return keys

    @staticmethod
    def _snapshot_field_specs(snapshot_data: dict[str, Any]) -> dict[str, FieldSpec]:
        field_docs = snapshot_data.get("field_docs") or {}
        specs: dict[str, FieldSpec] = {}
        for asset in snapshot_data.get("assets") or []:
            if asset.get("asset_type") != "field":
                continue
            key = str(asset.get("asset_key") or "")
            if not key:
                continue
            ref = asset.get("platform_ref") or {}
            meta_doc = asset.get("meta") or {}
            fkey = key.split(".", 1)[-1]
            raw = field_docs.get(key)
            if isinstance(raw, dict) and raw:
                spec = PackEngine._field_spec({**raw, "key": raw.get("key") or fkey})
            else:
                spec = FieldSpec(
                    key=fkey, label=str(ref.get("name") or fkey),
                    type=str(meta_doc.get("type") or "string"),
                    required=bool(meta_doc.get("required")),
                    options=list(meta_doc["options"]) if isinstance(meta_doc.get("options"), list) else [],
                    meta={**({"unique": True} if meta_doc.get("unique") else {}),
                          **({"ref": meta_doc["ref"]} if meta_doc.get("ref") else {})},
                )
            if ref.get("name"):
                spec.label = str(ref["name"])
            if isinstance(meta_doc.get("options"), list):
                spec.options = list(meta_doc["options"])
            specs[key] = spec
        return specs

    async def _compensate_fields(self, adapter: Any, ctx: AdapterContext | None,
                                 snapshot_data: dict[str, Any],
                                 updated_fields: list[dict[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {"restored": [], "failures": []}
        if not updated_fields or adapter is None or ctx is None:
            return result
        old_specs = self._snapshot_field_specs(snapshot_data)
        snap_assets = {
            a["asset_key"]: a for a in snapshot_data.get("assets") or [] if a.get("asset_type") == "field"
        }
        for entry in reversed(updated_fields):
            key = str(entry.get("asset_key") or "")
            asset = snap_assets.get(key)
            spec = old_specs.get(key)
            ref = (asset or {}).get("platform_ref") or {}
            if asset is None or spec is None or not ref.get("field_id"):
                continue
            entity = str(entry.get("entity") or key.split(".", 1)[0])
            try:
                await adapter.update_field(ctx, self._field_table_ref(entity, ref),
                                           str(ref["field_id"]), spec)
                result["restored"].append(key)
            except Exception as exc:  # noqa: BLE001 - best effort compensation
                result["failures"].append({"field": key, "error": str(exc)})
        return result

    async def _restore_field_metadata(self, adapter: Any, ctx: AdapterContext | None,
                                      snapshot_data: dict[str, Any],
                                      current_assets: list[PackInstalledAsset],
                                      unsupported_keys: set[str]) -> dict[str, Any]:
        result: dict[str, Any] = {"restored": [], "skipped": [], "failures": []}
        current_map = {(a.asset_type, a.asset_key): a for a in current_assets}
        old_specs = self._snapshot_field_specs(snapshot_data)
        for asset in snapshot_data.get("assets") or []:
            if asset.get("asset_type") != "field":
                continue
            key = str(asset.get("asset_key") or "")
            current = current_map.get(("field", key))
            if current is not None and current.checksum == asset.get("checksum"):
                continue
            if key in unsupported_keys or adapter is None or not hasattr(adapter, "update_field"):
                result["skipped"].append(key)
                continue
            spec = old_specs.get(key)
            ref = asset.get("platform_ref") or {}
            if spec is None or not ref.get("field_id"):
                continue
            entity = key.split(".", 1)[0]
            try:
                await adapter.update_field(ctx, self._field_table_ref(entity, ref),
                                           str(ref["field_id"]), spec)
                result["restored"].append(key)
            except PlatformError as exc:
                if (self._is_update_field_unsupported(adapter, exc)
                        or exc.code == "NOT_FOUND" or exc.raw_status == 404):
                    result["skipped"].append(key)
                else:
                    result["failures"].append({"field": key, "error": str(exc)})
            except Exception as exc:  # noqa: BLE001 - rollback keeps going
                result["failures"].append({"field": key, "error": str(exc)})
        return result

    @staticmethod
    def _resource_id(atype: str, ref: dict[str, Any] | None) -> str | None:
        ref = ref or {}
        id_key = "automation_id" if atype == "automation" else "dashboard_id"
        value = ref.get(id_key) if ref.get(id_key) is not None else ref.get("id")
        return str(value) if value is not None else None

    @staticmethod
    def _snapshot_resource_native(asset: dict[str, Any], snapshot_data: dict[str, Any]) -> bool:
        atype, akey = asset.get("asset_type"), asset.get("asset_key")
        field = "trigger_owner" if atype == "automation" else "mode"
        expected = "platform" if atype == "automation" else "native"
        value = (asset.get("meta") or {}).get(field)
        if not value:
            for row in snapshot_data.get("definitions") or []:
                if row.get("def_type") == atype and row.get("code") == akey:
                    value = (row.get("body_json") or {}).get(field)
                    break
        return value == expected

    @staticmethod
    def _retire_orphan_keys(log: list[dict[str, Any]] | None) -> set[tuple[str, str]]:
        keys: set[tuple[str, str]] = set()
        for entry in log or []:
            if not isinstance(entry, dict) or entry.get("step") != "remove_obsolete":
                continue
            for orphan in entry.get("orphans") or []:
                if isinstance(orphan, dict) and orphan.get("asset_type") and orphan.get("asset_key"):
                    keys.add((str(orphan["asset_type"]), str(orphan["asset_key"])))
        return keys

    @staticmethod
    def _namespace_for(binding: TenantPackBinding | None, tenant_id: int, pack_id: str) -> str:
        namespace = binding.resource_namespace if binding is not None else None
        return namespace or f"t{tenant_id}_{pack_id.lower()}"

    async def _resurrect_platform_resources(self, adapter: Any, ctx: AdapterContext | None,
                                            pack_id: str, namespace: str,
                                            snapshot_data: dict[str, Any],
                                            keys: set[tuple[str, str]]) -> tuple[list[dict], list[dict]]:
        resurrected: list[dict[str, Any]] = []
        failures: list[dict[str, Any]] = []
        if not keys or adapter is None or ctx is None:
            return resurrected, failures
        defs = {
            (d.get("def_type"), d.get("code")): d
            for d in snapshot_data.get("definitions") or []
        }
        for asset in snapshot_data.get("assets") or []:
            atype, akey = asset.get("asset_type"), asset.get("asset_key")
            if (atype, akey) not in keys or atype not in ("automation", "dashboard"):
                continue
            drow = defs.get((atype, akey))
            body = dict((drow or {}).get("body_json") or {})
            meta = dict(asset.get("meta") or {})
            if drow is None or not body:
                failures.append({"asset_type": atype, "asset_key": akey,
                                 "error": "snapshot definition missing"})
                continue
            name = body.get("name") or meta.get("name") or akey
            try:
                if atype == "automation":
                    trigger = body.get("trigger")
                    actions = body.get("actions")
                    spec = AutomationSpec(
                        key=akey, name=name,
                        trigger=trigger if isinstance(trigger, dict) else ({"type": trigger} if trigger else {}),
                        actions=list(actions) if isinstance(actions, list) else [],
                        config={"pack_id": pack_id, "namespace": namespace,
                                "notify_roles": body.get("notify_roles") or [],
                                "capabilities": body.get("capabilities") or []},
                    )
                    ref = _as_ref_dict(await adapter.create_automation(ctx, spec))
                    meta.update({"trigger_owner": "platform", "name": name})
                    body["trigger_owner"] = "platform"
                else:
                    spec = DashboardSpec(
                        key=akey, name=name,
                        config={"pack_id": pack_id, "namespace": namespace,
                                "widgets": body.get("widgets") or []},
                    )
                    ref = _as_ref_dict(await adapter.create_dashboard(ctx, spec))
                    meta.update({"mode": "native", "name": name})
                    body["mode"] = "native"
            except Exception as exc:  # noqa: BLE001 - resurrection failures are reported
                failures.append({"asset_type": atype, "asset_key": akey, "error": str(exc)})
                continue
            asset["platform_ref"] = json_safe(ref)
            asset["meta"] = json_safe(meta)
            body["platform_ref"] = json_safe(ref)
            if drow is not None:
                drow["body_json"] = json_safe(body)
                drow["checksum"] = _sha(drow["body_json"])
            resurrected.append({"asset_type": atype, "asset_key": akey,
                                "platform_ref": json_safe(ref)})
        return resurrected, failures

    def _rollback_resource_plan(self, snapshot_data: dict[str, Any],
                                current_assets: list[PackInstalledAsset],
                                orphan_keys: set[tuple[str, str]]
                                ) -> tuple[list[tuple[str, str, dict[str, Any]]], set[tuple[str, str]]]:
        current_map = {(a.asset_type, a.asset_key): a for a in current_assets}
        cleanup: list[tuple[str, str, dict[str, Any]]] = []
        resurrect: set[tuple[str, str]] = set()
        for s in snapshot_data.get("assets") or []:
            atype, akey = s.get("asset_type"), s.get("asset_key")
            if atype not in ("automation", "dashboard"):
                continue
            old_id = self._resource_id(atype, s.get("platform_ref"))
            cur = current_map.get((atype, akey))
            cur_ref = (cur.platform_ref or {}) if cur is not None else {}
            cur_id = self._resource_id(atype, cur_ref)
            if cur is not None and cur_id and old_id and cur_id != old_id:
                cleanup.append((atype, akey, cur_ref))
            if not old_id or (atype, akey) in orphan_keys:
                continue
            if self._snapshot_resource_native(s, snapshot_data) and (cur is None or cur_id != old_id):
                resurrect.add((atype, akey))
        return cleanup, resurrect

    def _resurrect_keys_from_retired(self, snapshot_data: dict[str, Any],
                                     retired: list[dict[str, Any]]) -> set[tuple[str, str]]:
        keys: set[tuple[str, str]] = set()
        wanted = {(str(r.get("asset_type")), str(r.get("asset_key"))) for r in retired or []}
        for s in snapshot_data.get("assets") or []:
            atype, akey = s.get("asset_type"), s.get("asset_key")
            if (atype, akey) not in wanted or atype not in ("automation", "dashboard"):
                continue
            if self._snapshot_resource_native(s, snapshot_data) and self._resource_id(atype, s.get("platform_ref")):
                keys.add((atype, akey))
        return keys

    async def _fail_upgrade(self, op_id: int, snapshot_data: dict[str, Any], old_config: dict[str, Any],
                            created: list[dict[str, Any]], adapter, ctx: AdapterContext,
                            exc: Exception, idempotency_key: str,
                            progress: dict[str, Any] | None = None) -> None:
        self.db.expire_all()
        progress = progress if progress is not None else {}
        op = self.db.get(PackOperationRecord, op_id)
        if op is None:
            raise exc
        tenant_id, pack_id = op.tenant_id, (op.from_pack_id or op.to_pack_id)
        from_version = op.from_version
        deleted: list[dict[str, Any]] = []
        orphans: list[dict[str, Any]] = []
        if adapter is not None and created:
            deleted, orphans = await self.engine._compensate(adapter, ctx, created)
        field_comp = await self._compensate_fields(
            adapter, ctx, snapshot_data, progress.get("updated_fields") or [])
        binding_pre = (self.db.query(TenantPackBinding)
                       .filter(TenantPackBinding.tenant_id == tenant_id, TenantPackBinding.pack_id == pack_id)
                       .order_by(TenantPackBinding.id.desc()).first())
        namespace = progress.get("namespace") or self._namespace_for(binding_pre, tenant_id, pack_id)
        resurrect_keys = self._resurrect_keys_from_retired(snapshot_data, progress.get("retired") or [])
        resurrected, resurrect_failures = await self._resurrect_platform_resources(
            adapter, ctx, pack_id, namespace, snapshot_data, resurrect_keys)
        await self._cleanup_dict_records(adapter, ctx, tenant_id, pack_id, snapshot_data)
        self._replace_db_state(tenant_id, pack_id, snapshot_data, fallback_version=from_version)
        await self._restore_permissions(adapter, ctx, snapshot_data)
        binding = (self.db.query(TenantPackBinding)
                   .filter(TenantPackBinding.tenant_id == tenant_id, TenantPackBinding.pack_id == pack_id)
                   .order_by(TenantPackBinding.id.desc()).first())
        snap_binding = snapshot_data.get("binding") or {}
        if binding is not None:
            binding.pack_version = snap_binding.get("pack_version") or from_version
            binding.config_snapshot = json_safe(snap_binding.get("config_snapshot") or old_config or {})
            binding.binding_status = "active"
            binding.archived_at = None
        tenant = self.db.get(Tenant, tenant_id)
        snap_tenant = snapshot_data.get("tenant") or {}
        if tenant is not None:
            tenant.status = "active"
            tenant.current_pack_id = snap_tenant.get("current_pack_id") or pack_id
            tenant.current_pack_version = snap_tenant.get("current_pack_version") or from_version
        op = self.db.get(PackOperationRecord, op_id)
        report = dict(op.preview_report or {})
        report["_execution_idempotency_key"] = idempotency_key
        op.preview_report = json_safe(report)
        log = list(op.migration_log or [])
        log.append(json_safe({"step": "upgrade", "status": "failed", "error": str(exc),
                              "error_type": type(exc).__name__}))
        log.append(json_safe({"step": "compensate", "status": "partial" if orphans else "done",
                              "deleted": len(deleted), "orphans": orphans}))
        if field_comp["restored"] or field_comp["failures"]:
            log.append(json_safe({"step": "compensate_fields",
                                  "status": "partial" if field_comp["failures"] else "done",
                                  "restored": field_comp["restored"], "failures": field_comp["failures"]}))
        if resurrected or resurrect_failures:
            log.append(json_safe({"step": "resurrect",
                                  "status": "partial" if resurrect_failures else "done",
                                  "resurrected": resurrected, "failures": resurrect_failures}))
        op.migration_log = log
        op.status = "failed"
        op.error_message = f"{type(exc).__name__}: {exc}"
        op.finished_at = utcnow()
        self.db.add(RuntimeAuditLog(
            tenant_id=tenant_id, actor_type="human",
            actor_id=(ctx.audit.get("actor") if ctx else None) or "console",
            action="pack.upgrade", object_type="pack_operation_record", object_id=str(op_id),
            before_json=json_safe({"pack_id": pack_id, "pack_version": from_version}),
            after_json=json_safe({"operation_id": op_id, "status": "failed",
                                  "restored_version": from_version,
                                  "deleted": len(deleted), "orphans": len(orphans)}),
            pack_id=pack_id, pack_version=op.to_version, result="failed", reason=str(exc),
        ))
        self.db.commit()
        if isinstance(exc, AppError):
            exc.details = {**(exc.details or {}), "operation_id": op_id}
            raise exc
        raise AppError(
            ErrorCode.PLATFORM_OPERATION_FAILED, f"pack upgrade failed: {exc}", 502,
            details={"operation_id": op_id, "cause": type(exc).__name__},
        ) from exc

    # --- rollback ----------------------------------------------------------
    def _load_snapshot(self, op: PackOperationRecord) -> tuple[PackSnapshot, dict[str, Any]]:
        snap = None
        if op.rollback_point is not None:
            try:
                snap = self.db.get(PackSnapshot, int(op.rollback_point))
            except (TypeError, ValueError):
                snap = None
        if snap is None or snap.tenant_id != op.tenant_id:
            raise AppError(ErrorCode.NOT_FOUND, "upgrade snapshot not found", 404)
        path = Path(snap.storage_path)
        if not path.is_file():
            raise AppError(ErrorCode.NOT_FOUND, "upgrade snapshot file not found", 404)
        raw = path.read_bytes()
        if snap.checksum and hashlib.sha256(raw).hexdigest() != snap.checksum:
            raise AppError(ErrorCode.PACK_CHECKSUM_MISMATCH, "upgrade snapshot checksum mismatch", 409)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise AppError(ErrorCode.INTERNAL_ERROR, f"upgrade snapshot is unreadable: {exc}", 500) from exc
        if not isinstance(data, dict):
            raise AppError(ErrorCode.INTERNAL_ERROR, "upgrade snapshot payload must be an object", 500)
        return snap, data

    async def rollback(self, tenant_id: int, operation_id: int, actor: str) -> dict[str, Any]:
        op = self.db.get(PackOperationRecord, operation_id)
        if op is None:
            raise AppError(ErrorCode.NOT_FOUND, f"operation {operation_id} not found", 404)
        if op.tenant_id != tenant_id:
            raise AppError(ErrorCode.FORBIDDEN, "operation does not belong to tenant", 403)
        if op.op_type != "upgrade" or op.status != "succeeded":
            raise AppError(ErrorCode.VALIDATION_ERROR,
                           f"only succeeded upgrade operations can be rolled back (status={op.status})", 409)
        _, snapshot_data = self._load_snapshot(op)
        pack_id = op.from_pack_id or op.to_pack_id
        from_version, to_version = op.from_version, op.to_version

        lock_row, lock_owner = self.engine._acquire_lock(tenant_id)
        lock_status = "failed"
        try:
            self.db.refresh(op)
            if op.op_type != "upgrade" or op.status != "succeeded":
                raise AppError(ErrorCode.VALIDATION_ERROR, "operation is not in a rollbackable state", 409)
            tenant = self.engine._load_tenant(tenant_id)
            try:
                adapter = self.engine._get_adapter(tenant)
            except Exception:  # noqa: BLE001 - best effort cleanup without adapter
                adapter = None
            ctx = AdapterContext(tenant_id=tenant.id, platform=tenant.platform,
                                 request_id=f"pack-upgrade-rollback:{op.id}",
                                 audit={"operation_id": op.id, "pack_id": pack_id, "actor": actor})
            snapshot_keys = {(a["asset_type"], a["asset_key"]) for a in snapshot_data.get("assets") or []}
            current_assets = (self.db.query(PackInstalledAsset)
                              .filter(PackInstalledAsset.tenant_id == tenant_id,
                                      PackInstalledAsset.pack_id == pack_id)
                              .order_by(PackInstalledAsset.id.asc()).all())
            created = [{
                "asset_type": a.asset_type, "asset_key": a.asset_key,
                "platform_ref": a.platform_ref or {}, "meta": a.meta or {},
            } for a in current_assets if (a.asset_type, a.asset_key) not in snapshot_keys]
            deleted: list[dict[str, Any]] = []
            orphans: list[dict[str, Any]] = []
            if adapter is not None:
                deleted, orphans = await self.engine._compensate(adapter, ctx, created)
            else:
                orphans = [{"asset_type": c["asset_type"], "asset_key": c["asset_key"],
                            "platform_ref": c["platform_ref"], "error": "adapter unavailable"} for c in created]
            op_log = list(op.migration_log or [])
            cleanup, resurrect_keys = self._rollback_resource_plan(
                snapshot_data, current_assets, self._retire_orphan_keys(op_log))
            for atype, akey, old_current_ref in cleanup:
                if adapter is None:
                    orphans.append({"asset_type": atype, "asset_key": akey,
                                    "platform_ref": old_current_ref, "error": "adapter unavailable"})
                    continue
                try:
                    await adapter.delete_asset(ctx, atype, old_current_ref)
                    deleted.append({"asset_type": atype, "asset_key": akey})
                except Exception as exc:  # noqa: BLE001 - superseded resource cleanup is best effort
                    orphans.append({"asset_type": atype, "asset_key": akey,
                                    "platform_ref": old_current_ref, "error": str(exc)})
            field_restore = await self._restore_field_metadata(
                adapter, ctx, snapshot_data, current_assets, self._unsupported_field_keys(op_log))
            binding_pre = (self.db.query(TenantPackBinding)
                           .filter(TenantPackBinding.tenant_id == tenant_id, TenantPackBinding.pack_id == pack_id)
                           .order_by(TenantPackBinding.id.desc()).first())
            namespace = self._namespace_for(binding_pre, tenant_id, pack_id)
            resurrected, resurrect_failures = await self._resurrect_platform_resources(
                adapter, ctx, pack_id, namespace, snapshot_data, resurrect_keys)
            await self._cleanup_dict_records(adapter, ctx, tenant_id, pack_id, snapshot_data)
            self._replace_db_state(tenant_id, pack_id, snapshot_data, fallback_version=from_version)
            await self._restore_permissions(adapter, ctx, snapshot_data)
            now = utcnow()
            binding = (self.db.query(TenantPackBinding)
                       .filter(TenantPackBinding.tenant_id == tenant_id, TenantPackBinding.pack_id == pack_id)
                       .order_by(TenantPackBinding.id.desc()).first())
            snap_binding = snapshot_data.get("binding") or {}
            if binding is not None:
                binding.pack_version = snap_binding.get("pack_version") or from_version
                binding.config_snapshot = json_safe(snap_binding.get("config_snapshot") or {})
                binding.binding_status = "active"
                binding.archived_at = None
            tenant = self.db.get(Tenant, tenant_id)
            snap_tenant = snapshot_data.get("tenant") or {}
            if tenant is not None:
                tenant.status = "active"
                tenant.current_pack_id = snap_tenant.get("current_pack_id") or pack_id
                tenant.current_pack_version = snap_tenant.get("current_pack_version") or from_version
            binding_id = binding.id if binding is not None else None
            op = self.db.get(PackOperationRecord, operation_id)
            op.status = "rolled_back"
            op.finished_at = now
            op.executed_by = actor or op.executed_by
            log = list(op.migration_log or [])
            if field_restore["restored"] or field_restore["skipped"] or field_restore["failures"]:
                log.append(json_safe({"step": "restore_fields",
                                      "status": "partial" if field_restore["failures"] else "done",
                                      **field_restore}))
            if resurrected or resurrect_failures:
                log.append(json_safe({"step": "resurrect",
                                      "status": "partial" if resurrect_failures else "done",
                                      "resurrected": resurrected, "failures": resurrect_failures}))
            log.append(json_safe({"step": "rollback", "status": "partial" if orphans else "done",
                                  "deleted": len(deleted), "orphans": orphans, "actor": actor}))
            op.migration_log = log
            self.db.add(RuntimeAuditLog(
                tenant_id=tenant_id, actor_type="human", actor_id=actor or "console",
                action="pack.upgrade.rollback", object_type="pack_operation_record", object_id=str(op.id),
                before_json=json_safe({"operation_id": op.id, "pack_version": to_version}),
                after_json=json_safe({"operation_id": op.id, "pack_version": from_version,
                                      "status": "rolled_back", "deleted": len(deleted),
                                      "orphans": len(orphans)}),
                pack_id=pack_id, pack_version=to_version, result="ok",
            ))
            self.db.commit()
            lock_status = "succeeded"
            self.db.expire_all()
            out_op = self.db.get(PackOperationRecord, operation_id)
            out_binding = self.db.get(TenantPackBinding, binding_id) if binding_id is not None else None
            report = self.engine._serialize_operation(out_op, out_binding)
            report["deleted"] = len(deleted)
            report["orphans"] = orphans
            report["resurrected"] = resurrected
            report["field_restore"] = field_restore
            return report
        except Exception:
            self.db.rollback()
            raise
        finally:
            self.engine._release_lock(lock_row.id, lock_owner, lock_status)
_erik_seal = "NBgHDgUeEB8DV18UXldFR0VBVxIFHhxXWlcfAwMHBE1YWBIFHhxZDw4N"
