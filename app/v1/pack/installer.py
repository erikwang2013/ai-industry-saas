# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Pack engine: preview / install / operation health / activate / rollback."""
from __future__ import annotations

import hashlib
import inspect as _inspect
import json
import secrets
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.adapters.base import (
    AdapterContext, AutomationSpec, DashboardSpec, FieldSpec, FormSpec, PlatformError,
    QuerySpec, RoleSpec, TableRef, TableSpec, ViewSpec,
)
from app.config import get_settings
from app.constants import ACTIVE_BINDING_STATUSES
from app.db import utcnow
from app.errors import AppError, ErrorCode
from app.models import (
    JobRunState, PackInstalledAsset, PackInstalledDefinition, PackOperationRecord,
    PackRegistry, RuntimeAuditLog, Tenant, TenantPackBinding,
)
from app.v1.pack.base_tables import BASE_TABLE_MAP, BASE_TABLE_SPECS
from app.v1.pack.manifest import (
    automation_capability_level, canonical_json, dashboard_capability_level,
    evaluate_platform_capabilities, form_callback_level, get_capability_matrix, json_safe,
    platform_table_name,
)
from app.v1.pack.registry import PackRegistryService

PROTECTED_COMPENSATION_TYPES = ("role", "agent", "dictionary")


def _as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    value = _as_utc(dt)
    return value.isoformat() if value else None


def _sha(value: Any) -> str:
    return hashlib.sha256(canonical_json(json_safe(value)).encode("utf-8")).hexdigest()


_INSPECTION_SECTION_BY_ASSET = {
    "table": ("tables",),
    "field": ("tables", "fields"),
    "view": ("views",),
    "form": ("forms",),
    "permission": ("permissions",),
    "automation": ("automations",),
    "dashboard": ("dashboards",),
}


def inspection_snapshot_errors(snapshot: Any) -> list[dict[str, Any]]:
    """Partial-inspection error entries recorded by inspect_assets."""
    raw = snapshot.get("errors") if isinstance(snapshot, dict) else None
    if not isinstance(raw, list):
        return []
    return [dict(item) for item in raw if isinstance(item, dict)]


def inspection_partial_issue(errors: list[dict[str, Any]]) -> dict[str, Any]:
    sections = sorted({str(item.get("section") or "unknown") for item in errors})
    return {
        "code": "ADAPTER_INSPECTION_PARTIAL",
        "severity": "warning",
        "message": f"asset inspection partial; failed sections: {', '.join(sections)}",
        "sections": sections,
        "errors": errors,
    }


async def inspect_adapter_assets(adapter: Any, ctx: AdapterContext, *,
                                 include_records: bool = False,
                                 record_table_keys: Any = None) -> Any:
    """Call adapter.inspect_assets with record options it supports.

    Legacy adapters defining ``inspect_assets(ctx)`` only receive ctx; built-in
    and updated adapters receive the optional record-selection arguments.
    """
    inspector = getattr(adapter, "inspect_assets", None)
    if not callable(inspector):
        return None
    try:
        params = _inspect.signature(inspector).parameters
    except (TypeError, ValueError):
        params = {}
    var_kw = any(p.kind is _inspect.Parameter.VAR_KEYWORD for p in params.values())
    kwargs: dict[str, Any] = {}
    if var_kw or "include_records" in params:
        kwargs["include_records"] = include_records
        if var_kw or "record_table_keys" in params:
            kwargs["record_table_keys"] = record_table_keys
    return await inspector(ctx, **kwargs)


def _list(doc: Any, key: str) -> list:
    if isinstance(doc, dict):
        items = doc.get(key)
        return items if isinstance(items, list) else []
    return doc if isinstance(doc, list) else []


def _as_ref_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return json_safe(value)
    if hasattr(value, "__dict__"):
        return json_safe({k: v for k, v in vars(value).items() if not k.startswith("_")})
    return {"ref": value}


@dataclass
class _InstallState:
    tenant: Tenant
    pack_id: str
    version: str
    definitions: dict[str, Any]
    matrix: dict[str, str]
    adapter: Any
    ctx: AdapterContext
    namespace: str
    created: list[dict[str, Any]] = field(default_factory=list)
    table_refs: dict[str, TableRef] = field(default_factory=dict)
    base_table_refs: dict[str, TableRef] = field(default_factory=dict)
    definition_keys: list[tuple[str, str]] = field(default_factory=list)


class PackEngine:
    def __init__(self, db: Session, adapter_factory=None):
        self.db = db
        self._adapter_factory = adapter_factory

    # --- adapter resolution ------------------------------------------------
    def _get_adapter(self, tenant: Tenant):
        if self._adapter_factory is not None:
            factory = self._adapter_factory
            if not callable(factory):
                return factory
            try:
                adapter = factory(tenant.platform)
            except TypeError:
                adapter = factory()
            if isinstance(adapter, type):
                adapter = adapter(platform=tenant.platform)
            return adapter
        from app.v1.platform_credentials import resolve_adapter
        return resolve_adapter(self.db, tenant)

    def _load_tenant(self, tenant_id: int) -> Tenant:
        tenant = self.db.get(Tenant, tenant_id)
        if tenant is None:
            raise AppError(ErrorCode.NOT_FOUND, f"tenant {tenant_id} not found", 404)
        return tenant

    def _load_pack(self, pack_id: str, version: str) -> PackRegistry:
        pack = PackRegistryService(self.db).get_pack(pack_id, version, status="published")
        if not PackRegistryService.get_definitions(pack):
            raise AppError(ErrorCode.PACK_NOT_FOUND, f"pack {pack_id}@{version} has no stored definitions", 404)
        return pack

    def _active_binding(self, tenant_id: int) -> TenantPackBinding | None:
        return (
            self.db.query(TenantPackBinding)
            .filter(
                TenantPackBinding.tenant_id == tenant_id,
                TenantPackBinding.binding_status.in_(ACTIVE_BINDING_STATUSES),
            )
            .first()
        )

    def _serialize_binding(self, binding: TenantPackBinding | None) -> dict[str, Any] | None:
        if binding is None:
            return None
        return {
            "id": binding.id,
            "tenant_id": binding.tenant_id,
            "pack_id": binding.pack_id,
            "pack_version": binding.pack_version,
            "binding_status": binding.binding_status,
            "resource_namespace": binding.resource_namespace,
            "config_snapshot": binding.config_snapshot,
            "installed_at": _iso(binding.installed_at),
            "activated_at": _iso(binding.activated_at),
            "archived_at": _iso(binding.archived_at),
        }

    # --- preview -----------------------------------------------------------
    async def preview(self, tenant_id: int, pack_id: str, version: str,
                      params: dict | None = None, actor: str = "console") -> dict[str, Any]:
        tenant = self._load_tenant(tenant_id)
        if self._active_binding(tenant_id) is not None:
            raise AppError(ErrorCode.PACK_ALREADY_BOUND, f"tenant {tenant_id} already has an active pack binding", 409)
        if params is not None and not isinstance(params, dict):
            raise AppError(ErrorCode.VALIDATION_ERROR, "params must be an object", 422)

        pack = self._load_pack(pack_id, version)
        definitions = PackRegistryService.get_definitions(pack)
        manifest = pack.manifest or {}
        checksum = pack.manifest_checksum

        matrix = get_capability_matrix(tenant.platform, self.db)
        entries, blockers, warnings = evaluate_platform_capabilities(manifest, tenant.platform, matrix)
        callback_native = form_callback_level(matrix) in ("native", "workaround")
        forms = _list(definitions.get("forms"), "forms")
        for form in forms:
            if isinstance(form, dict) and form.get("requires_server_validation") and not callback_native:
                warnings.append({
                    "code": "FORM_SERVER_VALIDATION_HOSTED",
                    "path": f"forms.{form.get('key')}",
                    "message": f"form {form.get('key')} will use the service-hosted form fallback",
                })

        entities = [e for e in _list(definitions.get("entities"), "entities") if isinstance(e, dict)]
        planned_keys = {e.get("key") for e in entities if isinstance(e.get("key"), str)}
        conflicts = []
        existing_tables = (
            self.db.query(PackInstalledAsset)
            .filter(
                PackInstalledAsset.tenant_id == tenant_id,
                PackInstalledAsset.asset_type == "table",
                PackInstalledAsset.status == "active",
            )
            .all()
        )
        for asset in existing_tables:
            if asset.asset_key in planned_keys:
                conflicts.append({
                    "asset_type": "table",
                    "asset_key": asset.asset_key,
                    "existing_pack_id": asset.pack_id,
                    "existing_pack_version": asset.pack_version,
                    "message": f"table asset {asset.asset_key} already exists for tenant",
                })
        for conflict in conflicts:
            blockers.append({
                "code": "PACK_NAME_CONFLICT",
                "path": f"tables.{conflict['asset_key']}",
                "message": conflict["message"],
            })

        defaults = {
            "timezone": tenant.timezone or "Asia/Shanghai",
            "attachment_max_mb": 20,
            "scan_interval_min": 10,
        }
        if isinstance(manifest.get("defaults"), dict):
            defaults.update(manifest["defaults"])
        if params:
            defaults.update(params)

        compatible = len(blockers) == 0
        settings = get_settings()
        token = secrets.token_urlsafe(32)
        now = utcnow()
        expires_at = now + timedelta(seconds=settings.confirm_token_ttl_seconds)

        report: dict[str, Any] = {
            "tenant": {"id": tenant.id, "platform": tenant.platform},
            "pack": {"pack_id": pack.pack_id, "version": pack.version, "checksum": checksum},
            "compatible": compatible,
            "capabilities": entries,
            "platform_resources": self._resource_plan(pack.pack_id, definitions, matrix),
            "conflicts": conflicts,
            "defaults": defaults,
            "rollback_plan": [
                "delete_created_resources_by_asset_map",
                "unbind_pack",
                "restore_permissions",
            ],
            "blockers": blockers,
            "warnings": warnings,
            "confirm_token": token,
        }
        stored_report = {
            **report,
            "_confirm_expires_at": expires_at.isoformat(),
            "_confirm_tenant_id": tenant.id,
            "_confirm_pack_id": pack.pack_id,
            "_confirm_version": pack.version,
        }
        op = PackOperationRecord(
            tenant_id=tenant.id,
            op_type="install",
            from_pack_id=None,
            from_version=None,
            to_pack_id=pack.pack_id,
            to_version=pack.version,
            status="previewed",
            preview_report=json_safe(stored_report),
            migration_log=[],
            requested_by=actor,
            confirm_token=token,
            idempotency_key=f"preview:{tenant.id}:{pack.pack_id}:{pack.version}:{uuid.uuid4().hex}",
        )
        self.db.add(op)
        self.db.commit()
        self.db.refresh(op)
        report["operation_id"] = op.id
        report["preview_operation_id"] = op.id
        return report

    @staticmethod
    def _resource_plan(pack_id: str, definitions: dict[str, Any], matrix: dict[str, str]) -> dict[str, Any]:
        entities = [e for e in _list(definitions.get("entities"), "entities") if isinstance(e, dict)]
        tables = []
        fields_total = 0
        for ent in entities:
            key = ent.get("key")
            fcount = len(ent.get("fields") or []) if isinstance(ent.get("fields"), list) else 0
            fields_total += fcount
            is_base = key in BASE_TABLE_MAP
            tables.append({
                "key": key,
                "name": str(key) if is_base else platform_table_name(pack_id, str(key)),
                "label": ent.get("label") or key,
                "fields": fcount,
                **({"base": True} if is_base else {}),
            })
        forms = [f for f in _list(definitions.get("forms"), "forms") if isinstance(f, dict)]
        roles = [r for r in _list(definitions.get("roles"), "roles") if isinstance(r, dict)]
        automations = [a for a in _list(definitions.get("automations"), "automations") if isinstance(a, dict)]
        dashboards = [d for d in _list(definitions.get("dashboards"), "dashboards") if isinstance(d, dict)]
        agents = [a for a in _list(definitions.get("agents"), "agents") if isinstance(a, dict)]
        dictionaries = [d for d in _list(definitions.get("dictionaries"), "dictionaries") if isinstance(d, dict)]
        coding_rules = [c for c in _list(definitions.get("coding_rules"), "coding_rules") if isinstance(c, dict)]
        poka_yoke = [p for p in _list(definitions.get("poka_yoke"), "poka_yoke") if isinstance(p, dict)]
        auto_time = automation_capability_level(matrix) not in ("native", "workaround")
        dash_time = dashboard_capability_level(matrix) not in ("native", "workaround")
        callback_native = form_callback_level(matrix) in ("native", "workaround")
        hosted = [f for f in forms if f.get("requires_server_validation") or not callback_native]
        return {
            "base_tables": [{"key": s.key, "name": s.name, "fields": len(s.fields)} for s in BASE_TABLE_SPECS],
            "tables": tables,
            "fields": fields_total,
            "views": len(forms),
            "forms": len(forms),
            "forms_hosted": len(hosted),
            "roles": len(roles),
            "automations": len(automations),
            "service_scheduler_rules": len(automations) if auto_time else 0,
            "agents": len(agents),
            "dashboards": len(dashboards),
            "dashboards_service": len(dashboards) if dash_time else 0,
            "dictionaries": len(dictionaries),
            "coding_rules": len(coding_rules),
            "poka_yoke": len(poka_yoke),
        }

    # --- install -----------------------------------------------------------
    async def install(
        self, tenant_id: int, pack_id: str, version: str, params: dict | None,
        confirm_token: str, idempotency_key: str, actor: str,
    ) -> dict[str, Any]:
        if not idempotency_key:
            raise AppError(ErrorCode.VALIDATION_ERROR, "idempotency_key is required", 422)
        existing = (
            self.db.query(PackOperationRecord)
            .filter(PackOperationRecord.idempotency_key == idempotency_key)
            .first()
        )
        if existing is not None:
            if (existing.op_type != "install" or existing.tenant_id != tenant_id
                    or existing.to_pack_id != pack_id or existing.to_version != version):
                raise AppError(ErrorCode.IDEMPOTENCY_CONFLICT, "idempotency_key already used for another request", 409)
            return self._serialize_operation(existing)

        tenant = self._load_tenant(tenant_id)
        if self._active_binding(tenant_id) is not None:
            raise AppError(ErrorCode.PACK_ALREADY_BOUND, f"tenant {tenant_id} already has an active pack binding", 409)
        if tenant.status != "provisioning":
            raise AppError(ErrorCode.PACK_TENANT_NOT_PROVISIONING,
                           f"tenant {tenant_id} status is {tenant.status}, expected provisioning", 409)
        if not confirm_token:
            raise AppError(ErrorCode.PACK_CONFIRM_TOKEN_INVALID, "confirm_token is required", 409)
        if params is not None and not isinstance(params, dict):
            raise AppError(ErrorCode.VALIDATION_ERROR, "params must be an object", 422)

        pack = self._load_pack(pack_id, version)
        checksum = pack.manifest_checksum
        preview_op = self._validate_confirm_token(tenant_id, pack_id, version, confirm_token)
        preview_report = dict(preview_op.preview_report or {})
        preview_checksum = (preview_report.get("pack") or {}).get("checksum")
        if preview_checksum != checksum:
            raise AppError(
                ErrorCode.PACK_PREVIEW_STALE, "pack checksum changed since preview", 409,
                details={"preview_checksum": preview_checksum, "current_checksum": checksum},
            )
        matrix = get_capability_matrix(tenant.platform, self.db)
        _, fresh_blockers, _ = evaluate_platform_capabilities(pack.manifest, tenant.platform, matrix)
        if fresh_blockers:
            code = ErrorCode.PACK_INCOMPATIBLE if fresh_blockers[0]["code"] == "PACK_INCOMPATIBLE" else ErrorCode.PLATFORM_CAPABILITY_MISSING
            raise AppError(code, fresh_blockers[0]["message"], 422, details={"blockers": fresh_blockers})
        if preview_report.get("compatible") is False:
            raise AppError(ErrorCode.PACK_PREVIEW_STALE, "preview was not compatible; run a new preview", 409,
                           details={"blockers": preview_report.get("blockers") or []})

        lock_row, lock_owner = self._acquire_lock(tenant_id)
        op_id: int | None = None
        try:
            # Re-check the preview token after acquiring the lock (double-submit race).
            self.db.refresh(preview_op)
            if preview_op.status != "previewed":
                raise AppError(ErrorCode.PACK_CONFIRM_TOKEN_INVALID, "confirm_token has already been used", 409)
            if self._active_binding(tenant_id) is not None:
                raise AppError(ErrorCode.PACK_ALREADY_BOUND, f"tenant {tenant_id} already has an active pack binding", 409)

            definitions = PackRegistryService.get_definitions(pack)
            now = utcnow()
            namespace = f"t{tenant.id}_{pack_id.lower()}"
            run_params = {
                **(preview_report.get("defaults") or {}),
                **(preview_report.get("pack_params") or {}),
                **(params or {}),
            }
            binding = TenantPackBinding(
                tenant_id=tenant.id,
                pack_id=pack_id,
                pack_version=version,
                binding_status="installing",
                resource_namespace=namespace,
                config_snapshot=json_safe({
                    "pack_checksum": checksum,
                    "params": run_params,
                    "defaults": preview_report.get("defaults") or {},
                    "capabilities": preview_report.get("capabilities") or [],
                    "preview_operation_id": preview_op.id,
                }),
                installed_at=now,
            )
            op = PackOperationRecord(
                tenant_id=tenant.id,
                op_type="install",
                from_pack_id=tenant.current_pack_id,
                from_version=tenant.current_pack_version,
                to_pack_id=pack_id,
                to_version=version,
                status="running",
                preview_report=json_safe(preview_report),
                migration_log=[],
                requested_by=actor,
                executed_by=actor,
                confirm_token=None,
                idempotency_key=idempotency_key,
                started_at=now,
            )
            self.db.add(binding)
            self.db.add(op)
            consumed_report = dict(preview_report)
            consumed_report["_consumed_at"] = now.isoformat()
            preview_op.preview_report = json_safe(consumed_report)
            preview_op.status = "approved"
            try:
                self.db.commit()
            except IntegrityError:
                self.db.rollback()
                raced = (
                    self.db.query(PackOperationRecord)
                    .filter(PackOperationRecord.idempotency_key == idempotency_key)
                    .first()
                )
                if raced is not None:
                    return self._serialize_operation(raced)
                raise AppError(ErrorCode.PACK_ALREADY_BOUND, f"tenant {tenant_id} already has an active pack binding", 409)
            self.db.refresh(op)
            self.db.refresh(binding)
            op_id = op.id

            adapter = self._get_adapter(tenant)
            ctx = AdapterContext(
                tenant_id=tenant.id,
                platform=tenant.platform,
                request_id=f"pack-install:{op.id}",
                idempotency_key=idempotency_key,
                audit={"operation_id": op.id, "pack_id": pack_id, "pack_version": version},
            )
            state = _InstallState(
                tenant=tenant, pack_id=pack_id, version=version,
                definitions=definitions, matrix=matrix,
                adapter=adapter, ctx=ctx, namespace=namespace,
            )
            lock_status = "succeeded"
            try:
                await self._run_install_steps(op, state)
                self._append_log(op, "install", "done", assets=len(state.created),
                                 definitions=len(state.definition_keys))
                self.db.commit()
            except Exception as exc:  # noqa: BLE001 - compensated and re-raised
                lock_status = "failed"
                self.db.rollback()
                await self._fail_install(op_id, state, exc, adapter, ctx)
                raise
            finally:
                self._release_lock(lock_row.id, lock_owner, lock_status)
            self.db.expire_all()
            op = self.db.get(PackOperationRecord, op_id)
            return self._serialize_operation(op)
        except Exception:
            # Release the lock if failure happened before the inner execution block.
            if op_id is None:
                self._release_lock(lock_row.id, lock_owner, "failed")
            raise

    def _validate_confirm_token(self, tenant_id: int, pack_id: str, version: str, confirm_token: str) -> PackOperationRecord:
        op = (
            self.db.query(PackOperationRecord)
            .filter(PackOperationRecord.confirm_token == confirm_token)
            .order_by(PackOperationRecord.id.desc())
            .first()
        )
        if op is None:
            raise AppError(ErrorCode.PACK_CONFIRM_TOKEN_INVALID, "confirm_token is invalid", 409)
        if (op.op_type != "install" or op.tenant_id != tenant_id
                or op.to_pack_id != pack_id or op.to_version != version):
            raise AppError(ErrorCode.PACK_CONFIRM_TOKEN_INVALID,
                           "confirm_token does not match tenant/pack/version", 409)
        if op.status != "previewed":
            raise AppError(ErrorCode.PACK_CONFIRM_TOKEN_INVALID, "confirm_token has already been used", 409)
        expires_raw = (op.preview_report or {}).get("_confirm_expires_at")
        if not expires_raw:
            raise AppError(ErrorCode.PACK_CONFIRM_TOKEN_EXPIRED, "confirm_token has no expiry", 409)
        try:
            expires_at = datetime.fromisoformat(expires_raw)
        except (TypeError, ValueError):
            raise AppError(ErrorCode.PACK_CONFIRM_TOKEN_INVALID, "confirm_token expiry is malformed", 409)
        if _as_utc(expires_at) <= utcnow():
            raise AppError(ErrorCode.PACK_CONFIRM_TOKEN_EXPIRED, "confirm_token has expired", 409)
        return op

    async def _run_install_steps(self, op: PackOperationRecord, state: _InstallState) -> None:
        adapter, ctx, definitions = state.adapter, state.ctx, state.definitions
        pack_id = state.pack_id
        entities = [e for e in _list(definitions.get("entities"), "entities") if isinstance(e, dict)]
        roles = [r for r in _list(definitions.get("roles"), "roles") if isinstance(r, dict)]
        forms = [f for f in _list(definitions.get("forms"), "forms") if isinstance(f, dict)]
        automations = [a for a in _list(definitions.get("automations"), "automations") if isinstance(a, dict)]
        dashboards = [d for d in _list(definitions.get("dashboards"), "dashboards") if isinstance(d, dict)]
        agents = [g for g in _list(definitions.get("agents"), "agents") if isinstance(g, dict)]
        dictionaries = [d for d in _list(definitions.get("dictionaries"), "dictionaries") if isinstance(d, dict)]

        # 1. base B tables
        for spec in BASE_TABLE_SPECS:
            ref = await adapter.create_table(ctx, spec)
            state.base_table_refs[spec.key] = ref
            self._record_asset(
                state, "table", spec.key,
                platform_ref={"table_id": ref.table_id, "name": ref.name, "key": spec.key, "kind": "base"},
                checksum=_sha({"key": spec.key, "fields": [f.key for f in spec.fields]}),
                meta={"kind": "base", "fields": len(spec.fields), "label": spec.label},
            )
        self._append_log(op, "base_tables", "done", count=len(BASE_TABLE_SPECS))
        self.db.commit()

        # 2. pack D tables + fields
        fields_created = 0
        for ent in entities:
            ekey = ent["key"]
            label = ent.get("label") or ent.get("name") or ekey
            raw_fields = [f for f in (ent.get("fields") or []) if isinstance(f, dict)]
            field_specs = [self._field_spec(f) for f in raw_fields]
            base_ref = state.base_table_refs.get(ekey) if ekey.startswith("base_") else None
            if base_ref is not None:
                # Pack entity maps onto an already-created universal base table: no duplicate table.
                state.table_refs[ekey] = base_ref
                if field_specs:
                    field_refs = await adapter.create_fields(ctx, base_ref, field_specs)
                    fields_created += self._record_field_assets(
                        state, ekey, base_ref, raw_fields, field_specs, field_refs)
                continue
            table_spec = TableSpec(
                key=ekey, name=platform_table_name(pack_id, ekey), label=label, fields=[],
                meta={"pack_id": pack_id, "entity": ekey, "kind": "pack", "namespace": state.namespace},
            )
            ref = await adapter.create_table(ctx, table_spec)
            state.table_refs[ekey] = ref
            self._record_asset(
                state, "table", ekey,
                platform_ref={"table_id": ref.table_id, "name": ref.name, "key": ekey,
                              "table_key": ekey, "kind": "pack"},
                checksum=_sha(ent),
                meta={"kind": "pack", "label": label, "fields": len(field_specs)},
            )
            if field_specs:
                field_refs = await adapter.create_fields(ctx, ref, field_specs)
                fields_created += self._record_field_assets(
                    state, ekey, ref, raw_fields, field_specs, field_refs)
        self._append_log(op, "pack_tables", "done", tables=len(entities), fields=fields_created)
        self.db.commit()

        # 3. dictionaries via base_dictionary_item records
        dict_ref = state.base_table_refs.get("base_dictionary_item")
        dict_items = 0
        for dictionary in dictionaries:
            dcode = dictionary["code"]
            record_ids: list[str] = []
            if dict_ref is not None:
                for idx, item in enumerate(dictionary.get("items") or []):
                    if not isinstance(item, dict) or not item.get("code"):
                        continue
                    rec = await adapter.create_record(ctx, dict_ref, {
                        "dict_code": dcode,
                        "item_code": item["code"],
                        "item_label": item.get("label") or item["code"],
                        "sort": item.get("sort", idx + 1),
                        "status": "active",
                        "source": "pack",
                        "pack_id": pack_id,
                        "referenced_count": 0,
                    })
                    record_ids.append(str(rec.id))
                    dict_items += 1
            self._record_asset(
                state, "dictionary", dcode,
                platform_ref={"dict_code": dcode, "record_ids": record_ids},
                checksum=_sha(dictionary),
                meta={"items": len(record_ids)},
            )
        self._append_log(op, "dictionaries", "done", dictionaries=len(dictionaries), items=dict_items)
        self.db.commit()

        # 4. roles
        role_specs: list[RoleSpec] = []
        for role in roles:
            rkey = role["key"]
            perms = role.get("permissions")
            perms = list(perms) if isinstance(perms, list) else []
            scope = role.get("data_scope") if isinstance(role.get("data_scope"), dict) else {}
            role_specs.append(RoleSpec(key=rkey, name=role.get("name") or rkey, permissions=perms, data_scope=scope))
            self._record_asset(
                state, "role", rkey,
                platform_ref={"role_code": rkey, "name": role.get("name") or rkey, "archetype": role.get("archetype")},
                checksum=_sha(role),
                meta={"entry": role.get("entry"), "permissions": perms, "data_scope": scope},
            )
            self._record_definition(state, "role", rkey, role)
        self._append_log(op, "roles", "done", count=len(roles))
        self.db.commit()

        # 5. views / forms
        callback_native = form_callback_level(state.matrix) in ("native", "workaround")
        hosted_count = 0
        for form in forms:
            fkey = form["key"]
            entity = form.get("entity")
            table_ref = state.table_refs.get(entity)
            if table_ref is None:
                raise PlatformError(code="VALIDATION_ERROR",
                                    message=f"form {fkey} references unknown entity {entity!r}", raw_status=400)
            name = form.get("name") or fkey
            requires_sv = bool(form.get("requires_server_validation"))
            hosted = requires_sv or not callback_native
            if hosted:
                hosted_count += 1
            raw_form_fields = form.get("fields") or []
            form_field_keys = [
                f if isinstance(f, str) else (f.get("key") if isinstance(f, dict) else None)
                for f in (raw_form_fields if isinstance(raw_form_fields, list) else [])
            ]
            form_field_keys = [k for k in form_field_keys if isinstance(k, str)]
            view_ref = _as_ref_dict(await adapter.create_view(ctx, table_ref, ViewSpec(
                key=fkey, table_key=entity, name=name,
                config={"pack_id": pack_id, "form": True, "roles": form.get("roles") or [], "hosted": hosted},
            )))
            self._record_asset(
                state, "view", fkey, platform_ref=view_ref, checksum=_sha(form),
                meta={"entity": entity, "hosted": hosted},
            )
            form_ref = _as_ref_dict(await adapter.create_form(ctx, table_ref, FormSpec(
                key=fkey, table_key=entity, name=name, fields=form_field_keys,
                config={
                    "pack_id": pack_id, "action": form.get("action"),
                    "roles": form.get("roles") or [], "required": form.get("required") or [],
                    "requires_server_validation": requires_sv, "hosted": hosted,
                    "meta": form.get("meta") or {},
                },
            )))
            self._record_asset(
                state, "form", fkey, platform_ref=form_ref, checksum=_sha(form),
                meta={"entity": entity, "hosted": hosted,
                      "requires_server_validation": requires_sv, "action": form.get("action")},
            )
            self._record_definition(state, "form", fkey, {**form, "key": fkey, "hosted": hosted})
        self._append_log(op, "forms_views", "done", forms=len(forms), views=len(forms), hosted=hosted_count)
        self.db.commit()

        # 6. permissions per pack table
        if role_specs and state.table_refs:
            for ekey, ref in state.table_refs.items():
                await adapter.set_permissions(ctx, {"table_id": ref.table_id, "table_key": ekey,
                                                    "key": ekey, "name": ref.name}, role_specs)
                self._record_asset(
                    state, "permission", ekey,
                    platform_ref={"table_id": ref.table_id, "key": ekey,
                                  "roles": [r.key for r in role_specs]},
                    checksum=_sha({"roles": [r.key for r in role_specs], "entity": ekey}),
                    meta={"roles": len(role_specs)},
                )
        self._append_log(op, "permissions", "done", tables=len(state.table_refs), roles=len(role_specs))
        self.db.commit()

        # 7. automations (native or service scheduler fallback)
        auto_level = automation_capability_level(state.matrix)
        auto_native_capable = auto_level in ("native", "workaround")
        platform_autos = 0
        service_autos = 0
        for auto in automations:
            akey = auto["key"]
            name = auto.get("name") or akey
            owner = "service"
            ref: dict[str, Any]
            if auto_native_capable:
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
                    ref = _as_ref_dict(await adapter.create_automation(ctx, spec))
                    owner = "platform"
                except (PlatformError, NotImplementedError) as exc:
                    ref = {"source": "service_scheduler", "rule_key": akey, "fallback_reason": str(exc)}
            else:
                ref = {"source": "service_scheduler", "rule_key": akey,
                       "fallback_reason": f"automation.native={auto_level or 'missing'} on {state.tenant.platform}"}
            if owner == "platform":
                platform_autos += 1
            else:
                service_autos += 1
            self._record_asset(
                state, "automation", akey, platform_ref=ref, checksum=_sha(auto),
                meta={"trigger_owner": owner, "name": name,
                      "notify_roles": auto.get("notify_roles") or [],
                      "capabilities": auto.get("capabilities") or []},
            )
            self._record_definition(state, "automation", akey, {**auto, "key": akey, "trigger_owner": owner, "platform_ref": ref})
        self._append_log(op, "automations", "done", platform=platform_autos, service=service_autos)
        self.db.commit()

        # 8. dashboards (native or service read-only fallback)
        dash_level = dashboard_capability_level(state.matrix)
        dash_native_capable = dash_level in ("native", "workaround")
        native_dash = 0
        for dash in dashboards:
            dkey = dash["key"]
            name = dash.get("name") or dkey
            mode = "service_fallback"
            ref: dict[str, Any]
            if dash_native_capable:
                try:
                    ref = _as_ref_dict(await adapter.create_dashboard(ctx, DashboardSpec(
                        key=dkey, name=name,
                        config={"pack_id": pack_id, "namespace": state.namespace, "widgets": dash.get("widgets") or []},
                    )))
                    mode = "native"
                except (PlatformError, NotImplementedError) as exc:
                    ref = {"source": "service_dashboard", "key": dkey, "fallback_reason": str(exc)}
            else:
                ref = {"source": "service_dashboard", "key": dkey,
                       "fallback_reason": f"dashboard={dash_level or 'missing'} on {state.tenant.platform}"}
            if mode == "native":
                native_dash += 1
            self._record_asset(
                state, "dashboard", dkey, platform_ref=ref, checksum=_sha(dash),
                meta={"mode": mode, "name": name},
            )
            self._record_definition(state, "dashboard", dkey, {**dash, "key": dkey, "mode": mode, "platform_ref": ref})
        self._append_log(op, "dashboards", "done", native=native_dash, service=len(dashboards) - native_dash)
        self.db.commit()

        # 9. agents (service runtime config only)
        for agent in agents:
            gkey = agent["key"]
            self._record_asset(
                state, "agent", gkey,
                platform_ref={"runtime": "service", "key": gkey},
                checksum=_sha(agent),
                meta={"name": agent.get("name") or gkey,
                      "triggers": agent.get("triggers") or [],
                      "write_tools": agent.get("write_tools") or []},
            )
            self._record_definition(state, "agent", gkey, agent)
        self._append_log(op, "agents", "done", count=len(agents))
        self.db.commit()

        # 10. remaining installed definitions: states + poka_yoke (+ coding rules not cached)
        state_doc = definitions.get("states")
        if isinstance(state_doc, dict):
            state_code = state_doc.get("entity") or (op.preview_report or {}).get("pack", {}).get("pack_id")
            manifest = self._pack_manifest_for(op)
            main_entity = ((manifest or {}).get("main_object") or {}).get("entity")
            self._record_definition(state, "state", state_doc.get("entity") or main_entity or str(state_code), state_doc)
        for rule in _list(definitions.get("poka_yoke"), "poka_yoke"):
            if isinstance(rule, dict) and rule.get("key"):
                self._record_definition(state, "poka_yoke", rule["key"], rule)
        self._append_log(op, "definitions", "done", count=len(state.definition_keys))
        self.db.commit()

    def _pack_manifest_for(self, op: PackOperationRecord) -> dict[str, Any]:
        if op.id is None:
            return {}
        op_row = self.db.get(PackOperationRecord, op.id)
        if op_row is None:
            return {}
        preview = op_row.preview_report or {}
        pack = preview.get("pack") or {}
        if pack.get("pack_id") and pack.get("version"):
            row = (
                self.db.query(PackRegistry)
                .filter(PackRegistry.pack_id == pack["pack_id"], PackRegistry.version == pack["version"])
                .first()
            )
            if row is not None:
                return row.manifest or {}
        return {}

    def _record_field_assets(self, state: _InstallState, ekey: str, table_ref: TableRef,
                             raw_fields: list[dict[str, Any]], field_specs: list[FieldSpec],
                             field_refs: Any) -> int:
        for spec in field_specs:
            fref = field_refs.get(spec.key) if isinstance(field_refs, dict) else None
            fid = fref.field_id if hasattr(fref, "field_id") else (fref or {}).get("field_id")
            fname = fref.name if hasattr(fref, "name") else (fref or {}).get("name", spec.label)
            raw_field = next((f for f in raw_fields if f.get("key") == spec.key), {})
            self._record_asset(
                state, "field", f"{ekey}.{spec.key}",
                platform_ref={
                    "table_id": table_ref.table_id, "table_key": ekey,
                    "field_id": fid, "key": spec.key, "name": fname,
                },
                checksum=_sha(raw_field),
                meta={"type": spec.type, "required": spec.required,
                      "unique": bool(raw_field.get("unique")), "ref": raw_field.get("ref")},
            )
        return len(field_specs)

    @staticmethod
    def _field_spec(field_doc: dict[str, Any]) -> FieldSpec:
        meta = dict(field_doc.get("meta") or {}) if isinstance(field_doc.get("meta"), dict) else {}
        if field_doc.get("unique"):
            meta["unique"] = True
        if field_doc.get("ref"):
            meta["ref"] = field_doc["ref"]
        options = field_doc.get("options")
        return FieldSpec(
            key=field_doc["key"],
            label=field_doc.get("label") or field_doc.get("name") or field_doc["key"],
            type=field_doc.get("type") or "string",
            required=bool(field_doc.get("required")),
            options=list(options) if isinstance(options, list) else [],
            meta=meta,
        )

    def _record_asset(self, state: _InstallState, asset_type: str, asset_key: str,
                      platform_ref: dict[str, Any] | None, checksum: str | None,
                      meta: dict[str, Any] | None) -> None:
        ref = json_safe(platform_ref or {})
        meta_doc = json_safe(meta or {})
        row = PackInstalledAsset(
            tenant_id=state.tenant.id,
            pack_id=state.pack_id,
            pack_version=state.version,
            asset_type=asset_type,
            asset_key=asset_key,
            platform_ref=ref,
            checksum=checksum,
            meta=meta_doc,
            status="active",
        )
        self.db.add(row)
        state.created.append({
            "asset_type": asset_type,
            "asset_key": asset_key,
            "platform_ref": ref,
            "meta": meta_doc,
        })

    def _record_definition(self, state: _InstallState, def_type: str, code: str, body: dict[str, Any]) -> None:
        body_doc = json_safe(body)
        checksum = _sha(body_doc)
        row = (
            self.db.query(PackInstalledDefinition)
            .filter(
                PackInstalledDefinition.tenant_id == state.tenant.id,
                PackInstalledDefinition.def_type == def_type,
                PackInstalledDefinition.code == code,
            )
            .first()
        )
        if row is None:
            row = PackInstalledDefinition(
                tenant_id=state.tenant.id, pack_id=state.pack_id, pack_version=state.version,
                def_type=def_type, code=code, body_json=body_doc, checksum=checksum,
            )
            self.db.add(row)
        else:
            row.pack_id = state.pack_id
            row.pack_version = state.version
            row.body_json = body_doc
            row.checksum = checksum
        state.definition_keys.append((def_type, code))

    @staticmethod
    def _append_log(op: PackOperationRecord, step: str, status: str, **extra: Any) -> None:
        log = list(op.migration_log or [])
        entry = {"step": step, "status": status, **extra}
        log.append(json_safe(entry))
        op.migration_log = log

    # --- compensation / failure -------------------------------------------
    async def _compensate(self, adapter: Any, ctx: AdapterContext, created: list[dict[str, Any]]) -> tuple[list[dict], list[dict]]:
        deleted: list[dict[str, Any]] = []
        orphans: list[dict[str, Any]] = []
        for asset in reversed(created):
            atype = asset["asset_type"]
            akey = asset["asset_key"]
            ref = asset.get("platform_ref") or {}
            meta = asset.get("meta") or {}
            if atype in PROTECTED_COMPENSATION_TYPES:
                deleted.append({"asset_type": atype, "asset_key": akey})
                continue
            if atype == "automation" and meta.get("trigger_owner") != "platform":
                deleted.append({"asset_type": atype, "asset_key": akey})
                continue
            if atype == "dashboard" and meta.get("mode") != "native":
                deleted.append({"asset_type": atype, "asset_key": akey})
                continue
            try:
                await adapter.delete_asset(ctx, atype, ref)
                deleted.append({"asset_type": atype, "asset_key": akey})
            except Exception as exc:  # noqa: BLE001 - orphans are recorded
                if atype == "table" and hasattr(adapter, "delete_table"):
                    try:
                        await adapter.delete_table(ctx, TableRef(
                            table_id=str(ref.get("table_id") or ""),
                            name=str(ref.get("name") or ""),
                            key=str(ref.get("key") or akey),
                        ))
                        deleted.append({"asset_type": atype, "asset_key": akey})
                        continue
                    except Exception as exc2:  # noqa: BLE001
                        exc = exc2
                orphans.append({
                    "asset_type": atype,
                    "asset_key": akey,
                    "platform_ref": ref,
                    "error": str(exc),
                })
        return deleted, orphans

    async def _fail_install(self, op_id: int, state: _InstallState, exc: Exception,
                            adapter: Any, ctx: AdapterContext) -> None:
        deleted, orphans = await self._compensate(adapter, ctx, state.created)
        orphan_keys = {(o["asset_type"], o["asset_key"]) for o in orphans}

        assets = (
            self.db.query(PackInstalledAsset)
            .filter(
                PackInstalledAsset.tenant_id == state.tenant.id,
                PackInstalledAsset.pack_id == state.pack_id,
                PackInstalledAsset.pack_version == state.version,
            )
            .all()
        )
        for asset in assets:
            akey = (asset.asset_type, asset.asset_key)
            if akey in orphan_keys:
                asset.status = "orphan"
                asset.meta = {**(asset.meta or {}), "orphan": True}
            else:
                self.db.delete(asset)
        defs = (
            self.db.query(PackInstalledDefinition)
            .filter(
                PackInstalledDefinition.tenant_id == state.tenant.id,
                PackInstalledDefinition.pack_id == state.pack_id,
                PackInstalledDefinition.pack_version == state.version,
            )
            .all()
        )
        for row in defs:
            self.db.delete(row)
        bindings = (
            self.db.query(TenantPackBinding)
            .filter(
                TenantPackBinding.tenant_id == state.tenant.id,
                TenantPackBinding.pack_id == state.pack_id,
                TenantPackBinding.pack_version == state.version,
                TenantPackBinding.binding_status == "installing",
            )
            .all()
        )
        for binding in bindings:
            self.db.delete(binding)

        op = self.db.get(PackOperationRecord, op_id)
        if op is not None:
            log = list(op.migration_log or [])
            log.append({"step": "install", "status": "failed", "error": str(exc), "error_type": type(exc).__name__})
            log.append({
                "step": "compensate",
                "status": "partial" if orphans else "done",
                "deleted": len(deleted),
                "orphans": orphans,
            })
            op.migration_log = json_safe(log)
            op.status = "failed"
            op.error_message = f"{type(exc).__name__}: {exc}"
            op.finished_at = utcnow()
        self.db.add(RuntimeAuditLog(
            tenant_id=state.tenant.id,
            actor_type="system",
            actor_id=state.ctx.audit.get("actor") or "pack-engine",
            action="pack.install",
            object_type="pack_operation_record",
            object_id=str(op_id),
            after_json=json_safe({"operation_id": op_id, "deleted": len(deleted), "orphans": len(orphans)}),
            pack_id=state.pack_id,
            pack_version=state.version,
            result="failed",
            reason=str(exc),
        ))
        self.db.commit()

        if orphans:
            raise AppError(
                ErrorCode.PACK_INSTALL_PARTIAL_FAILED,
                "pack install failed and compensation left orphaned platform resources",
                500,
                details={"operation_id": op_id, "orphans": orphans, "cause": str(exc)},
            ) from exc
        if isinstance(exc, AppError):
            exc.details = {**(exc.details or {}), "operation_id": op_id}
            raise exc
        raise AppError(
            ErrorCode.PLATFORM_OPERATION_FAILED, f"pack install failed: {exc}", 502,
            details={"operation_id": op_id, "cause": type(exc).__name__},
        ) from exc

    # --- locking -----------------------------------------------------------
    def _acquire_lock(self, tenant_id: int) -> tuple[JobRunState, str]:
        job_key = f"pack:tenant:{tenant_id}"
        lock_key = f"lock:{job_key}"
        now = utcnow()
        owner = f"pack-engine:{uuid.uuid4().hex[:12]}"
        expires = now + timedelta(seconds=get_settings().lock_timeout_seconds)
        free = or_(
            JobRunState.lock_owner.is_(None),
            JobRunState.lock_expires_at.is_(None),
            JobRunState.lock_expires_at <= now,
        )
        for _ in range(3):
            row = (
                self.db.query(JobRunState)
                .filter(JobRunState.job_key == job_key)
                .order_by(JobRunState.id.desc())
                .first()
            )
            if row is not None:
                row_id = row.id
                with self.db.no_autoflush:
                    claimed = (
                        self.db.query(JobRunState)
                        .filter(JobRunState.id == row_id, free)
                        .update({
                            JobRunState.tenant_id: tenant_id,
                            JobRunState.run_id: uuid.uuid4().hex,
                            JobRunState.lock_owner: owner,
                            JobRunState.lock_expires_at: expires,
                            JobRunState.status: "running",
                            JobRunState.last_run_at: now,
                            JobRunState.error: None,
                        }, synchronize_session=False)
                    )
                if claimed:
                    self.db.commit()
                    locked = (
                        self.db.query(JobRunState)
                        .filter(JobRunState.id == row_id)
                        .populate_existing()
                        .one()
                    )
                    return locked, owner
                self.db.rollback()
                current = (
                    self.db.query(JobRunState)
                    .filter(JobRunState.id == row_id)
                    .populate_existing()
                    .first()
                )
                if current is not None and current.lock_owner and current.lock_expires_at \
                        and _as_utc(current.lock_expires_at) > now:
                    raise AppError(
                        ErrorCode.PACK_LOCK_TIMEOUT,
                        f"tenant {tenant_id} pack operation locked by {current.lock_owner}", 409,
                        details={
                            "lock_owner": current.lock_owner,
                            "lock_expires_at": _iso(current.lock_expires_at),
                        },
                    )
                continue
            row = JobRunState(
                tenant_id=tenant_id, job_key=job_key, run_id=uuid.uuid4().hex,
                idempotency_key=lock_key,
                lock_owner=owner, lock_expires_at=expires, status="running",
                last_run_at=now, payload_summary={"operation": "pack_install"},
            )
            self.db.add(row)
            try:
                self.db.commit()
            except IntegrityError:
                self.db.rollback()
                continue
            self.db.refresh(row)
            return row, owner
        raise AppError(
            ErrorCode.PACK_LOCK_TIMEOUT,
            f"tenant {tenant_id} pack operation lock contention", 409,
        )

    def _release_lock(self, row_id: int | None, owner: str, status: str | None = None) -> None:
        if row_id is None:
            return
        try:
            row = self.db.get(JobRunState, row_id)
            if row is not None and row.lock_owner == owner:
                row.lock_owner = None
                row.lock_expires_at = None
                if status:
                    row.status = status
                self.db.commit()
        except Exception:  # noqa: BLE001 - lock release must not mask install result
            self.db.rollback()

    # --- operation reports / health ---------------------------------------
    def _load_operation(self, operation_id: int) -> PackOperationRecord:
        op = self.db.get(PackOperationRecord, operation_id)
        if op is None:
            raise AppError(ErrorCode.NOT_FOUND, f"operation {operation_id} not found", 404)
        return op

    async def get_operation(self, operation_id: int) -> dict[str, Any]:
        return self._serialize_operation(self._load_operation(operation_id))

    def _serialize_operation(self, op: PackOperationRecord, binding: TenantPackBinding | None = None) -> dict[str, Any]:
        if binding is None and op.tenant_id is not None:
            q = self.db.query(TenantPackBinding).filter(TenantPackBinding.tenant_id == op.tenant_id)
            binding = (
                q.filter(TenantPackBinding.pack_id == op.to_pack_id,
                         TenantPackBinding.pack_version == op.to_version)
                .order_by(TenantPackBinding.id.desc())
                .first()
            )
            if binding is None:
                binding = q.order_by(TenantPackBinding.id.desc()).first()
        assets_count = (
            self.db.query(PackInstalledAsset)
            .filter(
                PackInstalledAsset.tenant_id == op.tenant_id,
                PackInstalledAsset.pack_id == op.to_pack_id,
                PackInstalledAsset.pack_version == op.to_version,
                PackInstalledAsset.status == "active",
            )
            .count()
        )
        defs_count = (
            self.db.query(PackInstalledDefinition)
            .filter(
                PackInstalledDefinition.tenant_id == op.tenant_id,
                PackInstalledDefinition.pack_id == op.to_pack_id,
                PackInstalledDefinition.pack_version == op.to_version,
            )
            .count()
        )
        return {
            "operation_id": op.id,
            "id": op.id,
            "tenant_id": op.tenant_id,
            "op_type": op.op_type,
            "from_pack_id": op.from_pack_id,
            "from_version": op.from_version,
            "pack_id": op.to_pack_id,
            "version": op.to_version,
            "to_pack_id": op.to_pack_id,
            "to_version": op.to_version,
            "pack": {"pack_id": op.to_pack_id, "version": op.to_version},
            "status": op.status,
            "requested_by": op.requested_by,
            "executed_by": op.executed_by,
            "preview_report": op.preview_report,
            "migration_log": op.migration_log or [],
            "error_message": op.error_message,
            "idempotency_key": op.idempotency_key,
            "rollback_point": op.rollback_point,
            "started_at": _iso(op.started_at),
            "finished_at": _iso(op.finished_at),
            "created_at": _iso(op.created_at),
            "updated_at": _iso(op.updated_at),
            "binding": self._serialize_binding(binding),
            "assets_count": assets_count,
            "definitions_count": defs_count,
        }

    async def operation_health(self, operation_id: int) -> dict[str, Any]:
        op = self._load_operation(operation_id)
        issues: list[dict[str, Any]] = []
        partial_errors: list[dict[str, Any]] = []
        tenant = self.db.get(Tenant, op.tenant_id) if op.tenant_id is not None else None
        binding = None
        if op.tenant_id is not None:
            binding = (
                self.db.query(TenantPackBinding)
                .filter(
                    TenantPackBinding.tenant_id == op.tenant_id,
                    TenantPackBinding.pack_id == op.to_pack_id,
                    TenantPackBinding.pack_version == op.to_version,
                )
                .order_by(TenantPackBinding.id.desc())
                .first()
            )
        if tenant is None:
            issues.append({"code": "TENANT_MISSING", "message": f"tenant {op.tenant_id} not found"})
        if binding is None:
            issues.append({"code": "BINDING_MISSING", "message": "tenant pack binding not found"})
        elif binding.binding_status not in ("installing", "active"):
            issues.append({"code": "BINDING_STATE_INVALID",
                           "message": f"binding status is {binding.binding_status}"})

        assets = (
            self.db.query(PackInstalledAsset)
            .filter(
                PackInstalledAsset.tenant_id == op.tenant_id,
                PackInstalledAsset.pack_id == op.to_pack_id,
                PackInstalledAsset.pack_version == op.to_version,
                PackInstalledAsset.status == "active",
            )
            .all()
        )
        if not assets:
            issues.append({"code": "ASSETS_MISSING", "message": "no installed assets recorded"})
        for asset in assets:
            if not isinstance(asset.platform_ref, dict) or not asset.platform_ref:
                issues.append({"code": "ASSET_REF_MISSING", "asset": f"{asset.asset_type}:{asset.asset_key}",
                               "message": "platform_ref is missing"})

        defs = (
            self.db.query(PackInstalledDefinition)
            .filter(
                PackInstalledDefinition.tenant_id == op.tenant_id,
                PackInstalledDefinition.pack_id == op.to_pack_id,
                PackInstalledDefinition.pack_version == op.to_version,
            )
            .all()
        )
        form_assets = [asset for asset in assets if asset.asset_type == "form"]
        if not defs and (op.op_type == "install" or form_assets):
            issues.append({"code": "DEFINITIONS_MISSING", "message": "no installed definitions cached"})
        for row in defs:
            if not isinstance(row.body_json, dict):
                issues.append({"code": "DEFINITION_UNLOADABLE", "asset": f"{row.def_type}:{row.code}",
                               "message": "definition body is not an object"})
            elif row.checksum != _sha(row.body_json):
                issues.append({"code": "DEFINITION_CHECKSUM_MISMATCH", "asset": f"{row.def_type}:{row.code}",
                               "message": "installed definition checksum does not match body"})

        # trigger_owner uniqueness for automations
        auto_defs = {row.code: (row.body_json or {}) for row in defs if row.def_type == "automation"}
        auto_assets = {asset.asset_key: asset for asset in assets if asset.asset_type == "automation"}
        seen_platform_ids: dict[str, str] = {}
        for code, body in auto_defs.items():
            owner = body.get("trigger_owner")
            if owner not in ("platform", "service"):
                issues.append({"code": "TRIGGER_OWNER_INVALID", "asset": f"automation:{code}",
                               "message": f"trigger_owner {owner!r} is invalid"})
            asset = auto_assets.get(code)
            if asset is None:
                issues.append({"code": "AUTOMATION_ASSET_MISSING", "asset": f"automation:{code}",
                               "message": "automation definition has no installed asset"})
                continue
            asset_owner = (asset.meta or {}).get("trigger_owner")
            if asset_owner != owner:
                issues.append({"code": "TRIGGER_OWNER_MISMATCH", "asset": f"automation:{code}",
                               "message": f"asset trigger_owner {asset_owner!r} != definition {owner!r}"})
            if owner == "platform":
                auto_id = (asset.platform_ref or {}).get("automation_id")
                if not auto_id:
                    issues.append({"code": "AUTOMATION_REF_MISSING", "asset": f"automation:{code}",
                                   "message": "native automation missing automation_id"})
                elif auto_id in seen_platform_ids:
                    issues.append({"code": "DUPLICATE_TRIGGER_OWNER", "asset": f"automation:{code}",
                                   "message": f"platform automation id {auto_id} shared with {seen_platform_ids[auto_id]}"})
                else:
                    seen_platform_ids[auto_id] = code
        for code in auto_assets:
            if code not in auto_defs:
                issues.append({"code": "AUTOMATION_DEFINITION_MISSING", "asset": f"automation:{code}",
                               "message": "automation asset has no installed definition"})

        checked_assets = len(assets)
        if tenant is not None:
            try:
                adapter = self._get_adapter(tenant)
            except Exception as exc:  # noqa: BLE001
                adapter = None
                issues.append({"code": "ADAPTER_UNAVAILABLE", "message": str(exc)})
            if adapter is not None:
                ctx = AdapterContext(tenant_id=tenant.id, platform=tenant.platform,
                                     request_id=f"pack-health:{op.id}")
                inspect = None
                inspector = getattr(adapter, "inspect_assets", None)
                if callable(inspector):
                    try:
                        inspect = await inspect_adapter_assets(adapter, ctx)
                    except Exception as exc:  # noqa: BLE001
                        issues.append({"code": "ADAPTER_INSPECTION_FAILED", "message": str(exc)})
                    else:
                        partial_errors = inspection_snapshot_errors(inspect)
                        if partial_errors:
                            issues.append(inspection_partial_issue(partial_errors))
                if isinstance(inspect, dict):
                    self._check_assets_against_inspection(assets, inspect, issues)
                else:
                    for asset in assets:
                        if asset.asset_type != "table":
                            continue
                        ref = asset.platform_ref or {}
                        try:
                            await adapter.list_records(ctx, TableRef(
                                table_id=str(ref.get("table_id") or ""),
                                name=str(ref.get("name") or ""),
                                key=str(ref.get("key") or asset.asset_key),
                            ), QuerySpec(limit=1))
                        except Exception as exc:  # noqa: BLE001
                            issues.append({"code": "ASSET_UNREACHABLE", "asset": f"table:{asset.asset_key}",
                                           "message": str(exc)})

        result = {
            "ok": not any(issue.get("severity") != "warning" for issue in issues),
            "issues": issues,
            "partial": bool(partial_errors),
            "inspection_errors": partial_errors,
            "checked_assets": checked_assets,
            "operation_id": op.id,
            "tenant_id": op.tenant_id,
            "pack_id": op.to_pack_id,
            "version": op.to_version,
            "binding_status": binding.binding_status if binding else None,
            "assets_count": len(assets),
            "definitions_count": len(defs),
        }
        log = list(op.migration_log or [])
        log.append(json_safe({
            "step": "health_check", "status": "ok" if result["ok"] else "failed",
            "issues": issues, "checked_assets": checked_assets, "at": utcnow().isoformat(),
        }))
        op.migration_log = log
        if isinstance(op.preview_report, dict):
            preview = dict(op.preview_report)
            preview["_last_health"] = json_safe(result)
            op.preview_report = preview
        self.db.commit()
        return result

    @staticmethod
    def _check_assets_against_inspection(assets: list[PackInstalledAsset], inspect: dict[str, Any],
                                         issues: list[dict[str, Any]]) -> None:
        tables = inspect.get("tables") or {}
        views = inspect.get("views") or {}
        forms = inspect.get("forms") or {}
        permissions = inspect.get("permissions") or {}
        automations = inspect.get("automations") or {}
        dashboards = inspect.get("dashboards") or {}

        def _table_row(ref: dict[str, Any]) -> dict[str, Any] | None:
            tid = ref.get("table_id") or ref.get("id")
            if tid is not None and str(tid) in tables:
                return tables[str(tid)]
            for table in tables.values():
                if table.get("key") == (ref.get("table_key") or ref.get("key")) or \
                        table.get("name") == ref.get("name"):
                    return table
            return None

        partial_sections = {str(item.get("section") or "")
                            for item in inspection_snapshot_errors(inspect)}
        for asset in assets:
            ref = asset.platform_ref or {}
            atype, akey = asset.asset_type, asset.asset_key
            if any(section in partial_sections
                   for section in _INSPECTION_SECTION_BY_ASSET.get(atype, ())):
                continue
            missing = False
            if atype == "table":
                missing = _table_row(ref) is None
            elif atype == "field":
                table = _table_row(ref)
                missing = True
                if table is not None:
                    fields = table.get("fields") or {}
                    values = list(fields.values()) if isinstance(fields, dict) else list(fields)
                    fid = ref.get("field_id") or ref.get("id")
                    fname = ref.get("name") or ref.get("label")
                    fkey = ref.get("key") or akey.split(".")[-1]
                    if fid is not None:
                        fid = str(fid)
                        if isinstance(fields, dict) and fid in fields:
                            missing = False
                        elif any(isinstance(f, dict) and str(f.get("field_id") or f.get("id") or "") == fid
                                 for f in values):
                            missing = False
                    if missing and fname:
                        if any(isinstance(f, dict) and fname in (f.get("name"), f.get("label"))
                               for f in values):
                            missing = False
                    if missing:
                        if isinstance(fields, dict) and fkey in fields:
                            missing = False
                        else:
                            missing = not any(
                                isinstance(f, dict) and f.get("key") == fkey for f in values
                            )
            elif atype == "view":
                vid = str(ref.get("view_id") or ref.get("id") or "")
                missing = vid not in views and not any(v.get("key") == (ref.get("key") or akey) for v in views.values())
            elif atype == "form":
                fid = str(ref.get("form_id") or ref.get("id") or "")
                missing = fid not in forms and not any(f.get("key") == (ref.get("key") or akey) for f in forms.values())
            elif atype == "permission":
                rid = str(ref.get("table_id") or ref.get("id") or ref.get("key") or "")
                missing = rid not in permissions and akey not in permissions
            elif atype == "automation":
                if (asset.meta or {}).get("trigger_owner") == "platform":
                    aid = str(ref.get("automation_id") or ref.get("id") or "")
                    missing = aid not in automations
            elif atype == "dashboard":
                if (asset.meta or {}).get("mode") == "native":
                    did = str(ref.get("dashboard_id") or ref.get("id") or "")
                    missing = did not in dashboards
            if missing:
                issues.append({
                    "code": "ASSET_MISSING_ON_PLATFORM",
                    "asset": f"{atype}:{akey}",
                    "message": f"{atype} {akey} was not found during adapter inspection",
                })

    # --- activation --------------------------------------------------------
    async def activate(self, tenant_id: int, operation_id: int, actor: str) -> dict[str, Any]:
        op = self._load_operation(operation_id)
        if op.tenant_id != tenant_id:
            raise AppError(ErrorCode.FORBIDDEN, "operation does not belong to tenant", 403)
        if op.op_type != "install":
            raise AppError(ErrorCode.VALIDATION_ERROR, "only install operations can be activated", 422)
        if op.status == "succeeded":
            tenant = self.db.get(Tenant, tenant_id)
            binding = (
                self.db.query(TenantPackBinding)
                .filter(TenantPackBinding.tenant_id == tenant_id,
                        TenantPackBinding.pack_id == op.to_pack_id,
                        TenantPackBinding.pack_version == op.to_version,
                        TenantPackBinding.binding_status == "active")
                .first()
            )
            if binding is not None:
                report = self._serialize_operation(op, binding)
                report["activated"] = True
                report["tenant_status"] = tenant.status if tenant else None
                return report
        if op.status != "running":
            raise AppError(ErrorCode.VALIDATION_ERROR, f"operation status is {op.status}, expected running", 409)
        binding = (
            self.db.query(TenantPackBinding)
            .filter(
                TenantPackBinding.tenant_id == tenant_id,
                TenantPackBinding.pack_id == op.to_pack_id,
                TenantPackBinding.pack_version == op.to_version,
                TenantPackBinding.binding_status == "installing",
            )
            .order_by(TenantPackBinding.id.desc())
            .first()
        )
        if binding is None:
            raise AppError(ErrorCode.CONFLICT, "installing binding not found for operation", 409)

        health = await self.operation_health(operation_id)
        if not health["ok"]:
            raise AppError(
                ErrorCode.PLATFORM_OPERATION_FAILED, "pre-activation health check failed", 422,
                details={"health": health},
            )

        tenant = self._load_tenant(tenant_id)
        now = utcnow()
        binding.binding_status = "active"
        binding.activated_at = now
        if binding.installed_at is None:
            binding.installed_at = now
        tenant.status = "active"
        tenant.current_pack_id = op.to_pack_id
        tenant.current_pack_version = op.to_version
        op = self._load_operation(operation_id)
        op.status = "succeeded"
        op.finished_at = now
        op.executed_by = actor or op.executed_by
        self._append_log(op, "activate", "done", actor=actor)
        self.db.add(RuntimeAuditLog(
            tenant_id=tenant.id,
            actor_type="human",
            actor_id=actor or "console",
            action="pack.activate",
            object_type="tenant_pack_binding",
            object_id=str(binding.id),
            after_json={"pack_id": op.to_pack_id, "version": op.to_version,
                        "binding_status": "active", "tenant_status": "active"},
            pack_id=op.to_pack_id,
            pack_version=op.to_version,
            result="ok",
        ))
        self.db.commit()
        self.db.refresh(op)
        report = self._serialize_operation(op, binding)
        report["activated"] = True
        report["tenant_status"] = tenant.status
        report["health"] = health
        return report

    # --- tenant health / rollback -----------------------------------------
    async def health(self, tenant_id: int) -> dict[str, Any]:
        tenant = self._load_tenant(tenant_id)
        binding = (
            self.db.query(TenantPackBinding)
            .filter(TenantPackBinding.tenant_id == tenant_id,
                    TenantPackBinding.binding_status.in_(ACTIVE_BINDING_STATUSES))
            .order_by(TenantPackBinding.id.desc())
            .first()
        )
        if binding is None:
            binding = (
                self.db.query(TenantPackBinding)
                .filter(TenantPackBinding.tenant_id == tenant_id)
                .order_by(TenantPackBinding.id.desc())
                .first()
            )
        if binding is None:
            return {
                "tenant_id": tenant.id, "tenant_status": tenant.status,
                "binding": None, "ok": False, "partial": False, "inspection_errors": [],
                "issues": [{"code": "BINDING_MISSING", "message": "tenant has no pack binding"}],
                "assets": 0, "checked_assets": 0, "health": None,
            }
        assets_count = (
            self.db.query(PackInstalledAsset)
            .filter(PackInstalledAsset.tenant_id == tenant_id,
                    PackInstalledAsset.pack_id == binding.pack_id,
                    PackInstalledAsset.pack_version == binding.pack_version,
                    PackInstalledAsset.status == "active")
            .count()
        )
        op = (
            self.db.query(PackOperationRecord)
            .filter(
                PackOperationRecord.tenant_id == tenant_id,
                PackOperationRecord.op_type.in_(("install", "wecom_takeover")),
                PackOperationRecord.to_pack_id == binding.pack_id,
                PackOperationRecord.to_version == binding.pack_version,
                PackOperationRecord.status.in_(("running", "succeeded")),
            )
            .order_by(PackOperationRecord.id.desc())
            .first()
        )
        if op is not None:
            health_report = await self.operation_health(op.id)
            issues = health_report["issues"]
            ok = health_report["ok"]
            checked = health_report["checked_assets"]
        else:
            issues = []
            checked = assets_count
            if assets_count == 0:
                issues.append({"code": "ASSETS_MISSING", "message": "no installed assets recorded"})
            ok = not issues
            health_report = {"ok": ok, "issues": issues, "checked_assets": checked,
                             "partial": False, "inspection_errors": []}
        partial_errors = health_report.get("inspection_errors") or []
        return {
            "tenant_id": tenant.id,
            "tenant_status": tenant.status,
            "pack_id": binding.pack_id,
            "version": binding.pack_version,
            "binding": self._serialize_binding(binding),
            "ok": ok,
            "partial": bool(health_report.get("partial")),
            "inspection_errors": partial_errors,
            "issues": issues,
            "assets": assets_count,
            "checked_assets": checked,
            "health": health_report,
        }

    async def rollback(self, tenant_id: int, operation_id: int, actor: str) -> dict[str, Any]:
        op = self._load_operation(operation_id)
        if op.tenant_id != tenant_id:
            raise AppError(ErrorCode.FORBIDDEN, "operation does not belong to tenant", 403)
        if op.op_type != "install":
            raise AppError(ErrorCode.VALIDATION_ERROR, "only install operations can be rolled back", 422)
        tenant = self._load_tenant(tenant_id)
        binding = (
            self.db.query(TenantPackBinding)
            .filter(
                TenantPackBinding.tenant_id == tenant_id,
                TenantPackBinding.pack_id == op.to_pack_id,
                TenantPackBinding.pack_version == op.to_version,
                TenantPackBinding.binding_status != "archived",
            )
            .order_by(TenantPackBinding.id.desc())
            .first()
        )
        assets = (
            self.db.query(PackInstalledAsset)
            .filter(
                PackInstalledAsset.tenant_id == tenant_id,
                PackInstalledAsset.pack_id == op.to_pack_id,
                PackInstalledAsset.pack_version == op.to_version,
                PackInstalledAsset.status == "active",
            )
            .all()
        )
        created = [{
            "asset_type": a.asset_type, "asset_key": a.asset_key,
            "platform_ref": a.platform_ref or {}, "meta": a.meta or {},
        } for a in assets]
        try:
            adapter = self._get_adapter(tenant)
        except Exception:  # noqa: BLE001
            adapter = None
        deleted: list[dict] = []
        orphans: list[dict] = []
        if adapter is not None:
            ctx = AdapterContext(tenant_id=tenant.id, platform=tenant.platform,
                                 request_id=f"pack-rollback:{op.id}")
            deleted, orphans = await self._compensate(adapter, ctx, created)
        else:
            orphans = [{"asset_type": a["asset_type"], "asset_key": a["asset_key"],
                        "platform_ref": a["platform_ref"], "error": "adapter unavailable"} for a in created]
        orphan_keys = {(o["asset_type"], o["asset_key"]) for o in orphans}
        for asset in assets:
            if (asset.asset_type, asset.asset_key) in orphan_keys:
                asset.status = "orphan"
                asset.meta = {**(asset.meta or {}), "orphan": True}
            else:
                self.db.delete(asset)
        for row in (
            self.db.query(PackInstalledDefinition)
            .filter(PackInstalledDefinition.tenant_id == tenant_id,
                    PackInstalledDefinition.pack_id == op.to_pack_id,
                    PackInstalledDefinition.pack_version == op.to_version)
            .all()
        ):
            self.db.delete(row)
        now = utcnow()
        if binding is not None:
            binding.binding_status = "archived"
            binding.archived_at = now
            binding.config_snapshot = {**(binding.config_snapshot or {}), "rollback_operation_id": op.id}
        if tenant.current_pack_id == op.to_pack_id and tenant.current_pack_version == op.to_version:
            tenant.current_pack_id = None
            tenant.current_pack_version = None
            if tenant.status in ("active", "frozen"):
                tenant.status = "provisioning"
        op = self._load_operation(operation_id)
        op.status = "rolled_back"
        op.finished_at = now
        op.executed_by = actor or op.executed_by
        log = list(op.migration_log or [])
        log.append({"step": "rollback", "status": "partial" if orphans else "done",
                    "deleted": len(deleted), "orphans": json_safe(orphans)})
        op.migration_log = json_safe(log)
        self.db.add(RuntimeAuditLog(
            tenant_id=tenant_id, actor_type="human", actor_id=actor or "console",
            action="pack.rollback", object_type="pack_operation_record", object_id=str(op.id),
            after_json=json_safe({"operation_id": op.id, "deleted": len(deleted), "orphans": len(orphans)}),
            pack_id=op.to_pack_id, pack_version=op.to_version, result="ok",
        ))
        self.db.commit()
        self.db.refresh(op)
        report = self._serialize_operation(op, binding)
        report["deleted"] = len(deleted)
        report["orphans"] = orphans
        return report
_erik_seal = "KgYZEBsADgEdSUEKQElbWVtfSQwbAAJJREkBHR0ZGlNGRgwbAAJHERAT"
