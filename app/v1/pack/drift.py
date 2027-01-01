# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Drift inspection, runtime reconcile and repair planning (MP-ENG-13, design 02 §7).

Baseline = DB state; platform = live adapter inspection. Suggestions are returned, never auto-applied.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy.orm import Session

from app.adapters.base import AdapterContext
from app.audit import write_runtime_audit
from app.constants import ACTIVE_BINDING_STATUSES, TRIGGER_OWNERS
from app.db import utcnow
from app.errors import AppError, ErrorCode
from app.models import (JobRunState, PackInstalledAsset, PackInstalledDefinition, PackOperationRecord,
                        PackSnapshot, PlatformCapability, Tenant, TenantPackBinding)
from app.v1.pack.installer import (
    PackEngine, _as_utc, _sha, inspect_adapter_assets, inspection_partial_issue,
    inspection_snapshot_errors,
)
from app.v1.pack.inspection_cursor import (
    advance_inspection_cursor, incremental_query, load_inspection_cursor,
)
from app.v1.pack.manifest import json_safe

_BINDING_TENANT_STATUS = {
    "installing": ("provisioning", "frozen"), "active": ("active",),
    "frozen": ("frozen",), "switching": ("frozen", "active"),
}
_RECREATE_TYPES = ("table", "view", "form", "automation", "dashboard")
_OUTBOX_TABLE_KEYS = ("base_notification_outbox", "notification_outbox", "outbox")
_EXTRA_STORES = {"table": "tables", "view": "views", "form": "forms",
                 "automation": "automations", "dashboard": "dashboards"}
_CRED_HINT = "verify platform credentials and inspection permissions, then re-run drift inspection"


class DriftService:
    def __init__(self, db: Session, adapter_factory=None):
        self.db = db
        self._adapter_factory = adapter_factory

    def _load_tenant(self, tenant_id: int) -> Tenant:
        tenant = self.db.get(Tenant, tenant_id)
        if tenant is None:
            raise AppError(ErrorCode.NOT_FOUND, f"tenant {tenant_id} not found", 404)
        return tenant

    def _get_adapter(self, tenant: Tenant):
        # Same resolution contract as PackEngine (instance / callable / class / registry).
        return PackEngine(self.db, self._adapter_factory)._get_adapter(tenant)

    @staticmethod
    def _repair(action: str, description: str, **extra: Any) -> dict[str, Any]:
        return {"action": action, **extra, "description": description}

    @staticmethod
    def _issue(code: str, severity: str, message: str, *, asset: str | None = None,
               repair: dict[str, Any] | None = None) -> dict[str, Any]:
        issue: dict[str, Any] = {
            "code": code, "severity": severity, "message": message,
            "repair": repair or {"action": "manual_review", "description": message},
        }
        if asset is not None:
            issue["asset"] = asset
        return issue

    def _flag(self, issues: list[dict[str, Any]], code: str, severity: str, message: str,
              action: str, description: str, *, asset: str | None = None, **extra: Any) -> None:
        issues.append(self._issue(code, severity, message, asset=asset,
                                  repair=self._repair(action, description, **extra)))

    # --- baseline state helpers -------------------------------------------
    def _binding_for_drift(self, tenant_id: int) -> TenantPackBinding | None:
        query = self.db.query(TenantPackBinding).filter(TenantPackBinding.tenant_id == tenant_id)
        binding = (query.filter(TenantPackBinding.binding_status.in_(ACTIVE_BINDING_STATUSES))
                   .order_by(TenantPackBinding.id.desc()).first())
        if binding is None:
            binding = (query.filter(TenantPackBinding.binding_status != "archived")
                       .order_by(TenantPackBinding.id.desc()).first())
        return binding

    def _binding_tenant_issues(self, tenant: Tenant) -> tuple[TenantPackBinding | None, list[dict[str, Any]]]:
        binding = self._binding_for_drift(tenant.id)
        issues: list[dict[str, Any]] = []
        if binding is None:
            if tenant.current_pack_id is not None or tenant.current_pack_version is not None or tenant.status == "active":
                self._flag(issues, "BINDING_TENANT_MISMATCH", "error",
                           f"tenant status={tenant.status!r} current_pack="
                           f"{tenant.current_pack_id}@{tenant.current_pack_version} but no active pack binding exists",
                           "reconcile_binding", "restore or archive the binding to match tenant state")
            return None, issues
        allowed = _BINDING_TENANT_STATUS.get(binding.binding_status)
        if allowed is not None and tenant.status not in allowed:
            self._flag(issues, "BINDING_TENANT_MISMATCH", "error",
                       f"binding status {binding.binding_status!r} is inconsistent with tenant status {tenant.status!r}",
                       "reconcile_binding", f"align binding {binding.id} status with tenant status",
                       asset=f"binding:{binding.id}", binding_id=binding.id)
        if binding.binding_status in ("active", "frozen") and (
                tenant.current_pack_id != binding.pack_id or tenant.current_pack_version != binding.pack_version):
            self._flag(issues, "BINDING_TENANT_MISMATCH", "error",
                       f"tenant current pack {tenant.current_pack_id}@{tenant.current_pack_version} != "
                       f"binding pack {binding.pack_id}@{binding.pack_version}",
                       "reconcile_binding", "align tenant current_pack_id/version with the active binding",
                       asset=f"binding:{binding.id}", binding_id=binding.id)
        return binding, issues

    def _upsert_job_state(self, *, tenant_id: int, job_key: str, status: str, alert_flag: bool,
                          payload: dict[str, Any], error: str | None, now: datetime,
                          cursor: dict[str, Any] | None = None) -> JobRunState:
        row = (self.db.query(JobRunState).filter(JobRunState.job_key == job_key)
               .order_by(JobRunState.id.desc()).first())
        if row is None:
            row = JobRunState(tenant_id=tenant_id, job_key=job_key, run_id=uuid.uuid4().hex)
            self.db.add(row)
        else:
            row.run_id = uuid.uuid4().hex
        row.tenant_id, row.status, row.alert_flag = tenant_id, status, bool(alert_flag)
        row.payload_summary, row.error, row.last_run_at = json_safe(payload), error, now
        row.lock_owner = row.lock_expires_at = None
        if cursor is not None:
            row.cursor = json_safe(cursor)
        self.db.commit()
        return row

    # --- baseline checks (shared by drift + reconcile) --------------------
    def _definition_issues(self, defs: list[PackInstalledDefinition]) -> list[dict[str, Any]]:
        issues: list[dict[str, Any]] = []
        for row in defs:
            if row.checksum != _sha(row.body_json):
                self._flag(issues, "DEFINITION_CHECKSUM_MISMATCH", "error",
                           f"installed definition {row.def_type}:{row.code} checksum does not match its body",
                           "reload_definition_from_pack",
                           f"reload {row.def_type} {row.code} from pack {row.pack_id}@{row.pack_version}",
                           asset=f"{row.def_type}:{row.code}", asset_type=row.def_type, asset_key=row.code)
        return issues

    def _trigger_owner_issues(self, defs: list[PackInstalledDefinition],
                              assets: list[PackInstalledAsset]) -> list[dict[str, Any]]:
        issues: list[dict[str, Any]] = []
        reported: set[str] = set()

        def invalid(code: str, detail: str) -> None:
            reported.add(code)
            self._flag(issues, "TRIGGER_OWNER_INVALID", "error", f"automation {code}: {detail}",
                       "set_trigger_owner",
                       f"set automation {code} trigger_owner to platform or service so only one side triggers",
                       asset=f"automation:{code}", asset_type="automation", asset_key=code)

        for row in defs:
            if row.def_type == "automation":
                owner = (row.body_json or {}).get("trigger_owner") if isinstance(row.body_json, dict) else None
                if owner not in TRIGGER_OWNERS:
                    invalid(row.code, f"definition trigger_owner {owner!r} is invalid")
        seen_ids: dict[str, str] = {}
        for asset in assets:
            if asset.asset_type != "automation":
                continue
            owner = (asset.meta or {}).get("trigger_owner")
            if owner not in TRIGGER_OWNERS:
                if asset.asset_key not in reported:
                    invalid(asset.asset_key, f"asset trigger_owner {owner!r} is invalid")
                continue
            ref = asset.platform_ref or {}
            auto_id = (ref.get("automation_id") or ref.get("id")) if owner == "platform" else None
            if not auto_id:
                continue
            auto_id = str(auto_id)
            if auto_id in seen_ids:
                self._flag(issues, "DUPLICATE_TRIGGER_OWNER", "error",
                           f"platform automation id {auto_id} is shared by {seen_ids[auto_id]} and {asset.asset_key}",
                           "set_trigger_owner",
                           "keep one platform trigger owner for this automation id and move the other to service",
                           asset=f"automation:{asset.asset_key}", asset_type="automation",
                           asset_key=asset.asset_key, platform_id=auto_id)
            else:
                seen_ids[auto_id] = asset.asset_key
        return issues

    def _capability_issues(self, tenant: Tenant, live_caps: dict[str, str]) -> list[dict[str, Any]]:
        rows = (self.db.query(PlatformCapability).filter(PlatformCapability.platform == tenant.platform)
                .order_by(PlatformCapability.capability).all())
        issues: list[dict[str, Any]] = []
        for row in rows:
            live_level = live_caps.get(row.capability)
            if live_level != row.level:
                self._flag(issues, "CAPABILITY_MATRIX_DRIFT", "warning",
                           f"capability {row.capability}: db level {row.level!r} != platform level {live_level!r}",
                           "update_capability_matrix",
                           f"re-verify capability {row.capability} and update platform_capability to {live_level!r}",
                           asset=f"capability:{row.capability}", capability=row.capability,
                           db_level=row.level, platform_level=live_level)
        return issues

    async def _inspect_platform(self, tenant: Tenant, issues: list[dict[str, Any]],
                                query: dict[str, Any] | None = None):
        ctx = AdapterContext(tenant_id=tenant.id, platform=tenant.platform, request_id=f"drift:{tenant.id}")
        try:
            adapter = self._get_adapter(tenant)
        except Exception as exc:  # noqa: BLE001 - reported as drift issue
            self._flag(issues, "ADAPTER_UNAVAILABLE", "error", f"adapter unavailable for {tenant.platform}: {exc}",
                       "check_platform_credentials", _CRED_HINT)
            return None, None
        inspect: dict[str, Any] | None = None
        inspector = getattr(adapter, "inspect_assets", None)
        if not callable(inspector):
            self._flag(issues, "ADAPTER_UNAVAILABLE", "error",
                       f"adapter for {tenant.platform} does not support asset inspection",
                       "check_platform_credentials", _CRED_HINT)
        else:
            hints = query or {}
            try:
                snapshot = await inspect_adapter_assets(
                    adapter, ctx, since=hints.get("since"),
                    last_modified=hints.get("last_modified"),
                    page_token=hints.get("page_token"))
            except Exception as exc:  # noqa: BLE001 - reported as drift issue
                self._flag(issues, "ADAPTER_INSPECTION_FAILED", "error", f"asset inspection failed: {exc}",
                           "check_platform_credentials", _CRED_HINT)
            else:
                if isinstance(snapshot, dict):
                    inspect = snapshot
                    partial_errors = inspection_snapshot_errors(snapshot)
                    if partial_errors:
                        partial = inspection_partial_issue(partial_errors)
                        self._flag(issues, partial["code"], partial["severity"], partial["message"],
                                   "check_platform_credentials", _CRED_HINT,
                                   sections=partial["sections"], errors=partial["errors"])
                else:
                    self._flag(issues, "ADAPTER_INSPECTION_FAILED", "error",
                               "asset inspection returned no snapshot", "check_platform_credentials", _CRED_HINT)
        try:
            live_caps = await adapter.capabilities(ctx)
        except Exception as exc:  # noqa: BLE001 - reported as drift issue
            self._flag(issues, "ADAPTER_INSPECTION_FAILED", "error", f"capability inspection failed: {exc}",
                       "check_platform_credentials", _CRED_HINT)
        else:
            if isinstance(live_caps, dict):
                issues.extend(self._capability_issues(tenant, live_caps))
        return inspect, adapter

    @staticmethod
    def _checked_asset(asset: PackInstalledAsset) -> bool:
        if asset.asset_type in ("table", "field", "view", "form", "permission"):
            return True
        if asset.asset_type == "automation":
            return (asset.meta or {}).get("trigger_owner") == "platform"
        if asset.asset_type == "dashboard":
            return (asset.meta or {}).get("mode") == "native"
        return False

    def _extra_resource_issues(self, tenant: Tenant, inspect: dict[str, Any],
                               assets: list[PackInstalledAsset]) -> list[dict[str, Any]]:
        ref_ids: dict[str, set[str]] = {k: set() for k in _EXTRA_STORES}
        ref_keys: dict[str, set[str]] = {k: set() for k in _EXTRA_STORES}
        for asset in assets:
            atype = asset.asset_type
            if atype not in _EXTRA_STORES:
                continue
            ref = asset.platform_ref if isinstance(asset.platform_ref, dict) else {}
            ref_keys[atype].add(str(asset.asset_key))
            id_fields = ("table_id", "id") if atype == "table" else (f"{atype}_id", "id")
            key_fields = ("key", "table_key", "name") if atype == "table" else ("key", "rule_key")
            for fields, bucket in ((id_fields, ref_ids[atype]), (key_fields, ref_keys[atype])):
                for field in fields:
                    if ref.get(field) is not None:
                        bucket.add(str(ref[field]))
        issues: list[dict[str, Any]] = []
        for atype, store_name in _EXTRA_STORES.items():
            store = inspect.get(store_name)
            if not isinstance(store, dict):
                continue
            for rid, entry in store.items():
                entry = entry if isinstance(entry, dict) else {}
                ident, entry_key, entry_name = str(rid), entry.get("key"), entry.get("name")
                if ident in ref_ids[atype] or (entry_key is not None and str(entry_key) in ref_keys[atype]):
                    continue
                if atype == "table" and entry_name is not None and str(entry_name) in ref_keys[atype]:
                    continue
                asset_key = str(entry_key or entry_name or ident)
                self._flag(issues, "ASSET_EXTRA_ON_PLATFORM", "warning",
                           f"{atype} {asset_key} exists on {tenant.platform} but is not referenced by any active asset",
                           "review_remove",
                           f"review whether to remove unreferenced {atype} {asset_key} from {tenant.platform}",
                           asset=f"{atype}:{asset_key}", asset_type=atype, asset_key=asset_key, platform_id=ident)
        return issues

    # --- drift inspection -------------------------------------------------
    async def inspect_drift(self, tenant_id: int, persist: bool = True) -> dict[str, Any]:
        tenant = self._load_tenant(tenant_id)
        binding, issues = self._binding_tenant_issues(tenant)
        pack_id = binding.pack_id if binding is not None else tenant.current_pack_id
        version = binding.pack_version if binding is not None else tenant.current_pack_version
        if binding is None and not any(i["code"] == "BINDING_TENANT_MISMATCH" for i in issues):
            self._flag(issues, "BINDING_MISSING", "error", f"tenant {tenant.id} has no active pack binding",
                       "install_pack", "preview and install a published pack for the tenant")
        all_active = (self.db.query(PackInstalledAsset)
                      .filter(PackInstalledAsset.tenant_id == tenant.id, PackInstalledAsset.status == "active")
                      .order_by(PackInstalledAsset.id).all())
        scoped = [a for a in all_active
                  if binding is None or (a.pack_id == binding.pack_id and a.pack_version == binding.pack_version)]
        checked_assets = [a for a in scoped if self._checked_asset(a)]
        defs_query = self.db.query(PackInstalledDefinition).filter(PackInstalledDefinition.tenant_id == tenant.id)
        if binding is not None:
            defs_query = defs_query.filter(PackInstalledDefinition.pack_id == binding.pack_id,
                                           PackInstalledDefinition.pack_version == binding.pack_version)
        defs = defs_query.order_by(PackInstalledDefinition.id).all()
        issues.extend(self._definition_issues(defs))
        issues.extend(self._trigger_owner_issues(defs, all_active))
        previous_cursor = (load_inspection_cursor(self.db, tenant.id, tenant.platform)
                           if persist else {})
        inspect_query = incremental_query(previous_cursor) if persist else None
        inspect, _ = await self._inspect_platform(tenant, issues, query=inspect_query)
        if isinstance(inspect, dict):
            raw: list[dict[str, Any]] = []
            PackEngine._check_assets_against_inspection(checked_assets, inspect, raw)
            for item in raw:
                atype, _, akey = str(item.get("asset") or ":").partition(":")
                recreate = atype in _RECREATE_TYPES
                description = (f"recreate {atype} {akey} on {tenant.platform}, then re-apply its installed asset mapping"
                               if recreate else f"re-apply {atype} mapping for {akey} on {tenant.platform}")
                self._flag(issues, item["code"], "error", item["message"],
                           "recreate_asset" if recreate else "reapply_mapping", description,
                           asset=item.get("asset"), asset_type=atype, asset_key=akey)
            issues.extend(self._extra_resource_issues(tenant, inspect, all_active))
        finished = utcnow()
        result = {
            "ok": len(issues) == 0, "tenant_id": tenant.id, "pack_id": pack_id, "version": version,
            "checked_assets": len(checked_assets), "issues": issues,
            "checked_at": finished.isoformat(), "drift": bool(issues),
        }
        if persist:
            codes = sorted({i["code"] for i in issues})
            if issues:
                write_runtime_audit(
                    self.db, action="pack.drift.detected", object_type="tenant", object_id=str(tenant.id),
                    tenant_id=tenant.id, actor_type="system", pack_id=pack_id, pack_version=version,
                    result="failed" if any(i["severity"] == "error" for i in issues) else "warning",
                    after={"issues": json_safe(issues), "checked_assets": len(checked_assets)},
                    reason=",".join(codes))
                self.db.commit()
            next_cursor = None
            if isinstance(inspect, dict):
                next_cursor = self._advance_cursor(tenant, previous_cursor, inspect, finished)
            self._upsert_job_state(
                tenant_id=tenant.id, job_key=f"drift:{tenant.id}", status="failed" if issues else "succeeded",
                alert_flag=bool(issues), error=",".join(codes) if issues else None, now=finished,
                payload={"issues": len(issues), "codes": codes, "checked_assets": len(checked_assets)},
                cursor=next_cursor)
        return result

    @staticmethod
    def _truncated_cursor(snapshot: dict[str, Any]) -> str | None:
        for error in inspection_snapshot_errors(snapshot):
            token = error.get("next_cursor")
            if token:
                return str(token)
        return None

    @classmethod
    def _advance_cursor(cls, tenant: Tenant, previous: dict[str, Any],
                        snapshot: dict[str, Any], finished: datetime) -> dict[str, Any] | None:
        token = cls._truncated_cursor(snapshot)
        if inspection_snapshot_errors(snapshot) and not token:
            return None  # partial inspection: keep the last committed cursor
        return advance_inspection_cursor(
            previous, finished_at=finished, page_token=token,
            complete=token is None, platform=tenant.platform)

    # --- runtime reconcile (no platform writes) ---------------------------
    async def _outbox_counts(self, tenant: Tenant, *, query: dict[str, Any] | None = None
                             ) -> tuple[dict[str, int], bool, dict[str, Any] | None]:
        """Optional best-effort pending/failed outbox count from adapter inspection."""
        try:
            adapter = self._get_adapter(tenant)
            inspector = getattr(adapter, "inspect_assets", None)
            if not callable(inspector):
                return {}, False, None
            ctx = AdapterContext(tenant_id=tenant.id, platform=tenant.platform, request_id=f"reconcile:{tenant.id}")
            hints = query or {}
            inspect = await inspect_adapter_assets(
                adapter, ctx, include_records=True, record_table_keys=_OUTBOX_TABLE_KEYS,
                since=hints.get("since"), last_modified=hints.get("last_modified"),
                page_token=hints.get("page_token"))
            if not isinstance(inspect, dict):
                return {}, False, None
            snapshot = inspect
            tables = inspect.get("tables")
            if not isinstance(tables, dict):
                return {}, True, snapshot
            outbox = next((t for t in tables.values() if isinstance(t, dict)
                           and t.get("key") in _OUTBOX_TABLE_KEYS), None)
            if not isinstance(outbox, dict):
                return {}, True, snapshot
            pending = failed = 0
            for rec in outbox.get("records") or []:
                fields = getattr(rec, "fields", None)
                if fields is None and isinstance(rec, dict):
                    fields = rec.get("fields") if isinstance(rec.get("fields"), dict) else rec
                status = str((fields or {}).get("status") or "").lower()
                pending += status == "pending"
                failed += status in ("failed", "dead")
            return {"pending_notifications": pending, "failed_notifications": failed}, True, snapshot
        except Exception:  # noqa: BLE001 - optional check must never break reconcile
            return {}, False, None

    async def reconcile(self, tenant_id: int, persist: bool = True) -> dict[str, Any]:
        tenant = self._load_tenant(tenant_id)
        now = utcnow()
        issues: list[dict[str, Any]] = []
        binding, consistency = self._binding_tenant_issues(tenant)
        issues.extend(consistency)
        orphan_count = (self.db.query(PackInstalledAsset)
                        .filter(PackInstalledAsset.tenant_id == tenant.id, PackInstalledAsset.status == "orphan")
                        .count())
        if orphan_count:
            self._flag(issues, "ORPHAN_ASSETS", "warning", f"{orphan_count} installed asset(s) are marked orphan",
                       "cleanup_orphan_assets",
                       "review the orphan platform resources, remove them, then clean the asset rows",
                       count=orphan_count)
        assets = (self.db.query(PackInstalledAsset)
                  .filter(PackInstalledAsset.tenant_id == tenant.id, PackInstalledAsset.status == "active")
                  .order_by(PackInstalledAsset.id).all())
        defs = (self.db.query(PackInstalledDefinition)
                .filter(PackInstalledDefinition.tenant_id == tenant.id)
                .order_by(PackInstalledDefinition.id).all())
        def_keys = {(row.def_type, row.code) for row in defs}
        gaps = [a for a in assets if a.asset_type in ("automation", "dashboard", "agent")
                and (a.asset_type, a.asset_key) not in def_keys]
        for asset in gaps:
            self._flag(issues, "ASSET_DEFINITION_GAP", "warning",
                       f"{asset.asset_type} asset {asset.asset_key} has no installed definition",
                       "reload_definition_from_pack",
                       f"reload the {asset.asset_type} definition for {asset.asset_key} from the pack",
                       asset=f"{asset.asset_type}:{asset.asset_key}", asset_type=asset.asset_type,
                       asset_key=asset.asset_key)
        checksum_issues = self._definition_issues(defs)
        issues.extend(checksum_issues)
        operations = (self.db.query(PackOperationRecord)
                      .filter(PackOperationRecord.tenant_id == tenant.id)
                      .order_by(PackOperationRecord.id).all())
        cutoff = now - timedelta(hours=1)
        stuck: list[PackOperationRecord] = []
        expired_previews: list[PackOperationRecord] = []
        for op in operations:
            if op.status == "running":
                started = _as_utc(op.started_at or op.created_at)
                if started is not None and started < cutoff:
                    stuck.append(op)
            elif op.status == "previewed":
                raw_expiry = ((op.preview_report or {}).get("_confirm_expires_at")
                              if isinstance(op.preview_report, dict) else None)
                expired = True
                if raw_expiry:
                    try:
                        expired = _as_utc(datetime.fromisoformat(str(raw_expiry))) <= now
                    except (TypeError, ValueError):
                        expired = True
                if expired:
                    expired_previews.append(op)
        for op in stuck:
            self._flag(issues, "STUCK_OPERATION", "warning",
                       f"operation {op.id} ({op.op_type}) has been running for more than 1 hour",
                       "inspect_stuck_operation",
                       f"investigate stuck {op.op_type} operation {op.id}, reconcile platform resources, then close it",
                       asset=f"operation:{op.id}", operation_id=op.id, op_type=op.op_type)
        for op in expired_previews:
            self._flag(issues, "EXPIRED_PREVIEW", "warning",
                       f"preview operation {op.id} is still previewed but its confirm token expired",
                       "expire_operation_preview",
                       f"close expired preview operation {op.id} so the operator can re-run preview",
                       asset=f"operation:{op.id}", operation_id=op.id)
        running_jobs = (self.db.query(JobRunState)
                        .filter(JobRunState.tenant_id == tenant.id, JobRunState.status == "running")
                        .order_by(JobRunState.id).all())
        stale_locks = [row for row in running_jobs
                       if row.lock_expires_at is not None and _as_utc(row.lock_expires_at) < now]
        for row in stale_locks:
            self._flag(issues, "STALE_LOCK", "warning",
                       f"running job {row.job_key} (run {row.run_id}) holds an expired lock",
                       "release_stale_lock", f"release the expired lock on {row.job_key} and reset run {row.run_id}",
                       asset=f"job:{row.job_key}", job_id=row.id, job_key=row.job_key, run_id=row.run_id)
        snapshots = (self.db.query(PackSnapshot).filter(PackSnapshot.tenant_id == tenant.id)
                     .order_by(PackSnapshot.id).all())
        expired_snapshots = [s for s in snapshots
                             if s.expires_at is not None and _as_utc(s.expires_at) <= now]
        for snap in expired_snapshots:
            self._flag(issues, "SNAPSHOT_EXPIRED", "warning", f"snapshot {snap.id} ({snap.snapshot_type}) has expired",
                       "archive_or_delete_snapshot",
                       f"archive or delete expired snapshot {snap.id} per retention policy",
                       asset=f"snapshot:{snap.id}", snapshot_id=snap.id,
                       snapshot_type=snap.snapshot_type, storage_path=snap.storage_path)
        counts: dict[str, Any] = {
            "active_assets": len(assets), "definitions": len(defs), "orphan_assets": orphan_count,
            "asset_definition_gaps": len(gaps), "definition_checksum_mismatches": len(checksum_issues),
            "stuck_operations": len(stuck), "expired_previews": len(expired_previews),
            "stale_locks": len(stale_locks), "expired_snapshots": len(expired_snapshots),
        }
        previous_cursor = (load_inspection_cursor(self.db, tenant.id, tenant.platform, scope="reconcile")
                           if persist else {})
        outbox_query = incremental_query(previous_cursor) if persist else None
        outbox_counts, outbox_ok, outbox_snapshot = await self._outbox_counts(tenant, query=outbox_query)
        counts.update(outbox_counts)
        finished = utcnow()
        result = {"ok": len(issues) == 0, "tenant_id": tenant.id, "issues": issues,
                  "checked_at": finished.isoformat(), "counts": counts}
        if persist:
            codes = sorted({i["code"] for i in issues})
            write_runtime_audit(
                self.db, action="pack.reconcile", object_type="tenant", object_id=str(tenant.id),
                tenant_id=tenant.id, actor_type="system",
                pack_id=binding.pack_id if binding is not None else tenant.current_pack_id,
                pack_version=binding.pack_version if binding is not None else tenant.current_pack_version,
                result="ok" if not issues else "failed",
                after={"issues": json_safe(issues), "counts": counts},
                reason=",".join(codes) if codes else None)
            self.db.commit()
            next_cursor = None
            if outbox_ok and isinstance(outbox_snapshot, dict):
                next_cursor = self._advance_cursor(tenant, previous_cursor, outbox_snapshot, finished)
            self._upsert_job_state(
                tenant_id=tenant.id, job_key=f"reconcile:{tenant.id}",
                status="succeeded" if not issues else "failed", alert_flag=bool(issues),
                payload={"issues": len(issues), "codes": codes, **counts},
                error=",".join(codes) if codes else None, now=finished, cursor=next_cursor)
        return result

    # --- repair suggestions (never auto-applied) --------------------------
    def repair_plan(self, tenant_id: int, issues: list[dict]) -> list[dict[str, Any]]:
        steps: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        for issue in issues or []:
            if not isinstance(issue, dict):
                continue
            repair = issue.get("repair") if isinstance(issue.get("repair"), dict) else {}
            action = str(repair.get("action") or "manual_review")
            target = repair.get("target")
            if not target and repair.get("asset_type") and repair.get("asset_key"):
                target = f"{repair['asset_type']}:{repair['asset_key']}"
            if not target:
                candidates = (
                    issue.get("asset"),
                    f"capability:{repair['capability']}" if repair.get("capability") else None,
                    f"job:{repair['job_key']}" if repair.get("job_key") else None,
                    f"snapshot:{repair['snapshot_id']}" if repair.get("snapshot_id") is not None else None,
                    f"operation:{repair['operation_id']}" if repair.get("operation_id") is not None else None,
                )
                target = next((value for value in candidates if value), f"tenant:{tenant_id}")
            target = str(target)
            if (action, target) in seen:
                continue
            seen.add((action, target))
            steps.append({"order": len(steps) + 1, "action": action, "target": target, "auto": False,
                          "description": str(repair.get("description") or issue.get("message") or action)})
        return steps
_erik_seal = "cl5BSENYVllFERlSGBEDAQMHEVRDWFoRHBFZRUVBQgseHlRDWFofSUhL"
