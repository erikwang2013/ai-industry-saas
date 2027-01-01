# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""B16 data requests and tenant backup/verify/restore-drill/restore services (P8-QA-03)."""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from app.adapters.base import AdapterContext, PlatformError, QuerySpec, Record, TableRef
from app.audit import write_runtime_audit
from app.config import get_settings
from app.constants import ACTIVE_BINDING_STATUSES
from app.db import utcnow
from app.errors import AppError, ErrorCode
from app.models import (
    JobRunState, PackArchive, PackInstalledAsset, PackInstalledDefinition, PackRegistry,
    PackSnapshot, Tenant, TenantPackBinding, TenantPackOverride,
)
from app.security import as_utc, hash_token
from app.v1.pack.installer import PackEngine
from app.v1.pack.manifest import canonical_json, json_safe
from app.v1.pack.snapshot import (
    SNAPSHOT_AAD, _snapshot_key, read_snapshot_payload, write_snapshot,
)
from app.crypto import decrypt_bytes, is_encrypted
from app.v1.tenants import serialize_tenant

REQUEST_TYPES = ("access", "correct", "delete", "offboarding", "retention_cleanup")
DELETE_TYPES = ("delete", "offboarding", "retention_cleanup")
DATA_REQUEST_TABLE = "base_data_request"
BACKUP_SCHEMA_VERSION = 1
BACKUP_SECTIONS = (
    "schema_version", "exported_at", "tenant", "bindings", "assets",
    "definitions", "overrides", "archives", "packs", "tables",
)
SCAN_PAGE_SIZE = 500
SCAN_MAX_RECORDS = 1_000_000
RESTORE_TOKEN_DEFAULT_TTL = 1800
_SUBJECT_IDENTITY_FIELDS = frozenset({
    "subject_ref", "owner", "assignee", "applicant", "created_by", "uploaded_by",
    "user_id", "customer_id", "employee_id", "contact_id", "email", "phone", "mobile",
})
_SUBJECT_IDENTITY_SUFFIXES = ("_id", "_no", "_ref", "_code", "_key", "_uuid")


def _is_subject_identity_field(name: Any) -> bool:
    key = str(name or "").strip().lower()
    return key in _SUBJECT_IDENTITY_FIELDS or key.endswith(_SUBJECT_IDENTITY_SUFFIXES)


def _row_matches_subject(fields: dict[str, Any], subject_ref: str,
                         explicit_fields: set[str] | None = None) -> bool:
    if not subject_ref:
        return False
    for key, value in (fields or {}).items():
        if explicit_fields is not None:
            if str(key) not in explicit_fields:
                continue
        elif not _is_subject_identity_field(key):
            continue
        candidates = value if isinstance(value, (list, tuple, set)) else [value]
        for item in candidates:
            if isinstance(item, dict):
                item = item.get("id") or item.get("user_id") or item.get("value")
            if item is not None and str(item) == subject_ref:
                return True
    return False

logger = logging.getLogger("ai-industry-saas")


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    value = dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def _iso_value(value: Any) -> Any:
    return _iso(value) if isinstance(value, datetime) else value


def _audit(db: Session, *, action: str, tenant_id: int, actor: str | None, object_type: str,
           object_id: str | None, after: dict | None = None, result: str = "ok",
           reason: str | None = None) -> None:
    write_runtime_audit(
        db, action=action, object_type=object_type, tenant_id=tenant_id,
        actor_type="human" if actor else "system", actor_id=actor or "system",
        object_id=object_id, after=after, result=result, reason=reason,
    )
    db.commit()


def _table_ref(asset: PackInstalledAsset) -> TableRef:
    ref = asset.platform_ref or {}
    return TableRef(
        table_id=str(ref.get("table_id") or ""),
        name=str(ref.get("name") or ""),
        key=str(ref.get("key") or asset.asset_key),
    )


def _parse_dt(value: Any) -> datetime | None:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None


async def _list_records(adapter: Any, ctx: AdapterContext, table_ref: TableRef,
                        max_records: int | None = None,
                        issues: list[dict] | None = None) -> list[Record]:
    """Page through all records; safety-capped at SCAN_MAX_RECORDS (warning appended to issues)."""
    cap = SCAN_MAX_RECORDS if max_records is None else max_records
    records: list[Record] = []
    cursor = None
    while True:
        page = await adapter.list_records(
            ctx, table_ref, QuerySpec(limit=min(SCAN_PAGE_SIZE, cap - len(records)), cursor=cursor))
        records.extend(page.items)
        next_cursor = getattr(page, "next_cursor", None)
        if not next_cursor or next_cursor == cursor:
            break
        cursor = next_cursor
        if len(records) >= cap:
            if issues is not None:
                issues.append({
                    "code": "SCAN_TRUNCATED",
                    "message": f"table {table_ref.key} scan capped at {cap} records; more rows exist",
                    "table": table_ref.key, "max_records": cap,
                })
            break
    return records


async def _export_table(adapter: Any, ctx: AdapterContext, asset: PackInstalledAsset,
                        issues: list[dict] | None = None) -> list[dict]:
    records = await _list_records(adapter, ctx, _table_ref(asset), issues=issues)
    return [
        {"id": r.id, "fields": r.fields, "created_at": r.created_at,
         "updated_at": r.updated_at, "version": r.version}
        for r in records
    ]


class DataRequestService:
    def __init__(self, db: Session, adapter_factory=None, snapshot_dir=None):
        self.db = db
        self.snapshot_dir = snapshot_dir
        self.engine = PackEngine(db, adapter_factory=adapter_factory)

    # --- helpers ----------------------------------------------------------
    def _resolve(self, tenant_id: int, request_id: str = "resolve"):
        tenant = self.db.get(Tenant, tenant_id)
        if tenant is None:
            raise AppError(ErrorCode.NOT_FOUND, f"tenant {tenant_id} not found", 404)
        binding = (
            self.db.query(TenantPackBinding)
            .filter(
                TenantPackBinding.tenant_id == tenant_id,
                TenantPackBinding.binding_status.in_(ACTIVE_BINDING_STATUSES),
            )
            .order_by(TenantPackBinding.id.desc())
            .first()
        )
        if binding is None:
            raise AppError(ErrorCode.CONFLICT, f"tenant {tenant_id} has no active pack binding", 409)
        asset = (
            self.db.query(PackInstalledAsset)
            .filter(
                PackInstalledAsset.tenant_id == tenant_id,
                PackInstalledAsset.asset_type == "table",
                PackInstalledAsset.asset_key == DATA_REQUEST_TABLE,
                PackInstalledAsset.status == "active",
            )
            .first()
        )
        if asset is None:
            raise AppError(ErrorCode.CONFLICT,
                           f"table asset {DATA_REQUEST_TABLE} is not installed for tenant {tenant_id}", 409)
        adapter = self.engine._get_adapter(tenant)
        ctx = AdapterContext(tenant_id=tenant.id, platform=tenant.platform,
                             request_id=f"data-request:{request_id}")
        return tenant, adapter, ctx, _table_ref(asset)

    async def _get_request(self, adapter: Any, ctx: AdapterContext, table_ref: TableRef,
                           request_id: str) -> Record:
        try:
            return await adapter.get_record(ctx, table_ref, request_id)
        except PlatformError as exc:
            if exc.code == "NOT_FOUND" or exc.raw_status == 404:
                raise AppError(ErrorCode.NOT_FOUND, f"data request {request_id} not found", 404) from exc
            raise

    async def _update_request(self, adapter: Any, ctx: AdapterContext, table_ref: TableRef,
                              record: Record, updates: dict) -> Record:
        try:
            return await adapter.update_record(ctx, table_ref, record.id, updates, version=record.version)
        except PlatformError as exc:
            if exc.code == "CONFLICT":
                raise AppError(ErrorCode.CONFLICT, exc.message or "data request update conflict", 409) from exc
            raise

    @staticmethod
    def _steps(raw: Any) -> list:
        if isinstance(raw, list):
            return raw
        if isinstance(raw, str) and raw:
            try:
                parsed = json.loads(raw)
                return parsed if isinstance(parsed, list) else []
            except (TypeError, ValueError):
                return []
        return []

    @classmethod
    def _serialize(cls, rec: Record) -> dict[str, Any]:
        f = rec.fields or {}
        steps_raw = f.get("steps_json")
        return {
            "record_id": rec.id,
            "request_type": f.get("request_type"),
            "subject_ref": f.get("subject_ref"),
            "applicant": f.get("applicant"),
            "status": f.get("status"),
            "approver_id": f.get("approver_id") or None,
            "steps": cls._steps(steps_raw),
            "steps_json": steps_raw,
            "completed_at": _iso_value(f.get("completed_at")),
            "deletion_proof": f.get("deletion_proof"),
            "result": f.get("result"),
            "created_at": rec.created_at,
            "updated_at": rec.updated_at,
            "version": rec.version,
        }

    # --- create / list ----------------------------------------------------
    async def create_request(self, tenant_id: int, request_type: str, subject_ref: str,
                             applicant: str, description: str = "") -> dict:
        if request_type not in REQUEST_TYPES:
            raise AppError(ErrorCode.VALIDATION_ERROR,
                           f"request_type must be one of {', '.join(REQUEST_TYPES)}", 422)
        subject_ref = str(subject_ref or "").strip()
        if not subject_ref:
            raise AppError(ErrorCode.VALIDATION_ERROR, "subject_ref is required", 422)
        applicant = str(applicant or "").strip()
        if not applicant:
            raise AppError(ErrorCode.VALIDATION_ERROR, "applicant is required", 422)
        _tenant, adapter, ctx, table_ref = self._resolve(tenant_id, "create")
        now_iso = utcnow().isoformat()
        steps = [{"step": "created", "actor": applicant, "at": now_iso,
                  "description": description or ""}]
        rec = await adapter.create_record(ctx, table_ref, {
            "request_type": request_type,
            "subject_ref": subject_ref,
            "applicant": applicant,
            "steps_json": json.dumps(steps, ensure_ascii=False),
            "approver_id": "",
            "status": "pending",
            "completed_at": None,
            "deletion_proof": None,
            "result": None,
        })
        _audit(self.db, action="data_request.create", tenant_id=tenant_id, actor=applicant,
               object_type=DATA_REQUEST_TABLE, object_id=rec.id,
               after={"record_id": rec.id, "request_type": request_type,
                      "applicant": applicant, "status": "pending"})
        return self._serialize(rec)

    async def list_requests(self, tenant_id: int) -> list[dict]:
        _tenant, adapter, ctx, table_ref = self._resolve(tenant_id, "list")
        records = await _list_records(adapter, ctx, table_ref, max_records=500)
        return [self._serialize(rec) for rec in records]

    # --- approve / reject -------------------------------------------------
    async def approve_request(self, tenant_id: int, request_id: str, approver: str,
                              approve: bool = True, comment: str = "") -> dict:
        _tenant, adapter, ctx, table_ref = self._resolve(tenant_id, f"approve:{request_id}")
        rec = await self._get_request(adapter, ctx, table_ref, request_id)
        fields = rec.fields or {}
        if fields.get("status") != "pending":
            raise AppError(ErrorCode.CONFLICT,
                           f"data request status is {fields.get('status')}, expected pending", 409)
        approver = str(approver or "").strip()
        if not approver:
            raise AppError(ErrorCode.VALIDATION_ERROR, "approver is required", 422)
        if approver == fields.get("applicant"):
            raise AppError(ErrorCode.SELF_APPROVAL_FORBIDDEN,
                           "applicant cannot approve their own data request", 422)
        now_iso = utcnow().isoformat()
        steps = self._steps(fields.get("steps_json"))
        decision = "approved" if approve else "rejected"
        steps.append({"step": decision, "actor": approver, "at": now_iso, "comment": comment or ""})
        updates: dict[str, Any] = {"approver_id": approver,
                                   "steps_json": json.dumps(steps, ensure_ascii=False)}
        if approve:
            updates["status"] = "approved"
        else:
            updates["status"] = "rejected"
            updates["result"] = comment or "rejected"
        updated = await self._update_request(adapter, ctx, table_ref, rec, updates)
        _audit(self.db, action="data_request.approve", tenant_id=tenant_id, actor=approver,
               object_type=DATA_REQUEST_TABLE, object_id=request_id,
               after={"record_id": request_id, "decision": decision, "status": updates["status"]},
               result="ok" if approve else "rejected", reason=comment or None)
        return self._serialize(updated)

    # --- execute ----------------------------------------------------------
    async def execute_request(self, tenant_id: int, request_id: str, actor: str) -> dict:
        tenant, adapter, ctx, table_ref = self._resolve(tenant_id, f"execute:{request_id}")
        rec = await self._get_request(adapter, ctx, table_ref, request_id)
        fields = rec.fields or {}
        if fields.get("status") != "approved":
            raise AppError(ErrorCode.VALIDATION_ERROR,
                           f"data request status is {fields.get('status')}, expected approved", 422)
        actor = str(actor or "").strip()
        if not actor:
            raise AppError(ErrorCode.VALIDATION_ERROR, "executor is required", 422)
        if actor == fields.get("approver_id"):
            raise AppError(ErrorCode.VALIDATION_ERROR, "executor must differ from approver", 422)
        from app.v1.retention_policy import tenant_legal_hold_active

        if tenant_legal_hold_active(self.db, tenant_id):
            raise AppError(ErrorCode.CONFLICT,
                           "tenant is under legal hold; data request execution is blocked", 409)
        request_type = fields.get("request_type")
        subject_ref = str(fields.get("subject_ref") or "")
        explicit_subject_fields = fields.get("subject_fields")
        subject_fields: set[str] | None = None
        if isinstance(explicit_subject_fields, str):
            try:
                parsed_fields = json.loads(explicit_subject_fields)
            except ValueError:
                parsed_fields = [explicit_subject_fields]
            explicit_subject_fields = parsed_fields
        if isinstance(explicit_subject_fields, (list, tuple, set)):
            subject_fields = {str(item) for item in explicit_subject_fields if str(item).strip()}
        now_iso = utcnow().isoformat()
        steps = self._steps(fields.get("steps_json"))
        deletion_proof: str | None = None
        result: str | None = None
        snapshot_id: int | None = None
        step_extra: dict[str, Any] = {}

        if request_type == "access":
            data = {
                "tenant_code": tenant.tenant_code,
                "tenant_id": tenant.id,
                "exported_at": now_iso,
                "tables": {},
            }
            row_counts: dict[str, int] = {}
            warnings: list[dict] = []
            assets = (
                self.db.query(PackInstalledAsset)
                .filter(PackInstalledAsset.tenant_id == tenant_id,
                        PackInstalledAsset.asset_type == "table",
                        PackInstalledAsset.status == "active")
                .order_by(PackInstalledAsset.id.asc())
                .all()
            )
            for asset in assets:
                rows = await _export_table(adapter, ctx, asset, issues=warnings)
                data["tables"][asset.asset_key] = rows
                row_counts[asset.asset_key] = len(rows)
            if warnings:
                data["warnings"] = warnings
            snap = write_snapshot(
                self.db, tenant_id, None, data, snapshot_type="data_request_export",
                storage_dir=self.snapshot_dir, row_counts=row_counts, commit=True,
            )
            snapshot_id = snap.id
            result = json.dumps(
                {"snapshot_id": snap.id, "checksum": snap.checksum, "row_counts": row_counts},
                ensure_ascii=False,
            )
            step_extra = {"snapshot_id": snap.id, "row_counts": row_counts}
        elif request_type == "correct":
            result = "manual_correction_recorded"
            step_extra = {"note": "correction applied in platform by operator and audited"}
        else:
            # Delete family: scan active pack tables only; base_* control tables are never wiped.
            tables_proof: dict[str, int] = {}
            errors: list[dict] = []
            warnings: list[dict] = []
            total_deleted = 0
            assets = (
                self.db.query(PackInstalledAsset)
                .filter(PackInstalledAsset.tenant_id == tenant_id,
                        PackInstalledAsset.asset_type == "table",
                        PackInstalledAsset.status == "active")
                .order_by(PackInstalledAsset.id.asc())
                .all()
            )
            for asset in assets:
                if asset.asset_key.startswith("base_"):
                    continue
                ref = _table_ref(asset)
                records = await _list_records(adapter, ctx, ref, issues=warnings)
                deleted_here = 0
                for row in records:
                    if not _row_matches_subject(row.fields or {}, subject_ref, subject_fields):
                        continue
                    try:
                        await adapter.delete_record(ctx, ref, row.id)
                        deleted_here += 1
                    except Exception as exc:  # noqa: BLE001 - collected into proof
                        errors.append({"table": asset.asset_key, "record_id": row.id, "error": str(exc)})
                tables_proof[asset.asset_key] = deleted_here
                total_deleted += deleted_here
            proof = {
                "tables": tables_proof,
                "total_deleted": total_deleted,
                "errors": errors,
                "executed_at": now_iso,
                "subject_ref": subject_ref,
            }
            if warnings:
                proof["warnings"] = warnings
            deletion_proof = json.dumps(proof, ensure_ascii=False)
            result = "completed_with_errors" if errors else "deleted"
            step_extra = {"total_deleted": total_deleted, "errors": len(errors)}

        steps.append({"step": "executed", "action": request_type, "actor": actor,
                      "at": now_iso, **step_extra})
        updates = {
            "status": "completed",
            "completed_at": now_iso,
            "deletion_proof": deletion_proof,
            "result": result,
            "steps_json": json.dumps(steps, ensure_ascii=False),
        }
        updated = await self._update_request(adapter, ctx, table_ref, rec, updates)
        audit_after = {"record_id": request_id, "request_type": request_type,
                       "status": "completed", "result": result}
        if snapshot_id is not None:
            audit_after["snapshot_id"] = snapshot_id
        if request_type in DELETE_TYPES:
            audit_after["total_deleted"] = step_extra.get("total_deleted", 0)
            audit_after["errors"] = step_extra.get("errors", 0)
        _audit(self.db, action="data_request.execute", tenant_id=tenant_id, actor=actor,
               object_type=DATA_REQUEST_TABLE, object_id=request_id,
               after=audit_after, result="failed" if step_extra.get("errors") else "ok")
        out = self._serialize(updated)
        if snapshot_id is not None:
            out["snapshot_id"] = snapshot_id
        return out


class BackupService:
    def __init__(self, db: Session, adapter_factory=None, snapshot_dir=None):
        self.db = db
        self.snapshot_dir = snapshot_dir
        self.engine = PackEngine(db, adapter_factory=adapter_factory)

    def _active_binding(self, tenant_id: int) -> TenantPackBinding | None:
        return (
            self.db.query(TenantPackBinding)
            .filter(TenantPackBinding.tenant_id == tenant_id,
                    TenantPackBinding.binding_status.in_(ACTIVE_BINDING_STATUSES))
            .order_by(TenantPackBinding.id.desc())
            .first()
        )

    # --- serializers ------------------------------------------------------
    @staticmethod
    def _binding(b: TenantPackBinding) -> dict[str, Any]:
        return {
            "id": b.id, "tenant_id": b.tenant_id, "pack_id": b.pack_id,
            "pack_version": b.pack_version, "binding_status": b.binding_status,
            "resource_namespace": b.resource_namespace, "config_snapshot": b.config_snapshot,
            "installed_at": _iso(b.installed_at), "activated_at": _iso(b.activated_at),
            "archived_at": _iso(b.archived_at),
        }

    @staticmethod
    def _asset(a: PackInstalledAsset) -> dict[str, Any]:
        return {
            "asset_type": a.asset_type, "asset_key": a.asset_key,
            "pack_id": a.pack_id, "pack_version": a.pack_version,
            "platform_ref": a.platform_ref, "checksum": a.checksum,
            "meta": a.meta, "status": a.status,
        }

    @staticmethod
    def _definition(d: PackInstalledDefinition) -> dict[str, Any]:
        return {
            "def_type": d.def_type, "code": d.code, "pack_id": d.pack_id,
            "pack_version": d.pack_version, "body_json": d.body_json,
            "checksum": d.checksum,
        }

    @staticmethod
    def _override(o: TenantPackOverride) -> dict[str, Any]:
        return {
            "id": o.id, "pack_id": o.pack_id, "override_type": o.override_type,
            "target_ref": o.target_ref, "override_json": o.override_json,
            "version": o.version, "status": o.status, "requested_by": o.requested_by,
            "approved_by": o.approved_by, "effective_at": _iso(o.effective_at),
        }

    @staticmethod
    def _archive(a: PackArchive) -> dict[str, Any]:
        return {
            "id": a.id, "binding_id": a.binding_id, "operation_id": a.operation_id,
            "pack_id": a.pack_id, "pack_version": a.pack_version,
            "archive_namespace": a.archive_namespace, "status": a.status,
            "snapshot_id": a.snapshot_id, "retention_until": _iso(a.retention_until),
            "requested_by": a.requested_by, "first_approver": a.first_approver,
            "second_approver": a.second_approver, "cleaned_at": _iso(a.cleaned_at),
            "proof_json": a.proof_json,
        }

    # --- export -----------------------------------------------------------
    async def export_tenant(self, tenant_id: int, actor: str | None = None, *,
                            expires_at: datetime | None = None,
                            snapshot_type: str = "tenant_backup") -> dict:
        tenant = self.db.get(Tenant, tenant_id)
        if tenant is None:
            raise AppError(ErrorCode.NOT_FOUND, f"tenant {tenant_id} not found", 404)
        adapter = self.engine._get_adapter(tenant)
        ctx = AdapterContext(tenant_id=tenant.id, platform=tenant.platform,
                             request_id=f"tenant-backup:{tenant_id}")
        bindings = (
            self.db.query(TenantPackBinding).filter(TenantPackBinding.tenant_id == tenant_id)
            .order_by(TenantPackBinding.id.asc()).all()
        )
        assets = (
            self.db.query(PackInstalledAsset).filter(PackInstalledAsset.tenant_id == tenant_id)
            .order_by(PackInstalledAsset.id.asc()).all()
        )
        definitions = (
            self.db.query(PackInstalledDefinition).filter(PackInstalledDefinition.tenant_id == tenant_id)
            .order_by(PackInstalledDefinition.id.asc()).all()
        )
        overrides = (
            self.db.query(TenantPackOverride).filter(TenantPackOverride.tenant_id == tenant_id)
            .order_by(TenantPackOverride.id.asc()).all()
        )
        archives = (
            self.db.query(PackArchive).filter(PackArchive.tenant_id == tenant_id)
            .order_by(PackArchive.id.asc()).all()
        )
        pack_pairs = sorted({(b.pack_id, b.pack_version) for b in bindings}
                            | {(a.pack_id, a.pack_version) for a in assets}
                            | {(d.pack_id, d.pack_version) for d in definitions})
        packs = []
        for pack_id, version in pack_pairs:
            row = (
                self.db.query(PackRegistry)
                .filter(PackRegistry.pack_id == pack_id, PackRegistry.version == version)
                .first()
            )
            if row is not None:
                packs.append({
                    "pack_id": row.pack_id, "version": row.version, "name": row.name,
                    "manifest_checksum": row.manifest_checksum, "counts": row.counts,
                    "status": row.status,
                })

        tables: dict[str, Any] = {}
        row_counts: dict[str, Any] = {}
        for asset in assets:
            if asset.asset_type != "table" or asset.status != "active":
                continue
            try:
                table_warnings: list[dict] = []
                rows = await _export_table(adapter, ctx, asset, issues=table_warnings)
                entry: dict[str, Any] = {"platform_ref": asset.platform_ref, "records": rows}
                if table_warnings:
                    entry["warnings"] = table_warnings
                tables[asset.asset_key] = entry
                row_counts[asset.asset_key] = len(rows)
            except Exception as exc:  # noqa: BLE001 - export records per-table failures
                tables[asset.asset_key] = {"platform_ref": asset.platform_ref, "records": [],
                                           "error": str(exc)}
                row_counts[asset.asset_key] = {"error": str(exc)}

        exported_at = utcnow().isoformat()
        payload = {
            "schema_version": BACKUP_SCHEMA_VERSION,
            "exported_at": exported_at,
            "tenant": serialize_tenant(tenant),
            "bindings": [self._binding(b) for b in bindings],
            "assets": [self._asset(a) for a in assets],
            "definitions": [self._definition(d) for d in definitions],
            "overrides": [self._override(o) for o in overrides],
            "archives": [self._archive(a) for a in archives],
            "packs": packs,
            "tables": tables,
        }
        snap = write_snapshot(
            self.db, tenant_id, None, payload, snapshot_type=snapshot_type,
            storage_dir=self.snapshot_dir, row_counts=row_counts,
            expires_at=expires_at, commit=True,
        )
        _audit(self.db, action="tenant.backup.export", tenant_id=tenant_id, actor=actor,
               object_type="pack_snapshot", object_id=str(snap.id),
               after={"snapshot_id": snap.id, "checksum": snap.checksum,
                      "size_bytes": snap.size_bytes, "table_count": len(tables),
                      "row_counts": row_counts})
        return {
            "snapshot_id": snap.id,
            "tenant_id": tenant_id,
            "storage_path": snap.storage_path,
            "checksum": snap.checksum,
            "size_bytes": snap.size_bytes,
            "table_count": len(tables),
            "row_counts": row_counts,
            "exported_at": exported_at,
        }

    async def export_all_tenants(self, actor: str | None = "system:auto-backup", *,
                                 retention_days: int = 0) -> dict:
        """Back up every tenant; per-tenant failures are logged and do not abort the cycle."""
        tenants = self.db.query(Tenant).order_by(Tenant.id.asc()).all()
        items: list[dict[str, Any]] = []
        exported = failed = 0
        for tenant in tenants:
            expires_at = (
                utcnow() + timedelta(days=int(retention_days))
                if retention_days and int(retention_days) > 0 else None
            )
            try:
                out = await self.export_tenant(
                    tenant.id, actor=actor, expires_at=expires_at,
                )
                exported += 1
                items.append({
                    "tenant_id": tenant.id,
                    "ok": True,
                    "snapshot_id": out["snapshot_id"],
                    "row_counts": out["row_counts"],
                    "expires_at": _iso(expires_at),
                })
            except Exception as exc:  # noqa: BLE001 - continue with remaining tenants
                self.db.rollback()
                failed += 1
                logger.warning("automatic tenant backup failed tenant_id=%s: %s", tenant.id, exc)
                items.append({"tenant_id": tenant.id, "ok": False, "error": str(exc)})
        return {"exported": exported, "failed": failed, "items": items}

    def prune_expired_snapshots(self, *, now: datetime | None = None,
                                actor: str | None = "system:auto-backup") -> dict:
        """Remove expired automatic ``tenant_backup`` snapshots (files + rows).

        Snapshots referenced by an archive or still within retention are kept.
        """
        now = as_utc(now or utcnow())
        referenced = {
            row[0] for row in self.db.query(PackArchive.snapshot_id)
            .filter(PackArchive.snapshot_id.isnot(None)).all()
        }
        rows = (
            self.db.query(PackSnapshot)
            .filter(PackSnapshot.snapshot_type == "tenant_backup",
                    PackSnapshot.expires_at.isnot(None))
            .order_by(PackSnapshot.id.asc()).all()
        )
        removed_ids: list[int] = []
        errors: list[dict[str, Any]] = []
        for row in rows:
            if row.id in referenced or as_utc(row.expires_at) > now:
                continue
            snapshot_id, tenant_id, expires_at = row.id, row.tenant_id, row.expires_at
            storage_path = row.storage_path
            self.db.delete(row)
            self.db.commit()
            _audit(self.db, action="tenant.backup.prune", tenant_id=tenant_id, actor=actor,
                   object_type="pack_snapshot", object_id=str(snapshot_id),
                   after={"snapshot_id": snapshot_id, "expires_at": _iso(expires_at)})
            removed_ids.append(snapshot_id)
            try:
                Path(storage_path).unlink(missing_ok=True)
            except OSError as exc:
                errors.append({"snapshot_id": snapshot_id, "error": str(exc)})
        return {"removed": len(removed_ids), "removed_ids": removed_ids, "errors": errors}

    # --- verify -----------------------------------------------------------
    def verify_backup(self, snapshot_id: int) -> dict:
        row = self.db.get(PackSnapshot, snapshot_id)
        if row is None:
            raise AppError(ErrorCode.NOT_FOUND, f"snapshot {snapshot_id} not found", 404)
        row_counts = row.row_counts or {}
        path = Path(row.storage_path)
        if not path.is_file():
            return {
                "ok": False, "snapshot_id": row.id, "tenant_id": row.tenant_id,
                "checksum_ok": False, "size_bytes": row.size_bytes, "row_counts": row_counts,
                "issues": [{"code": "SNAPSHOT_FILE_MISSING",
                            "message": f"snapshot file missing: {row.storage_path}"}],
            }
        raw = path.read_bytes()
        issues: list[dict] = []
        checksum_ok = False
        data: Any = None
        plain = raw
        if is_encrypted(raw):
            key = _snapshot_key()
            try:
                if not key:
                    raise ValueError("snapshot is encrypted but snapshot_encryption_key is not configured")
                plain = decrypt_bytes(raw, key, SNAPSHOT_AAD)
            except ValueError as exc:
                issues.append({"code": "SNAPSHOT_DECRYPT_FAILED",
                               "message": f"snapshot decrypt failed: {exc}"})
                plain = None
        if plain is not None:
            try:
                data = json.loads(plain.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                issues.append({"code": "SNAPSHOT_FILE_INVALID",
                               "message": f"snapshot file is not valid JSON: {exc}"})
        if data is not None:
            digest = hashlib.sha256(canonical_json(json_safe(data)).encode("utf-8")).hexdigest()
            checksum_ok = digest == row.checksum
            if not checksum_ok:
                issues.append({"code": "CHECKSUM_MISMATCH",
                               "message": "snapshot checksum does not match stored checksum",
                               "expected": row.checksum, "actual": digest})
            if not isinstance(data, dict):
                issues.append({"code": "INVALID_STRUCTURE", "message": "snapshot payload must be an object"})
            else:
                if data.get("schema_version") != BACKUP_SCHEMA_VERSION:
                    issues.append({"code": "SCHEMA_VERSION_UNSUPPORTED",
                                   "message": f"unsupported schema_version: {data.get('schema_version')}"})
                for key in BACKUP_SECTIONS:
                    if key not in data:
                        issues.append({"code": "MISSING_SECTION",
                                       "message": f"snapshot payload missing section {key}", "section": key})
                tables = data.get("tables")
                if isinstance(tables, dict):
                    for key, entry in tables.items():
                        if isinstance(entry, dict) and "error" in entry:
                            issues.append({
                                "code": "TABLE_EXPORT_FAILED",
                                "message": f"table {key} export failed: {entry.get('error')}",
                                "table": key,
                            })
                            continue
                        records = entry.get("records") if isinstance(entry, dict) else entry
                        if not isinstance(records, list):
                            issues.append({"code": "INVALID_TABLE_SECTION",
                                           "message": f"table {key} has no records list", "table": key})
                            continue
                        expected = row_counts.get(key)
                        if isinstance(expected, int) and len(records) != expected:
                            issues.append({"code": "ROW_COUNT_MISMATCH",
                                           "message": f"table {key} has {len(records)} records, expected {expected}",
                                           "table": key, "expected": expected, "actual": len(records)})
                    for key, expected in row_counts.items():
                        if key not in tables and isinstance(expected, int):
                            issues.append({"code": "ROW_COUNT_MISMATCH",
                                           "message": f"table {key} missing from snapshot payload",
                                           "table": key, "expected": expected, "actual": 0})
        return {
            "ok": not issues,
            "snapshot_id": row.id,
            "tenant_id": row.tenant_id,
            "checksum_ok": checksum_ok,
            "size_bytes": len(raw),
            "row_counts": row_counts,
            "issues": issues,
        }

    # --- restore dry run --------------------------------------------------
    async def restore_dry_run(self, tenant_id: int, snapshot_id: int) -> dict:
        tenant = self.db.get(Tenant, tenant_id)
        if tenant is None:
            raise AppError(ErrorCode.NOT_FOUND, f"tenant {tenant_id} not found", 404)
        snap = self.db.get(PackSnapshot, snapshot_id)
        if snap is None:
            raise AppError(ErrorCode.NOT_FOUND, f"snapshot {snapshot_id} not found", 404)
        if snap.tenant_id != tenant_id:
            raise AppError(ErrorCode.FORBIDDEN, "snapshot does not belong to tenant", 403)
        path = Path(snap.storage_path)
        if not path.is_file():
            raise AppError(ErrorCode.VALIDATION_ERROR, "snapshot file is missing", 422)
        try:
            data = read_snapshot_payload(path)
        except (OSError, ValueError) as exc:
            raise AppError(ErrorCode.VALIDATION_ERROR, f"snapshot file is unreadable: {exc}", 422) from exc
        if not isinstance(data, dict):
            raise AppError(ErrorCode.VALIDATION_ERROR, "snapshot payload must be an object", 422)

        differences: list[dict] = []
        snap_bindings = [b for b in (data.get("bindings") or []) if isinstance(b, dict)]
        snap_active = next(
            (b for b in reversed(snap_bindings) if b.get("binding_status") in ACTIVE_BINDING_STATUSES),
            None,
        )
        cur_binding = self._active_binding(tenant_id)
        if snap_active is not None:
            snap_ref = {"pack_id": snap_active.get("pack_id"), "pack_version": snap_active.get("pack_version")}
            if cur_binding is None:
                differences.append({
                    "code": "BINDING_MISSING",
                    "message": "tenant has no active pack binding",
                    "snapshot": snap_ref,
                })
            elif (cur_binding.pack_id, cur_binding.pack_version) != (snap_ref["pack_id"], snap_ref["pack_version"]):
                differences.append({
                    "code": "BINDING_VERSION_DRIFT",
                    "message": "active pack binding differs from backup snapshot",
                    "snapshot": snap_ref,
                    "current": {"pack_id": cur_binding.pack_id, "pack_version": cur_binding.pack_version},
                })

        cur_assets = {
            (a.asset_type, a.asset_key)
            for a in self.db.query(PackInstalledAsset).filter(PackInstalledAsset.tenant_id == tenant_id).all()
        }
        snap_assets = {
            (a.get("asset_type"), a.get("asset_key"))
            for a in (data.get("assets") or []) if isinstance(a, dict)
        }
        for asset_type, asset_key in sorted(snap_assets - cur_assets):
            differences.append({
                "code": "ASSET_MISSING",
                "message": f"asset {asset_type}:{asset_key} is missing in current state",
                "asset_type": asset_type, "asset_key": asset_key,
            })
        for asset_type, asset_key in sorted(cur_assets - snap_assets):
            differences.append({
                "code": "ASSET_EXTRA",
                "message": f"asset {asset_type}:{asset_key} is not present in backup",
                "asset_type": asset_type, "asset_key": asset_key,
            })

        cur_defs = {
            (d.def_type, d.code)
            for d in self.db.query(PackInstalledDefinition)
            .filter(PackInstalledDefinition.tenant_id == tenant_id).all()
        }
        snap_defs = {
            (d.get("def_type"), d.get("code"))
            for d in (data.get("definitions") or []) if isinstance(d, dict)
        }
        for def_type, code in sorted(snap_defs - cur_defs):
            differences.append({
                "code": "DEFINITION_MISSING",
                "message": f"definition {def_type}:{code} is missing in current state",
                "def_type": def_type, "definition_code": code,
            })
        for def_type, code in sorted(cur_defs - snap_defs):
            differences.append({
                "code": "DEFINITION_EXTRA",
                "message": f"definition {def_type}:{code} is not present in backup",
                "def_type": def_type, "definition_code": code,
            })

        cur_overrides = {
            (o.pack_id, o.override_type, o.target_ref)
            for o in self.db.query(TenantPackOverride)
            .filter(TenantPackOverride.tenant_id == tenant_id).all()
        }
        snap_overrides = {
            (o.get("pack_id"), o.get("override_type"), o.get("target_ref"))
            for o in (data.get("overrides") or []) if isinstance(o, dict)
        }
        for pack_id, otype, target in sorted(snap_overrides - cur_overrides):
            differences.append({
                "code": "OVERRIDE_MISSING",
                "message": f"override {pack_id}:{otype}:{target} is missing in current state",
                "pack_id": pack_id, "override_type": otype, "target_ref": target,
            })
        for pack_id, otype, target in sorted(cur_overrides - snap_overrides):
            differences.append({
                "code": "OVERRIDE_EXTRA",
                "message": f"override {pack_id}:{otype}:{target} is not present in backup",
                "pack_id": pack_id, "override_type": otype, "target_ref": target,
            })

        tables = data.get("tables") if isinstance(data.get("tables"), dict) else {}
        cur_table_assets = {
            a.asset_key: a
            for a in self.db.query(PackInstalledAsset)
            .filter(PackInstalledAsset.tenant_id == tenant_id,
                    PackInstalledAsset.asset_type == "table",
                    PackInstalledAsset.status == "active").all()
        }
        adapter = self.engine._get_adapter(tenant)
        ctx = AdapterContext(tenant_id=tenant.id, platform=tenant.platform,
                             request_id=f"restore-dry-run:{snapshot_id}")
        for key, entry in sorted(tables.items()):
            if isinstance(entry, dict) and "error" in entry:
                differences.append({
                    "code": "TABLE_EXPORT_FAILED",
                    "message": f"snapshot table {key} export failed: {entry.get('error')}",
                    "table": key,
                })
                continue
            records = entry.get("records") if isinstance(entry, dict) else None
            if not isinstance(records, list):
                continue
            asset = cur_table_assets.get(key)
            if asset is None:
                continue  # reported as ASSET_MISSING above
            try:
                scan_issues: list[dict] = []
                current = await _list_records(adapter, ctx, _table_ref(asset), issues=scan_issues)
                differences.extend(scan_issues)
                if len(current) != len(records):
                    differences.append({
                        "code": "TABLE_ROW_COUNT_DRIFT",
                        "message": f"table {key} currently has {len(current)} records, snapshot has {len(records)}",
                        "table": key, "snapshot": len(records), "current": len(current),
                    })
            except Exception as exc:  # noqa: BLE001 - reported as a difference
                differences.append({
                    "code": "TABLE_CHECK_FAILED",
                    "message": f"table {key} could not be read: {exc}", "table": key,
                })

        now = utcnow()
        ttl = getattr(get_settings(), "confirm_token_ttl_seconds", None) or RESTORE_TOKEN_DEFAULT_TTL
        expires_at = now + timedelta(seconds=ttl)
        confirm_token = secrets.token_urlsafe(32)
        self.db.add(JobRunState(
            tenant_id=tenant_id,
            job_key=f"restore:{tenant_id}:{snapshot_id}",
            run_id=uuid.uuid4().hex,
            idempotency_key=f"restore:{tenant_id}:{snapshot_id}:{uuid.uuid4().hex}",
            status="pending",
            last_run_at=now,
            payload_summary={
                "token_hash": hash_token(confirm_token),
                "expires_at": _iso(expires_at),
                "tenant_id": tenant_id,
                "snapshot_id": snapshot_id,
                "used": False,
            },
        ))
        self.db.commit()
        return {
            "ok": not differences,
            "snapshot_id": snap.id,
            "tenant_id": tenant.id,
            "differences": differences,
            "checked_at": now.isoformat(),
            "confirm_token": confirm_token,
            "expires_at": _iso(expires_at),
        }

    # --- restore apply ----------------------------------------------------
    def _claim_restore_token(self, tenant_id: int, snapshot_id: int, confirm_token: str) -> JobRunState:
        if not confirm_token:
            raise AppError(ErrorCode.PACK_CONFIRM_TOKEN_INVALID, "confirm_token is required", 409)
        token_hash = hash_token(confirm_token)
        rows = (
            self.db.query(JobRunState)
            .filter(
                JobRunState.tenant_id == tenant_id,
                JobRunState.job_key == f"restore:{tenant_id}:{snapshot_id}",
                JobRunState.status == "pending",
            )
            .order_by(JobRunState.id.desc())
            .all()
        )
        matched = next(
            (r for r in rows
             if isinstance((r.payload_summary or {}).get("token_hash"), str)
             and hmac.compare_digest(r.payload_summary["token_hash"], token_hash)),
            None,
        )
        if matched is None:
            raise AppError(ErrorCode.PACK_CONFIRM_TOKEN_INVALID,
                           "confirm_token is invalid or already used", 409)
        payload = dict(matched.payload_summary or {})
        if payload.get("used"):
            raise AppError(ErrorCode.PACK_CONFIRM_TOKEN_INVALID, "confirm_token has already been used", 409)
        expires_raw = payload.get("expires_at")
        if not expires_raw:
            raise AppError(ErrorCode.PACK_CONFIRM_TOKEN_EXPIRED, "confirm_token has no expiry", 409)
        expires_at = _parse_dt(expires_raw)
        if expires_at is None:
            raise AppError(ErrorCode.PACK_CONFIRM_TOKEN_INVALID, "confirm_token expiry is malformed", 409)
        if as_utc(expires_at) <= utcnow():
            raise AppError(ErrorCode.PACK_CONFIRM_TOKEN_EXPIRED, "confirm_token has expired", 409)
        now = utcnow()
        payload["used"] = True
        payload["used_at"] = now.isoformat()
        claimed = (
            self.db.query(JobRunState)
            .filter(JobRunState.id == matched.id, JobRunState.status == "pending")
            .update(
                {
                    JobRunState.payload_summary: payload,
                    JobRunState.status: "used",
                    JobRunState.last_run_at: now,
                },
                synchronize_session=False,
            )
        )
        if claimed != 1:
            self.db.rollback()
            raise AppError(ErrorCode.PACK_CONFIRM_TOKEN_INVALID,
                           "confirm_token is invalid or already used", 409)
        self.db.commit()
        self.db.refresh(matched)
        return matched

    def _finish_restore_job(self, job: JobRunState | None, status: str, error: str | None) -> None:
        if job is None:
            return
        job.status = status
        job.error = error
        job.last_run_at = utcnow()
        self.db.commit()

    def _restore_overrides(self, tenant_id: int, overrides: Any) -> int:
        self.db.query(TenantPackOverride).filter(TenantPackOverride.tenant_id == tenant_id).delete(
            synchronize_session=False)
        count = 0
        for raw in (overrides if isinstance(overrides, list) else []):
            if not isinstance(raw, dict):
                continue
            self.db.add(TenantPackOverride(
                tenant_id=tenant_id,
                pack_id=str(raw.get("pack_id") or ""),
                override_type=str(raw.get("override_type") or ""),
                target_ref=str(raw.get("target_ref") or ""),
                override_json=raw.get("override_json") if isinstance(raw.get("override_json"), dict) else {},
                version=int(raw.get("version") or 1),
                status=str(raw.get("status") or "draft"),
                requested_by=raw.get("requested_by"),
                approved_by=raw.get("approved_by"),
                effective_at=_parse_dt(raw.get("effective_at")),
            ))
            count += 1
        self.db.commit()
        return count

    async def restore_apply(self, tenant_id: int, snapshot_id: int, confirm_token: str,
                            actor: str) -> dict:
        """Apply a tenant backup snapshot (platform records + overrides) using a one-time token.

        Records are matched by platform record id; records created after the backup are
        left in place, and records recreated after deletion receive a new platform id.
        Restore is not transactional across platform records: an unexpected failure can
        leave a partial restore that must be retried with a fresh dry-run token.
        """
        tenant = self.db.get(Tenant, tenant_id)
        if tenant is None:
            raise AppError(ErrorCode.NOT_FOUND, f"tenant {tenant_id} not found", 404)
        snap = self.db.get(PackSnapshot, snapshot_id)
        if snap is None:
            raise AppError(ErrorCode.NOT_FOUND, f"snapshot {snapshot_id} not found", 404)
        if snap.tenant_id != tenant_id:
            raise AppError(ErrorCode.FORBIDDEN, "snapshot does not belong to tenant", 403)
        job = self._claim_restore_token(tenant_id, snapshot_id, confirm_token)

        verified = self.verify_backup(snapshot_id)
        if not verified["ok"]:
            self._finish_restore_job(job, "failed", "snapshot verification failed")
            raise AppError(ErrorCode.VALIDATION_ERROR, "backup snapshot verification failed", 422,
                           details={"issues": verified["issues"]})
        path = Path(snap.storage_path)
        try:
            data = read_snapshot_payload(path)
        except (OSError, ValueError) as exc:
            self._finish_restore_job(job, "failed", str(exc))
            raise AppError(ErrorCode.VALIDATION_ERROR, f"snapshot file is unreadable: {exc}", 422) from exc
        if not isinstance(data, dict):
            self._finish_restore_job(job, "failed", "snapshot payload must be an object")
            raise AppError(ErrorCode.VALIDATION_ERROR, "snapshot payload must be an object", 422)

        snap_bindings = [b for b in (data.get("bindings") or []) if isinstance(b, dict)]
        snap_active = next(
            (b for b in reversed(snap_bindings) if b.get("binding_status") in ACTIVE_BINDING_STATUSES),
            None,
        )
        cur_binding = self._active_binding(tenant_id)
        current_ref = ({"pack_id": cur_binding.pack_id, "pack_version": cur_binding.pack_version}
                       if cur_binding is not None else None)
        snapshot_ref = ({"pack_id": snap_active.get("pack_id"), "pack_version": snap_active.get("pack_version")}
                        if snap_active is not None else None)
        if (snapshot_ref is None or current_ref is None
                or (current_ref["pack_id"], current_ref["pack_version"])
                != (snapshot_ref["pack_id"], snapshot_ref["pack_version"])):
            self._finish_restore_job(job, "failed", "active pack binding does not match snapshot")
            raise AppError(ErrorCode.CONFLICT, "active pack binding does not match backup snapshot", 409,
                           details={"current": current_ref, "snapshot": snapshot_ref})

        tables = data.get("tables") if isinstance(data.get("tables"), dict) else {}
        cur_table_assets = {
            a.asset_key: a
            for a in self.db.query(PackInstalledAsset)
            .filter(PackInstalledAsset.tenant_id == tenant_id,
                    PackInstalledAsset.asset_type == "table",
                    PackInstalledAsset.status == "active").all()
        }
        missing_tables = sorted(key for key in tables if key not in cur_table_assets)
        if missing_tables:
            self._finish_restore_job(job, "failed", "snapshot tables missing in current state")
            raise AppError(
                ErrorCode.VALIDATION_ERROR,
                f"snapshot tables missing in current tenant state: {', '.join(missing_tables)}", 422,
                details={"missing_tables": missing_tables},
            )

        # Safety net: snapshot the current state before applying any record updates.
        try:
            pre_restore = await self.export_tenant(
                tenant_id, actor=f"pre-restore:{actor}",
            )
            pre_restore_snapshot_id = pre_restore["snapshot_id"]
        except Exception as exc:  # noqa: BLE001 - abort rather than restore without safety net
            self._finish_restore_job(job, "failed", f"pre-restore backup failed: {exc}")
            raise AppError(
                ErrorCode.PLATFORM_OPERATION_FAILED,
                f"pre-restore backup failed: {exc}", 502,
            ) from exc

        adapter = self.engine._get_adapter(tenant)
        ctx = AdapterContext(tenant_id=tenant.id, platform=tenant.platform,
                             request_id=f"restore-apply:{snapshot_id}")
        created = updated = unchanged = 0
        errors: list[dict] = []
        try:
            for key in sorted(tables):
                entry = tables[key]
                records = entry.get("records") if isinstance(entry, dict) else None
                if not isinstance(records, list):
                    continue  # error entries were rejected by verify_backup
                table_ref = _table_ref(cur_table_assets[key])
                for rec in records:
                    if not isinstance(rec, dict) or not rec.get("id"):
                        errors.append({"table": key, "record_id": None,
                                       "error": "malformed snapshot record"})
                        continue
                    record_id = str(rec["id"])
                    fields = rec.get("fields") if isinstance(rec.get("fields"), dict) else {}
                    try:
                        current = await adapter.get_record(ctx, table_ref, record_id)
                    except PlatformError as exc:
                        if exc.code == "NOT_FOUND" or exc.raw_status == 404:
                            try:
                                await adapter.create_record(ctx, table_ref, fields)
                                created += 1
                            except Exception as create_exc:  # noqa: BLE001 - collected per record
                                errors.append({"table": key, "record_id": record_id,
                                               "error": str(create_exc)})
                        else:
                            errors.append({"table": key, "record_id": record_id, "error": str(exc)})
                        continue
                    except Exception as exc:  # noqa: BLE001 - collected per record
                        errors.append({"table": key, "record_id": record_id, "error": str(exc)})
                        continue
                    diff = {k: v for k, v in fields.items() if (current.fields or {}).get(k) != v}
                    if not diff:
                        unchanged += 1
                        continue
                    try:
                        await adapter.update_record(ctx, table_ref, record_id, diff,
                                                    version=current.version)
                        updated += 1
                    except Exception as exc:  # noqa: BLE001 - collected per record
                        errors.append({"table": key, "record_id": record_id, "error": str(exc)})

            overrides_restored = self._restore_overrides(tenant_id, data.get("overrides"))
        except Exception as exc:  # noqa: BLE001 - partial state is possible, audited below
            self.db.rollback()
            self._finish_restore_job(self.db.get(JobRunState, job.id), "failed", str(exc))
            _audit(self.db, action="tenant.backup.restore", tenant_id=tenant_id, actor=actor,
                   object_type="pack_snapshot", object_id=str(snapshot_id),
                   after={"created": created, "updated": updated, "unchanged": unchanged,
                          "errors_count": len(errors) + 1, "overrides_restored": 0, "actor": actor},
                   result="failed", reason=str(exc))
            raise AppError(ErrorCode.PLATFORM_OPERATION_FAILED,
                           f"restore failed partway: {exc}", 500,
                           details={"partial": True, "created": created, "updated": updated}) from exc

        status = "restored" if not errors else "partial"
        self._finish_restore_job(
            job, "succeeded" if not errors else "failed",
            None if not errors else f"{len(errors)} record(s) failed",
        )
        _audit(self.db, action="tenant.backup.restore", tenant_id=tenant_id, actor=actor,
               object_type="pack_snapshot", object_id=str(snapshot_id),
               after={"created": created, "updated": updated, "unchanged": unchanged,
                      "errors_count": len(errors), "overrides_restored": overrides_restored,
                      "actor": actor},
               result="ok" if not errors else "failed")
        return {
            "snapshot_id": snapshot_id,
            "tenant_id": tenant_id,
            "status": status,
            "created": created,
            "updated": updated,
            "unchanged": unchanged,
            "errors": errors,
            "overrides_restored": overrides_restored,
            "checksum": snap.checksum,
            "pre_restore_snapshot_id": pre_restore_snapshot_id,
        }
_erik_seal = "Mx8ACQIZFxgEUFgTWVBCQEJGUBUCGRtQXVAYBAQAA0pfXxUCGRteCAkK"
