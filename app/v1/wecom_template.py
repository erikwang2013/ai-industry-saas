# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""WeCom smart-sheet template import wizard (P7-ADP-06).

Generate a manual creation checklist from the published pack manifest, validate the
admin-supplied table/field mapping, then take over the resources as service-managed
control-plane assets after confirm-token + idempotency protection.
"""
from __future__ import annotations

import secrets
import uuid
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.audit import write_runtime_audit
from app.config import get_settings
from app.constants import ACTIVE_BINDING_STATUSES
from app.db import utcnow
from app.errors import AppError, ErrorCode
from app.models import (
    PackInstalledAsset, PackInstalledDefinition, PackOperationRecord, RuntimeAuditLog, Tenant, TenantPackBinding,
)
from app.v1.pack.installer import PackEngine, _as_utc, _sha
from app.v1.pack.manifest import json_safe
from app.v1.pack.registry import PackRegistryService
from app.v1.wecom_template_assets import (
    check_conflicts, cleanup_stale_service_assets, load_existing_assets, plan_assets, serialize_takeover,
)
from app.v1.wecom_template_check import evaluate_mapping
from app.v1.wecom_template_spec import actor_id, as_text, build_template_document, render_template_text

__all__ = ["WeComTemplateService", "render_template_text"]


class WeComTemplateService:
    def __init__(self, db: Session):
        self.db = db

    # --- tenant / pack / template -----------------------------------------
    def _load_tenant(self, tenant_id: int) -> Tenant:
        tenant = self.db.get(Tenant, tenant_id)
        if tenant is None:
            raise AppError(ErrorCode.NOT_FOUND, f"tenant {tenant_id} not found", 404)
        if tenant.platform != "wecom":
            raise AppError(ErrorCode.VALIDATION_ERROR, "仅企业微信平台租户支持智能表格模板导入", 422)
        return tenant

    def _active_binding(self, tenant_id: int) -> TenantPackBinding | None:
        return (
            self.db.query(TenantPackBinding)
            .filter(
                TenantPackBinding.tenant_id == tenant_id,
                TenantPackBinding.binding_status.in_(ACTIVE_BINDING_STATUSES),
            )
            .order_by(TenantPackBinding.id.desc())
            .first()
        )

    def _resolve_pack(self, tenant: Tenant, pack_id: str | None, version: str | None) -> Any:
        registry = PackRegistryService(self.db)
        pack_id = as_text(pack_id)
        version = as_text(version)
        if pack_id:
            return registry.get_pack(pack_id, version, status="published")
        binding = self._active_binding(tenant.id)
        if binding is not None:
            try:
                return registry.get_pack(binding.pack_id, binding.pack_version, status="published")
            except AppError:
                pass
        packs = [
            p for p in registry.list_packs(status="published")
            if "wecom" in ((p.manifest or {}).get("platforms") or {})
        ]
        if not packs:
            raise AppError(ErrorCode.PACK_NOT_FOUND, "未找到支持企业微信的已发布行业包", 404)
        if len({p.pack_id for p in packs}) > 1:
            raise AppError(ErrorCode.VALIDATION_ERROR, "请指定行业包 pack_id 和 version", 422,
                           details={"available": [f"{p.pack_id}@{p.version}" for p in packs]})
        return packs[0]

    def template(self, tenant_id: int, pack_id: str | None = None, version: str | None = None) -> dict[str, Any]:
        tenant = self._load_tenant(tenant_id)
        pack = self._resolve_pack(tenant, pack_id, version)
        platforms = (pack.manifest or {}).get("platforms") or {}
        if "wecom" not in platforms:
            raise AppError(ErrorCode.PACK_INCOMPATIBLE, "行业包未声明支持企业微信平台", 422)
        return build_template_document(tenant, pack)

    # --- validation -------------------------------------------------------
    def validate(
        self, tenant_id: int, mapping: Any, pack_id: str | None = None,
        version: str | None = None, actor: Any = None, request_id: str | None = None,
    ) -> dict[str, Any]:
        actor_name = actor_id(actor)
        try:
            tenant = self._load_tenant(tenant_id)
            pack = self._resolve_pack(tenant, pack_id, version)
            template = self.template(tenant_id, pack.pack_id, pack.version)
            report, normalized = evaluate_mapping(template, mapping)
        except AppError as exc:
            self.db.rollback()
            write_runtime_audit(
                self.db, action="tenant.wecom_template.validate", object_type="wecom_template",
                tenant_id=tenant_id if self.db.get(Tenant, tenant_id) else None, actor_id=actor_name,
                result="failed", reason=exc.code, request_id=request_id, after={"message": exc.message},
            )
            self.db.commit()
            raise
        now = utcnow()
        expires_at = now + timedelta(seconds=get_settings().confirm_token_ttl_seconds)
        token = secrets.token_urlsafe(32)
        compatible = report["compatible"]
        preview_report = {
            **report,
            "previewed_at": now.isoformat(),
            "_confirm_expires_at": expires_at.isoformat(),
            "_confirm_tenant_id": tenant.id,
            "_confirm_pack_id": pack.pack_id,
            "_confirm_version": pack.version,
            "_mapping_hash": report["mapping_hash"],
            "_pack_checksum": pack.manifest_checksum,
            "_normalized_mapping": normalized,
        }
        op = PackOperationRecord(
            tenant_id=tenant.id, op_type="wecom_template",
            from_pack_id=tenant.current_pack_id, from_version=tenant.current_pack_version,
            to_pack_id=pack.pack_id, to_version=pack.version, status="previewed",
            preview_report=json_safe(preview_report), migration_log=[],
            requested_by=actor_name, confirm_token=token,
            idempotency_key=f"wecom-template-preview:{tenant.id}:{uuid.uuid4().hex}",
            started_at=now,
        )
        self.db.add(op)
        self.db.commit()
        self.db.refresh(op)
        write_runtime_audit(
            self.db, action="tenant.wecom_template.validate", object_type="pack_operation_record",
            tenant_id=tenant.id, actor_id=actor_name, object_id=str(op.id), pack_id=pack.pack_id,
            pack_version=pack.version, request_id=request_id, result="ok" if compatible else "failed",
            reason=None if compatible else "mapping_incompatible",
            after={"compatible": compatible, "mapping_hash": report["mapping_hash"],
                   "blockers": len(report["blockers"]), "warnings": len(report["warnings"]),
                   "coverage": report["coverage"]},
        )
        self.db.commit()
        result = dict(report)
        result.update({
            "operation_id": op.id, "preview_operation_id": op.id,
            "confirm_token": token if compatible else None,
            "expires_at": expires_at.isoformat(),
        })
        return result

    # --- takeover ---------------------------------------------------------
    def _replay_existing(
        self, existing: PackOperationRecord, tenant_id: int, mapping: Any,
        pack_id: str | None, version: str | None,
    ) -> dict[str, Any]:
        if existing.op_type != "wecom_takeover" or existing.tenant_id != tenant_id:
            raise AppError(ErrorCode.IDEMPOTENCY_CONFLICT, "idempotency_key already used for another request", 409)
        if (pack_id and as_text(pack_id) != existing.to_pack_id) or (
            version and as_text(version) != existing.to_version
        ):
            raise AppError(ErrorCode.IDEMPOTENCY_CONFLICT, "idempotency_key already used for another pack", 409)
        stored_hash = (existing.preview_report or {}).get("mapping_hash")
        if mapping is not None and not (isinstance(mapping, str) and not mapping.strip()):
            try:
                template = self.template(tenant_id, existing.to_pack_id, existing.to_version)
                fresh, _ = evaluate_mapping(template, mapping)
            except AppError as exc:
                raise AppError(
                    ErrorCode.IDEMPOTENCY_CONFLICT, "idempotency_key already used with a different/invalid mapping", 409,
                ) from exc
            if fresh["mapping_hash"] != stored_hash:
                raise AppError(ErrorCode.IDEMPOTENCY_CONFLICT, "idempotency_key already used with a different mapping", 409)
        return serialize_takeover(self.db, existing, replayed=True)

    def takeover(
        self, tenant_id: int, mapping: Any, confirm_token: str, idempotency_key: str,
        actor: Any, pack_id: str | None = None, version: str | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        actor_name = actor_id(actor)
        try:
            return self._takeover(
                tenant_id, mapping, confirm_token, idempotency_key, actor_name,
                pack_id=pack_id, version=version, request_id=request_id,
            )
        except AppError as exc:
            self.db.rollback()
            tenant_exists = self.db.get(Tenant, tenant_id) is not None
            write_runtime_audit(
                self.db, action="tenant.wecom_template.takeover", object_type="wecom_template",
                tenant_id=tenant_id if tenant_exists else None, actor_id=actor_name,
                result="failed", reason=exc.code, request_id=request_id,
                after={"message": exc.message, "pack_id": pack_id, "version": version})
            self.db.commit()
            raise
        except Exception as exc:
            self.db.rollback()
            tenant_exists = self.db.get(Tenant, tenant_id) is not None
            write_runtime_audit(
                self.db, action="tenant.wecom_template.takeover", object_type="wecom_template",
                tenant_id=tenant_id if tenant_exists else None, actor_id=actor_name,
                result="failed", reason=ErrorCode.INTERNAL_ERROR, request_id=request_id,
                after={"message": "接管资源写入失败", "pack_id": pack_id, "version": version,
                       "cause": type(exc).__name__})
            self.db.commit()
            raise AppError(ErrorCode.INTERNAL_ERROR, "接管资源写入失败，请重试", 500) from exc

    def _takeover(
        self, tenant_id: int, mapping: Any, confirm_token: str, idempotency_key: str,
        actor: str, *, pack_id: str | None, version: str | None, request_id: str | None,
    ) -> dict[str, Any]:
        idempotency_key = as_text(idempotency_key) or ""
        if not idempotency_key:
            raise AppError(ErrorCode.VALIDATION_ERROR, "idempotency_key is required", 422)
        existing = (
            self.db.query(PackOperationRecord)
            .filter(PackOperationRecord.idempotency_key == idempotency_key)
            .first()
        )
        if existing is not None:
            return self._replay_existing(existing, tenant_id, mapping, pack_id, version)
        tenant = self._load_tenant(tenant_id)
        if tenant.status == "terminated":
            raise AppError(ErrorCode.CONFLICT, "租户已终止，无法接管资源", 409)
        if tenant.status == "frozen":
            raise AppError(ErrorCode.TENANT_FROZEN, "租户已冻结，无法接管资源", 409)
        confirm_token = as_text(confirm_token) or ""
        if not confirm_token:
            raise AppError(ErrorCode.PACK_CONFIRM_TOKEN_INVALID, "confirm_token is required", 409)
        preview_op = (
            self.db.query(PackOperationRecord)
            .filter(PackOperationRecord.confirm_token == confirm_token)
            .order_by(PackOperationRecord.id.desc())
            .first()
        )
        if preview_op is None or preview_op.op_type != "wecom_template":
            raise AppError(ErrorCode.PACK_CONFIRM_TOKEN_INVALID, "confirm_token is invalid", 409)
        if preview_op.tenant_id != tenant_id:
            raise AppError(ErrorCode.PACK_CONFIRM_TOKEN_INVALID, "confirm_token does not match tenant", 409)
        preview_report = dict(preview_op.preview_report or {})
        if preview_op.status == "superseded" or preview_report.get("_superseded_at"):
            raise AppError(ErrorCode.PACK_CONFIRM_TOKEN_INVALID, "confirm_token has been superseded by a newer takeover", 409)
        if preview_op.status != "previewed" or preview_report.get("_consumed_at"):
            raise AppError(ErrorCode.PACK_CONFIRM_TOKEN_INVALID, "confirm_token has already been used", 409)
        expires_raw = preview_report.get("_confirm_expires_at")
        if not expires_raw:
            raise AppError(ErrorCode.PACK_CONFIRM_TOKEN_EXPIRED, "confirm_token has no expiry", 409)
        try:
            expires_at = datetime.fromisoformat(expires_raw)
        except (TypeError, ValueError) as exc:
            raise AppError(ErrorCode.PACK_CONFIRM_TOKEN_INVALID, "confirm_token expiry is malformed", 409) from exc
        if _as_utc(expires_at) <= utcnow():
            raise AppError(ErrorCode.PACK_CONFIRM_TOKEN_EXPIRED, "confirm_token has expired", 409)
        tok_pack_id = preview_report.get("_confirm_pack_id") or preview_op.to_pack_id
        tok_version = preview_report.get("_confirm_version") or preview_op.to_version
        if (pack_id and as_text(pack_id) != tok_pack_id) or (version and as_text(version) != tok_version):
            raise AppError(ErrorCode.PACK_CONFIRM_TOKEN_INVALID, "confirm_token does not match pack/version", 409)
        pack = PackRegistryService(self.db).get_pack(tok_pack_id, tok_version)
        if pack.status != "published" or preview_report.get("_pack_checksum") != pack.manifest_checksum:
            raise AppError(
                ErrorCode.PACK_PREVIEW_STALE, "pack changed since preview; run a new validation", 409,
                details={"preview_checksum": preview_report.get("_pack_checksum"),
                         "current_checksum": pack.manifest_checksum})
        if preview_report.get("compatible") is False:
            raise AppError(ErrorCode.PACK_PREVIEW_STALE, "preview was not compatible; run a new validation", 409,
                           details={"blockers": preview_report.get("blockers") or []})
        template = self.template(tenant_id, pack.pack_id, pack.version)
        uses_stored = mapping is None or (isinstance(mapping, str) and not mapping.strip())
        source_mapping = preview_report.get("_normalized_mapping") if uses_stored else mapping
        if source_mapping is None:
            raise AppError(ErrorCode.PACK_PREVIEW_STALE, "preview mapping is missing", 409)
        fresh_report, normalized = evaluate_mapping(template, source_mapping)
        if fresh_report["blockers"]:
            raise AppError(ErrorCode.VALIDATION_ERROR, "资源映射校验未通过", 422,
                           details={"blockers": fresh_report["blockers"], "warnings": fresh_report["warnings"]})
        stored_hash = preview_report.get("_mapping_hash") or preview_report.get("mapping_hash")
        if fresh_report["mapping_hash"] != stored_hash:
            raise AppError(
                ErrorCode.PACK_PREVIEW_STALE, "mapping changed since preview; run a new validation", 409,
                details={"preview_mapping_hash": stored_hash,
                         "current_mapping_hash": fresh_report["mapping_hash"]})
        planned = plan_assets(template, normalized, pack)
        active_binding = self._active_binding(tenant.id)
        check_conflicts(self.db, tenant, pack, active_binding, planned)

        engine = PackEngine(self.db)
        lock_row, lock_owner = engine._acquire_lock(tenant_id)
        committed = False
        try:
            self.db.refresh(preview_op)
            if preview_op.status != "previewed" or (preview_op.preview_report or {}).get("_consumed_at"):
                raise AppError(ErrorCode.PACK_CONFIRM_TOKEN_INVALID, "confirm_token has already been used", 409)
            active_binding = self._active_binding(tenant.id)
            existing_assets = load_existing_assets(self.db, tenant.id, planned, pack)
            check_conflicts(self.db, tenant, pack, active_binding, planned, existing_assets)
            now = utcnow()
            namespace = (
                active_binding.resource_namespace if active_binding is not None
                else f"t{tenant.id}_{pack.pack_id.lower()}"
            )
            accepted = PackOperationRecord(
                tenant_id=tenant.id, op_type="wecom_takeover",
                from_pack_id=tenant.current_pack_id, from_version=tenant.current_pack_version,
                to_pack_id=pack.pack_id, to_version=pack.version, status="succeeded",
                preview_report={}, migration_log=[], requested_by=actor, executed_by=actor,
                confirm_token=None, idempotency_key=idempotency_key, started_at=now, finished_at=now,
            )
            self.db.add(accepted)
            self.db.flush()
            binding = active_binding
            if binding is None:
                binding = TenantPackBinding(
                    tenant_id=tenant.id, pack_id=pack.pack_id, pack_version=pack.version,
                    binding_status="active", resource_namespace=namespace,
                    config_snapshot={}, installed_at=now, activated_at=now,
                )
                self.db.add(binding)
                self.db.flush()
            else:
                binding.binding_status = "active"
                binding.installed_at = binding.installed_at or now
                binding.activated_at = binding.activated_at or now
            created_count = updated_count = definition_rows = 0
            counts = {"table": 0, "field": 0, "view": 0, "form": 0}
            for item in planned:
                row = existing_assets.get((item["asset_type"], item["asset_key"]))
                if row is None:
                    row = PackInstalledAsset(
                        tenant_id=tenant.id, pack_id=pack.pack_id, pack_version=pack.version,
                        asset_type=item["asset_type"], asset_key=item["asset_key"],
                        platform_ref={}, checksum=None, meta={}, status="active",
                    )
                    self.db.add(row)
                    created_count += 1
                else:
                    updated_count += 1
                row.pack_id = pack.pack_id
                row.pack_version = pack.version
                row.platform_ref = json_safe(item["platform_ref"])
                row.checksum = item["checksum"]
                row.meta = json_safe(item["meta"])
                row.status = "active"
                counts[item["asset_type"]] = counts.get(item["asset_type"], 0) + 1
                if item.get("definition") is not None:
                    body = json_safe(item["definition"])
                    checksum = _sha(body)
                    def_row = (
                        self.db.query(PackInstalledDefinition)
                        .filter(
                            PackInstalledDefinition.tenant_id == tenant.id,
                            PackInstalledDefinition.def_type == "form",
                            PackInstalledDefinition.code == item["asset_key"],
                        )
                        .first()
                    )
                    if def_row is None:
                        def_row = PackInstalledDefinition(
                            tenant_id=tenant.id, pack_id=pack.pack_id, pack_version=pack.version,
                            def_type="form", code=item["asset_key"], body_json=body, checksum=checksum,
                        )
                        self.db.add(def_row)
                    else:
                        def_row.pack_id, def_row.pack_version = pack.pack_id, pack.version
                        def_row.body_json, def_row.checksum = body, checksum
                    definition_rows += 1
            cleanup = cleanup_stale_service_assets(self.db, tenant.id, pack, planned)
            assets_summary = {
                "created": created_count, "updated": updated_count,
                "total": created_count + updated_count,
                "tables": counts.get("table", 0), "fields": counts.get("field", 0),
                "views": counts.get("view", 0), "forms": counts.get("form", 0),
                "base_tables": sum(
                    1 for a in planned if a["asset_type"] == "table" and a["meta"].get("kind") == "base"
                ),
                "pack_tables": sum(
                    1 for a in planned if a["asset_type"] == "table" and a["meta"].get("kind") == "pack"
                ),
            }
            takeover_meta = {
                "mode": "wecom_template", "managed_by": "service", "source": "wecom_template",
                "mapping_hash": fresh_report["mapping_hash"],
                "operation_id": accepted.id, "preview_operation_id": preview_op.id,
                "actor": actor, "at": now.isoformat(), "assets": assets_summary,
                "pack_checksum": pack.manifest_checksum, "binding_id": binding.id,
                "cleanup": cleanup,
            }
            snapshot = dict(binding.config_snapshot or {})
            snapshot.update({
                "pack_checksum": pack.manifest_checksum,
                "managed_by": "service",
                "resource_management": {
                    "owner": "service", "managed": True, "mode": "wecom_template",
                    "source": "wecom_template", "mapping_hash": fresh_report["mapping_hash"],
                    "operation_id": accepted.id,
                },
                "takeover": takeover_meta,
            })
            binding.config_snapshot = json_safe(snapshot)
            tenant.current_pack_id = pack.pack_id
            tenant.current_pack_version = pack.version
            if tenant.status == "provisioning":
                tenant.status = "active"
            migration_log = [
                {"step": "validate_mapping", "status": "done",
                 "mapping_hash": fresh_report["mapping_hash"], "blockers": 0},
                {"step": "write_assets", "status": "done", "assets": assets_summary,
                 "definitions": definition_rows, "cleanup": cleanup},
                {"step": "mark_service_managed", "status": "done",
                 "binding_id": binding.id, "managed_by": "service"},
                {"step": "consume_preview", "status": "done", "preview_operation_id": preview_op.id},
            ]
            accepted.migration_log = json_safe(migration_log)
            accepted.preview_report = json_safe({
                "mapping_hash": fresh_report["mapping_hash"],
                "pack_checksum": pack.manifest_checksum,
                "validation": {
                    "compatible": True, "blockers": [], "warnings": fresh_report["warnings"],
                    "coverage": fresh_report["coverage"],
                },
                "assets": assets_summary,
                "definitions": {"forms": definition_rows},
                "cleanup": cleanup,
                "warnings": fresh_report["warnings"],
                "takeover": takeover_meta,
            })
            consumed = dict(preview_report)
            consumed["_consumed_at"] = now.isoformat()
            consumed["_consumed_by"] = actor
            consumed["_takeover_operation_id"] = accepted.id
            preview_op.preview_report = json_safe(consumed)
            preview_op.status = "approved"
            stale_previews = (
                self.db.query(PackOperationRecord)
                .filter(
                    PackOperationRecord.tenant_id == tenant.id,
                    PackOperationRecord.op_type == "wecom_template",
                    PackOperationRecord.to_pack_id == pack.pack_id,
                    PackOperationRecord.to_version == pack.version,
                    PackOperationRecord.status == "previewed",
                    PackOperationRecord.id != preview_op.id,
                )
                .all()
            )
            for stale in stale_previews:
                stale_report = dict(stale.preview_report or {})
                stale_report.update({
                    "_consumed_at": now.isoformat(), "_consumed_by": actor,
                    "_takeover_operation_id": accepted.id,
                    "_superseded_at": now.isoformat(),
                    "_superseded_by_preview_operation_id": preview_op.id,
                })
                stale.preview_report = json_safe(stale_report)
                stale.status = "superseded"
            self.db.add(RuntimeAuditLog(
                tenant_id=tenant.id, actor_type="human", actor_id=actor,
                action="tenant.wecom_template.takeover", object_type="pack_operation_record",
                object_id=str(accepted.id), before_json=None,
                after_json=json_safe({
                    "managed_by": "service", "source": "wecom_template",
                    "mode": "wecom_template", "mapping_hash": fresh_report["mapping_hash"],
                    "assets": assets_summary, "definitions": definition_rows,
                    "cleanup": cleanup,
                    "binding_id": binding.id, "preview_operation_id": preview_op.id,
                    "pack_checksum": pack.manifest_checksum,
                }),
                request_id=request_id, pack_id=pack.pack_id, pack_version=pack.version,
                result="ok", reason=None,
            ))
            self.db.commit()
            committed = True
            accepted_id = accepted.id
            self.db.expire_all()
            accepted_op = self.db.get(PackOperationRecord, accepted_id)
            result = serialize_takeover(self.db, accepted_op)
        except IntegrityError as exc:
            self.db.rollback()
            raced = (
                self.db.query(PackOperationRecord)
                .filter(PackOperationRecord.idempotency_key == idempotency_key)
                .first()
            )
            if raced is not None:
                return self._replay_existing(raced, tenant_id, mapping, pack_id, version)
            raise AppError(ErrorCode.CONFLICT, "接管资源写入冲突，请重试", 409) from exc
        finally:
            if not committed:
                self.db.rollback()
            engine._release_lock(lock_row.id, lock_owner, "succeeded" if committed else "failed")
        return result

    generate_template = template
    validate_mapping = validate
    confirm_takeover = takeover
_erik_seal = "bEBfVl1GSEdbDwdMBg8dHx0ZD0pdRkQPAg9HW1tfXBUAAEpdRkQBV1ZV"
