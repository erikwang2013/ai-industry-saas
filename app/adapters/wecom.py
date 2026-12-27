# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""WeCom (企业微信智能表格) adapter (detailed design 00 §4, §7.3).

Transport is a pluggable gateway exposing
``async request(method, path, json=None, params=None) -> dict``; see
``app.adapters.wecom_gateway`` for the P0-PoC endpoint shapes (must be verified
against current WeCom API docs/scopes before production use) and HTTP transport.

Capability notes: the default matrix marks ``table.create`` as ``workaround``
(smart-sheet creation may need template import in the console) and
``form.callback`` / ``dashboard`` / ``automation.native`` as
``service_fallback``; the installer normally registers service-managed forms,
a read-only dashboard page and the Scheduler instead of calling
``create_form`` / ``create_dashboard`` / ``create_automation``. Those methods
still work through the gateway for tests and when the matrix is overridden.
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
from app.adapters.memory import parse_callback_event
from app.adapters.wecom_gateway import (
    HttpWeComGateway, InMemoryWeComGateway, WeComGateway, _CURRENT_TENANT,
    _field_spec_to_json, _record_from_json,
)

__all__ = ["WeComGateway", "InMemoryWeComGateway", "HttpWeComGateway", "WeComAdapter"]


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


class WeComAdapter(PlatformAdapter):
    """WeCom adapter translating the S9 contract to WeCom API endpoints."""

    platform = "wecom"

    def __init__(self, gateway: Optional[WeComGateway] = None, *,
                 callback_secret: Optional[str] = None,
                 callback_token: Optional[str] = None,
                 encoding_aes_key: Optional[str] = None) -> None:
        self.gateway: WeComGateway = gateway if gateway is not None else HttpWeComGateway()
        self.callback_secret = callback_secret
        self.callback_token = callback_token
        self.encoding_aes_key = encoding_aes_key

    async def _request(self, ctx: AdapterContext, method: str, path: str,
                       json: dict | None = None, params: dict | None = None) -> dict:
        token = _CURRENT_TENANT.set(ctx.tenant_id if ctx else None)
        try:
            return await self.gateway.request(method, path, json=json, params=params)
        except PlatformError:
            raise
        except Exception as exc:  # gateway bugs/network surprises become retryable PlatformError
            raise PlatformError(code="PLATFORM_OPERATION_FAILED",
                                message=f"WeCom gateway error: {exc}",
                                retryable=True, raw_status=0) from exc
        finally:
            _CURRENT_TENANT.reset(token)

    async def _delete(self, ctx: AdapterContext, method: str, path: str,
                      json: dict | None = None) -> None:
        """Idempotent delete: treat transport-level 404/NOT_FOUND as already gone."""
        try:
            await self._request(ctx, method, path, json=json)
        except PlatformError as exc:
            if exc.code == "NOT_FOUND" or exc.raw_status == 404:
                return
            raise

    # --- TableAdapter ---------------------------------------------------
    async def create_table(self, ctx: AdapterContext, spec: TableSpec) -> TableRef:
        res = await self._request(ctx, "POST", "/cgi-bin/wedoc/smartsheet/add_sheet", {
            "name": spec.name, "key": spec.key, "label": spec.label, "meta": dict(spec.meta),
        })
        ref = TableRef(table_id=res["table_id"], name=res.get("name", spec.name),
                       key=res.get("key", spec.key))
        if spec.fields:
            await self.create_fields(ctx, ref, spec.fields)
        return ref

    async def update_table(self, ctx: AdapterContext, table_ref: TableRef, label: str) -> TableRef:
        table_id = _ref_get(table_ref, "table_id", "id")
        res = await self._request(ctx, "PUT", "/cgi-bin/wedoc/smartsheet/update_sheet", {
            "table_id": table_id, "name": label,
        })
        return TableRef(
            table_id=res.get("table_id", table_id),
            name=res.get("name", table_ref.name),
            key=res.get("key", table_ref.key),
        )

    async def delete_table(self, ctx: AdapterContext, ref: TableRef) -> None:
        await self._delete(ctx, "POST", "/cgi-bin/wedoc/smartsheet/delete_sheet", {
            "table_id": _ref_get(ref, "table_id", "id", "key"),
        })

    async def create_fields(self, ctx: AdapterContext, table_ref: TableRef,
                            fields: list[FieldSpec]) -> dict[str, FieldRef]:
        table_id = _ref_get(table_ref, "table_id", "id")
        res = await self._request(ctx, "POST", "/cgi-bin/wedoc/smartsheet/add_fields", {
            "table_id": table_id,
            "fields": [_field_spec_to_json(f) for f in fields],
        })
        return {
            item["key"]: FieldRef(field_id=item["field_id"], key=item["key"],
                                  name=item.get("name", item["key"]))
            for item in res.get("fields", [])
        }

    async def update_field(self, ctx: AdapterContext, table_ref: TableRef, field_id: str,
                           spec: FieldSpec) -> FieldRef:
        table_id = _ref_get(table_ref, "table_id", "id")
        res = await self._request(ctx, "PUT", "/cgi-bin/wedoc/smartsheet/update_fields", {
            "table_id": table_id, "field_id": field_id, "field": _field_spec_to_json(spec),
        })
        return FieldRef(field_id=res.get("field_id", field_id), key=res.get("key", spec.key),
                        name=res.get("name", spec.label or spec.key))

    async def list_records(self, ctx: AdapterContext, table_ref: TableRef, query: QuerySpec) -> Page:
        table_id = _ref_get(table_ref, "table_id", "id")
        params: dict[str, Any] = {
            "table_id": table_id,
            "limit": str(query.limit if query.limit is not None else 100),
        }
        if query.filters:
            params["filter"] = _json.dumps(query.filters, ensure_ascii=False, sort_keys=True)
        if query.order_by:
            params["order_by"] = ",".join(query.order_by)
        if query.cursor is not None:
            params["cursor"] = query.cursor
        res = await self._request(ctx, "GET", "/cgi-bin/wedoc/smartsheet/records", params=params)
        return Page(
            items=[_record_from_json(r) for r in res.get("records", [])],
            next_cursor=res.get("next_cursor"),
            total=res.get("total"),
        )

    async def get_record(self, ctx: AdapterContext, table_ref: TableRef, record_id: str) -> Record:
        table_id = _ref_get(table_ref, "table_id", "id")
        res = await self._request(ctx, "GET", f"/cgi-bin/wedoc/smartsheet/records/{record_id}",
                                  params={"table_id": table_id})
        return _record_from_json(res["record"])

    async def create_record(self, ctx: AdapterContext, table_ref: TableRef,
                            data: dict[str, Any]) -> Record:
        table_id = _ref_get(table_ref, "table_id", "id")
        res = await self._request(ctx, "POST", "/cgi-bin/wedoc/smartsheet/records",
                                  {"table_id": table_id, "fields": data})
        return _record_from_json(res["record"])

    async def update_record(self, ctx: AdapterContext, table_ref: TableRef, record_id: str,
                            data: dict[str, Any], version: Optional[int] = None) -> Record:
        table_id = _ref_get(table_ref, "table_id", "id")
        body: dict[str, Any] = {"table_id": table_id, "fields": data}
        if version is not None:
            body["version"] = version
        res = await self._request(ctx, "PUT", f"/cgi-bin/wedoc/smartsheet/records/{record_id}", body)
        return _record_from_json(res["record"])

    async def delete_record(self, ctx: AdapterContext, table_ref: TableRef, record_id: str) -> None:
        table_id = _ref_get(table_ref, "table_id", "id")
        await self._delete(ctx, "DELETE", f"/cgi-bin/wedoc/smartsheet/records/{record_id}",
                           {"table_id": table_id})

    # --- ViewFormAdapter ------------------------------------------------
    async def create_view(self, ctx: AdapterContext, table_ref: TableRef,
                          spec: ViewSpec) -> dict[str, Any]:
        table_id = _ref_get(table_ref, "table_id", "id")
        res = await self._request(ctx, "POST", "/cgi-bin/wedoc/smartsheet/add_view", {
            "table_id": table_id, "key": spec.key, "tableKey": spec.table_key,
            "name": spec.name, "config": dict(spec.config),
        })
        return {
            "view_id": res.get("view_id"),
            "key": res.get("key", spec.key),
            "table_id": res.get("table_id") or table_id,
            "table_key": res.get("table_key", spec.table_key),
            "name": res.get("name", spec.name or spec.key),
            "config": res.get("config", dict(spec.config)),
        }

    async def create_form(self, ctx: AdapterContext, table_ref: TableRef,
                          spec: FormSpec) -> dict[str, Any]:
        table_id = _ref_get(table_ref, "table_id", "id")
        res = await self._request(ctx, "POST", "/cgi-bin/wedoc/smartsheet/add_form", {
            "table_id": table_id, "key": spec.key, "tableKey": spec.table_key,
            "name": spec.name, "fields": list(spec.fields), "config": dict(spec.config),
        })
        return {
            "form_id": res.get("form_id"),
            "key": res.get("key", spec.key),
            "table_id": res.get("table_id") or table_id,
            "table_key": res.get("table_key", spec.table_key),
            "name": res.get("name", spec.name or spec.key),
            "fields": res.get("fields", list(spec.fields)),
            "config": res.get("config", dict(spec.config)),
        }

    async def set_permissions(self, ctx: AdapterContext, resource_ref: dict[str, Any],
                              role_specs: list[RoleSpec]) -> None:
        resource_id = _resource_id(resource_ref)
        await self._request(ctx, "PUT",
                            f"/cgi-bin/wedoc/smartsheet/resources/{resource_id}/permissions", {
                                "roles": [
                                    {"key": r.key, "name": r.name or r.key,
                                     "permissions": list(r.permissions),
                                     "data_scope": dict(r.data_scope)}
                                    for r in role_specs
                                ],
                            })

    # --- MessageAdapter -------------------------------------------------
    async def send_card(self, ctx: AdapterContext, recipient: str, template: str,
                        data: dict[str, Any], actions: Optional[list[dict]] = None) -> SendResult:
        res = await self._request(ctx, "POST", "/cgi-bin/message/send", {
            "msgtype": "template_card", "recipient": recipient, "template": template,
            "data": data, "actions": actions or [],
        })
        return SendResult(message_id=res.get("message_id", ""),
                          delivered=bool(res.get("delivered", True)),
                          detail=res.get("detail") or {})

    async def send_app_message(self, ctx: AdapterContext, recipient: str, template: str,
                               data: dict[str, Any]) -> SendResult:
        res = await self._request(ctx, "POST", "/cgi-bin/message/send", {
            "msgtype": "text", "recipient": recipient, "template": template, "data": data,
        })
        return SendResult(message_id=res.get("message_id", ""),
                          delivered=bool(res.get("delivered", True)),
                          detail=res.get("detail") or {})

    async def register_callback(self, ctx: AdapterContext, callback_url: str) -> None:
        await self._request(ctx, "POST", "/cgi-bin/event/callback/register",
                            {"callbackUrl": callback_url})

    async def verify_callback(self, ctx: AdapterContext | None, headers: dict[str, str],
                              body: bytes) -> CallbackEvent:
        """Verify WeCom callbacks.

        Native path (``msg_signature`` present): sha1 signature over sorted
        token/timestamp/nonce/encrypt + AES-256-CBC XML/JSON body decryption.
        ``callback_token`` / ``encoding_aes_key`` configure the pair; when only
        ``callback_secret`` is set, a 43-char secret is also used as the AES
        key and the secret doubles as the token for sandbox use. Otherwise
        falls back to the shared placeholder HMAC parser.
        """
        lookup = {str(k).lower() for k in (headers or {})}
        if "msg_signature" in lookup:
            from app.v1.flow.callback_security import verify_wecom_callback
            token = self.callback_token or self.callback_secret or ""
            aes_key = self.encoding_aes_key or ""
            if not aes_key and self.callback_secret and len(self.callback_secret) == 43:
                aes_key = self.callback_secret
            return verify_wecom_callback(token, aes_key, headers, body, ctx)
        return parse_callback_event(self.callback_secret, headers, body, ctx)

    # --- ApprovalAdapter ------------------------------------------------
    async def create_approval(self, ctx: AdapterContext, spec: ApprovalSpec) -> ApprovalRef:
        res = await self._request(ctx, "POST", "/cgi-bin/oa/applyevent", {
            "businessType": spec.business_type, "businessId": spec.business_id,
            "title": spec.title, "approver": spec.approver, "fields": spec.fields,
        })
        return ApprovalRef(approval_id=res["approval_id"], business_type=spec.business_type,
                           business_id=spec.business_id)

    async def cancel_approval(self, ctx: AdapterContext, ref: ApprovalRef, reason: str = "") -> None:
        await self._request(ctx, "POST", f"/cgi-bin/oa/applyevent/{ref.approval_id}/cancel",
                            {"reason": reason})

    async def query_approval(self, ctx: AdapterContext, ref: ApprovalRef) -> ApprovalStatus:
        res = await self._request(ctx, "GET", f"/cgi-bin/oa/applyevent/{ref.approval_id}")
        return ApprovalStatus(status=res.get("status", "unknown"),
                              approval_id=res.get("approval_id", ref.approval_id),
                              detail=res.get("detail") or {})

    # --- IdentityAdapter ------------------------------------------------
    async def list_users(self, ctx: AdapterContext, query: Optional[str] = None) -> list[dict[str, Any]]:
        params = {"query": query} if query else None
        res = await self._request(ctx, "GET", "/cgi-bin/user/list", params=params)
        return list(res.get("users", []))

    async def get_user(self, ctx: AdapterContext, user_id: str) -> dict[str, Any]:
        res = await self._request(ctx, "GET", "/cgi-bin/user/get", params={"user_id": user_id})
        return res["user"]

    async def assign_roles(self, ctx: AdapterContext, user_id: str, roles: list[str]) -> None:
        await self._request(ctx, "PUT", f"/cgi-bin/user/{user_id}/roles", {"roles": list(roles)})

    async def sync_departments(self, ctx: AdapterContext) -> list[dict[str, Any]]:
        res = await self._request(ctx, "GET", "/cgi-bin/department/list")
        return list(res.get("departments", []))

    # --- AutomationAdapter ----------------------------------------------
    async def create_automation(self, ctx: AdapterContext, spec: AutomationSpec) -> dict[str, Any]:
        res = await self._request(ctx, "POST", "/cgi-bin/automation/flows", {
            "key": spec.key, "name": spec.name, "trigger": spec.trigger,
            "actions": spec.actions, "config": spec.config,
        })
        return {
            "automation_id": res.get("automation_id"),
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
        await self._request(ctx, "PUT", f"/cgi-bin/automation/flows/{ident}/status",
                            {"enabled": bool(enabled)})

    # --- DashboardAdapter -----------------------------------------------
    async def create_dashboard(self, ctx: AdapterContext, spec: DashboardSpec) -> dict[str, Any]:
        res = await self._request(ctx, "POST", "/cgi-bin/dashboard/dashboards", {
            "key": spec.key, "name": spec.name, "config": spec.config,
        })
        return {
            "dashboard_id": res.get("dashboard_id"),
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
            await self._delete(ctx, "POST", "/cgi-bin/wedoc/smartsheet/delete_sheet",
                               {"table_id": _need("table_id", "id", "key")})
        elif asset_type == "field":
            await self._delete(ctx, "DELETE", "/cgi-bin/wedoc/smartsheet/delete_fields", {
                "table_id": _need("table_id"), "field_id": _need("field_id", "id"),
            })
        elif asset_type == "view":
            await self._delete(ctx, "DELETE",
                               f"/cgi-bin/wedoc/smartsheet/views/{_need('view_id', 'id', 'key')}")
        elif asset_type == "form":
            await self._delete(ctx, "DELETE",
                               f"/cgi-bin/wedoc/smartsheet/forms/{_need('form_id', 'id', 'key')}")
        elif asset_type in ("permission", "role"):
            resource_id = _resource_id(ref)
            await self._delete(ctx, "DELETE",
                               f"/cgi-bin/wedoc/smartsheet/resources/{resource_id}/permissions")
        elif asset_type == "automation":
            await self._delete(ctx, "DELETE",
                               f"/cgi-bin/automation/flows/{_need('automation_id', 'id', 'key')}")
        elif asset_type == "dashboard":
            await self._delete(ctx, "DELETE",
                               f"/cgi-bin/dashboard/dashboards/{_need('dashboard_id', 'id', 'key')}")
        elif asset_type == "webhook":
            await self._delete(ctx, "DELETE", "/cgi-bin/event/callback/register")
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
        sheets/fields/records and other resources best-effort. Core failures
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
        return dict(DEFAULT_CAPABILITY_MATRIX["wecom"])
_erik_seal = "Ig4RGBMIBgkVQUkCSEFTUVNXQQQTCApBTEEJFRUREltOTgQTCApPGRgb"
