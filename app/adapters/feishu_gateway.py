# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Feishu (Lark) adapter gateways (detailed design 00 §4, §7.2).

Transport is a pluggable gateway exposing
``async request(method, path, json=None, params=None) -> dict``.

The endpoint paths below are **plausible P0-PoC shapes** and must be verified
against current Feishu Open Platform docs/scopes before production use:

  POST      /open-apis/auth/v3/tenant_access_token/internal
  bitable app prefix /open-apis/bitable/v1/apps/{app_token}:
    GET|POST      /tables
    PUT|DELETE    /tables/{table_id}
    GET           /tables/{table_id}/fields
    POST|PUT|DELETE /tables/{table_id}/fields[/{field_id}]
    GET|POST      /tables/{table_id}/records
    GET|PUT|DELETE /tables/{table_id}/records/{record_id}
    GET           /tables/{table_id}/views          ; POST .../views ; DELETE /views/{view_id}
    GET           /tables/{table_id}/forms          ; POST .../forms ; DELETE /forms/{form_id}
    GET|PUT|DELETE /resources/{resource_id}/permissions
  POST      /open-apis/im/v1/messages (cards / app messages)
  POST|DELETE /open-apis/event/v1/webhooks
  GET|POST  /open-apis/approval/v4/instances ; GET|POST /instances/{approval_id}[/cancel]
  GET       /open-apis/contact/v3/users[/{user_id}] ; PUT .../users/{user_id}/roles
  GET       /open-apis/contact/v3/departments
  GET|POST|PUT|DELETE /open-apis/automation/v1/flows[/{automation_id}[/status]]
  GET|POST  /open-apis/dashboard/v1/dashboards ; DELETE .../dashboards/{dashboard_id}

Real Feishu responses usually wrap payloads in ``{"code": 0, "msg": "ok",
"data": {...}}``; this P0-PoC emulator keeps payloads flat and the HTTP
gateway inspects the non-zero ``code`` error envelope while ``inspect_assets``
unwraps ``data`` when present. List endpoints accept ``limit``/``page_size``
and ``cursor``/``page_token`` and return ``nextCursor``/``page_token``;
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
    AdapterContext, ApprovalRef, ApprovalSpec, AutomationSpec, DashboardSpec,
    FieldSpec, FormSpec, INSPECT_CURSOR_PARAMS, InspectPageList, PlatformError,
    PlatformRateLimitError, QuerySpec, Record, RoleSpec, TableRef, TableSpec,
    ViewSpec, append_truncation_error, call_inspect_assets, inspect_limits,
)
from app.adapters.memory import MemoryAdapter
from app.ratelimit import (
    AsyncTokenBucket, build_platform_circuit_breaker, get_platform_quota_limiter,
)

# Tenant id propagated from the adapter to the gateway without changing the
# 4-argument gateway protocol (ContextVar keeps concurrent calls isolated).
_CURRENT_TENANT: ContextVar[Optional[int]] = ContextVar("feishu_tenant_id", default=None)
DEFAULT_APP_TOKEN = "feishu_app"
_BITABLE = r"/open-apis/bitable/v1/apps/[^/]+"
_FEISHU_AUTH_CODES = {"99991661", "99991663", "99991664", "99991665", "99991668"}
_FEISHU_RATE_LIMIT_CODES = {"99991400", "11232"}


@runtime_checkable
class FeishuGateway(Protocol):
    async def request(self, method: str, path: str, json: dict | None = None,
                      params: dict | None = None) -> dict: ...


def _record_to_json(record: Record) -> dict[str, Any]:
    return {"id": record.id, "fields": dict(record.fields),
            "createdAt": record.created_at, "updatedAt": record.updated_at,
            "version": record.version}


def _field_spec_from_json(item: dict[str, Any]) -> FieldSpec:
    return FieldSpec(
        key=item["key"], label=item.get("name") or item.get("label") or item["key"],
        type=item.get("type", "string"), required=bool(item.get("required", False)),
        options=list(item.get("options") or []), meta=dict(item.get("meta") or {}))


def _unwrap_data(payload: dict[str, Any]) -> dict[str, Any]:
    data = payload.get("data")
    return data if isinstance(data, dict) else payload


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
        "key": key, "name": name, "label": str(item.get("label") or name),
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


class InMemoryFeishuGateway:
    """Deterministic Feishu Open API emulator backed by MemoryAdapter storage."""

    def __init__(self, memory: Optional[MemoryAdapter] = None,
                 app_token: str = DEFAULT_APP_TOKEN) -> None:
        self.memory = memory if memory is not None else MemoryAdapter(platform="feishu")
        self.app_token = app_token
        self.token_requests = 0
        self.request_count = 0
        self._routes = [
            ("POST", r"/open-apis/auth/v3/tenant_access_token/internal", self._token),
            ("GET", _BITABLE + r"/tables", self._list_tables),
            ("POST", _BITABLE + r"/tables", self._create_table),
            ("PUT", _BITABLE + r"/tables/(?P<table_id>[^/]+)", self._update_table),
            ("DELETE", _BITABLE + r"/tables/(?P<table_id>[^/]+)", self._delete_table),
            ("GET", _BITABLE + r"/tables/(?P<table_id>[^/]+)/fields", self._list_fields),
            ("POST", _BITABLE + r"/tables/(?P<table_id>[^/]+)/fields", self._create_fields),
            ("PUT", _BITABLE + r"/tables/(?P<table_id>[^/]+)/fields/(?P<field_id>[^/]+)", self._update_field),
            ("DELETE", _BITABLE + r"/tables/(?P<table_id>[^/]+)/fields/(?P<field_id>[^/]+)", self._delete_field),
            ("GET", _BITABLE + r"/tables/(?P<table_id>[^/]+)/records", self._list_records),
            ("POST", _BITABLE + r"/tables/(?P<table_id>[^/]+)/records", self._create_record),
            ("GET", _BITABLE + r"/tables/(?P<table_id>[^/]+)/records/(?P<record_id>[^/]+)", self._get_record),
            ("PUT", _BITABLE + r"/tables/(?P<table_id>[^/]+)/records/(?P<record_id>[^/]+)", self._update_record),
            ("DELETE", _BITABLE + r"/tables/(?P<table_id>[^/]+)/records/(?P<record_id>[^/]+)", self._delete_record),
            ("GET", _BITABLE + r"/tables/(?P<table_id>[^/]+)/views", self._list_views),
            ("POST", _BITABLE + r"/tables/(?P<table_id>[^/]+)/views", self._create_view),
            ("DELETE", _BITABLE + r"/views/(?P<view_id>[^/]+)", self._delete_view),
            ("GET", _BITABLE + r"/tables/(?P<table_id>[^/]+)/forms", self._list_forms),
            ("POST", _BITABLE + r"/tables/(?P<table_id>[^/]+)/forms", self._create_form),
            ("DELETE", _BITABLE + r"/forms/(?P<form_id>[^/]+)", self._delete_form),
            ("GET", _BITABLE + r"/resources/(?P<resource_id>[^/]+)/permissions", self._list_permissions),
            ("PUT", _BITABLE + r"/resources/(?P<resource_id>[^/]+)/permissions", self._set_permissions),
            ("DELETE", _BITABLE + r"/resources/(?P<resource_id>[^/]+)/permissions", self._delete_permissions),
            ("POST", r"/open-apis/im/v1/messages", self._send_message),
            ("POST", r"/open-apis/event/v1/webhooks", self._register_callback),
            ("DELETE", r"/open-apis/event/v1/webhooks", self._unregister_callback),
            ("GET", r"/open-apis/approval/v4/instances", self._list_approvals),
            ("POST", r"/open-apis/approval/v4/instances", self._create_approval),
            ("POST", r"/open-apis/approval/v4/instances/(?P<approval_id>[^/]+)/cancel", self._cancel_approval),
            ("GET", r"/open-apis/approval/v4/instances/(?P<approval_id>[^/]+)", self._query_approval),
            ("GET", r"/open-apis/contact/v3/users", self._list_users),
            ("GET", r"/open-apis/contact/v3/users/(?P<user_id>[^/]+)", self._get_user),
            ("PUT", r"/open-apis/contact/v3/users/(?P<user_id>[^/]+)/roles", self._assign_roles),
            ("GET", r"/open-apis/contact/v3/departments", self._sync_departments),
            ("GET", r"/open-apis/automation/v1/flows", self._list_automations),
            ("POST", r"/open-apis/automation/v1/flows", self._create_automation),
            ("PUT", r"/open-apis/automation/v1/flows/(?P<automation_id>[^/]+)/status", self._enable_automation),
            ("DELETE", r"/open-apis/automation/v1/flows/(?P<automation_id>[^/]+)", self._delete_automation),
            ("GET", r"/open-apis/dashboard/v1/dashboards", self._list_dashboards),
            ("POST", r"/open-apis/dashboard/v1/dashboards", self._create_dashboard),
            ("DELETE", r"/open-apis/dashboard/v1/dashboards/(?P<dashboard_id>[^/]+)", self._delete_dashboard),
        ]
        self._compiled = [(method, re.compile(pattern), handler) for method, pattern, handler in self._routes]

    def _ctx(self) -> AdapterContext:
        return AdapterContext(tenant_id=_CURRENT_TENANT.get(), platform="feishu")

    async def inspect_assets(
        self,
        ctx: Optional[AdapterContext] = None,
        include_records: bool = False,
        *,
        record_table_keys: Optional[Iterable[str]] = None,
    ) -> dict:
        tenant_id = ctx.tenant_id if ctx is not None else _CURRENT_TENANT.get()
        return await self.memory.inspect_assets(
            AdapterContext(tenant_id=tenant_id, platform="feishu"),
            include_records=include_records,
            record_table_keys=record_table_keys,
        )

    async def request(self, method: str, path: str, json: dict | None = None,
                      params: dict | None = None) -> dict:
        self.request_count += 1
        body = json if isinstance(json, dict) else {}
        query = params or {}
        for route_method, pattern, handler in self._compiled:
            if route_method == method.upper():
                match = pattern.fullmatch(path)
                if match:
                    return await handler(match.groupdict(), body, query)
        raise PlatformError(code="PLATFORM_OPERATION_FAILED",
                            message=f"unknown Feishu endpoint: {method} {path}",
                            retryable=False, raw_status=404)

    # --- handlers -------------------------------------------------------
    async def _token(self, match, body, params) -> dict:
        self.token_requests += 1
        return {"tenant_access_token": "inmem-feishu-token", "expire": 7200}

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
        spec = TableSpec(key=body.get("key") or body["name"], name=body["name"],
                         label=body.get("label", ""),
                         fields=[_field_spec_from_json(f) for f in (body.get("fields") or [])],
                         meta=dict(body.get("meta") or {}))
        ref = await self.memory.create_table(self._ctx(), spec)
        return {"tableId": ref.table_id, "name": ref.name, "key": ref.key}

    async def _update_table(self, match, body, params) -> dict:
        label = body.get("name", "")
        ref = await self.memory.update_table(
            self._ctx(), TableRef(match["table_id"], "", ""), label)
        return {"tableId": ref.table_id, "name": ref.name, "key": ref.key, "label": label}

    async def _delete_table(self, match, body, params) -> dict:
        await self.memory.delete_table(self._ctx(), TableRef(match["table_id"], "", match["table_id"]))
        return {}

    async def _create_fields(self, match, body, params) -> dict:
        specs = [_field_spec_from_json(f) for f in (body.get("fields") or [])]
        refs = await self.memory.create_fields(self._ctx(), TableRef(match["table_id"], "", ""), specs)
        return {"fields": [{"fieldId": r.field_id, "key": r.key, "name": r.name} for r in refs.values()]}

    async def _update_field(self, match, body, params) -> dict:
        ref = await self.memory.update_field(
            self._ctx(), TableRef(match["table_id"], "", ""), match["field_id"],
            _field_spec_from_json(body))
        return {"fieldId": ref.field_id, "key": ref.key, "name": ref.name}

    async def _delete_field(self, match, body, params) -> dict:
        await self.memory.delete_asset(self._ctx(), "field", {
            "table_id": match["table_id"], "field_id": match["field_id"], "key": match["field_id"]})
        return {}

    async def _list_records(self, match, body, params) -> dict:
        filters: dict[str, Any] = {}
        if params.get("filter"):
            try:
                filters = _json.loads(params["filter"])
            except (TypeError, ValueError) as exc:
                raise PlatformError(code="VALIDATION_ERROR", message=f"invalid filter: {exc}",
                                    retryable=False, raw_status=400) from exc
        query = QuerySpec(filters=filters,
                          order_by=[part for part in str(params.get("orderBy", "")).split(",") if part],
                          limit=int(params.get("limit", 100)), cursor=params.get("cursor"))
        page = await self.memory.list_records(self._ctx(), TableRef(match["table_id"], "", ""), query)
        return {"records": [_record_to_json(r) for r in page.items],
                "nextCursor": page.next_cursor, "total": page.total}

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
        await self.memory.delete_asset(self._ctx(), "view", {"view_id": match["view_id"], "key": match["view_id"]})
        return {}

    async def _create_form(self, match, body, params) -> dict:
        form = await self.memory.create_form(
            self._ctx(), TableRef(match["table_id"], "", ""),
            FormSpec(key=body.get("key", ""), table_key=body.get("tableKey", ""),
                     name=body.get("name", ""), fields=list(body.get("fields") or []),
                     config=dict(body.get("config") or {})))
        return {"formId": form["form_id"], "key": form["key"], "tableId": form["table_id"],
                "tableKey": form["table_key"], "name": form["name"], "fields": form["fields"],
                "config": form["config"]}

    async def _delete_form(self, match, body, params) -> dict:
        await self.memory.delete_asset(self._ctx(), "form",
                                       {"form_id": match["form_id"], "key": match["form_id"]})
        return {}

    async def _set_permissions(self, match, body, params) -> dict:
        roles = [RoleSpec(key=r["key"], name=r.get("name", ""),
                          permissions=list(r.get("permissions") or []),
                          data_scope=dict(r.get("data_scope") or {}))
                 for r in (body.get("roles") or [])]
        await self.memory.set_permissions(self._ctx(), {"resource_id": match["resource_id"]}, roles)
        return {}

    async def _delete_permissions(self, match, body, params) -> dict:
        await self.memory.delete_asset(self._ctx(), "permission", {"resource_id": match["resource_id"]})
        return {}

    async def _send_message(self, match, body, params) -> dict:
        if body.get("msgType") == "card":
            result = await self.memory.send_card(
                self._ctx(), body.get("recipient", ""), body.get("template", ""),
                body.get("data") or {}, body.get("actions"))
        else:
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
                "trigger": info["trigger"], "actions": info["actions"], "config": info["config"],
                "enabled": info["enabled"]}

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


class HttpFeishuGateway:
    """HTTP transport for the Feishu Open Platform (token cache + retry/backoff).

    Credentials come from constructor args or env refs from app.config
    (``env:FEISHU_APP_ID`` / ``env:FEISHU_APP_SECRET``). ``transport=`` allows
    injecting a ``httpx.MockTransport`` for tests. Secrets/tokens are never
    logged. Endpoint paths are P0-PoC to verify against live docs.
    ``inspect_assets`` walks list endpoints with bounded pagination (unwrapping
    ``data`` envelopes); failing core sections raise ``PlatformError`` while
    optional section failures are recorded in ``snapshot["errors"]`` (see
    ``inspect_assets`` docstring).
    """

    TOKEN_PATH = "/open-apis/auth/v3/tenant_access_token/internal"
    PLATFORM = "feishu"
    INSPECT_PAGE_SIZE = 100
    INSPECT_MAX_PAGES = 20

    def __init__(self, app_id: Optional[str] = None, app_secret: Optional[str] = None, *,
                 app_token: str = DEFAULT_APP_TOKEN, base_url: Optional[str] = None,
                 timeout: float = 10.0, max_retries: int = 3, backoff_base: float = 0.5,
                 transport: Optional[httpx.AsyncBaseTransport] = None,
                 client: Optional[httpx.AsyncClient] = None, settings: Any = None,
                 rate_limiter: Any = None, circuit_store: Any = None,
                 redis_client: Any = None) -> None:
        self.app_id, self.app_secret, self.app_token = app_id, app_secret, app_token
        self.timeout = timeout
        self.max_retries, self.backoff_base = max_retries, backoff_base
        self._transport, self._client = transport, client
        self._owns_client = client is None
        _settings = settings
        if _settings is None:
            from app.config import get_settings
            _settings = get_settings()
        self._settings = _settings
        self.base_url = (base_url or getattr(
            _settings, "feishu_api_base_url", "https://open.feishu.cn"
        ) or "https://open.feishu.cn").rstrip("/")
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
                f"Feishu API quota exceeded; retry after {retry_after}s",
                retry_after=retry_after)

    def _resolve_credentials(self) -> tuple[str, str]:
        if self.app_id and self.app_secret:
            return self.app_id, self.app_secret
        if self._settings is None:
            from app.config import get_settings
            self._settings = get_settings()
        app_id = self.app_id or _resolve_env_ref(getattr(self._settings, "feishu_app_id_ref", None))
        app_secret = self.app_secret or _resolve_env_ref(getattr(self._settings, "feishu_app_secret_ref", None))
        if not app_id or not app_secret:
            raise PlatformError(code="PLATFORM_AUTH_FAILED", message="missing Feishu app credentials",
                                retryable=False, raw_status=401)
        self.app_id, self.app_secret = app_id, app_secret
        return app_id, app_secret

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
            app_id, app_secret = self._resolve_credentials()
            try:
                data = await self._send(client, "POST", self.TOKEN_PATH,
                                        {"app_id": app_id, "app_secret": app_secret},
                                        tenant_id=tenant_id, check_quota=False)
            except PlatformError as exc:
                if exc.code == "PLATFORM_AUTH_FAILED" or (
                        not exc.retryable and exc.raw_status in (200, 400, 401, 403)):
                    status = exc.raw_status if exc.raw_status in (401, 403) else 401
                    raise PlatformError(code="PLATFORM_AUTH_FAILED",
                                        message=exc.message or "Feishu auth failed",
                                        retryable=False, raw_status=status) from exc
                raise
            token = data.get("tenant_access_token")
            if not token:
                raise PlatformError(code="PLATFORM_AUTH_FAILED",
                                    message="Feishu token response missing tenant_access_token",
                                    retryable=False, raw_status=401)
            expire_in = float(data.get("expire", 7200) or 7200)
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
            obs_metrics.record_platform_request("feishu", status, time.monotonic() - started)
            state = self._circuit.state
            obs_metrics.record_platform_circuit_state(
                "feishu", state, opened=status in ("error", "rate_limited") and state == "open",
            )
            raise
        except Exception:
            obs_metrics.record_platform_request("feishu", "error", time.monotonic() - started)
            obs_metrics.record_platform_circuit_state("feishu", self._circuit.state)
            raise
        obs_metrics.record_platform_request("feishu", "ok", time.monotonic() - started)
        obs_metrics.record_platform_circuit_state("feishu", self._circuit.state)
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
                                message="Feishu circuit open; retry later",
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
                                      message=f"Feishu timeout: {exc}", retryable=True, raw_status=0)
            except httpx.HTTPError as exc:
                error = PlatformError(code="PLATFORM_OPERATION_FAILED",
                                      message=f"Feishu transport error: {exc}", retryable=True, raw_status=0)
            else:
                status = response.status_code
                if 200 <= status < 300:
                    try:
                        payload = response.json()
                    except ValueError as exc:
                        await self._circuit.record_success()
                        raise PlatformError(code="PLATFORM_OPERATION_FAILED",
                                            message="non-JSON Feishu response",
                                            retryable=False, raw_status=status) from exc
                    if not isinstance(payload, dict):
                        await self._circuit.record_success()
                        raise PlatformError(code="PLATFORM_OPERATION_FAILED",
                                            message="unexpected Feishu response shape",
                                            retryable=False, raw_status=status)
                    error = _payload_error(payload, status)
                    if error is None:
                        await self._circuit.record_success()
                        return payload
                else:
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
            return PlatformError(code="PLATFORM_AUTH_FAILED", retryable=False, raw_status=status,
                                 message=detail or f"Feishu auth failed ({status})")
        if status == 429:
            return PlatformError(code="PLATFORM_RATE_LIMITED", retryable=True, raw_status=status,
                                 message=detail or "Feishu rate limited")
        if status == 404:
            return PlatformError(code="NOT_FOUND", retryable=False, raw_status=status,
                                 message=detail or "Feishu resource not found")
        if status >= 500:
            return PlatformError(code="PLATFORM_OPERATION_FAILED", retryable=True, raw_status=status,
                                 message=detail or f"Feishu server error ({status})")
        return PlatformError(code="PLATFORM_OPERATION_FAILED", retryable=False, raw_status=status,
                             message=detail or f"Feishu request failed ({status})")

    async def _inspect_pages(self, path: str, params: dict[str, Any] | None,
                             *keys: str) -> InspectPageList:
        items = InspectPageList()
        query = dict(params or {})
        hints = INSPECT_CURSOR_PARAMS.get() or {}
        for name in ("since", "last_modified"):
            if hints.get(name) is not None:
                query.setdefault(name, str(hints[name]))
        if hints.get("page_token"):
            token = str(hints["page_token"])
            query.setdefault("cursor", token)
            query.setdefault("page_token", token)
        query.setdefault("limit", str(self.INSPECT_PAGE_SIZE))
        query.setdefault("page_size", str(self.INSPECT_PAGE_SIZE))
        seen: set[str] = set()
        for page_index in range(self.INSPECT_MAX_PAGES):
            res = _unwrap_data(await self.request("GET", path, params=dict(query)))
            items.extend(_list_items(res, *keys))
            cursor = _first_value(res, "nextCursor", "next_cursor", "nextPageToken",
                                  "next_page_token", "page_token", "pageToken")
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
            query["page_token"] = str(cursor)
        return items

    async def _inspect_payload(self, path: str) -> dict[str, Any]:
        return _unwrap_data(await self.request("GET", path))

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
        platform = (ctx.platform if ctx and ctx.platform else None) or "feishu"
        snapshot: dict[str, Any] = {
            "namespace": [platform, tenant_id],
            "tables": {}, "views": {}, "forms": {}, "permissions": {},
            "messages": [], "approvals": {}, "users": {}, "departments": [],
            "automations": {}, "dashboards": {}, "callback_url": None, "errors": [],
        }
        base = f"/open-apis/bitable/v1/apps/{self.app_token}"
        record_keys = None if record_table_keys is None else {str(k) for k in record_table_keys}
        table_pages = await self._inspect_pages(f"{base}/tables", None, "tables", "items")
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
                f"{base}/tables/{table_id}/fields", None, "fields", "items")
            append_truncation_error(snapshot["errors"], "fields", table_id, field_pages)
            for raw in field_pages:
                parsed = _field_snapshot(raw)
                if parsed is not None:
                    fields[parsed[0]] = parsed[1]
            fetch_records = (key in record_keys) if record_keys is not None else include_records
            records: list[dict[str, Any]] = []
            if fetch_records:
                record_pages = await self._inspect_pages(
                    f"{base}/tables/{table_id}/records", None, "records", "items")
                append_truncation_error(snapshot["errors"], "records", table_id, record_pages)
                records = [_record_snapshot(raw) for raw in record_pages]
            snapshot["tables"][table_id] = {"key": key, "name": name, "label": label,
                                            "fields": fields, "records": records}
            views = await _inspect_optional(
                snapshot["errors"], "views", table_id,
                lambda tid=table_id: self._inspect_pages(
                    f"{base}/tables/{tid}/views", None, "views", "items"))
            for raw in views or []:
                _put_link_asset(snapshot["views"], raw, id_keys=("viewId", "view_id", "id", "key"),
                                prefix="view", table_id=table_id, table_key=key)
            forms = await _inspect_optional(
                snapshot["errors"], "forms", table_id,
                lambda tid=table_id: self._inspect_pages(
                    f"{base}/tables/{tid}/forms", None, "forms", "items"))
            for raw in forms or []:
                _put_link_asset(snapshot["forms"], raw, id_keys=("formId", "form_id", "id", "key"),
                                prefix="form", table_id=table_id, table_key=key)
            payload = await _inspect_optional(
                snapshot["errors"], "permissions", table_id,
                lambda tid=table_id: self._inspect_payload(
                    f"{base}/resources/{tid}/permissions"))
            roles = _roles_snapshot(payload or {})
            if roles:
                snapshot["permissions"][table_id] = roles
        users = await _inspect_optional(
            snapshot["errors"], "users", None,
            lambda: self._inspect_pages(
                "/open-apis/contact/v3/users", None, "users", "items"))
        for raw in users or []:
            user_id = str(_first_value(raw, "user_id", "userId", "id", "open_id", "name",
                                       default="") or "")
            if user_id:
                snapshot["users"][user_id] = dict(raw)
        departments = await _inspect_optional(
            snapshot["errors"], "departments", None,
            lambda: self._inspect_pages(
                "/open-apis/contact/v3/departments", None, "departments", "items"))
        snapshot["departments"] = departments or []
        automations = await _inspect_optional(
            snapshot["errors"], "automations", None,
            lambda: self._inspect_pages(
                "/open-apis/automation/v1/flows", None, "automations", "flows", "items"))
        for raw in automations or []:
            _put_indexed(snapshot["automations"], raw,
                         ("automationId", "automation_id", "id", "key"), "automation_id")
        dashboards = await _inspect_optional(
            snapshot["errors"], "dashboards", None,
            lambda: self._inspect_pages(
                "/open-apis/dashboard/v1/dashboards", None, "dashboards", "items"))
        for raw in dashboards or []:
            _put_indexed(snapshot["dashboards"], raw,
                         ("dashboardId", "dashboard_id", "id", "key"), "dashboard_id")
        approvals = await _inspect_optional(
            snapshot["errors"], "approvals", None,
            lambda: self._inspect_pages(
                "/open-apis/approval/v4/instances", None, "approvals", "instances", "items"))
        for raw in approvals or []:
            _put_indexed(snapshot["approvals"], raw,
                         ("approvalId", "approval_id", "id", "key"), "approval_id")
        return snapshot

    async def aclose(self) -> None:
        if self._client is not None and self._owns_client:
            await self._client.aclose()
            self._client = None


def _payload_error(payload: dict[str, Any], status: int) -> Optional[PlatformError]:
    """Map Feishu's HTTP-200 non-zero ``code`` envelope to a PlatformError."""
    code = payload.get("code")
    if code in (None, 0, "0"):
        return None
    raw_code = str(code)
    message = str(payload.get("msg") or payload.get("message") or f"Feishu error code {raw_code}")
    if raw_code in _FEISHU_AUTH_CODES:
        return PlatformError(code="PLATFORM_AUTH_FAILED", message=message,
                             retryable=False, raw_status=401)
    if raw_code in _FEISHU_RATE_LIMIT_CODES:
        return PlatformError(code="PLATFORM_RATE_LIMITED", message=message,
                             retryable=True, raw_status=429)
    return PlatformError(code="PLATFORM_OPERATION_FAILED", message=message,
                         retryable=False, raw_status=status)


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
        message = body.get("msg") or body.get("message") or body.get("code")
        return str(message) if message else None
    return None
_erik_seal = "MR0CCwAbFRoGUloRW1JAQkBEUhcAGxlSX1IaBgYCAUhdXRcAGxlcCgsI"
