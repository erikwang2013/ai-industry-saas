# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Tool gateway S1-S10: read/write tools, whitelist, redaction, audit.

Design references: detailed design 03 §5 (S1-S10), 04 §1.3-1.4.
Security invariants:
- Only entities/fields declared in the pack definitions are readable.
- Writes only through ``WriteGate`` + AI-owned field checks; no arbitrary
  tables, no SQL, no approval/status/quantity/date writes, no direct sends.
- Every tool call writes a B12 audit summary (when an audit table ref is
  configured) and an in-memory call-log entry. Sensitive fields are redacted
  before data leaves the gateway.
"""
from __future__ import annotations

import copy
import html
import json
import logging
import re
from collections.abc import Mapping, Sequence
from datetime import date, datetime, time, timezone
from typing import Any

from app.adapters.base import (
    AdapterContext, FieldSpec, PlatformAdapter, PlatformError, QuerySpec, Record,
    TableRef,
)
from app.constants import API_PREFIX
from app.errors import AppError, ErrorCode
from app.v1.flow.write_gate import WriteGate
from app.v1.pack.base_tables import BASE_TABLE_MAP, BASE_TABLE_SPECS

logger = logging.getLogger(__name__)

READ_TOOLS = (
    "read_entity", "query_aggregate", "search_records",
    "get_record_detail", "get_work_calendar",
)
WRITE_TOOLS = (
    "update_ai_summary", "update_ai_impact_summary", "create_outbox_notification",
)
REGISTERED_TOOLS = READ_TOOLS + WRITE_TOOLS

PERMISSION_ERROR_CODES = frozenset({
    ErrorCode.FORBIDDEN, ErrorCode.WRITE_FORBIDDEN,
    ErrorCode.SELF_APPROVAL, "SELF_APPROVAL", ErrorCode.TENANT_FROZEN,
    "TENANT_TERMINATED", "PACK_SWITCH_FROZEN_VIOLATION",
})

NON_AI_WRITE_ENTITIES = frozenset({
    "base_operation_log", "base_agent_run", "base_notification_outbox",
    "base_approval_record", "base_user", "base_role", "base_sys_config",
    "base_attachment", "base_notification_template",
})

FORBIDDEN_ARG_KEYS = frozenset({"sql", "raw_sql", "query_sql", "statement", "execute_sql"})

_FORBIDDEN_FIELD_TOKENS = frozenset({
    "status", "state", "decision", "approve", "approval", "approver", "close",
    "closed", "confirm", "confirmer", "quantity", "qty", "count", "date",
    "time", "deadline", "owner", "assignee", "assigned", "human", "role",
    "permission", "price", "amount", "cost", "responsible", "responsibility",
})
_FORBIDDEN_FIELD_PREFIXES = (
    "approv", "decis", "clos", "confirm", "quantit", "assign", "responsib",
)


def _forbidden_field_name(field: str) -> bool:
    lower = field.lower()
    stripped = lower[3:] if lower.startswith("ai_") else lower
    tokens = [t for t in re.split(r"[^a-z0-9]+", stripped) if t]
    for token in tokens:
        if token in _FORBIDDEN_FIELD_TOKENS:
            return True
        if token.startswith(_FORBIDDEN_FIELD_PREFIXES):
            return True
        if token in ("start", "end", "plan", "actual") and token in tokens:
            # start_time/plan_finish etc. are date/time-ish human fields.
            if any(other in tokens for other in ("time", "date", "finish", "start")):
                return True
    return lower in {"plan_start", "plan_finish", "start_time", "end_time", "decision_time"}


SENSITIVE_KEY_RE = re.compile(
    r"(phone|mobile|email|contact_info|contact_phone|contact_email|"
    r"(^contact$|contact_|_contact)|id_card|identity|bank|password|passwd|"
    r"secret|api_key|token|salary|price|unit_price|contract_amount|cost|credential)",
    re.IGNORECASE,
)
_SECRET_KEY_RE = re.compile(r"(password|passwd|secret|token|api_key|credential|private_key)", re.I)

_OK = object()


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _as_list(doc: Any, key: str) -> list:
    if isinstance(doc, dict):
        items = doc.get(key)
        return items if isinstance(items, list) else []
    return doc if isinstance(doc, list) else []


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


def _record_id(record: Any) -> str:
    if isinstance(record, Record):
        return str(record.id)
    if isinstance(record, Mapping):
        return str(record.get("record_id") or record.get("id") or "")
    return str(getattr(record, "id", ""))


def _record_fields(record: Any) -> dict[str, Any]:
    if isinstance(record, Record):
        return dict(record.fields or {})
    if isinstance(record, Mapping):
        if isinstance(record.get("fields"), Mapping):
            return dict(record["fields"])
        return dict(record)
    return dict(getattr(record, "fields", None) or {})


def _json_str(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, default=str)


def _truncate(value: Any, limit: int = 300) -> Any:
    if isinstance(value, str):
        return value if len(value) <= limit else value[:limit] + "..."
    if isinstance(value, Mapping):
        return {k: _truncate(v, limit) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_truncate(v, limit) for v in value[:50]]
    return value


def _scrub_secrets(value: Any, limit: int = 300) -> Any:
    if isinstance(value, Mapping):
        out = {}
        for key, item in value.items():
            if _SECRET_KEY_RE.search(str(key)):
                out[key] = "***"
            else:
                out[key] = _scrub_secrets(item, limit)
        return out
    if isinstance(value, (list, tuple)):
        return [_scrub_secrets(v, limit) for v in value[:50]]
    if isinstance(value, str):
        return value if len(value) <= limit else value[:limit] + "..."
    return value


# ---------------------------------------------------------------------------
# Output sanitization (SEC12)
# ---------------------------------------------------------------------------

_BLOCK_TAG_RE = re.compile(
    r"<\s*(script|style|iframe|object|embed|template|svg)\b[^>]*>.*?<\s*/\s*\1\s*>",
    re.IGNORECASE | re.DOTALL,
)
_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_TAG_RE = re.compile(r"<\s*/?\s*[a-zA-Z][^>]*>")
_MD_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\([^)]*\)")
_MD_LINK_RE = re.compile(r"\[([^\]]*)\]\(\s*([^)\s]+)(?:\s+\"[^\"]*\")?\s*\)")
_DANGEROUS_URL_RE = re.compile(
    r"(?i)\b(?:javascript|vbscript|data|file)\s*:[^\s<>\"')]*",
)


def _safe_link(label: str, url: str) -> str:
    lower = url.strip().lower()
    if lower.startswith(("http://", "https://", "mailto:")):
        return f"{label} ({url.strip()})" if label.strip() else url.strip()
    return label


def sanitize_output(text: Any) -> str:
    """Strip HTML / dangerous URLs from model/user output (renders as plain text)."""
    if text is None:
        return ""
    if not isinstance(text, str):
        text = str(text)
    cleaned = text
    for _ in range(3):
        previous = cleaned
        cleaned = _BLOCK_TAG_RE.sub("", cleaned)
        cleaned = _COMMENT_RE.sub("", cleaned)
        cleaned = _MD_IMAGE_RE.sub(lambda m: m.group(1), cleaned)
        cleaned = _MD_LINK_RE.sub(lambda m: _safe_link(m.group(1), m.group(2)), cleaned)
        cleaned = _TAG_RE.sub("", cleaned)
        if cleaned == previous:
            break
    cleaned = _DANGEROUS_URL_RE.sub("", cleaned)
    cleaned = html.unescape(cleaned)
    cleaned = _TAG_RE.sub("", cleaned)
    cleaned = _DANGEROUS_URL_RE.sub("", cleaned)
    # Strip control characters except newlines/tabs.
    cleaned = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", cleaned)
    return cleaned.strip()


# ---------------------------------------------------------------------------
# Sensitive data minimization
# ---------------------------------------------------------------------------

def _field_is_sensitive(spec: Mapping[str, Any] | None, key: str) -> bool:
    if isinstance(spec, Mapping):
        if spec.get("sensitive") is True:
            return True
        meta = spec.get("meta")
        if isinstance(meta, Mapping) and (meta.get("sensitive") is True or meta.get("sensitivity") in ("sensitive", "high", "secret", "confidential")):
            return True
    return bool(SENSITIVE_KEY_RE.search(key))


def _mask_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {k: ("***" if SENSITIVE_KEY_RE.search(str(k)) else _mask_value(v)) for k, v in value.items()}
    if isinstance(value, list):
        return [_mask_value(v) for v in value]
    return "***"


def _mask_nested(value: Any) -> Any:
    """Mask sensitive keys inside non-sensitive structured values only."""
    if isinstance(value, Mapping):
        return {
            k: ("***" if SENSITIVE_KEY_RE.search(str(k)) else _mask_nested(v))
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_mask_nested(v) for v in value]
    return value


def redact_fields(
    entity: str,
    fields: Sequence[str] | None,
    data: Mapping[str, Any] | None,
    *,
    definitions: Mapping[str, Any] | None = None,
    entity_spec: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Trim ``data`` to ``fields`` (or all keys) and mask sensitive values.

    ``entity_spec`` is the normalized entity dict (``fields`` list/specs + ``meta``);
    when omitted, it is looked up from ``definitions`` when available.
    """
    data = dict(data or {})
    spec_map: dict[str, dict[str, Any]] = {}
    entity_sensitive: set[str] = set()
    if entity_spec is None and definitions is not None:
        entity_spec = _find_entity_spec(definitions, entity)
    if isinstance(entity_spec, Mapping):
        raw_fields = entity_spec.get("fields")
        if isinstance(raw_fields, Mapping):
            raw_fields = list(raw_fields.values())
        for item in raw_fields or []:
            if isinstance(item, str):
                spec_map[item] = {"key": item}
            elif isinstance(item, Mapping):
                key = item.get("key") or item.get("code") or item.get("name")
                if key:
                    spec_map[str(key)] = dict(item)
        meta = entity_spec.get("meta")
        if isinstance(meta, Mapping):
            raw_sensitive = meta.get("sensitive_fields") or meta.get("sensitive")
            if isinstance(raw_sensitive, (list, tuple, set, frozenset)):
                entity_sensitive.update(str(x) for x in raw_sensitive)
    selected = list(fields) if fields is not None else list(data.keys())
    out: dict[str, Any] = {}
    for key in selected:
        if key not in data and fields is None:
            continue
        value = data.get(key)
        if key in entity_sensitive or _field_is_sensitive(spec_map.get(key), key):
            out[key] = _mask_value(value)
        else:
            out[key] = _mask_nested(value)
    return out


def _find_entity_spec(definitions: Mapping[str, Any] | None, entity: str) -> dict[str, Any] | None:
    for item in _as_list((definitions or {}).get("entities"), "entities"):
        if isinstance(item, Mapping) and (item.get("key") or item.get("code") or item.get("name")) == entity:
            return dict(item)
    return None


def _sensitive_keys_for(entity_spec: Mapping[str, Any] | None, keys: Sequence[str]) -> list[str]:
    spec_map: dict[str, dict[str, Any]] = {}
    entity_sensitive: set[str] = set()
    if isinstance(entity_spec, Mapping):
        raw = entity_spec.get("fields")
        if isinstance(raw, Mapping):
            raw = list(raw.values())
        for item in raw or []:
            if isinstance(item, Mapping):
                key = item.get("key") or item.get("code") or item.get("name")
                if key:
                    spec_map[str(key)] = dict(item)
        meta = entity_spec.get("meta")
        if isinstance(meta, Mapping):
            raw_sensitive = meta.get("sensitive_fields") or meta.get("sensitive")
            if isinstance(raw_sensitive, (list, tuple, set, frozenset)):
                entity_sensitive.update(str(x) for x in raw_sensitive)
    return [k for k in keys if k in entity_sensitive or _field_is_sensitive(spec_map.get(k), k)]


# ---------------------------------------------------------------------------
# B12 audit helper (shared with AgentRunner / QAService)
# ---------------------------------------------------------------------------

async def write_b12_audit(
    adapter: PlatformAdapter,
    ctx: AdapterContext,
    table_ref: TableRef | None,
    *,
    action: str,
    object_type: str,
    object_id: Any = None,
    actor_type: str = "ai_agent",
    actor_id: Any = "ai_agent",
    before: Any = None,
    after: Any = None,
    request_id: str | None = None,
    source_ref: str | None = None,
    pack_id: str | None = None,
    pack_version: str | None = None,
    result: str = "success",
    reason: str | None = None,
    is_sensitive: bool = False,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    if table_ref is None:
        return None
    now = _now_iso()
    row: dict[str, Any] = {
        "actor_type": actor_type,
        "actor_id": "" if actor_id is None else str(actor_id),
        "platform": getattr(adapter, "platform", None) or ctx.platform,
        "action": action,
        "object_type": object_type,
        "object_id": None if object_id is None else str(object_id),
        "before_json": _json_str(_scrub_secrets(before)) if before is not None else None,
        "after_json": _json_str(_scrub_secrets(after)) if after is not None else None,
        "before_value": _json_str(_scrub_secrets(before)) if before is not None else None,
        "after_value": _json_str(_scrub_secrets(after)) if after is not None else None,
        "request_id": request_id or source_ref or ctx.request_id,
        "source_ref": source_ref,
        "pack_id": pack_id,
        "pack_version": pack_version,
        "result": result,
        "reason": reason,
        "is_sensitive": bool(is_sensitive),
        "created_at": now,
        "occurred_at": now,
    }
    if extra:
        for key, value in extra.items():
            if key not in row:
                if _SECRET_KEY_RE.search(str(key)):
                    row[key] = "***"
                else:
                    row[key] = _scrub_secrets(value) if not isinstance(value, bool) else value
    try:
        rec = await adapter.create_record(ctx, table_ref, row)
        return {"record_id": rec.id, "action": action}
    except Exception:  # noqa: BLE001 - best-effort audit; existing RecordService logs too
        logger.warning("B12 audit write failed for %s/%s", object_type, action, exc_info=True)
        return None


# ---------------------------------------------------------------------------
# DB helpers (used by from_installed_pack and runner fallbacks)
# ---------------------------------------------------------------------------

def resolve_table_ref_from_db(db: Any, tenant_id: int | None, key: str) -> TableRef | None:
    if db is None or tenant_id is None:
        return None
    try:
        from app.models import PackInstalledAsset
    except Exception:  # pragma: no cover
        return None
    row = (
        db.query(PackInstalledAsset)
        .filter(
            PackInstalledAsset.tenant_id == tenant_id,
            PackInstalledAsset.asset_type == "table",
            PackInstalledAsset.asset_key == key,
            PackInstalledAsset.status == "active",
        )
        .order_by(PackInstalledAsset.id.desc())
        .first()
    )
    if row is None or not isinstance(row.platform_ref, Mapping):
        return None
    ref = row.platform_ref
    table_id = ref.get("table_id") or ref.get("id")
    if not table_id:
        return None
    return TableRef(table_id=str(table_id), name=str(ref.get("name") or key), key=key)


def _merge_installed_definitions(db: Any, tenant_id: int | None, definitions: dict[str, Any]) -> dict[str, Any]:
    if db is None or tenant_id is None:
        return definitions
    try:
        from app.models import PackInstalledDefinition
    except Exception:  # pragma: no cover
        return definitions
    rows = (
        db.query(PackInstalledDefinition)
        .filter(PackInstalledDefinition.tenant_id == tenant_id)
        .order_by(PackInstalledDefinition.id.asc())
        .all()
    )
    if not rows:
        return definitions
    merged = dict(definitions or {})
    agents = [dict(a) for a in _as_list(merged.get("agents"), "agents") if isinstance(a, Mapping)]
    for row in rows:
        if row.def_type == "agent" and isinstance(row.body_json, Mapping):
            body = dict(row.body_json)
            key = body.get("key") or row.code
            body["key"] = key
            for idx, existing in enumerate(agents):
                if existing.get("key") == key:
                    agents[idx] = {**existing, **body}
                    break
            else:
                agents.append(body)
    merged["agents"] = {"agents": agents} if isinstance(merged.get("agents"), Mapping) or "agents" not in merged else agents
    return merged


# ---------------------------------------------------------------------------
# Tool gateway
# ---------------------------------------------------------------------------

def _input_schema_for_tool(name: str) -> dict[str, Any]:
    schemas: dict[str, dict[str, Any]] = {
        "read_entity": {
            "type": "object",
            "properties": {
                "entity": {"type": "string"},
                "fields": {"type": "array", "items": {"type": "string"}},
                "filters": {},
                "order": {"oneOf": [{"type": "string"}, {"type": "array", "items": {"type": "string"}}]},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200},
            },
            "required": ["entity"],
            "additionalProperties": False,
        },
        "query_aggregate": {
            "type": "object",
            "properties": {
                "entity": {"type": "string"},
                "group_by": {"type": "array", "items": {"type": "string"}},
                "aggregates": {"type": "array", "items": {"type": "object"}},
                "filters": {},
                "time": {"type": "object"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 1000},
            },
            "required": ["entity", "aggregates"],
            "additionalProperties": False,
        },
        "search_records": {
            "type": "object",
            "properties": {
                "q": {"type": "string"},
                "entity": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200},
            },
            "required": ["q"],
            "additionalProperties": False,
        },
        "get_record_detail": {
            "type": "object",
            "properties": {
                "entity": {"type": "string"},
                "id": {"type": "string"},
            },
            "required": ["entity", "id"],
            "additionalProperties": False,
        },
        "get_work_calendar": {
            "type": "object",
            "properties": {
                "start_date": {"type": "string"},
                "end_date": {"type": "string"},
            },
            "required": ["start_date", "end_date"],
            "additionalProperties": False,
        },
        "update_ai_summary": {
            "type": "object",
            "properties": {
                "entity": {"type": "string"},
                "id": {"type": "string"},
                "field": {"type": "string"},
                "summary": {"type": "string"},
            },
            "required": ["entity", "id", "field", "summary"],
            "additionalProperties": False,
        },
        "update_ai_impact_summary": {
            "type": "object",
            "properties": {
                "entity": {"type": "string"},
                "id": {"type": "string"},
                "field": {"type": "string"},
                "summary": {"type": "string"},
            },
            "required": ["entity", "id", "field", "summary"],
            "additionalProperties": False,
        },
        "create_outbox_notification": {
            "type": "object",
            "properties": {
                "rule_node": {"type": "string"},
                "recipients": {"type": "array", "items": {"type": "string"}},
                "template_code": {"type": "string"},
                "vars": {"type": "object"},
                "object_ref": {},
                "dedupe_key": {"type": "string"},
            },
            "required": ["rule_node", "recipients", "template_code"],
            "additionalProperties": False,
        },
    }
    return schemas.get(name, {"type": "object", "properties": {}, "additionalProperties": False})


TOOL_DESCRIPTIONS: dict[str, str] = {
    "read_entity": "Read records of a whitelisted entity with field trimming, filters, ordering and limit<=200.",
    "query_aggregate": "Aggregate whitelisted entity records (count/sum/avg/min/max) grouped by whitelisted fields.",
    "search_records": "Search records by main object code/name/number fields.",
    "get_record_detail": "Get one record with redacted related-record summaries.",
    "get_work_calendar": "Read work calendar days between start_date and end_date.",
    "update_ai_summary": "Write an AI-owned summary field (ai_* / meta.ai_fields) on an allowlisted entity.",
    "update_ai_impact_summary": "Write an AI-owned impact summary field on an allowlisted change entity.",
    "create_outbox_notification": "Create a pending B9 notification outbox record; never sends directly.",
}


class ToolGateway:
    """Service-side tool gateway S1-S10 for the Agent runtime and QA.

    Model-recoverable errors (bad arguments, limits, unknown fields, missing
    records, platform errors) are returned by ``call_tool`` as
    ``{"ok": False, "error": {"code", "message", "details"}}``. Permission
    denials (unknown/disallowed tool, disallowed entity/field write, role or
    tenant/binding gate failures) raise ``AppError`` (403/423).
    """

    def __init__(
        self,
        adapter: PlatformAdapter,
        ctx: AdapterContext,
        table_refs: Mapping[str, Any],
        definitions: Mapping[str, Any] | None = None,
        tenant_roles: set[str] | None = None,
        agent_code: str = "",
        audit_table_ref: TableRef | Mapping[str, Any] | None = None,
        max_rows: int = 200,
        *,
        write_gate: WriteGate | None = None,
        tenant: Any = None,
        binding: Any = None,
        max_summary_length: int = 4000,
        search_scan_limit: int = 5000,
        aggregate_scan_limit: int = 50000,
        redact: bool = True,
    ) -> None:
        self.adapter = adapter
        self.ctx = ctx
        self.table_refs: dict[str, TableRef] = {}
        for key, value in (table_refs or {}).items():
            ref = _as_table_ref(value)
            if ref is not None:
                self.table_refs[str(key)] = ref
        self.definitions: dict[str, Any] = dict(definitions or {})
        self.tenant_roles = set(tenant_roles) if tenant_roles is not None else None
        self.agent_code = agent_code or ""
        self.audit_table_ref = _as_table_ref(audit_table_ref) if audit_table_ref is not None else self.table_refs.get("base_operation_log")
        self.b13_table_ref = self.table_refs.get("base_agent_run")
        self.max_rows = max_rows
        self.max_summary_length = max_summary_length
        self.search_scan_limit = search_scan_limit
        self.aggregate_scan_limit = aggregate_scan_limit
        self.redact = redact
        # Shortcut: callers that omit tenant/binding get an active default;
        # API wiring / from_installed_pack must pass the real tenant/binding.
        self.tenant = tenant if tenant is not None else {"status": "active"}
        self.binding = binding if binding is not None else {"status": "active"}
        self.write_gate = write_gate or WriteGate()
        self.call_log: list[dict[str, Any]] = []
        self.evidence_by_run: dict[str, dict[tuple[str, str], dict[str, Any]]] = {}

        self._entities: dict[str, dict[str, Any]] = {}
        for item in _as_list(self.definitions.get("entities"), "entities"):
            if isinstance(item, Mapping) and (item.get("key") or item.get("code")):
                self._add_entity(dict(item))
        for key in self.table_refs:
            if key in self._entities:
                continue
            base = BASE_TABLE_MAP.get(key)
            if base is not None:
                self._add_entity({
                    "key": key,
                    "label": base.label or key,
                    "fields": [
                        {"key": f.key, "label": f.label, "type": f.type, "meta": dict(f.meta)}
                        for f in base.fields
                    ],
                    "meta": {},
                })
        self.agents: dict[str, dict[str, Any]] = {}
        for agent in _as_list(self.definitions.get("agents"), "agents"):
            if isinstance(agent, Mapping) and (agent.get("key") or agent.get("code")):
                key = str(agent.get("key") or agent.get("code"))
                self.agents[key] = dict(agent)
        self._main_meta_cache: tuple[str | None, str | None] | None = None

    # --- installed pack helper -----------------------------------------
    @classmethod
    def from_installed_pack(
        cls,
        db: Any,
        tenant: Any,
        binding: Any,
        adapter: PlatformAdapter,
        *,
        agent_code: str = "",
        definitions: Mapping[str, Any] | None = None,
        tenant_roles: set[str] | None = None,
        write_gate: WriteGate | None = None,
        max_rows: int = 200,
        audit_table_ref: Any = None,
        include_base_table_entities: bool = True,
    ) -> "ToolGateway":
        from app.models import PackInstalledAsset, PackRegistry, Tenant, TenantPackBinding
        from app.v1.pack.registry import PackRegistryService

        tenant_obj = tenant
        if isinstance(tenant, int):
            tenant_obj = db.get(Tenant, tenant)
        if tenant_obj is None:
            raise AppError(ErrorCode.NOT_FOUND, "tenant not found", 404)
        tenant_id = getattr(tenant_obj, "id", tenant)

        binding_obj = binding
        if isinstance(binding, int):
            binding_obj = db.get(TenantPackBinding, binding)
        if binding_obj is None and db is not None:
            binding_obj = (
                db.query(TenantPackBinding)
                .filter(
                    TenantPackBinding.tenant_id == tenant_id,
                    TenantPackBinding.binding_status.in_(("installing", "active", "frozen", "switching")),
                )
                .order_by(TenantPackBinding.id.desc())
                .first()
            )

        table_refs: dict[str, TableRef] = {}
        if db is not None:
            query = db.query(PackInstalledAsset).filter(
                PackInstalledAsset.tenant_id == tenant_id,
                PackInstalledAsset.asset_type == "table",
                PackInstalledAsset.status == "active",
            )
            pack_id = getattr(binding_obj, "pack_id", None) if binding_obj is not None else None
            pack_version = getattr(binding_obj, "pack_version", None) if binding_obj is not None else None
            rows = query.order_by(PackInstalledAsset.id.asc()).all()
            for row in rows:
                if pack_id and row.pack_id == pack_id and pack_version and row.pack_version not in (pack_version, None):
                    continue
                ref = row.platform_ref if isinstance(row.platform_ref, Mapping) else {}
                table_id = ref.get("table_id") or ref.get("id")
                if not table_id:
                    continue
                table_refs[row.asset_key] = TableRef(
                    table_id=str(table_id), name=str(ref.get("name") or row.asset_key), key=row.asset_key
                )

        defs: dict[str, Any] = dict(definitions or {})
        if not defs and db is not None and binding_obj is not None:
            pack = None
            try:
                pack = (
                    db.query(PackRegistry)
                    .filter(
                        PackRegistry.pack_id == binding_obj.pack_id,
                        PackRegistry.version == binding_obj.pack_version,
                    )
                    .order_by(PackRegistry.id.desc())
                    .first()
                )
            except Exception:  # noqa: BLE001
                pack = None
            if pack is not None:
                defs = dict(PackRegistryService.get_definitions(pack) or {})
        if include_base_table_entities and not defs:
            defs["entities"] = {"entities": [
                {"key": spec.key, "label": spec.label, "fields": [
                    {"key": f.key, "label": f.label, "type": f.type, "meta": dict(f.meta)} for f in spec.fields
                ]}
                for spec in BASE_TABLE_SPECS if spec.key in table_refs
            ]}
        defs = _merge_installed_definitions(db, tenant_id, defs)

        ctx = AdapterContext(
            tenant_id=tenant_id,
            platform=getattr(tenant_obj, "platform", None) or getattr(adapter, "platform", "unknown"),
        )
        audit_ref = _as_table_ref(audit_table_ref) if audit_table_ref is not None else table_refs.get("base_operation_log")
        gw = cls(
            adapter, ctx, table_refs, defs,
            tenant_roles=tenant_roles, agent_code=agent_code,
            audit_table_ref=audit_ref, max_rows=max_rows,
            write_gate=write_gate, tenant=tenant_obj, binding=binding_obj,
        )
        return gw

    # --- internal model helpers ----------------------------------------
    def _add_entity(self, raw: dict[str, Any]) -> None:
        key = str(raw.get("key") or raw.get("code"))
        raw["key"] = key
        raw_fields = raw.get("fields")
        if isinstance(raw_fields, Mapping):
            raw_fields = list(raw_fields.values())
        fields: list[dict[str, Any]] = []
        for item in raw_fields or []:
            if isinstance(item, str):
                f = {"key": item}
            elif isinstance(item, Mapping):
                f = dict(item)
                f["key"] = str(f.get("key") or f.get("code") or f.get("name") or "")
            else:
                continue
            if not f["key"]:
                continue
            f["meta"] = dict(f.get("meta") or {})
            fields.append(f)
        meta = raw.get("meta") if isinstance(raw.get("meta"), Mapping) else {}
        self._entities[key] = {
            "key": key,
            "label": raw.get("label") or raw.get("name") or key,
            "main_object": bool(raw.get("main_object")),
            "fields": fields,
            "field_map": {f["key"]: f for f in fields},
            "meta": dict(meta),
            "raw": raw,
        }

    def _entity(self, entity: str) -> dict[str, Any] | None:
        return self._entities.get(entity)

    def _field_keys(self, entity: str) -> list[str]:
        spec = self._entity(entity)
        return [f["key"] for f in spec["fields"]] if spec else list(self._entities.get(entity, {}).get("field_map", {}))

    def _main_object(self) -> tuple[str | None, str | None]:
        if self._main_meta_cache is not None:
            return self._main_meta_cache
        main_entity = None
        for key, spec in self._entities.items():
            if spec.get("main_object"):
                main_entity = key
                break
        if main_entity is None:
            states_doc = self.definitions.get("states")
            if isinstance(states_doc, Mapping):
                cand = states_doc.get("entity")
                if isinstance(cand, str) and cand in self._entities:
                    main_entity = cand
            for key in self._entities:
                if key.startswith("base_"):
                    continue
                if main_entity is None:
                    main_entity = key
                if key.endswith("_project"):
                    main_entity = key
                    break
        main_field = None
        if main_entity:
            fields = self._entities[main_entity]["fields"]
            for f in fields:
                if f.get("meta", {}).get("coding_rule"):
                    main_field = f["key"]
                    break
            if main_field is None:
                for f in fields:
                    if f.get("unique") is True and f.get("type") in (None, "string", "text"):
                        main_field = f["key"]
                        break
            if main_field is None:
                for f in fields:
                    if f["key"] in ("no", "code") or f["key"].endswith("_no"):
                        main_field = f["key"]
                        break
            if main_field is None:
                for f in fields:
                    if f.get("type") in (None, "string", "text"):
                        main_field = f["key"]
                        break
        self._main_meta_cache = (main_entity, main_field)
        return self._main_meta_cache

    def _entity_code_field(self, entity: str) -> str | None:
        spec = self._entity(entity)
        if not spec:
            return None
        fields = spec["fields"]
        for f in fields:
            if f.get("meta", {}).get("coding_rule"):
                return f["key"]
        for f in fields:
            if f.get("unique") is True and f.get("type") in (None, "string", "text"):
                return f["key"]
        for f in fields:
            if f["key"] in ("no", "code", "name", "title") or f["key"].endswith(("_no", "_code", "_name")):
                return f["key"]
        for f in fields:
            if f["key"] in ("date", "work_date") or f["key"].endswith("_date"):
                return f["key"]
        for f in fields:
            if f.get("type") in (None, "string", "text"):
                return f["key"]
        return None

    def _main_code_for(self, entity: str, fields: Mapping[str, Any]) -> str:
        _, main_field = self._main_object()
        if main_field and fields.get(main_field) not in (None, ""):
            return str(fields.get(main_field))
        own = self._entity_code_field(entity)
        if own and fields.get(own) not in (None, ""):
            return str(fields.get(own))
        rid = fields.get("id") or fields.get("record_id")
        return "" if rid is None else str(rid)

    def _platform_link(self, entity: str, record_id: str) -> str:
        ref = self.table_refs.get(entity)
        table_id = ref.table_id if ref else entity
        platform = getattr(self.adapter, "platform", None) or self.ctx.platform or "platform"
        return f"{API_PREFIX}/platform/{platform}/tenants/{self.ctx.tenant_id}/tables/{table_id}/records/{record_id}"

    # --- agent / role / entity checks ----------------------------------
    def _guard_role(self, role: str | None) -> None:
        if self.tenant_roles is None:
            return
        if not role or role not in self.tenant_roles:
            raise AppError(
                ErrorCode.FORBIDDEN,
                f"role is not allowed to use tools: {role}",
                403,
                {"role": role, "allowed_roles": sorted(self.tenant_roles)},
            )

    def _effective_agent_code(self, agent_code: str | None) -> str:
        return self.agent_code if agent_code is None else (agent_code or "")

    def _ensure_agent(self, agent_code: str) -> dict[str, Any] | None:
        if not agent_code:
            return None
        agent = self.agents.get(agent_code)
        if agent is None:
            raise AppError(
                ErrorCode.FORBIDDEN, f"unknown agent: {agent_code}", 403,
                {"agent_code": agent_code},
            )
        if agent.get("enabled") is False:
            raise AppError(ErrorCode.FORBIDDEN, f"agent is disabled: {agent_code}", 403,
                           {"agent_code": agent_code})
        return agent

    def _read_entities_for(self, agent_code: str) -> set[str]:
        if not agent_code:
            return set(self._entities)
        agent = self.agents.get(agent_code)
        if agent is None:
            return set()
        if "read_entities" not in agent:
            return set(self._entities)
        raw = agent.get("read_entities") or []
        return {str(e) for e in raw} & set(self._entities)

    def _write_tools_for(self, agent_code: str) -> set[str]:
        if not agent_code:
            return set(WRITE_TOOLS)
        agent = self.agents.get(agent_code)
        if agent is None:
            return set()
        return {str(t) for t in (agent.get("write_tools") or [])}

    def _require_read_entity(self, entity: Any, agent_code: str) -> tuple[str, TableRef]:
        if not isinstance(entity, str) or not entity:
            raise AppError(ErrorCode.VALIDATION_ERROR, "entity must be a non-empty string", 422)
        allowed = self._read_entities_for(agent_code)
        if entity not in self._entities or entity not in allowed:
            raise AppError(
                ErrorCode.FORBIDDEN, f"entity is not allowed: {entity}", 403,
                {"entity": entity, "allowed_entities": sorted(allowed)},
            )
        ref = self.table_refs.get(entity)
        if ref is None:
            raise AppError(ErrorCode.NOT_FOUND, f"no table mapping for entity: {entity}", 404,
                           {"entity": entity})
        return entity, ref

    def _ai_fields(self, entity: str) -> set[str]:
        spec = self._entity(entity)
        if not spec:
            return set()
        if entity in NON_AI_WRITE_ENTITIES:
            return set()
        meta = spec.get("meta") or {}
        meta_fields: set[str] = set()
        raw_ai = meta.get("ai_fields")
        if isinstance(raw_ai, (list, tuple, set, frozenset)):
            for item in raw_ai:
                if isinstance(item, str):
                    meta_fields.add(item)
                elif isinstance(item, Mapping):
                    k = item.get("field") or item.get("key")
                    if isinstance(k, str):
                        meta_fields.add(k)
        if isinstance(raw_ai, Mapping):
            meta_fields.update(str(k) for k in raw_ai.keys())
        out: set[str] = set()
        for f in spec["fields"]:
            key = f["key"]
            if _forbidden_field_name(key):
                continue
            ftype = f.get("type")
            if ftype not in (None, "string", "text"):
                continue
            fmeta = f.get("meta") or {}
            allowed = (
                key.startswith("ai_")
                or key in meta_fields
                or fmeta.get("ai_writable") is True
                or fmeta.get("ai_owned") is True
            )
            if allowed:
                out.add(key)
        return out

    def _allowed_write_entity(self, entity: str) -> TableRef:
        if not isinstance(entity, str) or not entity:
            raise AppError(ErrorCode.VALIDATION_ERROR, "entity must be a non-empty string", 422)
        spec = self._entity(entity)
        if spec is None or entity in NON_AI_WRITE_ENTITIES:
            raise AppError(ErrorCode.WRITE_FORBIDDEN, f"entity is not AI-writable: {entity}", 403,
                           {"entity": entity})
        if not self._ai_fields(entity):
            raise AppError(ErrorCode.WRITE_FORBIDDEN, f"entity has no AI-owned fields: {entity}", 403,
                           {"entity": entity})
        ref = self.table_refs.get(entity)
        if ref is None:
            raise AppError(ErrorCode.NOT_FOUND, f"no table mapping for entity: {entity}", 404,
                           {"entity": entity})
        return ref

    def _validate_ai_field(self, entity: str, field: Any, tool_name: str) -> str:
        if not isinstance(field, str) or not field:
            raise AppError(ErrorCode.VALIDATION_ERROR, "field must be a non-empty string", 422)
        spec = self._entity(entity)
        if spec is None or field not in spec["field_map"]:
            raise AppError(
                ErrorCode.WRITE_FORBIDDEN,
                f"field is not defined on entity {entity}: {field}", 403,
                {"entity": entity, "field": field},
            )
        fspec = spec["field_map"][field]
        if _forbidden_field_name(field):
            raise AppError(
                ErrorCode.WRITE_FORBIDDEN,
                f"writing human/status/quantity/date fields is forbidden: {field}", 403,
                {"entity": entity, "field": field},
            )
        fmeta = fspec.get("meta") or {}
        if fspec.get("type") not in (None, "string", "text"):
            raise AppError(
                ErrorCode.WRITE_FORBIDDEN,
                f"only AI summary text fields are writable: {field}", 403,
                {"entity": entity, "field": field, "type": fspec.get("type")},
            )
        if field not in self._ai_fields(entity):
            raise AppError(
                ErrorCode.WRITE_FORBIDDEN,
                f"field is not AI-owned: {field}", 403,
                {"entity": entity, "field": field},
            )
        expected_tool = fmeta.get("ai_tool")
        if expected_tool and expected_tool != tool_name:
            raise AppError(
                ErrorCode.WRITE_FORBIDDEN,
                f"field {field} must be written via {expected_tool}", 403,
                {"entity": entity, "field": field, "required_tool": expected_tool},
            )
        return field

    # --- validation helpers --------------------------------------------
    @staticmethod
    def _validate_limit(limit: Any, maximum: int, name: str = "limit") -> int:
        if isinstance(limit, bool) or not isinstance(limit, int):
            raise AppError(ErrorCode.VALIDATION_ERROR, f"{name} must be an integer", 422)
        if limit < 1 or limit > maximum:
            raise AppError(
                ErrorCode.VALIDATION_ERROR, f"{name} must be between 1 and {maximum}", 422,
                {"limit": limit, "max": maximum},
            )
        return limit

    def _validate_fields(self, entity: str, fields: Any) -> list[str]:
        known = self._field_keys(entity)
        if fields is None:
            return known
        if isinstance(fields, str):
            fields = [fields]
        if not isinstance(fields, (list, tuple)):
            raise AppError(ErrorCode.VALIDATION_ERROR, "fields must be a list of field names", 422)
        out: list[str] = []
        unknown: list[str] = []
        for f in fields:
            if not isinstance(f, str) or not f:
                raise AppError(ErrorCode.VALIDATION_ERROR, "fields entries must be non-empty strings", 422)
            if f not in known:
                unknown.append(f)
            elif f not in out:
                out.append(f)
        if unknown:
            raise AppError(
                ErrorCode.VALIDATION_ERROR, f"unknown fields: {', '.join(unknown)}", 422,
                {"unknown_fields": unknown, "allowed_fields": known},
            )
        return out

    def _allowed_filter_field(self, entity: str, field: Any) -> str:
        if not isinstance(field, str) or not field:
            raise AppError(ErrorCode.VALIDATION_ERROR, "filter field must be a non-empty string", 422)
        if field == "record_id":
            return "id"
        known = set(self._field_keys(entity)) | {"id", "created_at", "updated_at"}
        if field not in known:
            raise AppError(ErrorCode.VALIDATION_ERROR, f"unknown filter field: {field}", 422,
                           {"field": field, "allowed_fields": sorted(known)})
        return field

    def _normalize_filters(self, entity: str, filters: Any) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        if filters is None:
            return {}, []
        entries: list[dict[str, Any]] = []
        if isinstance(filters, Mapping):
            for key, value in filters.items():
                if isinstance(value, Mapping) and ("op" in value or "operator" in value):
                    entries.append({"field": key, "op": value.get("op") or value.get("operator"), "value": value.get("value")})
                else:
                    entries.append({"field": key, "op": "eq", "value": value})
        elif isinstance(filters, (list, tuple)):
            for item in filters:
                if not isinstance(item, Mapping):
                    raise AppError(ErrorCode.VALIDATION_ERROR, "filter entries must be objects", 422)
                entries.append({
                    "field": item.get("field"),
                    "op": item.get("op") or item.get("operator") or "eq",
                    "value": item.get("value"),
                })
        else:
            raise AppError(ErrorCode.VALIDATION_ERROR, "filters must be an object or list", 422)
        eq: dict[str, Any] = {}
        dsl: list[dict[str, Any]] = []
        aliases = {"==": "eq", "=": "eq", "!=": "ne", "<>": "ne", ">": "gt", ">=": "gte", "<": "lt", "<=": "lte"}
        allowed_ops = {"eq", "ne", "in", "not_in", "contains", "gt", "gte", "lt", "lte"}
        for entry in entries:
            field = self._allowed_filter_field(entity, entry["field"])
            op_raw = entry["op"]
            if not isinstance(op_raw, str):
                raise AppError(ErrorCode.VALIDATION_ERROR, "filter op must be a string", 422)
            op = aliases.get(op_raw, op_raw.lower())
            if op not in allowed_ops:
                raise AppError(ErrorCode.VALIDATION_ERROR, f"unsupported filter op: {op_raw}", 422)
            value = entry["value"]
            if op in ("in", "not_in"):
                if not isinstance(value, (list, tuple, set, frozenset)):
                    raise AppError(ErrorCode.VALIDATION_ERROR, f"filter op {op} requires a list value", 422)
                value = list(value)
            if op == "eq" and field not in eq:
                eq[field] = value
            else:
                dsl.append({"field": field, "op": op, "value": value})
        return eq, dsl

    def _normalize_order(self, entity: str, order: Any) -> list[str]:
        if order is None:
            return []
        raws = [order] if isinstance(order, str) else list(order) if isinstance(order, (list, tuple)) else None
        if raws is None:
            raise AppError(ErrorCode.VALIDATION_ERROR, "order must be a string or list of strings", 422)
        out: list[str] = []
        for item in raws:
            if not isinstance(item, str) or not item.strip():
                raise AppError(ErrorCode.VALIDATION_ERROR, "order entries must be non-empty strings", 422)
            desc = item.strip().startswith("-")
            field = item.strip().lstrip("+-")
            field = self._allowed_filter_field(entity, field)
            out.append(("-" if desc else "") + field)
        return out

    # --- filter evaluation ---------------------------------------------
    @staticmethod
    def _record_value(record: Any, field: str) -> Any:
        fields = _record_fields(record)
        if field in ("id", "record_id"):
            return _record_id(record)
        return fields.get(field)

    @staticmethod
    def _to_number(value: Any) -> int | float | None:
        if isinstance(value, bool) or value is None:
            return None
        if isinstance(value, (int, float)):
            return value
        if isinstance(value, str):
            text = value.strip()
            if not text:
                return None
            try:
                return int(text)
            except ValueError:
                try:
                    return float(text)
                except ValueError:
                    return None
        return None

    def _time_value(self, value: Any) -> datetime | None:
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
        else:
            return None
        if dt.tzinfo is not None:
            dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
        return dt

    def _match_filter(self, value: Any, op: str, target: Any) -> bool:
        if op == "eq":
            return value == target
        if op == "ne":
            return value != target
        if op == "in":
            return value in (target or [])
        if op == "not_in":
            return value not in (target or [])
        if op == "contains":
            if value is None:
                return False
            if isinstance(value, str) and isinstance(target, str):
                return target.lower() in value.lower()
            if isinstance(value, (list, tuple, set, frozenset)):
                return target in value
            return str(target).lower() in str(value).lower()
        left_dt, right_dt = self._time_value(value), self._time_value(target)
        if left_dt is not None and right_dt is not None and not isinstance(value, (int, float)):
            left, right = left_dt, right_dt
        else:
            left_n, right_n = self._to_number(value), self._to_number(target)
            if left_n is not None and right_n is not None and not isinstance(target, str):
                left, right = left_n, right_n
            elif left_n is not None and right_n is not None and isinstance(value, (int, float)):
                left, right = left_n, right_n
            else:
                if value is None or target is None:
                    return False
                left, right = str(value), str(target)
        if op == "gt":
            return left > right
        if op == "gte":
            return left >= right
        if op == "lt":
            return left < right
        if op == "lte":
            return left <= right
        return False

    def _matches_dsl(self, record: Any, dsl: Sequence[Mapping[str, Any]]) -> bool:
        for entry in dsl:
            value = self._record_value(record, entry["field"])
            if not self._match_filter(value, entry["op"], entry["value"]):
                return False
        return True

    # --- data access ---------------------------------------------------
    async def _map_platform(self, coro: Any) -> Any:
        try:
            return await coro
        except PlatformError as exc:
            raise AppError(
                exc.code or ErrorCode.INTERNAL_ERROR, exc.message or exc.code,
                exc.raw_status or 400, {"platform_code": exc.code},
            ) from exc

    async def _list_records(self, ref: TableRef, query: QuerySpec) -> Any:
        return await self._map_platform(self.adapter.list_records(self.ctx, ref, query))

    async def _get_record(self, ref: TableRef, record_id: str) -> Any:
        return await self._map_platform(self.adapter.get_record(self.ctx, ref, record_id))

    async def _create_record(self, ref: TableRef, data: dict[str, Any]) -> Any:
        return await self._map_platform(self.adapter.create_record(self.ctx, ref, data))

    async def _update_record(self, ref: TableRef, record_id: str, data: dict[str, Any], version: int | None = None) -> Any:
        return await self._map_platform(self.adapter.update_record(self.ctx, ref, record_id, data, version=version))

    async def _scan(
        self,
        ref: TableRef,
        eq_filters: Mapping[str, Any] | None = None,
        order_by: Sequence[str] | None = None,
        max_scan: int | None = None,
        *,
        return_meta: bool = False,
    ) -> Any:
        cap = max_scan or self.aggregate_scan_limit
        items: list[Any] = []
        cursor: str | None = None
        truncated = False
        while len(items) < cap:
            page = await self._list_records(ref, QuerySpec(
                filters=dict(eq_filters or {}), order_by=list(order_by or []),
                limit=min(500, cap - len(items)), cursor=cursor,
            ))
            items.extend(page.items)
            next_cursor = getattr(page, "next_cursor", None)
            if len(items) >= cap and next_cursor and next_cursor != cursor:
                truncated = True
            if not next_cursor or next_cursor == cursor:
                break
            cursor = next_cursor
        result = items[:cap]
        return (result, truncated) if return_meta else result

    # --- evidence ------------------------------------------------------
    def _evidence_key(self, run_id: str | None) -> str:
        return run_id if run_id is not None else "__default__"

    def _record_evidence(self, run_id: str | None, entity: str, raw_record: Any, raw_fields: Mapping[str, Any] | None = None) -> None:
        rid = _record_id(raw_record)
        if not rid:
            return
        bucket = self.evidence_by_run.setdefault(self._evidence_key(run_id), {})
        key = (entity, rid)
        if key in bucket:
            return
        fields = dict(raw_fields if raw_fields is not None else _record_fields(raw_record))
        bucket[key] = {
            "entity": entity,
            "record_id": rid,
            "main_object_code": self._main_code_for(entity, fields),
            "platform_link": self._platform_link(entity, rid),
        }

    def evidence_for(self, run_id: str | None = None) -> list[dict[str, Any]]:
        return list(self.evidence_by_run.get(self._evidence_key(run_id), {}).values())

    def clear_evidence(self, run_id: str | None = None) -> None:
        self.evidence_by_run.pop(self._evidence_key(run_id), None)

    # --- audit ---------------------------------------------------------
    async def _audit_call(
        self,
        tool: str,
        args_preview: Mapping[str, Any],
        run_id: str | None,
        actor_id: str,
        *,
        result: str,
        is_sensitive: bool = False,
        object_type: str | None = None,
        object_id: Any = None,
        before: Any = None,
        after: Any = None,
        reason: str | None = None,
    ) -> None:
        extra = {
            "tool": tool,
            "agent_code": self.agent_code or None,
            "arguments_json": _scrub_secrets(dict(args_preview or {})),
        }
        await write_b12_audit(
            self.adapter, self.ctx, self.audit_table_ref,
            action=tool, object_type=object_type or str((args_preview or {}).get("entity") or "tool"),
            object_id=object_id, actor_type="ai_agent", actor_id=actor_id,
            before=before, after=after, request_id=run_id or self.ctx.request_id,
            source_ref=run_id,
            pack_id=_binding_value(self.binding, "pack_id"),
            pack_version=_binding_value(self.binding, "pack_version"),
            result=result, reason=reason, is_sensitive=is_sensitive, extra=extra,
        )

    async def _invoke_tool(
        self,
        tool: str,
        args_preview: Mapping[str, Any],
        fn: Any,
        *,
        agent_code: str | None,
        run_id: str | None,
        actor_id: str,
        role: str | None,
    ) -> dict[str, Any]:
        code = self._effective_agent_code(agent_code)
        try:
            self._guard_role(role)
            self._ensure_agent(code)
            result, audit_info = await fn(code)
        except AppError as exc:
            permission = exc.code in PERMISSION_ERROR_CODES
            entity = (args_preview or {}).get("entity")
            oid = (args_preview or {}).get("id") or (args_preview or {}).get("record_id")
            await self._audit_call(
                tool, args_preview, run_id, actor_id,
                result="denied" if permission else "failed",
                object_type=str(entity) if isinstance(entity, str) and entity else "tool",
                object_id=oid, reason=f"{exc.code}: {exc.message}",
            )
            raise
        await self._audit_call(
            tool, args_preview, run_id, actor_id, result="success",
            is_sensitive=bool((audit_info or {}).get("is_sensitive")),
            object_type=(audit_info or {}).get("object_type"),
            object_id=(audit_info or {}).get("object_id"),
            before=(audit_info or {}).get("before"),
            after=(audit_info or {}).get("after"),
        )
        return result

    # --- read tools ----------------------------------------------------
    async def read_entity(
        self, entity: str, fields: Any = None, filters: Any = None, order: Any = None,
        limit: int = 200, *, run_id: str | None = None, actor_id: str = "ai_agent",
        role: str | None = "ai_agent", agent_code: str | None = None,
    ) -> dict[str, Any]:
        preview = {"entity": entity, "fields": fields, "filters": filters, "order": order, "limit": limit}
        return await self._invoke_tool(
            "read_entity", preview,
            lambda code: self._do_read_entity(entity, fields, filters, order, limit, run_id, code),
            agent_code=agent_code, run_id=run_id, actor_id=actor_id, role=role,
        )

    async def _do_read_entity(
        self, entity: str, fields: Any, filters: Any, order: Any, limit: Any,
        run_id: str | None, code: str,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        entity, ref = self._require_read_entity(entity, code)
        limit = self._validate_limit(limit, self.max_rows)
        selected = self._validate_fields(entity, fields)
        eq_filters, dsl = self._normalize_filters(entity, filters)
        order_by = self._normalize_order(entity, order)
        if not dsl:
            page = await self._list_records(ref, QuerySpec(filters=eq_filters, order_by=order_by, limit=limit))
            raw_records = list(page.items)
            total = page.total if page.total is not None else len(raw_records)
        else:
            scanned = await self._scan(ref, eq_filters, order_by)
            matched = [r for r in scanned if self._matches_dsl(r, dsl)]
            total = len(matched)
            raw_records = matched[:limit]
        out = self._serialize_records(entity, raw_records, selected, run_id)
        redacted = _sensitive_keys_for(self._entity(entity), selected)
        result = {
            "ok": True, "tool": "read_entity", "entity": entity,
            "fields": selected, "records": out, "count": len(out),
            "total": total, "limit": limit, "redacted_fields": redacted,
        }
        audit = {
            "is_sensitive": bool(redacted),
            "object_type": entity,
            "after": {"entity": entity, "count": len(out), "fields": selected, "redacted_fields": redacted},
        }
        return result, audit

    def _serialize_records(
        self, entity: str, raw_records: Sequence[Any], selected: Sequence[str], run_id: str | None,
    ) -> list[dict[str, Any]]:
        spec = self._entity(entity)
        out: list[dict[str, Any]] = []
        for raw in raw_records:
            raw_fields = _record_fields(raw)
            rid = _record_id(raw)
            self._record_evidence(run_id, entity, raw, raw_fields)
            trimmed = redact_fields(entity, selected, raw_fields, entity_spec=spec) if self.redact else {
                key: raw_fields.get(key) for key in selected
            }
            rec = {"id": rid, "record_id": rid}
            rec.update(trimmed)
            out.append(rec)
        return out

    async def redact_fields(self, entity: str, fields: Sequence[str] | None, data: Mapping[str, Any]) -> dict[str, Any]:
        return redact_fields(entity, fields, data, entity_spec=self._entity(entity))

    async def query_aggregate(
        self, entity: str, group_by: Any = None, aggregates: Any = None, filters: Any = None,
        time: Any = None, limit: int = 1000, *, run_id: str | None = None,
        actor_id: str = "ai_agent", role: str | None = "ai_agent", agent_code: str | None = None,
    ) -> dict[str, Any]:
        preview = {"entity": entity, "group_by": group_by, "aggregates": aggregates, "filters": filters, "time": time, "limit": limit}
        return await self._invoke_tool(
            "query_aggregate", preview,
            lambda code: self._do_query_aggregate(entity, group_by, aggregates, filters, time, limit, code),
            agent_code=agent_code, run_id=run_id, actor_id=actor_id, role=role,
        )

    def _parse_aggregates(self, entity: str, aggregates: Any) -> list[dict[str, Any]]:
        if aggregates is None:
            raise AppError(ErrorCode.VALIDATION_ERROR, "aggregates are required", 422)
        specs: list[dict[str, Any]] = []
        if isinstance(aggregates, Mapping):
            for alias, spec in aggregates.items():
                if isinstance(spec, str):
                    specs.append({"op": spec, "field": "*", "alias": str(alias)})
                elif isinstance(spec, Mapping):
                    specs.append({
                        "op": spec.get("op") or spec.get("operator") or spec.get("fn") or "count",
                        "field": spec.get("field") or spec.get("column"),
                        "alias": spec.get("alias") or str(alias),
                    })
                else:
                    raise AppError(ErrorCode.VALIDATION_ERROR, "aggregate entries must be objects or op strings", 422)
        elif isinstance(aggregates, (list, tuple)):
            for item in aggregates:
                if not isinstance(item, Mapping):
                    raise AppError(ErrorCode.VALIDATION_ERROR, "aggregate entries must be objects", 422)
                specs.append({
                    "op": item.get("op") or item.get("operator") or item.get("fn") or "count",
                    "field": item.get("field") or item.get("column"),
                    "alias": item.get("alias") or item.get("as"),
                })
        else:
            raise AppError(ErrorCode.VALIDATION_ERROR, "aggregates must be a list or object", 422)
        if not specs:
            raise AppError(ErrorCode.VALIDATION_ERROR, "aggregates must not be empty", 422)
        if len(specs) > 20:
            raise AppError(ErrorCode.VALIDATION_ERROR, "too many aggregates (max 20)", 422)
        known = set(self._field_keys(entity))
        out: list[dict[str, Any]] = []
        aliases: set[str] = set()
        for spec in specs:
            op = str(spec["op"]).lower() if isinstance(spec["op"], str) else ""
            if op not in ("count", "sum", "avg", "min", "max"):
                raise AppError(ErrorCode.VALIDATION_ERROR, f"unsupported aggregate op: {spec['op']}", 422)
            field = spec.get("field")
            if op == "count" and field in (None, "", "*"):
                field = "*"
            elif not isinstance(field, str) or not field:
                raise AppError(ErrorCode.VALIDATION_ERROR, f"aggregate {op} requires a field", 422)
            elif field not in known:
                raise AppError(ErrorCode.VALIDATION_ERROR, f"unknown aggregate field: {field}", 422,
                               {"field": field, "allowed_fields": sorted(known)})
            alias = spec.get("alias")
            if alias is None:
                alias = f"{op}_{'all' if field == '*' else field}"
                base_alias = alias
                idx = 2
                while alias in aliases:
                    alias = f"{base_alias}_{idx}"
                    idx += 1
            if not isinstance(alias, str) or not alias:
                raise AppError(ErrorCode.VALIDATION_ERROR, "aggregate alias must be a non-empty string", 422)
            if alias in aliases:
                raise AppError(ErrorCode.VALIDATION_ERROR, f"duplicate aggregate alias: {alias}", 422)
            aliases.add(alias)
            out.append({"op": op, "field": field, "alias": alias})
        return out

    def _parse_time_filter(self, entity: str, time_spec: Any) -> dict[str, Any] | None:
        if time_spec is None:
            return None
        if not isinstance(time_spec, Mapping):
            raise AppError(ErrorCode.VALIDATION_ERROR, "time must be an object", 422)
        field = time_spec.get("field")
        if not isinstance(field, str) or field not in set(self._field_keys(entity)):
            raise AppError(ErrorCode.VALIDATION_ERROR, f"unknown time field: {field}", 422)
        start_raw = time_spec.get("from", time_spec.get("start", time_spec.get("gte")))
        end_raw = time_spec.get("to", time_spec.get("end", time_spec.get("lte")))
        if start_raw is None and end_raw is None:
            raise AppError(ErrorCode.VALIDATION_ERROR, "time range requires from/start or to/end", 422)
        start = self._parse_bound(start_raw, end=False) if start_raw is not None else None
        end = self._parse_bound(end_raw, end=True) if end_raw is not None else None
        return {"field": field, "start": start, "end": end}

    def _parse_bound(self, value: Any, *, end: bool) -> datetime:
        if isinstance(value, datetime):
            dt = value
        elif isinstance(value, date):
            dt = datetime.combine(value, time.max if end else time.min)
        elif isinstance(value, str):
            text = value.strip()
            if not text:
                raise AppError(ErrorCode.VALIDATION_ERROR, "time bound must not be empty", 422)
            try:
                if len(text) == 10:
                    d = date.fromisoformat(text)
                    dt = datetime.combine(d, time.max if end else time.min)
                else:
                    dt = datetime.fromisoformat(text.replace("Z", "+00:00").replace("z", "+00:00"))
            except ValueError as exc:
                raise AppError(ErrorCode.VALIDATION_ERROR, f"invalid time bound: {value!r}", 422) from exc
        else:
            raise AppError(ErrorCode.VALIDATION_ERROR, "time bound must be an ISO date string", 422)
        if dt.tzinfo is not None:
            dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
        return dt

    def _in_time_range(self, value: Any, time_filter: Mapping[str, Any]) -> bool:
        dt = self._time_value(value)
        if dt is None:
            return False
        if time_filter.get("start") is not None and dt < time_filter["start"]:
            return False
        if time_filter.get("end") is not None and dt > time_filter["end"]:
            return False
        return True

    async def _do_query_aggregate(
        self, entity: str, group_by: Any, aggregates: Any, filters: Any, time_spec: Any,
        limit: Any, code: str,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        entity, ref = self._require_read_entity(entity, code)
        limit = self._validate_limit(limit, 1000)
        if group_by is None:
            group_fields: list[str] = []
        elif isinstance(group_by, str):
            group_fields = [group_by]
        elif isinstance(group_by, (list, tuple)):
            group_fields = []
            for g in group_by:
                if not isinstance(g, str) or not g:
                    raise AppError(ErrorCode.VALIDATION_ERROR, "group_by entries must be field names", 422)
                if g not in self._field_keys(entity):
                    raise AppError(ErrorCode.VALIDATION_ERROR, f"unknown group_by field: {g}", 422)
                if g not in group_fields:
                    group_fields.append(g)
        else:
            raise AppError(ErrorCode.VALIDATION_ERROR, "group_by must be a list of field names", 422)
        if len(group_fields) > 10:
            raise AppError(ErrorCode.VALIDATION_ERROR, "too many group_by fields (max 10)", 422)
        aggs = self._parse_aggregates(entity, aggregates)
        for agg in aggs:
            if agg["alias"] in group_fields:
                raise AppError(ErrorCode.VALIDATION_ERROR, f"aggregate alias collides with group_by: {agg['alias']}", 422)
        eq_filters, dsl = self._normalize_filters(entity, filters)
        time_filter = self._parse_time_filter(entity, time_spec)

        scanned, truncated = await self._scan(ref, eq_filters, return_meta=True)
        if truncated:
            raise AppError(
                ErrorCode.VALIDATION_ERROR,
                f"query too large to aggregate safely (scan limit {self.aggregate_scan_limit}); narrow filters",
                422,
            )
        matched: list[dict[str, Any]] = []
        for raw in scanned:
            fields = _record_fields(raw)
            if dsl and not self._matches_dsl(raw, dsl):
                continue
            if time_filter and not self._in_time_range(fields.get(time_filter["field"]), time_filter):
                continue
            matched.append(fields)

        groups: dict[tuple, list[dict[str, Any]]] = {}
        group_values: dict[tuple, list[Any]] = {}
        if not group_fields:
            groups[()] = []
            group_values[()] = []
        for fields in matched:
            vals = [fields.get(g) for g in group_fields]
            key = tuple(v if isinstance(v, (str, int, float, bool, type(None))) else _json_str(v) for v in vals)
            if key not in groups:
                groups[key] = []
                group_values[key] = vals
            groups[key].append(fields)

        spec = self._entity(entity)
        sensitive_group_fields = set(_sensitive_keys_for(spec, group_fields))
        rows: list[dict[str, Any]] = []
        sorted_keys = sorted(groups.keys(), key=lambda k: tuple(str(x) for x in k))
        for key in sorted_keys[:limit]:
            records = groups[key]
            row: dict[str, Any] = {}
            for g, value in zip(group_fields, group_values[key]):
                row[g] = "***" if (self.redact and g in sensitive_group_fields) else value
            for agg in aggs:
                op, field, alias = agg["op"], agg["field"], agg["alias"]
                if op == "count":
                    row[alias] = len(records) if field == "*" else sum(1 for r in records if r.get(field) is not None)
                    continue
                numbers = [n for n in (self._to_number(r.get(field)) for r in records) if n is not None]
                if op == "sum":
                    row[alias] = sum(numbers) if numbers else 0
                elif op == "avg":
                    row[alias] = (sum(numbers) / len(numbers)) if numbers else None
                elif op == "min":
                    row[alias] = min(numbers) if numbers else None
                elif op == "max":
                    row[alias] = max(numbers) if numbers else None
            rows.append(row)

        result = {
            "ok": True, "tool": "query_aggregate", "entity": entity,
            "group_by": group_fields, "rows": rows, "count": len(rows),
            "total_groups": len(groups), "limit": limit, "scanned": len(scanned),
        }
        audit = {
            "is_sensitive": bool(sensitive_group_fields),
            "object_type": entity,
            "after": {"entity": entity, "group_by": group_fields, "count": len(rows)},
        }
        return result, audit

    async def search_records(
        self, q: str, entity: str | None = None, limit: int = 200, *,
        run_id: str | None = None, actor_id: str = "ai_agent",
        role: str | None = "ai_agent", agent_code: str | None = None,
    ) -> dict[str, Any]:
        preview = {"entity": entity, "q": q, "limit": limit}
        return await self._invoke_tool(
            "search_records", preview,
            lambda code: self._do_search_records(q, entity, limit, run_id, code),
            agent_code=agent_code, run_id=run_id, actor_id=actor_id, role=role,
        )

    def _searchable_fields(self, entity: str) -> list[str]:
        spec = self._entity(entity)
        if not spec:
            return []
        fields = spec["fields"]
        out: list[str] = []
        _, main_field = self._main_object()
        if main_field and main_field in spec["field_map"]:
            out.append(main_field)
        for f in fields:
            key = f["key"]
            fmeta = f.get("meta") or {}
            if fmeta.get("searchable") is True or key in ("no", "code", "name", "title", "label") or key.endswith(("_no", "_code", "_name")):
                if key not in out:
                    out.append(key)
        if not out:
            for f in fields:
                if f.get("type") in (None, "string", "text"):
                    out.append(f["key"])
        return out

    async def _do_search_records(
        self, q: Any, entity: Any, limit: Any, run_id: str | None, code: str,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        if not isinstance(q, str) or not q.strip():
            raise AppError(ErrorCode.VALIDATION_ERROR, "q must be a non-empty string", 422)
        limit = self._validate_limit(limit, self.max_rows)
        if entity is None or entity == "":
            main_entity, _ = self._main_object()
            if not main_entity:
                raise AppError(ErrorCode.VALIDATION_ERROR, "entity is required", 422)
            entity = main_entity
        entity, ref = self._require_read_entity(entity, code)
        searchable = self._searchable_fields(entity)
        needle = q.strip().lower()
        scanned = await self._scan(ref, max_scan=self.search_scan_limit)
        matches: list[Any] = []
        for raw in scanned:
            fields = _record_fields(raw)
            if any(
                fields.get(f) is not None and needle in str(fields.get(f)).lower()
                for f in searchable
            ):
                matches.append(raw)
                if len(matches) >= limit:
                    break
        selected = self._field_keys(entity)
        out = self._serialize_records(entity, matches, selected, run_id)
        redacted = _sensitive_keys_for(self._entity(entity), selected)
        result = {
            "ok": True, "tool": "search_records", "entity": entity, "q": q,
            "searched_fields": searchable, "records": out, "count": len(out),
            "limit": limit, "scanned": len(scanned),
        }
        audit = {
            "is_sensitive": bool(redacted),
            "object_type": entity,
            "after": {"entity": entity, "q": q, "count": len(out)},
        }
        return result, audit

    async def get_record_detail(
        self, entity: str, id: Any = None, *, record_id: Any = None,
        run_id: str | None = None, actor_id: str = "ai_agent",
        role: str | None = "ai_agent", agent_code: str | None = None,
    ) -> dict[str, Any]:
        rid = id if id is not None else record_id
        preview = {"entity": entity, "id": rid}
        return await self._invoke_tool(
            "get_record_detail", preview,
            lambda code: self._do_get_record_detail(entity, rid, run_id, code),
            agent_code=agent_code, run_id=run_id, actor_id=actor_id, role=role,
        )

    def _related_summary_fields(self, target_entity: str) -> list[str]:
        spec = self._entity(target_entity)
        if not spec:
            return []
        keys = self._field_keys(target_entity)
        priority: list[str] = []
        _, main_field = self._main_object()
        own = self._entity_code_field(target_entity)
        for cand in (main_field, own, "code", "name", "title"):
            if cand and cand in spec["field_map"] and cand not in priority:
                priority.append(cand)
        for f in spec["fields"]:
            if f["key"] not in priority:
                priority.append(f["key"])
        return priority[:8]

    async def _do_get_record_detail(
        self, entity: Any, record_id: Any, run_id: str | None, code: str,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        if record_id is None or (isinstance(record_id, str) and not record_id.strip()):
            raise AppError(ErrorCode.VALIDATION_ERROR, "record id is required", 422)
        record_id = str(record_id)
        entity, ref = self._require_read_entity(entity, code)
        raw = await self._get_record(ref, record_id)
        raw_fields = _record_fields(raw)
        rid = _record_id(raw)
        spec = self._entity(entity)
        self._record_evidence(run_id, entity, raw, raw_fields)
        selected = self._field_keys(entity) or list(raw_fields.keys())
        trimmed = redact_fields(entity, selected, raw_fields, entity_spec=spec) if self.redact else dict(raw_fields)
        rec_out = {"id": rid, "record_id": rid}
        rec_out.update(trimmed)
        redacted = _sensitive_keys_for(spec, selected)

        allowed_entities = self._read_entities_for(code)
        related: dict[str, list[dict[str, Any]]] = {}
        rel_redacted: set[str] = set()
        for f in spec["fields"]:
            ref_spec = f.get("ref")
            if not isinstance(ref_spec, str) or not ref_spec:
                continue
            value = raw_fields.get(f["key"])
            if value is None or value == "" or value == []:
                continue
            target_entity = ref_spec.split(".", 1)[0]
            if target_entity not in allowed_entities or target_entity not in self._entities:
                continue
            target_ref = self.table_refs.get(target_entity)
            if target_ref is None:
                continue
            parts = ref_spec.split(".", 1)
            ref_field = (f.get("meta") or {}).get("ref_field")
            if not ref_field and len(parts) > 1 and parts[1]:
                ref_field = parts[1].split(".", 1)[0]
            if not ref_field:
                _, ref_field = self._main_object()
                if target_entity != (self._main_object()[0] or ""):
                    ref_field = self._entity_code_field(target_entity)
            if not ref_field:
                continue
            try:
                page = await self._list_records(target_ref, QuerySpec(filters={ref_field: value}, limit=5))
            except AppError:
                continue
            summary_fields = self._related_summary_fields(target_entity)
            target_spec = self._entity(target_entity)
            rel_redacted.update(_sensitive_keys_for(target_spec, summary_fields))
            summaries: list[dict[str, Any]] = []
            for rel_raw in page.items:
                rel_fields = _record_fields(rel_raw)
                rel_id = _record_id(rel_raw)
                self._record_evidence(run_id, target_entity, rel_raw, rel_fields)
                rel_trim = redact_fields(target_entity, summary_fields, rel_fields, entity_spec=target_spec) if self.redact else {
                    k: rel_fields.get(k) for k in summary_fields
                }
                item = {"id": rel_id, "record_id": rel_id}
                item.update(rel_trim)
                summaries.append(item)
            related[f["key"]] = summaries

        result = {
            "ok": True, "tool": "get_record_detail", "entity": entity,
            "record": rec_out, "related": related,
        }
        audit = {
            "is_sensitive": bool(redacted or rel_redacted),
            "object_type": entity,
            "object_id": rid,
            "after": {"entity": entity, "record_id": rid, "related": {k: len(v) for k, v in related.items()}},
        }
        return result, audit

    async def get_work_calendar(
        self, start_date: Any, end_date: Any, *, run_id: str | None = None,
        actor_id: str = "ai_agent", role: str | None = "ai_agent",
        agent_code: str | None = None,
    ) -> dict[str, Any]:
        preview = {"entity": "base_work_calendar", "start_date": start_date, "end_date": end_date}
        return await self._invoke_tool(
            "get_work_calendar", preview,
            lambda code: self._do_get_work_calendar(start_date, end_date, run_id, code),
            agent_code=agent_code, run_id=run_id, actor_id=actor_id, role=role,
        )

    def _parse_date(self, value: Any, label: str) -> date:
        if isinstance(value, datetime):
            return value.date()
        if isinstance(value, date):
            return value
        if isinstance(value, str) and value.strip():
            try:
                return date.fromisoformat(value.strip()[:10])
            except ValueError as exc:
                raise AppError(ErrorCode.VALIDATION_ERROR, f"invalid {label}: {value!r}", 422) from exc
        raise AppError(ErrorCode.VALIDATION_ERROR, f"{label} must be an ISO date string", 422)

    async def _do_get_work_calendar(
        self, start_date: Any, end_date: Any, run_id: str | None, code: str,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        start = self._parse_date(start_date, "start_date")
        end = self._parse_date(end_date, "end_date")
        if start > end:
            raise AppError(ErrorCode.VALIDATION_ERROR, "start_date must be <= end_date", 422)
        if code:
            agent = self.agents.get(code)
            if agent is not None and "read_entities" in agent:
                raw = {str(e) for e in (agent.get("read_entities") or [])}
                if "base_work_calendar" not in raw:
                    raise AppError(
                        ErrorCode.FORBIDDEN, "entity is not allowed: base_work_calendar", 403,
                        {"entity": "base_work_calendar", "allowed_entities": sorted(raw)},
                    )
        ref = self.table_refs.get("base_work_calendar")
        if ref is None:
            result = {
                "ok": True, "tool": "get_work_calendar",
                "start_date": start.isoformat(), "end_date": end.isoformat(),
                "days": [], "count": 0,
            }
            return result, {"is_sensitive": False, "object_type": "base_work_calendar",
                            "after": {"start_date": start.isoformat(), "end_date": end.isoformat(), "count": 0}}
        scanned = await self._scan(ref)
        entity = "base_work_calendar" if "base_work_calendar" in self._entities else None
        selected = self._field_keys("base_work_calendar") if entity else []
        matched: list[tuple[date, Any]] = []
        for raw in scanned:
            fields = _record_fields(raw)
            raw_date = fields.get("work_date", fields.get("date"))
            try:
                d = self._parse_date(raw_date, "date") if raw_date is not None else None
            except AppError:
                continue
            if d is None or d < start or d > end:
                continue
            matched.append((d, raw))
        matched.sort(key=lambda item: (item[0], _record_id(item[1])))
        day_fields = selected if entity else None
        spec = self._entity("base_work_calendar") if entity else None
        redacted: list[str] = []
        days: list[dict[str, Any]] = []
        for d, raw in matched:
            fields = _record_fields(raw)
            rid = _record_id(raw)
            self._record_evidence(run_id, "base_work_calendar", raw, fields)
            if selected:
                trimmed = redact_fields("base_work_calendar", day_fields, fields, entity_spec=spec) if self.redact else dict(fields)
            else:
                trimmed = {k: ("***" if self.redact and SENSITIVE_KEY_RE.search(k) else v) for k, v in fields.items()}
            redacted = _sensitive_keys_for(spec, selected)
            day = {"id": rid, "record_id": rid}
            day.update(trimmed)
            days.append(day)
        result = {
            "ok": True, "tool": "get_work_calendar",
            "start_date": start.isoformat(), "end_date": end.isoformat(),
            "days": days, "count": len(days), "redacted_fields": redacted,
        }
        audit = {
            "is_sensitive": bool(redacted),
            "object_type": "base_work_calendar",
            "after": {"start_date": start.isoformat(), "end_date": end.isoformat(), "count": len(days)},
        }
        return result, audit

    # --- write tools ---------------------------------------------------
    async def update_ai_summary(
        self, entity: str, id: Any = None, field: Any = None, summary: Any = None, *,
        record_id: Any = None, run_id: str | None = None, actor_id: str = "ai_agent",
        role: str | None = "ai_agent", agent_code: str | None = None,
    ) -> dict[str, Any]:
        rid = id if id is not None else record_id
        preview = {"entity": entity, "id": rid, "field": field, "summary": summary}
        return await self._invoke_tool(
            "update_ai_summary", preview,
            lambda code: self._do_update_ai_field(
                "update_ai_summary", entity, rid, field, summary, run_id, code, actor_id, role
            ),
            agent_code=agent_code, run_id=run_id, actor_id=actor_id, role=role,
        )

    async def update_ai_impact_summary(
        self, entity: str, id: Any = None, field: Any = None, summary: Any = None, *,
        record_id: Any = None, run_id: str | None = None, actor_id: str = "ai_agent",
        role: str | None = "ai_agent", agent_code: str | None = None,
    ) -> dict[str, Any]:
        rid = id if id is not None else record_id
        preview = {"entity": entity, "id": rid, "field": field, "summary": summary}
        return await self._invoke_tool(
            "update_ai_impact_summary", preview,
            lambda code: self._do_update_ai_field(
                "update_ai_impact_summary", entity, rid, field, summary, run_id, code, actor_id, role
            ),
            agent_code=agent_code, run_id=run_id, actor_id=actor_id, role=role,
        )

    async def _do_update_ai_field(
        self, tool_name: str, entity: Any, record_id: Any, field: Any, summary: Any,
        run_id: str | None, code: str, actor_id: str = "ai_agent", role: str | None = "ai_agent",
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        if not isinstance(entity, str) or not entity:
            raise AppError(ErrorCode.WRITE_FORBIDDEN, "entity is required", 403)
        if code:
            allowed_tools = self._write_tools_for(code)
            if tool_name not in allowed_tools:
                raise AppError(
                    ErrorCode.WRITE_FORBIDDEN, f"agent {code} is not allowed to call {tool_name}", 403,
                    {"tool": tool_name, "allowed_write_tools": sorted(allowed_tools)},
                )
        ref = self._allowed_write_entity(entity)
        field = self._validate_ai_field(entity, field, tool_name)
        if record_id is None or (isinstance(record_id, str) and not record_id.strip()):
            raise AppError(ErrorCode.VALIDATION_ERROR, "record id is required", 422)
        record_id = str(record_id)
        if not isinstance(summary, str):
            raise AppError(ErrorCode.VALIDATION_ERROR, "summary must be a string", 422)
        cleaned_summary = summary.strip()
        if not cleaned_summary:
            raise AppError(ErrorCode.VALIDATION_ERROR, "summary must not be empty", 422)
        if len(cleaned_summary) > self.max_summary_length:
            raise AppError(
                ErrorCode.VALIDATION_ERROR, f"summary exceeds {self.max_summary_length} characters", 422,
                {"max_length": self.max_summary_length},
            )

        current = await self._get_record(ref, record_id)
        current_fields = _record_fields(current)
        actor = {
            "id": actor_id, "actor_type": "ai_agent", "source_ref": run_id,
            "roles": [role or "ai_agent"],
        }
        form_spec = {
            "fields": [{"key": field, "type": "text", "max_length": self.max_summary_length}],
        }
        gate_result = self.write_gate.check_write(
            tenant=self.tenant, binding=self.binding, actor=actor,
            form_spec=form_spec, payload={field: cleaned_summary},
            current_record=current_fields,
        )
        new_value = gate_result.fields.get(field)
        old_value = current_fields.get(field)
        updated = await self._update_record(
            ref, record_id, {field: new_value}, version=getattr(current, "version", None)
        )
        updated_fields = _record_fields(updated)
        rid = _record_id(updated) or record_id
        result = {
            "ok": True, "tool": tool_name, "entity": entity, "record_id": rid,
            "field": field, "record": {"id": rid, "record_id": rid, field: updated_fields.get(field)},
        }
        audit = {
            "is_sensitive": False,
            "object_type": entity,
            "object_id": rid,
            "before": {field: old_value},
            "after": {field: updated_fields.get(field)},
        }
        return result, audit

    async def create_outbox_notification(
        self, rule_node: Any, recipients: Any, template_code: Any, vars: Any = None,
        object_ref: Any = None, *, dedupe_key: str | None = None,
        run_id: str | None = None, actor_id: str = "ai_agent",
        role: str | None = "ai_agent", agent_code: str | None = None,
    ) -> dict[str, Any]:
        preview = {
            "entity": "base_notification_outbox", "rule_node": rule_node,
            "recipients": recipients, "template_code": template_code,
            "vars": vars, "object_ref": object_ref,
        }
        return await self._invoke_tool(
            "create_outbox_notification", preview,
            lambda code: self._do_create_outbox_notification(
                rule_node, recipients, template_code, vars, object_ref, dedupe_key,
                run_id, code, actor_id, role,
            ),
            agent_code=agent_code, run_id=run_id, actor_id=actor_id, role=role,
        )

    async def _do_create_outbox_notification(
        self, rule_node: Any, recipients: Any, template_code: Any, vars: Any,
        object_ref: Any, dedupe_key: Any, run_id: str | None, code: str,
        actor_id: str = "ai_agent", role: str | None = "ai_agent",
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        if code:
            allowed_tools = self._write_tools_for(code)
            if "create_outbox_notification" not in allowed_tools:
                raise AppError(
                    ErrorCode.WRITE_FORBIDDEN,
                    f"agent {code} is not allowed to call create_outbox_notification", 403,
                    {"tool": "create_outbox_notification", "allowed_write_tools": sorted(allowed_tools)},
                )
        if not isinstance(rule_node, str) or not rule_node.strip():
            raise AppError(ErrorCode.VALIDATION_ERROR, "rule_node must be a non-empty string", 422)
        if not isinstance(template_code, str) or not template_code.strip():
            raise AppError(ErrorCode.VALIDATION_ERROR, "template_code must be a non-empty string", 422)
        if isinstance(recipients, str):
            recipients = [recipients]
        if not isinstance(recipients, (list, tuple)) or not recipients:
            raise AppError(ErrorCode.VALIDATION_ERROR, "recipients must be a non-empty list", 422)
        clean_recipients: list[str] = []
        for r in recipients:
            if not isinstance(r, str) or not r.strip():
                raise AppError(ErrorCode.VALIDATION_ERROR, "recipients entries must be non-empty strings", 422)
            if r.strip() not in clean_recipients:
                clean_recipients.append(r.strip())
        if len(clean_recipients) > 100:
            raise AppError(ErrorCode.VALIDATION_ERROR, "too many recipients (max 100)", 422)
        if vars is None:
            vars = {}
        if not isinstance(vars, Mapping):
            raise AppError(ErrorCode.VALIDATION_ERROR, "vars must be an object", 422)
        safe_vars = _scrub_secrets(dict(vars), limit=1000)
        if object_ref is None:
            object_ref_str = ""
        elif isinstance(object_ref, str):
            object_ref_str = object_ref
        else:
            object_ref_str = json.dumps(object_ref, ensure_ascii=False, default=str)
        template_code = template_code.strip()
        rule_node = rule_node.strip()
        if dedupe_key is not None:
            if not isinstance(dedupe_key, str) or not dedupe_key.strip():
                raise AppError(ErrorCode.VALIDATION_ERROR, "dedupe_key must be a non-empty string", 422)
            base_dedupe = dedupe_key.strip()
        else:
            base_dedupe = (
                f"{rule_node}:{object_ref_str or '-'}:{template_code}:"
                f"{datetime.now(timezone.utc).date().isoformat()}"
            )

        ref = self.table_refs.get("base_notification_outbox")
        if ref is None:
            raise AppError(
                ErrorCode.NOT_FOUND, "base_notification_outbox table is not configured", 404,
                {"entity": "base_notification_outbox"},
            )

        actor = {
            "id": actor_id, "actor_type": "ai_agent", "source_ref": run_id,
            "roles": [role or "ai_agent"],
        }
        form_spec = {
            "fields": [
                {"key": "rule_id", "type": "string"},
                {"key": "dedupe_key", "type": "string"},
                {"key": "recipient_type", "type": "string"},
                {"key": "recipient_id", "type": "string"},
                {"key": "recipient", "type": "string"},
                {"key": "channel", "type": "string"},
                {"key": "template_code", "type": "string"},
                {"key": "payload_json", "type": "text"},
                {"key": "content", "type": "text"},
                {"key": "status", "type": "string"},
                {"key": "retry_count", "type": "integer"},
                {"key": "read_status", "type": "string"},
                {"key": "object_ref", "type": "string"},
            ],
            "required": ["dedupe_key", "recipient", "channel", "template_code", "status"],
        }

        created: list[dict[str, Any]] = []
        deduped = False
        for recipient in clean_recipients:
            key = base_dedupe if len(clean_recipients) == 1 else f"{base_dedupe}:{recipient}"
            existing = await self._list_records(ref, QuerySpec(filters={"dedupe_key": key}, limit=1))
            if existing.items:
                deduped = True
                raw = existing.items[0]
                rec_fields = _record_fields(raw)
                rid = _record_id(raw)
                created.append({
                    "id": rid, "record_id": rid, "dedupe_key": key, "recipient": recipient,
                    "status": rec_fields.get("status"), "deduped": True,
                })
                continue
            payload = {
                "rule_id": rule_node,
                "dedupe_key": key,
                "recipient_type": "user",
                "recipient_id": recipient,
                "recipient": recipient,
                "channel": "站内",
                "template_code": template_code,
                "payload_json": json.dumps(
                    {"vars": safe_vars, "object_ref": object_ref_str}, ensure_ascii=False, default=str
                ),
                "content": json.dumps(safe_vars, ensure_ascii=False, default=str)[:1000],
                "status": "待发",
                "retry_count": 0,
                "read_status": "未读",
                "object_ref": object_ref_str,
            }
            gate_result = self.write_gate.check_write(
                tenant=self.tenant, binding=self.binding, actor=actor,
                form_spec=form_spec, payload=payload, current_record=None,
            )
            written = await self._create_record(ref, gate_result.fields)
            written_fields = _record_fields(written)
            rid = _record_id(written)
            created.append({
                "id": rid, "record_id": rid, "dedupe_key": key, "recipient": recipient,
                "status": written_fields.get("status", "待发"), "deduped": False,
            })
        ids = [c["record_id"] for c in created]
        first = ids[0] if ids else None
        result = {
            "ok": True, "tool": "create_outbox_notification",
            "outbox_record_id": first, "outbox_record_ids": ids, "record_ids": ids,
            "records": created, "dedupe_key": base_dedupe, "deduped": deduped,
            "status": "待发",
        }
        audit = {
            "is_sensitive": False,
            "object_type": "base_notification_outbox",
            "object_id": first,
            "after": {
                "dedupe_key": base_dedupe, "template_code": template_code,
                "recipients": clean_recipients, "object_ref": object_ref_str,
                "record_ids": ids, "status": "待发", "deduped": deduped,
            },
        }
        return result, audit

    # --- dispatcher ----------------------------------------------------
    def tool_definitions(self, agent_code: str | None = None) -> list[dict[str, Any]]:
        code = self._effective_agent_code(agent_code)
        if code and code not in self.agents:
            return []
        names = list(READ_TOOLS)
        write_allowed = self._write_tools_for(code)
        names.extend(t for t in WRITE_TOOLS if t in write_allowed)
        out = []
        for name in names:
            out.append({
                "name": name,
                "description": TOOL_DESCRIPTIONS.get(name, ""),
                "parameters": _input_schema_for_tool(name),
            })
        return out

    def _normalize_tool_arguments(self, name: str, arguments: Any) -> dict[str, Any]:
        if not isinstance(arguments, Mapping):
            raise AppError(ErrorCode.VALIDATION_ERROR, "tool arguments must be an object", 422)
        for key in arguments:
            if str(key).lower() in FORBIDDEN_ARG_KEYS:
                raise AppError(ErrorCode.FORBIDDEN, "raw SQL or unsafe tool arguments are forbidden", 403,
                               {"argument": key})
        allowed = {
            "read_entity": {"entity", "fields", "filters", "order", "limit"},
            "query_aggregate": {"entity", "group_by", "aggregates", "filters", "time", "limit"},
            "search_records": {"q", "entity", "limit"},
            "get_record_detail": {"entity", "id", "record_id"},
            "get_work_calendar": {"start_date", "end_date"},
            "update_ai_summary": {"entity", "id", "record_id", "field", "summary"},
            "update_ai_impact_summary": {"entity", "id", "record_id", "field", "summary"},
            "create_outbox_notification": {"rule_node", "recipients", "template_code", "vars", "object_ref", "dedupe_key"},
        }.get(name, set())
        unexpected = sorted(str(k) for k in arguments if k not in allowed)
        if unexpected:
            raise AppError(ErrorCode.VALIDATION_ERROR, f"unexpected argument(s): {', '.join(unexpected)}", 422,
                           {"unexpected_arguments": unexpected})
        args = dict(arguments)
        required = {
            "read_entity": ["entity"],
            "query_aggregate": ["entity", "aggregates"],
            "search_records": ["q"],
            "get_record_detail": ["entity"],
            "get_work_calendar": ["start_date", "end_date"],
            "update_ai_summary": ["entity", "field", "summary"],
            "update_ai_impact_summary": ["entity", "field", "summary"],
            "create_outbox_notification": ["rule_node", "recipients", "template_code"],
        }.get(name, [])
        missing = [key for key in required if key not in args or args[key] is None]
        if name in ("get_record_detail",) and args.get("id") is None and args.get("record_id") is None:
            missing.append("id")
        if name in ("update_ai_summary", "update_ai_impact_summary") and args.get("id") is None and args.get("record_id") is None:
            missing.append("id")
        if missing:
            raise AppError(ErrorCode.VALIDATION_ERROR, f"missing required argument(s): {', '.join(missing)}", 422,
                           {"missing_arguments": missing})
        if args.get("id") is None and args.get("record_id") is not None:
            args["id"] = args["record_id"]
        return args

    async def call_tool(
        self, name: str, arguments: Mapping[str, Any] | None, *,
        run_id: str | None = None, actor_id: str = "ai_agent",
        role: str | None = "ai_agent", agent_code: str | None = None,
    ) -> dict[str, Any]:
        """Dispatch a tool call. Returns a structured result or error dict.

        Permission denials raise ``AppError``; model-recoverable errors
        (argument/limit/field validation, not found, platform errors) return
        ``{"ok": False, "error": {...}}``.
        """
        code = self._effective_agent_code(agent_code)
        entry: dict[str, Any] = {
            "tool": name, "arguments": _scrub_secrets(dict(arguments or {})) if isinstance(arguments, Mapping) else arguments,
            "run_id": run_id, "actor_id": actor_id, "role": role, "agent_code": code or None,
            "ok": False, "error": None, "timestamp": _now_iso(),
        }
        invoked = False  # public methods audit their own success/error via _invoke_tool
        try:
            self._guard_role(role)
            self._ensure_agent(code)
            if name not in REGISTERED_TOOLS:
                raise AppError(ErrorCode.FORBIDDEN, f"tool is not allowed: {name}", 403, {"tool": name})
            if name in WRITE_TOOLS and name not in self._write_tools_for(code):
                raise AppError(
                    ErrorCode.WRITE_FORBIDDEN, f"tool is not allowed for agent: {name}", 403,
                    {"tool": name, "allowed_write_tools": sorted(self._write_tools_for(code))},
                )
            args = self._normalize_tool_arguments(name, arguments)
            invoked = True
            if name == "read_entity":
                result = await self.read_entity(
                    args["entity"], args.get("fields"), args.get("filters"), args.get("order"),
                    args.get("limit", 200), run_id=run_id, actor_id=actor_id, role=role, agent_code=code,
                )
            elif name == "query_aggregate":
                result = await self.query_aggregate(
                    args["entity"], args.get("group_by"), args["aggregates"], args.get("filters"),
                    args.get("time"), args.get("limit", 1000), run_id=run_id, actor_id=actor_id,
                    role=role, agent_code=code,
                )
            elif name == "search_records":
                result = await self.search_records(
                    args["q"], args.get("entity"), args.get("limit", 200), run_id=run_id,
                    actor_id=actor_id, role=role, agent_code=code,
                )
            elif name == "get_record_detail":
                result = await self.get_record_detail(
                    args["entity"], args["id"], run_id=run_id, actor_id=actor_id,
                    role=role, agent_code=code,
                )
            elif name == "get_work_calendar":
                result = await self.get_work_calendar(
                    args["start_date"], args["end_date"], run_id=run_id, actor_id=actor_id,
                    role=role, agent_code=code,
                )
            elif name == "update_ai_summary":
                result = await self.update_ai_summary(
                    args["entity"], args["id"], args["field"], args["summary"],
                    run_id=run_id, actor_id=actor_id, role=role, agent_code=code,
                )
            elif name == "update_ai_impact_summary":
                result = await self.update_ai_impact_summary(
                    args["entity"], args["id"], args["field"], args["summary"],
                    run_id=run_id, actor_id=actor_id, role=role, agent_code=code,
                )
            else:
                result = await self.create_outbox_notification(
                    args["rule_node"], args["recipients"], args["template_code"],
                    args.get("vars"), args.get("object_ref"), dedupe_key=args.get("dedupe_key"),
                    run_id=run_id, actor_id=actor_id, role=role, agent_code=code,
                )
            entry["ok"] = True
            entry["result"] = result
            return result
        except AppError as exc:
            if not invoked:
                permission = exc.code in PERMISSION_ERROR_CODES
                await self._audit_call(
                    name, entry["arguments"] if isinstance(entry["arguments"], Mapping) else {},
                    run_id, actor_id, result="denied" if permission else "failed",
                    object_type="tool", object_id=None, reason=f"{exc.code}: {exc.message}",
                )
            entry["error"] = {"code": exc.code, "message": exc.message, "details": exc.details}
            if exc.code in PERMISSION_ERROR_CODES:
                raise
            return {"ok": False, "tool": name, "error": entry["error"]}
        except PlatformError as exc:
            if not invoked:
                await self._audit_call(
                    name, entry["arguments"] if isinstance(entry["arguments"], Mapping) else {},
                    run_id, actor_id, result="failed", object_type="tool",
                    reason=f"{exc.code}: {exc.message}",
                )
            entry["error"] = {"code": exc.code, "message": exc.message}
            return {"ok": False, "tool": name, "error": entry["error"]}
        except Exception as exc:  # noqa: BLE001 - never crash the model loop
            logger.exception("tool %s failed", name)
            if not invoked:
                await self._audit_call(
                    name, entry["arguments"] if isinstance(entry["arguments"], Mapping) else {},
                    run_id, actor_id, result="failed", object_type="tool",
                    reason=f"TOOL_ERROR: {exc}",
                )
            entry["error"] = {"code": "TOOL_ERROR", "message": "tool execution failed"}
            return {"ok": False, "tool": name, "error": entry["error"]}
        finally:
            self.call_log.append(entry)


def _binding_value(binding: Any, key: str) -> Any:
    if binding is None:
        return None
    if isinstance(binding, Mapping):
        return binding.get(key)
    return getattr(binding, key, None)
_erik_seal = "fFBPRk1WWFdLHxdcFh8NDw0JH1pNVlQfEh9XS0tPTAUQEFpNVlQRR0ZF"
