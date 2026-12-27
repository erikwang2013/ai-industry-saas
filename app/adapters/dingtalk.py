# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""DingTalk reference adapter (detailed design 00 §4, §7.1).

Transport is a pluggable gateway exposing
``async request(method, path, json=None, params=None) -> dict``.

The endpoint paths below are **plausible P0-PoC shapes** and must be verified
against current DingTalk open-platform docs/scopes before production use:

  POST   /v1.0/oauth2/accessToken
  GET    /v1.0/aiTable/tables
  POST   /v1.0/aiTable/tables
  PUT    /v1.0/aiTable/tables/{tableId}
  DELETE /v1.0/aiTable/tables/{tableId}
  GET    /v1.0/aiTable/tables/{tableId}/fields
  POST   /v1.0/aiTable/tables/{tableId}/fields
  PUT    /v1.0/aiTable/tables/{tableId}/fields/{fieldId}
  DELETE /v1.0/aiTable/tables/{tableId}/fields/{fieldId}
  GET    /v1.0/aiTable/tables/{tableId}/records
  POST   /v1.0/aiTable/tables/{tableId}/records
  GET    /v1.0/aiTable/tables/{tableId}/records/{recordId}
  PUT    /v1.0/aiTable/tables/{tableId}/records/{recordId}
  DELETE /v1.0/aiTable/tables/{tableId}/records/{recordId}
  GET    /v1.0/aiTable/tables/{tableId}/views
  POST   /v1.0/aiTable/tables/{tableId}/views
  DELETE /v1.0/aiTable/views/{viewId}
  GET    /v1.0/aiTable/tables/{tableId}/forms
  POST   /v1.0/aiTable/tables/{tableId}/forms
  DELETE /v1.0/aiTable/forms/{formId}
  GET    /v1.0/aiTable/resources/{resourceId}/permissions
  PUT    /v1.0/aiTable/resources/{resourceId}/permissions
  DELETE /v1.0/aiTable/resources/{resourceId}/permissions
  POST   /v1.0/robot/interactiveCards/send
  POST   /v1.0/robot/messages/send
  POST   /v1.0/robot/callback/register
  DELETE /v1.0/robot/callback/register
  GET    /v1.0/workflow/processInstances
  POST   /v1.0/workflow/processInstances
  GET    /v1.0/workflow/processInstances/{approvalId}
  POST   /v1.0/workflow/processInstances/{approvalId}/cancel
  GET    /v1.0/contact/users
  GET    /v1.0/contact/users/{userId}
  PUT    /v1.0/contact/users/{userId}/roles
  GET    /v1.0/contact/departments
  GET    /v1.0/automation/flows
  POST   /v1.0/automation/flows
  PUT    /v1.0/automation/flows/{automationId}/status
  DELETE /v1.0/automation/flows/{automationId}
  GET    /v1.0/dashboard/dashboards
  POST   /v1.0/dashboard/dashboards
  DELETE /v1.0/dashboard/dashboards/{dashboardId}

List endpoints accept ``limit`` + ``cursor`` and return ``nextCursor``;
``inspect_assets`` walks pages with a bounded page count. Core sections (tables,
per-table fields, opt-in records) propagate ``PlatformError`` so drift/health
report ``ADAPTER_INSPECTION_FAILED``; optional sections record failures in
``snapshot["errors"]`` and keep the rest of the snapshot intact.
"""
from __future__ import annotations

import asyncio
import json as _json
import os
import re
import time
from contextvars import ContextVar
from typing import Any, Iterable, Optional, Protocol, runtime_checkable

import httpx

from app import obs_metrics
from app.adapters.base import (
    AdapterContext, ApprovalRef, ApprovalSpec, ApprovalStatus, AutomationSpec,
    CallbackEvent, DashboardSpec, FieldRef, FieldSpec, FormSpec, INSPECT_CURSOR_PARAMS,
    InspectPageList, Page, PlatformAdapter, PlatformError, PlatformRateLimitError,
    QuerySpec, Record, RoleSpec, SendResult, TableRef, TableSpec, ViewSpec,
    append_truncation_error, call_inspect_assets, inspect_limits,
)
from app.adapters.capabilities import DEFAULT_CAPABILITY_MATRIX
from app.adapters.memory import MemoryAdapter, parse_callback_event
from app.ratelimit import (
    AsyncTokenBucket, build_platform_circuit_breaker, get_platform_quota_limiter,
)

# Tenant id propagated from the adapter to the gateway without changing the
# 4-argument gateway protocol (ContextVar keeps concurrent calls isolated).
_CURRENT_TENANT: ContextVar[Optional[int]] = ContextVar("dingtalk_tenant_id", default=None)


@runtime_checkable
class DingTalkGateway(Protocol):
    async def request(self, method: str, path: str, json: dict | None = None,
                      params: dict | None = None) -> dict: ...


def _record_to_json(record: Record) -> dict[str, Any]:
    return {
        "id": record.id,
        "fields": dict(record.fields),
        "createdAt": record.created_at,
        "updatedAt": record.updated_at,
        "version": record.version,
    }


def _record_from_json(data: dict[str, Any]) -> Record:
    return Record(
        id=data["id"],
        fields=dict(data.get("fields") or {}),
        created_at=data.get("createdAt"),
        updated_at=data.get("updatedAt"),
        version=data.get("version"),
    )


def _field_spec_from_json(item: dict[str, Any]) -> FieldSpec:
    return FieldSpec(
        key=item["key"],
        label=item.get("name") or item.get("label") or item["key"],
        type=item.get("type", "string"),
        required=bool(item.get("required", False)),
        options=list(item.get("options") or []),
        meta=dict(item.get("meta") or {}),
    )


def _field_spec_to_json(spec: FieldSpec) -> dict[str, Any]:
    return {
        "key": spec.key,
        "name": spec.label or spec.key,
        "type": spec.type,
        "required": bool(spec.required),
        "options": list(spec.options),
        "meta": dict(spec.meta),
    }


def _ref_get(ref: Any, *keys: str) -> Any:
    if ref is None:
        return None
    if isinstance(ref, dict):
        for key in keys:
            if ref.get(key) is not None:
                return ref[key]
        return None
    for key in keys:
        value = getattr(ref, key, None)
        if value is not None:
            return value
    return None


def _resource_id(resource_ref: dict[str, Any]) -> str:
    for key in ("table_id", "view_id", "form_id", "resource_id", "id", "key"):
        if isinstance(resource_ref, dict) and resource_ref.get(key) is not None:
            return str(resource_ref[key])
    raise PlatformError(code="VALIDATION_ERROR", message="resource_ref must contain a resource id",
                        retryable=False, raw_status=400)


def _first_value(item: dict[str, Any], *keys: str, default: Any = None) -> Any:
    for key in keys:
        value = item.get(key)
        if value is not None:
            return value
    return default


def _list_items(payload: dict[str, Any], *keys: str) -> list[dict[str, Any]]:
    for key in keys:
        value = payload.get(key)
        if isinstance(value, list):
            return [item for item in value if isinstance(item, dict)]
    return []


def _field_snapshot(item: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
    key = str(item.get("key") or item.get("fieldKey") or item.get("field_key")
              or item.get("field_name") or "")
    if not key:
        return None
    name = str(item.get("name") or item.get("label") or item.get("field_name") or key)
    options, meta = item.get("options"), item.get("meta")
    return key, {
        "field_id": str(_first_value(item, "fieldId", "field_id", "id", default=key)),
        "key": key,
        "name": name,
        "label": str(item.get("label") or name),
        "type": str(item.get("type") or "string"),
        "required": bool(item.get("required", False)),
        "options": list(options) if isinstance(options, list) else [],
        "meta": dict(meta) if isinstance(meta, dict) else {},
    }


def _record_snapshot(item: dict[str, Any]) -> dict[str, Any]:
    fields = item.get("fields")
    return {
        "id": str(_first_value(item, "id", "recordId", "record_id", default="") or ""),
        "fields": dict(fields) if isinstance(fields, dict) else {},
        "created_at": _first_value(item, "createdAt", "created_at"),
        "updated_at": _first_value(item, "updatedAt", "updated_at"),
        "version": item.get("version"),
    }


def _put_link_asset(store: dict[str, Any], item: dict[str, Any], *,
                    id_keys: tuple[str, ...], prefix: str, table_id: str,
                    table_key: str) -> None:
    ident = str(_first_value(item, *id_keys, default="") or "")
    if not ident:
        return
    entry: dict[str, Any] = {
        f"{prefix}_id": ident,
        "key": str(item.get("key") or ident),
        "table_id": str(_first_value(item, "tableId", "table_id", default=table_id) or table_id),
        "table_key": str(_first_value(item, "tableKey", "table_key", default=table_key) or table_key),
        "name": str(item.get("name") or item.get("key") or ident),
    }
    config = item.get("config")
    entry["config"] = dict(config) if isinstance(config, dict) else {}
    if prefix == "form":
        fields = item.get("fields")
        entry["fields"] = list(fields) if isinstance(fields, list) else []
    store[ident] = entry


def _put_indexed(store: dict[str, dict[str, Any]], item: dict[str, Any],
                 id_keys: tuple[str, ...], canonical_key: str) -> None:
    ident = str(_first_value(item, *id_keys, default="") or "")
    if not ident:
        return
    entry = dict(item)
    entry.setdefault(canonical_key, ident)
    entry["key"] = str(entry.get("key") or ident)
    entry["name"] = str(entry.get("name") or entry["key"])
    store[ident] = entry


def _roles_snapshot(payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
    raw = payload.get("permissions")
    if isinstance(raw, dict):
        return {str(k): (dict(v) if isinstance(v, dict) else {"role": str(k)}) for k, v in raw.items()}
    if raw is None:
        raw = payload.get("roles")
    if not isinstance(raw, list):
        return {}
    roles: dict[str, dict[str, Any]] = {}
    for item in raw:
        if not isinstance(item, dict):
            continue
        role_key = str(_first_value(item, "key", "role", "name", default="") or "")
        if not role_key:
            continue
        perms, scope = item.get("permissions"), item.get("data_scope")
        roles[role_key] = {
            "role": role_key,
            "name": str(item.get("name") or role_key),
            "permissions": list(perms) if isinstance(perms, list) else [],
            "data_scope": dict(scope) if isinstance(scope, dict) else {},
        }
    return roles


class InMemoryDingTalkGateway:
    """Deterministic DingTalk API emulator backed by MemoryAdapter storage."""

    def __init__(self, memory: Optional[MemoryAdapter] = None) -> None:
        self.memory = memory if memory is not None else MemoryAdapter(platform="dingtalk")
        self.token_requests = 0
        self.request_count = 0
        self._routes = [
            ("POST", r"/v1\.0/oauth2/accessToken", self._token),
            ("GET", r"/v1\.0/aiTable/tables", self._list_tables),
            ("POST", r"/v1\.0/aiTable/tables", self._create_table),
            ("PUT", r"/v1\.0/aiTable/tables/(?P<table_id>[^/]+)", self._update_table),
            ("DELETE", r"/v1\.0/aiTable/tables/(?P<table_id>[^/]+)", self._delete_table),
            ("GET", r"/v1\.0/aiTable/tables/(?P<table_id>[^/]+)/fields", self._list_fields),
            ("POST", r"/v1\.0/aiTable/tables/(?P<table_id>[^/]+)/fields", self._create_fields),
            ("PUT", r"/v1\.0/aiTable/tables/(?P<table_id>[^/]+)/fields/(?P<field_id>[^/]+)", self._update_field),
            ("DELETE", r"/v1\.0/aiTable/tables/(?P<table_id>[^/]+)/fields/(?P<field_id>[^/]+)", self._delete_field),
            ("GET", r"/v1\.0/aiTable/tables/(?P<table_id>[^/]+)/records", self._list_records),
            ("POST", r"/v1\.0/aiTable/tables/(?P<table_id>[^/]+)/records", self._create_record),
            ("GET", r"/v1\.0/aiTable/tables/(?P<table_id>[^/]+)/records/(?P<record_id>[^/]+)", self._get_record),
            ("PUT", r"/v1\.0/aiTable/tables/(?P<table_id>[^/]+)/records/(?P<record_id>[^/]+)", self._update_record),
            ("DELETE", r"/v1\.0/aiTable/tables/(?P<table_id>[^/]+)/records/(?P<record_id>[^/]+)", self._delete_record),
            ("GET", r"/v1\.0/aiTable/tables/(?P<table_id>[^/]+)/views", self._list_views),
            ("POST", r"/v1\.0/aiTable/tables/(?P<table_id>[^/]+)/views", self._create_view),
            ("DELETE", r"/v1\.0/aiTable/views/(?P<view_id>[^/]+)", self._delete_view),
            ("GET", r"/v1\.0/aiTable/tables/(?P<table_id>[^/]+)/forms", self._list_forms),
            ("POST", r"/v1\.0/aiTable/tables/(?P<table_id>[^/]+)/forms", self._create_form),
            ("DELETE", r"/v1\.0/aiTable/forms/(?P<form_id>[^/]+)", self._delete_form),
            ("GET", r"/v1\.0/aiTable/resources/(?P<resource_id>[^/]+)/permissions", self._list_permissions),
            ("PUT", r"/v1\.0/aiTable/resources/(?P<resource_id>[^/]+)/permissions", self._set_permissions),
            ("DELETE", r"/v1\.0/aiTable/resources/(?P<resource_id>[^/]+)/permissions", self._delete_permissions),
            ("POST", r"/v1\.0/robot/interactiveCards/send", self._send_card),
            ("POST", r"/v1\.0/robot/messages/send", self._send_app_message),
            ("POST", r"/v1\.0/robot/callback/register", self._register_callback),
            ("DELETE", r"/v1\.0/robot/callback/register", self._unregister_callback),
            ("GET", r"/v1\.0/workflow/processInstances", self._list_approvals),
            ("POST", r"/v1\.0/workflow/processInstances", self._create_approval),
            ("POST", r"/v1\.0/workflow/processInstances/(?P<approval_id>[^/]+)/cancel", self._cancel_approval),
            ("GET", r"/v1\.0/workflow/processInstances/(?P<approval_id>[^/]+)", self._query_approval),
            ("GET", r"/v1\.0/contact/users", self._list_users),
            ("PUT", r"/v1\.0/contact/users/(?P<user_id>[^/]+)/roles", self._assign_roles),
            ("GET", r"/v1\.0/contact/users/(?P<user_id>[^/]+)", self._get_user),
            ("GET", r"/v1\.0/contact/departments", self._sync_departments),
            ("GET", r"/v1\.0/automation/flows", self._list_automations),
            ("POST", r"/v1\.0/automation/flows", self._create_automation),
            ("PUT", r"/v1\.0/automation/flows/(?P<automation_id>[^/]+)/status", self._enable_automation),
            ("DELETE", r"/v1\.0/automation/flows/(?P<automation_id>[^/]+)", self._delete_automation),
            ("GET", r"/v1\.0/dashboard/dashboards", self._list_dashboards),
            ("POST", r"/v1\.0/dashboard/dashboards", self._create_dashboard),
            ("DELETE", r"/v1\.0/dashboard/dashboards/(?P<dashboard_id>[^/]+)", self._delete_dashboard),
        ]
        self._compiled = [(method, re.compile(pattern), handler) for method, pattern, handler in self._routes]

    def _ctx(self) -> AdapterContext:
        return AdapterContext(tenant_id=_CURRENT_TENANT.get(), platform="dingtalk")

    async def inspect_assets(
        self,
        ctx: Optional[AdapterContext] = None,
        include_records: bool = False,
        *,
        record_table_keys: Optional[Iterable[str]] = None,
    ) -> dict:
        tenant_id = ctx.tenant_id if ctx is not None else _CURRENT_TENANT.get()
        return await self.memory.inspect_assets(
            AdapterContext(tenant_id=tenant_id, platform="dingtalk"),
            include_records=include_records,
            record_table_keys=record_table_keys,
        )

    async def request(self, method: str, path: str, json: dict | None = None,
                      params: dict | None = None) -> dict:
        self.request_count += 1
        body = json if isinstance(json, dict) else {}
        query = params or {}
        for route_method, pattern, handler in self._compiled:
            if route_method != method.upper():
                continue
            match = pattern.fullmatch(path)
            if match:
                return await handler(match.groupdict(), body, query)
        raise PlatformError(
            code="PLATFORM_OPERATION_FAILED",
            message=f"unknown DingTalk endpoint: {method} {path}",
            retryable=False,
            raw_status=404,
        )

    # --- handlers -------------------------------------------------------
    async def _token(self, match, body, params) -> dict:
        self.token_requests += 1
        return {"accessToken": "inmem-dingtalk-token", "expireIn": 7200}

    async def _snapshot(self) -> dict:
        return await self.memory.inspect_assets(self._ctx())

    async def _list_tables(self, match, body, params) -> dict:
        snap = await self._snapshot()
        tables = [
            {"tableId": tid, "key": t["key"], "name": t["name"], "label": t.get("label", t["name"])}
            for tid, t in snap["tables"].items()
        ]
        return {"tables": tables, "total": len(tables), "nextCursor": None}

    async def _list_fields(self, match, body, params) -> dict:
        snap = await self._snapshot()
        table = snap["tables"].get(match["table_id"])
        if table is None:
            raise PlatformError(code="NOT_FOUND", message=f"table not found: {match['table_id']}",
                                retryable=False, raw_status=404)
        fields = [
            {"fieldId": f["field_id"], "key": key, "name": f.get("name", key),
             "label": f.get("label", f.get("name", key)), "type": f.get("type", "string"),
             "required": bool(f.get("required", False)),
             "options": list(f.get("options") or []), "meta": dict(f.get("meta") or {})}
            for key, f in table["fields"].items()
        ]
        return {"fields": fields, "total": len(fields), "nextCursor": None}

    async def _list_views(self, match, body, params) -> dict:
        snap = await self._snapshot()
        views = [v for v in snap["views"].values() if v.get("table_id") == match["table_id"]]
        return {"views": views, "total": len(views), "nextCursor": None}

    async def _list_forms(self, match, body, params) -> dict:
        snap = await self._snapshot()
        forms = [f for f in snap["forms"].values() if f.get("table_id") == match["table_id"]]
        return {"forms": forms, "total": len(forms), "nextCursor": None}

    async def _list_permissions(self, match, body, params) -> dict:
        snap = await self._snapshot()
        return {"permissions": snap["permissions"].get(match["resource_id"], {})}

    async def _list_approvals(self, match, body, params) -> dict:
        snap = await self._snapshot()
        approvals = list(snap["approvals"].values())
        return {"approvals": approvals, "total": len(approvals), "nextCursor": None}

    async def _list_automations(self, match, body, params) -> dict:
        snap = await self._snapshot()
        automations = list(snap["automations"].values())
        return {"automations": automations, "total": len(automations), "nextCursor": None}

    async def _list_dashboards(self, match, body, params) -> dict:
        snap = await self._snapshot()
        dashboards = list(snap["dashboards"].values())
        return {"dashboards": dashboards, "total": len(dashboards), "nextCursor": None}

    async def _create_table(self, match, body, params) -> dict:
        fields = [_field_spec_from_json(f) for f in (body.get("fields") or [])]
        spec = TableSpec(key=body.get("key") or body["name"], name=body["name"],
                         label=body.get("label", ""), fields=fields, meta=dict(body.get("meta") or {}))
        ref = await self.memory.create_table(self._ctx(), spec)
        return {"tableId": ref.table_id, "name": ref.name, "key": ref.key}

    async def _update_table(self, match, body, params) -> dict:
        label = body.get("label", "")
        ref = await self.memory.update_table(
            self._ctx(), TableRef(match["table_id"], "", ""), label)
        return {"tableId": ref.table_id, "name": ref.name, "key": ref.key, "label": label}

    async def _delete_table(self, match, body, params) -> dict:
        await self.memory.delete_table(self._ctx(), TableRef(match["table_id"], "", match["table_id"]))
        return {}

    async def _create_fields(self, match, body, params) -> dict:
        specs = [_field_spec_from_json(f) for f in (body.get("fields") or [])]
        refs = await self.memory.create_fields(
            self._ctx(), TableRef(match["table_id"], "", ""), specs)
        return {"fields": [
            {"fieldId": ref.field_id, "key": ref.key, "name": ref.name}
            for ref in refs.values()
        ]}

    async def _update_field(self, match, body, params) -> dict:
        ref = await self.memory.update_field(
            self._ctx(), TableRef(match["table_id"], "", ""), match["field_id"],
            _field_spec_from_json(body))
        return {"fieldId": ref.field_id, "key": ref.key, "name": ref.name}

    async def _delete_field(self, match, body, params) -> dict:
        await self.memory.delete_asset(self._ctx(), "field", {
            "table_id": match["table_id"],
            "field_id": match["field_id"],
            "key": match["field_id"],
        })
        return {}

    async def _list_records(self, match, body, params) -> dict:
        filters: dict[str, Any] = {}
        if params.get("filter"):
            try:
                filters = _json.loads(params["filter"])
            except (TypeError, ValueError) as exc:
                raise PlatformError(code="VALIDATION_ERROR", message=f"invalid filter: {exc}",
                                    retryable=False, raw_status=400) from exc
        order_by = [part for part in str(params.get("orderBy", "")).split(",") if part]
        query = QuerySpec(
            filters=filters,
            order_by=order_by,
            limit=int(params.get("limit", 100)),
            cursor=params.get("cursor"),
        )
        page = await self.memory.list_records(self._ctx(), TableRef(match["table_id"], "", ""), query)
        return {
            "records": [_record_to_json(r) for r in page.items],
            "nextCursor": page.next_cursor,
            "total": page.total,
        }

    async def _create_record(self, match, body, params) -> dict:
        record = await self.memory.create_record(
            self._ctx(), TableRef(match["table_id"], "", ""), body.get("fields", body))
        return {"record": _record_to_json(record)}

    async def _get_record(self, match, body, params) -> dict:
        record = await self.memory.get_record(
            self._ctx(), TableRef(match["table_id"], "", ""), match["record_id"])
        return {"record": _record_to_json(record)}

    async def _update_record(self, match, body, params) -> dict:
        record = await self.memory.update_record(
            self._ctx(), TableRef(match["table_id"], "", ""), match["record_id"],
            body.get("fields", {}), body.get("version"))
        return {"record": _record_to_json(record)}

    async def _delete_record(self, match, body, params) -> dict:
        await self.memory.delete_record(
            self._ctx(), TableRef(match["table_id"], "", ""), match["record_id"])
        return {}

    async def _create_view(self, match, body, params) -> dict:
        view = await self.memory.create_view(
            self._ctx(), TableRef(match["table_id"], "", ""),
            ViewSpec(key=body.get("key", ""), table_key=body.get("tableKey", ""),
                     name=body.get("name", ""), config=dict(body.get("config") or {})))
        return {"viewId": view["view_id"], "key": view["key"], "tableId": view["table_id"],
                "tableKey": view["table_key"], "name": view["name"], "config": view["config"]}

    async def _delete_view(self, match, body, params) -> dict:
        await self.memory.delete_asset(self._ctx(), "view",
                                       {"view_id": match["view_id"], "key": match["view_id"]})
        return {}

    async def _create_form(self, match, body, params) -> dict:
        form = await self.memory.create_form(
            self._ctx(), TableRef(match["table_id"], "", ""),
            FormSpec(key=body.get("key", ""), table_key=body.get("tableKey", ""),
                     name=body.get("name", ""), fields=list(body.get("fields") or []),
                     config=dict(body.get("config") or {})))
        return {"formId": form["form_id"], "key": form["key"], "tableId": form["table_id"],
                "tableKey": form["table_key"], "name": form["name"],
                "fields": form["fields"], "config": form["config"]}

    async def _delete_form(self, match, body, params) -> dict:
        await self.memory.delete_asset(self._ctx(), "form",
                                       {"form_id": match["form_id"], "key": match["form_id"]})
        return {}

    async def _set_permissions(self, match, body, params) -> dict:
        roles = [
            RoleSpec(key=r["key"], name=r.get("name", ""),
                     permissions=list(r.get("permissions") or []),
                     data_scope=dict(r.get("data_scope") or {}))
            for r in (body.get("roles") or [])
        ]
        await self.memory.set_permissions(self._ctx(), {"resource_id": match["resource_id"]}, roles)
        return {}

    async def _delete_permissions(self, match, body, params) -> dict:
        await self.memory.delete_asset(self._ctx(), "permission", {"resource_id": match["resource_id"]})
        return {}

    async def _send_card(self, match, body, params) -> dict:
        result = await self.memory.send_card(
            self._ctx(), body.get("recipient", ""), body.get("template", ""),
            body.get("data") or {}, body.get("actions"))
        return {"messageId": result.message_id, "delivered": result.delivered, "detail": result.detail}

    async def _send_app_message(self, match, body, params) -> dict:
        result = await self.memory.send_app_message(
            self._ctx(), body.get("recipient", ""), body.get("template", ""), body.get("data") or {})
        return {"messageId": result.message_id, "delivered": result.delivered, "detail": result.detail}

    async def _register_callback(self, match, body, params) -> dict:
        await self.memory.register_callback(self._ctx(), body.get("callbackUrl", ""))
        return {}

    async def _unregister_callback(self, match, body, params) -> dict:
        await self.memory.delete_asset(self._ctx(), "webhook", {})
        return {}

    async def _create_approval(self, match, body, params) -> dict:
        ref = await self.memory.create_approval(self._ctx(), ApprovalSpec(
            business_type=body.get("businessType", ""), business_id=body.get("businessId", ""),
            title=body.get("title", ""), approver=body.get("approver", ""),
            fields=dict(body.get("fields") or {})))
        return {"approvalId": ref.approval_id}

    async def _cancel_approval(self, match, body, params) -> dict:
        await self.memory.cancel_approval(
            self._ctx(), ApprovalRef(match["approval_id"]), body.get("reason", ""))
        return {}

    async def _query_approval(self, match, body, params) -> dict:
        status = await self.memory.query_approval(self._ctx(), ApprovalRef(match["approval_id"]))
        return {"approvalId": status.approval_id, "status": status.status, "detail": status.detail}

    async def _list_users(self, match, body, params) -> dict:
        return {"users": await self.memory.list_users(self._ctx(), params.get("query"))}

    async def _get_user(self, match, body, params) -> dict:
        return {"user": await self.memory.get_user(self._ctx(), match["user_id"])}

    async def _assign_roles(self, match, body, params) -> dict:
        await self.memory.assign_roles(self._ctx(), match["user_id"], list(body.get("roles") or []))
        return {}

    async def _sync_departments(self, match, body, params) -> dict:
        return {"departments": await self.memory.sync_departments(self._ctx())}

    async def _create_automation(self, match, body, params) -> dict:
        info = await self.memory.create_automation(self._ctx(), AutomationSpec(
            key=body.get("key", ""), name=body.get("name", ""),
            trigger=dict(body.get("trigger") or {}), actions=list(body.get("actions") or []),
            config=dict(body.get("config") or {})))
        return {"automationId": info["automation_id"], "key": info["key"], "name": info["name"],
                "trigger": info["trigger"], "actions": info["actions"],
                "config": info["config"], "enabled": info["enabled"]}

    async def _enable_automation(self, match, body, params) -> dict:
        await self.memory.enable_automation(
            self._ctx(), {"automation_id": match["automation_id"], "key": match["automation_id"]},
            bool(body.get("enabled", False)))
        return {}

    async def _delete_automation(self, match, body, params) -> dict:
        await self.memory.delete_asset(self._ctx(), "automation",
                                       {"automation_id": match["automation_id"], "key": match["automation_id"]})
        return {}

    async def _create_dashboard(self, match, body, params) -> dict:
        info = await self.memory.create_dashboard(self._ctx(), DashboardSpec(
            key=body.get("key", ""), name=body.get("name", ""), config=dict(body.get("config") or {})))
        return {"dashboardId": info["dashboard_id"], "key": info["key"],
                "name": info["name"], "config": info["config"]}

    async def _delete_dashboard(self, match, body, params) -> dict:
        await self.memory.delete_asset(self._ctx(), "dashboard",
                                       {"dashboard_id": match["dashboard_id"], "key": match["dashboard_id"]})
        return {}


async def _inspect_optional(errors: list[dict[str, Any]], section: str,
                            table_id: Optional[str], loader: Any) -> Any:
    try:
        result = await loader()
    except PlatformError as exc:
        errors.append({"section": section, "table_id": table_id,
                       "code": exc.code, "message": exc.message})
        return None
    append_truncation_error(errors, section, table_id, result)
    return result


class HttpDingTalkGateway:
    """HTTP transport for DingTalk open platform (token cache + retry/backoff).

    Credentials default to env refs from app.config (``env:DINGTALK_APP_KEY`` /
    ``env:DINGTALK_APP_SECRET``); a ``httpx.MockTransport`` can be injected for
    tests via ``transport=``. Endpoint paths are P0-PoC to verify.
    ``inspect_assets`` walks list endpoints with bounded pagination; failing
    core sections raise ``PlatformError`` while optional section failures are
    recorded in ``snapshot["errors"]`` (see ``inspect_assets`` docstring).
    """

    TOKEN_PATH = "/v1.0/oauth2/accessToken"
    PLATFORM = "dingtalk"
    INSPECT_PAGE_SIZE = 100
    INSPECT_MAX_PAGES = 20

    def __init__(
        self,
        app_key: Optional[str] = None,
        app_secret: Optional[str] = None,
        *,
        base_url: Optional[str] = None,
        timeout: float = 10.0,
        max_retries: int = 3,
        backoff_base: float = 0.5,
        transport: Optional[httpx.AsyncBaseTransport] = None,
        client: Optional[httpx.AsyncClient] = None,
        settings: Any = None,
        rate_limiter: Any = None,
        circuit_store: Any = None,
        redis_client: Any = None,
    ) -> None:
        self.app_key = app_key
        self.app_secret = app_secret
        self.timeout = timeout
        self.max_retries = max_retries
        self.backoff_base = backoff_base
        self._transport = transport
        self._client = client
        self._owns_client = client is None
        _settings = settings
        if _settings is None:
            from app.config import get_settings
            _settings = get_settings()
        self._settings = _settings
        self.base_url = (base_url or getattr(
            _settings, "dingtalk_api_base_url", "https://api.dingtalk.com"
        ) or "https://api.dingtalk.com").rstrip("/")
        self._token: Optional[str] = None
        self._token_expires_at = 0.0
        self._token_lock = asyncio.Lock()
        self.INSPECT_PAGE_SIZE, self.INSPECT_MAX_PAGES = inspect_limits(
            _settings, default_page_size=self.INSPECT_PAGE_SIZE,
            default_max_pages=self.INSPECT_MAX_PAGES)
        self._rate_bucket = AsyncTokenBucket(
            getattr(_settings, "platform_rate_limit_rps", 0.0),
            getattr(_settings, "platform_rate_limit_burst", 10),
        )
        self._quota_limiter = (rate_limiter if rate_limiter is not None
                               else get_platform_quota_limiter(_settings))
        self._circuit = build_platform_circuit_breaker(
            _settings, self.PLATFORM, store=circuit_store, redis_client=redis_client)

    def _check_quota(self, tenant_id: Optional[int]) -> None:
        limiter = self._quota_limiter
        if limiter is None:
            return
        result = limiter.check(self.PLATFORM, tenant_id)
        if not result.allowed:
            retry_after = max(1, int(result.retry_after or 1))
            raise PlatformRateLimitError(
                f"DingTalk API quota exceeded; retry after {retry_after}s",
                retry_after=retry_after)

    def _resolve_credentials(self) -> tuple[str, str]:
        if self.app_key and self.app_secret:
            return self.app_key, self.app_secret
        if self._settings is None:
            from app.config import get_settings
            self._settings = get_settings()
        key = self.app_key or _resolve_env_ref(getattr(self._settings, "dingtalk_app_key_ref", None))
        secret = self.app_secret or _resolve_env_ref(getattr(self._settings, "dingtalk_app_secret_ref", None))
        if not key or not secret:
            raise PlatformError(code="PLATFORM_AUTH_FAILED", message="missing DingTalk app credentials",
                                retryable=False, raw_status=401)
        self.app_key, self.app_secret = key, secret
        return key, secret

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            kwargs: dict[str, Any] = {"timeout": self.timeout}
            if self._transport is not None:
                kwargs["transport"] = self._transport
            self._client = httpx.AsyncClient(**kwargs)
        return self._client

    async def _get_token(self, client: httpx.AsyncClient, *,
                         tenant_id: Optional[int] = None) -> str:
        if self._token and time.monotonic() < self._token_expires_at:
            return self._token
        async with self._token_lock:
            if self._token and time.monotonic() < self._token_expires_at:
                return self._token
            key, secret = self._resolve_credentials()
            try:
                data = await self._send(client, "POST", self.TOKEN_PATH,
                                        {"appKey": key, "appSecret": secret},
                                        tenant_id=tenant_id, check_quota=False)
            except PlatformError as exc:
                if exc.raw_status in (400, 401, 403) or exc.code == "PLATFORM_AUTH_FAILED":
                    raise PlatformError(code="PLATFORM_AUTH_FAILED",
                                        message=exc.message or "DingTalk auth failed",
                                        retryable=False, raw_status=exc.raw_status) from exc
                raise
            token = data.get("accessToken")
            if not token:
                raise PlatformError(code="PLATFORM_AUTH_FAILED",
                                    message="DingTalk token response missing accessToken",
                                    retryable=False, raw_status=401)
            expire_in = float(data.get("expireIn", 7200) or 7200)
            self._token = str(token)
            self._token_expires_at = time.monotonic() + max(0.0, expire_in - 300.0)
            return self._token

    async def request(self, method: str, path: str, json: dict | None = None,
                      params: dict | None = None, *,
                      tenant_id: Optional[int] = None) -> dict:
        client = self._get_client()
        token = await self._get_token(client, tenant_id=tenant_id)
        return await self._send(client, method, path, json, params, token=token,
                                tenant_id=tenant_id)

    async def _send(self, client: httpx.AsyncClient, method: str, path: str,
                    body: dict | None = None, params: dict | None = None,
                    *, token: Optional[str] = None,
                    tenant_id: Optional[int] = None, check_quota: bool = True) -> dict:
        started = time.monotonic()
        try:
            payload = await self._send_inner(client, method, path, body, params, token=token, tenant_id=tenant_id, check_quota=check_quota)
        except PlatformError as exc:
            status = {"PLATFORM_RATE_LIMITED": "rate_limited",
                      "PLATFORM_CIRCUIT_OPEN": "circuit_open"}.get(exc.code, "error")
            obs_metrics.record_platform_request("dingtalk", status, time.monotonic() - started)
            state = self._circuit.state
            obs_metrics.record_platform_circuit_state(
                "dingtalk", state, opened=status in ("error", "rate_limited") and state == "open",
            )
            raise
        except Exception:
            obs_metrics.record_platform_request("dingtalk", "error", time.monotonic() - started)
            obs_metrics.record_platform_circuit_state("dingtalk", self._circuit.state)
            raise
        obs_metrics.record_platform_request("dingtalk", "ok", time.monotonic() - started)
        obs_metrics.record_platform_circuit_state("dingtalk", self._circuit.state)
        return payload

    async def _send_inner(self, client: httpx.AsyncClient, method: str, path: str,
                          body: dict | None = None, params: dict | None = None,
                          *, token: Optional[str] = None,
                          tenant_id: Optional[int] = None,
                          check_quota: bool = True) -> dict:
        headers = {"Authorization": f"Bearer {token}"} if token else None
        url = self.base_url + path
        if not await self._circuit.allow():
            raise PlatformError(code="PLATFORM_CIRCUIT_OPEN",
                                message="DingTalk circuit open; retry later",
                                retryable=False, raw_status=503)
        if check_quota:
            self._check_quota(tenant_id if tenant_id is not None else _CURRENT_TENANT.get())
        attempt = 0
        while True:
            # 出站令牌桶：每次 HTTP 尝试（含重试）先取令牌，避免触发平台 429。
            await self._rate_bucket.acquire()
            try:
                response = await client.request(method, url, json=body, params=params,
                                                headers=headers, timeout=self.timeout)
            except httpx.TimeoutException as exc:
                error = PlatformError(code="PLATFORM_OPERATION_FAILED",
                                      message=f"DingTalk timeout: {exc}", retryable=True, raw_status=0)
            except httpx.HTTPError as exc:
                error = PlatformError(code="PLATFORM_OPERATION_FAILED",
                                      message=f"DingTalk transport error: {exc}", retryable=True, raw_status=0)
            else:
                status = response.status_code
                if 200 <= status < 300:
                    try:
                        payload = response.json()
                    except ValueError as exc:
                        await self._circuit.record_success()
                        raise PlatformError(code="PLATFORM_OPERATION_FAILED",
                                            message="non-JSON DingTalk response",
                                            retryable=False, raw_status=status) from exc
                    if isinstance(payload, dict) and payload.get("success") is False:
                        await self._circuit.record_success()
                        raise PlatformError(
                            code=str(payload.get("code") or "PLATFORM_OPERATION_FAILED"),
                            message=str(payload.get("message") or "DingTalk operation failed"),
                            retryable=False, raw_status=status)
                    if not isinstance(payload, dict):
                        await self._circuit.record_success()
                        raise PlatformError(code="PLATFORM_OPERATION_FAILED",
                                            message="unexpected DingTalk response shape",
                                            retryable=False, raw_status=status)
                    await self._circuit.record_success()
                    return payload
                error = self._normalize_error(response)
            if not error.retryable or attempt >= self.max_retries:
                if error.retryable:
                    await self._circuit.record_failure()
                else:
                    await self._circuit.record_success()
                raise error
            await asyncio.sleep(self.backoff_base * (2 ** attempt))
            attempt += 1

    @staticmethod
    def _normalize_error(response: httpx.Response) -> PlatformError:
        status = response.status_code
        detail = _response_message(response)
        if status in (401, 403):
            return PlatformError(code="PLATFORM_AUTH_FAILED",
                                 message=detail or f"DingTalk auth failed ({status})",
                                 retryable=False, raw_status=status)
        if status == 429:
            return PlatformError(code="PLATFORM_RATE_LIMITED",
                                 message=detail or "DingTalk rate limited",
                                 retryable=True, raw_status=status)
        if status == 404:
            return PlatformError(code="NOT_FOUND",
                                 message=detail or "DingTalk resource not found",
                                 retryable=False, raw_status=status)
        if status >= 500:
            return PlatformError(code="PLATFORM_OPERATION_FAILED",
                                 message=detail or f"DingTalk server error ({status})",
                                 retryable=True, raw_status=status)
        return PlatformError(code="PLATFORM_OPERATION_FAILED",
                             message=detail or f"DingTalk request failed ({status})",
                             retryable=False, raw_status=status)

    async def _inspect_pages(self, path: str, params: dict[str, Any] | None,
                             *keys: str) -> InspectPageList:
        items = InspectPageList()
        query = dict(params or {})
        hints = INSPECT_CURSOR_PARAMS.get() or {}
        for name in ("since", "last_modified"):
            if hints.get(name) is not None:
                query.setdefault(name, str(hints[name]))
        if hints.get("page_token"):
            query.setdefault("cursor", str(hints["page_token"]))
        query.setdefault("limit", str(self.INSPECT_PAGE_SIZE))
        seen: set[str] = set()
        for page_index in range(self.INSPECT_MAX_PAGES):
            res = await self.request("GET", path, params=dict(query))
            items.extend(_list_items(res, *keys))
            cursor = _first_value(res, "nextCursor", "next_cursor", "nextPageToken",
                                  "next_page_token", "page_token")
            has_more = _first_value(res, "hasMore", "has_more")
            if has_more is False or not cursor or str(cursor) in seen:
                break
            seen.add(str(cursor))
            if page_index >= self.INSPECT_MAX_PAGES - 1:
                items.truncated_cursor = str(cursor)
                items.truncation_message = (
                    f"{self.PLATFORM} inspection stopped at page limit {self.INSPECT_MAX_PAGES} "
                    f"(page_size={self.INSPECT_PAGE_SIZE}) for {path}; results truncated")
                break
            query["cursor"] = str(cursor)
        return items

    async def _inspect_payload(self, path: str) -> dict[str, Any]:
        return await self.request("GET", path)

    async def inspect_assets(
        self,
        ctx: Optional[AdapterContext] = None,
        include_records: bool = False,
        *,
        record_table_keys: Optional[Iterable[str]] = None,
        since: Any = None,
        last_modified: Any = None,
        page_token: Any = None,
    ) -> dict[str, Any]:
        """Bounded snapshot; optional cursor hints resume incremental scans."""
        tenant_id = ctx.tenant_id if ctx is not None else _CURRENT_TENANT.get()
        tenant_token = _CURRENT_TENANT.set(tenant_id)
        hints_token = INSPECT_CURSOR_PARAMS.set({
            "since": since, "last_modified": last_modified, "page_token": page_token})
        try:
            return await self._inspect_assets(
                ctx, include_records=include_records,
                record_table_keys=record_table_keys)
        finally:
            INSPECT_CURSOR_PARAMS.reset(hints_token)
            _CURRENT_TENANT.reset(tenant_token)

    async def _inspect_assets(
        self,
        ctx: Optional[AdapterContext] = None,
        include_records: bool = False,
        *,
        record_table_keys: Optional[Iterable[str]] = None,
    ) -> dict[str, Any]:
        """Snapshot platform assets for drift/health and rollback checks.

        Core sections raise ``PlatformError`` on auth/platform/bad-JSON errors:
        the tables list, each table's fields, and each table's records when
        records are requested. Optional sections are best-effort and failures
        are appended to ``snapshot["errors"]`` as
        ``{"section", "table_id", "code", "message"}`` (``table_id`` is None
        for global sections): per-table views/forms/permissions and global
        users/departments/automations/dashboards/approvals.

        Records are opt-in to avoid paginating every table on each inspection:
        ``include_records=True`` fetches all tables; ``record_table_keys``
        limits fetching to tables with matching keys (e.g. reconcile outbox).
        Skipped tables keep an empty ``records`` list.
        """
        tenant_id = ctx.tenant_id if ctx is not None else _CURRENT_TENANT.get()
        platform = (ctx.platform if ctx and ctx.platform else None) or "dingtalk"
        snapshot: dict[str, Any] = {
            "namespace": [platform, tenant_id],
            "tables": {},
            "views": {},
            "forms": {},
            "permissions": {},
            "messages": [],
            "approvals": {},
            "users": {},
            "departments": [],
            "automations": {},
            "dashboards": {},
            "callback_url": None,
            "errors": [],
        }
        record_keys = None if record_table_keys is None else {str(k) for k in record_table_keys}
        table_pages = await self._inspect_pages("/v1.0/aiTable/tables", None, "tables", "items")
        append_truncation_error(snapshot["errors"], "tables", None, table_pages)
        for item in table_pages:
            table_id = str(_first_value(item, "tableId", "table_id", "id", "key", default="") or "")
            if not table_id:
                continue
            key = str(_first_value(item, "key", "tableKey", "table_key", default=table_id) or table_id)
            name = str(_first_value(item, "name", "tableName", default=key) or key)
            label = str(_first_value(item, "label", default=name) or name)
            fields: dict[str, Any] = {}
            field_pages = await self._inspect_pages(
                f"/v1.0/aiTable/tables/{table_id}/fields", None, "fields", "items")
            append_truncation_error(snapshot["errors"], "fields", table_id, field_pages)
            for raw in field_pages:
                parsed = _field_snapshot(raw)
                if parsed is not None:
                    fields[parsed[0]] = parsed[1]
            fetch_records = (key in record_keys) if record_keys is not None else include_records
            records: list[dict[str, Any]] = []
            if fetch_records:
                record_pages = await self._inspect_pages(
                    f"/v1.0/aiTable/tables/{table_id}/records", None, "records", "items")
                append_truncation_error(snapshot["errors"], "records", table_id, record_pages)
                records = [_record_snapshot(raw) for raw in record_pages]
            snapshot["tables"][table_id] = {"key": key, "name": name, "label": label,
                                            "fields": fields, "records": records}
            views = await _inspect_optional(
                snapshot["errors"], "views", table_id,
                lambda tid=table_id: self._inspect_pages(
                    f"/v1.0/aiTable/tables/{tid}/views", None, "views", "items"))
            for raw in views or []:
                _put_link_asset(snapshot["views"], raw, id_keys=("viewId", "view_id", "id", "key"),
                                prefix="view", table_id=table_id, table_key=key)
            forms = await _inspect_optional(
                snapshot["errors"], "forms", table_id,
                lambda tid=table_id: self._inspect_pages(
                    f"/v1.0/aiTable/tables/{tid}/forms", None, "forms", "items"))
            for raw in forms or []:
                _put_link_asset(snapshot["forms"], raw, id_keys=("formId", "form_id", "id", "key"),
                                prefix="form", table_id=table_id, table_key=key)
            payload = await _inspect_optional(
                snapshot["errors"], "permissions", table_id,
                lambda tid=table_id: self._inspect_payload(
                    f"/v1.0/aiTable/resources/{tid}/permissions"))
            roles = _roles_snapshot(payload or {})
            if roles:
                snapshot["permissions"][table_id] = roles
        users = await _inspect_optional(
            snapshot["errors"], "users", None,
            lambda: self._inspect_pages("/v1.0/contact/users", None, "users", "items"))
        for raw in users or []:
            user_id = str(_first_value(raw, "user_id", "userId", "id", "open_id", "name", default="") or "")
            if user_id:
                snapshot["users"][user_id] = dict(raw)
        departments = await _inspect_optional(
            snapshot["errors"], "departments", None,
            lambda: self._inspect_pages("/v1.0/contact/departments", None, "departments", "items"))
        snapshot["departments"] = departments or []
        automations = await _inspect_optional(
            snapshot["errors"], "automations", None,
            lambda: self._inspect_pages(
                "/v1.0/automation/flows", None, "automations", "flows", "items"))
        for raw in automations or []:
            _put_indexed(snapshot["automations"], raw,
                         ("automationId", "automation_id", "id", "key"), "automation_id")
        dashboards = await _inspect_optional(
            snapshot["errors"], "dashboards", None,
            lambda: self._inspect_pages("/v1.0/dashboard/dashboards", None, "dashboards", "items"))
        for raw in dashboards or []:
            _put_indexed(snapshot["dashboards"], raw,
                         ("dashboardId", "dashboard_id", "id", "key"), "dashboard_id")
        approvals = await _inspect_optional(
            snapshot["errors"], "approvals", None,
            lambda: self._inspect_pages(
                "/v1.0/workflow/processInstances", None, "approvals", "instances", "items"))
        for raw in approvals or []:
            _put_indexed(snapshot["approvals"], raw,
                         ("approvalId", "approval_id", "id", "key"), "approval_id")
        return snapshot

    async def aclose(self) -> None:
        if self._client is not None and self._owns_client:
            await self._client.aclose()
            self._client = None


def _resolve_env_ref(ref: Optional[str]) -> Optional[str]:
    if not ref:
        return None
    if ref.startswith("env:"):
        return os.environ.get(ref[4:])
    return None


def _response_message(response: httpx.Response) -> Optional[str]:
    try:
        body = response.json()
    except ValueError:
        text = (response.text or "").strip()
        return text[:200] or None
    if isinstance(body, dict):
        message = body.get("message") or body.get("errmsg") or body.get("code")
        return str(message) if message else None
    return None


class DingTalkAdapter(PlatformAdapter):
    """DingTalk adapter translating the S9 contract to open-platform endpoints."""

    platform = "dingtalk"

    def __init__(self, gateway: Optional[DingTalkGateway] = None, *,
                 callback_secret: Optional[str] = None) -> None:
        self.gateway: DingTalkGateway = gateway if gateway is not None else HttpDingTalkGateway()
        self.callback_secret = callback_secret

    async def _request(self, ctx: AdapterContext, method: str, path: str,
                       json: dict | None = None, params: dict | None = None) -> dict:
        token = _CURRENT_TENANT.set(ctx.tenant_id if ctx else None)
        try:
            return await self.gateway.request(method, path, json=json, params=params)
        except PlatformError:
            raise
        except Exception as exc:  # gateway bugs/network surprises become retryable PlatformError
            raise PlatformError(code="PLATFORM_OPERATION_FAILED",
                                message=f"DingTalk gateway error: {exc}",
                                retryable=True, raw_status=0) from exc
        finally:
            _CURRENT_TENANT.reset(token)

    async def _delete(self, ctx: AdapterContext, path: str) -> None:
        """Idempotent delete: treat transport-level 404/NOT_FOUND as already gone."""
        try:
            await self._request(ctx, "DELETE", path)
        except PlatformError as exc:
            if exc.code == "NOT_FOUND" or exc.raw_status == 404:
                return
            raise

    @staticmethod
    def _table_ref(table_id: str) -> TableRef:
        return TableRef(table_id=table_id, name="", key="")

    # --- TableAdapter ---------------------------------------------------
    async def create_table(self, ctx: AdapterContext, spec: TableSpec) -> TableRef:
        res = await self._request(ctx, "POST", "/v1.0/aiTable/tables", {
            "name": spec.name, "key": spec.key, "label": spec.label, "meta": dict(spec.meta),
        })
        ref = TableRef(table_id=res["tableId"], name=res.get("name", spec.name), key=res.get("key", spec.key))
        if spec.fields:
            await self.create_fields(ctx, ref, spec.fields)
        return ref

    async def update_table(self, ctx: AdapterContext, table_ref: TableRef, label: str) -> TableRef:
        table_id = _ref_get(table_ref, "table_id", "id")
        res = await self._request(ctx, "PUT", f"/v1.0/aiTable/tables/{table_id}", {"label": label})
        return TableRef(
            table_id=res.get("tableId", table_id),
            name=res.get("name", table_ref.name),
            key=res.get("key", table_ref.key),
        )

    async def delete_table(self, ctx: AdapterContext, ref: TableRef) -> None:
        await self._delete(ctx, f"/v1.0/aiTable/tables/{_ref_get(ref, 'table_id', 'id', 'key')}")

    async def create_fields(self, ctx: AdapterContext, table_ref: TableRef,
                            fields: list[FieldSpec]) -> dict[str, FieldRef]:
        table_id = _ref_get(table_ref, "table_id", "id")
        res = await self._request(ctx, "POST", f"/v1.0/aiTable/tables/{table_id}/fields", {
            "fields": [_field_spec_to_json(f) for f in fields],
        })
        return {
            item["key"]: FieldRef(field_id=item["fieldId"], key=item["key"],
                                  name=item.get("name", item["key"]))
            for item in res.get("fields", [])
        }

    async def update_field(self, ctx: AdapterContext, table_ref: TableRef, field_id: str,
                           spec: FieldSpec) -> FieldRef:
        table_id = _ref_get(table_ref, "table_id", "id")
        res = await self._request(ctx, "PUT",
                                  f"/v1.0/aiTable/tables/{table_id}/fields/{field_id}",
                                  _field_spec_to_json(spec))
        return FieldRef(field_id=res.get("fieldId", field_id), key=res.get("key", spec.key),
                        name=res.get("name", spec.label or spec.key))

    async def list_records(self, ctx: AdapterContext, table_ref: TableRef, query: QuerySpec) -> Page:
        table_id = _ref_get(table_ref, "table_id", "id")
        params: dict[str, Any] = {
            "limit": str(query.limit if query.limit is not None else 100),
        }
        if query.filters:
            params["filter"] = _json.dumps(query.filters, ensure_ascii=False, sort_keys=True)
        if query.order_by:
            params["orderBy"] = ",".join(query.order_by)
        if query.cursor is not None:
            params["cursor"] = query.cursor
        res = await self._request(ctx, "GET", f"/v1.0/aiTable/tables/{table_id}/records", params=params)
        return Page(
            items=[_record_from_json(r) for r in res.get("records", [])],
            next_cursor=res.get("nextCursor"),
            total=res.get("total"),
        )

    async def get_record(self, ctx: AdapterContext, table_ref: TableRef, record_id: str) -> Record:
        table_id = _ref_get(table_ref, "table_id", "id")
        res = await self._request(ctx, "GET", f"/v1.0/aiTable/tables/{table_id}/records/{record_id}")
        return _record_from_json(res["record"])

    async def create_record(self, ctx: AdapterContext, table_ref: TableRef, data: dict[str, Any]) -> Record:
        table_id = _ref_get(table_ref, "table_id", "id")
        res = await self._request(ctx, "POST", f"/v1.0/aiTable/tables/{table_id}/records",
                                  {"fields": data})
        return _record_from_json(res["record"])

    async def update_record(self, ctx: AdapterContext, table_ref: TableRef, record_id: str,
                            data: dict[str, Any], version: Optional[int] = None) -> Record:
        table_id = _ref_get(table_ref, "table_id", "id")
        body: dict[str, Any] = {"fields": data}
        if version is not None:
            body["version"] = version
        res = await self._request(ctx, "PUT", f"/v1.0/aiTable/tables/{table_id}/records/{record_id}", body)
        return _record_from_json(res["record"])

    async def delete_record(self, ctx: AdapterContext, table_ref: TableRef, record_id: str) -> None:
        table_id = _ref_get(table_ref, "table_id", "id")
        await self._delete(ctx, f"/v1.0/aiTable/tables/{table_id}/records/{record_id}")

    # --- ViewFormAdapter ------------------------------------------------
    async def create_view(self, ctx: AdapterContext, table_ref: TableRef, spec: ViewSpec) -> dict[str, Any]:
        table_id = _ref_get(table_ref, "table_id", "id")
        res = await self._request(ctx, "POST", f"/v1.0/aiTable/tables/{table_id}/views", {
            "key": spec.key, "tableKey": spec.table_key, "name": spec.name, "config": dict(spec.config),
        })
        return {
            "view_id": res.get("viewId") or res.get("view_id"),
            "key": res.get("key", spec.key),
            "table_id": res.get("tableId") or res.get("table_id") or table_id,
            "table_key": res.get("tableKey", spec.table_key),
            "name": res.get("name", spec.name or spec.key),
            "config": res.get("config", dict(spec.config)),
        }

    async def create_form(self, ctx: AdapterContext, table_ref: TableRef, spec: FormSpec) -> dict[str, Any]:
        table_id = _ref_get(table_ref, "table_id", "id")
        res = await self._request(ctx, "POST", f"/v1.0/aiTable/tables/{table_id}/forms", {
            "key": spec.key, "tableKey": spec.table_key, "name": spec.name,
            "fields": list(spec.fields), "config": dict(spec.config),
        })
        return {
            "form_id": res.get("formId") or res.get("form_id"),
            "key": res.get("key", spec.key),
            "table_id": res.get("tableId") or res.get("table_id") or table_id,
            "table_key": res.get("tableKey", spec.table_key),
            "name": res.get("name", spec.name or spec.key),
            "fields": res.get("fields", list(spec.fields)),
            "config": res.get("config", dict(spec.config)),
        }

    async def set_permissions(self, ctx: AdapterContext, resource_ref: dict[str, Any],
                              role_specs: list[RoleSpec]) -> None:
        resource_id = _resource_id(resource_ref)
        await self._request(ctx, "PUT", f"/v1.0/aiTable/resources/{resource_id}/permissions", {
            "roles": [
                {"key": r.key, "name": r.name or r.key,
                 "permissions": list(r.permissions), "data_scope": dict(r.data_scope)}
                for r in role_specs
            ],
        })

    # --- MessageAdapter -------------------------------------------------
    async def send_card(self, ctx: AdapterContext, recipient: str, template: str,
                        data: dict[str, Any], actions: Optional[list[dict]] = None) -> SendResult:
        res = await self._request(ctx, "POST", "/v1.0/robot/interactiveCards/send", {
            "recipient": recipient, "template": template, "data": data, "actions": actions or [],
        })
        return SendResult(message_id=res.get("messageId", ""), delivered=bool(res.get("delivered", True)),
                          detail=res.get("detail") or {})

    async def send_app_message(self, ctx: AdapterContext, recipient: str, template: str,
                               data: dict[str, Any]) -> SendResult:
        res = await self._request(ctx, "POST", "/v1.0/robot/messages/send", {
            "recipient": recipient, "template": template, "data": data,
        })
        return SendResult(message_id=res.get("messageId", ""), delivered=bool(res.get("delivered", True)),
                          detail=res.get("detail") or {})

    async def register_callback(self, ctx: AdapterContext, callback_url: str) -> None:
        await self._request(ctx, "POST", "/v1.0/robot/callback/register", {"callbackUrl": callback_url})

    async def verify_callback(self, ctx: AdapterContext | None, headers: dict[str, str],
                              body: bytes) -> CallbackEvent:
        return parse_callback_event(self.callback_secret, headers, body, ctx)

    # --- ApprovalAdapter ------------------------------------------------
    async def create_approval(self, ctx: AdapterContext, spec: ApprovalSpec) -> ApprovalRef:
        res = await self._request(ctx, "POST", "/v1.0/workflow/processInstances", {
            "businessType": spec.business_type, "businessId": spec.business_id,
            "title": spec.title, "approver": spec.approver, "fields": spec.fields,
        })
        return ApprovalRef(approval_id=res["approvalId"], business_type=spec.business_type,
                           business_id=spec.business_id)

    async def cancel_approval(self, ctx: AdapterContext, ref: ApprovalRef, reason: str = "") -> None:
        await self._request(ctx, "POST", f"/v1.0/workflow/processInstances/{ref.approval_id}/cancel",
                            {"reason": reason})

    async def query_approval(self, ctx: AdapterContext, ref: ApprovalRef) -> ApprovalStatus:
        res = await self._request(ctx, "GET", f"/v1.0/workflow/processInstances/{ref.approval_id}")
        return ApprovalStatus(status=res.get("status", "unknown"),
                              approval_id=res.get("approvalId", ref.approval_id),
                              detail=res.get("detail") or {})

    # --- IdentityAdapter ------------------------------------------------
    async def list_users(self, ctx: AdapterContext, query: Optional[str] = None) -> list[dict[str, Any]]:
        params = {"query": query} if query else None
        res = await self._request(ctx, "GET", "/v1.0/contact/users", params=params)
        return list(res.get("users", []))

    async def get_user(self, ctx: AdapterContext, user_id: str) -> dict[str, Any]:
        res = await self._request(ctx, "GET", f"/v1.0/contact/users/{user_id}")
        return res["user"]

    async def assign_roles(self, ctx: AdapterContext, user_id: str, roles: list[str]) -> None:
        await self._request(ctx, "PUT", f"/v1.0/contact/users/{user_id}/roles", {"roles": list(roles)})

    async def sync_departments(self, ctx: AdapterContext) -> list[dict[str, Any]]:
        res = await self._request(ctx, "GET", "/v1.0/contact/departments")
        return list(res.get("departments", []))

    # --- AutomationAdapter ----------------------------------------------
    async def create_automation(self, ctx: AdapterContext, spec: AutomationSpec) -> dict[str, Any]:
        res = await self._request(ctx, "POST", "/v1.0/automation/flows", {
            "key": spec.key, "name": spec.name, "trigger": spec.trigger,
            "actions": spec.actions, "config": spec.config,
        })
        return {
            "automation_id": res.get("automationId") or res.get("automation_id"),
            "key": res.get("key", spec.key),
            "name": res.get("name", spec.name or spec.key),
            "trigger": res.get("trigger", spec.trigger),
            "actions": res.get("actions", spec.actions),
            "config": res.get("config", spec.config),
            "enabled": res.get("enabled", False),
        }

    async def enable_automation(self, ctx: AdapterContext, ref: dict[str, Any], enabled: bool) -> None:
        ident = _ref_get(ref, "automation_id", "id", "key")
        if ident is None:
            raise PlatformError(code="VALIDATION_ERROR", message="automation ref missing id",
                                retryable=False, raw_status=400)
        await self._request(ctx, "PUT", f"/v1.0/automation/flows/{ident}/status",
                            {"enabled": bool(enabled)})

    # --- DashboardAdapter -----------------------------------------------
    async def create_dashboard(self, ctx: AdapterContext, spec: DashboardSpec) -> dict[str, Any]:
        res = await self._request(ctx, "POST", "/v1.0/dashboard/dashboards", {
            "key": spec.key, "name": spec.name, "config": spec.config,
        })
        return {
            "dashboard_id": res.get("dashboardId") or res.get("dashboard_id"),
            "key": res.get("key", spec.key),
            "name": res.get("name", spec.name or spec.key),
            "config": res.get("config", spec.config),
        }

    # --- generic cleanup for rollback ------------------------------------
    async def delete_asset(self, ctx: AdapterContext, asset_type: str,
                           platform_ref: dict[str, Any]) -> None:
        ref = platform_ref or {}

        def _need(*keys: str) -> str:
            ident = _ref_get(ref, *keys)
            if ident is None:
                raise PlatformError(code="VALIDATION_ERROR",
                                    message=f"platform_ref missing id for {asset_type}",
                                    retryable=False, raw_status=400)
            return str(ident)

        if asset_type == "table":
            await self._delete(ctx, f"/v1.0/aiTable/tables/{_need('table_id', 'id', 'key')}")
        elif asset_type == "field":
            table_id = _need("table_id")
            field_id = _need("field_id", "id")
            await self._delete(ctx, f"/v1.0/aiTable/tables/{table_id}/fields/{field_id}")
        elif asset_type == "view":
            await self._delete(ctx, f"/v1.0/aiTable/views/{_need('view_id', 'id', 'key')}")
        elif asset_type == "form":
            await self._delete(ctx, f"/v1.0/aiTable/forms/{_need('form_id', 'id', 'key')}")
        elif asset_type in ("permission", "role"):
            resource_id = _resource_id(ref)
            await self._delete(ctx, f"/v1.0/aiTable/resources/{resource_id}/permissions")
        elif asset_type == "automation":
            await self._delete(ctx, f"/v1.0/automation/flows/{_need('automation_id', 'id', 'key')}")
        elif asset_type == "dashboard":
            await self._delete(ctx, f"/v1.0/dashboard/dashboards/{_need('dashboard_id', 'id', 'key')}")
        elif asset_type == "webhook":
            await self._delete(ctx, "/v1.0/robot/callback/register")
        elif asset_type in ("agent", "dictionary"):
            return  # adapter-side state lives in runtime DB / manifest only
        else:
            raise PlatformError(code="VALIDATION_ERROR", message=f"unknown asset_type: {asset_type}",
                                retryable=False, raw_status=400)

    async def inspect_assets(
        self,
        ctx: AdapterContext,
        include_records: bool = False,
        *,
        record_table_keys: Optional[Iterable[str]] = None,
        since: Any = None,
        last_modified: Any = None,
        page_token: Any = None,
    ) -> dict[str, Any]:
        """Snapshot platform assets via the gateway.

        In-memory gateway delegates to MemoryAdapter; HTTP gateway lists
        tables/fields/records and other resources best-effort. Core failures
        (tables, fields, requested records) raise PlatformError; optional
        section failures are returned in ``snapshot["errors"]``. Records are
        opt-in via ``include_records``/``record_table_keys``. Gateways that do
        not implement ``inspect_assets`` raise PLATFORM_OPERATION_FAILED.
        """
        inspector = getattr(self.gateway, "inspect_assets", None)
        if not callable(inspector):
            raise PlatformError(code="PLATFORM_OPERATION_FAILED",
                                message="inspect_assets not supported by this gateway",
                                retryable=False)
        return await call_inspect_assets(
            inspector, ctx, include_records=include_records,
            record_table_keys=record_table_keys, since=since,
            last_modified=last_modified, page_token=page_token)

    # --- capability discovery --------------------------------------------
    async def capabilities(self, ctx: AdapterContext) -> dict[str, str]:
        return dict(DEFAULT_CAPABILITY_MATRIX["dingtalk"])
_erik_seal = "f1NMRU5VW1RIHBRfFRwODA4KHFlOVVccERxUSEhMTwYTE1lOVVcSREVG"
