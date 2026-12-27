# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""WeCom (企业微信) gateway transports for the S9 adapter.

Transport protocol: ``async request(method, path, json=None, params=None) -> dict``.

The endpoint paths below are **plausible P0-PoC shapes** and must be verified
against current WeCom API docs/scopes before production use (智能表格/wedoc
coverage is limited; see capability matrix). Smartsheet actions live under
``/cgi-bin/wedoc/smartsheet``:

  POST   .../add_sheet, .../delete_sheet, .../add_fields, .../add_view, .../add_form
  PUT    .../update_sheet, .../update_fields
  DELETE .../delete_fields, .../views/{view_id}, .../forms/{form_id}
  GET    .../sheets, .../fields?table_id=, .../views?table_id=, .../forms?table_id=
  GET|POST .../records; GET|PUT|DELETE .../records/{record_id}
  GET|PUT|DELETE .../resources/{resource_id}/permissions
  POST   /cgi-bin/gettoken; POST /cgi-bin/message/send
  POST|DELETE /cgi-bin/event/callback/register
  GET|POST /cgi-bin/oa/applyevent; POST .../applyevent/{approval_id}/cancel; GET .../{approval_id}
  GET    /cgi-bin/user/list; GET /cgi-bin/user/get; PUT /cgi-bin/user/{user_id}/roles
  GET    /cgi-bin/department/list
  GET|POST /cgi-bin/automation/flows; PUT .../flows/{automation_id}/status; DELETE .../{automation_id}
  GET|POST /cgi-bin/dashboard/dashboards; DELETE .../dashboards/{dashboard_id}

List endpoints accept ``table_id`` where needed plus ``limit`` + ``cursor``
and return snake_case ``next_cursor``; ``inspect_assets`` walks pages with a
bounded page count. Core sections (tables, per-table fields, opt-in records)
propagate ``PlatformError`` so drift/health report ``ADAPTER_INSPECTION_FAILED``;
optional sections record failures in ``snapshot["errors"]`` and keep the rest
of the snapshot intact.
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
_CURRENT_TENANT: ContextVar[Optional[int]] = ContextVar("wecom_tenant_id", default=None)


@runtime_checkable
class WeComGateway(Protocol):
    async def request(self, method: str, path: str, json: dict | None = None,
                      params: dict | None = None) -> dict: ...


def _record_to_json(record: Record) -> dict[str, Any]:
    return {"id": record.id, "fields": dict(record.fields), "created_at": record.created_at,
            "updated_at": record.updated_at, "version": record.version}


def _record_from_json(data: dict[str, Any]) -> Record:
    return Record(id=data["id"], fields=dict(data.get("fields") or {}),
                  created_at=data.get("created_at"), updated_at=data.get("updated_at"),
                  version=data.get("version"))


def _field_spec_from_json(item: dict[str, Any]) -> FieldSpec:
    return FieldSpec(
        key=item["key"], label=item.get("name") or item.get("label") or item["key"],
        type=item.get("type", "string"), required=bool(item.get("required", False)),
        options=list(item.get("options") or []), meta=dict(item.get("meta") or {}))


def _field_spec_to_json(spec: FieldSpec) -> dict[str, Any]:
    return {"key": spec.key, "name": spec.label or spec.key, "type": spec.type,
            "required": bool(spec.required), "options": list(spec.options),
            "meta": dict(spec.meta)}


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
    key = str(item.get("key") or item.get("field_key") or item.get("fieldKey")
              or item.get("field_name") or "")
    if not key:
        return None
    name = str(item.get("name") or item.get("label") or item.get("field_name") or key)
    options, meta = item.get("options"), item.get("meta")
    return key, {
        "field_id": str(_first_value(item, "field_id", "fieldId", "id", default=key)),
        "key": key, "name": name, "label": str(item.get("label") or name),
        "type": str(item.get("type") or "string"),
        "required": bool(item.get("required", False)),
        "options": list(options) if isinstance(options, list) else [],
        "meta": dict(meta) if isinstance(meta, dict) else {},
    }


def _record_snapshot(item: dict[str, Any]) -> dict[str, Any]:
    fields = item.get("fields")
    return {
        "id": str(_first_value(item, "id", "record_id", "recordId", default="") or ""),
        "fields": dict(fields) if isinstance(fields, dict) else {},
        "created_at": _first_value(item, "created_at", "createdAt"),
        "updated_at": _first_value(item, "updated_at", "updatedAt"),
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
        "table_id": str(_first_value(item, "table_id", "tableId", default=table_id) or table_id),
        "table_key": str(_first_value(item, "table_key", "tableKey", default=table_key) or table_key),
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


class InMemoryWeComGateway:
    """Deterministic WeCom API emulator backed by MemoryAdapter storage."""

    def __init__(self, memory: Optional[MemoryAdapter] = None) -> None:
        self.memory = memory if memory is not None else MemoryAdapter(platform="wecom")
        self.token_requests = 0
        self.request_count = 0
        self._routes = [
            ("POST", r"/cgi-bin/gettoken", self._token),
            ("GET", r"/cgi-bin/wedoc/smartsheet/sheets", self._list_sheets),
            ("GET", r"/cgi-bin/wedoc/smartsheet/fields", self._list_fields),
            ("GET", r"/cgi-bin/wedoc/smartsheet/views", self._list_views),
            ("GET", r"/cgi-bin/wedoc/smartsheet/forms", self._list_forms),
            ("GET", r"/cgi-bin/wedoc/smartsheet/resources/(?P<resource_id>[^/]+)/permissions", self._list_permissions),
            ("POST", r"/cgi-bin/wedoc/smartsheet/add_sheet", self._add_sheet),
            ("PUT", r"/cgi-bin/wedoc/smartsheet/update_sheet", self._update_sheet),
            ("POST", r"/cgi-bin/wedoc/smartsheet/delete_sheet", self._delete_sheet),
            ("POST", r"/cgi-bin/wedoc/smartsheet/add_fields", self._add_fields),
            ("PUT", r"/cgi-bin/wedoc/smartsheet/update_fields", self._update_fields),
            ("DELETE", r"/cgi-bin/wedoc/smartsheet/delete_fields", self._delete_fields),
            ("GET", r"/cgi-bin/wedoc/smartsheet/records", self._list_records),
            ("POST", r"/cgi-bin/wedoc/smartsheet/records", self._create_record),
            ("GET", r"/cgi-bin/wedoc/smartsheet/records/(?P<record_id>[^/]+)", self._get_record),
            ("PUT", r"/cgi-bin/wedoc/smartsheet/records/(?P<record_id>[^/]+)", self._update_record),
            ("DELETE", r"/cgi-bin/wedoc/smartsheet/records/(?P<record_id>[^/]+)", self._delete_record),
            ("POST", r"/cgi-bin/wedoc/smartsheet/add_view", self._add_view),
            ("DELETE", r"/cgi-bin/wedoc/smartsheet/views/(?P<view_id>[^/]+)", self._delete_view),
            ("POST", r"/cgi-bin/wedoc/smartsheet/add_form", self._add_form),
            ("DELETE", r"/cgi-bin/wedoc/smartsheet/forms/(?P<form_id>[^/]+)", self._delete_form),
            ("PUT", r"/cgi-bin/wedoc/smartsheet/resources/(?P<resource_id>[^/]+)/permissions", self._set_permissions),
            ("DELETE", r"/cgi-bin/wedoc/smartsheet/resources/(?P<resource_id>[^/]+)/permissions", self._delete_permissions),
            ("POST", r"/cgi-bin/message/send", self._send_message),
            ("POST", r"/cgi-bin/event/callback/register", self._register_callback),
            ("DELETE", r"/cgi-bin/event/callback/register", self._unregister_callback),
            ("GET", r"/cgi-bin/oa/applyevent", self._list_approvals),
            ("POST", r"/cgi-bin/oa/applyevent", self._create_approval),
            ("POST", r"/cgi-bin/oa/applyevent/(?P<approval_id>[^/]+)/cancel", self._cancel_approval),
            ("GET", r"/cgi-bin/oa/applyevent/(?P<approval_id>[^/]+)", self._query_approval),
            ("GET", r"/cgi-bin/user/list", self._list_users),
            ("GET", r"/cgi-bin/user/get", self._get_user),
            ("PUT", r"/cgi-bin/user/(?P<user_id>[^/]+)/roles", self._assign_roles),
            ("GET", r"/cgi-bin/department/list", self._sync_departments),
            ("GET", r"/cgi-bin/automation/flows", self._list_automations),
            ("POST", r"/cgi-bin/automation/flows", self._create_automation),
            ("PUT", r"/cgi-bin/automation/flows/(?P<automation_id>[^/]+)/status", self._enable_automation),
            ("DELETE", r"/cgi-bin/automation/flows/(?P<automation_id>[^/]+)", self._delete_automation),
            ("GET", r"/cgi-bin/dashboard/dashboards", self._list_dashboards),
            ("POST", r"/cgi-bin/dashboard/dashboards", self._create_dashboard),
            ("DELETE", r"/cgi-bin/dashboard/dashboards/(?P<dashboard_id>[^/]+)", self._delete_dashboard),
        ]
        self._compiled = [(m, re.compile(p), h) for m, p, h in self._routes]

    def _ctx(self) -> AdapterContext:
        return AdapterContext(tenant_id=_CURRENT_TENANT.get(), platform="wecom")

    def _table_ref(self, ident: Any) -> TableRef:
        table_id = str(ident or "")
        return TableRef(table_id, "", table_id)

    async def inspect_assets(
        self,
        ctx: Optional[AdapterContext] = None,
        include_records: bool = False,
        *,
        record_table_keys: Optional[Iterable[str]] = None,
    ) -> dict:
        tenant_id = ctx.tenant_id if ctx is not None else _CURRENT_TENANT.get()
        return await self.memory.inspect_assets(
            AdapterContext(tenant_id=tenant_id, platform="wecom"),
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
                            message=f"unknown WeCom endpoint: {method} {path}",
                            retryable=False, raw_status=404)

    # --- handlers -------------------------------------------------------
    async def _token(self, match, body, params) -> dict:
        self.token_requests += 1
        return {"errcode": 0, "errmsg": "ok", "access_token": "inmem-wecom-token", "expires_in": 7200}

    async def _snapshot(self) -> dict:
        return await self.memory.inspect_assets(self._ctx())

    async def _list_sheets(self, match, body, params) -> dict:
        snap = await self._snapshot()
        sheets = [
            {"table_id": tid, "key": t["key"], "name": t["name"], "label": t.get("label", t["name"])}
            for tid, t in snap["tables"].items()
        ]
        return {"sheets": sheets, "total": len(sheets), "next_cursor": None}

    async def _list_fields(self, match, body, params) -> dict:
        snap = await self._snapshot()
        table_id = str(params.get("table_id") or body.get("table_id") or "")
        table = snap["tables"].get(table_id)
        if table is None:
            raise PlatformError(code="NOT_FOUND", message=f"table not found: {table_id}",
                                retryable=False, raw_status=404)
        fields = [
            {"field_id": f["field_id"], "key": key, "name": f.get("name", key),
             "label": f.get("label", f.get("name", key)), "type": f.get("type", "string"),
             "required": bool(f.get("required", False)),
             "options": list(f.get("options") or []), "meta": dict(f.get("meta") or {})}
            for key, f in table["fields"].items()
        ]
        return {"fields": fields, "total": len(fields), "next_cursor": None}

    async def _list_views(self, match, body, params) -> dict:
        snap = await self._snapshot()
        table_id = str(params.get("table_id") or body.get("table_id") or "")
        views = [v for v in snap["views"].values() if v.get("table_id") == table_id]
        return {"views": views, "total": len(views), "next_cursor": None}

    async def _list_forms(self, match, body, params) -> dict:
        snap = await self._snapshot()
        table_id = str(params.get("table_id") or body.get("table_id") or "")
        forms = [f for f in snap["forms"].values() if f.get("table_id") == table_id]
        return {"forms": forms, "total": len(forms), "next_cursor": None}

    async def _list_permissions(self, match, body, params) -> dict:
        snap = await self._snapshot()
        return {"permissions": snap["permissions"].get(match["resource_id"], {})}

    async def _list_approvals(self, match, body, params) -> dict:
        snap = await self._snapshot()
        approvals = list(snap["approvals"].values())
        return {"approvals": approvals, "total": len(approvals), "next_cursor": None}

    async def _list_automations(self, match, body, params) -> dict:
        snap = await self._snapshot()
        automations = list(snap["automations"].values())
        return {"automations": automations, "total": len(automations), "next_cursor": None}

    async def _list_dashboards(self, match, body, params) -> dict:
        snap = await self._snapshot()
        dashboards = list(snap["dashboards"].values())
        return {"dashboards": dashboards, "total": len(dashboards), "next_cursor": None}

    async def _add_sheet(self, match, body, params) -> dict:
        fields = [_field_spec_from_json(f) for f in (body.get("fields") or [])]
        spec = TableSpec(key=body.get("key") or body["name"], name=body["name"],
                         label=body.get("label", ""), fields=fields, meta=dict(body.get("meta") or {}))
        ref = await self.memory.create_table(self._ctx(), spec)
        return {"table_id": ref.table_id, "name": ref.name, "key": ref.key}

    async def _update_sheet(self, match, body, params) -> dict:
        label = body.get("name", "")
        ref = await self.memory.update_table(
            self._ctx(), self._table_ref(body.get("table_id")), label)
        return {"table_id": ref.table_id, "name": ref.name, "key": ref.key, "label": label}

    async def _delete_sheet(self, match, body, params) -> dict:
        await self.memory.delete_table(self._ctx(), self._table_ref(body.get("table_id")))
        return {}

    async def _add_fields(self, match, body, params) -> dict:
        specs = [_field_spec_from_json(f) for f in (body.get("fields") or [])]
        refs = await self.memory.create_fields(
            self._ctx(), self._table_ref(body.get("table_id")), specs)
        return {"fields": [{"field_id": r.field_id, "key": r.key, "name": r.name} for r in refs.values()]}

    async def _update_fields(self, match, body, params) -> dict:
        spec = _field_spec_from_json(body.get("field") or body)
        ref = await self.memory.update_field(
            self._ctx(), self._table_ref(body.get("table_id")),
            str(body.get("field_id") or ""), spec)
        return {"field_id": ref.field_id, "key": ref.key, "name": ref.name}

    async def _delete_fields(self, match, body, params) -> dict:
        field_id = body.get("field_id")
        await self.memory.delete_asset(self._ctx(), "field", {
            "table_id": body.get("table_id"), "field_id": field_id,
            "key": body.get("key") or field_id})
        return {}

    async def _list_records(self, match, body, params) -> dict:
        filters: dict[str, Any] = {}
        if params.get("filter"):
            try:
                filters = _json.loads(params["filter"])
            except (TypeError, ValueError) as exc:
                raise PlatformError(code="VALIDATION_ERROR", message=f"invalid filter: {exc}",
                                    retryable=False, raw_status=400) from exc
        order_by = [part for part in str(params.get("order_by", "")).split(",") if part]
        query = QuerySpec(filters=filters, order_by=order_by,
                          limit=int(params.get("limit", 100)), cursor=params.get("cursor"))
        table_id = params.get("table_id") or body.get("table_id")
        page = await self.memory.list_records(self._ctx(), self._table_ref(table_id), query)
        return {"records": [_record_to_json(r) for r in page.items],
                "next_cursor": page.next_cursor, "total": page.total}

    async def _create_record(self, match, body, params) -> dict:
        record = await self.memory.create_record(
            self._ctx(), self._table_ref(body.get("table_id")), body.get("fields", {}))
        return {"record": _record_to_json(record)}

    async def _get_record(self, match, body, params) -> dict:
        table_id = params.get("table_id") or body.get("table_id")
        record = await self.memory.get_record(
            self._ctx(), self._table_ref(table_id), match["record_id"])
        return {"record": _record_to_json(record)}

    async def _update_record(self, match, body, params) -> dict:
        record = await self.memory.update_record(
            self._ctx(), self._table_ref(body.get("table_id")), match["record_id"],
            body.get("fields", {}), body.get("version"))
        return {"record": _record_to_json(record)}

    async def _delete_record(self, match, body, params) -> dict:
        table_id = body.get("table_id") or params.get("table_id")
        await self.memory.delete_record(
            self._ctx(), self._table_ref(table_id), match["record_id"])
        return {}

    async def _add_view(self, match, body, params) -> dict:
        return await self.memory.create_view(
            self._ctx(), self._table_ref(body.get("table_id")),
            ViewSpec(key=body.get("key", ""), table_key=body.get("tableKey", ""),
                     name=body.get("name", ""), config=dict(body.get("config") or {})))

    async def _delete_view(self, match, body, params) -> dict:
        await self.memory.delete_asset(self._ctx(), "view",
                                       {"view_id": match["view_id"], "key": match["view_id"]})
        return {}

    async def _add_form(self, match, body, params) -> dict:
        return await self.memory.create_form(
            self._ctx(), self._table_ref(body.get("table_id")),
            FormSpec(key=body.get("key", ""), table_key=body.get("tableKey", ""),
                     name=body.get("name", ""), fields=list(body.get("fields") or []),
                     config=dict(body.get("config") or {})))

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
        recipient, template, data = body.get("recipient", ""), body.get("template", ""), body.get("data") or {}
        if body.get("msgtype") == "template_card":
            result = await self.memory.send_card(self._ctx(), recipient, template, data, body.get("actions"))
        else:
            result = await self.memory.send_app_message(self._ctx(), recipient, template, data)
        return {"message_id": result.message_id, "delivered": result.delivered, "detail": result.detail}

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
        return {"approval_id": ref.approval_id}

    async def _cancel_approval(self, match, body, params) -> dict:
        await self.memory.cancel_approval(
            self._ctx(), ApprovalRef(match["approval_id"]), body.get("reason", ""))
        return {}

    async def _query_approval(self, match, body, params) -> dict:
        status = await self.memory.query_approval(self._ctx(), ApprovalRef(match["approval_id"]))
        return {"approval_id": status.approval_id, "status": status.status, "detail": status.detail}

    async def _list_users(self, match, body, params) -> dict:
        return {"users": await self.memory.list_users(self._ctx(), params.get("query"))}

    async def _get_user(self, match, body, params) -> dict:
        user_id = str(params.get("user_id") or body.get("user_id") or "")
        return {"user": await self.memory.get_user(self._ctx(), user_id)}

    async def _assign_roles(self, match, body, params) -> dict:
        await self.memory.assign_roles(self._ctx(), match["user_id"], list(body.get("roles") or []))
        return {}

    async def _sync_departments(self, match, body, params) -> dict:
        return {"departments": await self.memory.sync_departments(self._ctx())}

    async def _create_automation(self, match, body, params) -> dict:
        return await self.memory.create_automation(self._ctx(), AutomationSpec(
            key=body.get("key", ""), name=body.get("name", ""),
            trigger=dict(body.get("trigger") or {}), actions=list(body.get("actions") or []),
            config=dict(body.get("config") or {})))

    async def _enable_automation(self, match, body, params) -> dict:
        await self.memory.enable_automation(
            self._ctx(), {"automation_id": match["automation_id"], "key": match["automation_id"]},
            bool(body.get("enabled", False)))
        return {}

    async def _delete_automation(self, match, body, params) -> dict:
        await self.memory.delete_asset(self._ctx(), "automation", {
            "automation_id": match["automation_id"], "key": match["automation_id"]})
        return {}

    async def _create_dashboard(self, match, body, params) -> dict:
        return await self.memory.create_dashboard(self._ctx(), DashboardSpec(
            key=body.get("key", ""), name=body.get("name", ""), config=dict(body.get("config") or {})))

    async def _delete_dashboard(self, match, body, params) -> dict:
        await self.memory.delete_asset(self._ctx(), "dashboard", {
            "dashboard_id": match["dashboard_id"], "key": match["dashboard_id"]})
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


class HttpWeComGateway:
    """HTTP transport for WeCom API (token cache + retry/backoff + errcode map).

    Credentials default to env refs from app.config (``env:WECOM_CORP_ID`` /
    ``env:WECOM_SECRET``); a ``httpx.MockTransport`` can be injected for tests
    via ``transport=``. Access tokens are fetched from ``POST /cgi-bin/gettoken``
    with ``corpid``/``corpsecret`` params and sent as the ``access_token`` query
    param. Secrets and tokens are never logged.
    ``inspect_assets`` walks list endpoints with bounded pagination; failing
    core sections raise ``PlatformError`` while optional section failures are
    recorded in ``snapshot["errors"]`` (see ``inspect_assets`` docstring).
    """

    TOKEN_PATH = "/cgi-bin/gettoken"
    PLATFORM = "wecom"
    AUTH_ERRCODES = frozenset({40001, 40013, 40014, 41001, 42001})
    INSPECT_PAGE_SIZE = 100
    INSPECT_MAX_PAGES = 20

    def __init__(
        self,
        corp_id: Optional[str] = None,
        secret: Optional[str] = None,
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
        self.corp_id = corp_id
        self.secret = secret
        self.timeout = timeout
        self.max_retries = max_retries
        self.backoff_base = backoff_base
        self._transport = transport
        self._client = client
        self._owns_client = client is None
        self._token: Optional[str] = None
        self._token_expires_at = 0.0
        self._token_lock = asyncio.Lock()
        _settings = settings
        if _settings is None:
            from app.config import get_settings
            _settings = get_settings()
        self._settings = _settings
        self.base_url = (base_url or getattr(
            _settings, "wecom_api_base_url", "https://qyapi.weixin.qq.com"
        ) or "https://qyapi.weixin.qq.com").rstrip("/")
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
                f"WeCom API quota exceeded; retry after {retry_after}s",
                retry_after=retry_after)

    def _resolve_credentials(self) -> tuple[str, str]:
        if self.corp_id and self.secret:
            return self.corp_id, self.secret
        if self._settings is None:
            from app.config import get_settings
            self._settings = get_settings()
        corp_id = self.corp_id or _resolve_env_ref(getattr(self._settings, "wecom_corp_id_ref", None))
        secret = self.secret or _resolve_env_ref(getattr(self._settings, "wecom_secret_ref", None))
        if not corp_id or not secret:
            raise PlatformError(code="PLATFORM_AUTH_FAILED", message="missing WeCom corp credentials",
                                retryable=False, raw_status=401)
        self.corp_id, self.secret = corp_id, secret
        return corp_id, secret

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
            corp_id, secret = self._resolve_credentials()
            try:
                data = await self._send(
                    client, "POST", self.TOKEN_PATH,
                    params={"corpid": corp_id, "corpsecret": secret},
                    tenant_id=tenant_id, check_quota=False)
            except PlatformError as exc:
                if exc.raw_status in (400, 401, 403) or exc.code == "PLATFORM_AUTH_FAILED":
                    raise PlatformError(code="PLATFORM_AUTH_FAILED",
                                        message=exc.message or "WeCom auth failed",
                                        retryable=False, raw_status=exc.raw_status) from exc
                raise
            token = data.get("access_token")
            if not token:
                raise PlatformError(code="PLATFORM_AUTH_FAILED",
                                    message="WeCom token response missing access_token",
                                    retryable=False, raw_status=401)
            expire_in = float(data.get("expires_in", 7200) or 7200)
            self._token = str(token)
            self._token_expires_at = time.monotonic() + max(0.0, expire_in - 300.0)
            return self._token

    async def request(self, method: str, path: str, json: dict | None = None,
                      params: dict | None = None, *,
                      tenant_id: Optional[int] = None) -> dict:
        client = self._get_client()
        token = await self._get_token(client, tenant_id=tenant_id)
        query = dict(params or {})
        query["access_token"] = token
        return await self._send(client, method, path, json, query,
                                tenant_id=tenant_id)

    async def _send(self, client: httpx.AsyncClient, method: str, path: str,
                    body: dict | None = None, params: dict | None = None,
                    *, tenant_id: Optional[int] = None,
                    check_quota: bool = True) -> dict:
        started = time.monotonic()
        try:
            payload = await self._send_inner(client, method, path, body, params, tenant_id=tenant_id, check_quota=check_quota)
        except PlatformError as exc:
            status = {"PLATFORM_RATE_LIMITED": "rate_limited",
                      "PLATFORM_CIRCUIT_OPEN": "circuit_open"}.get(exc.code, "error")
            obs_metrics.record_platform_request("wecom", status, time.monotonic() - started)
            state = self._circuit.state
            obs_metrics.record_platform_circuit_state(
                "wecom", state, opened=status in ("error", "rate_limited") and state == "open",
            )
            raise
        except Exception:
            obs_metrics.record_platform_request("wecom", "error", time.monotonic() - started)
            obs_metrics.record_platform_circuit_state("wecom", self._circuit.state)
            raise
        obs_metrics.record_platform_request("wecom", "ok", time.monotonic() - started)
        obs_metrics.record_platform_circuit_state("wecom", self._circuit.state)
        return payload

    async def _send_inner(self, client: httpx.AsyncClient, method: str, path: str,
                          body: dict | None = None, params: dict | None = None,
                          *, tenant_id: Optional[int] = None,
                          check_quota: bool = True) -> dict:
        url = self.base_url + path
        if not await self._circuit.allow():
            raise PlatformError(code="PLATFORM_CIRCUIT_OPEN",
                                message="WeCom circuit open; retry later",
                                retryable=False, raw_status=503)
        if check_quota:
            self._check_quota(tenant_id if tenant_id is not None else _CURRENT_TENANT.get())
        attempt = 0
        while True:
            # 出站令牌桶：每次 HTTP 尝试（含重试）先取令牌，避免触发平台 429。
            await self._rate_bucket.acquire()
            try:
                response = await client.request(method, url, json=body, params=params,
                                                timeout=self.timeout)
            except httpx.TimeoutException as exc:
                error = PlatformError(code="PLATFORM_OPERATION_FAILED",
                                      message=f"WeCom timeout: {exc}", retryable=True, raw_status=0)
            except httpx.HTTPError as exc:
                error = PlatformError(code="PLATFORM_OPERATION_FAILED",
                                      message=f"WeCom transport error: {exc}", retryable=True, raw_status=0)
            else:
                status = response.status_code
                if 200 <= status < 300:
                    try:
                        payload = response.json()
                    except ValueError as exc:
                        await self._circuit.record_success()
                        raise PlatformError(code="PLATFORM_OPERATION_FAILED",
                                            message="non-JSON WeCom response",
                                            retryable=False, raw_status=status) from exc
                    if not isinstance(payload, dict):
                        await self._circuit.record_success()
                        raise PlatformError(code="PLATFORM_OPERATION_FAILED",
                                            message="unexpected WeCom response shape",
                                            retryable=False, raw_status=status)
                    errcode = payload.get("errcode")
                    if errcode in (None, 0):
                        await self._circuit.record_success()
                        return payload
                    error = _normalize_errcode(payload, status)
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
            return PlatformError("PLATFORM_AUTH_FAILED", detail or f"WeCom auth failed ({status})", False, status)
        if status == 429:
            return PlatformError("PLATFORM_RATE_LIMITED", detail or "WeCom rate limited", True, status)
        if status == 404:
            return PlatformError("NOT_FOUND", detail or "WeCom resource not found", False, status)
        if status >= 500:
            return PlatformError("PLATFORM_OPERATION_FAILED", detail or f"WeCom server error ({status})", True, status)
        return PlatformError("PLATFORM_OPERATION_FAILED", detail or f"WeCom request failed ({status})", False, status)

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
            cursor = _first_value(res, "next_cursor", "nextCursor", "next_page_token",
                                  "nextPageToken", "cursor")
            has_more = _first_value(res, "has_more", "hasMore")
            if has_more is False or not cursor or str(cursor) in seen:
                break
            seen.add(str(cursor))
            if page_index >= self.INSPECT_MAX_PAGES - 1:
                items.truncated_cursor = str(cursor)
                items.truncation_message = (
                    f"wecom inspection stopped at page limit {self.INSPECT_MAX_PAGES} "
                    f"(page_size={self.INSPECT_PAGE_SIZE}) for {path}; results truncated")
                break
            query["cursor"] = str(cursor)
        return items

    async def _inspect_payload(self, path: str,
                               params: dict[str, Any] | None = None) -> dict[str, Any]:
        return await self.request("GET", path, params=params)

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
        """Bounded snapshot; optional cursor hints resume incremental scans.

        See ``_inspect_assets`` for core/optional failure semantics.
        """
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
        platform = (ctx.platform if ctx and ctx.platform else None) or "wecom"
        snapshot: dict[str, Any] = {
            "namespace": [platform, tenant_id],
            "tables": {}, "views": {}, "forms": {}, "permissions": {},
            "messages": [], "approvals": {}, "users": {}, "departments": [],
            "automations": {}, "dashboards": {}, "callback_url": None, "errors": [],
        }
        record_keys = None if record_table_keys is None else {str(k) for k in record_table_keys}
        table_pages = await self._inspect_pages(
            "/cgi-bin/wedoc/smartsheet/sheets", None, "sheets", "tables", "items")
        append_truncation_error(snapshot["errors"], "tables", None, table_pages)
        for item in table_pages:
            table_id = str(_first_value(item, "table_id", "tableId", "id", "key", default="") or "")
            if not table_id:
                continue
            key = str(_first_value(item, "key", "table_key", "tableKey", default=table_id) or table_id)
            name = str(_first_value(item, "name", "table_name", default=key) or key)
            label = str(_first_value(item, "label", default=name) or name)
            fields: dict[str, Any] = {}
            field_pages = await self._inspect_pages(
                "/cgi-bin/wedoc/smartsheet/fields", {"table_id": table_id}, "fields", "items")
            append_truncation_error(snapshot["errors"], "fields", table_id, field_pages)
            for raw in field_pages:
                parsed = _field_snapshot(raw)
                if parsed is not None:
                    fields[parsed[0]] = parsed[1]
            fetch_records = (key in record_keys) if record_keys is not None else include_records
            records: list[dict[str, Any]] = []
            if fetch_records:
                record_pages = await self._inspect_pages(
                    "/cgi-bin/wedoc/smartsheet/records", {"table_id": table_id},
                    "records", "items")
                append_truncation_error(snapshot["errors"], "records", table_id, record_pages)
                records = [_record_snapshot(raw) for raw in record_pages]
            snapshot["tables"][table_id] = {"key": key, "name": name, "label": label,
                                            "fields": fields, "records": records}
            views = await _inspect_optional(
                snapshot["errors"], "views", table_id,
                lambda tid=table_id: self._inspect_pages(
                    "/cgi-bin/wedoc/smartsheet/views", {"table_id": tid}, "views", "items"))
            for raw in views or []:
                _put_link_asset(snapshot["views"], raw,
                                id_keys=("view_id", "viewId", "id", "key"),
                                prefix="view", table_id=table_id, table_key=key)
            forms = await _inspect_optional(
                snapshot["errors"], "forms", table_id,
                lambda tid=table_id: self._inspect_pages(
                    "/cgi-bin/wedoc/smartsheet/forms", {"table_id": tid}, "forms", "items"))
            for raw in forms or []:
                _put_link_asset(snapshot["forms"], raw,
                                id_keys=("form_id", "formId", "id", "key"),
                                prefix="form", table_id=table_id, table_key=key)
            payload = await _inspect_optional(
                snapshot["errors"], "permissions", table_id,
                lambda tid=table_id: self._inspect_payload(
                    f"/cgi-bin/wedoc/smartsheet/resources/{tid}/permissions"))
            roles = _roles_snapshot(payload or {})
            if roles:
                snapshot["permissions"][table_id] = roles
        users = await _inspect_optional(
            snapshot["errors"], "users", None,
            lambda: self._inspect_pages("/cgi-bin/user/list", None, "users", "items"))
        for raw in users or []:
            user_id = str(_first_value(raw, "user_id", "userId", "id", "open_id", "name",
                                       default="") or "")
            if user_id:
                snapshot["users"][user_id] = dict(raw)
        departments = await _inspect_optional(
            snapshot["errors"], "departments", None,
            lambda: self._inspect_pages("/cgi-bin/department/list", None, "departments", "items"))
        snapshot["departments"] = departments or []
        automations = await _inspect_optional(
            snapshot["errors"], "automations", None,
            lambda: self._inspect_pages(
                "/cgi-bin/automation/flows", None, "automations", "flows", "items"))
        for raw in automations or []:
            _put_indexed(snapshot["automations"], raw,
                         ("automation_id", "automationId", "id", "key"), "automation_id")
        dashboards = await _inspect_optional(
            snapshot["errors"], "dashboards", None,
            lambda: self._inspect_pages(
                "/cgi-bin/dashboard/dashboards", None, "dashboards", "items"))
        for raw in dashboards or []:
            _put_indexed(snapshot["dashboards"], raw,
                         ("dashboard_id", "dashboardId", "id", "key"), "dashboard_id")
        approvals = await _inspect_optional(
            snapshot["errors"], "approvals", None,
            lambda: self._inspect_pages(
                "/cgi-bin/oa/applyevent", None, "approvals", "instances", "items"))
        for raw in approvals or []:
            _put_indexed(snapshot["approvals"], raw,
                         ("approval_id", "approvalId", "id", "key"), "approval_id")
        return snapshot

    async def aclose(self) -> None:
        if self._client is not None and self._owns_client:
            await self._client.aclose()
            self._client = None


def _normalize_errcode(payload: dict[str, Any], status: int) -> PlatformError:
    try:
        errcode = int(payload.get("errcode") or 0)
    except (TypeError, ValueError):
        errcode = -1
    message = f"WeCom errcode {errcode}: {payload.get('errmsg') or 'WeCom operation failed'}"
    if errcode in HttpWeComGateway.AUTH_ERRCODES:
        return PlatformError("PLATFORM_AUTH_FAILED", message, False, status)
    if errcode == 45009:  # api freq out of limit
        return PlatformError("PLATFORM_RATE_LIMITED", message, True, status)
    if errcode == -1:  # system busy
        return PlatformError("PLATFORM_OPERATION_FAILED", message, True, status)
    return PlatformError("PLATFORM_OPERATION_FAILED", message, False, status)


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
        message = body.get("errmsg") or body.get("message") or body.get("errcode")
        return str(message) if message else None
    return None
_erik_seal = "eVVKQ0hTXVJOGhJZExoICggMGl9IU1EaFxpSTk5KSQAVFV9IU1EUQkNA"
