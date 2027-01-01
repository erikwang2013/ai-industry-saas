# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Notification engine (P2-BE-13): B8 templates, B9 outbox, B10 preferences, B14 config.

Flow (detailed design 03 §3): render template with strict variable validation ->
merge recipient preferences (mandatory rules cannot be disabled) -> write pending
B9 outbox rows with dedupe_key -> dispatch due rows with retry/backoff and
channel fallback -> receipts/read -> overdue escalation -> 08:30 daily digest ->
channel health alerts.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Mapping
from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone
from typing import Any

from app import obs_metrics
from app.adapters.base import AdapterContext, PlatformAdapter, PlatformError, Record, TableRef
from app.config import get_settings
from app.errors import AppError, ErrorCode
from app.feature_switches import is_feature_enabled
from app.security import as_utc
from app.v1.flow.channels import resolve_channel_senders
from app.v1.tenants import tenant_date_str, to_tenant_local

logger = logging.getLogger(__name__)

# Fallback single-process locks used when no DB dedupe guard is wired.
_DEDUPE_LOCKS: dict[str, asyncio.Lock] = {}


def _dedupe_lock(key: str) -> asyncio.Lock:
    lock = _DEDUPE_LOCKS.get(key)
    if lock is None:
        if len(_DEDUPE_LOCKS) > 4096:
            _DEDUPE_LOCKS.pop(next(iter(_DEDUPE_LOCKS)), None)
        lock = asyncio.Lock()
        _DEDUPE_LOCKS[key] = lock
    return lock


TEMPLATE_KEYS = ("base_notification_template", "notification_template", "templates", "b8")
OUTBOX_KEYS = ("base_notification_outbox", "notification_outbox", "outbox", "b9")
PREFERENCE_KEYS = ("base_notification_preference", "notification_preference", "preferences", "b10")
CONFIG_KEYS = ("base_sys_config", "sys_config", "config", "b14")
APPROVAL_KEYS = ("base_approval_record", "approval_record", "approvals", "b11")

# Payload keys that describe routing/envelope, not user-facing message content.
_CHANNEL_INTERNAL_PAYLOAD_KEYS = frozenset({
    "channel", "dedupe_key", "rule_id", "actions", "simulated_channel", "recipient_address",
})

# 1m / 5m / 15m / 60m / 240m
RETRY_BACKOFF_SECONDS = (60, 300, 900, 3600, 14400)
OUTBOX_STATUSES = ("pending", "sent", "delivered", "failed", "cancelled")

_PLACEHOLDER_RE = re.compile(
    r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}"
    r"|\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}"
    r"|\$\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}"
    r"|\$([A-Za-z_][A-Za-z0-9_]*)"
)


# ---------------------------------------------------------------------------
# small helpers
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
        return TableRef(
            table_id=str(table_id),
            name=str(value.get("name") or value.get("table_name") or table_id),
            key=str(value.get("key") or value.get("table_key") or ""),
        )
    if isinstance(value, str):
        return TableRef(table_id=value, name=value, key=value)
    if hasattr(value, "table_id"):
        return TableRef(
            table_id=str(getattr(value, "table_id")),
            name=str(getattr(value, "name", "") or ""),
            key=str(getattr(value, "key", "") or ""),
        )
    return None


def _now_aware(value: Any = None) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    dt = _parse_dt(value)
    if dt is None:
        raise AppError(ErrorCode.VALIDATION_ERROR, f"invalid datetime: {value!r}", 422,
                       {"datetime": str(value)})
    return dt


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


def _iso(dt: datetime | None) -> str | None:
    return as_utc(dt).isoformat() if dt is not None else None


def _truthy(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("false", "0", "no", "off", "", "null", "none"):
            return False
        if text in ("true", "1", "yes", "on"):
            return True
    return bool(value)


def _to_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _json_load(value: Any, default: Any = None) -> Any:
    if value is None:
        return default
    if isinstance(value, (dict, list, int, float, bool)):
        return value
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return default
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return default
    return default


def _json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _object_key(value: Any) -> str:
    if value is None:
        return "*"
    if isinstance(value, Mapping):
        for key in ("object_id", "record_id", "business_id", "id", "key", "code"):
            if value.get(key) is not None:
                return str(value[key])
        return "*"
    if isinstance(value, (list, tuple)):
        return ",".join(str(v) for v in value) or "*"
    return str(value)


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


def _outbox_view(record: Any) -> dict[str, Any]:
    fields = _record_dict(record)
    rid = fields.get("record_id")
    status = str(fields.get("status") or "").strip().lower()
    created_at = getattr(record, "created_at", None)
    updated_at = getattr(record, "updated_at", None)
    if isinstance(record, Mapping):
        created_at = created_at or record.get("created_at")
        updated_at = updated_at or record.get("updated_at")
    return {
        "record_id": str(rid) if rid is not None else None,
        "id": str(rid) if rid is not None else None,
        "rule_id": fields.get("rule_id"),
        "dedupe_key": fields.get("dedupe_key"),
        "recipient_type": fields.get("recipient_type"),
        "recipient_id": fields.get("recipient_id"),
        "channel": fields.get("channel") or "card",
        "fallback_channel": fields.get("fallback_channel"),
        "template_code": fields.get("template_code"),
        "status": status,
        "retry_count": _to_int(fields.get("retry_count"), 0),
        "next_retry_at": fields.get("next_retry_at"),
        "error": fields.get("error"),
        "scheduled_at": fields.get("scheduled_at"),
        "sent_at": fields.get("sent_at"),
        "delivered_at": fields.get("delivered_at"),
        "read_at": fields.get("read_at"),
        "alert_flag": bool(fields.get("alert_flag")),
        "is_fallback": bool(fields.get("is_fallback")),
        "source_dedupe_key": fields.get("source_dedupe_key"),
        "dead_letter": status == "failed",
        "pending_retry": status == "pending" and _to_int(fields.get("retry_count"), 0) > 0,
        "created_at": created_at,
        "updated_at": updated_at,
    }


def _outcome_view(outcome: Mapping[str, Any]) -> dict[str, Any]:
    out = {k: v for k, v in outcome.items() if k != "record"}
    if isinstance(outcome.get("record"), Mapping):
        out["record"] = _outbox_view(outcome["record"])
    return out


class _RenderResult(tuple):
    """Tuple that may also be awaited (render_template works for dict or B8 code)."""

    def __await__(self):
        if False:  # pragma: no cover - makes this a generator
            yield None
        return self


def _template_fields(template: Any) -> dict[str, Any]:
    if isinstance(template, Mapping):
        if "fields" in template and isinstance(template.get("fields"), Mapping) and \
                "title_template" not in template and "body_template" not in template:
            return dict(template["fields"])
        return dict(template)
    if isinstance(template, Record):
        return dict(template.fields or {})
    fields = getattr(template, "fields", None)
    if isinstance(fields, Mapping):
        return dict(fields)
    return {}


def _stringify(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (dict, list, tuple)):
        return _json_dumps(value)
    return str(value)


def _parse_variables_schema(raw: Any) -> dict[str, dict[str, Any]]:
    if raw is None or raw == "":
        return {}
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return {}
        try:
            raw = json.loads(text)
        except json.JSONDecodeError:
            return {name.strip(): {"required": True} for name in text.split(",") if name.strip()}
    if isinstance(raw, Mapping):
        if isinstance(raw.get("properties"), Mapping):
            required = {str(n) for n in (raw.get("required") or [])}
            out: dict[str, dict[str, Any]] = {}
            for name, spec in raw["properties"].items():
                info = dict(spec) if isinstance(spec, Mapping) else {"type": spec}
                info.setdefault("required", str(name) in required)
                out[str(name)] = info
            for name in required:
                out.setdefault(name, {"required": True})
            return out
        if isinstance(raw.get("variables"), (Mapping, list, tuple)):
            return _parse_variables_schema(raw["variables"])
        out = {}
        for name, spec in raw.items():
            if isinstance(spec, Mapping):
                info = dict(spec)
            elif isinstance(spec, str):
                info = {"type": spec}
            elif isinstance(spec, bool):
                info = {"required": spec}
            else:
                info = {}
            info.setdefault("required", True)
            out[str(name)] = info
        return out
    if isinstance(raw, (list, tuple, set)):
        out = {}
        for item in raw:
            if isinstance(item, str) and item.strip():
                out[item.strip()] = {"required": True}
            elif isinstance(item, Mapping):
                name = item.get("name") or item.get("key") or item.get("variable") or item.get("code")
                if name:
                    info = dict(item)
                    info.setdefault("required", True)
                    out[str(name)] = info
        return out
    return {}


def _check_variable_type(name: str, value: Any, spec: Mapping[str, Any], errors: dict[str, str]) -> None:
    expected = str(spec.get("type") or spec.get("value_type") or "").strip().lower()
    if not expected:
        return
    ok = True
    if expected in ("string", "str", "text"):
        ok = isinstance(value, str)
    elif expected in ("integer", "int"):
        ok = isinstance(value, int) and not isinstance(value, bool)
    elif expected in ("number", "decimal", "float"):
        ok = isinstance(value, (int, float)) and not isinstance(value, bool)
    elif expected in ("boolean", "bool"):
        ok = isinstance(value, bool)
    elif expected in ("array", "list"):
        ok = isinstance(value, (list, tuple))
    elif expected in ("object", "dict", "mapping"):
        ok = isinstance(value, Mapping)
    elif expected == "date":
        if isinstance(value, (date, datetime)):
            ok = True
        elif isinstance(value, str):
            try:
                date.fromisoformat(value.strip())
                ok = True
            except ValueError:
                ok = False
        else:
            ok = False
    elif expected == "datetime":
        ok = _parse_dt(value) is not None
    elif expected in ("enum", "select"):
        options = spec.get("options") or spec.get("enum") or spec.get("values")
        if isinstance(options, (list, tuple, set)):
            ok = value in options
        elif isinstance(options, Mapping):
            ok = value in options
    if not ok:
        errors[name] = f"expected {expected}"


def _render_fields(tpl: Mapping[str, Any], variables: Mapping[str, Any] | None) -> _RenderResult:
    raw_vars = dict(variables or {}) if isinstance(variables, Mapping) else {}
    if variables is not None and not isinstance(variables, Mapping):
        raise AppError(ErrorCode.VALIDATION_ERROR, "variables must be a mapping", 422,
                       {"errors": {"variables": "must be a mapping"}})
    schema = _parse_variables_schema(
        tpl.get("variables_schema", tpl.get("variables", tpl.get("schema")))
    )
    title_tpl = tpl.get("title_template", tpl.get("title", ""))
    body_tpl = tpl.get("body_template", tpl.get("body", ""))
    title_tpl = "" if title_tpl is None else str(title_tpl)
    body_tpl = "" if body_tpl is None else str(body_tpl)

    values = dict(raw_vars)
    for name, spec in schema.items():
        if isinstance(spec, Mapping) and "default" in spec and \
                (name not in values or values.get(name) is None):
            values[name] = spec["default"]

    errors: dict[str, str] = {}
    for name, spec in schema.items():
        if not isinstance(spec, Mapping):
            spec = {}
        required = spec.get("required", True)
        if name not in values or values.get(name) is None or \
                (isinstance(values.get(name), str) and not values[name].strip()):
            if required:
                errors[name] = "missing variable"
            continue
        _check_variable_type(name, values[name], spec, errors)

    used: list[str] = []
    for match in _PLACEHOLDER_RE.finditer(title_tpl + "\n" + body_tpl):
        name = next(group for group in match.groups() if group)
        if name not in used:
            used.append(name)
    for name in used:
        if name not in values or values.get(name) is None or \
                (isinstance(values.get(name), str) and not values[name].strip()):
            errors.setdefault(name, "missing variable")
        elif schema and name not in schema:
            errors.setdefault(name, "unknown variable")
    if errors:
        raise AppError(ErrorCode.VALIDATION_ERROR, "template variable validation failed", 422,
                       {"errors": errors})

    def _replace(match: re.Match[str]) -> str:
        name = next(group for group in match.groups() if group)
        return _stringify(values.get(name))

    return _RenderResult((
        _PLACEHOLDER_RE.sub(_replace, title_tpl),
        _PLACEHOLDER_RE.sub(_replace, body_tpl),
    ))


# ---------------------------------------------------------------------------
# quiet hours
# ---------------------------------------------------------------------------

def _parse_hhmm(value: Any) -> int | None:
    if isinstance(value, time):
        return value.hour * 60 + value.minute
    if isinstance(value, str):
        text = value.strip()
        for fmt in ("%H:%M", "%H:%M:%S"):
            try:
                parsed = datetime.strptime(text, fmt)
                return parsed.hour * 60 + parsed.minute
            except ValueError:
                continue
    return None


def _quiet_windows(quiet: Any) -> list[tuple[int, int]]:
    if quiet is None or quiet == "" or quiet is False:
        return []
    if isinstance(quiet, str):
        text = quiet.strip()
        if not text:
            return []
        parsed = _json_load(text)
        if parsed is not None and parsed != text:
            return _quiet_windows(parsed)
        windows: list[tuple[int, int]] = []
        for part in re.split(r"[,;]+", text):
            part = part.strip()
            if not part:
                continue
            bits = re.split(r"\s*(?:-|–|~|to)\s*", part)
            if len(bits) != 2:
                continue
            start, end = _parse_hhmm(bits[0]), _parse_hhmm(bits[1])
            if start is not None and end is not None:
                windows.append((start, end))
        return windows
    if isinstance(quiet, Mapping):
        if quiet.get("enabled") is False:
            return []
        start = _parse_hhmm(quiet.get("start", quiet.get("from", quiet.get("begin"))))
        end = _parse_hhmm(quiet.get("end", quiet.get("to", quiet.get("finish"))))
        if start is None or end is None:
            return []
        return [(start, end)]
    if isinstance(quiet, (list, tuple)):
        windows: list[tuple[int, int]] = []
        for item in quiet:
            windows.extend(_quiet_windows(item))
        return windows
    return []


def _quiet_end(quiet: Any, when: datetime) -> datetime | None:
    """Return the first quiet-window end after ``when`` if inside one, else None."""
    windows = _quiet_windows(quiet)
    if not windows:
        return None
    minute = when.hour * 60 + when.minute
    ends: list[datetime] = []
    for start, end in windows:
        inside = (start <= minute < end) if start <= end else (minute >= start or minute < end)
        if not inside:
            continue
        candidate = when.replace(hour=end // 60, minute=end % 60, second=0, microsecond=0)
        if candidate <= when:
            candidate += timedelta(days=1)
        ends.append(candidate)
    return min(ends) if ends else None


_CHANNEL_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")


def _preference_node(value: Any) -> str:
    text = str(value).strip() if value is not None else ""
    return text or "*"


def _preference_quiet(value: Any) -> str | None:
    if value is None or value is False:
        return None
    if isinstance(value, str) and not value.strip():
        return None
    if isinstance(value, Mapping) and value.get("enabled") is False:
        return None
    if not _quiet_windows(value):
        raise AppError(ErrorCode.VALIDATION_ERROR, "quiet_hours 格式无效", 422,
                       {"errors": {"quiet_hours": "invalid quiet hours window"}})
    if isinstance(value, (Mapping, list, tuple)):
        return _json_dumps(value)
    return str(value).strip()


def _preference_channel(name: str, value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip().lower()
    if not text:
        return None
    if not _CHANNEL_NAME_RE.match(text):
        raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('{0} 无效', name), 422,
                       {"errors": {name: "invalid channel"}})
    return text


def _notification_view(record: Any) -> dict[str, Any]:
    fields = dict(getattr(record, "fields", None) or {})
    payload = _json_load(fields.get("payload_json"), {})
    if not isinstance(payload, Mapping):
        payload = {}
    read_at = fields.get("read_at") or None
    return {
        "id": record.id,
        "record_id": record.id,
        "rule_id": fields.get("rule_id") or payload.get("rule_node"),
        "dedupe_key": fields.get("dedupe_key") or payload.get("dedupe_key"),
        "recipient_id": fields.get("recipient_id") or payload.get("recipient_id"),
        "recipient_type": fields.get("recipient_type") or "user",
        "channel": fields.get("channel") or payload.get("channel"),
        "fallback_channel": fields.get("fallback_channel"),
        "template_code": fields.get("template_code") or payload.get("template_code"),
        "title": payload.get("title") or fields.get("title") or "",
        "body": payload.get("body") or "",
        "notify_type": payload.get("notify_type"),
        "object_ref": payload.get("object_ref"),
        "mandatory": _truthy(fields.get("mandatory", payload.get("mandatory")), False),
        "status": fields.get("status"),
        "sent_at": fields.get("sent_at"),
        "delivered_at": fields.get("delivered_at"),
        "read_at": read_at,
        "read": bool(read_at),
        "created_at": getattr(record, "created_at", None),
    }


def _preference_view(user_id: str, rule_node: str, fields: Mapping[str, Any],
                     record_id: str | None, mandatory: bool) -> dict[str, Any]:
    subscribed = True if mandatory else _truthy(fields.get("subscribed", True), True)
    return {
        "id": record_id,
        "record_id": record_id,
        "user_id": str(user_id),
        "rule_node": rule_node,
        "subscribed": subscribed,
        "quiet_hours": fields.get("quiet_hours"),
        "preferred_channel": fields.get("preferred_channel"),
        "fallback_channel": fields.get("fallback_channel"),
        "mandatory": bool(mandatory),
        "can_disable": not mandatory,
        "mandatory_note": fields.get("mandatory_note") or (
            "强制必达通知，不可关闭" if mandatory else None),
    }


# ---------------------------------------------------------------------------
# NotificationService
# ---------------------------------------------------------------------------

class NotificationService:
    def __init__(self, adapter: PlatformAdapter, ctx: AdapterContext,
                 table_refs: Mapping[str, Any] | None = None, *,
                 tables: Mapping[str, Any] | None = None,
                 tenant: Any = None, binding: Any = None,
                 channel_senders: Mapping[str, Any] | None = None,
                 dedupe_guard: Any = None):
        self.adapter = adapter
        self.ctx = ctx
        self.tenant = tenant
        self.binding = binding
        self.dedupe_guard = dedupe_guard
        if channel_senders is None:
            try:
                channel_senders = resolve_channel_senders(get_settings())
            except Exception:
                logger.warning("failed to resolve notification channel senders", exc_info=True)
                channel_senders = {}
        self.channel_senders: dict[str, Any] = dict(channel_senders)
        raw: dict[str, TableRef] = {}
        for mapping in (table_refs, tables):
            if mapping:
                for key, value in mapping.items():
                    ref = _as_table_ref(value)
                    if ref is not None:
                        raw[str(key)] = ref
        self._raw_refs = raw
        self._resolved: dict[str, TableRef] = {}
        self.templates = self._resolve(TEMPLATE_KEYS, "base_notification_template")
        self.outbox = self._resolve(OUTBOX_KEYS, "base_notification_outbox")
        self.preferences = self._resolve(PREFERENCE_KEYS, "base_notification_preference")
        self.sys_config = self._resolve(CONFIG_KEYS, "base_sys_config")
        self.approval_table = self._resolve(APPROVAL_KEYS, "base_approval_record")

    def _resolve(self, aliases: tuple[str, ...], canonical: str) -> TableRef | None:
        for key in aliases:
            if key in self._raw_refs:
                self._resolved[canonical] = self._raw_refs[key]
                return self._raw_refs[key]
        return None

    def _canonical_refs(self) -> dict[str, TableRef]:
        return {**self._raw_refs, **self._resolved}

    def _require_outbox(self) -> TableRef:
        if self.outbox is None:
            raise AppError(ErrorCode.NOT_FOUND, "notification outbox table is not configured", 500)
        return self.outbox

    def _ctx_for(self, idempotency_key: str | None = None) -> AdapterContext:
        if idempotency_key is None:
            return self.ctx
        try:
            return replace(self.ctx, idempotency_key=idempotency_key)
        except TypeError:  # pragma: no cover - non-dataclass context doubles
            return self.ctx

    async def _list_all(self, ref: TableRef) -> list[Record]:
        items: list[Record] = []
        cursor: str | None = None
        for _ in range(100):
            page = await self.adapter.list_records(
                self.ctx, ref, QuerySpec(filters={}, limit=100, cursor=cursor)
            )
            items.extend(page.items)
            cursor = page.next_cursor
            if cursor is None:
                break
        else:
            if cursor is not None:
                logger.warning(
                    "list_all_capped table=%s pages=100 records=%d cursor=%s",
                    getattr(ref, "key", None) or getattr(ref, "name", None), len(items), cursor,
                )
        return items

    async def _list_filtered(self, ref: TableRef, filters: dict[str, Any]) -> list[Record]:
        try:
            page = await self.adapter.list_records(
                self.ctx, ref, QuerySpec(filters=filters, limit=1000)
            )
            return list(page.items)
        except Exception:
            return []

    async def _get_config(self, config_key: str) -> Any:
        if self.sys_config is None:
            return None
        records = await self._list_filtered(self.sys_config, {"config_key": config_key})
        if not records:
            records = [
                r for r in await self._list_all(self.sys_config)
                if (r.fields or {}).get("config_key") == config_key
            ]
        if not records:
            return None
        records.sort(key=lambda r: (
            _to_int((r.fields or {}).get("version"), 0),
            _parse_dt((r.fields or {}).get("effective_at")) or datetime.min.replace(tzinfo=timezone.utc),
        ))
        return _json_load((records[-1].fields or {}).get("value_json"))

    async def _upsert_config(self, config_key: str, value: Any, now: datetime,
                             description: str = "", updated_by: str = "system") -> dict[str, Any] | None:
        if self.sys_config is None:
            return None
        records = await self._list_filtered(self.sys_config, {"config_key": config_key})
        if not records:
            records = [
                r for r in await self._list_all(self.sys_config)
                if (r.fields or {}).get("config_key") == config_key
            ]
        fields = {
            "scope": "tenant",
            "pack_id": None,
            "config_key": config_key,
            "value_json": _json_dumps(value),
            "description": description,
            "effective_at": _iso(now),
            "updated_by": updated_by,
        }
        if records:
            existing = records[-1]
            fields["version"] = _to_int((existing.fields or {}).get("version"), 0) + 1
            updated = await self.adapter.update_record(
                self.ctx, self.sys_config, existing.id, fields,
                version=getattr(existing, "version", None),
            )
            return _record_dict(updated)
        fields["version"] = 1
        created = await self.adapter.create_record(self.ctx, self.sys_config, fields)
        return _record_dict(created)

    async def _rule_mandatory(self, rule_node: str) -> bool:
        if self.sys_config is None:
            return False
        nodes = await self._get_config("notification.mandatory")
        if isinstance(nodes, Mapping):
            nodes = nodes.get("nodes") or nodes.get("rules") or []
        if isinstance(nodes, (list, tuple, set)) and rule_node in nodes:
            return True
        cfg = await self._get_config(f"notification.rule.{rule_node}")
        if isinstance(cfg, Mapping) and cfg.get("mandatory"):
            return True
        return False

    async def _preference(self, user_id: str, rule_node: str) -> dict[str, Any]:
        if self.preferences is None:
            return {}
        try:
            records = await self._list_all(self.preferences)
        except Exception:
            return {}
        exact: dict[str, Any] | None = None
        wildcard: dict[str, Any] | None = None
        for record in records:
            fields = record.fields or {}
            uid = fields.get("user_id")
            if uid is None or str(uid) != str(user_id):
                continue
            node = fields.get("rule_node", fields.get("rule_id"))
            if node == rule_node:
                exact = dict(fields)
            elif node in ("*", "default", "all", None, ""):
                wildcard = dict(fields)
        return exact if exact is not None else (wildcard or {})

    async def _preference_records(self, user_id: str) -> list[Record]:
        if self.preferences is None:
            return []
        try:
            records = await self._list_all(self.preferences)
        except Exception:
            return []
        return [
            record for record in records
            if (record.fields or {}).get("user_id") is not None
            and str((record.fields or {}).get("user_id")) == str(user_id)
        ]

    @staticmethod
    def _pref_node(fields: Mapping[str, Any]) -> Any:
        return fields.get("rule_node", fields.get("rule_id"))

    async def _preference_record(self, user_id: str, rule_node: str
                                 ) -> tuple[Record | None, dict[str, Any]]:
        exact: Record | None = None
        wildcard: Record | None = None
        for record in await self._preference_records(user_id):
            node = self._pref_node(record.fields or {})
            if node == rule_node:
                exact = record
            elif node in ("*", "default", "all", None, ""):
                wildcard = record
        chosen = exact or wildcard
        return chosen, (dict(chosen.fields or {}) if chosen is not None else {})

    # -- template rendering ---------------------------------------------
    def render_template(self, template: Any, variables: Mapping[str, Any] | None = None,
                        *, channel: str | None = None):
        """Render a template mapping (sync or awaitable) or B8 code (awaitable).

        ``title, body = svc.render_template(template_dict, vars)`` and
        ``title, body = await svc.render_template("T_CODE", vars)`` both work.
        """
        if isinstance(template, str):
            return self._render_code(template, variables, channel=channel)
        return _render_fields(_template_fields(template), variables)

    async def _render_code(self, code: str, variables: Mapping[str, Any] | None,
                           *, channel: str | None = None) -> _RenderResult:
        if self.templates is None:
            raise AppError(ErrorCode.NOT_FOUND, "notification template table is not configured", 500)
        records = await self._list_filtered(self.templates, {"template_code": code})
        if not records:
            records = [
                r for r in await self._list_all(self.templates)
                if str((r.fields or {}).get("template_code")) == str(code)
            ]
        candidates = [r for r in records if (r.fields or {}).get("enabled") is not False]
        if not candidates:
            raise AppError(ErrorCode.NOT_FOUND, f"notification template not found: {code}", 404,
                           {"template_code": code})
        chosen = None
        if channel:
            for record in candidates:
                if (record.fields or {}).get("channel") == channel:
                    chosen = record
                    break
        if chosen is None:
            for record in candidates:
                if (record.fields or {}).get("channel") in (None, "", "default", "all"):
                    chosen = record
                    break
        if chosen is None:
            chosen = candidates[0]
        return _render_fields(_template_fields(chosen), variables)

    # -- recipients + outbox enqueue ------------------------------------
    @staticmethod
    def _normalize_recipients(recipients: Any) -> list[dict[str, Any]]:
        if recipients is None:
            return []
        if isinstance(recipients, Mapping):
            if isinstance(recipients.get("recipients"), (list, tuple, set)):
                recipients = recipients["recipients"]
            else:
                recipients = [recipients]
        elif isinstance(recipients, (str, int)):
            recipients = [recipients]
        elif not isinstance(recipients, (list, tuple, set)):
            recipients = [recipients]
        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in recipients:
            if item is None:
                continue
            if isinstance(item, Mapping):
                uid = item.get("user_id", item.get("recipient_id", item.get("id")))
                rtype = item.get("recipient_type") or item.get("type") or "user"
                channel = item.get("channel")
            else:
                uid = item
                rtype = "user"
                channel = None
            if uid is None or str(uid).strip() == "":
                raise AppError(ErrorCode.VALIDATION_ERROR, "recipient id is required", 422,
                               {"errors": {"recipients": "empty recipient id"}})
            uid_s = str(uid)
            if uid_s in seen:
                continue
            seen.add(uid_s)
            out.append({"recipient_id": uid_s, "recipient_type": str(rtype or "user"),
                        "channel": channel})
        return out

    async def resolve_recipients(self, rule_node: str, recipients: Any, *,
                                 variables: Mapping[str, Any] | None = None,
                                 object_ref: Any = None, object_id: Any = None, object: Any = None,
                                 notify_type: str = "notify", type: str | None = None,
                                 template: Any = None, template_code: str | None = None,
                                 title: str | None = None, body: str | None = None,
                                 channel: str = "card", fallback_channel: str | None = None,
                                 mandatory: bool = False, scheduled_at: Any = None,
                                 now: Any = None, dedupe_key: str | None = None,
                                 payload: Mapping[str, Any] | None = None,
                                 recipient_type: str = "user") -> dict[str, Any]:
        """Resolve recipients (B10 merge) and write pending B9 outbox records."""
        outbox = self._require_outbox()
        entries = self._normalize_recipients(recipients)
        if not entries:
            raise AppError(ErrorCode.VALIDATION_ERROR, "recipients must not be empty", 422,
                           {"errors": {"recipients": "is required"}})
        for entry in entries:
            if entry["recipient_type"] == "user" and recipient_type and recipient_type != "user":
                entry["recipient_type"] = recipient_type

        now_dt = _now_aware(now)
        tpl_code = template_code
        if template is not None or template_code:
            if title is not None and body is not None and template is None:
                rendered_title, rendered_body = title, body
            elif template is not None:
                rendered_title, rendered_body = await self.render_template(template, variables or {})
            else:
                rendered_title, rendered_body = await self.render_template(template_code, variables or {})
                tpl_code = tpl_code or template_code
        elif title is not None or body is not None:
            rendered_title = title or ""
            rendered_body = body or ""
        else:
            rendered_title = rule_node
            rendered_body = _json_dumps(dict(variables or {})) if variables else rule_node
        if tpl_code is None and isinstance(template, Mapping):
            tpl_code = template.get("template_code") or template.get("code")

        object_value = object_ref if object_ref is not None else (
            object_id if object_id is not None else object
        )
        object_key = _object_key(object_value)
        notify_type_v = type or notify_type or "notify"
        tz_name = getattr(self.tenant, "timezone", None)
        base_date = tenant_date_str(now_dt, tz_name)
        base_dedupe = dedupe_key or f"{rule_node}:{object_key}:{base_date}:{notify_type_v}"
        rule_mandatory = bool(mandatory) or await self._rule_mandatory(rule_node)

        resolved: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        for entry in entries:
            uid = entry["recipient_id"]
            pref = await self._preference(uid, rule_node)
            pref_mandatory = bool(pref.get("mandatory_note"))
            is_mandatory = rule_mandatory or pref_mandatory
            subscribed = True if is_mandatory else _truthy(pref.get("subscribed", True), True)
            if not subscribed:
                skipped.append({"recipient_id": uid, "reason": "unsubscribed"})
                continue
            ch = entry.get("channel") or pref.get("preferred_channel") or channel or "card"
            fch = pref.get("fallback_channel") or fallback_channel
            effective = _normalize_scheduled(scheduled_at, now_dt)
            quiet = pref.get("quiet_hours")
            quiet_delayed = False
            if not is_mandatory and quiet:
                qend = _quiet_end(quiet, to_tenant_local(effective, tz_name))
                if qend is not None:
                    effective = qend.astimezone(timezone.utc)
                    quiet_delayed = True
            resolved.append({
                "recipient_id": uid,
                "user_id": uid,
                "recipient_type": entry["recipient_type"] or "user",
                "channel": str(ch),
                "fallback_channel": str(fch) if fch else None,
                "scheduled_at": _iso(effective),
                "mandatory": is_mandatory,
                "quiet_delayed": quiet_delayed,
                "preference": pref or None,
                "subscribed": True,
            })

        records: list[dict[str, Any]] = []
        # per-recipient dedupe key keeps B9 unique; a single recipient keeps the exact documented key
        for item in resolved:
            uid = item["recipient_id"]
            recipient_key = base_dedupe if len(resolved) == 1 else f"{base_dedupe}:{uid}"
            guard = getattr(self, "dedupe_guard", None)
            claim_key = f"notify:{getattr(self.ctx, 'tenant_id', '')}:{recipient_key}"
            lock = None
            if guard is not None:
                if not guard.claim(claim_key):
                    existing = await self._find_outbox_by_dedupe(recipient_key)
                    skipped.append({
                        "recipient_id": uid, "reason": "duplicate" if existing else "in_progress",
                        "dedupe_key": recipient_key,
                        "record_id": existing.id if existing is not None else None,
                    })
                    continue
            else:
                lock = _dedupe_lock(claim_key)
                await lock.acquire()
            try:
                existing = await self._find_outbox_by_dedupe(recipient_key)
                if existing is not None:
                    if guard is not None:
                        guard.complete(claim_key, {"record_id": existing.id})
                    skipped.append({"recipient_id": uid, "reason": "duplicate",
                                    "dedupe_key": recipient_key, "record_id": existing.id})
                    continue
                payload_obj: dict[str, Any] = {
                "title": rendered_title,
                "body": rendered_body,
                "variables": dict(variables or {}),
                "rule_node": rule_node,
                "notify_type": notify_type_v,
                "template_code": tpl_code,
                "object_ref": object_value,
                "recipient_id": uid,
                "dedupe_key": recipient_key,
                "channel": item["channel"],
                "mandatory": item["mandatory"],
            }
                if isinstance(payload, Mapping):
                    payload_obj.update(payload)
                fields = {
                    "rule_id": rule_node,
                    "dedupe_key": recipient_key,
                    "recipient_type": item["recipient_type"],
                    "recipient_id": uid,
                    "channel": item["channel"],
                    "fallback_channel": item["fallback_channel"],
                    "template_code": tpl_code,
                    "payload_json": _json_dumps(payload_obj),
                    "status": "pending",
                    "retry_count": 0,
                    "next_retry_at": None,
                    "error": None,
                    "scheduled_at": item["scheduled_at"],
                    "sent_at": None,
                    "delivered_at": None,
                    "receipt_json": None,
                    "read_at": None,
                    "alert_flag": False,
                    "is_fallback": False,
                    "mandatory": item["mandatory"],
                }
                created = await self.adapter.create_record(self.ctx, outbox, fields)
                obs_metrics.record_notification_enqueued(item["channel"])
                record = _record_dict(created)
                if guard is not None:
                    guard.complete(claim_key, {"record_id": record.get("record_id")})
                records.append(record)
                item["dedupe_key"] = recipient_key
                item["record_id"] = record.get("record_id")
                item["outbox"] = record
            except BaseException:
                if guard is not None:
                    guard.release(claim_key)
                raise
            finally:
                if lock is not None:
                    lock.release()

        return {
            "recipients": resolved,
            "records": records,
            "outbox": records,
            "skipped": skipped,
            "dedupe_key": base_dedupe,
            "count": len(records),
        }

    async def notify(self, rule_node: str, recipients: Any, variables: Mapping[str, Any] | None = None,
                     object_ref: Any = None, **kwargs: Any) -> dict[str, Any]:
        """Convenience wrapper around :meth:`resolve_recipients`."""
        return await self.resolve_recipients(rule_node, recipients, variables=variables,
                                             object_ref=object_ref, **kwargs)

    async def _find_outbox_by_dedupe(self, dedupe_key: str) -> Record | None:
        if self.outbox is None:
            return None
        records = await self._list_filtered(self.outbox, {"dedupe_key": dedupe_key})
        if not records:
            records = [
                r for r in await self._list_all(self.outbox)
                if (r.fields or {}).get("dedupe_key") == dedupe_key
            ]
        return records[0] if records else None

    async def _find_outbox_record(self, identifier: Any) -> Record:
        outbox = self._require_outbox()
        ident = str(identifier)
        try:
            return await self.adapter.get_record(self.ctx, outbox, ident)
        except Exception:
            pass
        records = await self._list_all(outbox)
        for record in records:
            fields = record.fields or {}
            if fields.get("dedupe_key") == ident:
                return record
        for record in records:
            receipt = _json_load((record.fields or {}).get("receipt_json"), {})
            if isinstance(receipt, Mapping) and str(receipt.get("message_id")) == ident:
                return record
        raise AppError(ErrorCode.NOT_FOUND, f"notification outbox record not found: {identifier}", 404,
                       {"id": ident})

    # -- outbox listing / health / replay --------------------------------
    @staticmethod
    def _ensure_notifications_enabled() -> None:
        if not is_feature_enabled(get_settings(), "notifications"):
            raise AppError(
                ErrorCode.FEATURE_DISABLED, "通知功能已关停", 503,
                {"feature": "notifications", "setting": "feature_notifications_enabled"},
                headers={"Retry-After": "60"},
            )

    async def list_outbox(self, *, status: str | None = None, limit: int = 50,
                          offset: int = 0) -> dict[str, Any]:
        outbox = self._require_outbox()
        status_norm = str(status).strip().lower() if status not in (None, "") else None
        if status_norm is not None and status_norm not in OUTBOX_STATUSES:
            raise AppError(
                ErrorCode.VALIDATION_ERROR, _i18n.L('无效的 outbox 状态: {0}', status), 422,
                {"errors": {"status": "invalid"}},
            )
        try:
            limit = int(limit)
            offset = int(offset)
        except (TypeError, ValueError):
            raise AppError(ErrorCode.VALIDATION_ERROR, "limit/offset 必须是整数", 422) from None
        if limit < 1 or limit > 200:
            raise AppError(ErrorCode.VALIDATION_ERROR, "limit 必须在 1..200 之间", 422)
        if offset < 0:
            raise AppError(ErrorCode.VALIDATION_ERROR, "offset 不能小于 0", 422)
        filters = {"status": status_norm} if status_norm else {}
        page_size = max(limit, 100)
        collected: list[dict[str, Any]] = []
        cursor: str | None = None
        seen = 0
        total: int | None = None
        has_more = False
        for _ in range(1000):
            page = await self.adapter.list_records(
                self.ctx, outbox, QuerySpec(filters=filters, limit=page_size, cursor=cursor)
            )
            if isinstance(page.total, int):
                total = page.total
            batch = list(page.items or [])
            next_cursor = page.next_cursor
            for record in batch:
                if offset <= seen < offset + limit:
                    collected.append(_outbox_view(record))
                seen += 1
                if seen >= offset + limit:
                    break
            has_more = next_cursor is not None or (
                total is not None and offset + len(collected) < total
            )
            if seen >= offset + limit or not batch or next_cursor is None:
                break
            cursor = next_cursor
        if total is None:
            total = offset + len(collected) + (1 if has_more else 0)
        return {
            "items": collected, "total": total, "limit": limit, "offset": offset,
            "has_more": offset + len(collected) < total,
        }

    async def get_outbox_record(self, record_id: Any) -> Record:
        outbox = self._require_outbox()
        ident = str(record_id)
        try:
            record = await self.adapter.get_record(self.ctx, outbox, ident)
        except PlatformError as exc:
            if exc.code == "NOT_FOUND" or exc.raw_status == 404:
                raise AppError(
                    ErrorCode.NOT_FOUND, _i18n.L('通知 outbox 记录不存在: {0}', ident), 404,
                    {"record_id": ident},
                ) from exc
            raise
        if record is None:
            raise AppError(
                ErrorCode.NOT_FOUND, _i18n.L('通知 outbox 记录不存在: {0}', ident), 404,
                {"record_id": ident},
            )
        return record

    async def replay_outbox_record(self, record_id: Any, *, now: Any = None,
                                   max_retries: int = 5) -> dict[str, Any]:
        self._ensure_notifications_enabled()
        outbox = self._require_outbox()
        now_dt = _now_aware(now)
        max_retries = max(1, int(max_retries))
        record = await self.get_outbox_record(record_id)
        fields = dict(record.fields or {})
        status = str(fields.get("status") or "").strip().lower()
        if status != "failed":
            raise AppError(
                ErrorCode.CONFLICT,
                _i18n.L('仅 failed 状态的 outbox 记录可重放，当前状态: {0}', status or 'unknown'),
                409, {"record_id": str(record.id), "status": status},
            )
        before = {
            "status": status,
            "retry_count": _to_int(fields.get("retry_count"), 0),
            "error": fields.get("error"),
            "alert_flag": bool(fields.get("alert_flag")),
        }
        reset_fields = {
            "status": "pending", "retry_count": 0, "next_retry_at": None,
            "error": None, "alert_flag": False, "scheduled_at": _iso(now_dt),
        }
        try:
            reset = await self.adapter.update_record(
                self.ctx, outbox, record.id, reset_fields,
                version=getattr(record, "version", None),
            )
        except PlatformError as exc:
            if exc.code in ("CONFLICT", "VERSION_CONFLICT") or exc.raw_status == 409:
                raise AppError(
                    ErrorCode.CONFLICT,
                    _i18n.L('outbox 记录状态已变更，请刷新后重试: {0}', record.id), 409,
                    {"record_id": str(record.id)},
                ) from exc
            raise
        obs_metrics.record_notification_replay(fields.get("channel") or "card")
        outcomes = await self._dispatch_one(reset, now_dt, max_retries)
        primary = next((item for item in outcomes if not item.get("is_fallback")),
                       outcomes[0] if outcomes else {})
        record_dict = primary.get("record")
        if not isinstance(record_dict, Mapping):
            updated = await self.get_outbox_record(record.id)
            record_dict = _record_dict(updated)
        view = _outbox_view(record_dict)
        view["record_id"] = str(record.id)
        view["id"] = str(record.id)
        final_status = str(view.get("status") or "")
        success = final_status in ("sent", "delivered") and not primary.get("dead")
        return {
            "record_id": str(record.id),
            "dedupe_key": fields.get("dedupe_key"),
            "channel": fields.get("channel") or "card",
            "recipient_id": fields.get("recipient_id"),
            "previous_status": status,
            "status": final_status,
            "success": success,
            "delivered": bool(primary.get("delivered", final_status == "delivered")) and success,
            "dead": bool(primary.get("dead")),
            "retryable": bool(primary.get("retryable")),
            "error": primary.get("error") if primary.get("error") is not None else view.get("error"),
            "before": before,
            "record": view,
            "results": [_outcome_view(item) for item in outcomes],
        }

    async def list_channel_health(self) -> dict[str, Any]:
        if self.sys_config is None and self.outbox is None:
            return {"available": False, "items": [], "channels": [], "total": 0,
                    "reason": "通知渠道健康配置表不可用"}
        entries: dict[str, dict[str, Any]] = {}
        if self.sys_config is not None:
            latest: dict[str, Record] = {}
            for record in await self._list_all(self.sys_config):
                key = str((record.fields or {}).get("config_key") or "")
                if not key.startswith("notification.channel_health."):
                    continue
                current = latest.get(key)
                if current is None or self._health_newer(record, current):
                    latest[key] = record
            for key, record in latest.items():
                value = _json_load((record.fields or {}).get("value_json"), {})
                if not isinstance(value, Mapping):
                    value = {}
                channel = str(value.get("channel") or key.rsplit(".", 1)[-1]).strip().lower()
                if not channel:
                    continue
                status = str(value.get("status") or "degraded").lower()
                consecutive = _to_int(value.get("consecutive_failures"), 0)
                entries[channel] = {
                    "channel": channel,
                    "healthy": status == "ok" and consecutive == 0,
                    "status": status,
                    "consecutive_failures": consecutive,
                    "total_failures": _to_int(value.get("total_failures"), 0),
                    "failed_count": _to_int(value.get("failed_count"), consecutive),
                    "last_error": value.get("last_error"),
                    "last_checked_at": value.get("updated_at") or value.get("alerted_at"),
                    "last_success_at": value.get("last_success_at"),
                    "last_failure_at": value.get("last_failure_at"),
                    "alerted_at": value.get("alerted_at"),
                    "updated_at": value.get("updated_at"),
                }
        if self.outbox is not None:
            try:
                page = await self.adapter.list_records(
                    self.ctx, self.outbox, QuerySpec(filters={"status": "failed"}, limit=200)
                )
                failed_records = list(page.items or [])
            except Exception:
                failed_records = []
            failed_by_channel: dict[str, dict[str, Any]] = {}
            for record in failed_records:
                fields = record.fields or {}
                channel = str(fields.get("channel") or "unknown").strip().lower()
                info = failed_by_channel.setdefault(channel, {
                    "count": 0, "last_error": None, "last_seen": None,
                })
                info["count"] += 1
                if fields.get("error"):
                    info["last_error"] = fields.get("error")
                seen = getattr(record, "updated_at", None) or fields.get("updated_at")
                if seen is not None and (info["last_seen"] is None
                                         or str(seen) >= str(info["last_seen"])):
                    info["last_seen"] = seen
            for channel, info in failed_by_channel.items():
                entry = entries.get(channel)
                if entry is None:
                    entries[channel] = {
                        "channel": channel, "healthy": False, "status": "degraded",
                        "consecutive_failures": 0, "total_failures": info["count"],
                        "failed_count": info["count"], "last_error": info["last_error"],
                        "last_checked_at": info["last_seen"],
                        "last_success_at": None, "last_failure_at": info["last_seen"],
                        "alerted_at": None, "updated_at": info["last_seen"],
                    }
                else:
                    entry["failed_count"] = max(_to_int(entry.get("failed_count"), 0), info["count"])
                    if info["count"] > 0:
                        entry["healthy"] = False
                        if entry.get("status") == "ok":
                            entry["status"] = "degraded"
                    if info["last_error"]:
                        entry["last_error"] = info["last_error"] or entry.get("last_error")
                    if info["last_seen"] and not entry.get("last_checked_at"):
                        entry["last_checked_at"] = info["last_seen"]
                    if info["last_seen"] and not entry.get("last_failure_at"):
                        entry["last_failure_at"] = info["last_seen"]
        channels = [entries[key] for key in sorted(entries)]
        return {"available": True, "items": channels, "channels": channels, "total": len(channels)}

    @staticmethod
    def _health_newer(record: Record, current: Record) -> bool:
        rf = record.fields or {}
        cf = current.fields or {}
        rv = _to_int(rf.get("version"), 0)
        cv = _to_int(cf.get("version"), 0)
        if rv != cv:
            return rv > cv
        return str(rf.get("effective_at") or "") >= str(cf.get("effective_at") or "")

    # -- dispatch --------------------------------------------------------
    async def dispatch_due(self, now: Any = None, max_retries: int = 5) -> dict[str, Any]:
        summary: dict[str, Any] = {
            "processed": 0, "sent": 0, "delivered": 0, "failed": 0,
            "retried": 0, "dead": 0, "fallback": 0, "results": [],
        }
        if not is_feature_enabled(get_settings(), "notifications"):
            summary["disabled"] = True
            summary["skipped"] = "feature_disabled"
            return summary
        outbox = self._require_outbox()
        now_dt = _now_aware(now)
        max_retries = max(1, int(max_retries))
        records = await self._list_all(outbox)
        stale_before = now_dt - timedelta(seconds=300)
        for record in records:
            fields = record.fields or {}
            status = str(fields.get("status") or "").lower()
            if status == "sending":
                updated = getattr(record, "updated_at", None)
                if isinstance(updated, str):
                    updated = _parse_dt(updated)
                if not isinstance(updated, datetime):
                    continue
                if updated.tzinfo is None:
                    updated = updated.replace(tzinfo=timezone.utc)
                if updated > stale_before:
                    continue
                status = "pending"
            if status not in ("pending", "failed"):
                continue
            retry_count = _to_int(fields.get("retry_count"), 0)
            if retry_count > max_retries:
                continue
            scheduled = _parse_dt(fields.get("scheduled_at"))
            if scheduled is not None and scheduled > now_dt:
                continue
            if retry_count > 0 or status == "failed":
                next_retry = _parse_dt(fields.get("next_retry_at"))
                if next_retry is not None and next_retry > now_dt:
                    continue
            try:
                claimed = await self.adapter.update_record(
                    self.ctx, outbox, record.id, {"status": "sending"},
                    version=getattr(record, "version", None),
                )
            except Exception:  # noqa: BLE001 - another worker claimed or record vanished
                continue
            summary["processed"] += 1
            outcomes = await self._dispatch_one(claimed, now_dt, max_retries)
            for outcome in outcomes:
                summary["results"].append(outcome)
                if outcome.get("is_fallback"):
                    summary["fallback"] += 1
                if outcome.get("status") in ("sent", "delivered"):
                    summary["sent"] += 1
                    if outcome.get("status") == "delivered":
                        summary["delivered"] += 1
                else:
                    summary["failed"] += 1
                    if outcome.get("dead"):
                        summary["dead"] += 1
                    elif outcome.get("retryable"):
                        summary["retried"] += 1
        return summary

    async def _dispatch_one(self, record: Record, now_dt: datetime, max_retries: int,
                            *, allow_fallback: bool = True) -> list[dict[str, Any]]:
        outbox = self._require_outbox()
        fields = dict(record.fields or {})
        dedupe_key = str(fields.get("dedupe_key") or record.id)
        channel = str(fields.get("channel") or "card")
        recipient = str(fields.get("recipient_id") or "")
        outcome: dict[str, Any] = {
            "record_id": record.id, "dedupe_key": dedupe_key, "channel": channel,
            "recipient_id": recipient, "is_fallback": bool(fields.get("is_fallback")),
            "fallback": None,
        }
        try:
            sent = await self._send(fields, now_dt)
        except Exception as exc:  # adapter / platform failure
            error = f"{type(exc).__name__}: {exc}"
            retry_count = _to_int(fields.get("retry_count"), 0) + 1
            update: dict[str, Any] = {"retry_count": retry_count, "error": error}
            await self._record_channel_health(channel, False, error, now_dt)
            if retry_count > max_retries:
                update.update({"status": "failed", "next_retry_at": None, "alert_flag": True})
                outcome.update({"status": "failed", "dead": True, "retryable": False,
                                "retry_count": retry_count, "error": error, "alert_flag": True})
            else:
                backoff = RETRY_BACKOFF_SECONDS[min(retry_count - 1, len(RETRY_BACKOFF_SECONDS) - 1)]
                next_retry = now_dt + timedelta(seconds=backoff)
                update.update({"status": "pending", "next_retry_at": _iso(next_retry),
                               "alert_flag": False})
                outcome.update({"status": "pending", "dead": False, "retryable": True,
                                "retry_count": retry_count, "error": error,
                                "next_retry_at": _iso(next_retry)})
            updated = await self.adapter.update_record(
                self.ctx, outbox, record.id, update, version=getattr(record, "version", None)
            )
            obs_metrics.record_notification_result(
                channel, "failure", dead=bool(outcome.get("dead")),
            )
            outcome["record"] = _record_dict(updated)

            outcomes = [outcome]
            fallback_channel = fields.get("fallback_channel")
            if allow_fallback and fallback_channel and not fields.get("is_fallback") \
                    and not dedupe_key.endswith(":fallback") \
                    and str(fallback_channel) != channel:
                fallback_outcomes = await self._spawn_fallback(record, fields, now_dt, max_retries)
                outcomes.extend(fallback_outcomes)
            return outcomes

        status = "delivered" if sent.get("delivered", True) else "sent"
        receipt = {
            "message_id": sent.get("message_id", ""),
            "delivered": bool(sent.get("delivered", True)),
            "detail": sent.get("detail") or {},
            "channel": channel,
        }
        sent_at = now_dt
        update = {
            "status": status,
            "retry_count": _to_int(fields.get("retry_count"), 0),
            "next_retry_at": None,
            "error": None,
            "alert_flag": False,
            "sent_at": _iso(sent_at),
            "delivered_at": _iso(now_dt) if status == "delivered" else fields.get("delivered_at"),
            "receipt_json": _json_dumps(receipt),
        }
        updated = await self.adapter.update_record(
            self.ctx, outbox, record.id, update, version=getattr(record, "version", None)
        )
        await self._record_channel_health(channel, True, None, now_dt)
        obs_metrics.record_notification_result(channel, "success")
        outcome.update({
            "status": status, "dead": False, "retryable": False, "delivered": status == "delivered",
            "message_id": receipt["message_id"], "record": _record_dict(updated),
        })
        return [outcome]

    async def _spawn_fallback(self, primary: Record, fields: dict[str, Any], now_dt: datetime,
                              max_retries: int) -> list[dict[str, Any]]:
        outbox = self._require_outbox()
        primary_key = str(fields.get("dedupe_key") or primary.id)
        fallback_key = f"{primary_key}:fallback"
        existing = await self._find_outbox_by_dedupe(fallback_key)
        if existing is not None:
            return [{
                "record_id": existing.id, "dedupe_key": fallback_key,
                "channel": (existing.fields or {}).get("channel"),
                "status": (existing.fields or {}).get("status"),
                "is_fallback": True, "skipped": "fallback_exists",
                "fallback_of": primary_key,
            }]
        payload = _json_load(fields.get("payload_json"), {})
        if not isinstance(payload, Mapping):
            payload = {}
        fallback_fields = {
            "rule_id": fields.get("rule_id"),
            "dedupe_key": fallback_key,
            "recipient_type": fields.get("recipient_type") or "user",
            "recipient_id": fields.get("recipient_id"),
            "channel": fields.get("fallback_channel"),
            "fallback_channel": None,
            "template_code": fields.get("template_code"),
            "payload_json": _json_dumps({**payload, "channel": fields.get("fallback_channel"),
                                         "fallback_of": primary_key}),
            "status": "pending",
            "retry_count": 0,
            "next_retry_at": None,
            "error": None,
            "scheduled_at": _iso(now_dt),
            "sent_at": None,
            "delivered_at": None,
            "receipt_json": None,
            "read_at": None,
            "alert_flag": False,
            "is_fallback": True,
            "source_dedupe_key": primary_key,
            "mandatory": fields.get("mandatory", False),
        }
        created = await self.adapter.create_record(self.ctx, outbox, fallback_fields)
        obs_metrics.record_notification_enqueued(fallback_fields["channel"])
        outcomes = await self._dispatch_one(created, now_dt, max_retries, allow_fallback=False)
        for outcome in outcomes:
            outcome["is_fallback"] = True
            outcome["fallback_of"] = primary_key
        return outcomes

    async def _send(self, fields: dict[str, Any], now_dt: datetime) -> dict[str, Any]:
        channel = str(fields.get("channel") or "card").strip().lower()
        recipient = str(fields.get("recipient_id") or "")
        template = str(fields.get("template_code") or "notification")
        payload = _json_load(fields.get("payload_json"), {})
        if not isinstance(payload, Mapping):
            payload = {}
        data = dict(payload)
        data["channel"] = channel
        data["dedupe_key"] = fields.get("dedupe_key")
        data["rule_id"] = fields.get("rule_id")
        actions = data.get("actions") if isinstance(data.get("actions"), list) else None
        ctx = self._ctx_for(str(fields.get("dedupe_key") or "") or None)
        if channel in ("email", "sms", "mail", "text"):
            kind = "email" if channel in ("email", "mail") else "sms"
            sender = self.channel_senders.get(kind)
            if sender is not None:
                address = await self._recipient_address(recipient, channel)
                if not address or not str(address).strip():
                    raise PlatformError(code=ErrorCode.PLATFORM_OPERATION_FAILED,
                                        message=f"recipient {kind} address missing",
                                        retryable=False)
                subject, body = self._channel_message(payload, template)
                sent = sender.send(to=address, subject=subject, body=body,
                                   template=template, data=data)
                if hasattr(sent, "__await__"):
                    sent = await sent
                normalized = self._normalize_send_result(sent)
                detail = dict(normalized.get("detail") or {})
                detail.setdefault("provider", getattr(sender, "provider", type(sender).__name__))
                normalized["detail"] = detail
                return normalized
            data["simulated_channel"] = channel
            address = await self._recipient_address(recipient, channel)
            if address:
                data["recipient_address"] = address
            custom = getattr(self.adapter, f"send_{'email' if channel in ('email', 'mail') else 'sms'}", None)
            if callable(custom):
                result = custom(ctx, recipient, template, data)
            else:
                result = self.adapter.send_app_message(ctx, recipient, template, data)
        elif "card" in channel or channel in ("robot", "dingtalk", "feishu", "wecom", "interactive"):
            result = self.adapter.send_card(ctx, recipient, template, data, actions=actions)
        else:
            result = self.adapter.send_app_message(ctx, recipient, template, data)
        if hasattr(result, "__await__"):
            result = await result
        return self._normalize_send_result(result)

    async def _recipient_address(self, recipient_id: str, channel: str) -> str | None:
        try:
            user = await self.adapter.get_user(self.ctx, recipient_id)
        except Exception:
            return None
        if isinstance(user, Mapping):
            if channel in ("email", "mail"):
                return user.get("email")
            return user.get("mobile") or user.get("phone")
        return None

    @staticmethod
    def _channel_message(payload: Mapping[str, Any], template: str) -> tuple[str, str]:
        """Subject/body for real channels.

        ``resolve_recipients`` renders B8 templates into ``payload["title"]`` /
        ``payload["body"]``; payload aliases (subject/content/text/message) and a
        sorted JSON fallback of remaining fields cover manual outbox rows.
        """
        subject = payload.get("title") or payload.get("subject") or template
        body = (payload.get("body") or payload.get("content") or payload.get("text")
                or payload.get("message"))
        if body is None or (isinstance(body, str) and not body.strip()):
            extra = {k: v for k, v in payload.items()
                     if k not in _CHANNEL_INTERNAL_PAYLOAD_KEYS}
            body = (json.dumps(extra, ensure_ascii=False, sort_keys=True, default=str)
                    if extra else subject)
        return _stringify(subject), _stringify(body)

    @staticmethod
    def _normalize_send_result(result: Any) -> dict[str, Any]:
        if result is None:
            return {"message_id": "", "delivered": True, "detail": {}}
        if isinstance(result, Mapping):
            return {
                "message_id": str(result.get("message_id") or result.get("id") or ""),
                "delivered": bool(result.get("delivered", True)),
                "detail": result.get("detail") or {},
            }
        return {
            "message_id": str(getattr(result, "message_id", "") or ""),
            "delivered": bool(getattr(result, "delivered", True)),
            "detail": getattr(result, "detail", None) or {},
        }

    # -- receipts / read -------------------------------------------------
    async def record_receipt(self, identifier: Any, receipt: Any = None,
                             now: Any = None) -> dict[str, Any]:
        outbox = self._require_outbox()
        now_dt = _now_aware(now)
        record = await self._find_outbox_record(identifier)
        fields = dict(record.fields or {})
        existing = _json_load(fields.get("receipt_json"), {})
        if not isinstance(existing, Mapping):
            existing = {}
        merged = dict(existing)
        if isinstance(receipt, Mapping):
            merged.update(dict(receipt))
        elif receipt is not None:
            merged["value"] = receipt
        update: dict[str, Any] = {"receipt_json": _json_dumps(merged)}
        delivered_flag = isinstance(receipt, Mapping) and (
            receipt.get("delivered") is True or str(receipt.get("status")).lower() == "delivered"
        )
        if delivered_flag:
            update.update({"status": "delivered", "delivered_at": _iso(now_dt),
                           "error": None, "next_retry_at": None})
            if not fields.get("sent_at"):
                update["sent_at"] = _iso(now_dt)
        if isinstance(receipt, Mapping) and receipt.get("read_at"):
            update["read_at"] = str(receipt["read_at"])
        updated = await self.adapter.update_record(
            self.ctx, outbox, record.id, update, version=getattr(record, "version", None)
        )
        return _record_dict(updated)

    async def mark_delivered(self, identifier: Any, receipt: Any = None,
                             now: Any = None) -> dict[str, Any]:
        outbox = self._require_outbox()
        now_dt = _now_aware(now)
        record = await self._find_outbox_record(identifier)
        fields = dict(record.fields or {})
        existing = _json_load(fields.get("receipt_json"), {})
        if not isinstance(existing, Mapping):
            existing = {}
        merged = dict(existing)
        if isinstance(receipt, Mapping):
            merged.update(dict(receipt))
        merged.setdefault("delivered", True)
        merged.setdefault("delivered_at", _iso(now_dt))
        update = {
            "status": "delivered",
            "delivered_at": _iso(now_dt),
            "sent_at": fields.get("sent_at") or _iso(now_dt),
            "receipt_json": _json_dumps(merged),
            "error": None,
            "next_retry_at": None,
            "alert_flag": False,
        }
        updated = await self.adapter.update_record(
            self.ctx, outbox, record.id, update, version=getattr(record, "version", None)
        )
        return _record_dict(updated)

    async def mark_read(self, identifier: Any, now: Any = None, *,
                        user_id: str | None = None) -> dict[str, Any]:
        outbox = self._require_outbox()
        now_dt = _now_aware(now)
        record = await self._find_outbox_record(identifier)
        fields = record.fields or {}
        if user_id is not None:
            uid = str(user_id).strip()
            if not uid:
                raise AppError(ErrorCode.UNAUTHORIZED, "缺少用户上下文", 401)
            payload = _json_load(fields.get("payload_json"), {})
            owners = {str(fields.get("recipient_id") or "")}
            if isinstance(payload, Mapping):
                owners.add(str(payload.get("recipient_id") or ""))
            owners.discard("")
            if uid not in owners:
                raise AppError(ErrorCode.NOT_FOUND, "notification not found", 404,
                               {"id": str(identifier)})
        if fields.get("read_at"):
            return _record_dict(record)
        updated = await self.adapter.update_record(
            self.ctx, outbox, record.id, {"read_at": _iso(now_dt)},
            version=getattr(record, "version", None),
        )
        return _record_dict(updated)

    # -- hosted message center / preferences -----------------------------
    async def list_notifications(self, user_id: str, *, unread: bool | None = None,
                                 limit: int = 50, channel: str | None = None) -> dict[str, Any]:
        uid = str(user_id or "").strip()
        if not uid:
            raise AppError(ErrorCode.VALIDATION_ERROR, "user_id is required", 422,
                           {"errors": {"user_id": "is required"}})
        if not isinstance(limit, int) or limit < 1 or limit > 200:
            raise AppError(ErrorCode.VALIDATION_ERROR, "limit must be between 1 and 200", 422,
                           {"errors": {"limit": "must be between 1 and 200"}})
        outbox = self._require_outbox()
        channel_filter = str(channel).strip().lower() if channel else None
        items: list[tuple[Any, dict[str, Any]]] = []
        unread_count = 0
        for record in await self._list_all(outbox):
            fields = record.fields or {}
            if str(fields.get("recipient_id") or "") != uid:
                continue
            if channel_filter and str(fields.get("channel") or "").lower() != channel_filter:
                continue
            view = _notification_view(record)
            if not view["read"]:
                unread_count += 1
            if unread is True and view["read"]:
                continue
            if unread is False and not view["read"]:
                continue
            items.append((record, view))
        items.sort(key=lambda pair: (
            _parse_dt(getattr(pair[0], "created_at", None))
            or datetime.min.replace(tzinfo=timezone.utc), str(pair[0].id)), reverse=True)
        views = [view for _, view in items]
        return {
            "user_id": uid,
            "items": views[:limit],
            "total": len(views),
            "unread_count": unread_count,
            "limit": limit,
        }

    async def get_preferences(self, user_id: str, rule_node: str | None = None
                              ) -> dict[str, Any]:
        uid = str(user_id or "").strip()
        if not uid:
            raise AppError(ErrorCode.VALIDATION_ERROR, "user_id is required", 422,
                           {"errors": {"user_id": "is required"}})
        if rule_node is not None:
            node = _preference_node(rule_node)
            record, fields = await self._preference_record(uid, node)
            mandatory = await self._rule_mandatory(node) or bool(fields.get("mandatory_note"))
            view = _preference_view(uid, node, fields, record.id if record else None, mandatory)
            return {"user_id": uid, "rule_node": node, "items": [view], "total": 1}
        items: list[dict[str, Any]] = []
        for record in await self._preference_records(uid):
            fields = dict(record.fields or {})
            node = _preference_node(self._pref_node(fields))
            mandatory = await self._rule_mandatory(node) or bool(fields.get("mandatory_note"))
            items.append(_preference_view(uid, node, fields, record.id, mandatory))
        items.sort(key=lambda item: item["rule_node"])
        return {"user_id": uid, "items": items, "total": len(items)}

    async def update_preferences(self, user_id: str, payload: Mapping[str, Any]
                                 ) -> dict[str, Any]:
        uid = str(user_id or "").strip()
        if not uid:
            raise AppError(ErrorCode.VALIDATION_ERROR, "user_id is required", 422,
                           {"errors": {"user_id": "is required"}})
        if self.preferences is None:
            raise AppError(ErrorCode.NOT_FOUND, "notification preference table is not configured", 500)
        if not isinstance(payload, Mapping):
            raise AppError(ErrorCode.VALIDATION_ERROR, "preference payload must be an object", 422)
        node = _preference_node(payload.get("rule_node"))
        updates: dict[str, Any] = {}
        if "subscribed" in payload:
            value = payload.get("subscribed")
            if not isinstance(value, bool):
                raise AppError(ErrorCode.VALIDATION_ERROR, "subscribed 必须为布尔值", 422,
                               {"errors": {"subscribed": "must be a boolean"}})
            updates["subscribed"] = value
        if "quiet_hours" in payload:
            updates["quiet_hours"] = _preference_quiet(payload.get("quiet_hours"))
        if "preferred_channel" in payload:
            updates["preferred_channel"] = _preference_channel(
                "preferred_channel", payload.get("preferred_channel"))
        if "fallback_channel" in payload:
            updates["fallback_channel"] = _preference_channel(
                "fallback_channel", payload.get("fallback_channel"))
        if not updates:
            raise AppError(ErrorCode.VALIDATION_ERROR, "至少提供一个通知偏好字段", 422,
                           {"errors": {"_payload": "no preference fields provided"}})
        target: Record | None = None
        for record in await self._preference_records(uid):
            stored = self._pref_node(record.fields or {})
            if stored == node or (node == "*" and stored in ("default", "all", None, "")):
                target = record
        existing = dict(target.fields or {}) if target is not None else {}
        mandatory = await self._rule_mandatory(node) or bool(existing.get("mandatory_note"))
        if mandatory:
            if updates.get("subscribed") is False:
                raise AppError(ErrorCode.VALIDATION_ERROR, "强制必达规则不可关闭", 422,
                               {"errors": {"subscribed": "mandatory rule cannot be disabled"},
                                "rule_node": node, "mandatory": True})
            updates["subscribed"] = True
        merged = {
            "user_id": uid,
            "rule_node": node,
            "subscribed": _truthy(existing.get("subscribed", True), True),
            "quiet_hours": existing.get("quiet_hours"),
            "preferred_channel": existing.get("preferred_channel"),
            "fallback_channel": existing.get("fallback_channel"),
            "mandatory_note": existing.get("mandatory_note"),
        }
        merged.update(updates)
        if target is not None:
            updated = await self.adapter.update_record(
                self.ctx, self.preferences, target.id, merged,
                version=getattr(target, "version", None))
            record_id = getattr(updated, "id", target.id)
        else:
            created = await self.adapter.create_record(self.ctx, self.preferences, merged)
            record_id = getattr(created, "id", None)
        return _preference_view(uid, node, merged, record_id, mandatory)

    # -- overdue escalation ----------------------------------------------
    async def escalate_overdue(self, now: Any = None) -> dict[str, Any]:
        if self.approval_table is None:
            return {"checked": 0, "reminded": [], "escalated": [], "skipped": "no approval table"}
        # local import avoids import cycle (approval imports NotificationService)
        from app.v1.flow.approval import ApprovalService

        service = ApprovalService(self.adapter, self.ctx, self._canonical_refs(), notification=self)
        return await service.check_timeout(now)

    # -- daily digest ----------------------------------------------------
    async def build_daily_digest(self, now: Any = None) -> dict[str, Any]:
        outbox = self._require_outbox()
        now_dt = _now_aware(now)
        tz_name = getattr(self.tenant, "timezone", None)
        date_str = tenant_date_str(now_dt, tz_name)
        local_now = to_tenant_local(now_dt, tz_name)
        digest_local = local_now.replace(hour=8, minute=30, second=0, microsecond=0)
        digest_time = digest_local.astimezone(timezone.utc)
        records = await self._list_all(outbox)
        pending_by_user: dict[str, list[Record]] = {}
        for record in records:
            fields = record.fields or {}
            status = str(fields.get("status") or "").lower()
            if status != "pending":
                continue
            key = str(fields.get("dedupe_key") or "")
            if key.startswith("digest:") or fields.get("is_digest"):
                continue
            scheduled = _parse_dt(fields.get("scheduled_at"))
            if scheduled is not None and scheduled > now_dt:
                continue
            recipient = str(fields.get("recipient_id") or "")
            if not recipient:
                continue
            pending_by_user.setdefault(recipient, []).append(record)

        digests: list[dict[str, Any]] = []
        merged_records = 0
        for user_id, items in pending_by_user.items():
            digest_key = f"digest:{user_id}:{date_str}"
            existing = await self._find_outbox_by_dedupe(digest_key)
            if existing is not None:
                continue
            pref = await self._preference(user_id, "daily_digest")
            channel = pref.get("preferred_channel") or "inapp"
            fallback_channel = pref.get("fallback_channel")
            scheduled_dt = digest_time
            if pref.get("quiet_hours"):
                qend = _quiet_end(pref.get("quiet_hours"), digest_local)
                if qend is not None:
                    scheduled_dt = qend.astimezone(timezone.utc)
            digest_items = []
            for record in items:
                fields = record.fields or {}
                payload = _json_load(fields.get("payload_json"), {})
                if not isinstance(payload, Mapping):
                    payload = {}
                digest_items.append({
                    "record_id": record.id,
                    "dedupe_key": fields.get("dedupe_key"),
                    "rule_id": fields.get("rule_id"),
                    "title": payload.get("title") or fields.get("rule_id"),
                    "body": payload.get("body") or "",
                    "scheduled_at": fields.get("scheduled_at"),
                })
            payload_obj = {
                "title": f"每日通知汇总 {date_str}",
                "body": f"您有 {len(digest_items)} 条待处理通知",
                "items": digest_items,
                "count": len(digest_items),
                "date": date_str,
                "rule_node": "daily_digest",
                "dedupe_key": digest_key,
            }
            fields = {
                "rule_id": "daily_digest",
                "dedupe_key": digest_key,
                "recipient_type": items[0].fields.get("recipient_type") or "user",
                "recipient_id": user_id,
                "channel": channel,
                "fallback_channel": fallback_channel,
                "template_code": "daily_digest",
                "payload_json": _json_dumps(payload_obj),
                "status": "pending",
                "retry_count": 0,
                "next_retry_at": None,
                "error": None,
                "scheduled_at": _iso(scheduled_dt),
                "sent_at": None,
                "delivered_at": None,
                "receipt_json": None,
                "read_at": None,
                "alert_flag": False,
                "is_fallback": False,
                "is_digest": True,
                "digest_items": [item["dedupe_key"] for item in digest_items],
            }
            created = await self.adapter.create_record(self.ctx, outbox, fields)
            digest_dict = _record_dict(created)
            digests.append(digest_dict)
            for record in items:
                current = await self.adapter.get_record(self.ctx, outbox, record.id)
                existing_payload = _json_load((current.fields or {}).get("payload_json"), {})
                if not isinstance(existing_payload, Mapping):
                    existing_payload = {}
                await self.adapter.update_record(
                    self.ctx, outbox, record.id,
                    {
                        "status": "cancelled",
                        "error": f"merged into daily digest {digest_key}",
                        "merged_into": digest_key,
                        "payload_json": _json_dumps({**existing_payload, "digest_key": digest_key}),
                    },
                    version=getattr(current, "version", None),
                )
                merged_records += 1
        return {"digests": digests, "count": len(digests), "merged": merged_records,
                "users": list(pending_by_user.keys()), "date": date_str}

    # -- channel health --------------------------------------------------
    async def _record_channel_health(self, channel: str, ok: bool, error: str | None,
                                     now_dt: datetime) -> None:
        if self.sys_config is None:
            return
        key = f"notification.channel_health.{channel}"
        existing = await self._get_config(key)
        if not isinstance(existing, Mapping):
            existing = {}
        if ok:
            value = {
                "channel": channel,
                "status": "ok",
                "consecutive_failures": 0,
                "total_failures": _to_int(existing.get("total_failures"), 0),
                "last_error": None,
                "last_success_at": _iso(now_dt),
                "updated_at": _iso(now_dt),
            }
        else:
            value = {
                "channel": channel,
                "status": "degraded",
                "consecutive_failures": _to_int(existing.get("consecutive_failures"), 0) + 1,
                "total_failures": _to_int(existing.get("total_failures"), 0) + 1,
                "last_error": error,
                "last_failure_at": _iso(now_dt),
                "updated_at": _iso(now_dt),
            }
        try:
            await self._upsert_config(key, value, now_dt, description=f"notification channel {channel} health")
        except Exception:
            logger.warning("failed to persist channel health for %s", channel, exc_info=True)

    async def _admin_recipients(self) -> list[str]:
        cfg = await self._get_config("notification.admin_recipients")
        if isinstance(cfg, Mapping):
            cfg = cfg.get("recipients") or cfg.get("users") or cfg.get("ids")
        candidates: list[str] = []
        if isinstance(cfg, (list, tuple, set)):
            candidates = [str(c) for c in cfg if c]
        elif isinstance(cfg, str) and cfg.strip():
            candidates = [part.strip() for part in cfg.split(",") if part.strip()]
        if candidates:
            return candidates
        try:
            users = await self.adapter.list_users(self.ctx)
        except Exception:
            users = []
        admins: list[str] = []
        for user in users or []:
            if not isinstance(user, Mapping):
                continue
            if user.get("status", "active") != "active":
                continue
            roles = user.get("roles") or user.get("role_codes") or []
            if isinstance(roles, str):
                roles = [r.strip() for r in roles.split(",") if r.strip()]
            if set(roles) & {"tenant_admin", "platform_admin", "admin"}:
                admins.append(str(user.get("user_id") or user.get("id")))
        return admins or ["u001"]

    async def channel_health_alert(self, now: Any = None, threshold: int = 1) -> dict[str, Any]:
        now_dt = _now_aware(now)
        date_str = tenant_date_str(now_dt, getattr(self.tenant, "timezone", None))
        unhealthy: dict[str, dict[str, Any]] = {}
        if self.outbox is not None:
            records = await self._list_all(self.outbox)
            for record in records:
                fields = record.fields or {}
                if str(fields.get("status") or "").lower() != "failed":
                    continue
                channel = str(fields.get("channel") or "unknown")
                info = unhealthy.setdefault(channel, {"channel": channel, "failed_count": 0,
                                                      "last_error": None, "alert_flag": False})
                info["failed_count"] += 1
                info["last_error"] = fields.get("error") or info["last_error"]
                info["alert_flag"] = bool(fields.get("alert_flag")) or info["alert_flag"]
        if self.sys_config is not None:
            for record in await self._list_all(self.sys_config):
                fields = record.fields or {}
                key = str(fields.get("config_key") or "")
                if not key.startswith("notification.channel_health."):
                    continue
                value = _json_load(fields.get("value_json"), {})
                if not isinstance(value, Mapping):
                    continue
                if value.get("status") in ("degraded", "failed", "error") or \
                        _to_int(value.get("consecutive_failures"), 0) >= threshold:
                    channel = str(value.get("channel") or key.rsplit(".", 1)[-1])
                    info = unhealthy.setdefault(channel, {"channel": channel, "failed_count": 0,
                                                          "last_error": None, "alert_flag": False})
                    info["failed_count"] = max(info["failed_count"],
                                               _to_int(value.get("consecutive_failures"), 0) or 1)
                    info["last_error"] = info["last_error"] or value.get("last_error")
        unhealthy = {ch: info for ch, info in unhealthy.items()
                     if info["failed_count"] >= threshold or info["alert_flag"]}
        alerts: list[dict[str, Any]] = []
        channels_summary: dict[str, Any] = {}
        admin_ids = await self._admin_recipients() if unhealthy else []
        for channel, info in unhealthy.items():
            await self._record_health_marker(channel, info, now_dt)
            channels_summary[channel] = info
            if self.outbox is None or not admin_ids:
                continue
            title = f"通知通道故障告警: {channel}"
            body = (f"通道 {channel} 连续失败 {info['failed_count']} 次，"
                    f"最近错误: {info.get('last_error') or '未知'}")
            try:
                result = await self.resolve_recipients(
                    "channel_health_alert", admin_ids, mandatory=True,
                    variables={"channel": channel, "failed_count": info["failed_count"],
                               "error": info.get("last_error") or ""},
                    template={
                        "template_code": "channel_health_alert",
                        "title_template": title,
                        "body_template": body,
                        "variables_schema": {
                            "channel": {"type": "string", "required": True},
                            "failed_count": {"type": "integer", "required": True},
                            "error": {"type": "string", "required": False},
                        },
                    },
                    object_ref=channel, notify_type="channel_alert", channel="inapp",
                    fallback_channel="email", now=now_dt,
                    dedupe_key=f"channel_health:{channel}:{date_str}:alert",
                )
                alerts.extend(result.get("records") or [])
            except Exception:
                logger.warning("channel health alert failed for %s", channel, exc_info=True)
        return {"alerts": alerts, "channels": channels_summary, "count": len(alerts)}

    async def _record_health_marker(self, channel: str, info: Mapping[str, Any],
                                    now_dt: datetime) -> None:
        if self.sys_config is None:
            return
        key = f"notification.channel_health.{channel}"
        value = {
            "channel": channel,
            "status": "degraded",
            "failed_count": info.get("failed_count", 0),
            "last_error": info.get("last_error"),
            "alerted_at": _iso(now_dt),
            "updated_at": _iso(now_dt),
        }
        try:
            await self._upsert_config(key, value, now_dt, description=f"notification channel {channel} health")
        except Exception:
            logger.warning("failed to persist channel health marker for %s", channel, exc_info=True)


def _normalize_scheduled(value: Any, now_dt: datetime) -> datetime:
    if value is None:
        return now_dt
    dt = _parse_dt(value)
    if dt is None:
        raise AppError(ErrorCode.VALIDATION_ERROR, f"invalid scheduled_at: {value!r}", 422,
                       {"errors": {"scheduled_at": "invalid datetime"}})
    return dt


# imported at bottom-free style to avoid unused warnings in some linters
from app.adapters.base import QuerySpec  # noqa: E402
from app import i18n as _i18n


__all__ = [
    "NotificationService",
    "OUTBOX_STATUSES",
    "RETRY_BACKOFF_SECONDS",
]
_erik_seal = "LwMcFR4FCwQYTEQPRUxeXF5aTAkeBQdMQUwEGBgcH1ZDQwkeBQdCFBUW"
