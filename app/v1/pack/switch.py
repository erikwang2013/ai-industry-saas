# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Controlled pack switch (SW1-SW10) and archive cleanup (MP-ENG-09/10/14)."""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from app.adapters.base import AdapterContext, PlatformError, QuerySpec, TableRef
from app.db import utcnow
from app.errors import AppError, ErrorCode
from app.models import (
    PackArchive, PackInstalledAsset, PackInstalledDefinition, PackOperationRecord,
    PackSnapshot, RuntimeAuditLog, Tenant, TenantPackBinding,
)
from app.v1.pack.installer import PackEngine
from app.v1.pack.manifest import evaluate_platform_capabilities, get_capability_matrix, json_safe
from app.v1.pack.registry import PackRegistryService
from app.v1.pack.snapshot import write_snapshot

APPROVER_ROLES = ("tenant_owner", "platform_admin")
PLATFORM_DELETE_TYPES = ("table", "field", "view", "form", "permission", "automation", "dashboard", "webhook")
MIGRATE_TABLES = ("base_dictionary_item", "base_partner_master")


def _as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _iso(dt: datetime | None) -> str | None:
    value = _as_utc(dt)
    return value.isoformat() if value else None


class SwitchService:
    def __init__(self, db: Session, adapter_factory=None, snapshot_dir=None, retention_days: int = 90):
        self.db = db
        self._adapter_factory = adapter_factory
        self.snapshot_dir = snapshot_dir
        self.retention_days = retention_days
        self.engine = PackEngine(db, adapter_factory=adapter_factory)

    # --- helpers ----------------------------------------------------------
    def _load_tenant(self, tenant_id: int) -> Tenant:
        tenant = self.db.get(Tenant, tenant_id)
        if tenant is None:
            raise AppError(ErrorCode.NOT_FOUND, f"tenant {tenant_id} not found", 404)
        return tenant

    def _load_op(self, operation_id: int) -> PackOperationRecord:
        op = self.db.get(PackOperationRecord, operation_id)
        if op is None:
            raise AppError(ErrorCode.NOT_FOUND, f"operation {operation_id} not found", 404)
        if op.op_type != "switch":
            raise AppError(ErrorCode.VALIDATION_ERROR, f"operation {operation_id} is not a pack switch", 422)
        return op

    def _load_target_pack(self, op: PackOperationRecord):
        pack = PackRegistryService(self.db).get_pack(op.to_pack_id, op.to_version, status="published")
        if not PackRegistryService.get_definitions(pack):
            raise AppError(ErrorCode.PACK_NOT_FOUND,
                           f"pack {op.to_pack_id}@{op.to_version} has no stored definitions", 404)
        return pack

    @staticmethod
    def _sw(op: PackOperationRecord) -> dict[str, Any]:
        return dict((op.preview_report or {}).get("switch") or {})

    def _update(self, op: PackOperationRecord, *, sw: dict | None = None, report: dict | None = None) -> None:
        doc = dict(op.preview_report or {})
        if sw is not None:
            cur = dict(doc.get("switch") or {})
            cur.update(sw)
            doc["switch"] = cur
        if report is not None:
            doc.update(report)
        op.preview_report = json_safe(doc)

    @staticmethod
    def _log(op: PackOperationRecord, step: str, status: str = "done", **extra: Any) -> None:
        log = list(op.migration_log or [])
        log.append(json_safe({"step": step, "status": status, "at": utcnow().isoformat(), **extra}))
        op.migration_log = log

    def _audit(self, action: str, tenant_id: int | None, actor: str | None, object_type: str,
               object_id: str | None, *, before: dict | None = None, after: dict | None = None,
               pack_id: str | None = None, pack_version: str | None = None,
               result: str = "ok", reason: str | None = None) -> None:
        self.db.add(RuntimeAuditLog(
            tenant_id=tenant_id, actor_type="human" if actor else "system", actor_id=actor or "system",
            action=action, object_type=object_type, object_id=object_id,
            before_json=json_safe(before) if before is not None else None,
            after_json=json_safe(after) if after is not None else None,
            pack_id=pack_id, pack_version=pack_version, result=result, reason=reason,
        ))

    @staticmethod
    def _ctx(tenant: Tenant, request_id: str) -> AdapterContext:
        return AdapterContext(tenant_id=tenant.id, platform=tenant.platform, request_id=request_id)

    def _old_binding(self, op: PackOperationRecord) -> TenantPackBinding | None:
        binding_id = self._sw(op).get("old_binding_id")
        binding = self.db.get(TenantPackBinding, binding_id) if binding_id else None
        if binding is None:
            binding = (
                self.db.query(TenantPackBinding)
                .filter(
                    TenantPackBinding.tenant_id == op.tenant_id,
                    TenantPackBinding.pack_id == op.from_pack_id,
                    TenantPackBinding.pack_version == op.from_version,
                )
                .order_by(TenantPackBinding.id.desc())
                .first()
            )
        return binding

    def _target_binding(self, op: PackOperationRecord) -> TenantPackBinding | None:
        return (
            self.db.query(TenantPackBinding)
            .filter(
                TenantPackBinding.tenant_id == op.tenant_id,
                TenantPackBinding.pack_id == op.to_pack_id,
                TenantPackBinding.pack_version == op.to_version,
            )
            .order_by(TenantPackBinding.id.desc())
            .first()
        )

    @staticmethod
    def _serialize_binding(binding: TenantPackBinding | None) -> dict[str, Any] | None:
        if binding is None:
            return None
        return {
            "id": binding.id, "tenant_id": binding.tenant_id, "pack_id": binding.pack_id,
            "pack_version": binding.pack_version, "binding_status": binding.binding_status,
            "resource_namespace": binding.resource_namespace,
            "config_snapshot": binding.config_snapshot,
            "installed_at": _iso(binding.installed_at), "activated_at": _iso(binding.activated_at),
            "archived_at": _iso(binding.archived_at),
        }

    def _serialize_op(self, op: PackOperationRecord) -> dict[str, Any]:
        binding = self._target_binding(op) or self._old_binding(op)
        return {
            "operation_id": op.id, "id": op.id, "tenant_id": op.tenant_id, "op_type": op.op_type,
            "from_pack_id": op.from_pack_id, "from_version": op.from_version,
            "to_pack_id": op.to_pack_id, "to_version": op.to_version,
            "status": op.status, "preview_report": op.preview_report,
            "migration_log": op.migration_log or [], "error_message": op.error_message,
            "rollback_point": op.rollback_point, "requested_by": op.requested_by,
            "executed_by": op.executed_by, "started_at": _iso(op.started_at),
            "finished_at": _iso(op.finished_at), "created_at": _iso(op.created_at),
            "updated_at": _iso(op.updated_at),
            "binding": self._serialize_binding(binding),
        }

    @staticmethod
    def _serialize_archive(row: PackArchive) -> dict[str, Any]:
        return {
            "id": row.id, "tenant_id": row.tenant_id, "pack_id": row.pack_id,
            "pack_version": row.pack_version, "binding_id": row.binding_id,
            "operation_id": row.operation_id, "archive_namespace": row.archive_namespace,
            "status": row.status, "snapshot_id": row.snapshot_id,
            "retention_until": _iso(row.retention_until), "requested_by": row.requested_by,
            "first_approver": row.first_approver, "second_approver": row.second_approver,
            "cleaned_at": _iso(row.cleaned_at), "proof_json": row.proof_json,
            "created_at": _iso(row.created_at), "updated_at": _iso(row.updated_at),
        }

    @staticmethod
    def _serialize_snapshot(row: PackSnapshot) -> dict[str, Any]:
        return {
            "id": row.id, "tenant_id": row.tenant_id, "operation_id": row.operation_id,
            "snapshot_type": row.snapshot_type, "storage_path": row.storage_path,
            "checksum": row.checksum, "size_bytes": row.size_bytes,
            "row_counts": row.row_counts, "created_at": _iso(row.created_at),
        }

    @staticmethod
    def _table_ref(asset: PackInstalledAsset) -> TableRef:
        ref = asset.platform_ref or {}
        return TableRef(
            table_id=str(ref.get("table_id") or ""),
            name=str(ref.get("name") or ""),
            key=str(ref.get("key") or asset.asset_key),
        )

    async def _export_table(self, adapter: Any, ctx: AdapterContext, asset: PackInstalledAsset) -> list[dict]:
        table_ref = self._table_ref(asset)
        records: list[dict] = []
        cursor = None
        while True:
            page = await adapter.list_records(ctx, table_ref, QuerySpec(limit=100, cursor=cursor))
            for rec in page.items:
                records.append({"id": rec.id, "fields": rec.fields, "created_at": rec.created_at,
                                "updated_at": rec.updated_at, "version": rec.version})
            next_cursor = getattr(page, "next_cursor", None)
            if not next_cursor or next_cursor == cursor:
                break
            cursor = next_cursor
        return records

    @staticmethod
    def _require_active(op: PackOperationRecord) -> None:
        if op.status in ("rolled_back", "rejected"):
            raise AppError(ErrorCode.VALIDATION_ERROR, f"switch operation is {op.status}", 409)

    # --- SW1 request ------------------------------------------------------
    async def request_switch(self, tenant_id: int, to_pack_id: str, to_version: str,
                             reason: str, requested_by: str) -> dict:
        tenant = self._load_tenant(tenant_id)
        if tenant.status != "active":
            raise AppError(ErrorCode.VALIDATION_ERROR, f"tenant {tenant_id} is {tenant.status}, expected active", 422)
        binding = (
            self.db.query(TenantPackBinding)
            .filter(TenantPackBinding.tenant_id == tenant_id, TenantPackBinding.binding_status == "active")
            .order_by(TenantPackBinding.id.desc())
            .first()
        )
        if binding is None:
            raise AppError(ErrorCode.VALIDATION_ERROR, f"tenant {tenant_id} has no active pack binding", 422)
        pack = PackRegistryService(self.db).get_pack(to_pack_id, to_version, status="published")
        if not PackRegistryService.get_definitions(pack):
            raise AppError(ErrorCode.PACK_NOT_FOUND,
                           f"pack {to_pack_id}@{to_version} has no stored definitions", 404)
        if binding.pack_id == to_pack_id and binding.pack_version == to_version:
            raise AppError(ErrorCode.VALIDATION_ERROR, "target pack/version is already active on tenant", 422)
        op = PackOperationRecord(
            tenant_id=tenant.id, op_type="switch",
            from_pack_id=binding.pack_id, from_version=binding.pack_version,
            to_pack_id=to_pack_id, to_version=to_version, status="pending",
            preview_report={"reason": reason or "", "approvals": {}, "switch": {"old_binding_id": binding.id}},
            migration_log=[], requested_by=requested_by,
            idempotency_key=f"switch:{tenant.id}:{uuid.uuid4().hex}",
        )
        self.db.add(op)
        self.db.flush()
        self._log(op, "request", "done", actor=requested_by, reason=reason or "")
        self._audit("pack.switch.request", tenant.id, requested_by, "pack_operation_record", str(op.id),
                    after={"operation_id": op.id, "from_pack_id": op.from_pack_id, "from_version": op.from_version,
                           "to_pack_id": op.to_pack_id, "to_version": op.to_version, "reason": reason or ""},
                    pack_id=op.to_pack_id, pack_version=op.to_version)
        self.db.commit()
        self.db.refresh(op)
        return self._serialize_op(op)

    # --- SW2 impact report ------------------------------------------------
    async def impact_report(self, operation_id: int, actor: str) -> dict:
        op = self._load_op(operation_id)
        if op.status not in ("pending", "approved"):
            raise AppError(ErrorCode.VALIDATION_ERROR, f"impact report not allowed in status {op.status}", 422)
        tenant = self._load_tenant(op.tenant_id)
        adapter = self.engine._get_adapter(tenant)
        ctx = self._ctx(tenant, f"switch-impact:{op.id}")
        old_assets = (
            self.db.query(PackInstalledAsset)
            .filter(
                PackInstalledAsset.tenant_id == tenant.id,
                PackInstalledAsset.pack_id == op.from_pack_id,
                PackInstalledAsset.pack_version == op.from_version,
                PackInstalledAsset.asset_type == "table",
                PackInstalledAsset.status == "active",
            )
            .order_by(PackInstalledAsset.id.asc())
            .all()
        )
        row_counts: dict[str, int] = {}
        for asset in old_assets:
            try:
                row_counts[asset.asset_key] = len(await self._export_table(adapter, ctx, asset))
            except Exception as exc:  # noqa: BLE001 - report degrades instead of failing
                row_counts[asset.asset_key] = {"error": str(exc)}
        total_rows = sum(v for v in row_counts.values() if isinstance(v, int))

        pack = self._load_target_pack(op)
        definitions = PackRegistryService.get_definitions(pack)
        matrix = get_capability_matrix(tenant.platform, self.db)
        entries, blockers, warnings = evaluate_platform_capabilities(
            pack.manifest or {}, tenant.platform, matrix)
        planned_namespace = self._sw(op).get("archive_namespace") or \
            f"archive_{tenant.id}_{utcnow().strftime('%Y%m%d%H%M%S')}"
        report = {
            "tenant_id": tenant.id,
            "from_pack": {"pack_id": op.from_pack_id, "version": op.from_version},
            "to_pack": {"pack_id": op.to_pack_id, "version": op.to_version},
            "table_row_counts": row_counts,
            "total_rows": total_rows,
            "target_resources": PackEngine._resource_plan(pack.pack_id, definitions, matrix),
            "capabilities": entries,
            "capability_blockers": blockers,
            "capability_warnings": warnings,
            "archive_policy": {
                "strategy": "rename_prefix_archive",
                "archive_namespace": planned_namespace,
                "retention_days": self.retention_days,
                "retention": "archive export and platform resources are kept until retention expiry and dual-approval cleanup",
            },
            "estimated_steps": ["freeze", "snapshot", "archive", "install_target",
                                "mapping_preview", "migrate", "activate"],
            "estimated_minutes": 5 + int(total_rows / 1000),
            "attachments_note": "attachments stay in platform storage; the snapshot export lists references and links",
        }
        op = self._load_op(operation_id)
        self._update(op, sw={"archive_namespace": planned_namespace, "impact_computed": True},
                     report={"impact": report})
        self._log(op, "impact", "done", actor=actor, total_rows=total_rows)
        self._audit("pack.switch.impact", tenant.id, actor, "pack_operation_record", str(op.id),
                    after={"operation_id": op.id, "total_rows": total_rows, "blockers": blockers},
                    pack_id=op.to_pack_id, pack_version=op.to_version)
        self.db.commit()
        self.db.refresh(op)
        return {"operation_id": op.id, "impact": report}

    # --- SW3 approvals ----------------------------------------------------
    async def approve(self, operation_id: int, approver: str, role: str,
                      approve: bool = True, comment: str = "") -> dict:
        op = self._load_op(operation_id)
        if role not in APPROVER_ROLES:
            raise AppError(ErrorCode.VALIDATION_ERROR, f"invalid approver role: {role}", 422)
        if op.status != "pending":
            raise AppError(ErrorCode.VALIDATION_ERROR, f"operation status is {op.status}, expected pending", 422)
        report = dict(op.preview_report or {})
        if not report.get("impact"):
            raise AppError(ErrorCode.VALIDATION_ERROR, "impact report must be computed before approval", 422)
        if approver == op.requested_by:
            raise AppError(ErrorCode.SELF_APPROVAL_FORBIDDEN,
                           "requester cannot approve their own switch request", 422)
        approvals = dict(report.get("approvals") or {})
        if not approve:
            op.status = "rejected"
            op.finished_at = utcnow()
            self._update(op, sw={"rejected_by": {"approver": approver, "role": role,
                                                 "comment": comment or "", "at": utcnow().isoformat()}})
            self._log(op, "approve", "rejected", actor=approver, role=role)
            self._audit("pack.switch.approve", op.tenant_id, approver, "pack_operation_record", str(op.id),
                        after={"operation_id": op.id, "role": role, "decision": "rejected"},
                        pack_id=op.to_pack_id, pack_version=op.to_version, result="rejected",
                        reason=comment or None)
            self.db.commit()
            self.db.refresh(op)
            return self._serialize_op(op)
        if role in approvals:
            raise AppError(ErrorCode.VALIDATION_ERROR, f"role {role} has already approved", 422)
        approvals[role] = {"approver": approver, "comment": comment or "", "at": utcnow().isoformat()}
        report["approvals"] = approvals
        op.preview_report = json_safe(report)
        if set(APPROVER_ROLES) <= set(approvals):
            op.status = "approved"
        self._log(op, "approve", "done", actor=approver, role=role, completed=op.status == "approved")
        self._audit("pack.switch.approve", op.tenant_id, approver, "pack_operation_record", str(op.id),
                    after={"operation_id": op.id, "role": role, "approvals": sorted(approvals),
                           "status": op.status},
                    pack_id=op.to_pack_id, pack_version=op.to_version)
        self.db.commit()
        self.db.refresh(op)
        return self._serialize_op(op)

    # --- SW4 freeze -------------------------------------------------------
    async def freeze(self, operation_id: int, actor: str) -> dict:
        op = self._load_op(operation_id)
        self._require_active(op)
        if op.status != "approved":
            raise AppError(ErrorCode.PACK_SWITCH_APPROVAL_REQUIRED,
                           "switch must be approved by both tenant_owner and platform_admin before freezing", 403)
        if self._sw(op).get("frozen"):
            return self._serialize_op(op)
        tenant = self._load_tenant(op.tenant_id)
        binding = self._old_binding(op)
        if binding is None:
            raise AppError(ErrorCode.VALIDATION_ERROR, "old pack binding not found", 422)
        tenant.status = "frozen"
        binding.binding_status = "frozen"
        if op.started_at is None:
            op.started_at = utcnow()
        self._update(op, sw={"frozen": True})
        self._log(op, "freeze", "done", actor=actor, binding_id=binding.id)
        self._audit("pack.switch.freeze", tenant.id, actor, "pack_operation_record", str(op.id),
                    after={"operation_id": op.id, "tenant_status": "frozen", "binding_status": "frozen"},
                    pack_id=op.from_pack_id, pack_version=op.from_version)
        self.db.commit()
        self.db.refresh(op)
        return self._serialize_op(op)

    # --- SW5 snapshot -----------------------------------------------------
    async def snapshot(self, operation_id: int, actor: str) -> dict:
        op = self._load_op(operation_id)
        self._require_active(op)
        sw = self._sw(op)
        if op.status != "approved" or not sw.get("frozen"):
            raise AppError(ErrorCode.VALIDATION_ERROR, "switch must be frozen before snapshot", 422)
        if sw.get("snapshot_id"):
            row = self.db.get(PackSnapshot, sw["snapshot_id"])
            if row is not None:
                return {**self._serialize_op(op), "snapshot": self._serialize_snapshot(row)}
        tenant = self._load_tenant(op.tenant_id)
        adapter = self.engine._get_adapter(tenant)
        ctx = self._ctx(tenant, f"switch-snapshot:{op.id}")
        assets = (
            self.db.query(PackInstalledAsset)
            .filter(PackInstalledAsset.tenant_id == tenant.id,
                    PackInstalledAsset.pack_id == op.from_pack_id,
                    PackInstalledAsset.pack_version == op.from_version)
            .order_by(PackInstalledAsset.id.asc())
            .all()
        )
        defs = (
            self.db.query(PackInstalledDefinition)
            .filter(PackInstalledDefinition.tenant_id == tenant.id,
                    PackInstalledDefinition.pack_id == op.from_pack_id,
                    PackInstalledDefinition.pack_version == op.from_version)
            .order_by(PackInstalledDefinition.id.asc())
            .all()
        )
        tables: dict[str, list[dict]] = {}
        row_counts: dict[str, Any] = {}
        for asset in assets:
            if asset.asset_type == "table" and asset.status == "active":
                try:
                    records = await self._export_table(adapter, ctx, asset)
                    tables[asset.asset_key] = records
                    row_counts[asset.asset_key] = len(records)
                except Exception as exc:  # noqa: BLE001 - export records the failure
                    row_counts[asset.asset_key] = {"error": str(exc)}
        binding = self._old_binding(op)
        data = {
            "tenant_id": tenant.id,
            "from_pack": {"pack_id": op.from_pack_id, "version": op.from_version},
            "binding": self._serialize_binding(binding),
            "tables": tables,
            "assets": [{"asset_type": a.asset_type, "asset_key": a.asset_key,
                        "platform_ref": a.platform_ref, "checksum": a.checksum,
                        "meta": a.meta, "status": a.status} for a in assets],
            "definitions": [{"def_type": d.def_type, "code": d.code,
                             "body_json": d.body_json, "checksum": d.checksum} for d in defs],
            "attachments_note": "attachment binaries remain in platform storage; links are exported in record fields",
            "exported_at": utcnow().isoformat(),
        }
        row_counts["assets"] = len(assets)
        row_counts["definitions"] = len(defs)
        snap = write_snapshot(self.db, tenant.id, op.id, data=data, snapshot_type="switch_export",
                              storage_dir=self.snapshot_dir, row_counts=row_counts, commit=True)
        op = self._load_op(operation_id)
        op.rollback_point = str(snap.id)
        self._update(op, sw={"snapshot_id": snap.id, "snapshot_at": utcnow().isoformat()})
        self._log(op, "snapshot", "done", actor=actor, snapshot_id=snap.id)
        self._audit("pack.switch.snapshot", tenant.id, actor, "pack_snapshot", str(snap.id),
                    after={"operation_id": op.id, "snapshot_id": snap.id, "row_counts": row_counts},
                    pack_id=op.from_pack_id, pack_version=op.from_version)
        self.db.commit()
        self.db.refresh(op)
        return {**self._serialize_op(op), "snapshot": self._serialize_snapshot(snap)}

    # --- SW6 archive old pack --------------------------------------------
    async def archive(self, operation_id: int, actor: str) -> dict:
        op = self._load_op(operation_id)
        self._require_active(op)
        sw = self._sw(op)
        if op.status != "approved" or not sw.get("snapshot_id"):
            raise AppError(ErrorCode.VALIDATION_ERROR, "switch snapshot must be completed before archive", 422)
        if sw.get("archived"):
            existing = self.db.get(PackArchive, sw.get("archive_id"))
            if existing is not None:
                return {**self._serialize_op(op), "archive": self._serialize_archive(existing),
                        "archive_id": existing.id}
        tenant = self._load_tenant(op.tenant_id)
        old_binding = self._old_binding(op)
        if old_binding is None:
            raise AppError(ErrorCode.VALIDATION_ERROR, "old pack binding not found", 422)
        now = utcnow()
        old_binding.binding_status = "archived"
        old_binding.archived_at = now
        prefix = f"a{op.id}:"
        assets = (
            self.db.query(PackInstalledAsset)
            .filter(PackInstalledAsset.tenant_id == tenant.id,
                    PackInstalledAsset.pack_id == op.from_pack_id,
                    PackInstalledAsset.pack_version == op.from_version)
            .all()
        )
        for asset in assets:
            if not asset.asset_key.startswith(prefix):
                asset.asset_key = f"{prefix}{asset.asset_key}"
            asset.status = "archived"
        for row in (
            self.db.query(PackInstalledDefinition)
            .filter(PackInstalledDefinition.tenant_id == tenant.id,
                    PackInstalledDefinition.pack_id == op.from_pack_id,
                    PackInstalledDefinition.pack_version == op.from_version)
            .all()
        ):
            if not row.code.startswith(prefix):
                row.code = f"{prefix}{row.code}"
        archive_row = PackArchive(
            tenant_id=tenant.id, binding_id=old_binding.id, operation_id=op.id,
            pack_id=op.from_pack_id, pack_version=op.from_version,
            archive_namespace=sw.get("archive_namespace") or
            f"archive_{tenant.id}_{now.strftime('%Y%m%d%H%M%S')}",
            status="archived", snapshot_id=sw.get("snapshot_id"),
            retention_until=now + timedelta(days=self.retention_days), requested_by=actor,
        )
        self.db.add(archive_row)
        self.db.flush()
        disable_errors: list[dict] = []
        adapter = self.engine._get_adapter(tenant)
        ctx = self._ctx(tenant, f"switch-archive:{op.id}")
        for asset in assets:
            if asset.asset_type != "automation":
                continue
            if (asset.meta or {}).get("trigger_owner") != "platform":
                continue
            try:
                await adapter.enable_automation(ctx, asset.platform_ref or {}, False)
            except (PlatformError, NotImplementedError) as exc:
                disable_errors.append({"asset_key": asset.asset_key, "error": str(exc)})
        self._update(op, sw={"archived": True, "archive_id": archive_row.id,
                             "automation_disable_errors": disable_errors})
        self._log(op, "archive", "done", actor=actor, archive_id=archive_row.id,
                  archived_assets=len(assets), automation_disable_errors=len(disable_errors))
        self._audit("pack.switch.archive", tenant.id, actor, "pack_archive", str(archive_row.id),
                    after={"operation_id": op.id, "archive_id": archive_row.id,
                           "archive_namespace": archive_row.archive_namespace,
                           "archived_assets": len(assets)},
                    pack_id=op.from_pack_id, pack_version=op.from_version)
        self.db.commit()
        self.db.refresh(op)
        self.db.refresh(archive_row)
        return {**self._serialize_op(op), "archive": self._serialize_archive(archive_row),
                "archive_id": archive_row.id}

    # --- SW7 install target pack -----------------------------------------
    def _restore_tenant_frozen(self, tenant_id: int) -> None:
        self.db.rollback()
        self.db.expire_all()
        tenant = self.db.get(Tenant, tenant_id)
        if tenant is not None and tenant.status != "frozen":
            tenant.status = "frozen"
            self.db.commit()

    def _record_install_failure(self, operation_id: int, exc: Exception | str, **extra: Any) -> None:
        self.db.rollback()
        self.db.expire_all()
        op = self.db.get(PackOperationRecord, operation_id)
        if op is None:
            return
        self._log(op, "install_target", "failed", error=str(exc), **extra)
        self._update(op, sw={"target_install_error": str(exc)})
        self.db.commit()

    async def install_target(self, operation_id: int, actor: str) -> dict:
        op = self._load_op(operation_id)
        self._require_active(op)
        sw = self._sw(op)
        if op.status != "approved" or not sw.get("archived"):
            raise AppError(ErrorCode.VALIDATION_ERROR, "old pack must be archived before installing target", 422)
        existing_op_id = sw.get("target_install_operation_id")
        if existing_op_id:
            existing = self.db.get(PackOperationRecord, existing_op_id)
            if existing is not None:
                return {**self._serialize_op(op),
                        "target_install_operation_id": existing_op_id,
                        "target_binding_id": sw.get("target_binding_id"),
                        "target_preview_operation_id": sw.get("target_preview_operation_id")}
        tenant = self._load_tenant(op.tenant_id)
        pack = self._load_target_pack(op)
        matrix = get_capability_matrix(tenant.platform, self.db)
        _, blockers, _ = evaluate_platform_capabilities(pack.manifest or {}, tenant.platform, matrix)
        if blockers:
            code = (ErrorCode.PACK_INCOMPATIBLE if blockers[0].get("code") == "PACK_INCOMPATIBLE"
                    else ErrorCode.PLATFORM_CAPABILITY_MISSING)
            self._restore_tenant_frozen(tenant.id)
            self._record_install_failure(operation_id, blockers[0].get("message", "capability blocker"),
                                         blockers=blockers)
            raise AppError(code, blockers[0].get("message", "platform capability missing"), 422,
                           details={"blockers": blockers})

        tenant = self._load_tenant(tenant.id)
        tenant.status = "provisioning"
        self.db.commit()
        try:
            preview = await self.engine.preview(tenant.id, op.to_pack_id, op.to_version, None, actor=actor)
        except Exception as exc:
            self._restore_tenant_frozen(tenant.id)
            self._record_install_failure(operation_id, exc)
            raise
        preview_op_id = preview.get("operation_id")
        if not preview.get("compatible"):
            self._restore_tenant_frozen(tenant.id)
            self._record_install_failure(operation_id, "target pack is not compatible", blockers=preview.get("blockers") or [])
            op_now = self.db.get(PackOperationRecord, operation_id)
            if op_now is not None:
                self._update(op_now, sw={"target_preview_operation_id": preview_op_id})
                self.db.commit()
            raise AppError(ErrorCode.PACK_INCOMPATIBLE, "target pack is not compatible with tenant platform",
                           422, details={"blockers": preview.get("blockers") or []})
        try:
            result = await self.engine.install(
                tenant.id, op.to_pack_id, op.to_version, {}, preview["confirm_token"],
                idempotency_key=f"switch-install:{operation_id}", actor=actor,
            )
        except Exception as exc:
            self._restore_tenant_frozen(tenant.id)
            self._record_install_failure(operation_id, exc)
            self.db.expire_all()
            op_now = self.db.get(PackOperationRecord, operation_id)
            if op_now is not None:
                self._update(op_now, sw={"target_preview_operation_id": preview_op_id})
                self.db.commit()
            raise

        target_op_id = result.get("operation_id")
        target_binding_id = (result.get("binding") or {}).get("id")
        self.db.expire_all()
        tenant = self._load_tenant(op.tenant_id)
        tenant.status = "frozen"
        op = self._load_op(operation_id)
        self._update(op, sw={
            "target_install_operation_id": target_op_id,
            "target_binding_id": target_binding_id,
            "target_preview_operation_id": preview_op_id,
        })
        self._log(op, "install_target", "done", actor=actor, target_install_operation_id=target_op_id,
                  target_binding_id=target_binding_id)
        self._audit("pack.switch.install", op.tenant_id, actor, "pack_operation_record", str(op.id),
                    after={"operation_id": op.id, "target_install_operation_id": target_op_id,
                           "target_binding_id": target_binding_id},
                    pack_id=op.to_pack_id, pack_version=op.to_version)
        self.db.commit()
        self.db.refresh(op)
        return {**self._serialize_op(op),
                "target_install_operation_id": target_op_id,
                "target_binding_id": target_binding_id,
                "target_preview_operation_id": preview_op_id}

    # --- SW8 mapping preview / migrate -----------------------------------
    async def mapping_preview(self, operation_id: int, actor: str) -> dict:
        op = self._load_op(operation_id)
        self._require_active(op)
        sw = self._sw(op)
        if not sw.get("target_install_operation_id"):
            raise AppError(ErrorCode.VALIDATION_ERROR, "target pack must be installed before mapping preview", 422)
        prefix = f"a{op.id}:"
        old_roles = self.db.query(PackInstalledDefinition).filter(
            PackInstalledDefinition.tenant_id == op.tenant_id,
            PackInstalledDefinition.pack_id == op.from_pack_id,
            PackInstalledDefinition.pack_version == op.from_version,
            PackInstalledDefinition.def_type == "role",
        ).all()
        new_roles = self.db.query(PackInstalledDefinition).filter(
            PackInstalledDefinition.tenant_id == op.tenant_id,
            PackInstalledDefinition.pack_id == op.to_pack_id,
            PackInstalledDefinition.pack_version == op.to_version,
            PackInstalledDefinition.def_type == "role",
        ).all()
        new_by_archetype: dict[str, str] = {}
        for row in sorted(new_roles, key=lambda r: r.code):
            arch = (row.body_json or {}).get("archetype")
            if arch:
                new_by_archetype.setdefault(str(arch), row.code)
        role_mapping = []
        for row in sorted(old_roles, key=lambda r: r.code):
            code = row.code[len(prefix):] if row.code.startswith(prefix) else row.code
            body = row.body_json or {}
            arch = body.get("archetype")
            mapped = new_by_archetype.get(str(arch)) if arch else None
            role_mapping.append({"old_role": code, "old_name": body.get("name") or code,
                                 "archetype": arch, "new_role": mapped, "matched": mapped is not None})

        def _dict_codes(pack_id: str, version: str, strip: bool) -> set[str]:
            rows = self.db.query(PackInstalledAsset).filter(
                PackInstalledAsset.tenant_id == op.tenant_id,
                PackInstalledAsset.pack_id == pack_id,
                PackInstalledAsset.pack_version == version,
                PackInstalledAsset.asset_type == "dictionary",
            ).all()
            out = set()
            for row in rows:
                c = row.asset_key[len(prefix):] if strip and row.asset_key.startswith(prefix) else row.asset_key
                out.add(c)
            return out

        old_dicts = _dict_codes(op.from_pack_id, op.from_version, True)
        new_dicts = _dict_codes(op.to_pack_id, op.to_version, False)

        tenant = self._load_tenant(op.tenant_id)
        adapter = self.engine._get_adapter(tenant)
        ctx = self._ctx(tenant, f"switch-mapping:{op.id}")
        old_tables = {
            self._strip_key(a.asset_key, prefix): a
            for a in self.db.query(PackInstalledAsset).filter(
                PackInstalledAsset.tenant_id == op.tenant_id,
                PackInstalledAsset.pack_id == op.from_pack_id,
                PackInstalledAsset.pack_version == op.from_version,
                PackInstalledAsset.asset_type == "table",
            ).all()
        }
        base_counts: dict[str, Any] = {}
        for key in ("base_user", "base_partner_master"):
            asset = old_tables.get(key)
            if asset is None:
                base_counts[key] = None
                continue
            try:
                base_counts[key] = len(await self._export_table(adapter, ctx, asset))
            except Exception as exc:  # noqa: BLE001
                base_counts[key] = {"error": str(exc)}
        report = {
            "operation_id": op.id,
            "role_mapping": role_mapping,
            "dictionaries": {
                "old_codes": sorted(old_dicts), "new_codes": sorted(new_dicts),
                "shared_codes": sorted(old_dicts & new_dicts),
                "old_only": sorted(old_dicts - new_dicts), "new_only": sorted(new_dicts - old_dicts),
            },
            "base_master_data": {
                **base_counts,
                "note": "base_dictionary_item and base_partner_master can be migrated via POST migrate; business tables are not migrated",
            },
            "dry_run": True,
        }
        op = self._load_op(operation_id)
        self._update(op, sw={"mapping_preview": report})
        self._log(op, "mapping_preview", "done", actor=actor, roles=len(role_mapping))
        self._audit("pack.switch.mapping", op.tenant_id, actor, "pack_operation_record", str(op.id),
                    after={"operation_id": op.id, "roles_matched": sum(1 for r in role_mapping if r["matched"])},
                    pack_id=op.to_pack_id, pack_version=op.to_version)
        self.db.commit()
        self.db.refresh(op)
        return {**self._serialize_op(op), "mapping_preview": report}

    @staticmethod
    def _strip_key(key: str, prefix: str) -> str:
        return key[len(prefix):] if key.startswith(prefix) else key

    def _load_snapshot_tables(self, op: PackOperationRecord, data: Any) -> dict[str, list]:
        if data is None:
            snapshot_id = self._sw(op).get("snapshot_id")
            row = self.db.get(PackSnapshot, snapshot_id) if snapshot_id else None
            if row is None:
                raise AppError(ErrorCode.VALIDATION_ERROR, "switch snapshot not found for migration", 422)
            path = Path(row.storage_path)
            if not path.is_file():
                raise AppError(ErrorCode.VALIDATION_ERROR, "switch snapshot file is missing", 422)
            data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("tables"), dict):
            return data["tables"]
        if isinstance(data, dict):
            return {k: v for k, v in data.items() if isinstance(v, list)}
        raise AppError(ErrorCode.VALIDATION_ERROR, "migration data must be an object", 422)

    async def migrate(self, operation_id: int, actor: str, data: dict | None = None) -> dict:
        op = self._load_op(operation_id)
        self._require_active(op)
        sw = self._sw(op)
        if not sw.get("target_install_operation_id"):
            raise AppError(ErrorCode.VALIDATION_ERROR, "target pack must be installed before migration", 422)
        tables = self._load_snapshot_tables(op, data)
        tables = {self._strip_key(k, f"a{op.id}:"): v for k, v in tables.items()}
        tenant = self._load_tenant(op.tenant_id)
        adapter = self.engine._get_adapter(tenant)
        ctx = self._ctx(tenant, f"switch-migrate:{op.id}")
        new_assets = {
            a.asset_key: a
            for a in self.db.query(PackInstalledAsset).filter(
                PackInstalledAsset.tenant_id == op.tenant_id,
                PackInstalledAsset.pack_id == op.to_pack_id,
                PackInstalledAsset.pack_version == op.to_version,
                PackInstalledAsset.asset_type == "table",
                PackInstalledAsset.status == "active",
            ).all()
        }
        result: dict[str, Any] = {"operation_id": op.id, "tables": {}, "migrated": 0, "skipped": 0, "errors": []}
        for key in MIGRATE_TABLES:
            rows = tables.get(key) or []
            target = new_assets.get(key)
            entry: dict[str, Any] = {"migrated": 0, "skipped": 0, "existing": 0, "errors": []}
            if not rows:
                entry["skipped"] = 0
                result["tables"][key] = entry
                continue
            if target is None:
                entry["skipped"] = len(rows)
                entry["errors"].append({"error": f"target table asset {key} not found"})
                result["tables"][key] = entry
                result["skipped"] += entry["skipped"]
                result["errors"].extend([{"table": key, **e} for e in entry["errors"]])
                continue
            existing = await self._export_table(adapter, ctx, target)
            entry["existing"] = len(existing)
            if existing:
                entry["skipped"] = len(rows)
                result["tables"][key] = entry
                result["skipped"] += len(rows)
                continue
            table_ref = self._table_ref(target)
            for idx, row in enumerate(rows):
                if not isinstance(row, dict):
                    entry["errors"].append({"index": idx, "error": "record must be an object"})
                    continue
                if isinstance(row.get("fields"), dict):
                    fields = dict(row["fields"])
                else:
                    fields = {k: v for k, v in row.items()
                              if k not in ("id", "created_at", "updated_at", "version")}
                if key == "base_dictionary_item" and "pack_id" in fields:
                    fields["pack_id"] = op.to_pack_id
                try:
                    await adapter.create_record(ctx, table_ref, fields)
                    entry["migrated"] += 1
                except Exception as exc:  # noqa: BLE001 - collected into error list
                    entry["errors"].append({"index": idx, "error": str(exc)})
            entry["skipped"] = len(rows) - entry["migrated"] - len(entry["errors"])
            result["tables"][key] = entry
            result["migrated"] += entry["migrated"]
            result["skipped"] += entry["skipped"]
            result["errors"].extend([{"table": key, **e} for e in entry["errors"]])
        op = self._load_op(operation_id)
        self._update(op, sw={"migration": result})
        self._log(op, "migrate", "done", actor=actor, migrated=result["migrated"],
                  skipped=result["skipped"], errors=len(result["errors"]))
        self._audit("pack.switch.migrate", op.tenant_id, actor, "pack_operation_record", str(op.id),
                    after={"operation_id": op.id, "migrated": result["migrated"],
                           "skipped": result["skipped"], "errors": result["errors"]},
                    pack_id=op.to_pack_id, pack_version=op.to_version)
        self.db.commit()
        self.db.refresh(op)
        return {**self._serialize_op(op), "migration": result}

    # --- SW9 activate / rollback -----------------------------------------
    def _force_cleanup_target(self, op: PackOperationRecord) -> None:
        target_binding = self._target_binding(op)
        if target_binding is not None and target_binding.binding_status != "archived":
            target_binding.binding_status = "archived"
            target_binding.archived_at = utcnow()
        for row in self.db.query(PackInstalledAsset).filter(
            PackInstalledAsset.tenant_id == op.tenant_id,
            PackInstalledAsset.pack_id == op.to_pack_id,
            PackInstalledAsset.pack_version == op.to_version,
        ).all():
            self.db.delete(row)
        for row in self.db.query(PackInstalledDefinition).filter(
            PackInstalledDefinition.tenant_id == op.tenant_id,
            PackInstalledDefinition.pack_id == op.to_pack_id,
            PackInstalledDefinition.pack_version == op.to_version,
        ).all():
            self.db.delete(row)

    async def _rollback_target_and_restore(self, operation_id: int, actor: str) -> PackOperationRecord:
        op = self._load_op(operation_id)
        sw = self._sw(op)
        target_op_id = sw.get("target_install_operation_id")
        if target_op_id:
            try:
                await self.engine.rollback(op.tenant_id, target_op_id, actor)
            except Exception:  # noqa: BLE001 - restore must proceed even if target cleanup fails
                self.db.rollback()
                self.db.expire_all()
                op = self._load_op(operation_id)
                self._force_cleanup_target(op)
        self.db.expire_all()
        op = self._load_op(operation_id)
        tenant = self._load_tenant(op.tenant_id)
        prefix = f"a{op.id}:"
        old_binding = self._old_binding(op)
        if old_binding is not None:
            old_binding.binding_status = "active"
            old_binding.archived_at = None
        for asset in self.db.query(PackInstalledAsset).filter(
            PackInstalledAsset.tenant_id == op.tenant_id,
            PackInstalledAsset.pack_id == op.from_pack_id,
            PackInstalledAsset.pack_version == op.from_version,
        ).all():
            if asset.asset_key.startswith(prefix):
                asset.asset_key = asset.asset_key[len(prefix):]
            if asset.status in ("archived", "active"):
                asset.status = "active"
        for row in self.db.query(PackInstalledDefinition).filter(
            PackInstalledDefinition.tenant_id == op.tenant_id,
            PackInstalledDefinition.pack_id == op.from_pack_id,
            PackInstalledDefinition.pack_version == op.from_version,
        ).all():
            if row.code.startswith(prefix):
                row.code = row.code[len(prefix):]
        for archive_row in self.db.query(PackArchive).filter(PackArchive.operation_id == op.id).all():
            archive_row.status = "rolled_back"
        tenant = self._load_tenant(op.tenant_id)
        tenant.status = "active"
        tenant.current_pack_id = old_binding.pack_id if old_binding is not None else op.from_pack_id
        tenant.current_pack_version = old_binding.pack_version if old_binding is not None else op.from_version
        try:
            adapter = self.engine._get_adapter(tenant)
            ctx = self._ctx(tenant, f"switch-rollback:{op.id}")
            for asset in self.db.query(PackInstalledAsset).filter(
                PackInstalledAsset.tenant_id == op.tenant_id,
                PackInstalledAsset.pack_id == op.from_pack_id,
                PackInstalledAsset.pack_version == op.from_version,
                PackInstalledAsset.asset_type == "automation",
            ).all():
                if (asset.meta or {}).get("trigger_owner") == "platform":
                    try:
                        await adapter.enable_automation(ctx, asset.platform_ref or {}, True)
                    except (PlatformError, NotImplementedError):
                        pass
        except Exception:  # noqa: BLE001 - best effort; DB state restore still proceeds
            pass
        return op

    async def activate(self, operation_id: int, actor: str) -> dict:
        op = self._load_op(operation_id)
        if op.status == "succeeded":
            return self._serialize_op(op)
        if op.status in ("rolled_back", "rejected"):
            raise AppError(ErrorCode.VALIDATION_ERROR, f"switch operation is {op.status}", 409)
        target_op_id = self._sw(op).get("target_install_operation_id")
        if not target_op_id:
            raise AppError(ErrorCode.VALIDATION_ERROR, "target pack has not been installed", 422)
        tenant = self._load_tenant(op.tenant_id)
        binding = self._target_binding(op)
        if binding is None or binding.binding_status != "installing":
            raise AppError(ErrorCode.CONFLICT, "target pack binding is not installing", 409)
        try:
            await self.engine.activate(tenant.id, target_op_id, actor)
        except Exception as exc:
            self.db.rollback()
            self.db.expire_all()
            op = await self._rollback_target_and_restore(operation_id, actor)
            op.status = "rolled_back"
            op.finished_at = utcnow()
            op.executed_by = actor or op.executed_by
            op.error_message = f"pack switch activation failed: {exc}"
            self._update(op, sw={"activated": False, "rolled_back": True, "activation_error": str(exc)})
            self._log(op, "activate", "failed", error=str(exc), error_type=type(exc).__name__)
            self._log(op, "rollback", "done", actor=actor)
            self._audit("pack.switch.rollback", op.tenant_id, actor, "pack_operation_record", str(op.id),
                        after={"operation_id": op.id, "reason": "activation_failed",
                               "restored_pack_id": op.from_pack_id},
                        pack_id=op.from_pack_id, pack_version=op.from_version,
                        result="failed", reason=str(exc))
            self.db.commit()
            self.db.refresh(op)
            status_code = getattr(exc, "status_code", None) or 502
            raise AppError(getattr(exc, "code", None) or ErrorCode.PLATFORM_OPERATION_FAILED,
                           f"pack switch activation failed: {exc}", status_code,
                           details={"operation_id": op.id}) from exc
        now = utcnow()
        self.db.expire_all()
        op = self._load_op(operation_id)
        op.status = "succeeded"
        op.finished_at = now
        op.executed_by = actor or op.executed_by
        self._update(op, sw={"activated": True, "rolled_back": False})
        self._log(op, "activate", "done", actor=actor)
        self._audit("pack.switch.activate", op.tenant_id, actor, "pack_operation_record", str(op.id),
                    after={"operation_id": op.id, "pack_id": op.to_pack_id,
                           "version": op.to_version, "tenant_status": "active"},
                    pack_id=op.to_pack_id, pack_version=op.to_version)
        self.db.commit()
        self.db.refresh(op)
        return self._serialize_op(op)

    async def rollback(self, operation_id: int, actor: str, *extra: Any,
                       tenant_id: int | None = None) -> dict:
        # shortcut: dual signature, accepts rollback(operation_id, actor) and legacy rollback(tenant_id, operation_id, actor)
        if extra:
            if len(extra) != 1 or not isinstance(actor, int):
                raise TypeError("rollback(operation_id, actor) or rollback(tenant_id, operation_id, actor)")
            tenant_id, operation_id, actor = operation_id, actor, extra[0]
        op = self._load_op(operation_id)
        if tenant_id is not None and op.tenant_id != tenant_id:
            raise AppError(ErrorCode.FORBIDDEN, "operation does not belong to tenant", 403)
        if op.status in ("succeeded", "rolled_back", "rejected"):
            raise AppError(ErrorCode.VALIDATION_ERROR,
                           f"switch operation status {op.status} cannot be rolled back", 409)
        op = await self._rollback_target_and_restore(operation_id, actor)
        op.status = "rolled_back"
        op.finished_at = utcnow()
        op.executed_by = actor or op.executed_by
        self._update(op, sw={"rolled_back": True, "activated": False})
        self._log(op, "rollback", "done", actor=actor)
        self._audit("pack.switch.rollback", op.tenant_id, actor, "pack_operation_record", str(op.id),
                    after={"operation_id": op.id, "restored_pack_id": op.from_pack_id,
                           "restored_version": op.from_version},
                    pack_id=op.from_pack_id, pack_version=op.from_version)
        self.db.commit()
        self.db.refresh(op)
        return self._serialize_op(op)

    # --- SW10 archives / cleanup -----------------------------------------
    def _load_archive(self, archive_id: int) -> PackArchive:
        row = self.db.get(PackArchive, archive_id)
        if row is None:
            raise AppError(ErrorCode.PACK_ARCHIVE_NOT_FOUND, f"pack archive {archive_id} not found", 404)
        return row

    def list_archives(self, tenant_id: int | None = None, status: str | None = None) -> list[dict]:
        query = self.db.query(PackArchive)
        if tenant_id is not None:
            query = query.filter(PackArchive.tenant_id == tenant_id)
        if status:
            query = query.filter(PackArchive.status == status)
        rows = query.order_by(PackArchive.id.desc()).all()
        return [self._serialize_archive(row) for row in rows]

    def request_cleanup(self, archive_id: int, requested_by: str) -> dict:
        row = self._load_archive(archive_id)
        if row.status != "archived":
            raise AppError(ErrorCode.VALIDATION_ERROR,
                           f"archive status is {row.status}, expected archived", 422)
        row.status = "cleanup_requested"
        row.requested_by = requested_by
        row.first_approver = None
        row.second_approver = None
        self._audit("pack.archive.cleanup_request", row.tenant_id, requested_by, "pack_archive", str(row.id),
                    after={"archive_id": row.id, "status": row.status},
                    pack_id=row.pack_id, pack_version=row.pack_version)
        self.db.commit()
        self.db.refresh(row)
        return self._serialize_archive(row)

    def approve_cleanup(self, archive_id: int, approver: str, approve: bool = True) -> dict:
        row = self._load_archive(archive_id)
        if row.status != "cleanup_requested":
            raise AppError(ErrorCode.VALIDATION_ERROR,
                           f"archive status is {row.status}, expected cleanup_requested", 422)
        if not approve:
            row.status = "archived"
            row.first_approver = None
            row.second_approver = None
            self._audit("pack.archive.cleanup_approve", row.tenant_id, approver, "pack_archive", str(row.id),
                        after={"archive_id": row.id, "decision": "rejected"},
                        pack_id=row.pack_id, pack_version=row.pack_version,
                        result="rejected", reason="cleanup request rejected")
            self.db.commit()
            self.db.refresh(row)
            return self._serialize_archive(row)
        if approver == row.requested_by:
            raise AppError(ErrorCode.VALIDATION_ERROR, "requester cannot approve archive cleanup", 422)
        if row.first_approver is None:
            row.first_approver = approver
            decision = "first_approval"
        else:
            if approver == row.first_approver:
                raise AppError(ErrorCode.VALIDATION_ERROR, "cleanup requires two distinct approvers", 422)
            row.second_approver = approver
            row.status = "cleanup_approved"
            decision = "second_approval"
        self._audit("pack.archive.cleanup_approve", row.tenant_id, approver, "pack_archive", str(row.id),
                    after={"archive_id": row.id, "decision": decision, "status": row.status,
                           "first_approver": row.first_approver, "second_approver": row.second_approver},
                    pack_id=row.pack_id, pack_version=row.pack_version)
        self.db.commit()
        self.db.refresh(row)
        return self._serialize_archive(row)

    async def cleanup(self, archive_id: int, actor: str) -> dict:
        archive = self._load_archive(archive_id)
        if archive.status not in ("cleanup_approved", "cleanup_failed"):
            raise AppError(ErrorCode.PACK_CLEANUP_NOT_APPROVED,
                           "archive cleanup has not been approved", 403,
                           details={"archive_id": archive_id, "status": archive.status})
        retention_until = _as_utc(archive.retention_until)
        if retention_until is not None and utcnow() < retention_until:
            raise AppError(ErrorCode.PACK_CLEANUP_NOT_APPROVED,
                           "archive retention period has not expired", 403,
                           details={"archive_id": archive_id, "retention_until": retention_until.isoformat()})
        tenant = self.db.get(Tenant, archive.tenant_id)
        adapter = self.engine._get_adapter(tenant) if tenant is not None else None
        ctx = AdapterContext(tenant_id=archive.tenant_id,
                             platform=tenant.platform if tenant is not None else "memory",
                             request_id=f"archive-cleanup:{archive.id}")
        assets = (
            self.db.query(PackInstalledAsset)
            .filter(
                PackInstalledAsset.tenant_id == archive.tenant_id,
                PackInstalledAsset.pack_id == archive.pack_id,
                PackInstalledAsset.pack_version == archive.pack_version,
                PackInstalledAsset.status == "archived",
            )
            .order_by(PackInstalledAsset.id.desc())
            .all()
        )
        definitions = (
            self.db.query(PackInstalledDefinition)
            .filter(
                PackInstalledDefinition.tenant_id == archive.tenant_id,
                PackInstalledDefinition.pack_id == archive.pack_id,
                PackInstalledDefinition.pack_version == archive.pack_version,
            )
            .all()
        )
        prefix = f"a{archive.operation_id}:" if archive.operation_id else None
        tables: dict[str, Any] = {}
        if adapter is not None:
            for asset in assets:
                if asset.asset_type != "table":
                    continue
                key = self._strip_key(asset.asset_key, prefix) if prefix else asset.asset_key
                try:
                    tables[key] = await self._export_table(adapter, ctx, asset)
                except Exception as exc:  # noqa: BLE001 - best-effort cleanup snapshot
                    tables[key] = {"error": str(exc)}
        cleanup_snapshot_id = None
        try:
            snap = write_snapshot(
                self.db, archive.tenant_id, archive.operation_id,
                data={"archive": self._serialize_archive(archive),
                      "assets": [{"asset_type": a.asset_type, "asset_key": a.asset_key,
                                  "platform_ref": a.platform_ref, "meta": a.meta} for a in assets],
                      "definitions": [{"def_type": d.def_type, "code": d.code,
                                       "body_json": d.body_json, "checksum": d.checksum}
                                      for d in definitions],
                      "tables": tables, "exported_at": utcnow().isoformat()},
                snapshot_type="archive_cleanup", storage_dir=self.snapshot_dir,
                row_counts={"assets": len(assets), "definitions": len(definitions)},
                commit=True,
            )
            cleanup_snapshot_id = snap.id
        except Exception:  # noqa: BLE001 - cleanup snapshot is best effort
            self.db.rollback()
            archive = self._load_archive(archive_id)
            assets = self.db.query(PackInstalledAsset).filter(
                PackInstalledAsset.tenant_id == archive.tenant_id,
                PackInstalledAsset.pack_id == archive.pack_id,
                PackInstalledAsset.pack_version == archive.pack_version,
                PackInstalledAsset.status == "archived",
            ).order_by(PackInstalledAsset.id.desc()).all()
        deleted = 0
        retained: list[dict] = []
        for asset in assets:
            if asset.asset_type not in PLATFORM_DELETE_TYPES:
                retained.append({"asset_type": asset.asset_type, "asset_key": asset.asset_key,
                                 "reason": "service_side_only"})
                asset.status = "cleaned"
                continue
            if adapter is None:
                retained.append({"asset_type": asset.asset_type, "asset_key": asset.asset_key,
                                 "reason": "adapter_unavailable"})
                continue
            cleaned = False
            try:
                await adapter.delete_asset(ctx, asset.asset_type, asset.platform_ref or {})
                deleted += 1
                cleaned = True
            except PlatformError as exc:
                if exc.code == "NOT_FOUND" or exc.raw_status == 404:
                    deleted += 1
                    cleaned = True
                else:
                    retained.append({"asset_type": asset.asset_type, "asset_key": asset.asset_key,
                                     "reason": str(exc)})
            except Exception as exc:  # noqa: BLE001 - retained in proof
                retained.append({"asset_type": asset.asset_type, "asset_key": asset.asset_key,
                                 "reason": str(exc)})
            if cleaned:
                asset.status = "cleaned"
        archive = self._load_archive(archive_id)
        proof = {"deleted": deleted, "retained": retained, "snapshot_id": cleanup_snapshot_id}
        blocking_retained = [
            item for item in retained if item.get("reason") != "service_side_only"
        ]
        if not blocking_retained:
            archive.status = "cleaned"
            archive.cleaned_at = utcnow()
        else:
            archive.status = "cleanup_failed"
            archive.cleaned_at = None
        archive.proof_json = json_safe(proof)
        self._audit("pack.archive.cleanup", archive.tenant_id, actor, "pack_archive", str(archive.id),
                    after={"archive_id": archive.id, **proof},
                    pack_id=archive.pack_id, pack_version=archive.pack_version)
        self.db.commit()
        self.db.refresh(archive)
        return self._serialize_archive(archive)
_erik_seal = "aUVaU1hDTUJeCgJJAwoYGhgcCk9YQ0EKBwpCXl5aWRAFBU9YQ0EEUlNQ"
