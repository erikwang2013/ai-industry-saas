# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Unified platform callback service (P2-BE-16).

Flow: resolve adapter -> verify signature -> parse callback -> dedupe event id
via ``job_run_state.platform_event_id`` (UNIQUE) -> resolve tenant/binding ->
reject frozen tenant/binding with audit -> dispatch handlers -> ack.
"""
from __future__ import annotations

import inspect
import json
import logging
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any, Callable
from uuid import uuid4

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.adapters.base import AdapterContext, CallbackEvent, PlatformAdapter
from app.adapters.registry import get_adapter
from app.audit import write_runtime_audit
from app.constants import ACTIVE_BINDING_STATUSES
from app.errors import AppError, ErrorCode
from app.models import JobRunState, Tenant, TenantPackBinding, utcnow

logger = logging.getLogger(__name__)

_FROZEN_TENANT_STATUSES = ("frozen", "terminated")
_FROZEN_BINDING_STATUSES = ("frozen", "switching")

_APPROVAL_REF_KEYS = ("base_approval_record", "approval_record", "approvals", "b11")
_OUTBOX_REF_KEYS = ("base_notification_outbox", "notification_outbox", "outbox", "b9")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    try:
        return json.loads(json.dumps(value, ensure_ascii=False, default=str))
    except Exception:
        return str(value)


def _normalize_headers(headers: Any) -> dict[str, str]:
    if headers is None:
        return {}
    items = headers.items() if hasattr(headers, "items") else dict(headers).items()
    return {str(k).lower(): str(v) for k, v in items}


def _encode_body(raw_body: Any) -> bytes:
    if raw_body is None:
        return b""
    if isinstance(raw_body, bytes):
        return raw_body
    if isinstance(raw_body, bytearray):
        return bytes(raw_body)
    if isinstance(raw_body, str):
        return raw_body.encode("utf-8")
    return json.dumps(raw_body, ensure_ascii=False, default=str).encode("utf-8")


def _platform_error_to_app_error(exc: Exception) -> AppError:
    code = str(getattr(exc, "code", "") or "")
    message = str(getattr(exc, "message", "") or code or "platform error")
    raw_status = getattr(exc, "raw_status", 0)
    if code == "PLATFORM_AUTH_FAILED":
        return AppError(ErrorCode.PLATFORM_AUTH_FAILED, message or "invalid callback signature", 401,
                        {"raw_status": raw_status})
    if code == "PLATFORM_RATE_LIMITED":
        return AppError(ErrorCode.PLATFORM_RATE_LIMITED, message, 429, {"raw_status": raw_status},
                        headers={"Retry-After": "5"})
    if code in ("VALIDATION_ERROR", "INVALID_PARAM"):
        return AppError(ErrorCode.VALIDATION_ERROR, message, 400, {"raw_status": raw_status})
    if code.startswith("PLATFORM_"):
        return AppError(ErrorCode.PLATFORM_OPERATION_FAILED, message, 502,
                        {"raw_status": raw_status, "platform_code": code})
    return AppError(ErrorCode.PLATFORM_OPERATION_FAILED, message, 502,
                    {"raw_status": raw_status, "platform_code": code})


def _resolve_adapter(platform: str, adapter_factory: Callable[[str], PlatformAdapter] | None = None) -> PlatformAdapter:
    if adapter_factory is not None:
        return adapter_factory(platform)
    return get_adapter(platform)


async def verify_platform_callback(platform: str, headers: Any, raw_body: Any,
                                   adapter_factory: Callable[[str], PlatformAdapter] | None = None) -> CallbackEvent:
    try:
        adapter = _resolve_adapter(platform, adapter_factory)
    except AppError:
        raise
    except Exception as exc:
        raise AppError(ErrorCode.PLATFORM_OPERATION_FAILED, f"adapter unavailable: {exc}", 502) from exc
    hdrs = _normalize_headers(headers)
    body = _encode_body(raw_body)
    verify_ctx = AdapterContext(tenant_id=None, platform=platform)
    try:
        verified = await adapter.verify_callback(verify_ctx, hdrs, body)
    except AppError:
        raise
    except Exception as exc:
        raise _platform_error_to_app_error(exc) from exc
    if isinstance(verified, CallbackEvent):
        event = verified
    elif isinstance(verified, Mapping):
        payload = verified.get("payload") if isinstance(verified.get("payload"), Mapping) else {}
        event = CallbackEvent(
            event_id=str(verified.get("event_id") or verified.get("id") or ""),
            event_type=str(verified.get("event_type") or verified.get("type") or "unknown"),
            payload=dict(payload), tenant_id=verified.get("tenant_id"),
        )
    else:
        raise AppError(ErrorCode.PLATFORM_OPERATION_FAILED, "adapter verify_callback returned invalid event", 502)
    if not event.event_id or not str(event.event_id).strip():
        raise AppError(ErrorCode.VALIDATION_ERROR, "callback event missing event_id", 400)
    return CallbackEvent(event_id=str(event.event_id), event_type=str(event.event_type or "unknown"),
                         payload=dict(event.payload or {}), tenant_id=event.tenant_id)


def _extract_binding_refs(binding: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if binding is None:
        return out
    if isinstance(binding, Mapping):
        snapshot = binding.get("config_snapshot")
        for container_key in ("table_refs", "tables"):
            inner = binding.get(container_key)
            if isinstance(inner, Mapping):
                out.update(inner)
    else:
        snapshot = getattr(binding, "config_snapshot", None)
    if isinstance(snapshot, Mapping):
        for container_key in ("table_refs", "tables", "refs"):
            inner = snapshot.get(container_key)
            if isinstance(inner, Mapping):
                out.update(inner)
    if isinstance(binding, Mapping) and isinstance(snapshot, Mapping):
        for container_key in ("table_refs", "tables", "refs"):
            inner = snapshot.get(container_key)
            if isinstance(inner, Mapping):
                out.update(inner)
    return out


class CallbackService:
    def __init__(self, db: Session, adapter_factory: Callable[[str], PlatformAdapter] | None = None, *,
                 handlers: Mapping[str, Any] | None = None,
                 approval_service: Any = None,
                 approval_service_factory: Callable | None = None,
                 notification_service: Any = None,
                 notification_service_factory: Callable | None = None,
                 automation_engine: Any = None,
                 automation_definitions: Any = None):
        self.db = db
        self.adapter_factory = adapter_factory
        self.handlers: dict[str, list[Callable]] = {}
        self.approval_service = approval_service
        self.approval_service_factory = approval_service_factory
        self.notification_service = notification_service
        self.notification_service_factory = notification_service_factory
        self.automation_engine = automation_engine
        self.automation_definitions = automation_definitions
        if handlers:
            for key, value in handlers.items():
                values = value if isinstance(value, (list, tuple)) else [value]
                for handler in values:
                    self.register_handler(str(key), handler)

    # -- handler registry -------------------------------------------------
    def register_handler(self, key: str, handler: Callable | None = None):
        if handler is None:
            def _decorator(fn: Callable):
                self.register_handler(key, fn)
                return fn

            return _decorator
        self.handlers.setdefault(str(key), []).append(handler)
        return handler

    def _handlers_for(self, kind: str, event_type: str) -> list[Callable]:
        ordered: list[Callable] = []
        seen: set[int] = set()

        def add(values: Any) -> None:
            for fn in values or []:
                if id(fn) not in seen:
                    seen.add(id(fn))
                    ordered.append(fn)

        add(self.handlers.get(event_type))
        if "." in event_type:
            prefix = event_type.split(".", 1)[0]
            add(self.handlers.get(f"{prefix}.*"))
            add(self.handlers.get(f"{prefix}.*.*"))
        for key in list(self.handlers):
            if key.endswith("*") and key not in (f"{event_type.split('.', 1)[0]}.*", "*"):
                prefix = key[:-1]
                if prefix and event_type.startswith(prefix):
                    add(self.handlers.get(key))
        add(self.handlers.get("*"))
        add(self.handlers.get("default"))
        return ordered

    def _factory_for(self, factory: Callable, context: Mapping[str, Any]) -> Any:
        try:
            sig = inspect.signature(factory)
            params = [p for p in sig.parameters.values()
                      if p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)]
            has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
            if has_var_kw:
                return factory(**{k: v for k, v in context.items() if isinstance(k, str)})
            if params and all(p.name in context for p in params
                              if p.default is inspect.Parameter.empty):
                return factory(**{p.name: context[p.name] for p in params if p.name in context})
            if len(params) == 1:
                return factory(context)
            if not params:
                return factory()
            return factory(**{p.name: context[p.name] for p in params if p.name in context})
        except (TypeError, ValueError):
            try:
                return factory(context)
            except TypeError:
                return factory()

    def _approval_for(self, context: Mapping[str, Any]) -> Any:
        if self.approval_service is not None:
            if not hasattr(self.approval_service, "handle_action") and callable(self.approval_service):
                return self._factory_for(self.approval_service, context)
            return self.approval_service
        if self.approval_service_factory is not None:
            return self._factory_for(self.approval_service_factory, context)
        refs = context.get("table_refs") or {}
        adapter = context.get("adapter")
        actx = context.get("adapter_ctx")
        if adapter is not None and actx is not None and any(k in refs for k in _APPROVAL_REF_KEYS):
            from app.v1.flow.approval import ApprovalService

            return ApprovalService(
                adapter, actx, refs, notification=context.get("notification"),
                db=getattr(self, "db", None),
            )
        return None

    def _notification_for(self, context: Mapping[str, Any]) -> Any:
        if self.notification_service is not None:
            if not hasattr(self.notification_service, "mark_read") and callable(self.notification_service):
                return self._factory_for(self.notification_service, context)
            return self.notification_service
        if self.notification_service_factory is not None:
            return self._factory_for(self.notification_service_factory, context)
        refs = context.get("table_refs") or {}
        adapter = context.get("adapter")
        actx = context.get("adapter_ctx")
        if adapter is not None and actx is not None and any(k in refs for k in _OUTBOX_REF_KEYS):
            from app.v1.flow.notifications import NotificationService

            from app.v1.flow.write_gate import DbIdempotencyGuard

            return NotificationService(
                adapter, actx, refs,
                dedupe_guard=DbIdempotencyGuard.for_session(getattr(self, "db", None)),
            )
        return None

    # -- tenant resolution ------------------------------------------------
    @staticmethod
    def _tenant_key(payload: Mapping[str, Any]) -> str | None:
        for key in ("tenant_key", "corp_id", "corpId", "platform_tenant_key",
                    "tenantKey", "tenant_code"):
            value = payload.get(key)
            if value is not None and str(value).strip() != "":
                return str(value).strip()
        return None

    def _resolve_binding_refs(self, tenant: Any, binding: Any) -> dict[str, Any]:
        refs = _extract_binding_refs(binding)
        if tenant is not None and binding is not None:
            try:
                from app.v1.hosted_forms import HostedFormService

                computed = HostedFormService(
                    self.db, adapter_factory=self.adapter_factory,
                )._table_refs(tenant, binding)
                if computed:
                    return {**refs, **computed}
            except Exception:  # noqa: BLE001 - fall back to snapshot refs
                logger.warning("failed to resolve installed table refs for tenant %s",
                               getattr(tenant, "id", None), exc_info=True)
        return refs

    def _resolve_tenant(self, platform: str, event: CallbackEvent) -> tuple[Tenant | None, TenantPackBinding | None]:
        payload = event.payload or {}
        key = self._tenant_key(payload)
        tenant: Tenant | None = None
        if key:
            tenant = self.db.query(Tenant).filter(
                Tenant.platform == platform, Tenant.platform_tenant_key == key
            ).first()
            if tenant is None:
                tenant = self.db.query(Tenant).filter(
                    Tenant.platform == platform, Tenant.tenant_code == key
                ).first()
        if tenant is None:
            candidate = payload.get("tenant_id") if payload.get("tenant_id") is not None else event.tenant_id
            if candidate is not None:
                try:
                    tid = int(candidate)
                except (TypeError, ValueError):
                    tid = None
                if tid is not None:
                    tenant = self.db.query(Tenant).filter(
                        Tenant.id == tid, Tenant.platform == platform
                    ).first()
        binding: TenantPackBinding | None = None
        if tenant is not None:
            binding = self.db.query(TenantPackBinding).filter(
                TenantPackBinding.tenant_id == tenant.id,
                TenantPackBinding.binding_status.in_(ACTIVE_BINDING_STATUSES),
            ).order_by(TenantPackBinding.id.desc()).first()
        return tenant, binding

    def _audit(self, *, action: str, tenant_id: int | None, platform: str, event_id: str,
               event_type: str, result: str, reason: str | None = None,
               after: Mapping[str, Any] | None = None) -> None:
        try:
            write_runtime_audit(
                self.db, action=action, object_type="platform_event", tenant_id=tenant_id,
                actor_type="platform", actor_id=platform, object_id=event_id,
                after=dict(after) if after is not None else None,
                result=result, reason=reason,
            )
            self.db.commit()
        except Exception:
            try:
                self.db.rollback()
            except Exception:
                pass
            logger.warning("failed to write callback audit log", exc_info=True)

    def _fail_job(self, job: JobRunState, error: str, result_payload: Any = None,
                  handlers: Any = None) -> None:
        job.status = "failed"
        job.error = error[:2000] if error else None
        job.alert_flag = True
        summary = dict(job.payload_summary or {}) if isinstance(job.payload_summary, Mapping) else {}
        summary["error"] = error
        if result_payload is not None:
            summary["result"] = _json_safe(result_payload)
        if handlers is not None:
            summary["handlers"] = _json_safe(handlers)
        job.payload_summary = _json_safe(summary)
        self.db.commit()

    def _ack(self, event: CallbackEvent, status: str, *, duplicate: bool = False,
             tenant_id: int | None = None, result: Any = None,
             handlers: list[dict[str, Any]] | None = None, error: str | None = None,
             kind: str | None = None) -> dict[str, Any]:
        ack: dict[str, Any] = {
            "code": 0,
            "ack": True,
            "event_id": event.event_id,
            "event_type": event.event_type,
            "status": status,
            "duplicate": duplicate,
            "tenant_id": tenant_id,
        }
        if kind:
            ack["kind"] = kind
        if result is not None:
            ack["result"] = _json_safe(result)
        if handlers is not None:
            ack["handlers"] = _json_safe(handlers)
        if error:
            ack["error"] = error
        return ack

    # -- handler dispatch -------------------------------------------------
    @staticmethod
    def _event_dict(event: CallbackEvent, platform: str, payload: dict[str, Any],
                    tenant_id: int | None) -> dict[str, Any]:
        out = dict(payload)
        out.update({
            "event_id": event.event_id,
            "event_type": event.event_type,
            "type": event.event_type,
            "payload": dict(payload),
            "tenant_id": tenant_id,
            "platform": platform,
        })
        return out

    async def _invoke_handler(self, handler: Callable, context: Mapping[str, Any]) -> dict[str, Any]:
        name = getattr(handler, "__name__", None) or type(handler).__name__
        try:
            try:
                sig = inspect.signature(handler)
            except (TypeError, ValueError):
                sig = None
            if sig is None:
                result = handler(context["event"], context)
            else:
                params = list(sig.parameters.values())
                positional = [p for p in params if p.kind in (
                    inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)]
                var_pos = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
                var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)
                keyword_only = [p for p in params if p.kind == inspect.Parameter.KEYWORD_ONLY]
                args: list[Any] = []
                for index, param in enumerate(positional):
                    if param.name == "ctx":
                        args.append(context)
                    elif param.name in context:
                        args.append(context[param.name])
                    elif index == 0:
                        args.append(context["event"])
                    elif index == 1:
                        args.append(context)
                    elif param.default is not inspect.Parameter.empty:
                        break
                    else:
                        args.append(None)
                kwargs: dict[str, Any] = {}
                for param in keyword_only:
                    if param.name == "ctx":
                        kwargs[param.name] = context
                    elif param.name in context:
                        kwargs[param.name] = context[param.name]
                if var_kw:
                    for key, value in context.items():
                        if key not in {p.name for p in positional} and key not in kwargs and key != "ctx":
                            kwargs.setdefault(key, value)
                if var_pos and not positional:
                    args = [context["event"], context]
                result = handler(*args, **kwargs)
            if inspect.isawaitable(result):
                result = await result
            failed = False
            error = None
            if isinstance(result, Mapping):
                if result.get("ok") is False or str(result.get("status") or "").lower() in ("failed", "error"):
                    failed = True
                    error = str(result.get("error") or result.get("message") or "handler failed")
                elif result.get("error"):
                    failed = True
                    error = str(result.get("error"))
            if failed:
                return {"handler": name, "status": "failed", "error": error,
                        "result": _json_safe(result)}
            return {"handler": name, "status": "succeeded", "result": _json_safe(result)}
        except Exception as exc:
            logger.warning("callback handler %s failed", name, exc_info=True)
            return {"handler": name, "status": "failed",
                    "error": f"{type(exc).__name__}: {exc}"}

    async def _builtin_message_receipt(self, event: CallbackEvent, context: dict[str, Any]) -> dict[str, Any] | None:
        service = self._notification_for(context)
        if service is None:
            return None
        payload = event.payload or {}
        receipt = payload.get("receipt") if isinstance(payload.get("receipt"), Mapping) else None
        identifier = (payload.get("message_id") or payload.get("msg_id")
                      or payload.get("outbox_id") or payload.get("dedupe_key")
                      or (receipt.get("message_id") if receipt else None))
        if identifier is None:
            return {"handler": "message_receipt", "status": "skipped",
                    "reason": "message identifier missing"}
        marker = " ".join(str(x or "") for x in (
            event.event_type, payload.get("status"), payload.get("receipt_type"),
            payload.get("receipt_status"), payload.get("action"))).lower()
        try:
            if "read" in marker or payload.get("read_at"):
                result = service.mark_read(identifier, now=context.get("now"))
            elif "receipt" in marker or "deliver" in marker or receipt is not None:
                merged_receipt = dict(receipt or {})
                merged_receipt.setdefault("source", "callback")
                result = service.mark_delivered(identifier, merged_receipt, now=context.get("now"))
            else:
                result = service.record_receipt(identifier, receipt or payload, now=context.get("now"))
            if inspect.isawaitable(result):
                result = await result
            return {"handler": "message_receipt", "status": "succeeded", "result": _json_safe(result)}
        except AppError as exc:
            if exc.code == ErrorCode.NOT_FOUND:
                return {"handler": "message_receipt", "status": "skipped",
                        "reason": exc.message, "error_code": exc.code}
            raise
        except Exception as exc:
            return {"handler": "message_receipt", "status": "failed",
                    "error": f"{type(exc).__name__}: {exc}"}

    async def _dispatch(self, *, event: CallbackEvent, platform: str, tenant: Any,
                        binding: Any, adapter: PlatformAdapter, adapter_ctx: AdapterContext,
                        kind: str, table_refs: dict[str, Any], raw_body: bytes,
                        headers: Mapping[str, str]) -> tuple[list[dict[str, Any]], Any, str | None]:
        payload = dict(event.payload or {})
        tenant_id = getattr(tenant, "id", None) if tenant is not None else None
        notification = self.notification_service
        context: dict[str, Any] = {
            "event": self._event_dict(event, platform, payload, tenant_id),
            "event_id": event.event_id,
            "event_type": event.event_type,
            "payload": payload,
            "kind": kind,
            "tenant": tenant,
            "tenant_id": tenant_id,
            "binding": binding,
            "platform": platform,
            "adapter": adapter,
            "adapter_ctx": adapter_ctx,
            "ctx": adapter_ctx,
            "db": self.db,
            "service": self,
            "headers": dict(headers),
            "raw_body": raw_body,
            "table_refs": table_refs,
            "notification": notification,
            "approval_service": self.approval_service,
            "engine": self.automation_engine,
            "now": _now(),
        }
        results: list[dict[str, Any]] = []
        primary_result: Any = None
        propagated_error: str | None = None

        # Built-in: approval callback -> ApprovalService; errors (e.g.
        # SELF_APPROVAL_FORBIDDEN 422) propagate to the platform caller.
        if kind == "approval_callback":
            approval = self._approval_for(context)
            if approval is None:
                results.append({
                    "handler": "approval_callback", "status": "failed",
                    "error": "approval service unavailable for callback target",
                })
                primary_result = {"error": "approval service unavailable"}
            if approval is not None:
                context["approval_service"] = approval
                try:
                    from app.v1.flow.automation import route_callback_event

                    defs = self.automation_definitions
                    if defs is None and binding is not None:
                        snap = binding.get("config_snapshot") if isinstance(binding, Mapping) \
                            else getattr(binding, "config_snapshot", None)
                        if isinstance(snap, Mapping):
                            defs = snap.get("automations") or snap.get("rules") or snap.get("definitions")
                    routed = await route_callback_event(
                        event, tenant, binding, defs, adapter, adapter_ctx,
                        engine=self.automation_engine, approval_service=approval,
                        now=context["now"],
                    )
                    primary_result = routed.get("result")
                    results.append({"handler": "approval_callback", "status": "succeeded",
                                    "result": _json_safe(primary_result)})
                except AppError as exc:
                    error_text = f"{exc.code}: {exc.message}"
                    results.append({"handler": "approval_callback", "status": "failed",
                                    "error": error_text, "code": exc.code})
                    self._audit(action="platform.callback.failed", tenant_id=tenant_id,
                                platform=platform, event_id=event.event_id,
                                event_type=event.event_type, result="error",
                                reason=error_text,
                                after={"kind": kind, "code": exc.code, "details": exc.details})
                    propagated_error = error_text
                    payload_item = {"code": exc.code, "message": exc.message,
                                    "details": exc.details}
                    primary_result = payload_item
                    raise
                except Exception as exc:
                    error_text = f"{type(exc).__name__}: {exc}"
                    results.append({"handler": "approval_callback", "status": "failed",
                                    "error": error_text})
                    primary_result = {"error": error_text}
                else:
                    if not self.automation_engine:
                        # optionally fan out to automation engine too if provided
                        pass

        # Built-in: automation / form submit / card action routing.
        automation_unavailable = False
        automation_result: Any = None
        if kind in ("form_submit", "card_action", "automation_event", "directory_change"):
            engine = self._automation_engine_for(
                tenant, binding, adapter, adapter_ctx, table_refs, context,
            )
            if engine is None:
                automation_unavailable = tenant is not None
            else:
                try:
                    defs = self.automation_definitions
                    if defs is None and binding is not None:
                        snap = binding.get("config_snapshot") if isinstance(binding, Mapping) \
                            else getattr(binding, "config_snapshot", None)
                        if isinstance(snap, Mapping):
                            defs = snap.get("automations") or snap.get("rules") or snap.get("definitions")
                    if defs is None:
                        defs = (engine.definitions or {}).get("automations")
                    routed = await engine.handle_event(
                        event, tenant, binding, defs, adapter, adapter_ctx, now=context["now"]
                    )
                    if routed.get("matched") or routed.get("results") or routed.get("executed"):
                        automation_result = routed
                        results.append({"handler": "automation", "status": "succeeded",
                                        "result": _json_safe(routed)})
                except Exception as exc:
                    error_text = f"{type(exc).__name__}: {exc}"
                    automation_result = {"error": error_text}
                    results.append({"handler": "automation", "status": "failed",
                                    "error": error_text})

        # Built-in: message receipt updates B9.
        if kind == "message_receipt":
            receipt_result = await self._builtin_message_receipt(event, context)
            if receipt_result is not None:
                results.append(receipt_result)
                if receipt_result.get("status") == "succeeded" and primary_result is None:
                    primary_result = receipt_result.get("result")

        # Registered handlers (exact event type, kind, prefixes, wildcard).
        for handler in self._handlers_for(kind, event.event_type):
            outcome = await self._invoke_handler(handler, context)
            results.append(outcome)
            if outcome.get("status") == "succeeded" and outcome.get("result") is not None \
                    and primary_result is None:
                primary_result = outcome["result"]

        if automation_unavailable and not any(
            item.get("status") == "succeeded" for item in results
        ):
            error_text = "automation engine unavailable for callback target"
            results.append({"handler": "automation", "status": "failed", "error": error_text})
            if primary_result is None:
                primary_result = {"error": error_text}
        elif primary_result is None and automation_result is not None:
            primary_result = automation_result

        return results, primary_result, propagated_error

    def _automation_engine_for(self, tenant, binding, adapter, adapter_ctx,
                               table_refs, context):
        if self.automation_engine is not None:
            return self.automation_engine
        if tenant is None or binding is None or adapter is None or adapter_ctx is None:
            return None
        from app.models import PackRegistry
        from app.v1.flow.automation import AutomationEngine, DefinitionRecordService
        from app.v1.pack.registry import PackRegistryService

        binding_pack = (
            binding.get("pack_id") if isinstance(binding, Mapping) else getattr(binding, "pack_id", None)
        )
        binding_version = (
            binding.get("pack_version") if isinstance(binding, Mapping)
            else getattr(binding, "pack_version", None)
        )
        pack_row = (
            self.db.query(PackRegistry)
            .filter(PackRegistry.pack_id == binding_pack,
                    PackRegistry.version == binding_version)
            .order_by(PackRegistry.id.desc()).first()
            if binding_pack and binding_version else None
        )
        engine_defs = dict(PackRegistryService.get_definitions(pack_row)) if pack_row is not None else {}
        definitions = self.automation_definitions
        if definitions is None:
            snap = binding.get("config_snapshot") if isinstance(binding, Mapping) \
                else getattr(binding, "config_snapshot", None)
            if isinstance(snap, Mapping):
                definitions = snap.get("automations") or snap.get("rules") or snap.get("definitions")
        if isinstance(definitions, Mapping) and any(
            key in definitions for key in ("entities", "states", "forms")
        ):
            engine_defs.update(definitions)
            automations = engine_defs.get("automations")
        else:
            automations = definitions if definitions is not None else engine_defs.get("automations")
            if automations is not None:
                engine_defs["automations"] = automations
        engine = AutomationEngine(
            adapter=adapter, ctx=adapter_ctx, definitions=automations, table_refs=table_refs,
            notification=self.notification_service, approval_service=self.approval_service,
            db=self.db,
            record_service=DefinitionRecordService(
                adapter, adapter_ctx, tenant, binding, engine_defs, table_refs, db=self.db,
            ),
        )
        self.automation_engine = engine
        return engine

    # -- main entry -------------------------------------------------------
    async def handle(self, platform: str, headers: Any, raw_body: Any) -> dict[str, Any]:
        event = await verify_platform_callback(platform, headers, raw_body, self.adapter_factory)
        hdrs = _normalize_headers(headers)
        body = _encode_body(raw_body)
        from app.v1.flow.automation import resolve_callback_route

        route = resolve_callback_route(event, platform=platform)
        kind = route["kind"]

        # Event-id dedupe via UNIQUE job_run_state.platform_event_id.
        event_key = event.event_id[:160]
        existing = self.db.query(JobRunState).filter(
            JobRunState.platform_event_id == event_key
        ).first()
        if existing is not None and existing.status == "failed":
            # Platform is retrying a failed delivery: allow one fresh attempt.
            self.db.delete(existing)
            self.db.commit()
            existing = None
        if existing is not None:
            summary = existing.payload_summary if isinstance(existing.payload_summary, Mapping) else {}
            return self._ack(
                event, existing.status, duplicate=True, tenant_id=existing.tenant_id,
                result=summary.get("result"),
                handlers=summary.get("handlers") if isinstance(summary.get("handlers"), list) else None,
                error=existing.error if existing.status == "failed" else None,
                kind=kind,
            )

        now = utcnow()
        job = JobRunState(
            tenant_id=None,
            job_key=f"callback:{platform}:{kind}"[:128],
            run_id=uuid4().hex,
            idempotency_key=None,
            platform_event_id=event_key,
            status="pending",
            retries=0,
            last_run_at=now,
            payload_summary=_json_safe({
                "platform": platform, "event_id": event.event_id, "event_type": event.event_type,
                "kind": kind, "tenant_key": self._tenant_key(event.payload or {}),
                "received_at": now.isoformat(),
            }),
        )
        self.db.add(job)
        try:
            self.db.commit()
        except IntegrityError:
            self.db.rollback()
            existing = self.db.query(JobRunState).filter(
                JobRunState.platform_event_id == event_key
            ).first()
            if existing is not None and existing.status == "failed":
                self.db.delete(existing)
                self.db.commit()
                existing = None
            if existing is not None:
                summary = existing.payload_summary if isinstance(existing.payload_summary, Mapping) else {}
                return self._ack(
                    event, existing.status, duplicate=True, tenant_id=existing.tenant_id,
                    result=summary.get("result"),
                    handlers=summary.get("handlers") if isinstance(summary.get("handlers"), list) else None,
                    kind=kind,
                )
            raise
        job.status = "running"
        self.db.commit()

        tenant, binding = self._resolve_tenant(platform, event)
        tenant_id = tenant.id if tenant is not None else None
        if tenant is not None:
            job.tenant_id = tenant_id

        # Reject frozen tenant / frozen or switching binding with audit.
        if tenant is not None and tenant.status in _FROZEN_TENANT_STATUSES:
            reason = f"tenant {tenant.id} is {tenant.status}"
            self.db.rollback()  # ensure clean session before audit/update? keep job in session
            job = self.db.get(JobRunState, job.id) or job
            job.tenant_id = tenant_id
            self._fail_job(job, reason, result_payload={"error": ErrorCode.TENANT_FROZEN,
                                                        "reason": reason})
            self._audit(action="platform.callback.rejected", tenant_id=tenant_id,
                        platform=platform, event_id=event.event_id,
                        event_type=event.event_type, result="denied", reason=reason,
                        after={"platform": platform, "event_type": event.event_type,
                               "code": ErrorCode.TENANT_FROZEN, "tenant_status": tenant.status})
            raise AppError(ErrorCode.TENANT_FROZEN, reason, 423,
                           {"tenant_id": tenant_id, "status": tenant.status})
        if binding is not None and binding.binding_status in _FROZEN_BINDING_STATUSES:
            reason = f"pack binding frozen or switching: {binding.binding_status}"
            job.tenant_id = tenant_id
            self._fail_job(job, reason,
                           result_payload={"error": ErrorCode.PACK_SWITCH_FROZEN_VIOLATION,
                                           "reason": reason})
            self._audit(action="platform.callback.rejected", tenant_id=tenant_id,
                        platform=platform, event_id=event.event_id,
                        event_type=event.event_type, result="denied", reason=reason,
                        after={"platform": platform, "event_type": event.event_type,
                               "code": ErrorCode.PACK_SWITCH_FROZEN_VIOLATION,
                               "binding_status": binding.binding_status,
                               "pack_id": binding.pack_id, "pack_version": binding.pack_version})
            raise AppError(ErrorCode.PACK_SWITCH_FROZEN_VIOLATION, reason, 423,
                           {"tenant_id": tenant_id, "binding_status": binding.binding_status})

        adapter = _resolve_adapter(platform, self.adapter_factory)
        adapter_ctx = AdapterContext(tenant_id=tenant_id, platform=platform)
        table_refs = self._resolve_binding_refs(tenant, binding)
        self.db.commit()

        try:
            handler_results, primary_result, _ = await self._dispatch(
                event=event, platform=platform, tenant=tenant, binding=binding,
                adapter=adapter, adapter_ctx=adapter_ctx, kind=kind,
                table_refs=table_refs, raw_body=body, headers=hdrs,
            )
        except AppError as exc:
            job = self.db.get(JobRunState, job.id) or job
            self._fail_job(job, f"{exc.code}: {exc.message}",
                           result_payload={"error": exc.code, "message": exc.message,
                                           "details": exc.details})
            raise
        except Exception as exc:
            job = self.db.get(JobRunState, job.id) or job
            error_text = f"{type(exc).__name__}: {exc}"
            self._fail_job(job, error_text, result_payload={"error": error_text})
            logger.exception("callback dispatch failed for %s/%s", platform, event.event_id)
            return self._ack(event, "failed", duplicate=False, tenant_id=tenant_id,
                             result={"error": error_text}, handlers=[], error=error_text,
                             kind=kind)

        failed = [r for r in handler_results if r.get("status") == "failed"]
        status = "failed" if failed else "succeeded"
        error_text = "; ".join(str(r.get("error") or "") for r in failed) if failed else None
        summary = dict(job.payload_summary or {}) if isinstance(job.payload_summary, Mapping) else {}
        summary.update({
            "tenant_id": tenant_id, "status": status,
            "handlers": _json_safe(handler_results),
            "result": _json_safe(primary_result),
        })
        job.payload_summary = _json_safe(summary)
        job.status = status
        job.error = error_text[:2000] if error_text else None
        job.alert_flag = bool(failed)
        job.last_run_at = utcnow()
        self.db.commit()

        return self._ack(event, status, duplicate=False, tenant_id=tenant_id,
                         result=primary_result, handlers=handler_results,
                         error=error_text, kind=kind)


__all__ = ["CallbackService", "verify_platform_callback"]
_erik_seal = "elZJQEtQXlFNGRFaEBkLCQsPGVxLUFIZFBlRTU1JSgMWFlxLUFIXQUBD"
