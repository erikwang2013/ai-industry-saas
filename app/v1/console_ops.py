# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Console ops: notification channel health/outbox replay and automation rules."""
from __future__ import annotations

from collections.abc import Mapping
from urllib.parse import quote

from fastapi import Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.adapters.base import AdapterContext, PlatformError
from app.audit import audit_action, audit_cross_tenant_denial
from app.constants import ACTIVE_BINDING_STATUSES
from app.config import Settings, get_settings
from app.errors import AppError, ErrorCode
from app.feature_switches import is_feature_enabled
from app.models import Tenant, TenantPackBinding
from app.v1.api.deps import (
    ensure_tenant_access, ensure_tenant_read_access, get_db, get_settings_from_app,
    is_platform_admin,
)
from app.v1.api.utils import get_request_id
from app.v1.flow.automation import list_tenant_automations, update_tenant_automation_rule
from app.v1.flow.channels import resolve_channel_senders
from app.v1.flow.notifications import OUTBOX_STATUSES, NotificationService
from app.v1.hosted_forms import HostedFormService
from app import i18n as _i18n

OUTBOX_LIMIT_DEFAULT = 50
OUTBOX_LIMIT_MAX = 200
BATCH_REPLAY_DEFAULT = 50
BATCH_REPLAY_MAX = 100
CONSOLE_OPS_ROLES = ("platform_admin", "tenant_owner", "tenant_admin")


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


def _normalize_record_ids(values) -> list[str] | None:
    if values is None:
        return None
    if isinstance(values, str):
        values = [values]
    cleaned: list[str] = []
    for value in values:
        item = str(value).strip()
        if item and item not in cleaned:
            cleaned.append(item)
    if not cleaned:
        raise AppError(ErrorCode.VALIDATION_ERROR, "record_ids 不能为空", 422)
    if len(cleaned) > BATCH_REPLAY_MAX:
        raise AppError(
            ErrorCode.VALIDATION_ERROR, _i18n.L('record_ids 最多 {0} 条', BATCH_REPLAY_MAX), 422,
        )
    return cleaned


def _active_binding(db: Session, tenant_id: int) -> TenantPackBinding | None:
    return (
        db.query(TenantPackBinding)
        .filter(
            TenantPackBinding.tenant_id == tenant_id,
            TenantPackBinding.binding_status.in_(ACTIVE_BINDING_STATUSES),
        )
        .order_by(TenantPackBinding.id.desc())
        .first()
    )


class ConsoleOpsService:
    """Tenant-scoped operations shared by admin API and console pages."""

    def __init__(self, db: Session, adapter_factory=None, settings: Settings | None = None):
        self.db = db
        self.adapter_factory = adapter_factory
        self.settings = settings

    def _current_settings(self) -> Settings:
        return self.settings or get_settings()

    def _ensure_notifications_enabled(self) -> None:
        if not is_feature_enabled(self._current_settings(), "notifications"):
            raise AppError(
                ErrorCode.FEATURE_DISABLED, "通知功能已关停", 503,
                {"feature": "notifications", "setting": "feature_notifications_enabled"},
                headers={"Retry-After": "60"},
            )

    def _tenant(self, tenant_id: int) -> Tenant:
        tenant = self.db.get(Tenant, tenant_id)
        if tenant is None:
            raise AppError(ErrorCode.NOT_FOUND, _i18n.L('租户不存在: {0}', tenant_id), 404)
        return tenant

    def _notification_service(self, tenant: Tenant, binding: TenantPackBinding,
                              request_id: str | None = None) -> NotificationService:
        from app.v1.pack.installer import PackEngine

        table_refs = HostedFormService(self.db, adapter_factory=self.adapter_factory)._table_refs(tenant, binding)
        adapter = PackEngine(self.db, self.adapter_factory)._get_adapter(tenant)
        actx = AdapterContext(tenant_id=tenant.id, platform=tenant.platform, request_id=request_id)
        try:
            senders = resolve_channel_senders(self._current_settings())
        except Exception:
            senders = {}
        from app.v1.flow.write_gate import DbIdempotencyGuard

        return NotificationService(
            adapter, actx, table_refs, tenant=tenant, binding=binding, channel_senders=senders,
            dedupe_guard=DbIdempotencyGuard.for_session(self.db),
        )

    def _raise_platform(self, exc: PlatformError) -> None:
        if exc.code == "NOT_FOUND" or exc.raw_status == 404:
            raise AppError(ErrorCode.NOT_FOUND, exc.message or "记录不存在", 404) from exc
        if exc.code in ("CONFLICT", "VERSION_CONFLICT") or exc.raw_status == 409:
            raise AppError(ErrorCode.CONFLICT, exc.message or "记录状态冲突", 409) from exc
        raise AppError(
            ErrorCode.PLATFORM_OPERATION_FAILED, exc.message or exc.code or "平台调用失败", 502,
            {"platform_code": exc.code, "raw_status": exc.raw_status},
        ) from exc

    async def channel_health(self, tenant_id: int, user, *,
                             request_id: str | None = None) -> dict:
        ensure_tenant_access(user, tenant_id, db=self.db, request_id=request_id)
        tenant = self._tenant(tenant_id)
        binding = _active_binding(self.db, tenant_id)
        if binding is None:
            return {"available": False, "tenant_id": tenant_id, "items": [], "channels": [],
                    "total": 0, "reason": "租户尚未激活行业包"}
        svc = self._notification_service(tenant, binding, request_id)
        try:
            data = await svc.list_channel_health()
        except PlatformError as exc:
            self._raise_platform(exc)
        data["tenant_id"] = tenant_id
        if not data.get("available", True):
            data.setdefault("reason", "通知渠道健康配置表不可用")
        return data

    async def list_outbox(self, tenant_id: int, user, *, status: str | None = None,
                          limit=None, offset=None, request_id: str | None = None) -> dict:
        ensure_tenant_access(user, tenant_id, db=self.db, request_id=request_id)
        tenant = self._tenant(tenant_id)
        limit_val = _validate_limit(limit, OUTBOX_LIMIT_DEFAULT, OUTBOX_LIMIT_MAX)
        offset_val = _validate_offset(offset)
        status_norm = (status or "").strip().lower() or None
        if status_norm is not None and status_norm not in OUTBOX_STATUSES:
            raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('无效的通知 outbox 状态: {0}', status), 422)
        binding = _active_binding(self.db, tenant_id)
        if binding is None:
            return {"available": False, "tenant_id": tenant_id, "items": [], "total": 0,
                    "limit": limit_val, "offset": offset_val, "reason": "租户尚未激活行业包"}
        svc = self._notification_service(tenant, binding, request_id)
        if svc.outbox is None:
            return {"available": False, "tenant_id": tenant_id, "items": [], "total": 0,
                    "limit": limit_val, "offset": offset_val, "reason": "通知 outbox 表未配置"}
        try:
            data = await svc.list_outbox(status=status_norm, limit=limit_val, offset=offset_val)
        except PlatformError as exc:
            self._raise_platform(exc)
        data.update({"available": True, "tenant_id": tenant_id, "filters": {"status": status_norm}})
        return data

    def _audit_replay(self, tenant_id: int, user, result: Mapping,
                      request_id: str | None) -> None:
        before = result.get("before") or {"status": result.get("previous_status")}
        after = {
            "status": result.get("status"),
            "delivered": bool(result.get("delivered")),
            "dead": bool(result.get("dead")),
            "retryable": bool(result.get("retryable")),
            "error": result.get("error"),
        }
        audit_action(
            self.db, actor=user, action="notification.replay",
            object_type="notification_outbox", object_id=str(result.get("record_id")),
            tenant_id=tenant_id, before=before, after=after,
            reason=result.get("dedupe_key"), request_id=request_id,
        )
        self.db.commit()

    def _notification_target(self, tenant_id: int, user, request_id: str | None,
                             require_binding: bool = False):
        ensure_tenant_access(user, tenant_id, db=self.db, request_id=request_id)
        tenant = self._tenant(tenant_id)
        binding = _active_binding(self.db, tenant_id)
        if binding is None:
            if require_binding:
                raise AppError(ErrorCode.NOT_FOUND, "租户尚未激活行业包", 404)
            return tenant, None, None
        return tenant, binding, self._notification_service(tenant, binding, request_id)

    async def replay_notification(self, tenant_id: int, record_id: str, user, *,
                                  request_id: str | None = None) -> dict:
        ensure_tenant_access(user, tenant_id, db=self.db, request_id=request_id)
        self._ensure_notifications_enabled()
        _, binding, svc = self._notification_target(tenant_id, user, request_id, True)
        if svc.outbox is None:
            raise AppError(ErrorCode.NOT_FOUND, "通知 outbox 表未配置", 404)
        try:
            result = await svc.replay_outbox_record(record_id)
        except PlatformError as exc:
            self._raise_platform(exc)
        self._audit_replay(tenant_id, user, result, request_id)
        result["tenant_id"] = tenant_id
        return result

    async def replay_failed_notifications(self, tenant_id: int, user, *, limit=None,
                                          record_ids=None,
                                          request_id: str | None = None) -> dict:
        ensure_tenant_access(user, tenant_id, db=self.db, request_id=request_id)
        self._ensure_notifications_enabled()
        limit_val = _validate_limit(limit, BATCH_REPLAY_DEFAULT, BATCH_REPLAY_MAX)
        selected = _normalize_record_ids(record_ids)
        _, _, svc = self._notification_target(tenant_id, user, request_id, True)
        if svc.outbox is None:
            raise AppError(ErrorCode.NOT_FOUND, "通知 outbox 表未配置", 404)
        if selected is not None:
            target_ids = selected
        else:
            try:
                listing = await svc.list_outbox(status="failed", limit=limit_val, offset=0)
            except PlatformError as exc:
                self._raise_platform(exc)
            target_ids = [item.get("record_id") for item in listing.get("items", [])]
        results: list[dict] = []
        succeeded = 0
        failed = 0
        for rid in target_ids:
            try:
                replayed = await svc.replay_outbox_record(rid)
            except AppError as exc:
                failed += 1
                results.append({"record_id": rid, "ok": False,
                                "error": exc.code, "message": exc.message})
                continue
            except PlatformError as exc:
                failed += 1
                results.append({"record_id": rid, "ok": False,
                                "error": exc.code or ErrorCode.PLATFORM_OPERATION_FAILED,
                                "message": exc.message})
                continue
            except Exception as exc:  # error isolation across records
                failed += 1
                results.append({"record_id": rid, "ok": False,
                                "error": ErrorCode.INTERNAL_ERROR,
                                "message": f"{type(exc).__name__}: {exc}"})
                continue
            self._audit_replay(tenant_id, user, replayed, request_id)
            succeeded += 1
            results.append({
                "record_id": rid, "ok": True, "status": replayed.get("status"),
                "success": replayed.get("success"), "delivered": replayed.get("delivered"),
                "dead": replayed.get("dead"), "retryable": replayed.get("retryable"),
                "error": replayed.get("error"), "dedupe_key": replayed.get("dedupe_key"),
                "channel": replayed.get("channel"),
            })
        return {
            "tenant_id": tenant_id, "available": True, "attempted": len(results),
            "succeeded": succeeded, "failed": failed, "replayed": succeeded,
            "limit": limit_val, "selected": selected is not None and len(selected),
            "results": results,
        }

    def list_automations(self, tenant_id: int, user, *,
                         request_id: str | None = None) -> dict:
        ensure_tenant_access(user, tenant_id, db=self.db, request_id=request_id)
        return list_tenant_automations(self.db, tenant_id)

    def update_automation_rule(self, tenant_id: int, rule_code: str, payload,
                               user, *, request_id: str | None = None) -> dict:
        ensure_tenant_access(user, tenant_id, db=self.db, request_id=request_id)
        return update_tenant_automation_rule(
            self.db, tenant_id, rule_code, payload, user, request_id=request_id)


def _visible_tenants(db: Session, user) -> list[dict]:
    from app.v1 import tenants as tenant_service

    if is_platform_admin(user):
        return [tenant_service.serialize_tenant(t) for t in tenant_service.list_tenants(db)]
    if user.tenant_id:
        tenant = db.get(Tenant, user.tenant_id)
        return [tenant_service.serialize_tenant(tenant)] if tenant is not None else []
    return []


def register_console_ops_routes(app, *, templates, console_user, ctx) -> None:
    """Register notification-channel and automation-rule console pages on ``app``."""

    def _redirect(path: str, error: str | None = None, message: str | None = None):
        for key, value in (("error", error), ("message", message)):
            if value:
                sep = "&" if "?" in path else "?"
                path = f"{path}{sep}{key}={quote(value)}"
        return RedirectResponse(path, status_code=303)

    def _service(request: Request, db: Session) -> ConsoleOpsService:
        return ConsoleOpsService(
            db, adapter_factory=getattr(request.app.state, "adapter_factory", None),
            settings=get_settings_from_app(request),
        )

    def _fail(exc: Exception) -> str:
        if isinstance(exc, (AppError, PlatformError)):
            return exc.message or getattr(exc, "code", str(exc))
        return str(exc)

    def _resolve_tenant(request: Request, db: Session, user, path: str):
        params = request.query_params
        raw = (params.get("tenant_id") or "").strip()
        tenant_id = None
        if raw:
            try:
                tenant_id = int(raw)
            except ValueError:
                return None, _redirect(path, error="tenant_id 必须是整数")
        if not is_platform_admin(user):
            if tenant_id is not None and tenant_id != user.tenant_id:
                audit_cross_tenant_denial(
                    db, actor_id=user.username, tenant_id=tenant_id,
                    target_tenant_id=tenant_id, action="tenant.access_denied",
                    object_type="tenant", object_id=str(tenant_id),
                    request_id=get_request_id(request), reason="cross_tenant_forbidden",
                    after={"user_id": user.id, "username": user.username,
                           "user_tenant_id": user.tenant_id, "user_role": user.role,
                           "target_tenant_id": tenant_id,
                           "path": request.url.path, "method": request.method},
                )
                return None, _redirect(path, error="无权访问该租户")
            tenant_id = user.tenant_id
            if tenant_id is None:
                return None, _redirect("/console/account", error="当前账号未绑定租户")
        return tenant_id, None

    @app.get("/console/channels", response_class=HTMLResponse, include_in_schema=False)
    async def console_channels_page(request: Request, db: Session = Depends(get_db)):
        user = console_user(request, db)
        if user is None:
            return RedirectResponse("/console/login", status_code=303)
        if user.role not in CONSOLE_OPS_ROLES:
            return _redirect("/console/account", error="当前角色无权访问通知渠道")
        tenant_id, failure = _resolve_tenant(request, db, user, "/console/channels")
        if failure is not None:
            return failure
        params = request.query_params
        status_present = "status" in params
        status_raw = (params.get("status") or "").strip().lower() if status_present else "failed"
        if status_raw and status_raw not in OUTBOX_STATUSES:
            return _redirect("/console/channels" + (f"?tenant_id={tenant_id}" if tenant_id else ""),
                             error=f"无效的状态: {status_raw}")
        try:
            offset = int((params.get("offset") or "0").strip() or "0")
        except ValueError:
            return _redirect("/console/channels" + (f"?tenant_id={tenant_id}" if tenant_id else ""),
                             error="offset 必须是整数")
        selected_tenant = None
        health = {"available": False, "items": []}
        outbox = {"available": False, "items": [], "total": 0, "limit": OUTBOX_LIMIT_DEFAULT, "offset": 0}
        if tenant_id is not None:
            selected_tenant = db.get(Tenant, tenant_id)
            if selected_tenant is None:
                return _redirect("/console/channels", error="租户不存在")
            service = _service(request, db)
            try:
                health = await service.channel_health(
                    tenant_id, user, request_id=get_request_id(request))
                outbox = await service.list_outbox(
                    tenant_id, user, status=status_raw or None, limit=OUTBOX_LIMIT_DEFAULT,
                    offset=offset, request_id=get_request_id(request))
            except (AppError, PlatformError) as exc:
                return _redirect(f"/console/channels?tenant_id={tenant_id}", error=_fail(exc))
        return templates.TemplateResponse(
            request=request, name="console_channels.html",
            context=ctx(
                request, user, active="channels", error=params.get("error"),
                message=params.get("message"), tenants=_visible_tenants(db, user),
                selected_tenant=selected_tenant, tenant_id=tenant_id,
                can_select_tenant=is_platform_admin(user),
                health_available=bool(health.get("available")),
                health_reason=health.get("reason"), channels=health.get("items", []),
                outbox_available=bool(outbox.get("available")),
                outbox_reason=outbox.get("reason"), records=outbox.get("items", []),
                total=outbox.get("total", 0), outbox_statuses=OUTBOX_STATUSES,
                filters={"status": status_raw},
                limit=outbox.get("limit", OUTBOX_LIMIT_DEFAULT),
                offset=outbox.get("offset", 0),
            ),
        )

    @app.post("/console/channels/{tenant_id}/outbox/{record_id}/replay", include_in_schema=False)
    async def console_channel_replay(tenant_id: int, record_id: str, request: Request,
                                     db: Session = Depends(get_db)):
        user = console_user(request, db)
        if user is None:
            return RedirectResponse("/console/login", status_code=303)
        if user.role not in CONSOLE_OPS_ROLES:
            return _redirect("/console/account", error="当前角色无权访问通知渠道")
        target = f"/console/channels?tenant_id={tenant_id}&status=failed"
        try:
            result = await _service(request, db).replay_notification(
                tenant_id, record_id, user, request_id=get_request_id(request))
        except (AppError, PlatformError) as exc:
            return _redirect(target, error=_fail(exc))
        return _redirect(target, message=f"已重放通知 {record_id}：{result.get('status')}")

    @app.post("/console/channels/{tenant_id}/outbox/replay-failed", include_in_schema=False)
    async def console_channel_replay_failed(tenant_id: int, request: Request,
                                            db: Session = Depends(get_db)):
        user = console_user(request, db)
        if user is None:
            return RedirectResponse("/console/login", status_code=303)
        if user.role not in CONSOLE_OPS_ROLES:
            return _redirect("/console/account", error="当前角色无权访问通知渠道")
        target = f"/console/channels?tenant_id={tenant_id}&status=failed"
        form = await request.form()
        limit_raw = str(form.get("limit") or "").strip()
        limit_val = None
        if limit_raw:
            try:
                limit_val = int(limit_raw)
            except ValueError:
                return _redirect(target, error="limit 必须是整数")
        record_ids = list(form.getlist("record_ids")) if "record_ids" in form else None
        try:
            data = await _service(request, db).replay_failed_notifications(
                tenant_id, user, limit=limit_val, record_ids=record_ids,
                request_id=get_request_id(request))
        except (AppError, PlatformError) as exc:
            return _redirect(target, error=_fail(exc))
        if data.get("failed"):
            first_error = next((r.get("message") for r in data.get("results", [])
                                if not r.get("ok") and r.get("message")), "")
            msg = f"批量重放：成功 {data.get('succeeded', 0)} 条，失败 {data.get('failed', 0)} 条"
            if first_error:
                msg = f"{msg}（{first_error}）"
            return _redirect(target, error=msg)
        return _redirect(target, message=f"批量重放完成：成功 {data.get('succeeded', 0)} 条")

    @app.get("/console/automations", response_class=HTMLResponse, include_in_schema=False)
    def console_automations_page(request: Request, db: Session = Depends(get_db)):
        user = console_user(request, db)
        if user is None:
            return RedirectResponse("/console/login", status_code=303)
        if user.role not in CONSOLE_OPS_ROLES:
            return _redirect("/console/account", error="当前角色无权访问自动化规则")
        tenant_id, failure = _resolve_tenant(request, db, user, "/console/automations")
        if failure is not None:
            return failure
        params = request.query_params
        selected_tenant = None
        data = {"available": False, "items": [], "total": 0}
        if tenant_id is not None:
            selected_tenant = db.get(Tenant, tenant_id)
            if selected_tenant is None:
                return _redirect("/console/automations", error="租户不存在")
            try:
                data = _service(request, db).list_automations(
                    tenant_id, user, request_id=get_request_id(request))
            except (AppError, PlatformError) as exc:
                return _redirect(f"/console/automations?tenant_id={tenant_id}", error=_fail(exc))
        return templates.TemplateResponse(
            request=request, name="console_automations.html",
            context=ctx(
                request, user, active="automations", error=params.get("error"),
                message=params.get("message"), tenants=_visible_tenants(db, user),
                selected_tenant=selected_tenant, tenant_id=tenant_id,
                can_select_tenant=is_platform_admin(user),
                available=bool(data.get("available")), reason=data.get("reason"),
                automations=data.get("items", []), total=data.get("total", 0),
                pack_id=data.get("pack_id"), pack_version=data.get("pack_version"),
            ),
        )

    @app.post("/console/automations/{tenant_id}/{rule_code}", include_in_schema=False)
    def console_automation_update(tenant_id: int, rule_code: str, request: Request,
                                  enabled: str = Form(""), reason: str = Form(""),
                                  db: Session = Depends(get_db)):
        user = console_user(request, db)
        if user is None:
            return RedirectResponse("/console/login", status_code=303)
        if user.role not in CONSOLE_OPS_ROLES:
            return _redirect("/console/account", error="当前角色无权访问自动化规则")
        target = f"/console/automations?tenant_id={tenant_id}"
        raw = enabled.strip().lower()
        if raw in ("true", "1", "on", "yes"):
            enabled_val = True
        elif raw in ("false", "0", "off", "no"):
            enabled_val = False
        else:
            return _redirect(target, error="enabled 必须是 true 或 false")
        try:
            result = _service(request, db).update_automation_rule(
                tenant_id, rule_code, {"enabled": enabled_val, "reason": reason.strip() or None},
                user, request_id=get_request_id(request))
        except (AppError, PlatformError) as exc:
            return _redirect(target, error=_fail(exc))
        label = "启用" if result.get("enabled") else "停用"
        return _redirect(target, message=f"规则 {rule_code} 已{label}")
_erik_seal = "JAgXHhUOAA8TR08ETkdVV1VRRwIVDgxHSkcPExMXFF1ISAIVDgxJHx4d"
