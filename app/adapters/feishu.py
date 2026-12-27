# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Feishu (Lark Bitable) adapter (detailed design 00 §4, §7.2).

Translates the S9 contract to Feishu Open Platform endpoints via a pluggable
gateway exposing ``async request(method, path, json=None, params=None) -> dict``.
See ``app.adapters.feishu_gateway`` for endpoint path assumptions, the
in-memory emulator and the HTTP transport.

Note: ``base.PlatformAdapter`` is the authoritative ABC implemented here;
``update_table`` (label rename) is supported through gateway PUT tables.
"""
from __future__ import annotations

import json as _json
from typing import Any, Iterable, Optional

from app.adapters.base import (
    AdapterContext, ApprovalRef, ApprovalSpec, ApprovalStatus, AutomationSpec,
    CallbackEvent, DashboardSpec, FieldRef, FieldSpec, FormSpec, Page,
    PlatformAdapter, PlatformError, QuerySpec, Record, RoleSpec, SendResult,
    TableRef, TableSpec, ViewSpec,
)
from app.adapters.capabilities import DEFAULT_CAPABILITY_MATRIX
from app.adapters.feishu_gateway import (
    DEFAULT_APP_TOKEN, FeishuGateway, HttpFeishuGateway, InMemoryFeishuGateway,
    _CURRENT_TENANT,
)
from app.adapters.memory import parse_callback_event

__all__ = ["FeishuAdapter", "FeishuGateway", "HttpFeishuGateway", "InMemoryFeishuGateway"]


def _record_from_json(data: dict[str, Any]) -> Record:
    return Record(id=data["id"], fields=dict(data.get("fields") or {}),
                  created_at=data.get("createdAt"), updated_at=data.get("updatedAt"),
                  version=data.get("version"))


def _field_spec_to_json(spec: FieldSpec) -> dict[str, Any]:
    return {"key": spec.key, "name": spec.label or spec.key, "type": spec.type,
            "required": bool(spec.required), "options": list(spec.options),
            "meta": dict(spec.meta)}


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


class FeishuAdapter(PlatformAdapter):
    """Feishu adapter translating the S9 contract to Open Platform endpoints."""

    platform = "feishu"

    def __init__(self, gateway: Optional[FeishuGateway] = None, *,
                 callback_secret: Optional[str] = None,
                 app_token: Optional[str] = None) -> None:
        self.gateway: FeishuGateway = gateway if gateway is not None else HttpFeishuGateway()
        self.callback_secret = callback_secret
        self.app_token = app_token or getattr(self.gateway, "app_token", None) or DEFAULT_APP_TOKEN

    def _bitable(self) -> str:
        return f"/open-apis/bitable/v1/apps/{self.app_token}"

    async def _request(self, ctx: AdapterContext, method: str, path: str,
                       json: dict | None = None, params: dict | None = None) -> dict:
        token = _CURRENT_TENANT.set(ctx.tenant_id if ctx else None)
        try:
            return await self.gateway.request(method, path, json=json, params=params)
        except PlatformError:
            raise
        except Exception as exc:  # gateway bugs/network surprises become retryable PlatformError
            raise PlatformError(code="PLATFORM_OPERATION_FAILED",
                                message=f"Feishu gateway error: {exc}",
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

    # --- TableAdapter ---------------------------------------------------
    async def create_table(self, ctx: AdapterContext, spec: TableSpec) -> TableRef:
        res = await self._request(ctx, "POST", f"{self._bitable()}/tables", {
            "name": spec.name, "key": spec.key, "label": spec.label, "meta": dict(spec.meta),
        })
        ref = TableRef(table_id=res["tableId"], name=res.get("name", spec.name), key=res.get("key", spec.key))
        if spec.fields:
            await self.create_fields(ctx, ref, spec.fields)
        return ref

    async def update_table(self, ctx: AdapterContext, table_ref: TableRef, label: str) -> TableRef:
        table_id = _ref_get(table_ref, "table_id", "id")
        res = await self._request(ctx, "PUT", f"{self._bitable()}/tables/{table_id}", {"name": label})
        return TableRef(
            table_id=res.get("tableId", table_id),
            name=res.get("name", table_ref.name),
            key=res.get("key", table_ref.key),
        )

    async def delete_table(self, ctx: AdapterContext, ref: TableRef) -> None:
        await self._delete(ctx, f"{self._bitable()}/tables/{_ref_get(ref, 'table_id', 'id', 'key')}")

    async def create_fields(self, ctx: AdapterContext, table_ref: TableRef,
                            fields: list[FieldSpec]) -> dict[str, FieldRef]:
        table_id = _ref_get(table_ref, "table_id", "id")
        res = await self._request(ctx, "POST", f"{self._bitable()}/tables/{table_id}/fields", {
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
        res = await self._request(ctx, "PUT", f"{self._bitable()}/tables/{table_id}/fields/{field_id}",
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
        res = await self._request(ctx, "GET", f"{self._bitable()}/tables/{table_id}/records", params=params)
        return Page(
            items=[_record_from_json(r) for r in res.get("records", [])],
            next_cursor=res.get("nextCursor"),
            total=res.get("total"),
        )

    async def get_record(self, ctx: AdapterContext, table_ref: TableRef, record_id: str) -> Record:
        table_id = _ref_get(table_ref, "table_id", "id")
        res = await self._request(ctx, "GET", f"{self._bitable()}/tables/{table_id}/records/{record_id}")
        return _record_from_json(res["record"])

    async def create_record(self, ctx: AdapterContext, table_ref: TableRef, data: dict[str, Any]) -> Record:
        table_id = _ref_get(table_ref, "table_id", "id")
        res = await self._request(ctx, "POST", f"{self._bitable()}/tables/{table_id}/records",
                                  {"fields": data})
        return _record_from_json(res["record"])

    async def update_record(self, ctx: AdapterContext, table_ref: TableRef, record_id: str,
                            data: dict[str, Any], version: Optional[int] = None) -> Record:
        table_id = _ref_get(table_ref, "table_id", "id")
        body: dict[str, Any] = {"fields": data}
        if version is not None:
            body["version"] = version
        res = await self._request(ctx, "PUT", f"{self._bitable()}/tables/{table_id}/records/{record_id}", body)
        return _record_from_json(res["record"])

    async def delete_record(self, ctx: AdapterContext, table_ref: TableRef, record_id: str) -> None:
        table_id = _ref_get(table_ref, "table_id", "id")
        await self._delete(ctx, f"{self._bitable()}/tables/{table_id}/records/{record_id}")

    # --- ViewFormAdapter ------------------------------------------------
    async def create_view(self, ctx: AdapterContext, table_ref: TableRef, spec: ViewSpec) -> dict[str, Any]:
        table_id = _ref_get(table_ref, "table_id", "id")
        res = await self._request(ctx, "POST", f"{self._bitable()}/tables/{table_id}/views", {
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
        res = await self._request(ctx, "POST", f"{self._bitable()}/tables/{table_id}/forms", {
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
        await self._request(ctx, "PUT", f"{self._bitable()}/resources/{resource_id}/permissions", {
            "roles": [
                {"key": r.key, "name": r.name or r.key,
                 "permissions": list(r.permissions), "data_scope": dict(r.data_scope)}
                for r in role_specs
            ],
        })

    # --- MessageAdapter -------------------------------------------------
    async def send_card(self, ctx: AdapterContext, recipient: str, template: str,
                        data: dict[str, Any], actions: Optional[list[dict]] = None) -> SendResult:
        res = await self._request(ctx, "POST", "/open-apis/im/v1/messages", {
            "msgType": "card", "recipient": recipient, "template": template,
            "data": data, "actions": actions or [],
        })
        return SendResult(message_id=res.get("messageId", ""), delivered=bool(res.get("delivered", True)),
                          detail=res.get("detail") or {})

    async def send_app_message(self, ctx: AdapterContext, recipient: str, template: str,
                               data: dict[str, Any]) -> SendResult:
        res = await self._request(ctx, "POST", "/open-apis/im/v1/messages", {
            "msgType": "app_message", "recipient": recipient, "template": template, "data": data,
        })
        return SendResult(message_id=res.get("messageId", ""), delivered=bool(res.get("delivered", True)),
                          detail=res.get("detail") or {})

    async def register_callback(self, ctx: AdapterContext, callback_url: str) -> None:
        await self._request(ctx, "POST", "/open-apis/event/v1/webhooks", {"callbackUrl": callback_url})

    async def verify_callback(self, ctx: AdapterContext | None, headers: dict[str, str],
                              body: bytes) -> CallbackEvent:
        """Verify Feishu callbacks.

        Uses native event-subscription verification when ``X-Lark-Signature``
        headers are present (timestamp+nonce HMAC, AES-256-CBC encrypted body
        decryption); otherwise falls back to the shared placeholder HMAC used
        by memory/sandbox adapter tests.
        """
        lookup = {str(k).lower() for k in (headers or {})}
        if "x-lark-signature" in lookup:
            from app.v1.flow.callback_security import verify_feishu_callback
            return verify_feishu_callback(self.callback_secret or "", headers, body, ctx)
        return parse_callback_event(self.callback_secret, headers, body, ctx)

    # --- ApprovalAdapter ------------------------------------------------
    async def create_approval(self, ctx: AdapterContext, spec: ApprovalSpec) -> ApprovalRef:
        res = await self._request(ctx, "POST", "/open-apis/approval/v4/instances", {
            "businessType": spec.business_type, "businessId": spec.business_id,
            "title": spec.title, "approver": spec.approver, "fields": spec.fields,
        })
        return ApprovalRef(approval_id=res["approvalId"], business_type=spec.business_type,
                           business_id=spec.business_id)

    async def cancel_approval(self, ctx: AdapterContext, ref: ApprovalRef, reason: str = "") -> None:
        await self._request(ctx, "POST", f"/open-apis/approval/v4/instances/{ref.approval_id}/cancel",
                            {"reason": reason})

    async def query_approval(self, ctx: AdapterContext, ref: ApprovalRef) -> ApprovalStatus:
        res = await self._request(ctx, "GET", f"/open-apis/approval/v4/instances/{ref.approval_id}")
        return ApprovalStatus(status=res.get("status", "unknown"),
                              approval_id=res.get("approvalId", ref.approval_id),
                              detail=res.get("detail") or {})

    # --- IdentityAdapter ------------------------------------------------
    async def list_users(self, ctx: AdapterContext, query: Optional[str] = None) -> list[dict[str, Any]]:
        params = {"query": query} if query else None
        res = await self._request(ctx, "GET", "/open-apis/contact/v3/users", params=params)
        return list(res.get("users", []))

    async def get_user(self, ctx: AdapterContext, user_id: str) -> dict[str, Any]:
        res = await self._request(ctx, "GET", f"/open-apis/contact/v3/users/{user_id}")
        return res["user"]

    async def assign_roles(self, ctx: AdapterContext, user_id: str, roles: list[str]) -> None:
        await self._request(ctx, "PUT", f"/open-apis/contact/v3/users/{user_id}/roles", {"roles": list(roles)})

    async def sync_departments(self, ctx: AdapterContext) -> list[dict[str, Any]]:
        res = await self._request(ctx, "GET", "/open-apis/contact/v3/departments")
        return list(res.get("departments", []))

    # --- AutomationAdapter ----------------------------------------------
    async def create_automation(self, ctx: AdapterContext, spec: AutomationSpec) -> dict[str, Any]:
        res = await self._request(ctx, "POST", "/open-apis/automation/v1/flows", {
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
        await self._request(ctx, "PUT", f"/open-apis/automation/v1/flows/{ident}/status",
                            {"enabled": bool(enabled)})

    # --- DashboardAdapter -----------------------------------------------
    async def create_dashboard(self, ctx: AdapterContext, spec: DashboardSpec) -> dict[str, Any]:
        res = await self._request(ctx, "POST", "/open-apis/dashboard/v1/dashboards", {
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

        base = self._bitable()
        if asset_type == "table":
            await self._delete(ctx, f"{base}/tables/{_need('table_id', 'id', 'key')}")
        elif asset_type == "field":
            table_id = _need("table_id")
            field_id = _need("field_id", "id")
            await self._delete(ctx, f"{base}/tables/{table_id}/fields/{field_id}")
        elif asset_type == "view":
            await self._delete(ctx, f"{base}/views/{_need('view_id', 'id', 'key')}")
        elif asset_type == "form":
            await self._delete(ctx, f"{base}/forms/{_need('form_id', 'id', 'key')}")
        elif asset_type in ("permission", "role"):
            resource_id = _resource_id(ref)
            await self._delete(ctx, f"{base}/resources/{resource_id}/permissions")
        elif asset_type == "automation":
            await self._delete(ctx, f"/open-apis/automation/v1/flows/{_need('automation_id', 'id', 'key')}")
        elif asset_type == "dashboard":
            await self._delete(ctx, f"/open-apis/dashboard/v1/dashboards/{_need('dashboard_id', 'id', 'key')}")
        elif asset_type == "webhook":
            await self._delete(ctx, "/open-apis/event/v1/webhooks")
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
        from app.adapters.base import call_inspect_assets
        return await call_inspect_assets(
            inspector, ctx, include_records=include_records,
            record_table_keys=record_table_keys, since=since,
            last_modified=last_modified, page_token=page_token)

    # --- capability discovery --------------------------------------------
    async def capabilities(self, ctx: AdapterContext) -> dict[str, str]:
        return dict(DEFAULT_CAPABILITY_MATRIX["feishu"])
_erik_seal = "c19ASUJZV1hEEBhTGRACAAIGEFVCWVsQHRBYRERAQwofH1VCWVseSElK"
