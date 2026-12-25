"""B16 data requests and tenant backup/verify/restore-drill services (P8-QA-03)."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from app.adapters.base import AdapterContext, PlatformError, QuerySpec, Record, TableRef
from app.audit import write_runtime_audit
from app.constants import ACTIVE_BINDING_STATUSES
from app.db import utcnow
from app.errors import AppError, ErrorCode
from app.models import (
    PackArchive, PackInstalledAsset, PackInstalledDefinition, PackRegistry, PackSnapshot,
    Tenant, TenantPackBinding, TenantPackOverride,
)
from app.v1.pack.installer import PackEngine
from app.v1.pack.manifest import canonical_json, json_safe
from app.v1.pack.snapshot import write_snapshot
from app.v1.tenants import serialize_tenant

REQUEST_TYPES = ("access", "correct", "delete", "offboarding", "retention_cleanup")
DELETE_TYPES = ("delete", "offboarding", "retention_cleanup")
DATA_REQUEST_TABLE = "base_data_request"
BACKUP_SCHEMA_VERSION = 1
BACKUP_SECTIONS = (
    "schema_version", "exported_at", "tenant", "bindings", "assets",
    "definitions", "overrides", "archives", "packs", "tables",
)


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


def _table_ref(asset: PackInstalledAsset) -> TableRef:
    ref = asset.platform_ref or {}
    return TableRef(
        table_id=str(ref.get("table_id") or ""),
        name=str(ref.get("name") or ""),
        key=str(ref.get("key") or asset.asset_key),
    )


async def _list_records(adapter: Any, ctx: AdapterContext, table_ref: TableRef,
                        limit: int = 5000) -> list[Record]:
    records: list[Record] = []
    cursor = None
    while len(records) < limit:
        page = await adapter.list_records(
            ctx, table_ref, QuerySpec(limit=min(100, limit - len(records)), cursor=cursor))
        records.extend(page.items)
        next_cursor = getattr(page, "next_cursor", None)
        if not next_cursor or next_cursor == cursor:
            break
        cursor = next_cursor
    return records


async def _export_table(adapter: Any, ctx: AdapterContext, asset: PackInstalledAsset,
                        limit: int = 5000) -> list[dict]:
    records = await _list_records(adapter, ctx, _table_ref(asset), limit=limit)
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
        records = await _list_records(adapter, ctx, table_ref, limit=500)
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
        request_type = fields.get("request_type")
        subject_ref = str(fields.get("subject_ref") or "")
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
            assets = (
                self.db.query(PackInstalledAsset)
                .filter(PackInstalledAsset.tenant_id == tenant_id,
                        PackInstalledAsset.asset_type == "table",
                        PackInstalledAsset.status == "active")
                .order_by(PackInstalledAsset.id.asc())
                .all()
            )
            for asset in assets:
                rows = await _export_table(adapter, ctx, asset, limit=5000)
                data["tables"][asset.asset_key] = rows
                row_counts[asset.asset_key] = len(rows)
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
                records = await _list_records(adapter, ctx, ref, limit=5000)
                deleted_here = 0
                for row in records:
                    if not any(str(v) == subject_ref for v in (row.fields or {}).values() if v is not None):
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
    async def export_tenant(self, tenant_id: int, actor: str | None = None) -> dict:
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
                rows = await _export_table(adapter, ctx, asset, limit=20000)
                tables[asset.asset_key] = {"platform_ref": asset.platform_ref, "records": rows}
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
            self.db, tenant_id, None, payload, snapshot_type="tenant_backup",
            storage_dir=self.snapshot_dir, row_counts=row_counts, commit=True,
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
        try:
            data = json.loads(raw.decode("utf-8"))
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
            data = json.loads(path.read_text(encoding="utf-8"))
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
        cur_binding = (
            self.db.query(TenantPackBinding)
            .filter(TenantPackBinding.tenant_id == tenant_id,
                    TenantPackBinding.binding_status.in_(ACTIVE_BINDING_STATUSES))
            .order_by(TenantPackBinding.id.desc())
            .first()
        )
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
            records = entry.get("records") if isinstance(entry, dict) else None
            if not isinstance(records, list):
                continue
            asset = cur_table_assets.get(key)
            if asset is None:
                continue  # reported as ASSET_MISSING above
            try:
                # shortcut: counts are capped at 20000 rows per table for dry-run comparison
                current = await _list_records(adapter, ctx, _table_ref(asset), limit=20001)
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

        return {
            "ok": not differences,
            "snapshot_id": snap.id,
            "tenant_id": tenant.id,
            "differences": differences,
            "checked_at": utcnow().isoformat(),
        }
