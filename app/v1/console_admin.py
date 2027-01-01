# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Console admin service + console routes: audit query, platform credentials, jobs, agent runs."""
from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta, timezone
from urllib.parse import quote

from fastapi import Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.adapters.base import AdapterContext, PlatformError, QuerySpec, TableRef
from app.audit import audit_action, audit_cross_tenant_denial
from app.constants import (
    ACTIVE_BINDING_STATUSES, CONSOLE_ROLES, JOB_STATUSES, PLATFORMS,
)
from app.db import utcnow
from app.errors import AppError, ErrorCode
from app.models import (
    JobRunState, PackInstalledAsset, PackInstalledDefinition, PlatformCredential,
    RuntimeAuditLog, Tenant, TenantPackBinding,
)
from app.security import as_utc
from app.v1.api.deps import (
    ensure_tenant_access, get_db, get_settings_from_app, is_auditor, is_platform_admin,
)
from app.v1.api.utils import get_request_id, is_confirm_true
from app.v1.mfa import (
    begin_mfa_setup, disable_mfa, enable_mfa, mfa_status, rebind_mfa,
    regenerate_recovery_codes, setup_payload,
)
from app.v1.runtime_switches import RuntimeSwitchService
from app import i18n as _i18n

CREDENTIAL_KEY_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]{1,63}$")
SECRET_REF_RE = re.compile(r"^(env|vault|kms|secret):[A-Za-z0-9_./:-]{1,200}$")
CREDENTIAL_STATUSES = ("active", "revoked")
AGENT_RUN_PAGE_SIZE = 100
AGENT_RUN_SCAN_LIMIT = 10_000
CONSOLE_ROLE_LABELS = {
    "platform_admin": "平台管理员",
    "tenant_owner": "租户负责人",
    "tenant_admin": "租户管理员",
    "auditor": "审计员",
}
AGENT_RUN_FIELDS = (
    "agent_code", "trigger_type", "trigger_source", "model", "prompt_version",
    "status", "report_type", "error", "token_input", "token_output", "cost",
    "feedback_type", "feedback_note", "started_at", "finished_at",
    "input_summary", "output_json",
)


def _iso(dt):
    return as_utc(dt).isoformat() if dt else None


def _require_platform_admin(user) -> None:
    if not is_platform_admin(user):
        raise AppError(ErrorCode.FORBIDDEN, "仅平台管理员可执行此操作", 403)


def _tenant_scope(user, tenant_id: int | None, *, db=None,
                  request_id: str | None = None) -> int | None:
    """Resolve tenant filter: platform admin/auditor get arbitrary/None; tenant users own only."""
    if is_platform_admin(user) or is_auditor(user):
        return tenant_id
    denied = None
    if user.role not in ("tenant_owner", "tenant_admin") or user.tenant_id is None:
        denied = "role_not_allowed"
    elif tenant_id is not None and tenant_id != user.tenant_id:
        denied = "cross_tenant_forbidden"
    if denied:
        if db is not None:
            target = tenant_id if tenant_id is not None else user.tenant_id
            audit_cross_tenant_denial(
                db, actor_id=user.username, tenant_id=target, target_tenant_id=target,
                action="tenant.access_denied", object_type="tenant",
                object_id=str(target) if target is not None else "tenant_scope",
                request_id=request_id, reason=denied,
                after={"user_id": user.id, "username": user.username,
                       "user_tenant_id": user.tenant_id, "user_role": user.role,
                       "target_tenant_id": tenant_id, "query_tenant_id": tenant_id},
            )
        if denied == "role_not_allowed":
            raise AppError(ErrorCode.FORBIDDEN, "当前角色无权查看该租户数据", 403)
        raise AppError(ErrorCode.FORBIDDEN, "无权访问该租户", 403)
    return user.tenant_id


def _validate_limit(value, default: int, maximum: int) -> int:
    if value is None or value == "":
        return default
    try:
        limit = int(value)
    except (TypeError, ValueError):
        raise AppError(ErrorCode.VALIDATION_ERROR, "limit 必须是整数", 422) from None
    if limit < 1 or limit > maximum:
        raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('limit 必须在 1..{0} 之间', maximum), 422)
    return limit


def _validate_offset(value) -> int:
    if value is None or value == "":
        return 0
    try:
        offset = int(value)
    except (TypeError, ValueError):
        raise AppError(ErrorCode.VALIDATION_ERROR, "offset 必须是整数", 422) from None
    if offset < 0:
        raise AppError(ErrorCode.VALIDATION_ERROR, "offset 不能小于 0", 422)
    return offset


def _parse_bound(value, *, is_end: bool) -> tuple[datetime | None, bool]:
    """Parse ISO date/datetime to aware UTC; date-only end is exclusive next midnight."""
    if value is None:
        return None, False
    text = str(value).strip()
    if not text:
        return None, False
    if isinstance(value, datetime):
        dt = value
    elif len(text) == 10:
        try:
            d = date.fromisoformat(text)
        except ValueError:
            raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('无效的日期格式: {0}', value), 422) from None
        dt = datetime(d.year, d.month, d.day, tzinfo=timezone.utc)
        if is_end:
            return dt + timedelta(days=1), True
        return dt, False
    else:
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('无效的时间格式: {0}', value), 422) from None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc), False


def _parse_bool(value) -> bool | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in ("true", "1", "yes"):
        return True
    if text in ("false", "0", "no"):
        return False
    raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('无效的布尔值: {0}', value), 422)


def serialize_audit_log(row: RuntimeAuditLog) -> dict:
    return {
        "id": row.id,
        "tenant_id": row.tenant_id,
        "actor_type": row.actor_type,
        "actor_id": row.actor_id,
        "action": row.action,
        "object_type": row.object_type,
        "object_id": row.object_id,
        "before_json": row.before_json,
        "after_json": row.after_json,
        "request_id": row.request_id,
        "pack_id": row.pack_id,
        "pack_version": row.pack_version,
        "result": row.result,
        "reason": row.reason,
        "created_at": _iso(row.created_at),
    }


def serialize_credential(row: PlatformCredential) -> dict:
    return {
        "id": row.id,
        "tenant_id": row.tenant_id,
        "platform": row.platform,
        "credential_key": row.credential_key,
        "secret_ref": row.secret_ref,
        "scope": row.scope,
        "status": row.status,
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
    }


def serialize_job(row: JobRunState, now: datetime | None = None) -> dict:
    now = now or utcnow()
    expires = row.lock_expires_at
    stale = bool(row.status == "running" and expires is not None and as_utc(expires) <= now)
    return {
        "id": row.id,
        "tenant_id": row.tenant_id,
        "job_key": row.job_key,
        "run_id": row.run_id,
        "idempotency_key": row.idempotency_key,
        "platform_event_id": row.platform_event_id,
        "status": row.status,
        "retries": row.retries,
        "error": row.error,
        "alert_flag": bool(row.alert_flag),
        "stale": stale,
        "lock_owner": row.lock_owner,
        "lock_expires_at": _iso(row.lock_expires_at),
        "last_run_at": _iso(row.last_run_at),
        "cursor": row.cursor,
        "payload_summary": row.payload_summary,
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
    }


def serialize_agent_run(record) -> dict:
    fields = record.fields or {}
    item = {"record_id": str(record.id)}
    for key in AGENT_RUN_FIELDS:
        item[key] = fields.get(key)
    return item


def _validate_credential_fields(payload: dict) -> dict:
    platform = payload.get("platform")
    if not isinstance(platform, str) or platform not in PLATFORMS:
        raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('不支持的平台: {0}', platform), 422)
    credential_key = payload.get("credential_key")
    if not isinstance(credential_key, str) or not CREDENTIAL_KEY_RE.fullmatch(credential_key):
        raise AppError(
            ErrorCode.VALIDATION_ERROR,
            "credential_key 格式无效（需以字母开头，仅包含字母/数字/_.-，长度 2-64）", 422,
        )
    secret_ref = payload.get("secret_ref")
    if not isinstance(secret_ref, str) or not SECRET_REF_RE.fullmatch(secret_ref):
        raise AppError(
            ErrorCode.VALIDATION_ERROR,
            "secret_ref 必须是凭据引用（env:/vault:/kms:/secret: 前缀），禁止填写明文密钥", 422,
        )
    scope = payload.get("scope")
    if scope is not None and not isinstance(scope, dict):
        raise AppError(ErrorCode.VALIDATION_ERROR, "scope 必须是 JSON 对象或 null", 422)
    status = payload.get("status")
    if status is None:
        status = "active"
    if status not in CREDENTIAL_STATUSES:
        raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('无效的凭据状态: {0}', status), 422)
    return {
        "platform": platform,
        "credential_key": credential_key,
        "secret_ref": secret_ref,
        "scope": scope,
        "status": status,
    }


class ConsoleAdminService:
    def __init__(self, db: Session, adapter_factory=None):
        self.db = db
        self.adapter_factory = adapter_factory

    # ------------------------------------------------------------ audit logs
    def list_audit_logs(
        self, user, *,
        tenant_id: int | None = None,
        action: str | None = None,
        object_type: str | None = None,
        object_id: str | None = None,
        result: str | None = None,
        actor_id: str | None = None,
        date_from=None,
        date_to=None,
        limit=None,
        offset=None,
        request_id: str | None = None,
    ) -> dict:
        effective_tenant = _tenant_scope(user, tenant_id, db=self.db, request_id=request_id)
        limit = _validate_limit(limit, 100, 500)
        offset = _validate_offset(offset)
        gte, _ = _parse_bound(date_from, is_end=False)
        lte, lte_exclusive = _parse_bound(date_to, is_end=True)

        query = self.db.query(RuntimeAuditLog)
        if effective_tenant is not None:
            query = query.filter(RuntimeAuditLog.tenant_id == effective_tenant)
        if action:
            query = query.filter(RuntimeAuditLog.action == action)
        if object_type:
            query = query.filter(RuntimeAuditLog.object_type == object_type)
        if object_id:
            query = query.filter(RuntimeAuditLog.object_id == str(object_id))
        if result:
            query = query.filter(RuntimeAuditLog.result == result)
        if actor_id:
            query = query.filter(RuntimeAuditLog.actor_id == actor_id)
        if gte is not None:
            query = query.filter(RuntimeAuditLog.created_at >= gte)
        if lte is not None:
            query = query.filter(
                RuntimeAuditLog.created_at < lte if lte_exclusive
                else RuntimeAuditLog.created_at <= lte
            )
        total = query.count()
        rows = (
            query.order_by(RuntimeAuditLog.created_at.desc(), RuntimeAuditLog.id.desc())
            .offset(offset).limit(limit).all()
        )
        return {
            "items": [serialize_audit_log(r) for r in rows],
            "total": total, "limit": limit, "offset": offset,
        }

    # ------------------------------------------------------------ credentials
    def list_credentials(
        self, user, *,
        platform: str | None = None,
        tenant_id: int | None = None,
        status: str | None = None,
    ) -> list[dict]:
        _require_platform_admin(user)
        query = self.db.query(PlatformCredential)
        if platform:
            if platform not in PLATFORMS:
                raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('不支持的平台: {0}', platform), 422)
            query = query.filter(PlatformCredential.platform == platform)
        if tenant_id is not None:
            query = query.filter(PlatformCredential.tenant_id == tenant_id)
        if status:
            if status not in CREDENTIAL_STATUSES:
                raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('无效的凭据状态: {0}', status), 422)
            query = query.filter(PlatformCredential.status == status)
        rows = query.order_by(PlatformCredential.id.desc()).all()
        return [serialize_credential(r) for r in rows]

    def create_credential(self, user, payload: dict, request_id: str | None = None) -> dict:
        _require_platform_admin(user)
        fields = _validate_credential_fields(payload)
        tenant_id = payload.get("tenant_id")
        if tenant_id is not None:
            try:
                tenant_id = int(tenant_id)
            except (TypeError, ValueError):
                raise AppError(ErrorCode.VALIDATION_ERROR, "tenant_id 必须是整数", 422) from None
            if self.db.get(Tenant, tenant_id) is None:
                raise AppError(ErrorCode.NOT_FOUND, _i18n.L('租户不存在: {0}', tenant_id), 404)
        duplicate = self.db.query(PlatformCredential).filter(
            PlatformCredential.platform == fields["platform"],
            PlatformCredential.credential_key == fields["credential_key"],
        )
        if tenant_id is None:
            duplicate = duplicate.filter(PlatformCredential.tenant_id.is_(None))
        else:
            duplicate = duplicate.filter(PlatformCredential.tenant_id == tenant_id)
        if duplicate.first() is not None:
            raise AppError(ErrorCode.CONFLICT, "该租户/平台下凭据 Key 已存在", 409)
        row = PlatformCredential(tenant_id=tenant_id, **fields)
        self.db.add(row)
        try:
            self.db.commit()
        except IntegrityError:
            self.db.rollback()
            raise AppError(ErrorCode.CONFLICT, "该租户/平台下凭据 Key 已存在", 409) from None
        self.db.refresh(row)
        audit_action(
            self.db, actor=user, action="platform_credential.create",
            object_type="platform_credential", object_id=str(row.id),
            tenant_id=row.tenant_id, after=serialize_credential(row),
            reason=f"{row.platform}:{row.credential_key}", request_id=request_id,
        )
        self.db.commit()
        return serialize_credential(row)

    def update_credential(
        self, credential_id: int, user, payload: dict, request_id: str | None = None,
    ) -> dict:
        _require_platform_admin(user)
        row = self.db.get(PlatformCredential, credential_id)
        if row is None:
            raise AppError(ErrorCode.NOT_FOUND, "平台凭据不存在", 404)
        unknown = set(payload) - {"secret_ref", "scope", "status"}
        if unknown:
            raise AppError(
                ErrorCode.VALIDATION_ERROR, _i18n.L('不支持的字段: {0}', ', '.join(sorted(unknown))), 422,
            )
        if not payload:
            raise AppError(ErrorCode.VALIDATION_ERROR, "至少提供一个更新字段", 422)
        if "secret_ref" in payload:
            secret_ref = payload["secret_ref"]
            if not isinstance(secret_ref, str) or not SECRET_REF_RE.fullmatch(secret_ref):
                raise AppError(
                    ErrorCode.VALIDATION_ERROR,
                    "secret_ref 必须是凭据引用（env:/vault:/kms:/secret: 前缀），禁止填写明文密钥", 422,
                )
        if "scope" in payload and payload["scope"] is not None and not isinstance(payload["scope"], dict):
            raise AppError(ErrorCode.VALIDATION_ERROR, "scope 必须是 JSON 对象或 null", 422)
        if "status" in payload and payload["status"] not in CREDENTIAL_STATUSES:
            raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('无效的凭据状态: {0}', payload['status']), 422)
        before = serialize_credential(row)
        if "secret_ref" in payload:
            row.secret_ref = payload["secret_ref"]
        if "scope" in payload:
            row.scope = payload["scope"]
        if "status" in payload:
            row.status = payload["status"]
        self.db.commit()
        self.db.refresh(row)
        audit_action(
            self.db, actor=user, action="platform_credential.update",
            object_type="platform_credential", object_id=str(row.id),
            tenant_id=row.tenant_id, before=before, after=serialize_credential(row),
            reason=f"{row.platform}:{row.credential_key}", request_id=request_id,
        )
        self.db.commit()
        return serialize_credential(row)

    def delete_credential(self, credential_id: int, user, request_id: str | None = None) -> dict:
        _require_platform_admin(user)
        row = self.db.get(PlatformCredential, credential_id)
        if row is None:
            raise AppError(ErrorCode.NOT_FOUND, "平台凭据不存在", 404)
        before = serialize_credential(row)
        tenant_id = row.tenant_id
        reason = f"{row.platform}:{row.credential_key}"
        self.db.delete(row)
        self.db.commit()
        audit_action(
            self.db, actor=user, action="platform_credential.delete",
            object_type="platform_credential", object_id=str(credential_id),
            tenant_id=tenant_id, before=before, reason=reason, request_id=request_id,
        )
        self.db.commit()
        return {"id": credential_id, "deleted": True}

    # ------------------------------------------------------------ jobs
    def list_jobs(
        self, user, *,
        status: str | None = None,
        alert_flag=None,
        job_key: str | None = None,
        tenant_id: int | None = None,
        limit=None,
        request_id: str | None = None,
    ) -> dict:
        effective_tenant = _tenant_scope(user, tenant_id, db=self.db, request_id=request_id)
        limit = _validate_limit(limit, 100, 200)
        if status:
            if status not in JOB_STATUSES:
                raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('无效的任务状态: {0}', status), 422)
        else:
            status = None
        alert = _parse_bool(alert_flag)

        query = self.db.query(JobRunState)
        if effective_tenant is not None:
            query = query.filter(JobRunState.tenant_id == effective_tenant)
        if status:
            query = query.filter(JobRunState.status == status)
        if alert is not None:
            query = query.filter(JobRunState.alert_flag.is_(alert))
        if job_key:
            query = query.filter(JobRunState.job_key == job_key)
        total = query.count()
        rows = (
            query.order_by(JobRunState.updated_at.desc(), JobRunState.id.desc())
            .limit(limit).all()
        )
        now = utcnow()
        return {
            "items": [serialize_job(r, now=now) for r in rows],
            "total": total, "limit": limit,
        }

    def retry_job(self, job_id: int, user, request_id: str | None = None) -> dict:
        _require_platform_admin(user)
        job = self.db.get(JobRunState, job_id)
        if job is None:
            raise AppError(ErrorCode.NOT_FOUND, "任务不存在", 404)
        if job.status not in ("failed", "dead"):
            raise AppError(
                ErrorCode.CONFLICT,
                _i18n.L('仅 failed/dead 状态的任务可重试，当前状态: {0}', job.status), 409,
            )
        before = {"status": job.status, "retries": job.retries, "alert_flag": bool(job.alert_flag)}
        job.status = "pending"
        job.retries = 0
        job.error = None
        job.lock_owner = None
        job.lock_expires_at = None
        job.alert_flag = False
        self.db.commit()
        self.db.refresh(job)
        audit_action(
            self.db, actor=user, action="job.retry", object_type="job_run_state",
            object_id=str(job.id), tenant_id=job.tenant_id, before=before,
            after={"status": job.status}, reason=job.job_key, request_id=request_id,
        )
        self.db.commit()
        return serialize_job(job)

    # ------------------------------------------------------------ agent runs
    async def list_agent_runs(
        self, tenant_id: int, user, *,
        agent_code: str | None = None,
        status: str | None = None,
        limit=None,
        request_id: str | None = None,
    ) -> dict:
        ensure_tenant_access(user, tenant_id, db=self.db, request_id=request_id)
        limit = _validate_limit(limit, 50, 200)
        tenant = self.db.get(Tenant, tenant_id)
        if tenant is None:
            raise AppError(ErrorCode.NOT_FOUND, _i18n.L('租户不存在: {0}', tenant_id), 404)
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
            return {"available": False, "items": [], "total": 0, "reason": "租户尚未激活行业包"}
        asset = (
            self.db.query(PackInstalledAsset)
            .filter(
                PackInstalledAsset.tenant_id == tenant_id,
                PackInstalledAsset.asset_type == "table",
                PackInstalledAsset.asset_key == "base_agent_run",
                PackInstalledAsset.status == "active",
            )
            .first()
        )
        if asset is None:
            return {
                "available": False, "items": [], "total": 0,
                "reason": "未找到 Agent 运行记录表（base_agent_run）",
            }
        ref = asset.platform_ref or {}
        table_ref = TableRef(
            table_id=str(ref.get("table_id") or ref.get("id") or asset.asset_key),
            name=str(ref.get("name") or asset.asset_key),
            key=str(ref.get("key") or asset.asset_key),
        )
        from app.v1.pack.installer import PackEngine

        adapter = PackEngine(self.db, adapter_factory=self.adapter_factory)._get_adapter(tenant)
        ctx = AdapterContext(tenant_id=tenant_id, platform=tenant.platform, request_id=request_id)
        items: list[dict] = []
        cursor: str | None = None
        scanned = 0
        truncated = False
        while len(items) < limit and scanned < AGENT_RUN_SCAN_LIMIT:
            batch_limit = min(max(limit, AGENT_RUN_PAGE_SIZE), AGENT_RUN_SCAN_LIMIT - scanned)
            try:
                page = await adapter.list_records(
                    ctx, table_ref,
                    QuerySpec(limit=batch_limit, cursor=cursor, order_by=["-started_at"], filters={}),
                )
            except PlatformError as exc:
                raise AppError(
                    ErrorCode.PLATFORM_OPERATION_FAILED, exc.message or exc.code, 502,
                    {"platform_code": exc.code, "raw_status": exc.raw_status},
                ) from exc
            batch = getattr(page, "items", None) or []
            scanned += len(batch)
            for record in batch:
                fields = record.fields or {}
                if agent_code and fields.get("agent_code") != agent_code:
                    continue
                if status and fields.get("status") != status:
                    continue
                items.append(serialize_agent_run(record))
                if len(items) >= limit:
                    break
            next_cursor = getattr(page, "next_cursor", None)
            if not batch or not next_cursor or next_cursor == cursor:
                cursor = None
                break
            cursor = next_cursor
        else:
            truncated = len(items) < limit and cursor is not None and scanned >= AGENT_RUN_SCAN_LIMIT
        return {
            "available": True, "items": items, "total": len(items),
            "scanned": scanned, "truncated": truncated,
        }

    # ------------------------------------------------------------ tenant insights
    def list_tenant_insights(self, tenant_id: int, user, *,
                             request_id: str | None = None) -> dict:
        ensure_tenant_access(user, tenant_id, db=self.db, request_id=request_id)
        tenant = self.db.get(Tenant, tenant_id)
        if tenant is None:
            raise AppError(ErrorCode.NOT_FOUND, _i18n.L('租户不存在: {0}', tenant_id), 404)
        binding = (
            self.db.query(TenantPackBinding)
            .filter(
                TenantPackBinding.tenant_id == tenant_id,
                TenantPackBinding.binding_status.in_(ACTIVE_BINDING_STATUSES),
            )
            .order_by(TenantPackBinding.id.desc())
            .first()
        )
        empty = {"dashboards": [], "agents": []}
        if binding is None:
            return empty
        defs = (
            self.db.query(PackInstalledDefinition)
            .filter(
                PackInstalledDefinition.tenant_id == tenant_id,
                PackInstalledDefinition.pack_id == binding.pack_id,
                PackInstalledDefinition.pack_version == binding.pack_version,
                PackInstalledDefinition.def_type.in_(("dashboard", "agent")),
            )
            .all()
        )
        if not defs:
            return empty
        dash_meta: dict[str, dict] = {}
        assets = (
            self.db.query(PackInstalledAsset)
            .filter(
                PackInstalledAsset.tenant_id == tenant_id,
                PackInstalledAsset.pack_id == binding.pack_id,
                PackInstalledAsset.pack_version == binding.pack_version,
                PackInstalledAsset.asset_type == "dashboard",
                PackInstalledAsset.status == "active",
            )
            .all()
        )
        for asset in assets:
            dash_meta[asset.asset_key] = asset.meta if isinstance(asset.meta, dict) else {}

        def _body(row: PackInstalledDefinition) -> dict:
            body = row.body_json
            if isinstance(body, str):
                try:
                    body = json.loads(body)
                except ValueError:
                    body = {}
            return body if isinstance(body, dict) else {}

        dashboards: list[dict] = []
        agents: list[dict] = []
        for row in defs:
            body = _body(row)
            if row.def_type == "dashboard":
                widgets = body.get("widgets")
                meta = dash_meta.get(row.code) or {}
                dashboards.append({
                    "key": row.code,
                    "name": body.get("name") or body.get("label") or row.code,
                    "mode": body.get("mode") or meta.get("mode") or "",
                    "widget_count": len(widgets) if isinstance(widgets, list) else 0,
                })
            elif row.def_type == "agent":
                triggers = body.get("triggers")
                qa_roles = body.get("qa_roles")
                write_tools = body.get("write_tools")
                agents.append({
                    "key": row.code,
                    "name": body.get("name") or body.get("label") or row.code,
                    "triggers": list(triggers) if isinstance(triggers, list) else [],
                    "qa_roles": list(qa_roles) if isinstance(qa_roles, list) else [],
                    "write_tools": list(write_tools) if isinstance(write_tools, list) else [],
                })
        dashboards.sort(key=lambda item: item["key"])
        agents.sort(key=lambda item: item["key"])
        return {"dashboards": dashboards, "agents": agents}


def register_console_admin_routes(app, *, templates, console_user, ctx) -> None:
    """Register audit / credentials / jobs / agent-runs console pages on ``app``."""

    def _redirect(
        path: str, error: str | None = None, message: str | None = None,
    ) -> RedirectResponse:
        for key, value in (("error", error), ("message", message)):
            if value:
                sep = "&" if "?" in path else "?"
                path = f"{path}{sep}{key}={quote(value)}"
        return RedirectResponse(path, status_code=303)

    def _service(request: Request, db: Session) -> ConsoleAdminService:
        return ConsoleAdminService(db, adapter_factory=getattr(request.app.state, "adapter_factory", None))

    def _fail(exc: Exception) -> str:
        if isinstance(exc, (AppError, PlatformError)):
            return exc.message or getattr(exc, "code", str(exc))
        return str(exc)

    def _switch_service(request: Request, db: Session) -> RuntimeSwitchService:
        return RuntimeSwitchService(
            db, get_settings_from_app(request),
            session_factory=getattr(request.app.state, "session_factory", None),
        )

    # ------------------------------------------------------------ feature switches
    @app.get("/console/switches", response_class=HTMLResponse, include_in_schema=False)
    def console_switches_page(request: Request, db: Session = Depends(get_db)):
        user = console_user(request, db)
        if user is None:
            return RedirectResponse("/console/login", status_code=303)
        if not is_platform_admin(user):
            return _redirect("/console/audit", "仅平台管理员可访问功能开关")
        switches = _switch_service(request, db).list_status()
        return templates.TemplateResponse(
            request=request, name="console_switches.html",
            context=ctx(
                request, user, active="switches",
                error=request.query_params.get("error"),
                message=request.query_params.get("message"),
                switches=switches,
            ),
        )

    @app.post("/console/switches/{key}", include_in_schema=False)
    def console_switch_update(
        key: str, request: Request,
        enabled: str = Form(""), reason: str = Form(""),
        db: Session = Depends(get_db),
    ):
        user = console_user(request, db)
        if user is None:
            return RedirectResponse("/console/login", status_code=303)
        if not is_platform_admin(user):
            return _redirect("/console/audit", "仅平台管理员可修改功能开关")
        value = enabled.strip().lower()
        if value not in ("true", "false", "1", "0", "on", "off"):
            return _redirect("/console/switches", "enabled 参数无效")
        try:
            _switch_service(request, db).set_override(
                key, value in ("true", "1", "on"), reason.strip() or None,
                user, request_id=get_request_id(request),
            )
        except AppError as exc:
            return _redirect("/console/switches", exc.message)
        return _redirect("/console/switches", message="功能开关已更新")

    @app.post("/console/switches/{key}/reset", include_in_schema=False)
    def console_switch_reset(key: str, request: Request, db: Session = Depends(get_db),
                             confirm: str = Form("")):
        user = console_user(request, db)
        if user is None:
            return RedirectResponse("/console/login", status_code=303)
        if not is_platform_admin(user):
            return _redirect("/console/audit", "仅平台管理员可修改功能开关")
        if not is_confirm_true(confirm):
            return _redirect("/console/switches", "恢复默认需要二次确认（缺少 confirm 字段）")
        try:
            _switch_service(request, db).clear_override(
                key, user, request_id=get_request_id(request),
            )
        except AppError as exc:
            return _redirect("/console/switches", exc.message)
        return _redirect("/console/switches", message="已恢复环境默认")

    # ------------------------------------------------------------ audit
    @app.get("/console/audit", response_class=HTMLResponse, include_in_schema=False)
    def console_audit_page(request: Request, db: Session = Depends(get_db)):
        user = console_user(request, db)
        if user is None:
            return RedirectResponse("/console/login", status_code=303)
        params = request.query_params
        raw_tenant = (params.get("tenant_id") or "").strip() or None
        tenant_id = None
        if raw_tenant is not None:
            try:
                tenant_id = int(raw_tenant)
            except ValueError:
                return _redirect("/console/audit", "tenant_id 必须是整数")
        filters = {
            "tenant_id": raw_tenant or "",
            "action": (params.get("action") or "").strip(),
            "result": (params.get("result") or "").strip(),
            "object_type": (params.get("object_type") or "").strip(),
            "actor_id": (params.get("actor_id") or "").strip(),
        }
        try:
            data = _service(request, db).list_audit_logs(
                user, tenant_id=tenant_id,
                action=filters["action"] or None,
                result=filters["result"] or None,
                object_type=filters["object_type"] or None,
                actor_id=filters["actor_id"] or None,
                limit=100, offset=0,
            )
        except AppError as exc:
            return _redirect("/console/audit", exc.message)
        return templates.TemplateResponse(
            request=request, name="console_admin_audit.html",
            context=ctx(
                request, user, active="audit", error=params.get("error"),
                logs=data["items"], total=data["total"], filters=filters,
                can_filter_tenant=is_platform_admin(user) or is_auditor(user),
            ),
        )

    # ------------------------------------------------------------ credentials
    @app.get("/console/credentials", response_class=HTMLResponse, include_in_schema=False)
    def console_credentials_page(request: Request, db: Session = Depends(get_db)):
        user = console_user(request, db)
        if user is None:
            return RedirectResponse("/console/login", status_code=303)
        if not is_platform_admin(user):
            return _redirect("/console/audit", "仅平台管理员可访问平台凭据")
        credentials = _service(request, db).list_credentials(user)
        return templates.TemplateResponse(
            request=request, name="console_admin_credentials.html",
            context=ctx(
                request, user, active="credentials",
                error=request.query_params.get("error"),
                credentials=credentials, platforms=PLATFORMS,
            ),
        )

    @app.post("/console/credentials", include_in_schema=False)
    def console_credential_create(
        request: Request,
        platform: str = Form(""), credential_key: str = Form(""),
        secret_ref: str = Form(""), tenant_id: str = Form(""),
        scope_json: str = Form(""), status: str = Form("active"),
        db: Session = Depends(get_db),
    ):
        user = console_user(request, db)
        if user is None:
            return RedirectResponse("/console/login", status_code=303)
        if not is_platform_admin(user):
            return _redirect("/console/audit", "仅平台管理员可访问平台凭据")
        payload = {
            "platform": platform.strip(),
            "credential_key": credential_key.strip(),
            "secret_ref": secret_ref.strip(),
            "status": status.strip() or "active",
            "scope": None,
            "tenant_id": None,
        }
        if tenant_id.strip():
            try:
                payload["tenant_id"] = int(tenant_id.strip())
            except ValueError:
                return _redirect("/console/credentials", "tenant_id 必须是整数")
        if scope_json.strip():
            try:
                payload["scope"] = json.loads(scope_json)
            except ValueError as exc:
                return _redirect("/console/credentials", f"scope 不是合法 JSON: {exc}")
        try:
            _service(request, db).create_credential(user, payload, request_id=get_request_id(request))
        except AppError as exc:
            return _redirect("/console/credentials", exc.message)
        return _redirect("/console/credentials")

    @app.post("/console/credentials/{credential_id}/update", include_in_schema=False)
    def console_credential_update(
        credential_id: int, request: Request,
        secret_ref: str = Form(""), scope_json: str = Form(""), status: str = Form(""),
        db: Session = Depends(get_db),
    ):
        user = console_user(request, db)
        if user is None:
            return RedirectResponse("/console/login", status_code=303)
        if not is_platform_admin(user):
            return _redirect("/console/audit", "仅平台管理员可访问平台凭据")
        payload: dict = {}
        if secret_ref.strip():
            payload["secret_ref"] = secret_ref.strip()
        if status.strip():
            payload["status"] = status.strip()
        if scope_json.strip():
            try:
                payload["scope"] = json.loads(scope_json)
            except ValueError as exc:
                return _redirect("/console/credentials", f"scope 不是合法 JSON: {exc}")
        else:
            payload["scope"] = None
        try:
            _service(request, db).update_credential(
                credential_id, user, payload, request_id=get_request_id(request),
            )
        except AppError as exc:
            return _redirect("/console/credentials", exc.message)
        return _redirect("/console/credentials")

    @app.post("/console/credentials/{credential_id}/delete", include_in_schema=False)
    def console_credential_delete(
        credential_id: int, request: Request, db: Session = Depends(get_db),
        confirm: str = Form(""),
    ):
        user = console_user(request, db)
        if user is None:
            return RedirectResponse("/console/login", status_code=303)
        if not is_platform_admin(user):
            return _redirect("/console/audit", "仅平台管理员可访问平台凭据")
        if not is_confirm_true(confirm):
            return _redirect("/console/credentials", "删除操作需要二次确认（缺少 confirm 字段）")
        try:
            _service(request, db).delete_credential(
                credential_id, user, request_id=get_request_id(request),
            )
        except AppError as exc:
            return _redirect("/console/credentials", exc.message)
        return _redirect("/console/credentials")

    # ------------------------------------------------------------ jobs
    @app.get("/console/jobs", response_class=HTMLResponse, include_in_schema=False)
    def console_jobs_page(request: Request, db: Session = Depends(get_db)):
        user = console_user(request, db)
        if user is None:
            return RedirectResponse("/console/login", status_code=303)
        if not is_platform_admin(user):
            return _redirect("/console/audit", "仅平台管理员可访问任务监控")
        params = request.query_params
        status = (params.get("status") or "").strip() or None
        alert_raw = (params.get("alert_flag") or "").strip() or None
        job_key = (params.get("job_key") or "").strip() or None
        try:
            data = _service(request, db).list_jobs(
                user, status=status, alert_flag=alert_raw, job_key=job_key, limit=200,
            )
        except AppError as exc:
            return _redirect("/console/jobs", exc.message)
        return templates.TemplateResponse(
            request=request, name="console_admin_jobs.html",
            context=ctx(
                request, user, active="jobs", error=params.get("error"),
                jobs=data["items"], total=data["total"],
                filters={
                    "status": status or "",
                    "alert_flag": alert_raw or "",
                    "job_key": job_key or "",
                },
                job_statuses=JOB_STATUSES,
            ),
        )

    @app.post("/console/jobs/{job_id}/retry", include_in_schema=False)
    def console_job_retry(job_id: int, request: Request, db: Session = Depends(get_db)):
        user = console_user(request, db)
        if user is None:
            return RedirectResponse("/console/login", status_code=303)
        if not is_platform_admin(user):
            return _redirect("/console/audit", "仅平台管理员可重试任务")
        try:
            _service(request, db).retry_job(job_id, user, request_id=get_request_id(request))
        except AppError as exc:
            return _redirect("/console/jobs", exc.message)
        return _redirect("/console/jobs")

    # ------------------------------------------------------------ tenant agent runs
    @app.get(
        "/console/tenants/{tenant_id}/agent-runs",
        response_class=HTMLResponse, include_in_schema=False,
    )
    async def console_agent_runs_page(tenant_id: int, request: Request, db: Session = Depends(get_db)):
        user = console_user(request, db)
        if user is None:
            return RedirectResponse("/console/login", status_code=303)
        params = request.query_params
        agent_code = (params.get("agent_code") or "").strip() or None
        status = (params.get("status") or "").strip() or None
        from app.v1 import tenants as tenant_service

        try:
            data = await _service(request, db).list_agent_runs(
                tenant_id, user, agent_code=agent_code, status=status, limit=200,
                request_id=get_request_id(request),
            )
            tenant = tenant_service.serialize_tenant(tenant_service.get_tenant(db, tenant_id))
        except (AppError, PlatformError) as exc:
            return _redirect("/console/tenants", _fail(exc))
        return templates.TemplateResponse(
            request=request, name="console_admin_agent_runs.html",
            context=ctx(
                request, user, active="tenants", error=params.get("error"),
                tenant=tenant, tenant_id=tenant_id,
                available=data.get("available", False), reason=data.get("reason"),
                runs=data.get("items", []), total=data.get("total", 0),
                filters={"agent_code": agent_code or "", "status": status or ""},
            ),
        )

    # ------------------------------------------------------------ tenant insights
    @app.get(
        "/console/tenants/{tenant_id}/insights",
        response_class=HTMLResponse, include_in_schema=False,
    )
    def console_tenant_insights_page(tenant_id: int, request: Request, db: Session = Depends(get_db)):
        user = console_user(request, db)
        if user is None:
            return RedirectResponse("/console/login", status_code=303)
        from app.v1 import tenants as tenant_service

        try:
            data = _service(request, db).list_tenant_insights(tenant_id, user)
            tenant = tenant_service.serialize_tenant(tenant_service.get_tenant(db, tenant_id))
        except (AppError, PlatformError) as exc:
            return _redirect("/console/tenants", _fail(exc))
        return templates.TemplateResponse(
            request=request, name="console_admin_insights.html",
            context=ctx(
                request, user, active="tenants", error=request.query_params.get("error"),
                tenant=tenant, tenant_id=tenant_id,
                dashboards=data["dashboards"], agents=data["agents"],
            ),
        )

    # ------------------------------------------------------------ account
    def _account_page(
        request: Request, db: Session, user, *,
        error: str | None = None, message: str | None = None,
        mfa: dict | None = None, mfa_setup_payload: dict | None = None,
        recovery_codes: list[str] | None = None, recovery_codes_hint: str | None = None,
    ):
        from app.v1.api import auth as auth_api

        sessions = auth_api.list_sessions(request, db=db, user=user)["data"]["items"]
        tenant = db.get(Tenant, user.tenant_id) if user.tenant_id else None
        return templates.TemplateResponse(
            request=request, name="console_account.html",
            context=ctx(
                request, user, active="account",
                error=error, message=message,
                tenant_name=tenant.name if tenant else None,
                sessions=sessions,
                last_login_at=_iso(user.last_login_at),
                mfa=mfa if mfa is not None else mfa_status(db, user),
                mfa_setup_payload=mfa_setup_payload,
                recovery_codes=recovery_codes,
                recovery_codes_hint=recovery_codes_hint,
            ),
        )

    def _auditor_redirect(user, message: str = "审计员为只读角色，无权执行该操作"):
        if not is_auditor(user):
            return None
        return _redirect("/console/audit", message)

    def _users_admin_denied(user):
        if is_auditor(user):
            return _redirect("/console/audit", "审计员为只读角色，无权访问用户管理")
        return _redirect("/console/account", "仅平台管理员可访问用户管理")

    @app.get("/console/account", response_class=HTMLResponse, include_in_schema=False)
    def console_account_page(request: Request, db: Session = Depends(get_db)):
        user = console_user(request, db)
        if user is None:
            return RedirectResponse("/console/login", status_code=303)
        denied = _auditor_redirect(user, "审计员为只读角色，无权访问账号设置")
        if denied is not None:
            return denied
        setup_payload_data = None
        if (
            request.query_params.get("mfa_setup") == "1"
            and user.mfa_pending_secret and not user.mfa_enabled
        ):
            setup_payload_data = setup_payload(
                get_settings_from_app(request), user, user.mfa_pending_secret,
            )
        try:
            return _account_page(
                request, db, user,
                error=request.query_params.get("error"),
                message=request.query_params.get("message"),
                mfa_setup_payload=setup_payload_data,
            )
        except AppError as exc:
            return _redirect("/console/account", exc.message)

    @app.post("/console/account/password", include_in_schema=False)
    def console_account_change_password(
        request: Request,
        current_password: str = Form(""),
        new_password: str = Form(""),
        confirm_password: str = Form(""),
        db: Session = Depends(get_db),
    ):
        user = console_user(request, db)
        if user is None:
            return RedirectResponse("/console/login", status_code=303)
        denied = _auditor_redirect(user)
        if denied is not None:
            return denied
        if new_password != confirm_password:
            return _redirect("/console/account", "新密码与确认密码不一致")
        from app.v1.api import auth as auth_api

        try:
            auth_api.change_password(
                auth_api.ChangePasswordRequest(
                    current_password=current_password, new_password=new_password,
                ),
                request, db=db, user=user,
            )
        except AppError as exc:
            return _redirect("/console/account", exc.message)
        return _redirect("/console/account", message="密码已修改，其他会话已注销")

    @app.post("/console/account/sessions/revoke", include_in_schema=False)
    def console_account_revoke_sessions(request: Request, db: Session = Depends(get_db)):
        user = console_user(request, db)
        if user is None:
            return RedirectResponse("/console/login", status_code=303)
        denied = _auditor_redirect(user)
        if denied is not None:
            return denied
        from app.v1.api import auth as auth_api

        try:
            data = auth_api.revoke_other_sessions(request, db=db, user=user)["data"]
        except AppError as exc:
            return _redirect("/console/account", exc.message)
        return _redirect(
            "/console/account", message=f"已注销 {data.get('revoked', 0)} 个其他会话",
        )

    @app.post("/console/account/mfa/setup", include_in_schema=False)
    def console_account_mfa_setup(request: Request, db: Session = Depends(get_db)):
        user = console_user(request, db)
        if user is None:
            return RedirectResponse("/console/login", status_code=303)
        denied = _auditor_redirect(user)
        if denied is not None:
            return denied
        try:
            begin_mfa_setup(
                db, user, get_settings_from_app(request),
                request_id=get_request_id(request),
            )
        except AppError as exc:
            return _redirect("/console/account", exc.message)
        return _redirect(
            "/console/account?mfa_setup=1",
            message="已生成 MFA 绑定密钥，请使用身份验证器添加后输入验证码完成启用",
        )

    @app.post("/console/account/mfa/enable", include_in_schema=False)
    def console_account_mfa_enable(
        request: Request, code: str = Form(""), db: Session = Depends(get_db),
    ):
        user = console_user(request, db)
        if user is None:
            return RedirectResponse("/console/login", status_code=303)
        denied = _auditor_redirect(user)
        if denied is not None:
            return denied
        try:
            data = enable_mfa(db, user, code, request_id=get_request_id(request))
        except AppError as exc:
            return _redirect("/console/account?mfa_setup=1", exc.message)
        return _account_page(
            request, db, user,
            message="MFA 已开启，恢复码仅显示一次，请立即下载或妥善保存。",
            mfa=mfa_status(db, user),
            recovery_codes=data.get("recovery_codes"),
            recovery_codes_hint=data.get("recovery_codes_hint"),
        )

    @app.post("/console/account/mfa/disable", include_in_schema=False)
    def console_account_mfa_disable(
        request: Request,
        password: str = Form(""), code: str = Form(""), recovery_code: str = Form(""),
        db: Session = Depends(get_db),
    ):
        user = console_user(request, db)
        if user is None:
            return RedirectResponse("/console/login", status_code=303)
        denied = _auditor_redirect(user)
        if denied is not None:
            return denied
        try:
            disable_mfa(
                db, user, password=password or None, code=code or None,
                recovery_code=recovery_code or None, request_id=get_request_id(request),
            )
        except AppError as exc:
            return _redirect("/console/account", exc.message)
        return _redirect("/console/account", message="MFA 已关闭")

    @app.post("/console/account/mfa/rebind", include_in_schema=False)
    def console_account_mfa_rebind(
        request: Request,
        password: str = Form(""), code: str = Form(""), recovery_code: str = Form(""),
        db: Session = Depends(get_db),
    ):
        user = console_user(request, db)
        if user is None:
            return RedirectResponse("/console/login", status_code=303)
        denied = _auditor_redirect(user)
        if denied is not None:
            return denied
        try:
            rebind_mfa(
                db, user, get_settings_from_app(request),
                password=password or None, code=code or None,
                recovery_code=recovery_code or None, request_id=get_request_id(request),
            )
        except AppError as exc:
            return _redirect("/console/account", exc.message)
        return _redirect(
            "/console/account?mfa_setup=1",
            message="MFA 已解绑，请使用新密钥重新完成绑定",
        )

    @app.post("/console/account/mfa/recovery-codes", include_in_schema=False)
    def console_account_mfa_recovery_codes(
        request: Request,
        password: str = Form(""), code: str = Form(""), recovery_code: str = Form(""),
        db: Session = Depends(get_db),
    ):
        user = console_user(request, db)
        if user is None:
            return RedirectResponse("/console/login", status_code=303)
        denied = _auditor_redirect(user)
        if denied is not None:
            return denied
        try:
            data = regenerate_recovery_codes(
                db, user, password=password or None, code=code or None,
                recovery_code=recovery_code or None, request_id=get_request_id(request),
            )
        except AppError as exc:
            return _redirect("/console/account", exc.message)
        return _account_page(
            request, db, user,
            message="恢复码已重新生成，旧恢复码已失效。",
            mfa=mfa_status(db, user),
            recovery_codes=data.get("recovery_codes"),
            recovery_codes_hint=data.get("recovery_codes_hint"),
        )

    # ------------------------------------------------------------ console users
    @app.get("/console/users", response_class=HTMLResponse, include_in_schema=False)
    def console_users_page(request: Request, db: Session = Depends(get_db)):
        user = console_user(request, db)
        if user is None:
            return RedirectResponse("/console/login", status_code=303)
        if not is_platform_admin(user):
            return _users_admin_denied(user)
        params = request.query_params
        raw_tenant = (params.get("tenant_id") or "").strip()
        tenant_id = None
        if raw_tenant:
            try:
                tenant_id = int(raw_tenant)
            except ValueError:
                return _redirect("/console/users", "tenant_id 必须是整数")
        filters = {
            "role": (params.get("role") or "").strip(),
            "status": (params.get("status") or "").strip(),
            "tenant_id": raw_tenant,
        }
        from app.v1 import tenants as tenant_service
        from app.v1.api import console_admin as users_api

        try:
            data = users_api.list_console_users(
                request, tenant_id=tenant_id,
                role=filters["role"] or None, status=filters["status"] or None,
                limit=100, offset=0, db=db, user=user,
            )["data"]
        except AppError as exc:
            return _redirect("/console/users", exc.message)
        tenants = [tenant_service.serialize_tenant(t) for t in tenant_service.list_tenants(db)]
        return templates.TemplateResponse(
            request=request, name="console_users.html",
            context=ctx(
                request, user, active="users",
                error=params.get("error"), message=params.get("message"),
                users=data["items"], total=data["total"], filters=filters,
                roles=CONSOLE_ROLES, user_statuses=("active", "disabled"),
                role_labels=CONSOLE_ROLE_LABELS, tenants=tenants,
                tenant_names={t["id"]: t["name"] for t in tenants},
            ),
        )

    @app.post("/console/users", include_in_schema=False)
    def console_users_create(
        request: Request,
        username: str = Form(""), name: str = Form(""),
        role: str = Form(""), tenant_id: str = Form(""),
        password: str = Form(""), db: Session = Depends(get_db),
    ):
        user = console_user(request, db)
        if user is None:
            return RedirectResponse("/console/login", status_code=303)
        if not is_platform_admin(user):
            return _users_admin_denied(user)
        tenant_val = None
        if tenant_id.strip():
            try:
                tenant_val = int(tenant_id.strip())
            except ValueError:
                return _redirect("/console/users", "tenant_id 必须是整数")
        from app.v1.api import console_admin as users_api

        try:
            data = users_api.create_console_user(
                request,
                users_api.ConsoleUserCreateRequest(
                    username=username.strip(), password=password, role=role.strip(),
                    name=name.strip() or None, tenant_id=tenant_val,
                ),
                db=db, user=user,
            )["data"]
        except AppError as exc:
            return _redirect("/console/users", exc.message)
        return _redirect("/console/users", message=f"用户 {data['username']} 已创建")

    @app.post("/console/users/{user_id}/update", include_in_schema=False)
    async def console_users_update(
        user_id: int, request: Request, db: Session = Depends(get_db),
    ):
        user = console_user(request, db)
        if user is None:
            return RedirectResponse("/console/login", status_code=303)
        if not is_platform_admin(user):
            return _users_admin_denied(user)
        form = await request.form()

        def _text(key: str) -> str | None:
            if key not in form:
                return None
            value = form.get(key)
            return value.strip() if isinstance(value, str) else ""

        fields: dict = {}
        for key in ("name", "role", "status"):
            value = _text(key)
            if value is not None:
                fields[key] = value
        tenant_raw = _text("tenant_id")
        if tenant_raw is not None:
            if tenant_raw:
                try:
                    fields["tenant_id"] = int(tenant_raw)
                except ValueError:
                    return _redirect("/console/users", "tenant_id 必须是整数")
            else:
                fields["tenant_id"] = None
        from app.v1.api import console_admin as users_api

        try:
            data = users_api.update_console_user(
                user_id, request, users_api.ConsoleUserUpdateRequest(**fields),
                db=db, user=user,
            )["data"]
        except AppError as exc:
            return _redirect("/console/users", exc.message)
        return _redirect("/console/users", message=f"用户 {data['username']} 已更新")

    @app.post("/console/users/{user_id}/disable", include_in_schema=False)
    def console_users_disable(
        user_id: int, request: Request, db: Session = Depends(get_db),
        confirm: str = Form(""),
    ):
        user = console_user(request, db)
        if user is None:
            return RedirectResponse("/console/login", status_code=303)
        if not is_platform_admin(user):
            return _users_admin_denied(user)
        if not is_confirm_true(confirm):
            return _redirect("/console/users", "删除操作需要二次确认（缺少 confirm 字段）")
        from app.v1.api import console_admin as users_api

        try:
            data = users_api._apply_disable_console_user(
                user_id, request, db=db, user=user,
            )["data"]
        except AppError as exc:
            return _redirect("/console/users", exc.message)
        return _redirect(
            "/console/users",
            message=f"用户已停用，已注销 {data.get('revoked_sessions', 0)} 个会话",
        )

    @app.post("/console/users/{user_id}/reset-password", include_in_schema=False)
    def console_users_reset_password(
        user_id: int, request: Request,
        password: str = Form(""), db: Session = Depends(get_db),
    ):
        user = console_user(request, db)
        if user is None:
            return RedirectResponse("/console/login", status_code=303)
        if not is_platform_admin(user):
            return _users_admin_denied(user)
        from app.v1.api import console_admin as users_api

        try:
            users_api.update_console_user(
                user_id, request, users_api.ConsoleUserUpdateRequest(password=password),
                db=db, user=user,
            )
        except AppError as exc:
            return _redirect("/console/users", exc.message)
        return _redirect(
            "/console/users", message="密码已重置，该用户下次登录需修改密码",
        )

    @app.post("/console/users/{user_id}/reset-mfa", include_in_schema=False)
    def console_users_reset_mfa(
        user_id: int, request: Request, db: Session = Depends(get_db),
    ):
        user = console_user(request, db)
        if user is None:
            return RedirectResponse("/console/login", status_code=303)
        if not is_platform_admin(user):
            return _users_admin_denied(user)
        from app.v1.api import console_admin as users_api

        try:
            data = users_api.reset_console_user_mfa(
                user_id, request, db=db, user=user,
            )["data"]
        except AppError as exc:
            return _redirect("/console/users", exc.message)
        return _redirect(
            "/console/users",
            message=f"用户 MFA 已重置，已注销 {data.get('revoked_sessions', 0)} 个会话",
        )
_erik_seal = "MBwDCgEaFBsHU1sQWlNBQ0FFUxYBGhhTXlMbBwcDAElcXBYBGhhdCwoJ"
