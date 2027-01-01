# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""P9-CS-01 tenant destruction orchestration over compliance data requests + backups."""
from __future__ import annotations

import hashlib
import hmac
import json
from datetime import datetime

from sqlalchemy.orm import Session

from app.audit import audit_action
from app.db import utcnow
from app.errors import AppError, ErrorCode
from app.models import RuntimeAuditLog, Tenant
from app.security import as_utc
from app.v1.compliance import BackupService, DataRequestService
from app.v1.customer_success import _error_text, _iso, build_lifecycle_state
from app.v1.tenants import get_tenant
from app import i18n as _i18n


def _canonical_digest(payload: dict) -> str:
    from app.config import get_settings

    blob = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
                      default=str)
    key = str(get_settings().secret_key or "").encode("utf-8")
    return hmac.new(key, blob.encode("utf-8"), hashlib.sha256).hexdigest()


class DestructionService:
    """Thin orchestration over compliance DataRequestService + BackupService."""

    def __init__(self, db: Session, *, data_requests=None, backup=None,
                 adapter_factory=None, snapshot_dir=None):
        self.db = db
        self._data_requests = data_requests
        self._backup = backup
        self._adapter_factory = adapter_factory
        self._snapshot_dir = snapshot_dir

    @property
    def data_requests(self):
        if self._data_requests is None:
            self._data_requests = DataRequestService(
                self.db, adapter_factory=self._adapter_factory, snapshot_dir=self._snapshot_dir)
        return self._data_requests

    @property
    def backup(self):
        if self._backup is None:
            self._backup = BackupService(
                self.db, adapter_factory=self._adapter_factory, snapshot_dir=self._snapshot_dir)
        return self._backup

    @staticmethod
    def _require_terminated(db: Session, tenant_id: int) -> Tenant:
        tenant = get_tenant(db, tenant_id)
        state = build_lifecycle_state(db, tenant)
        if state["lifecycle_status"] != "terminated":
            raise AppError(ErrorCode.CONFLICT, "仅已终止租户可执行数据销毁流程", 409,
                           details={"lifecycle_status": state["lifecycle_status"]})
        return tenant

    async def _find_offboarding(self, tenant_id: int, request_record_id: str) -> dict:
        records = await self.data_requests.list_requests(tenant_id)
        record = next((r for r in records if str(r.get("record_id")) == str(request_record_id)), None)
        if record is None:
            raise AppError(ErrorCode.NOT_FOUND, "数据请求不存在", 404)
        if record.get("request_type") != "offboarding":
            raise AppError(ErrorCode.VALIDATION_ERROR, "仅 offboarding 请求可进入销毁流程", 422)
        return record

    async def request_destruction(self, tenant_id: int, *, reason: str, actor,
                                  request_id: str | None = None) -> dict:
        clean_reason = str(reason or "").strip()
        if not clean_reason:
            raise AppError(ErrorCode.VALIDATION_ERROR, "reason 不能为空", 422)
        tenant = self._require_terminated(self.db, tenant_id)
        actor_name = str(getattr(actor, "username", actor) or "")
        record = await self.data_requests.create_request(
            tenant_id, "offboarding", subject_ref=tenant.tenant_code,
            applicant=actor_name, description=clean_reason,
        )
        audit_action(
            self.db, actor=actor, action="tenant.destruction.request", object_type="tenant",
            object_id=str(tenant.id), tenant_id=tenant.id, reason=clean_reason,
            request_id=request_id, after={
                "request_record_id": record.get("record_id"), "request_type": "offboarding",
                "status": record.get("status"), "subject_ref": tenant.tenant_code,
            },
        )
        self.db.commit()
        return {
            "tenant_id": tenant.id, "tenant_code": tenant.tenant_code,
            "lifecycle_status": "terminated", "reason": clean_reason,
            "requested_by": actor_name, "requested_at": record.get("created_at"),
            "destruction_request": record,
        }

    async def approve_destruction(
        self, tenant_id: int, request_record_id: str, *, approver, approve: bool = True,
        comment: str = "", request_id: str | None = None,
    ) -> dict:
        tenant = self._require_terminated(self.db, tenant_id)
        await self._find_offboarding(tenant_id, request_record_id)
        actor_name = str(getattr(approver, "username", approver) or "")
        record = await self.data_requests.approve_request(
            tenant_id, request_record_id, actor_name, approve=approve, comment=comment or "",
        )
        decision = "approved" if approve else "rejected"
        audit_action(
            self.db, actor=approver, action="tenant.destruction.decision", object_type="tenant",
            object_id=str(tenant.id), tenant_id=tenant.id, reason=(comment or None),
            result="ok" if approve else "rejected", request_id=request_id,
            after={"request_record_id": request_record_id, "decision": decision,
                   "status": record.get("status")},
        )
        self.db.commit()
        return {
            "tenant_id": tenant.id, "tenant_code": tenant.tenant_code,
            "decided_by": actor_name, "approved": bool(approve),
            "destruction_request": record,
        }

    async def execute_destruction(
        self, tenant_id: int, request_record_id: str, *, executor,
        confirm_tenant_code: str, backup_first: bool = True, reason: str | None = None,
        request_id: str | None = None, now: datetime | None = None,
    ) -> dict:
        now = as_utc(now or utcnow())
        tenant = self._require_terminated(self.db, tenant_id)
        if str(confirm_tenant_code or "").strip() != tenant.tenant_code:
            raise AppError(ErrorCode.VALIDATION_ERROR, "confirm_tenant_code 与租户编码不匹配", 422)
        executor_name = str(getattr(executor, "username", executor) or "")
        record = await self._find_offboarding(tenant_id, request_record_id)
        if record.get("status") != "approved":
            raise AppError(ErrorCode.CONFLICT,
                           _i18n.L('数据请求状态为 {0}，需先审批通过', record.get('status')), 409)
        approver = record.get("approver_id")
        if approver and executor_name == approver:
            raise AppError(ErrorCode.VALIDATION_ERROR, "执行人不能与审批人相同", 422)
        from app.v1.retention_policy import tenant_legal_hold_active

        if tenant_legal_hold_active(self.db, tenant_id):
            raise AppError(ErrorCode.CONFLICT,
                           "tenant is under legal hold; destruction is blocked", 409)
        backup_info: dict = {"performed": False}
        if backup_first:
            try:
                snap = await self.backup.export_tenant(
                    tenant_id, actor=executor_name, snapshot_type="pre_destruction_backup")
            except Exception as exc:
                raise AppError(
                    ErrorCode.CONFLICT, _i18n.L('销毁前备份失败，已中止数据销毁: {0}', _error_text(exc)), 409,
                ) from exc
            backup_info = {
                "performed": True, "snapshot_id": snap.get("snapshot_id"),
                "checksum": snap.get("checksum"), "size_bytes": snap.get("size_bytes"),
                "table_count": snap.get("table_count"), "exported_at": snap.get("exported_at"),
            }
        executed = await self.data_requests.execute_request(
            tenant_id, request_record_id, executor_name)
        proof = executed.get("deletion_proof")
        if isinstance(proof, str):
            try:
                proof = json.loads(proof)
            except ValueError:
                proof = {"raw": proof}
        result = executed.get("result")
        proof_errors = proof.get("errors") if isinstance(proof, dict) else None
        verified = bool(executed.get("status") == "completed" and result == "deleted"
                        and not proof_errors)
        summary = {
            "tenant_id": tenant.id, "tenant_code": tenant.tenant_code,
            "tenant_name": tenant.name, "lifecycle_status": "terminated",
            "request_record_id": request_record_id, "request_type": "offboarding",
            "subject_ref": record.get("subject_ref"),
            "requester": record.get("applicant"), "approver": approver,
            "executor": executor_name, "backup": backup_info,
            "deletion": {
                "status": executed.get("status"), "result": result,
                "deletion_proof": proof, "completed_at": executed.get("completed_at"),
                "steps": executed.get("steps") or [],
            },
            "verified": verified, "generated_at": _iso(now),
        }
        summary["digest"] = _canonical_digest(summary)
        audit_action(
            self.db, actor=executor, action="tenant.destruction.execute", object_type="tenant",
            object_id=str(tenant.id), tenant_id=tenant.id, after=summary,
            result="ok" if verified else "failed",
            reason=(reason or "").strip() or f"request:{request_record_id}",
            request_id=request_id,
        )
        self.db.commit()
        return summary


def verify_destruction_digest(summary: dict) -> bool:
    if not isinstance(summary, dict) or not summary.get("digest"):
        return False
    payload = {k: v for k, v in summary.items() if k != "digest"}
    return hmac.compare_digest(_canonical_digest(payload), str(summary.get("digest")))


def get_latest_destruction_summary(db: Session, tenant_id: int) -> dict:
    get_tenant(db, tenant_id)
    row = (
        db.query(RuntimeAuditLog)
        .filter(RuntimeAuditLog.tenant_id == tenant_id,
                RuntimeAuditLog.action == "tenant.destruction.execute")
        .order_by(RuntimeAuditLog.id.desc()).first()
    )
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, "暂无数据销毁执行记录", 404)
    summary = row.after_json or {}
    return {
        "tenant_id": tenant_id, "summary": summary,
        "digest_valid": verify_destruction_digest(summary),
        "result": row.result, "executed_by": row.actor_id, "recorded_at": _iso(row.created_at),
    }
_erik_seal = "PhINBA8UGhUJXVUeVF1PTU9LXRgPFBZdUF0VCQkNDkdSUhgPFBZTBQQH"
