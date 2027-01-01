# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Automation engine (P2-BE-15): trigger ownership, event rules, scheduled scans.

Design points (detailed design 03 §2):
- Every rule has exactly one trigger_owner: ``platform`` or ``service``; service
  side skips platform-owned rules so platform native automation and service rules
  never double fire.
- Event idempotency key: ``rule:{key}:object:{id}:date:{date}:type:{event}``;
  failures retry up to 3 attempts then dead-letter with ``alert_flag``.
- Scheduled scans support locking/cursor + generic due evaluations
  (purchase_due, task_overdue, no_clock_in, delivery_due, approval_timeout,
  retention_due) without requiring a DB; JobRunState rows are written when a
  SQLAlchemy session is provided.
"""
from __future__ import annotations

import hashlib
import inspect
import json
import logging
from collections.abc import Mapping
from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone
from typing import TYPE_CHECKING, Any, Callable
from uuid import uuid4

if TYPE_CHECKING:
    from app.v1.flow.records import RecordService
    from app.v1.flow.state_machine import StateMachine

from app.adapters.base import AdapterContext, CallbackEvent, PlatformAdapter, QuerySpec, Record, TableRef
from app.constants import ACTIVE_BINDING_STATUSES, TRIGGER_OWNERS
from app.errors import AppError, ErrorCode
from app.security import as_utc
from app.v1.tenants import tenant_date_str, to_tenant_local
from app import i18n as _i18n

logger = logging.getLogger(__name__)

SCAN_TYPES = ("purchase_due", "task_overdue", "no_clock_in", "delivery_due",
              "approval_timeout", "retention_due")

_EVENT_SYNONYMS = {
    "created": "create", "create": "create", "added": "create", "inserted": "create",
    "updated": "update", "update": "update", "modified": "update", "edited": "update",
    "deleted": "delete", "delete": "delete", "removed": "delete",
    "submitted": "submit", "submit": "submit",
    "completed": "complete", "complete": "complete", "finished": "complete",
    "approved": "approve", "approve": "approve",
    "rejected": "reject", "reject": "reject",
    "withdrawn": "withdraw", "withdraw": "withdraw",
    "cancelled": "cancel", "canceled": "cancel", "cancel": "cancel",
    "assigned": "assign", "assign": "assign",
    "changed": "change", "change": "change",
    "triggered": "trigger", "trigger": "trigger",
}

_TERMINAL_RECORD_STATUSES = {
    "done", "completed", "complete", "closed", "cancelled", "canceled", "voided",
    "rejected", "withdrawn", "已完成", "已关闭", "已取消", "已作废", "完成", "驳回", "已撤回",
}

_DUE_KEYS = (
    "due_date", "due_at", "deadline", "delivery_date", "delivery_due", "expected_date",
    "expected_arrival_date", "expected_arrival", "plan_date", "planned_date", "plan_end",
    "plan_end_date", "finish_date", "end_date", "required_date", "need_date", "ship_date",
    "retention_until", "expire_at", "expires_at", "retention_deadline", "submitted_at",
    "预计到货日期", "要求到货日期", "交付日期", "交期", "截止日期", "计划日期", "计划结束",
)
_CLOCK_DATE_KEYS = ("date", "shift_date", "check_date", "work_date", "attendance_date", "考勤日期")


# ---------------------------------------------------------------------------
# generic helpers
# ---------------------------------------------------------------------------

def _as_table_ref(value: Any) -> TableRef | None:
    if value is None:
        return None
    if isinstance(value, TableRef):
        return value
    if isinstance(value, Mapping):
        table_id = value.get("table_id") or value.get("id") or value.get("key") or value.get("name")
        if table_id is None:
            return None
        return TableRef(table_id=str(table_id),
                        name=str(value.get("name") or value.get("table_name") or table_id),
                        key=str(value.get("key") or value.get("table_key") or ""))
    if isinstance(value, str):
        return TableRef(table_id=value, name=value, key=value)
    if hasattr(value, "table_id"):
        return TableRef(table_id=str(getattr(value, "table_id")),
                        name=str(getattr(value, "name", "") or ""),
                        key=str(getattr(value, "key", "") or ""))
    return None


def _parse_dt(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, date):
        dt = datetime.combine(value, time.min)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00").replace("z", "+00:00"))
        except ValueError:
            return None
    elif isinstance(value, (int, float)):
        try:
            dt = datetime.fromtimestamp(float(value), tz=timezone.utc)
        except (ValueError, OverflowError, OSError):
            return None
    else:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _now_aware(value: Any = None) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    dt = _parse_dt(value)
    if dt is None:
        raise AppError(ErrorCode.VALIDATION_ERROR, f"invalid datetime: {value!r}", 422)
    return dt


def _iso(dt: datetime | None) -> str | None:
    return as_utc(dt).isoformat() if dt is not None else None


def _json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    try:
        return json.loads(json.dumps(value, ensure_ascii=False, default=str))
    except Exception:
        return str(value)


def _json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _truthy(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() not in ("", "false", "0", "no", "off", "none", "null")
    return bool(value)


def _tenant_id(tenant: Any) -> int | None:
    if tenant is None:
        return None
    if isinstance(tenant, int) and not isinstance(tenant, bool):
        return tenant
    value = None
    if isinstance(tenant, Mapping):
        value = tenant.get("id", tenant.get("tenant_id"))
    else:
        value = getattr(tenant, "id", None)
        if value is None:
            value = getattr(tenant, "tenant_id", None)
    if value is None:
        try:
            return int(tenant)
        except (TypeError, ValueError):
            return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _norm_token(token: Any) -> str:
    text = str(token or "").strip().lower().replace("-", "_").replace(" ", "_")
    return _EVENT_SYNONYMS.get(text, text)


def _norm_event(value: Any) -> str:
    text = str(value or "").strip().lower().replace("-", "_").replace(" ", "_")
    if not text:
        return ""
    if "." in text:
        entity, action = text.split(".", 1)
        return f"{_norm_token(entity)}.{_norm_token(action)}"
    return _norm_token(text)


def _event_matches(trigger_event: Any, event_type: str, entity: str | None,
                   action_name: str | None) -> bool:
    te = _norm_event(trigger_event)
    if not te:
        return True
    candidates: set[str] = set()
    if event_type:
        candidates.add(_norm_event(event_type))
    if entity and action_name:
        candidates.add(_norm_event(f"{entity}.{action_name}"))
    if action_name:
        candidates.add(_norm_event(action_name))
    if te in candidates:
        return True
    if "." not in te and action_name and te == _norm_token(action_name):
        return True
    # suffix match e.g. trigger "mold_project.created" vs event "mold_project.create"
    if "." in te and "." in (event_type or ""):
        te_entity, te_action = te.split(".", 1)
        if (entity is None or not te_entity or te_entity == _norm_token(entity)) \
                and action_name and te_action == _norm_token(action_name):
            return True
    return False


def normalize_definitions(definitions: Any) -> list[dict[str, Any]]:
    if definitions is None:
        return []
    raw: Any = definitions
    if isinstance(raw, Mapping):
        if isinstance(raw.get("automations"), (list, tuple)):
            raw = raw["automations"]
        elif isinstance(raw.get("rules"), (list, tuple)):
            raw = raw["rules"]
        elif isinstance(raw.get("definitions"), (list, tuple)):
            raw = raw["definitions"]
        elif "trigger" in raw or "key" in raw or "trigger_owner" in raw:
            raw = [raw]
        else:
            raw = list(raw.values())
    if not isinstance(raw, (list, tuple)):
        return []
    out: list[dict[str, Any]] = []
    for item in raw:
        if isinstance(item, Mapping):
            if isinstance(item.get("body_json"), Mapping):
                rule = dict(item["body_json"])
                if "trigger_owner" not in rule and item.get("trigger_owner"):
                    rule["trigger_owner"] = item["trigger_owner"]
                if "key" not in rule and item.get("code"):
                    rule["key"] = item["code"]
            elif isinstance(item.get("body"), Mapping):
                rule = dict(item["body"])
            elif isinstance(item.get("rule"), Mapping):
                rule = dict(item["rule"])
            else:
                rule = dict(item)
        elif hasattr(item, "body_json"):
            body = getattr(item, "body_json") or {}
            rule = dict(body) if isinstance(body, Mapping) else {}
            if "key" not in rule and getattr(item, "code", None):
                rule["key"] = getattr(item, "code")
            if "trigger_owner" not in rule and getattr(item, "trigger_owner", None):
                rule["trigger_owner"] = getattr(item, "trigger_owner")
        else:
            continue
        if "key" not in rule and "rule_key" in rule:
            rule["key"] = rule["rule_key"]
        out.append(rule)
    return out


# ---------------------------------------------------------------------------
# trigger ownership
# ---------------------------------------------------------------------------

def _required_capabilities(rule: Mapping[str, Any]) -> list[str]:
    caps = rule.get("capabilities")
    if caps is None:
        caps = (rule.get("config") or {}).get("capabilities") if isinstance(rule.get("config"), Mapping) else None
    if caps is None:
        return ["automation.native"]
    if isinstance(caps, str):
        return [caps]
    if isinstance(caps, (list, tuple, set)):
        return [str(c) for c in caps if c]
    return ["automation.native"]


def _capability_levels_flat(capability_levels: Mapping[str, Any] | None) -> dict[str, Any]:
    if not isinstance(capability_levels, Mapping):
        return {}
    nested = capability_levels.get("capabilities")
    if isinstance(nested, Mapping):
        return dict(nested)
    return dict(capability_levels)


def _adapter_result_failed(adapter_result: Any) -> bool:
    if adapter_result is None:
        return False
    if isinstance(adapter_result, BaseException):
        return True
    if isinstance(adapter_result, bool):
        return not adapter_result
    if isinstance(adapter_result, Mapping):
        if adapter_result.get("fallback_reason") or adapter_result.get("error"):
            return True
        if adapter_result.get("ok") is False or adapter_result.get("success") is False:
            return True
        if str(adapter_result.get("source") or "").lower() in ("service", "service_scheduler", "fallback"):
            return True
        if adapter_result.get("platform_ref") is None and adapter_result.get("enabled") is False \
                and not any(k in adapter_result for k in ("automation_id", "id", "ok", "success")):
            return True
        return False
    return not bool(adapter_result)


def decide_trigger_owner(rule: Mapping[str, Any], capability_levels: Mapping[str, Any] | None,
                         adapter_result: Any = None) -> str:
    if not isinstance(rule, Mapping):
        raise AppError(ErrorCode.VALIDATION_ERROR, "automation rule must be a mapping", 422)
    plural = rule.get("trigger_owners")
    if plural is not None:
        owners = [plural] if isinstance(plural, str) else list(plural)
        owners = [str(o) for o in owners]
        if len(set(owners)) > 1 or any(o not in TRIGGER_OWNERS for o in owners):
            raise AppError(ErrorCode.VALIDATION_ERROR,
                           "rule must have exactly one valid trigger_owner", 422,
                           {"trigger_owners": owners})
        if len(owners) == 1 and "trigger_owner" not in rule:
            # allow plural of length 1; normalize below
            rule = {**rule, "trigger_owner": owners[0]}
    explicit = rule.get("trigger_owner")
    config_owner = (rule.get("config") or {}).get("trigger_owner") \
        if isinstance(rule.get("config"), Mapping) else None
    if explicit is not None and config_owner is not None and explicit != config_owner:
        raise AppError(ErrorCode.VALIDATION_ERROR,
                       "conflicting trigger_owner declarations", 422,
                       {"trigger_owner": explicit, "config.trigger_owner": config_owner})
    explicit = explicit if explicit is not None else config_owner
    if explicit is not None:
        if str(explicit) not in TRIGGER_OWNERS:
            raise AppError(ErrorCode.VALIDATION_ERROR,
                           f"invalid trigger_owner: {explicit!r}", 422,
                           {"trigger_owner": explicit})
        explicit = str(explicit)
        if explicit == "platform" and _adapter_result_failed(adapter_result):
            return "service"
        return explicit

    levels = _capability_levels_flat(capability_levels)
    caps = _required_capabilities(rule)
    capability_ok = True
    for cap in caps:
        level = levels.get(cap)
        if level is None and cap.startswith("automation"):
            level = levels.get("automation") or levels.get("automation.native")
        if str(level or "").strip().lower() not in ("native", "workaround"):
            capability_ok = False
            break
    if not capability_ok:
        return "service"
    if _adapter_result_failed(adapter_result):
        return "service"
    return "platform"


def assign_trigger_owner(rule: dict[str, Any], capability_levels: Mapping[str, Any] | None,
                         adapter_result: Any = None) -> dict[str, Any]:
    if not isinstance(rule, dict):
        raise AppError(ErrorCode.VALIDATION_ERROR, "automation rule must be a dict", 422)
    owner = decide_trigger_owner(rule, capability_levels, adapter_result)
    rule["trigger_owner"] = owner
    if isinstance(rule.get("trigger_owners"), (list, tuple, set)):
        rule["trigger_owners"] = [owner]
    return rule


def validate_trigger_owner(rule: Mapping[str, Any]) -> str | None:
    plural = rule.get("trigger_owners")
    if plural is not None:
        owners = [plural] if isinstance(plural, str) else list(plural)
        if len(set(str(o) for o in owners)) > 1:
            raise AppError(ErrorCode.VALIDATION_ERROR,
                           "rule cannot have both platform and service trigger owners", 422)
    explicit = rule.get("trigger_owner")
    if explicit is not None and str(explicit) not in TRIGGER_OWNERS:
        raise AppError(ErrorCode.VALIDATION_ERROR, f"invalid trigger_owner: {explicit!r}", 422)
    return str(explicit) if explicit is not None else None


# ---------------------------------------------------------------------------
# callback routing helper
# ---------------------------------------------------------------------------

def resolve_callback_route(event: CallbackEvent | Mapping[str, Any], *,
                           platform: str | None = None) -> dict[str, Any]:
    if isinstance(event, CallbackEvent):
        event_id = event.event_id
        event_type = event.event_type
        payload = dict(event.payload or {})
        tenant_hint = event.tenant_id
    elif isinstance(event, Mapping):
        payload = dict(event.get("payload")) if isinstance(event.get("payload"), Mapping) else {}
        for key, value in event.items():
            if key not in ("payload", "event_type", "type", "event", "name", "event_id", "id"):
                payload.setdefault(key, value)
        event_type = str(event.get("event_type") or event.get("type") or event.get("event")
                         or event.get("name") or payload.get("event_type") or "")
        event_id = event.get("event_id") or event.get("id") or payload.get("event_id")
        tenant_hint = event.get("tenant_id") or payload.get("tenant_id")
    else:
        raise AppError(ErrorCode.VALIDATION_ERROR, "invalid callback event", 422)

    et = str(event_type or "").strip()
    et_low = et.lower().replace("-", "_").replace(" ", "_")
    hint = str(payload.get("event_kind") or payload.get("kind") or payload.get("category") or "").lower()
    kind = "automation_event"
    if hint in ("form_submit", "card_action", "approval_callback", "message_receipt"):
        kind = hint
    elif "approval" in et_low or "workflow" in et_low or hint in ("approval", "approval_result"):
        kind = "approval_callback"
    elif "card" in et_low and any(k in et_low for k in ("action", "click", "button")):
        kind = "card_action"
    elif "form" in et_low and any(k in et_low for k in ("submit", "submission", "submitted")):
        kind = "form_submit"
    elif "receipt" in et_low or ("message" in et_low and any(k in et_low for k in ("read", "delivered", "deliver"))):
        kind = "message_receipt"
    elif any(k in et_low for k in ("contact", "directory", "employee")) and \
            any(k in et_low for k in ("change", "create", "update", "delete", "sync")):
        kind = "directory_change"

    entity = payload.get("entity") or payload.get("entity_key")
    action = payload.get("action") or payload.get("event_action")
    if not entity and et and "." in et:
        entity = et.split(".", 1)[0]
    if not action and et and "." in et:
        action = et.split(".", 1)[1]
    record_id = (payload.get("record_id") or payload.get("object_id")
                 or payload.get("business_id") or payload.get("id"))
    if record_id is None and isinstance(payload.get("record"), Mapping):
        record_id = payload["record"].get("record_id") or payload["record"].get("id")
    event_context = {
        "event_id": event_id, "event_type": et, "type": et, "name": et,
        "entity": entity, "action": action, "record_id": record_id, "object_id": record_id,
        "payload": payload, **{k: v for k, v in payload.items()
                               if k not in ("event_id", "event_type", "type", "name")},
    }
    return {
        "kind": kind,
        "event_id": event_id,
        "event_type": et,
        "entity": entity,
        "action": action,
        "record_id": record_id,
        "business_type": payload.get("business_type") or payload.get("businessType") or entity,
        "business_id": payload.get("business_id") or payload.get("businessId") or record_id,
        "payload": payload,
        "tenant_id": tenant_hint,
        "platform": platform,
        "event": event_context,
    }


async def route_callback_event(event: CallbackEvent | Mapping[str, Any], tenant: Any = None,
                               binding: Any = None, definitions: Any = None,
                               adapter: PlatformAdapter | None = None,
                               ctx: AdapterContext | None = None, engine: "AutomationEngine | None" = None,
                               approval_service: Any = None, *, now: Any = None) -> dict[str, Any]:
    route = resolve_callback_route(event)
    kind = route["kind"]
    if kind == "approval_callback" and approval_service is not None:
        from app.v1.flow.approval import _user_id, _normalize_action, _related_transfer_candidate

        payload = route["payload"]
        data = payload.get("data") if isinstance(payload.get("data"), Mapping) else {}
        merged = {**data, **payload}
        action = merged.get("action") or merged.get("decision") or merged.get("result")
        if action is None:
            raise AppError(ErrorCode.VALIDATION_ERROR, "approval callback missing action", 422)
        act = _normalize_action(action)
        approver = (merged.get("approver") or merged.get("approver_id") or merged.get("operator")
                    or merged.get("actor") or merged.get("user_id"))
        comment = merged.get("comment") or merged.get("reason") or ""
        bt = merged.get("business_type") or merged.get("businessType") or route["entity"]
        bid = merged.get("business_id") or merged.get("businessId") or route["record_id"]
        if not bt or bid is None:
            raise AppError(ErrorCode.VALIDATION_ERROR,
                           "approval callback missing business_type/business_id", 422)
        target = merged.get("transfer_to") or merged.get("new_approver") or merged.get("target_approver")
        kwargs: dict[str, Any] = {
            "business_type": str(bt), "business_id": bid,
            "related_ids": merged.get("related_ids"),
        }
        if target is not None:
            kwargs["transfer_to"] = target
        elif act == "transfer" and merged.get("to") is not None:
            kwargs["transfer_to"] = merged.get("to")
        result = await approval_service.handle_action(
            act, approver, comment, now=now, **kwargs
        )
        return {"kind": kind, "handled": True, "route": route, "result": result}

    if engine is None:
        engine = AutomationEngine(approval_service=approval_service)
    if kind in ("automation_event", "form_submit", "card_action", "directory_change", "approval_callback"):
        result = await engine.handle_event(event, tenant, binding, definitions, adapter, ctx, now=now)
        return {"kind": kind, "handled": True, "route": route, "result": result}
    return {"kind": kind, "handled": False, "route": route}


# ---------------------------------------------------------------------------
# AutomationEngine
# ---------------------------------------------------------------------------

def _action_failed(result: Any) -> bool:
    if isinstance(result, Mapping):
        if result.get("ok") is False:
            return True
        status = str(result.get("status") or "").lower()
        if status in ("failed", "error"):
            return True
        if result.get("error") and status not in ("skipped", "ok", "succeeded", "success"):
            return True
    return False


def _dedupe_db_key(dedupe_key: str) -> str:
    """Stable <=160 char storage key for JobRunState.idempotency_key."""
    key = str(dedupe_key)
    if len(key) <= 160:
        return key
    return "sha256:" + hashlib.sha256(key.encode("utf-8")).hexdigest()


def _action_error(result: Any) -> str:
    if isinstance(result, Mapping):
        return str(result.get("error") or result.get("message") or "action failed")
    return f"action failed: {result!r}"


def _definition_items(definitions: Any, key: str) -> list[dict[str, Any]]:
    if not isinstance(definitions, Mapping):
        return []
    raw = definitions.get(key)
    if isinstance(raw, Mapping):
        inner = raw.get(key)
        if isinstance(inner, list):
            return [dict(item) for item in inner if isinstance(item, Mapping)]
        return [dict(raw)] if raw else []
    if isinstance(raw, list):
        return [dict(item) for item in raw if isinstance(item, Mapping)]
    return []


class DefinitionRecordService:
    """Automation bridge that builds a per-entity RecordService from pack definitions."""

    def __init__(self, adapter, ctx, tenant, binding, definitions, table_refs, db=None):
        self.adapter = adapter
        self.ctx = ctx
        self.tenant = tenant
        self.binding = binding
        self.definitions = definitions if isinstance(definitions, Mapping) else {}
        self.table_refs = dict(table_refs or {})
        self.db = db

    def _entity_def(self, entity_key: str) -> dict[str, Any]:
        for entity in _definition_items(self.definitions, "entities"):
            if entity.get("key") == entity_key:
                return entity
        return {}

    def _form_spec(self, entity_key: str, form_key: str | None) -> dict[str, Any] | None:
        entity_def = self._entity_def(entity_key)
        entity_fields = {
            str(field["key"]): dict(field)
            for field in (entity_def.get("fields") or [])
            if isinstance(field, Mapping) and field.get("key")
        }
        form = None
        for candidate in _definition_items(self.definitions, "forms"):
            if form_key and candidate.get("key") == form_key:
                form = candidate
                break
            if not form_key and candidate.get("entity") == entity_key:
                form = candidate
                break
        if form is None and not entity_fields:
            return None
        raw_fields = (form or {}).get("fields")
        if isinstance(raw_fields, list):
            entries = raw_fields
        elif isinstance(raw_fields, Mapping):
            entries = list(raw_fields.items())
        else:
            entries = list(entity_fields.keys())
        fields: list[dict[str, Any]] = []
        for entry in entries:
            if isinstance(entry, Mapping):
                fields.append(dict(entry))
            elif isinstance(entry, tuple) and len(entry) == 2:
                key = str(entry[0])
                spec = dict(entry[1]) if isinstance(entry[1], Mapping) else {}
                spec["key"] = key
                fields.append(spec)
            elif isinstance(entry, str):
                fields.append({"key": entry})
        merged = []
        seen: set[str] = set()
        for spec in fields:
            key = str(spec.get("key") or "")
            if not key or key in seen:
                continue
            combined = dict(entity_fields.get(key, {}))
            combined.update(spec)
            combined["key"] = key
            if entity_fields.get(key, {}).get("required") is True:
                combined["required"] = True
            merged.append(combined)
            seen.add(key)
        spec_doc: dict[str, Any] = {
            "key": form_key or entity_key,
            "entity": entity_key,
            "fields": merged,
            "roles": list((form or {}).get("roles") or []),
            "required": [],
            "allow_extra": bool((form or {}).get("allow_extra")),
        }
        for key in ("rules", "guards", "validators", "readonly", "read_only", "computed"):
            if form is not None and form.get(key) is not None:
                spec_doc[key] = form[key]
        return spec_doc if merged else None

    def _state_machine(self, entity_key: str) -> StateMachine | None:
        for raw in _definition_items(self.definitions, "states"):
            body = raw.get("state_machine") if isinstance(raw.get("state_machine"), Mapping) else raw
            if body.get("entity") != entity_key:
                continue
            try:
                return StateMachine(body)
            except AppError:
                return None
        return None

    def _record_service(self, entity_key: str, form_key: str | None = None) -> RecordService:
        from app.v1.flow.records import RecordService

        spec = self._form_spec(entity_key, form_key)
        forms: dict[str, Any] = {}
        if spec is not None:
            forms[entity_key] = spec
            if form_key:
                forms[form_key] = spec
        return RecordService(
            self.adapter, self.ctx, self.tenant, self.binding,
            state_machine=self._state_machine(entity_key), forms=forms,
            tables=self.table_refs,
            audit_table_ref=self.table_refs.get("base_operation_log"),
            db=self.db,
        )

    async def submit_form(self, entity_key: str, payload: dict, *, form_key: str | None = None,
                          record_id: str | None = None, actor: dict | None = None,
                          request_id: str | None = None, idempotency_key: str | None = None) -> dict:
        service = self._record_service(entity_key, form_key)
        return await service.submit_form(
            entity_key, payload, form_key=form_key, record_id=record_id,
            actor=actor, request_id=request_id, idempotency_key=idempotency_key,
        )

    async def action(self, entity_key: str, record_id: str, action: str,
                     payload: dict | None = None, *, actor: dict | None = None,
                     context: dict | None = None, request_id: str | None = None,
                     idempotency_key: str | None = None) -> dict:
        service = self._record_service(entity_key)
        return await service.action(
            entity_key, record_id, action, payload, actor=actor, context=context,
            request_id=request_id, idempotency_key=idempotency_key,
        )


class AutomationEngine:
    def __init__(self, *, action_executor: Callable[[dict, dict], Any] | None = None,
                 executor: Callable[[dict, dict], Any] | None = None,
                 record_service: Any = None,
                 notification: Any = None, notification_service: Any = None,
                 approval_service: Any = None,
                 table_refs: Mapping[str, Any] | None = None,
                 tables: Mapping[str, Any] | None = None,
                 capability_levels: Mapping[str, Any] | None = None,
                 db: Any = None, max_retries: int = 3, lock_ttl_seconds: int = 60,
                 default_scan_interval_minutes: float = 10,
                 scan_handlers: Mapping[str, Callable] | None = None,
                 adapter: PlatformAdapter | None = None,
                 ctx: AdapterContext | None = None,
                 definitions: Any = None):
        self.action_executor = action_executor or executor
        self.record_service = record_service
        self.notification = notification or notification_service
        self.approval_service = approval_service
        self.adapter = adapter
        self.ctx = ctx
        self.definitions = definitions
        self.max_retries = max(1, int(max_retries))
        self.lock_ttl_seconds = max(1, int(lock_ttl_seconds))
        self.default_scan_interval_minutes = float(default_scan_interval_minutes)
        self.capability_levels = capability_levels
        self.db = db
        self.runs: dict[str, dict[str, Any]] = {}
        self._locks: dict[str, datetime] = {}
        self._scan_state: dict[str, dict[str, Any]] = {}
        self.scan_handlers: dict[str, Callable] = dict(scan_handlers or {})
        self.table_refs: dict[str, TableRef] = {}
        for mapping in (table_refs, tables):
            if mapping:
                for key, value in mapping.items():
                    ref = _as_table_ref(value)
                    if ref is not None:
                        self.table_refs[str(key)] = ref

    # -- storage helpers -------------------------------------------------
    def _lookup_run(self, dedupe_key: str) -> dict[str, Any] | None:
        prior = self.runs.get(dedupe_key)
        if prior is not None:
            return prior
        if self.db is None:
            return None
        try:
            from app.models import JobRunState

            db_key = _dedupe_db_key(dedupe_key)
            row = self.db.query(JobRunState).filter(JobRunState.idempotency_key == db_key).first()
            if row is None:
                return None
            return {
                "rule_key": None, "dedupe_key": dedupe_key, "status": row.status,
                "attempts": max(1, int(row.retries or 0) + 1), "actions": [],
                "error": row.error, "alert_flag": bool(row.alert_flag),
                "from_db": True, "run_id": row.run_id,
            }
        except Exception:
            try:
                self.db.rollback()
            except Exception:
                pass
            return None

    def _reserve_run(self, dedupe_key: str, *, tenant: Any, rule_key: str, job_key: str,
                     event_id: str, event_type: str | None = None,
                     object_id: str | None = None, scan_type: str | None = None,
                     cursor: Mapping[str, Any] | None = None) -> bool:
        """Claim a dedupe key before actions run (unique JobRunState insert)."""
        if dedupe_key in self.runs:
            return False
        run_meta = {"rule_key": rule_key, "event_id": event_id, "event_type": event_type,
                    "object_id": object_id, "scan_type": scan_type}
        if self.db is None:
            self.runs[dedupe_key] = {"status": "running", **run_meta}
            return True
        try:
            from app.models import JobRunState

            row = JobRunState(
                tenant_id=_tenant_id(tenant),
                job_key=str(job_key)[:128],
                run_id=uuid4().hex,
                idempotency_key=_dedupe_db_key(dedupe_key),
                platform_event_id=None,
                status="running",
                retries=0,
                last_run_at=_now_aware(None),
                cursor=_json_safe(cursor),
                payload_summary=_json_safe(run_meta),
                error=None,
                alert_flag=False,
            )
            self.db.add(row)
            self.db.commit()
            return True
        except Exception:
            try:
                self.db.rollback()
            except Exception:
                pass
            return False

    def _release_run(self, dedupe_key: str) -> None:
        """Drop a pending reservation when action execution aborted unexpectedly."""
        entry = self.runs.get(dedupe_key)
        if isinstance(entry, dict) and entry.get("status") == "running":
            self.runs.pop(dedupe_key, None)
        if self.db is None:
            return
        try:
            from app.models import JobRunState

            row = self.db.query(JobRunState).filter(
                JobRunState.idempotency_key == _dedupe_db_key(dedupe_key),
                JobRunState.status == "running",
            ).first()
            if row is not None:
                self.db.delete(row)
                self.db.commit()
        except Exception:
            try:
                self.db.rollback()
            except Exception:
                pass

    def _store_run(self, run: dict[str, Any]) -> None:
        dedupe_key = str(run.get("dedupe_key"))
        self.runs[dedupe_key] = run
        if self.db is None:
            return
        try:
            from app.models import JobRunState

            row = self.db.query(JobRunState).filter(
                JobRunState.idempotency_key == _dedupe_db_key(dedupe_key)
            ).first()
            status = run.get("status") or "succeeded"
            db_status = "failed" if status == "dead" else status
            if db_status == "duplicate":
                db_status = "skipped"
            now_dt = run.get("finished_at_dt") or _now_aware(None)
            summary = _json_safe({
                "rule_key": run.get("rule_key"),
                "event_id": run.get("event_id"),
                "event_type": run.get("event_type"),
                "object_id": run.get("object_id"),
                "attempts": run.get("attempts"),
                "actions": run.get("actions"),
                "scan_type": run.get("scan_type"),
            })
            if row is None:
                row = JobRunState(
                    tenant_id=_tenant_id(run.get("tenant_id")),
                    job_key=str(run.get("job_key") or f"automation:{run.get('rule_key')}")[:128],
                    run_id=str(run.get("run_id") or uuid4().hex),
                    idempotency_key=_dedupe_db_key(dedupe_key),
                    platform_event_id=None,
                    status=db_status,
                    retries=max(0, int(run.get("attempts") or 1) - 1),
                    last_run_at=now_dt,
                    cursor=_json_safe(run.get("cursor")),
                    payload_summary=summary,
                    error=(str(run["error"])[:2000] if run.get("error") else None),
                    alert_flag=bool(run.get("alert_flag")),
                )
                self.db.add(row)
            else:
                row.status = db_status
                row.retries = max(0, int(run.get("attempts") or 1) - 1)
                row.last_run_at = now_dt
                row.payload_summary = summary
                row.error = str(run["error"])[:2000] if run.get("error") else None
                row.alert_flag = bool(run.get("alert_flag"))
            self.db.commit()
        except Exception:
            try:
                self.db.rollback()
            except Exception:
                pass
            logger.warning("failed to persist automation JobRunState", exc_info=True)

    def _disabled_rule_overrides(self, tenant: Any, binding: Any = None) -> set[str]:
        if self.db is None:
            return set()
        tenant_id = _tenant_id(tenant)
        if tenant_id is None and binding is not None:
            tenant_id = _tenant_id(binding)
        if tenant_id is None:
            return set()
        pack_id = binding.get("pack_id") if isinstance(binding, Mapping) else getattr(binding, "pack_id", None)
        try:
            from app.models import TenantPackOverride

            query = self.db.query(TenantPackOverride).filter(
                TenantPackOverride.tenant_id == tenant_id,
                TenantPackOverride.override_type == "automation",
                TenantPackOverride.status == "effective",
            )
            if pack_id:
                query = query.filter(TenantPackOverride.pack_id == str(pack_id))
            rows = query.order_by(TenantPackOverride.id.asc()).all()
        except Exception:
            try:
                self.db.rollback()
            except Exception:
                pass
            return set()
        disabled: set[str] = set()
        for row in rows:
            payload = row.override_json if isinstance(row.override_json, Mapping) else {}
            if "enabled" not in payload:
                continue
            value = payload.get("enabled")
            if isinstance(value, str):
                enabled = value.strip().lower() in ("true", "1", "yes", "on")
            else:
                enabled = bool(value)
            key = str(row.target_ref or "").strip()
            if not key:
                continue
            if enabled:
                disabled.discard(key)
            else:
                disabled.add(key)
        return disabled

    # -- table refs / notification --------------------------------------
    @staticmethod
    def _extract_table_refs(mapping: Any) -> dict[str, TableRef]:
        out: dict[str, TableRef] = {}
        if not isinstance(mapping, Mapping):
            return out
        for container_key in ("table_refs", "tables", "refs"):
            inner = mapping.get(container_key)
            if isinstance(inner, Mapping):
                for key, value in inner.items():
                    ref = _as_table_ref(value)
                    if ref is not None:
                        out[str(key)] = ref
        snapshot = mapping.get("config_snapshot")
        if isinstance(snapshot, Mapping):
            out.update(AutomationEngine._extract_table_refs(snapshot))
        for key, value in mapping.items():
            ref = _as_table_ref(value)
            if ref is not None and key not in ("tenant", "binding"):
                out.setdefault(str(key), ref)
        return out

    def _merged_table_refs(self, binding: Any, rule: Mapping[str, Any] | None = None) -> dict[str, TableRef]:
        refs: dict[str, TableRef] = {}
        refs.update(self.table_refs)
        refs.update(self._extract_table_refs(binding))
        if rule:
            refs.update(self._extract_table_refs(rule))
        return refs

    def _table_ref_for(self, entity: str | None, context: Mapping[str, Any],
                       action: Mapping[str, Any]) -> TableRef | None:
        for key in ("table_ref", "table_id", "table", "target_table"):
            if action.get(key) is not None:
                ref = _as_table_ref(action.get(key))
                if ref is not None:
                    return ref
        refs = context.get("table_refs") or {}
        if entity and isinstance(refs, Mapping):
            for key in (entity, f"{entity}_table", f"table:{entity}", f"business_{entity}",
                        f"base_{entity}"):
                ref = _as_table_ref(refs.get(key))
                if ref is not None:
                    return ref
        return None

    def _get_notification(self, context: Mapping[str, Any]) -> Any:
        if self.notification is not None:
            return self.notification
        refs = context.get("table_refs") or {}
        if isinstance(refs, Mapping) and any(
                key in refs for key in ("base_notification_outbox", "notification_outbox", "outbox", "b9")):
            from app.v1.flow.notifications import NotificationService

            adapter = context.get("adapter")
            actx = context.get("adapter_ctx")
            if adapter is not None and actx is not None:
                from app.v1.flow.write_gate import DbIdempotencyGuard

                self.notification = NotificationService(
                    adapter, actx, refs,
                    dedupe_guard=DbIdempotencyGuard.for_session(getattr(self, "db", None)),
                )
                return self.notification
        return None

    # -- action execution ------------------------------------------------
    async def _dispatch_action(self, action: Mapping[str, Any], context: dict[str, Any]) -> Any:
        action_index = context.get("action_index", 0)
        action_context = {**context, "action_index": action_index}
        if self.action_executor is not None:
            result = self.action_executor(dict(action), action_context)
            if inspect.isawaitable(result):
                result = await result
            return result
        return await self._builtin_action(dict(action), action_context)

    async def _run_actions(self, actions: list[Any], context: dict[str, Any]) -> tuple[str, list[dict], str | None, int]:
        if not actions:
            return "succeeded", [], None, 0
        final_results: list[dict[str, Any]] = []
        undo: list[Any] = []
        attempts_used = 0
        for idx, action in enumerate(actions):
            if not isinstance(action, Mapping):
                if undo:
                    await self._compensate_undo(undo, final_results)
                return "dead", final_results, "invalid action definition", max(1, attempts_used)
            tries = 0
            last_error: str | None = None
            success = False
            last_result: Any = None
            for attempt in range(1, self.max_retries + 1):
                tries = attempt
                attempts_used = max(attempts_used, attempt)
                try:
                    result = await self._dispatch_action(
                        action, {**context, "action_index": idx, "_undo": undo})
                    if _action_failed(result):
                        raise RuntimeError(_action_error(result))
                    last_result = result
                    success = True
                    break
                except Exception as exc:
                    last_error = f"{type(exc).__name__}: {exc}"
            if success:
                final_results.append({
                    "index": idx, "type": action.get("type"), "status": "succeeded",
                    "attempts": tries, "result": _json_safe(last_result),
                })
            else:
                final_results.append({
                    "index": idx, "type": action.get("type"), "status": "failed",
                    "attempts": tries, "error": last_error or "action failed",
                })
                if undo:
                    await self._compensate_undo(undo, final_results)
                return "dead", final_results, last_error or "action failed", max(1, attempts_used)
        return "succeeded", final_results, None, max(1, attempts_used)

    async def _builtin_action(self, action: dict[str, Any], context: dict[str, Any]) -> Any:
        raw_type = str(action.get("type") or action.get("action_type") or "").strip().lower()
        raw_type = raw_type.replace("-", "_").replace(" ", "_")
        raw_entity = action.get("entity") or context.get("entity")
        entity = _resolve_value(raw_entity, context) if isinstance(raw_entity, str) \
            and raw_entity.startswith("$") else raw_entity
        if raw_type in ("create_record", "create"):
            # A create action must never inherit the triggering record's id.
            raw_record_id = None
        else:
            raw_record_id = action.get("record_id") or action.get("target_record_id") \
                or context.get("record_id")
        record_id = _resolve_value(raw_record_id, context) if isinstance(raw_record_id, str) \
            and raw_record_id.startswith("$") else raw_record_id
        adapter: PlatformAdapter | None = context.get("adapter")
        actx: AdapterContext | None = context.get("adapter_ctx")
        actor = context.get("actor") or {"id": "system", "actor_type": "system", "roles": []}
        raw_fields = action.get("fields", action.get("data"))
        if raw_fields is None and raw_type in ("update_ai_field", "update_ai_fields", "update_record",
                                               "create_record"):
            raw_fields = {k: v for k, v in action.items()
                          if k not in ("type", "entity", "record_id", "table_ref", "idempotency_key")}
        if not isinstance(raw_fields, Mapping):
            raw_fields = {}
        fields = _resolve_values(dict(raw_fields), context)

        if raw_type in ("create_record", "create"):
            return await self._write_record("create", entity, record_id, fields, context, action)
        if raw_type in ("update_record", "update"):
            return await self._write_record("update", entity, record_id or context.get("object_id"),
                                            fields, context, action)
        if raw_type in ("update_ai_field", "update_ai_fields"):
            return await self._write_record("update", entity, record_id or context.get("object_id"),
                                            fields, context, action)
        if raw_type in ("transition_state", "transition", "state_transition", "transition_record"):
            action_name = action.get("action") or action.get("transition") or action.get("name") \
                or action.get("to")
            if not action_name:
                return {"status": "skipped", "reason": "transition action name missing"}
            # the dict key "action" is overloaded: when type is transition_state it names the transition
            context_payload = action.get("payload") if isinstance(action.get("payload"), Mapping) else {}
            payload = _resolve_values(dict(context_payload), context)
            if isinstance(action.get("fields"), Mapping):
                payload = {**_resolve_values(dict(action["fields"]), context), **payload}
            return await self._transition(entity, record_id or context.get("object_id"),
                                          str(action_name), payload, context, action)
        if raw_type in ("notify", "notification", "send_notification", "create_outbox_notification",
                        "send_card", "send_app_message"):
            return await self._notify_action(action, context)
        if raw_type in ("create_approval", "request_approval"):
            if self.approval_service is None:
                return {"status": "skipped", "reason": "no approval service"}
            bt = action.get("business_type") or entity or context.get("entity")
            bid = action.get("business_id") or record_id or context.get("object_id")
            if not bt or bid is None:
                raise ValueError("create_approval requires business_type and business_id")
            submitter = action.get("submitter") or context.get("payload", {}).get("actor") \
                or context.get("actor", {}).get("id") or "system"
            title = _resolve_values(action.get("title") or f"{bt} {bid}", context)
            return await self.approval_service.submit(
                str(bt), bid, submitter, context=context.get("payload") or {},
                title=str(title), fields=fields,
                impact_summary=action.get("impact_summary"),
            )
        if raw_type in ("scan_overdue", "scan_due", "scan", "compute_kitting", "compute"):
            return {"status": "skipped", "reason": f"{raw_type} is handled by scheduler"}
        return {"status": "skipped", "reason": f"unsupported action type: {raw_type or 'empty'}"}

    # -- saga compensation (roll back prior record actions on failure) ----
    @staticmethod
    def _register_undo(context: Mapping[str, Any], func: Any) -> None:
        undo = context.get("_undo") if isinstance(context, Mapping) else None
        if isinstance(undo, list):
            undo.append(func)

    async def _undo_context(self, context: Mapping[str, Any], entity_key: str,
                            record_id: Any, action: Mapping[str, Any], *,
                            record_service: Any = None):
        """Snapshot the previous record so a failed downstream action can restore it."""
        adapter = context.get("adapter") or getattr(record_service, "adapter", None)
        actx = context.get("adapter_ctx") or getattr(record_service, "ctx", None)
        if adapter is None or actx is None or record_id is None:
            return None
        table_ref = self._table_ref_for(entity_key, context, action)
        if table_ref is None:
            return None
        try:
            record = await adapter.get_record(actx, table_ref, str(record_id))
        except Exception:  # noqa: BLE001 - best-effort snapshot
            return None
        return adapter, actx, table_ref, _record_dict(record)

    @staticmethod
    def _restore_undo(adapter: Any, actx: Any, table_ref: Any, record_id: Any,
                      previous: Mapping[str, Any], keys: list[str]):
        async def _undo() -> None:
            restore = {key: previous.get(key) for key in keys}
            if restore:
                await adapter.update_record(actx, table_ref, str(record_id), restore)
        return _undo

    @staticmethod
    def _delete_undo(adapter: Any, actx: Any, table_ref: Any, record_id: Any):
        async def _undo() -> None:
            await adapter.delete_record(actx, table_ref, str(record_id))
        return _undo

    async def _compensate_undo(self, undo: list[Any], results: list[dict[str, Any]]) -> None:
        for func in reversed(undo):
            try:
                outcome = func()
                if inspect.isawaitable(outcome):
                    await outcome
                results.append({"type": "compensation", "status": "reverted"})
            except Exception as exc:  # noqa: BLE001 - best-effort rollback
                logger.warning("automation compensation failed", exc_info=True)
                results.append({"type": "compensation", "status": "failed",
                                "error": f"{type(exc).__name__}: {exc}"})

    async def _write_record(self, mode: str, entity: Any, record_id: Any, fields: dict[str, Any],
                            context: Mapping[str, Any], action: Mapping[str, Any]) -> Any:
        entity_key = str(entity or "").strip()
        if not entity_key:
            raise ValueError(f"{mode}_record requires an entity")
        adapter = context.get("adapter")
        actx = context.get("adapter_ctx")
        actor = context.get("actor")
        idem = action.get("idempotency_key") or context.get("dedupe_key")
        record_service = self.record_service
        previous = None
        if mode == "update":
            previous = await self._undo_context(context, entity_key, record_id, action,
                                                record_service=record_service)
        result: Any
        if record_service is not None and hasattr(record_service, "submit_form"):
            kwargs: dict[str, Any] = {
                "actor": actor,
                "request_id": context.get("request_id"),
                "idempotency_key": idem,
            }
            if mode == "update" and record_id:
                kwargs["record_id"] = str(record_id)
            if action.get("form_key"):
                kwargs["form_key"] = action.get("form_key")
            result = record_service.submit_form(entity_key, fields, **kwargs)
            if inspect.isawaitable(result):
                result = await result
        else:
            if adapter is None or actx is None:
                raise ValueError("no adapter available for record action")
            table_ref = self._table_ref_for(entity_key, context, action)
            if table_ref is None:
                raise ValueError(f"no table ref configured for entity '{entity_key}'")
            if mode == "create":
                record = await adapter.create_record(actx, table_ref, fields)
                rec_dict = _record_dict(record)
                result = {"record_id": rec_dict.get("record_id"), "record": rec_dict,
                          "fields": fields}
            else:
                if record_id is None or str(record_id).strip() == "":
                    raise ValueError("update_record requires record_id")
                record = await adapter.update_record(actx, table_ref, str(record_id), fields)
                rec_dict = _record_dict(record)
                result = {"record_id": rec_dict.get("record_id"), "record": rec_dict,
                          "fields": fields}
        if mode == "create":
            created_id = None
            if isinstance(result, Mapping):
                created_id = result.get("record_id")
                if created_id is None and isinstance(result.get("record"), Mapping):
                    created_id = result["record"].get("record_id")
            if created_id is not None:
                undo_adapter = adapter or getattr(record_service, "adapter", None)
                undo_actx = actx or getattr(record_service, "ctx", None)
                undo_table = self._table_ref_for(entity_key, context, action)
                if undo_adapter is not None and undo_actx is not None and undo_table is not None:
                    self._register_undo(
                        context,
                        self._delete_undo(undo_adapter, undo_actx, undo_table, created_id),
                    )
        elif previous is not None:
            prev_adapter, prev_actx, prev_table, prev_fields = previous
            self._register_undo(context, self._restore_undo(
                prev_adapter, prev_actx, prev_table, record_id, prev_fields,
                list(fields.keys())))
        return result

    async def _transition(self, entity: Any, record_id: Any, action_name: str,
                          payload: dict[str, Any], context: Mapping[str, Any],
                          action: Mapping[str, Any]) -> Any:
        entity_key = str(entity or "").strip()
        if not entity_key:
            raise ValueError("transition_state requires an entity")
        if record_id is None or str(record_id).strip() == "":
            raise ValueError("transition_state requires record_id")
        record_service = self.record_service
        previous = await self._undo_context(context, entity_key, record_id, action,
                                            record_service=record_service)
        result: Any
        if record_service is not None and hasattr(record_service, "action"):
            result = record_service.action(
                entity_key, str(record_id), action_name, payload=payload,
                actor=context.get("actor"), context=context.get("payload"),
                request_id=context.get("request_id"),
                idempotency_key=action.get("idempotency_key") or context.get("dedupe_key"),
            )
            if inspect.isawaitable(result):
                result = await result
        else:
            adapter = context.get("adapter")
            actx = context.get("adapter_ctx")
            if adapter is None or actx is None:
                raise ValueError("no adapter available for transition action")
            table_ref = self._table_ref_for(entity_key, context, action)
            if table_ref is None:
                raise ValueError(f"no table ref configured for entity '{entity_key}'")
            target_state = action.get("to") or action.get("target_state") or action.get("status")
            update_fields = dict(payload)
            if target_state is not None:
                update_fields["status"] = _resolve_value(target_state, context)
            elif "status" not in update_fields:
                update_fields["status"] = action_name
            record = await adapter.update_record(actx, table_ref, str(record_id), update_fields)
            rec_dict = _record_dict(record)
            result = {"record_id": rec_dict.get("record_id"), "record": rec_dict,
                      "from_state": None, "to_state": update_fields.get("status")}
        if previous is not None:
            prev_adapter, prev_actx, prev_table, prev_fields = previous
            keys = sorted(set(payload.keys()) | {"status"})
            self._register_undo(context, self._restore_undo(
                prev_adapter, prev_actx, prev_table, record_id, prev_fields, keys))
        return result

    async def _notify_action(self, action: dict[str, Any], context: dict[str, Any]) -> Any:
        notification = self._get_notification(context)
        if notification is None:
            return {"status": "skipped", "reason": "notification service unavailable"}
        rule = context.get("rule") or {}
        raw_recipients = (action.get("recipients") or action.get("to") or action.get("recipient")
                          or action.get("recipient_ids") or action.get("roles")
                          or rule.get("notify_roles") or rule.get("recipients"))
        if raw_recipients is None:
            payload = context.get("payload") or {}
            raw_recipients = payload.get("recipients") or payload.get("notify_roles")
        recipients = await self._resolve_recipients(raw_recipients, context)
        if not recipients:
            return {"status": "skipped", "reason": "no recipients"}
        payload = dict(context.get("payload") or {})
        variables = {
            **payload,
            "rule_key": context.get("rule_key"),
            "rule_name": context.get("rule_name"),
            "entity": context.get("entity"),
            "record_id": context.get("record_id"),
            "object_id": context.get("object_id"),
            "date": context.get("date"),
            "now": context.get("now"),
        }
        if isinstance(action.get("variables"), Mapping):
            variables.update(_resolve_values(dict(action["variables"]), context))
        title = _resolve_value(action.get("title") or rule.get("name") or context.get("rule_key"), context)
        body = _resolve_value(
            action.get("body") or action.get("detail") or action.get("message")
            or rule.get("description") or f"规则 {context.get('rule_key')} 触发", context
        )
        template_code = action.get("template_code") or rule.get("template_code")
        template = None
        if not template_code or isinstance(action.get("template"), Mapping):
            template = action.get("template") if isinstance(action.get("template"), Mapping) else {
                "template_code": template_code or context.get("rule_key"),
                "title_template": str(title),
                "body_template": str(body),
            }
            if template_code:
                template["template_code"] = template_code
        channel = action.get("channel") or rule.get("channel") or "card"
        fallback_channel = action.get("fallback_channel") or rule.get("fallback_channel") or "inapp"
        mandatory = bool(action.get("mandatory", rule.get("mandatory", False)))
        scheduled_at = action.get("scheduled_at")
        if isinstance(scheduled_at, str) and scheduled_at.startswith("$"):
            scheduled_at = _resolve_value(scheduled_at, context)
        notify_key = f"{context.get('dedupe_key')}:notify:{context.get('action_index', 0)}"
        kwargs: dict[str, Any] = {
            "rule_node": str(context.get("rule_key") or "automation"),
            "recipients": recipients,
            "variables": variables,
            "object_ref": context.get("object_id") or context.get("record_id"),
            "notify_type": "notify",
            "channel": str(channel),
            "fallback_channel": str(fallback_channel) if fallback_channel else None,
            "mandatory": mandatory,
            "scheduled_at": scheduled_at,
            "now": context.get("now_dt"),
            "dedupe_key": notify_key,
            "payload": {"rule_key": context.get("rule_key"), "entity": context.get("entity"),
                        "action_index": context.get("action_index", 0)},
        }
        if template is not None:
            kwargs["template"] = template
        else:
            kwargs["template_code"] = str(template_code)
        result = await notification.resolve_recipients(**kwargs)
        return {"status": "ok", "notified": result.get("count", 0),
                "records": [r.get("record_id") for r in result.get("records") or []]}

    async def _resolve_recipients(self, raw: Any, context: Mapping[str, Any]) -> list[str]:
        if raw is None:
            return []
        if isinstance(raw, (str, int)):
            items: list[Any] = [raw]
        elif isinstance(raw, Mapping):
            items = [raw]
        elif isinstance(raw, (list, tuple, set)):
            items = list(raw)
        else:
            items = [raw]
        adapter = context.get("adapter")
        actx = context.get("adapter_ctx")
        resolved: list[str] = []
        seen: set[str] = set()
        users_cache: list[dict[str, Any]] | None = None
        for item in items:
            if item is None:
                continue
            if isinstance(item, Mapping):
                uid = item.get("user_id") or item.get("recipient_id") or item.get("id")
                if uid is not None and str(uid) not in seen:
                    seen.add(str(uid)); resolved.append(str(uid))
                continue
            token = str(item).strip()
            if not token:
                continue
            uid_found = token
            if adapter is not None and actx is not None and hasattr(adapter, "get_user"):
                try:
                    await adapter.get_user(actx, token)
                except Exception:
                    # not a direct user id: try role expansion
                    if users_cache is None:
                        try:
                            users_cache = await adapter.list_users(actx)
                        except Exception:
                            users_cache = []
                    matched: list[str] = []
                    for user in users_cache or []:
                        if not isinstance(user, Mapping):
                            continue
                        if str(user.get("status", "active")) != "active":
                            continue
                        roles = user.get("roles") or user.get("role_codes") or []
                        if isinstance(roles, str):
                            roles = [part.strip() for part in roles.split(",") if part.strip()]
                        if token in [str(r) for r in roles]:
                            uid = user.get("user_id") or user.get("id")
                            if uid is not None:
                                matched.append(str(uid))
                    if matched:
                        for uid in matched:
                            if uid not in seen:
                                seen.add(uid); resolved.append(uid)
                        continue
                    # unknown token: treat as raw user id so notification outbox still records it
                    uid_found = token
            if uid_found not in seen:
                seen.add(uid_found); resolved.append(uid_found)
        return resolved

    async def _admin_recipients(self, context: Mapping[str, Any]) -> list[str]:
        adapter = context.get("adapter")
        actx = context.get("adapter_ctx")
        if adapter is None or actx is None:
            return []
        try:
            users = await adapter.list_users(actx)
        except Exception:
            return []
        admins: list[str] = []
        for user in users or []:
            if not isinstance(user, Mapping):
                continue
            if str(user.get("status", "active")) != "active":
                continue
            roles = user.get("roles") or user.get("role_codes") or []
            if isinstance(roles, str):
                roles = [part.strip() for part in roles.split(",") if part.strip()]
            if set(roles) & {"tenant_admin", "platform_admin", "admin"}:
                uid = user.get("user_id") or user.get("id")
                if uid is not None:
                    admins.append(str(uid))
        return admins or ["u001"]

    async def _dead_letter_alert(self, context: Mapping[str, Any], run: Mapping[str, Any]) -> None:
        notification = self._get_notification(context)
        if notification is None:
            return
        recipients = await self._admin_recipients(context)
        if not recipients:
            return
        try:
            await notification.resolve_recipients(
                "automation_dead_letter", recipients, mandatory=True,
                variables={"rule_key": run.get("rule_key"), "error": run.get("error") or "",
                           "dedupe_key": run.get("dedupe_key")},
                template={
                    "template_code": "automation_dead_letter",
                    "title_template": "自动化规则执行失败告警",
                    "body_template": f"规则 {run.get('rule_key')} 执行失败并进入死信: {run.get('error')}",
                },
                object_ref=run.get("dedupe_key"), notify_type="dead_letter",
                channel="inapp", fallback_channel="email", now=context.get("now_dt"),
                dedupe_key=f"{run.get('dedupe_key')}:dead_alert",
            )
        except Exception:
            logger.warning("automation dead-letter alert failed for %s", run.get("rule_key"),
                           exc_info=True)

    # -- event context ---------------------------------------------------
    def _build_context(self, *, rule: Mapping[str, Any], rule_key: str, event_id: str,
                       event_type: str, entity: str | None, action_name: str | None,
                       object_id: str, object_data: Mapping[str, Any], payload: Mapping[str, Any],
                       date_str: str, now_dt: datetime, dedupe_key: str,
                       tenant: Any, binding: Any, adapter: PlatformAdapter | None,
                       ctx: AdapterContext | None, table_refs: Mapping[str, Any],
                       extra_event: Mapping[str, Any] | None = None) -> dict[str, Any]:
        event_ctx = {
            "event_id": event_id, "event_type": event_type, "type": event_type, "name": event_type,
            "entity": entity, "action": action_name, "record_id": object_id, "object_id": object_id,
            "date": date_str, "payload": dict(payload), "record": dict(object_data),
            **{k: v for k, v in payload.items()
               if k not in ("event_id", "event_type", "type", "name", "payload")},
        }
        if extra_event:
            event_ctx.update(extra_event)
        payload_actor = payload.get("actor") if isinstance(payload, Mapping) else None
        if isinstance(payload_actor, Mapping):
            actor: Any = dict(payload_actor)
            actor.setdefault("id", payload.get("actor_id") or payload.get("user_id") or "system")
            actor.setdefault("roles", payload.get("roles") or [])
        else:
            actor = {"id": str(payload_actor or payload.get("actor_id") or payload.get("user_id")
                               or "system"),
                     "roles": payload.get("roles") or [], "actor_type": "system"}
        context: dict[str, Any] = {
            "event": event_ctx,
            "event_id": event_id, "event_type": event_type,
            "payload": dict(payload), "data": dict(payload), "context": dict(payload),
            "rule": dict(rule), "rule_key": rule_key, "rule_name": rule.get("name") or rule_key,
            "entity": entity, "action": action_name,
            "record_id": object_id, "object_id": object_id,
            "object": dict(object_data), "record": dict(object_data),
            "tenant": tenant, "tenant_id": _tenant_id(tenant), "binding": binding,
            "now": _iso(now_dt), "now_dt": now_dt, "date": date_str,
            "dedupe_key": dedupe_key,
            "adapter": adapter, "ctx": ctx, "adapter_ctx": ctx,
            "table_refs": dict(table_refs),
            "actor": actor,
            "request_id": getattr(ctx, "request_id", None) if ctx is not None else None,
            "variables": {**dict(payload), "rule_key": rule_key, "date": date_str,
                          "record_id": object_id, "object_id": object_id},
        }
        return context

    @staticmethod
    def _owner_for_rule(rule: Mapping[str, Any], capabilities: Mapping[str, Any] | None) -> str:
        validate_trigger_owner(rule)
        explicit = rule.get("trigger_owner")
        if explicit is None and isinstance(rule.get("config"), Mapping):
            explicit = rule["config"].get("trigger_owner")
        if explicit is not None:
            if str(explicit) not in TRIGGER_OWNERS:
                raise AppError(ErrorCode.VALIDATION_ERROR, f"invalid trigger_owner: {explicit!r}", 422)
            return str(explicit)
        if capabilities is not None:
            return decide_trigger_owner(rule, capabilities)
        return "service"

    @staticmethod
    def _trigger_of(rule: Mapping[str, Any]) -> dict[str, Any]:
        trigger = rule.get("trigger")
        if isinstance(trigger, Mapping):
            return dict(trigger)
        if isinstance(trigger, str):
            text = trigger.strip()
            if text.lower() in ("schedule", "cron", "timer", "scan"):
                return {"type": text.lower()}
            if text:
                return {"type": "event", "event": text}
        return {}

    @staticmethod
    def _rule_matches_event(rule: Mapping[str, Any], event_type: str, entity: str | None,
                            action_name: str | None) -> bool:
        trigger = AutomationEngine._trigger_of(rule)
        ttype = str(trigger.get("type") or "").strip().lower()
        if ttype in ("schedule", "cron", "timer", "scan"):
            return False
        if ttype not in ("", "event", "callback", "webhook", "trigger"):
            return False
        tevent = trigger.get("event", trigger.get("on", trigger.get("name", trigger.get("match"))))
        tentity = trigger.get("entity")
        taction = trigger.get("action") or trigger.get("event_action")
        if isinstance(tevent, Mapping):
            tentity = tentity or tevent.get("entity")
            taction = taction or tevent.get("action")
            tevent = tevent.get("event") or tevent.get("name")
        if tentity:
            if entity is None:
                if not (event_type and _norm_event(event_type).split(".", 1)[0] == _norm_token(tentity)):
                    return False
            elif _norm_token(entity) != _norm_token(tentity):
                return False
        if taction and (action_name is None or _norm_token(action_name) != _norm_token(taction)):
            return False
        if tevent:
            return _event_matches(tevent, event_type, entity, action_name)
        return bool(tentity or taction or not trigger)

    # -- event handling --------------------------------------------------
    async def handle_event(self, event: CallbackEvent | Mapping[str, Any], tenant: Any = None,
                           binding: Any = None, definitions: Any = None,
                           adapter: PlatformAdapter | None = None,
                           ctx: AdapterContext | None = None, *, now: Any = None) -> dict[str, Any]:
        adapter = adapter or self.adapter
        ctx = ctx or self.ctx
        if definitions is None:
            definitions = self.definitions
        now_dt = _now_aware(now)
        event_id, event_type, payload = self._unpack_event(event)
        entity = payload.get("entity") or payload.get("entity_key")
        action_name = payload.get("action") or payload.get("event_action")
        if not event_type and entity and action_name:
            event_type = f"{entity}.{action_name}"
        if not entity and event_type and "." in event_type:
            entity = event_type.split(".", 1)[0]
        if not action_name and event_type and "." in event_type:
            action_name = event_type.split(".", 1)[1]
        record_obj = payload.get("record") or payload.get("after")
        object_data: dict[str, Any] = dict(record_obj) if isinstance(record_obj, Mapping) else {}
        object_id = (payload.get("record_id") or payload.get("object_id")
                     or payload.get("business_id") or payload.get("id"))
        if object_id is None:
            object_id = object_data.get("record_id") or object_data.get("id")
        object_id_str = str(object_id) if object_id is not None else "global"
        if not object_data:
            object_data = dict(payload)
        if not event_id:
            event_id = f"{event_type}:{object_id_str}"
        tz_name = getattr(tenant, "timezone", None)
        date_str = str(payload.get("date") or object_data.get("date")
                       or tenant_date_str(now_dt, tz_name))
        event_type_norm = _norm_event(event_type or f"{entity}.{action_name}" if
                                      (entity and action_name) else event_type or "event")

        rules = normalize_definitions(definitions)
        matched_count = 0
        results: list[dict[str, Any]] = []
        skipped_platform = 0
        skipped_disabled = 0
        duplicates = 0
        executed = 0
        dead = 0
        errors = 0
        capabilities = self.capability_levels
        if capabilities is None and isinstance(binding, Mapping):
            capabilities = binding.get("capability_levels") or binding.get("capabilities")
        merged_refs = self._merged_table_refs(binding)
        disabled_overrides = self._disabled_rule_overrides(tenant, binding)

        for idx, rule in enumerate(rules):
            rule_key = str(rule.get("key") or rule.get("rule_key") or rule.get("id") or f"rule_{idx + 1}")
            try:
                owner = self._owner_for_rule(rule, capabilities)
            except AppError as exc:
                errors += 1
                results.append({"rule_key": rule_key, "status": "error", "error": f"{exc.code}: {exc.message}"})
                continue
            if owner == "platform":
                skipped_platform += 1
                results.append({"rule_key": rule_key, "status": "skipped",
                                "reason": "platform_owned", "trigger_owner": owner})
                continue
            if rule_key in disabled_overrides or rule.get("enabled") is False or \
                    str(rule.get("status") or "").lower() in ("disabled", "inactive"):
                skipped_disabled += 1
                results.append({"rule_key": rule_key, "status": "skipped", "reason": "disabled"})
                continue
            if not self._rule_matches_event(rule, event_type, entity, action_name):
                continue
            matched_count += 1
            dedupe_key = (f"tenant:{_tenant_id(tenant)}:rule:{rule_key}:object:{object_id_str}"
                          f":date:{date_str}:type:{event_type_norm}")
            prior = self._lookup_run(dedupe_key)
            if prior is not None:
                duplicates += 1
                results.append({"rule_key": rule_key, "status": "skipped", "reason": "duplicate",
                                "duplicate": True, "dedupe_key": dedupe_key,
                                "prior_status": prior.get("status")})
                continue
            actions = rule.get("actions") if isinstance(rule.get("actions"), list) else []
            if not actions:
                results.append({"rule_key": rule_key, "status": "skipped", "reason": "no actions",
                                "dedupe_key": dedupe_key})
                continue
            rule_refs = self._merged_table_refs(binding, rule)
            context = self._build_context(
                rule=rule, rule_key=rule_key, event_id=str(event_id), event_type=event_type,
                entity=entity, action_name=action_name, object_id=object_id_str,
                object_data=object_data, payload=payload, date_str=date_str, now_dt=now_dt,
                dedupe_key=dedupe_key, tenant=tenant, binding=binding, adapter=adapter, ctx=ctx,
                table_refs=rule_refs,
            )
            if not self._reserve_run(
                dedupe_key, tenant=tenant, rule_key=rule_key,
                job_key=f"automation:event:{rule_key}", event_id=str(event_id),
                event_type=event_type, object_id=object_id_str,
            ):
                duplicates += 1
                results.append({"rule_key": rule_key, "status": "skipped", "reason": "duplicate",
                                "duplicate": True, "dedupe_key": dedupe_key})
                continue
            started_at = _now_aware(None)
            try:
                status, action_results, error, attempts = await self._run_actions(actions, context)
            except BaseException:
                self._release_run(dedupe_key)
                raise
            finished_at = _now_aware(None)
            run = {
                "run_id": uuid4().hex,
                "job_key": f"automation:event:{rule_key}",
                "rule_key": rule_key, "dedupe_key": dedupe_key, "event_id": str(event_id),
                "event_type": event_type, "object_id": object_id_str,
                "tenant_id": tenant, "status": status, "attempts": attempts,
                "actions": action_results, "error": error, "alert_flag": status == "dead",
                "started_at": _iso(started_at), "finished_at": _iso(finished_at),
                "started_at_dt": started_at, "finished_at_dt": finished_at,
            }
            self._store_run(run)
            entry = {
                "rule_key": rule_key, "name": rule.get("name"), "status": status,
                "dedupe_key": dedupe_key, "attempts": attempts, "actions": action_results,
                "error": error, "alert_flag": status == "dead",
            }
            if status == "succeeded":
                executed += 1
            else:
                dead += 1
                errors += 1
                await self._dead_letter_alert(context, run)
            results.append(entry)

        return {
            "event_id": str(event_id), "event_type": event_type,
            "matched": matched_count, "executed": executed, "succeeded": executed,
            "failed": dead, "dead": dead, "errors": errors,
            "skipped": skipped_platform + skipped_disabled + duplicates,
            "skipped_platform": skipped_platform, "duplicates": duplicates,
            "results": results,
        }

    @staticmethod
    def _unpack_event(event: Any) -> tuple[str | None, str, dict[str, Any]]:
        if isinstance(event, CallbackEvent):
            return event.event_id, str(event.event_type or ""), dict(event.payload or {})
        if not isinstance(event, Mapping):
            raise AppError(ErrorCode.VALIDATION_ERROR, "event must be a CallbackEvent or mapping", 422)
        payload: dict[str, Any] = {}
        raw_event = event.get("event")
        inner: Mapping[str, Any] | None = None
        if isinstance(raw_event, Mapping):
            inner = raw_event
        elif isinstance(raw_event, str) and raw_event:
            pass
        if isinstance(event.get("payload"), Mapping):
            payload.update(dict(event["payload"]))
        if inner is not None:
            if isinstance(inner.get("payload"), Mapping):
                payload = {**dict(inner["payload"]), **payload}
            for key, value in inner.items():
                if key not in ("payload", "event_type", "type", "event_id", "id", "name"):
                    payload.setdefault(key, value)
        for key, value in event.items():
            if key in ("payload", "event_type", "type", "event", "name", "event_id", "id"):
                continue
            payload.setdefault(key, value)
        event_type = (event.get("event_type") or event.get("type")
                      or (raw_event if isinstance(raw_event, str) and raw_event else None)
                      or event.get("name")
                      or (inner.get("event_type") or inner.get("type") if inner else None)
                      or payload.get("event_type") or "")
        event_id = event.get("event_id") or event.get("id") or (
            inner.get("event_id") if inner else None) or payload.get("event_id")
        return (str(event_id) if event_id is not None else None, str(event_type or ""), payload)

    async def handle_callback(self, event: Any, tenant: Any = None, binding: Any = None,
                              definitions: Any = None, adapter: PlatformAdapter | None = None,
                              ctx: AdapterContext | None = None, *, now: Any = None) -> dict[str, Any]:
        route = resolve_callback_route(event)
        if route["kind"] == "approval_callback" and self.approval_service is not None:
            return await route_callback_event(
                event, tenant, binding, definitions, adapter, ctx,
                engine=self, approval_service=self.approval_service, now=now,
            )
        return await self.handle_event(event, tenant, binding, definitions, adapter, ctx, now=now)

    # -- scheduled scans -------------------------------------------------
    def register_scan_handler(self, scan_type: str, handler: Callable) -> None:
        self.scan_handlers[str(scan_type)] = handler

    def _scan_lock_key(self, tenant: Any, rule_key: str) -> str:
        return f"scan:{_tenant_id(tenant)}:{rule_key}"

    @staticmethod
    def _cron_matches(expr: str, dt: datetime) -> bool:
        parts = str(expr or "").strip().split()
        if len(parts) != 5:
            return False
        try:
            minute, hour, dom, month, dow = parts
            if not AutomationEngine._cron_field_matches(minute, dt.minute, 0, 59):
                return False
            if not AutomationEngine._cron_field_matches(hour, dt.hour, 0, 23):
                return False
            if not AutomationEngine._cron_field_matches(month, dt.month, 1, 12):
                return False
            dom_restricted = dom.strip() not in ("*", "?")
            dow_restricted = dow.strip() not in ("*", "?")
            dom_ok = AutomationEngine._cron_field_matches(dom, dt.day, 1, 31)
            dow_ok = AutomationEngine._cron_field_matches(dow, (dt.weekday() + 1) % 7, 0, 6)
            # Standard cron: when both day-of-month and day-of-week are restricted,
            # a day matches if either does.
            if dom_restricted and dow_restricted:
                return dom_ok or dow_ok
            return dom_ok and dow_ok
        except Exception:
            return False

    @staticmethod
    def _cron_field_matches(field: str, value: int, low: int, high: int) -> bool:
        field = field.strip()
        if field in ("*", "?"):
            return True
        for part in field.split(","):
            part = part.strip()
            if not part:
                continue
            step = 1
            if "/" in part:
                part, step_text = part.split("/", 1)
                step = int(step_text)
                if step <= 0:
                    raise ValueError("invalid cron step")
            if part in ("*", "?"):
                start, end = low, high
            elif "-" in part:
                a, b = part.split("-", 1)
                start, end = int(a), int(b)
            else:
                start = end = int(part)
            if start <= value <= end and (value - start) % max(1, step) == 0:
                return True
            if low == 0 and high == 6 and value == 0 and (start == 7 or end == 7):
                if start <= 7 <= end and (7 - start) % max(1, step) == 0:
                    return True
        return False

    def _scan_type_for(self, rule: Mapping[str, Any], trigger: Mapping[str, Any],
                       actions: list[Any]) -> str:
        explicit = (trigger.get("scan_type") or trigger.get("scan") or trigger.get("definition")
                    or rule.get("scan_type") or rule.get("scan"))
        if explicit:
            return str(explicit)
        for action in actions:
            if not isinstance(action, Mapping):
                continue
            atype = str(action.get("type") or "").lower()
            if atype in ("scan_overdue", "scan_due", "scan"):
                st = action.get("scan_type") or action.get("scan")
                if st:
                    return str(st)
        text = " ".join(str(x or "") for x in (
            rule.get("key") or rule.get("rule_key"), rule.get("name"),
            trigger.get("entity"), rule.get("entity"), trigger.get("name"))).lower()
        if "purchase" in text or "采购" in text:
            return "purchase_due"
        if "delivery" in text or "交付" in text or "交期" in text:
            return "delivery_due"
        if "retention" in text or "留存" in text or "cleanup" in text or "清理" in text:
            return "retention_due"
        if "clock" in text or "考勤" in text or "打卡" in text:
            return "no_clock_in"
        if "approval" in text or "审批" in text:
            return "approval_timeout"
        if "task" in text or "任务" in text:
            return "task_overdue"
        return "generic"

    async def scan_due(self, tenant: Any = None, binding: Any = None, definitions: Any = None,
                       adapter: PlatformAdapter | None = None,
                       ctx: AdapterContext | None = None, *,
                       now: Any = None, cursor: Mapping[str, Any] | None = None) -> dict[str, Any]:
        adapter = adapter or self.adapter
        ctx = ctx or self.ctx
        if definitions is None:
            definitions = self.definitions
        now_dt = _now_aware(now)
        tz_name = getattr(tenant, "timezone", None)
        local_now = to_tenant_local(now_dt, tz_name)
        date_str = local_now.strftime("%Y-%m-%d")
        incoming_cursor = dict(cursor) if isinstance(cursor, Mapping) else {}
        cursor_out: dict[str, Any] = dict(incoming_cursor)
        rules = normalize_definitions(definitions)
        disabled_overrides = self._disabled_rule_overrides(tenant, binding)
        capabilities = self.capability_levels
        if capabilities is None and isinstance(binding, Mapping):
            capabilities = binding.get("capability_levels") or binding.get("capabilities")

        executed = 0
        skipped = 0
        errors = 0
        results: list[dict[str, Any]] = []
        approval_scan_done = False

        for idx, rule in enumerate(rules):
            rule_key = str(rule.get("key") or rule.get("rule_key") or rule.get("id") or f"rule_{idx + 1}")
            trigger = self._trigger_of(rule)
            ttype = str(trigger.get("type") or "").strip().lower()
            has_schedule_hint = any(k in trigger for k in (
                "cron", "schedule", "every_minutes", "interval_minutes",
                "schedule_interval_min", "scan_type", "scan"))
            if ttype not in ("schedule", "cron", "timer", "scan") and not has_schedule_hint:
                continue
            try:
                owner = self._owner_for_rule(rule, capabilities)
            except AppError as exc:
                errors += 1
                results.append({"rule_key": rule_key, "status": "error",
                                "error": f"{exc.code}: {exc.message}"})
                continue
            if owner == "platform":
                skipped += 1
                results.append({"rule_key": rule_key, "status": "skipped",
                                "reason": "platform_owned", "trigger_owner": owner})
                continue
            if rule_key in disabled_overrides or rule.get("enabled") is False or \
                    str(rule.get("status") or "").lower() in ("disabled", "inactive"):
                skipped += 1
                results.append({"rule_key": rule_key, "status": "skipped", "reason": "disabled"})
                continue

            lock_key = self._scan_lock_key(tenant, rule_key)
            state = self._scan_state.setdefault(lock_key, {})
            lock_until = self._locks.get(lock_key) or state.get("lock_until")
            if isinstance(lock_until, datetime) and lock_until > now_dt:
                skipped += 1
                results.append({"rule_key": rule_key, "status": "skipped", "reason": "locked"})
                continue

            cron = trigger.get("cron") or trigger.get("schedule")
            if isinstance(cron, str) and cron.strip() and not self._cron_matches(cron, local_now):
                skipped += 1
                results.append({"rule_key": rule_key, "status": "skipped", "reason": "not_due"})
                continue

            last_run = self._scan_last_run(lock_key, rule_key, incoming_cursor, state)
            interval_minutes = None
            for key in ("interval_minutes", "every_minutes", "scan_interval_minutes",
                        "schedule_interval_min"):
                if trigger.get(key) is not None:
                    try:
                        interval_minutes = float(trigger[key])
                    except (TypeError, ValueError):
                        interval_minutes = None
                    break
            if interval_minutes is None:
                interval_minutes = self.default_scan_interval_minutes
            if last_run is not None:
                delta = (now_dt - last_run).total_seconds()
                if isinstance(cron, str) and cron.strip():
                    if delta < 59:
                        skipped += 1
                        results.append({"rule_key": rule_key, "status": "skipped",
                                        "reason": "already_ran_this_minute"})
                        continue
                elif delta < interval_minutes * 60:
                    skipped += 1
                    results.append({"rule_key": rule_key, "status": "skipped",
                                    "reason": "interval_not_elapsed", "cursor": _iso(last_run)})
                    continue

            self._locks[lock_key] = now_dt + timedelta(seconds=self.lock_ttl_seconds)
            state["lock_until"] = self._locks[lock_key]
            try:
                actions = rule.get("actions") if isinstance(rule.get("actions"), list) else []
                scan_type = self._scan_type_for(rule, trigger, actions)
                entity = trigger.get("entity") or rule.get("entity")
                rule_refs = self._merged_table_refs(binding, rule)
                rule_executed = 0
                rule_skipped = 0
                rule_errors = 0

                if scan_type == "approval_timeout" and not approval_scan_done:
                    approval_service = self.approval_service
                    if approval_service is None:
                        approval_service = self._build_approval_service(adapter, ctx, rule_refs)
                    if approval_service is not None:
                        approval_scan_done = True
                        try:
                            approval_result = await approval_service.check_timeout(now_dt)
                            produced = len(approval_result.get("reminded") or []) + \
                                len(approval_result.get("escalated") or [])
                            executed += produced
                            rule_executed += produced
                            results.append({"rule_key": rule_key, "scan_type": scan_type,
                                            "status": "succeeded", "approval_result": approval_result,
                                            "produced": produced})
                        except Exception as exc:
                            errors += 1
                            rule_errors += 1
                            results.append({"rule_key": rule_key, "scan_type": scan_type,
                                            "status": "error", "error": f"{type(exc).__name__}: {exc}"})
                        cursor_out[rule_key] = _iso(now_dt)
                        state["last_run_at"] = now_dt
                        continue

                objects: list[dict[str, Any]] | None
                custom = self.scan_handlers.get(scan_type) or self.scan_handlers.get(str(trigger.get("scan_type") or ""))
                if custom is not None:
                    objects = await self._call_scan_handler(
                        custom, rule=rule, trigger=trigger, adapter=adapter, ctx=ctx,
                        tenant=tenant, binding=binding, now=now_dt, scan_type=scan_type,
                    )
                else:
                    objects = await self._collect_due_objects(
                        scan_type, rule, trigger, actions, adapter, ctx, local_now, rule_refs,
                    )
                if objects is None:
                    object_id = str(trigger.get("object_id") or rule.get("object_id") or "scan")
                    objects = [{"object_id": object_id,
                                "record": dict(trigger.get("record") or {}),
                                "entity": entity}]
                if not objects:
                    skipped += 1
                    results.append({"rule_key": rule_key, "scan_type": scan_type,
                                    "status": "skipped", "reason": "no_due_objects"})
                    state["last_run_at"] = now_dt
                    cursor_out[rule_key] = _iso(now_dt)
                    continue
                if not actions:
                    skipped += 1
                    results.append({"rule_key": rule_key, "scan_type": scan_type,
                                    "status": "skipped", "reason": "no_actions"})
                    state["last_run_at"] = now_dt
                    cursor_out[rule_key] = _iso(now_dt)
                    continue

                for obj in objects:
                    object_id = str(obj.get("object_id") or obj.get("record_id") or "scan")
                    record_data = obj.get("record") or {}
                    if not isinstance(record_data, Mapping):
                        record_data = {}
                    obj_entity = obj.get("entity") or entity
                    dedupe_key = (f"tenant:{_tenant_id(tenant)}:rule:{rule_key}:object:{object_id}"
                                  f":date:{date_str}:type:{scan_type or 'schedule'}")
                    prior = self._lookup_run(dedupe_key)
                    if prior is not None:
                        rule_skipped += 1
                        results.append({"rule_key": rule_key, "object_id": object_id,
                                        "dedupe_key": dedupe_key, "status": "skipped",
                                        "reason": "duplicate"})
                        continue
                    scan_payload = {
                        "entity": obj_entity, "record_id": object_id, "object_id": object_id,
                        "record": dict(record_data), "date": date_str,
                        "scan_type": scan_type, "due_date": obj.get("due_date"),
                    }
                    context = self._build_context(
                        rule=rule, rule_key=rule_key,
                        event_id=f"scan:{rule_key}:{object_id}:{date_str}",
                        event_type=f"{obj_entity or 'scan'}.{scan_type}",
                        entity=obj_entity, action_name=scan_type, object_id=object_id,
                        object_data=record_data, payload=scan_payload, date_str=date_str,
                        now_dt=now_dt, dedupe_key=dedupe_key, tenant=tenant, binding=binding,
                        adapter=adapter, ctx=ctx, table_refs=rule_refs,
                        extra_event={"scan_type": scan_type, "due_date": obj.get("due_date")},
                    )
                    if not self._reserve_run(
                        dedupe_key, tenant=tenant, rule_key=rule_key,
                        job_key=f"scan:automation:{rule_key}:tenant:{_tenant_id(tenant)}",
                        event_id=f"scan:{rule_key}:{object_id}:{date_str}",
                        event_type=f"{obj_entity or 'scan'}.{scan_type}",
                        object_id=object_id, scan_type=scan_type,
                        cursor={rule_key: _iso(now_dt)},
                    ):
                        rule_skipped += 1
                        results.append({"rule_key": rule_key, "object_id": object_id,
                                        "dedupe_key": dedupe_key, "status": "skipped",
                                        "reason": "duplicate"})
                        continue
                    started_at = _now_aware(None)
                    try:
                        status, action_results, error, attempts = await self._run_actions(actions, context)
                    except BaseException:
                        self._release_run(dedupe_key)
                        raise
                    finished_at = _now_aware(None)
                    run = {
                        "run_id": uuid4().hex,
                        "job_key": f"scan:automation:{rule_key}:tenant:{_tenant_id(tenant)}",
                        "rule_key": rule_key, "dedupe_key": dedupe_key,
                        "event_id": f"scan:{rule_key}:{object_id}:{date_str}",
                        "event_type": f"{obj_entity or 'scan'}.{scan_type}",
                        "object_id": object_id, "scan_type": scan_type,
                        "tenant_id": tenant, "status": status, "attempts": attempts,
                        "actions": action_results, "error": error, "alert_flag": status == "dead",
                        "cursor": {rule_key: _iso(now_dt)},
                        "started_at": _iso(started_at), "finished_at": _iso(finished_at),
                        "started_at_dt": started_at, "finished_at_dt": finished_at,
                    }
                    self._store_run(run)
                    entry = {
                        "rule_key": rule_key, "object_id": object_id, "scan_type": scan_type,
                        "dedupe_key": dedupe_key, "status": status, "attempts": attempts,
                        "actions": action_results, "error": error, "alert_flag": status == "dead",
                    }
                    results.append(entry)
                    if status == "succeeded":
                        executed += 1
                        rule_executed += 1
                    else:
                        errors += 1
                        rule_errors += 1
                        await self._dead_letter_alert(context, run)

                skipped += rule_skipped
                state["last_run_at"] = now_dt
                cursor_out[rule_key] = _iso(now_dt)
            except Exception as exc:
                errors += 1
                results.append({"rule_key": rule_key, "status": "error",
                                "error": f"{type(exc).__name__}: {exc}"})
            finally:
                self._locks.pop(lock_key, None)
                state["lock_until"] = None

        return {
            "executed": executed,
            "skipped": skipped,
            "errors": errors,
            "cursor": cursor_out,
            "results": results,
        }

    def _scan_last_run(self, lock_key: str, rule_key: str,
                       incoming_cursor: Mapping[str, Any], state: Mapping[str, Any]) -> datetime | None:
        state_last = state.get("last_run_at")
        cursor_value = incoming_cursor.get(rule_key)
        cursor_last = None
        if isinstance(cursor_value, Mapping):
            cursor_last = _parse_dt(cursor_value.get("last_run_at"))
        elif cursor_value is not None:
            cursor_last = _parse_dt(cursor_value)
        candidates = [dt for dt in (state_last, cursor_last) if isinstance(dt, datetime)]
        return max(candidates) if candidates else None

    def _build_approval_service(self, adapter: PlatformAdapter | None, ctx: AdapterContext | None,
                                refs: Mapping[str, Any]) -> Any:
        if adapter is None or ctx is None:
            return None
        if not any(key in refs for key in ("base_approval_record", "approval_record", "approvals", "b11")):
            return None
        from app.v1.flow.approval import ApprovalService

        notification = self.notification
        return ApprovalService(adapter, ctx, refs, notification=notification, db=self.db)

    async def _collect_due_objects(self, scan_type: str, rule: Mapping[str, Any],
                                   trigger: Mapping[str, Any], actions: list[Any],
                                   adapter: PlatformAdapter | None, ctx: AdapterContext | None,
                                   now_dt: datetime,
                                   table_refs: Mapping[str, Any]) -> list[dict[str, Any]] | None:
        entity = trigger.get("entity") or rule.get("entity")
        if not entity:
            for action in actions:
                if isinstance(action, Mapping) and action.get("entity"):
                    entity = action.get("entity")
                    break
        if adapter is None or ctx is None:
            return None
        table_ref = None
        if isinstance(table_refs, Mapping):
            for key in (str(entity) if entity else "", f"{entity}_table" if entity else "",
                        f"table:{entity}" if entity else "", f"business_{entity}" if entity else ""):
                if key and table_refs.get(key) is not None:
                    table_ref = _as_table_ref(table_refs[key])
                    if table_ref is not None:
                        break
        if table_ref is None:
            return None
        records: list[Record] = []
        cursor: str | None = None
        for _ in range(100):
            page = await adapter.list_records(
                ctx, table_ref, QuerySpec(filters={}, limit=100, cursor=cursor)
            )
            records.extend(page.items)
            cursor = page.next_cursor
            if cursor is None:
                break
        due: list[dict[str, Any]] = []
        for record in records:
            fields = dict(record.fields or {})
            if self._record_is_due(scan_type, fields, now_dt, rule, trigger):
                due.append({"object_id": record.id, "record": fields,
                            "entity": str(entity) if entity else None,
                            "record_obj": record})
        return due

    @staticmethod
    def _first_date(fields: Mapping[str, Any], keys: tuple[str, ...]) -> datetime | None:
        for key in keys:
            if key in fields and fields[key] not in (None, ""):
                dt = _parse_dt(fields[key])
                if dt is not None:
                    return dt
        return None

    def _record_is_due(self, scan_type: str, fields: Mapping[str, Any], now_dt: datetime,
                       rule: Mapping[str, Any], trigger: Mapping[str, Any]) -> bool:
        status = fields.get("status")
        record_status = fields.get("record_status")
        if any(str(s).strip().lower() in _TERMINAL_RECORD_STATUSES
               for s in (status, record_status) if s is not None):
            return False
        lead_default = 3 if scan_type in ("purchase_due", "delivery_due") else 0
        lead_raw = trigger.get("lead_days", rule.get("lead_days"))
        if lead_raw is None and isinstance(rule.get("config"), Mapping):
            lead_raw = rule["config"].get("lead_days")
        lead_days = lead_default
        if lead_raw is not None:
            try:
                lead_days = float(lead_raw)
            except (TypeError, ValueError):
                pass

        if scan_type == "no_clock_in":
            date_dt = self._first_date(fields, _CLOCK_DATE_KEYS)
            if date_dt is None or date_dt.date() != now_dt.date():
                return False
            for key in ("clock_in", "clock_in_at", "check_in", "check_in_at", "clockin",
                        "clock_in_time", "打卡时间"):
                if fields.get(key) not in (None, "", False):
                    return False
            return True
        if scan_type == "retention_due":
            expires = self._first_date(fields, (
                "retention_until", "expire_at", "expires_at", "retention_deadline", "清理日期"))
            if expires is not None:
                return expires <= now_dt
            created = _parse_dt(fields.get("created_at")) or _parse_dt(fields.get("submit_time"))
            if created is None:
                return False
            days = trigger.get("retention_days", rule.get("retention_days", 30))
            try:
                days = float(days)
            except (TypeError, ValueError):
                days = 30.0
            return created + timedelta(days=days) <= now_dt
        if scan_type == "approval_timeout":
            approval_status = fields.get("approval_status") or status
            if str(approval_status or "").lower() not in ("pending", "submitted", "待审批"):
                return False
            submitted = _parse_dt(fields.get("submitted_at") or fields.get("submitted"))
            if submitted is None:
                return False
            hours = trigger.get("timeout_hours", rule.get("timeout_hours", 24))
            try:
                hours = float(hours)
            except (TypeError, ValueError):
                hours = 24.0
            return (now_dt - submitted).total_seconds() >= hours * 3600

        if scan_type == "purchase_due":
            due = self._first_date(fields, (
                "expected_date", "expected_arrival_date", "expected_arrival", "due_date",
                "delivery_date", "plan_date", "required_date", "need_date",
                "预计到货日期", "要求到货日期", "due_at"))
            if due is None:
                return False
            return due.date() <= (now_dt + timedelta(days=lead_days)).date()
        if scan_type == "delivery_due":
            due = self._first_date(fields, (
                "delivery_date", "delivery_due", "due_date", "plan_date", "ship_date",
                "expected_date", "交付日期", "交期"))
            if due is None:
                return False
            return due.date() <= (now_dt + timedelta(days=lead_days)).date()
        if scan_type == "task_overdue":
            due = self._first_date(fields, (
                "due_date", "due_at", "deadline", "plan_end", "plan_end_date", "end_date",
                "finish_date", "截止日期", "计划结束"))
            if due is None:
                return False
            return due.date() < now_dt.date()

        due = self._first_date(fields, _DUE_KEYS)
        if due is None:
            return True
        return due <= now_dt

    async def _call_scan_handler(self, handler: Callable, **kwargs: Any) -> Any:
        try:
            signature = inspect.signature(handler)
            params = signature.parameters
            accepts_kwargs = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            if accepts_kwargs:
                result = handler(**kwargs)
            else:
                passed = {k: v for k, v in kwargs.items() if k in params}
                result = handler(**passed)
        except (TypeError, ValueError):
            result = handler(kwargs.get("rule"), kwargs.get("trigger"), kwargs.get("adapter"),
                             kwargs.get("ctx"), kwargs.get("now"))
        if inspect.isawaitable(result):
            result = await result
        return result


def _record_dict(record: Any) -> dict[str, Any]:
    fields = getattr(record, "fields", None)
    if fields is None and isinstance(record, Mapping):
        fields = record.get("fields") if isinstance(record.get("fields"), Mapping) else record
    out = dict(fields or {})
    rid = getattr(record, "id", None)
    if rid is None and isinstance(record, Mapping):
        rid = record.get("id") or record.get("record_id")
    if rid is not None:
        out["record_id"] = rid
        out["id"] = rid
    return out


def _lookup_path(data: Any, path: str) -> Any:
    current = data
    for part in path.split("."):
        if isinstance(current, Mapping) and part in current:
            current = current[part]
        elif isinstance(current, (list, tuple)) and part.isdigit() and int(part) < len(current):
            current = current[int(part)]
        else:
            return None
    return current


def _resolve_value(value: Any, context: Mapping[str, Any]) -> Any:
    if isinstance(value, str):
        if value == "$now":
            return context.get("now")
        if value == "$today":
            return context.get("date")
        if value in ("$object_id", "$record_id"):
            return context.get("object_id") or context.get("record_id")
        if value == "$event_id":
            return context.get("event_id")
        if value == "$rule_key":
            return context.get("rule_key")
        if value == "$tenant_id":
            return context.get("tenant_id")
        if value.startswith("$event.") or value.startswith("$payload.") or \
                value.startswith("$context.") or value.startswith("$data."):
            path = value.split(".", 1)[1]
            found = _lookup_path(context.get("payload") or {}, path)
            return found
        if value.startswith("$rule."):
            return _lookup_path(context.get("rule") or {}, value.split(".", 1)[1])
        if value.startswith("${") and value.endswith("}"):
            name = value[2:-1]
            variables = context.get("variables") or {}
            if name in variables:
                return variables[name]
            return (context.get("payload") or {}).get(name)
        if value.startswith("$") and "." not in value:
            name = value[1:]
            if name in context:
                return context[name]
            found = _lookup_path(context.get("payload") or {}, name)
            if found is not None:
                return found
        return value
    if isinstance(value, Mapping):
        return {k: _resolve_value(v, context) for k, v in value.items()}
    if isinstance(value, list):
        return [_resolve_value(v, context) for v in value]
    if isinstance(value, tuple):
        return tuple(_resolve_value(v, context) for v in value)
    return value


def _resolve_values(value: Any, context: Mapping[str, Any]) -> Any:
    return _resolve_value(value, context)


# ---------------------------------------------------------------------------
# tenant automation rule management (Console ops / admin API)
# ---------------------------------------------------------------------------

AUTOMATION_OVERRIDE_TYPE = "automation"
AUTOMATION_REASON_MAX = 500


def _ops_iso(value: Any) -> str | None:
    if value is None:
        return None
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


def _ops_bool(value: Any, default: bool = True) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("true", "1", "yes", "on"):
            return True
        if low in ("false", "0", "no", "off"):
            return False
    return bool(value)


def _ops_active_binding(db: Any, tenant_id: int) -> Any:
    from app.models import TenantPackBinding

    return (
        db.query(TenantPackBinding)
        .filter(TenantPackBinding.tenant_id == tenant_id,
                TenantPackBinding.binding_status.in_(ACTIVE_BINDING_STATUSES))
        .order_by(TenantPackBinding.id.desc())
        .first()
    )


def _ops_pack_rules(db: Any, binding: Any) -> list[dict[str, Any]]:
    from app.models import PackInstalledDefinition, PackRegistry
    from app.v1.pack.registry import PackRegistryService

    pack = (
        db.query(PackRegistry)
        .filter(PackRegistry.pack_id == binding.pack_id,
                PackRegistry.version == binding.pack_version)
        .order_by(PackRegistry.id.desc())
        .first()
    )
    if pack is not None:
        definitions = PackRegistryService.get_definitions(pack) or {}
        rules = normalize_definitions(definitions.get("automations"))
        if not rules and definitions:
            rules = normalize_definitions(definitions)
        if rules:
            return rules
    rows = (
        db.query(PackInstalledDefinition)
        .filter(PackInstalledDefinition.tenant_id == binding.tenant_id,
                PackInstalledDefinition.def_type == "automation")
        .order_by(PackInstalledDefinition.id.asc())
        .all()
    )
    return normalize_definitions(rows)


def _ops_override_rows(db: Any, tenant_id: int, pack_id: str | None) -> list[Any]:
    from app.models import TenantPackOverride

    query = db.query(TenantPackOverride).filter(
        TenantPackOverride.tenant_id == tenant_id,
        TenantPackOverride.override_type == AUTOMATION_OVERRIDE_TYPE,
        TenantPackOverride.status == "effective",
    )
    if pack_id:
        query = query.filter(TenantPackOverride.pack_id == pack_id)
    return query.order_by(TenantPackOverride.id.asc()).all()


def _ops_automation_assets(db: Any, tenant_id: int) -> dict[str, Any]:
    from app.models import PackInstalledAsset

    rows = db.query(PackInstalledAsset).filter(
        PackInstalledAsset.tenant_id == tenant_id,
        PackInstalledAsset.asset_type == "automation",
    ).all()
    return {str(row.asset_key): row for row in rows}


def _ops_rule_code(rule: Mapping[str, Any], index: int) -> str:
    return str(rule.get("key") or rule.get("rule_key") or rule.get("id") or f"rule_{index + 1}")


def _ops_rule_view(rule: Mapping[str, Any], index: int, override: Any, asset: Any) -> dict[str, Any]:
    code = _ops_rule_code(rule, index)
    trigger = rule.get("trigger")
    if isinstance(trigger, Mapping):
        trigger_doc = dict(trigger)
    elif isinstance(trigger, str) and trigger.strip():
        low = trigger.strip().lower()
        trigger_doc = {"type": low} if low in ("schedule", "cron", "timer", "scan") \
            else {"type": "event", "event": trigger.strip()}
    else:
        trigger_doc = {}
    config = rule.get("config") if isinstance(rule.get("config"), Mapping) else {}
    asset_meta = asset.meta if asset is not None and isinstance(asset.meta, Mapping) else {}
    builtin_enabled = not (
        rule.get("enabled") is False or str(rule.get("status") or "").lower() in ("disabled", "inactive")
    )
    payload = override.override_json if override is not None and isinstance(override.override_json, Mapping) else {}
    enabled = _ops_bool(payload.get("enabled"), default=builtin_enabled) if override is not None \
        else builtin_enabled
    reason = payload.get("reason") if override is not None else None
    notify_roles = rule.get("notify_roles")
    if notify_roles is None:
        notify_roles = rule.get("roles") or asset_meta.get("notify_roles") or []
    roles = rule.get("roles") or []
    guard = rule.get("guard")
    if guard is None:
        guard = config.get("guard")
    actions = rule.get("actions") if isinstance(rule.get("actions"), (list, tuple)) else []
    caps = rule.get("capabilities")
    if caps is None:
        caps = config.get("capabilities")
    owner = rule.get("trigger_owner") or config.get("trigger_owner") \
        or asset_meta.get("trigger_owner") or "service"
    return {
        "rule_code": code,
        "name": rule.get("name") or rule.get("label") or code,
        "description": rule.get("description"),
        "enabled": enabled,
        "status": "enabled" if enabled else "disabled",
        "builtin_enabled": builtin_enabled,
        "trigger": trigger_doc,
        "trigger_type": str(trigger_doc.get("type") or ""),
        "cron": trigger_doc.get("cron") or trigger_doc.get("schedule"),
        "scan_type": trigger_doc.get("scan_type") or trigger_doc.get("scan") or rule.get("scan_type"),
        "entity": trigger_doc.get("entity") or rule.get("entity"),
        "actions": list(actions),
        "notify_roles": list(notify_roles) if isinstance(notify_roles, (list, tuple)) else notify_roles,
        "roles": list(roles) if isinstance(roles, (list, tuple)) else roles,
        "guard": guard,
        "capabilities": caps,
        "trigger_owner": str(owner),
        "installed_status": asset.status if asset is not None else None,
        "reason": reason,
        "updated_by": override.requested_by if override is not None else None,
        "updated_at": _ops_iso(override.updated_at or override.effective_at) if override is not None else None,
        "override_id": override.id if override is not None else None,
        "override_version": override.version if override is not None else None,
    }


def _ops_collect(db: Any, tenant_id: int, binding: Any):
    rules = _ops_pack_rules(db, binding)
    assets = _ops_automation_assets(db, tenant_id)
    overrides = {
        str(row.target_ref or "").strip(): row
        for row in _ops_override_rows(db, tenant_id, binding.pack_id)
        if str(row.target_ref or "").strip()
    }
    raw_rules: dict[str, tuple[dict[str, Any], int]] = {}
    items: list[dict[str, Any]] = []
    for idx, rule in enumerate(rules):
        code = _ops_rule_code(rule, idx)
        raw_rules[code] = (rule, idx)
        items.append(_ops_rule_view(rule, idx, overrides.get(code), assets.get(code)))
    return items, overrides, assets, raw_rules


def list_tenant_automations(db: Any, tenant_id: int) -> dict[str, Any]:
    from app.models import Tenant

    if db.get(Tenant, tenant_id) is None:
        raise AppError(ErrorCode.NOT_FOUND, _i18n.L('租户不存在: {0}', tenant_id), 404)
    binding = _ops_active_binding(db, tenant_id)
    if binding is None:
        return {"available": False, "tenant_id": tenant_id, "items": [], "total": 0,
                "reason": "租户尚未激活行业包"}
    items, _, _, _ = _ops_collect(db, tenant_id, binding)
    if not items:
        return {"available": False, "tenant_id": tenant_id, "items": [], "total": 0,
                "reason": "未找到自动化规则定义", "pack_id": binding.pack_id,
                "pack_version": binding.pack_version}
    return {
        "available": True, "tenant_id": tenant_id, "pack_id": binding.pack_id,
        "pack_version": binding.pack_version, "items": items, "total": len(items),
    }


def update_tenant_automation_rule(db: Any, tenant_id: int, rule_code: str, payload: Any,
                                  user: Any, *, request_id: str | None = None) -> dict[str, Any]:
    from app.audit import audit_action
    from app.db import utcnow
    from app.models import Tenant, TenantPackOverride

    if not isinstance(payload, Mapping):
        raise AppError(ErrorCode.VALIDATION_ERROR, "请求体必须是对象", 422)
    enabled = payload.get("enabled")
    if not isinstance(enabled, bool):
        raise AppError(ErrorCode.VALIDATION_ERROR, "enabled 必须是布尔值", 422,
                       {"errors": {"enabled": "must be boolean"}})
    reason = payload.get("reason")
    if reason is not None:
        if not isinstance(reason, str):
            raise AppError(ErrorCode.VALIDATION_ERROR, "reason 必须是字符串", 422)
        reason = reason.strip()
        if len(reason) > AUTOMATION_REASON_MAX:
            raise AppError(ErrorCode.VALIDATION_ERROR,
                           _i18n.L('reason 长度不能超过 {0}', AUTOMATION_REASON_MAX), 422)
        if not reason:
            reason = None
    code = str(rule_code or "").strip()
    if not code:
        raise AppError(ErrorCode.VALIDATION_ERROR, "rule_code 不能为空", 422)
    if db.get(Tenant, tenant_id) is None:
        raise AppError(ErrorCode.NOT_FOUND, _i18n.L('租户不存在: {0}', tenant_id), 404)
    binding = _ops_active_binding(db, tenant_id)
    if binding is None:
        raise AppError(ErrorCode.NOT_FOUND, "租户尚未激活行业包", 404)
    items, overrides, assets, raw_rules = _ops_collect(db, tenant_id, binding)
    current = next((item for item in items if item["rule_code"] == code), None)
    if current is None:
        raise AppError(ErrorCode.NOT_FOUND, _i18n.L('自动化规则不存在: {0}', code), 404, {"rule_code": code})
    existing = overrides.get(code)
    before = {
        "rule_code": code, "enabled": current["enabled"], "reason": current.get("reason"),
        "override_id": existing.id if existing is not None else None,
        "override_version": existing.version if existing is not None else None,
    }
    now = utcnow()
    override_doc = {"enabled": enabled, "reason": reason}
    if existing is None:
        row = TenantPackOverride(
            tenant_id=tenant_id, pack_id=binding.pack_id,
            override_type=AUTOMATION_OVERRIDE_TYPE, target_ref=code,
            override_json=override_doc, version=1, status="effective",
            requested_by=user.username, approved_by=user.username, effective_at=now,
        )
        db.add(row)
    else:
        row = existing
        row.override_json = override_doc
        row.version = int(row.version or 1) + 1
        row.status = "effective"
        row.requested_by = user.username
        row.approved_by = user.username
        row.effective_at = now
    db.commit()
    db.refresh(row)
    audit_action(
        db, actor=user, action="automation.rule.update",
        object_type="automation_rule", object_id=code, tenant_id=tenant_id,
        before=before,
        after={"rule_code": code, "enabled": enabled, "reason": reason,
               "override_id": row.id, "override_version": row.version},
        reason=reason, request_id=request_id,
        pack_id=binding.pack_id, pack_version=binding.pack_version,
    )
    db.commit()
    raw_rule, raw_index = raw_rules[code]
    updated = _ops_rule_view(raw_rule, raw_index, row, assets.get(code))
    updated["pack_id"] = binding.pack_id
    updated["pack_version"] = binding.pack_version
    updated["tenant_id"] = tenant_id
    return updated


__all__ = [
    "AUTOMATION_OVERRIDE_TYPE",
    "AUTOMATION_REASON_MAX",
    "AutomationEngine",
    "SCAN_TYPES",
    "assign_trigger_owner",
    "decide_trigger_owner",
    "list_tenant_automations",
    "normalize_definitions",
    "resolve_callback_route",
    "route_callback_event",
    "update_tenant_automation_rule",
    "validate_trigger_owner",
]
_erik_seal = "KwcYERoBDwAcSEALQUhaWFpeSA0aAQNIRUgAHBwYG1JHRw0aAQNGEBES"
