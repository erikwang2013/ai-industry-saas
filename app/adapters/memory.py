# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""In-memory PlatformAdapter reference implementation (tests/dev/demo)."""
from __future__ import annotations

import asyncio
import copy
import hashlib
import hmac
import json
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable, Optional

from app.adapters.base import (
    AdapterContext, ApprovalRef, ApprovalSpec, ApprovalStatus, AutomationSpec,
    CallbackEvent, DashboardSpec, FieldRef, FieldSpec, FormSpec, Page,
    PlatformAdapter, PlatformError, QuerySpec, Record, RoleSpec, SendResult,
    TableRef, TableSpec, ViewSpec,
)
from app.adapters.capabilities import DEFAULT_CAPABILITY_MATRIX

DEFAULT_USERS: list[dict[str, Any]] = [
    {"user_id": "u001", "name": "管理员", "mobile": "13800000001", "email": "admin@example.com",
     "department": "总部", "roles": ["tenant_admin"], "status": "active"},
    {"user_id": "u002", "name": "张三", "mobile": "13800000002", "email": "zhangsan@example.com",
     "department": "生产部", "roles": ["operator"], "status": "active"},
    {"user_id": "u003", "name": "李四", "mobile": "13800000003", "email": "lisi@example.com",
     "department": "品质部", "roles": ["inspector"], "status": "active"},
]

DEFAULT_DEPARTMENTS: list[dict[str, Any]] = [
    {"dept_id": "d001", "name": "总部", "parent_id": None},
    {"dept_id": "d002", "name": "生产部", "parent_id": "d001"},
    {"dept_id": "d003", "name": "品质部", "parent_id": "d001"},
]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _not_found(what: str, ident: Any) -> PlatformError:
    return PlatformError(code="NOT_FOUND", message=f"{what} not found: {ident}", retryable=False, raw_status=404)


def _validation(message: str) -> PlatformError:
    return PlatformError(code="VALIDATION_ERROR", message=message, retryable=False, raw_status=400)


def _conflict(message: str) -> PlatformError:
    return PlatformError(code="CONFLICT", message=message, retryable=False, raw_status=409)


def _header(headers: dict[str, str], name: str) -> Optional[str]:
    for key, value in (headers or {}).items():
        if key.lower() == name.lower():
            return value
    return None


def parse_callback_event(
    secret: Optional[str], headers: dict[str, str], body: bytes, ctx: Optional[AdapterContext] = None,
) -> CallbackEvent:
    """Shared HMAC callback verification for memory/DingTalk adapters.

    Requires ``x-signature`` (or ``sign``) to equal
    ``sha256=<hex hmac-sha256(body, secret)>``; missing secret fails closed.
    When timestamp/nonce headers are present, they enforce freshness and
    single-use replay protection (SEC2).
    """
    if not secret:
        raise PlatformError(
            code="PLATFORM_AUTH_FAILED", message="callback secret is not configured",
            retryable=False, raw_status=401,
        )
    signature = _header(headers, "x-signature") or _header(headers, "sign")
    expected = hmac.new(secret.encode("utf-8"), body or b"", hashlib.sha256).hexdigest()
    provided = (signature or "").removeprefix("sha256=")
    if not signature or not hmac.compare_digest(provided, expected):
        raise PlatformError(code="PLATFORM_AUTH_FAILED", message="invalid callback signature",
                            retryable=False, raw_status=401)
    # 兼容旧调用：仅当请求携带时间戳/随机数头时校验时间窗与一次性重放。
    from app.v1.flow.callback_security import verify_replay_headers
    verify_replay_headers(headers)
    if body:
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise _validation(f"invalid callback body: {exc}") from exc
        if not isinstance(payload, dict):
            raise _validation("callback body must be a JSON object")
    else:
        payload = {}
    event_id = str(
        payload.get("event_id") or payload.get("id")
        or hashlib.sha256(body or b"").hexdigest()[:32]
    )
    event_type = str(
        payload.get("event_type") or payload.get("type")
        or _header(headers, "x-event-type") or "unknown"
    )
    tenant_id = payload.get("tenant_id", ctx.tenant_id if ctx else None)
    return CallbackEvent(event_id=event_id, event_type=event_type, payload=payload, tenant_id=tenant_id)


class _FaultInjector:
    """Deterministic test-only failure injection keyed by adapter method name.

    Spec forms: ``"create_form"`` (always fails), ``"create_table:2"`` (fails on
    the 2nd call only). ``fail_once`` bare names fail on the 1st call only.
    """

    def __init__(self, fail_on: Iterable[str] | None = None,
                 fail_operations: Iterable[str] | None = None,
                 fail_once: Iterable[str] | None = None) -> None:
        self._always: set[str] = set()
        self._nth: dict[str, int] = {}
        self._calls: dict[str, int] = {}
        self._lock = threading.Lock()

        def _specs(values: Iterable[str] | str | None, nth_default: Optional[int]) -> list[str]:
            if values is None:
                return []
            if isinstance(values, str):
                return [values]
            return list(values)

        for spec in _specs(fail_on, None) + _specs(fail_operations, None):
            name, sep, count = spec.partition(":")
            if sep:
                self._nth[name] = int(count)
            else:
                self._always.add(name)
        for spec in _specs(fail_once, 1):
            name, sep, count = spec.partition(":")
            self._nth[name] = int(count) if sep else 1

    def check(self, method: str) -> None:
        with self._lock:
            self._calls[method] = self._calls.get(method, 0) + 1
            call_no = self._calls[method]
            fail = method in self._always
            if self._nth.get(method) == call_no:
                fail = True
                del self._nth[method]
        if fail:
            raise PlatformError(
                code="PLATFORM_OPERATION_FAILED",
                message=f"injected failure: {method}",
                retryable=False,
                raw_status=500,
            )


@dataclass
class _MemoryTable:
    table_id: str
    key: str
    name: str
    label: str = ""
    fields: dict[str, dict[str, Any]] = field(default_factory=dict)
    records: dict[str, Record] = field(default_factory=dict)


@dataclass
class _Namespace:
    tables: dict[str, _MemoryTable] = field(default_factory=dict)
    views: dict[str, dict[str, Any]] = field(default_factory=dict)
    forms: dict[str, dict[str, Any]] = field(default_factory=dict)
    permissions: dict[str, dict[str, dict[str, Any]]] = field(default_factory=dict)
    messages: list[dict[str, Any]] = field(default_factory=list)
    callback_url: Optional[str] = None
    approvals: dict[str, dict[str, Any]] = field(default_factory=dict)
    users: dict[str, dict[str, Any]] = field(default_factory=dict)
    departments: list[dict[str, Any]] = field(default_factory=list)
    automations: dict[str, dict[str, Any]] = field(default_factory=dict)
    dashboards: dict[str, dict[str, Any]] = field(default_factory=dict)


class MemoryAdapter(PlatformAdapter):
    """Complete in-memory adapter with per-(platform, tenant) namespaces.

    Deletes are idempotent. Faults are injected via ``fail_on`` /
    ``fail_operations`` / ``fail_once`` as described on ``_FaultInjector``.
    """

    platform: str = "memory"

    def __init__(
        self,
        platform: str = "memory",
        *,
        fail_on: Iterable[str] | str | None = None,
        fail_operations: Iterable[str] | str | None = None,
        fail_once: Iterable[str] | str | None = None,
        callback_secret: Optional[str] = None,
        users: Optional[list[dict[str, Any]]] = None,
        departments: Optional[list[dict[str, Any]]] = None,
    ) -> None:
        self.platform = platform
        self._faults = _FaultInjector(fail_on=fail_on, fail_operations=fail_operations, fail_once=fail_once)
        self.callback_secret = callback_secret
        self._seed_users = copy.deepcopy(users if users is not None else DEFAULT_USERS)
        self._seed_departments = copy.deepcopy(departments if departments is not None else DEFAULT_DEPARTMENTS)
        self._lock = threading.RLock()
        self._seq = 0
        self._namespaces: dict[tuple[str, Optional[int]], _Namespace] = {}

    # --- internals ------------------------------------------------------
    def _next_id(self, prefix: str) -> str:
        self._seq += 1
        return f"{prefix}_{self._seq:06d}"

    def _ns(self, ctx: Optional[AdapterContext]) -> _Namespace:
        platform = (ctx.platform if ctx and ctx.platform else self.platform) or "memory"
        tenant_id = ctx.tenant_id if ctx else None
        key = (platform, tenant_id)
        ns = self._namespaces.get(key)
        if ns is None:
            ns = _Namespace(
                users={u["user_id"]: copy.deepcopy(u) for u in self._seed_users},
                departments=copy.deepcopy(self._seed_departments),
            )
            self._namespaces[key] = ns
        return ns

    def _get_table(self, ns: _Namespace, table_ref: TableRef | dict[str, Any]) -> _MemoryTable:
        table_id = _ref_get(table_ref, "table_id", "id")
        table = ns.tables.get(table_id) if table_id is not None else None
        if table is None:
            raise _not_found("table", table_id)
        return table

    def _put_field(self, table: _MemoryTable, spec: FieldSpec) -> dict[str, Any]:
        existing = table.fields.get(spec.key)
        field_id = existing["field_id"] if existing else self._next_id("fld")
        info = {
            "field_id": field_id,
            "key": spec.key,
            "name": spec.label or spec.key,
            "label": spec.label or spec.key,
            "type": spec.type,
            "required": bool(spec.required),
            "options": list(spec.options),
            "meta": dict(spec.meta),
        }
        table.fields[spec.key] = info
        return info

    @staticmethod
    def _copy_record(record: Record) -> Record:
        return Record(
            id=record.id,
            fields=copy.deepcopy(record.fields),
            created_at=record.created_at,
            updated_at=record.updated_at,
            version=record.version,
        )

    @staticmethod
    def _value(record: Record, key: str) -> Any:
        if key.startswith("fields."):
            return record.fields.get(key[len("fields."):])
        if key in ("id", "created_at", "updated_at", "version"):
            return getattr(record, key)
        return record.fields.get(key)

    @staticmethod
    def _sort_key(value: Any) -> tuple:
        if value is None:
            return (1, 0, "")
        if isinstance(value, bool):
            return (0, 1, int(value))
        if isinstance(value, (int, float)):
            return (0, 2, value)
        return (0, 3, str(value))

    @staticmethod
    def _resolve_resource_id(resource_ref: dict[str, Any] | None) -> Optional[str]:
        if not isinstance(resource_ref, dict):
            return None
        for key in ("table_id", "view_id", "form_id", "resource_id", "id", "key"):
            if resource_ref.get(key) is not None:
                return str(resource_ref[key])
        return None

    # --- TableAdapter ---------------------------------------------------
    async def create_table(self, ctx: AdapterContext, spec: TableSpec) -> TableRef:
        await asyncio.sleep(0)
        with self._lock:
            self._faults.check("create_table")
            ns = self._ns(ctx)
            table_id = self._next_id("tbl")
            table = _MemoryTable(table_id=table_id, key=spec.key, name=spec.name, label=spec.label or spec.name)
            ns.tables[table_id] = table
            for fs in spec.fields:
                self._put_field(table, fs)
            return TableRef(table_id=table_id, name=table.name, key=table.key)

    async def update_table(self, ctx: AdapterContext, table_ref: TableRef, label: str) -> TableRef:
        await asyncio.sleep(0)
        with self._lock:
            self._faults.check("update_table")
            ns = self._ns(ctx)
            table = self._get_table(ns, table_ref)
            table.label = label
            return TableRef(table_id=table.table_id, name=table.name, key=table.key)

    async def delete_table(self, ctx: AdapterContext, ref: TableRef) -> None:
        await asyncio.sleep(0)
        with self._lock:
            self._faults.check("delete_table")
            ns = self._ns(ctx)
            table_id = _ref_get(ref, "table_id", "id")
            if table_id is not None:
                ns.tables.pop(str(table_id), None)
                return
            # tolerate refs that only carry the manifest key/name
            ident = _ref_get(ref, "key", "name")
            if ident is not None:
                for tid, candidate in list(ns.tables.items()):
                    if candidate.key == ident or candidate.name == ident:
                        del ns.tables[tid]

    async def create_fields(self, ctx: AdapterContext, table_ref: TableRef, fields: list[FieldSpec]) -> dict[str, FieldRef]:
        await asyncio.sleep(0)
        with self._lock:
            self._faults.check("create_fields")
            ns = self._ns(ctx)
            table = self._get_table(ns, table_ref)
            result: dict[str, FieldRef] = {}
            for spec in fields:
                info = self._put_field(table, spec)
                result[spec.key] = FieldRef(field_id=info["field_id"], key=info["key"], name=info["name"])
            return result

    async def update_field(self, ctx: AdapterContext, table_ref: TableRef, field_id: str,
                           spec: FieldSpec) -> FieldRef:
        await asyncio.sleep(0)
        with self._lock:
            self._faults.check("update_field")
            ns = self._ns(ctx)
            table = self._get_table(ns, table_ref)
            info = next((f for f in table.fields.values() if f["field_id"] == field_id), None)
            if info is None:
                raise _not_found("field", field_id)
            info["name"] = spec.label or info["name"]
            info["label"] = spec.label or info["label"]
            info["type"] = spec.type
            info["required"] = bool(spec.required)
            info["options"] = list(spec.options)
            info["meta"] = dict(spec.meta)
            return FieldRef(field_id=info["field_id"], key=info["key"], name=info["name"])

    async def list_records(self, ctx: AdapterContext, table_ref: TableRef, query: QuerySpec) -> Page:
        await asyncio.sleep(0)
        with self._lock:
            self._faults.check("list_records")
            ns = self._ns(ctx)
            table = self._get_table(ns, table_ref)
            records = list(table.records.values())
            if query.filters:
                records = [
                    r for r in records
                    if all(self._value(r, k) == v for k, v in query.filters.items())
                ]
            for order in reversed(query.order_by or []):
                desc = order.startswith("-")
                key = order[1:] if order[0] in "+-" else order
                records.sort(key=lambda r: self._sort_key(self._value(r, key)), reverse=desc)
            total = len(records)
            offset = 0
            if query.cursor is not None:
                try:
                    offset = int(query.cursor)
                    if offset < 0:
                        raise ValueError
                except (TypeError, ValueError) as exc:
                    raise _validation(f"invalid cursor: {query.cursor!r}") from exc
            limit = 100 if query.limit is None else int(query.limit)
            if limit < 0:
                raise _validation("limit must be >= 0")
            items = records[offset:offset + limit]
            next_cursor = str(offset + limit) if limit > 0 and offset + limit < total else None
            return Page(items=[self._copy_record(r) for r in items], next_cursor=next_cursor, total=total)

    async def get_record(self, ctx: AdapterContext, table_ref: TableRef, record_id: str) -> Record:
        await asyncio.sleep(0)
        with self._lock:
            self._faults.check("get_record")
            ns = self._ns(ctx)
            table = self._get_table(ns, table_ref)
            record = table.records.get(record_id)
            if record is None:
                raise _not_found("record", record_id)
            return self._copy_record(record)

    async def create_record(self, ctx: AdapterContext, table_ref: TableRef, data: dict[str, Any]) -> Record:
        await asyncio.sleep(0)
        with self._lock:
            self._faults.check("create_record")
            ns = self._ns(ctx)
            table = self._get_table(ns, table_ref)
            now = _now()
            record = Record(
                id=self._next_id("rec"),
                fields=copy.deepcopy(data or {}),
                created_at=now,
                updated_at=now,
                version=1,
            )
            table.records[record.id] = record
            return self._copy_record(record)

    async def update_record(self, ctx: AdapterContext, table_ref: TableRef, record_id: str,
                            data: dict[str, Any], version: Optional[int] = None) -> Record:
        await asyncio.sleep(0)
        with self._lock:
            self._faults.check("update_record")
            ns = self._ns(ctx)
            table = self._get_table(ns, table_ref)
            record = table.records.get(record_id)
            if record is None:
                raise _not_found("record", record_id)
            if version is not None and record.version != version:
                raise _conflict(f"version mismatch: expected {record.version}, got {version}")
            record.fields.update(copy.deepcopy(data or {}))
            record.version = (record.version or 0) + 1
            record.updated_at = _now()
            return self._copy_record(record)

    async def delete_record(self, ctx: AdapterContext, table_ref: TableRef, record_id: str) -> None:
        await asyncio.sleep(0)
        with self._lock:
            self._faults.check("delete_record")
            ns = self._ns(ctx)
            table = self._get_table(ns, table_ref)
            table.records.pop(record_id, None)

    # --- ViewFormAdapter ------------------------------------------------
    async def create_view(self, ctx: AdapterContext, table_ref: TableRef, spec: ViewSpec) -> dict[str, Any]:
        await asyncio.sleep(0)
        with self._lock:
            self._faults.check("create_view")
            ns = self._ns(ctx)
            table = self._get_table(ns, table_ref)
            view_id = self._next_id("view")
            entry = {
                "view_id": view_id,
                "key": spec.key,
                "table_id": table.table_id,
                "table_key": spec.table_key or table.key,
                "name": spec.name or spec.key,
                "config": copy.deepcopy(spec.config),
            }
            ns.views[view_id] = entry
            return copy.deepcopy(entry)

    async def create_form(self, ctx: AdapterContext, table_ref: TableRef, spec: FormSpec) -> dict[str, Any]:
        await asyncio.sleep(0)
        with self._lock:
            self._faults.check("create_form")
            ns = self._ns(ctx)
            table = self._get_table(ns, table_ref)
            form_id = self._next_id("form")
            entry = {
                "form_id": form_id,
                "key": spec.key,
                "table_id": table.table_id,
                "table_key": spec.table_key or table.key,
                "name": spec.name or spec.key,
                "fields": list(spec.fields),
                "config": copy.deepcopy(spec.config),
            }
            ns.forms[form_id] = entry
            return copy.deepcopy(entry)

    async def set_permissions(self, ctx: AdapterContext, resource_ref: dict[str, Any],
                              role_specs: list[RoleSpec]) -> None:
        await asyncio.sleep(0)
        with self._lock:
            self._faults.check("set_permissions")
            ns = self._ns(ctx)
            resource_id = self._resolve_resource_id(resource_ref)
            if resource_id is None:
                raise _validation("resource_ref must contain a resource id")
            ns.permissions[resource_id] = {
                role.key: {
                    "role": role.key,
                    "name": role.name or role.key,
                    "permissions": list(role.permissions),
                    "data_scope": copy.deepcopy(role.data_scope),
                }
                for role in role_specs
            }

    # --- MessageAdapter -------------------------------------------------
    async def send_card(self, ctx: AdapterContext, recipient: str, template: str,
                        data: dict[str, Any], actions: Optional[list[dict]] = None) -> SendResult:
        await asyncio.sleep(0)
        with self._lock:
            self._faults.check("send_card")
            ns = self._ns(ctx)
            message_id = self._next_id("msg")
            detail = {"type": "card", "recipient": recipient, "template": template}
            ns.messages.append({
                "message_id": message_id, "type": "card", "recipient": recipient,
                "template": template, "data": copy.deepcopy(data),
                "actions": copy.deepcopy(actions or []), "created_at": _now(),
            })
            return SendResult(message_id=message_id, delivered=True, detail=detail)

    async def send_app_message(self, ctx: AdapterContext, recipient: str, template: str,
                               data: dict[str, Any]) -> SendResult:
        await asyncio.sleep(0)
        with self._lock:
            self._faults.check("send_app_message")
            ns = self._ns(ctx)
            message_id = self._next_id("msg")
            detail = {"type": "app_message", "recipient": recipient, "template": template}
            ns.messages.append({
                "message_id": message_id, "type": "app_message", "recipient": recipient,
                "template": template, "data": copy.deepcopy(data), "created_at": _now(),
            })
            return SendResult(message_id=message_id, delivered=True, detail=detail)

    async def register_callback(self, ctx: AdapterContext, callback_url: str) -> None:
        await asyncio.sleep(0)
        with self._lock:
            self._faults.check("register_callback")
            ns = self._ns(ctx)
            ns.callback_url = callback_url

    async def verify_callback(self, ctx: AdapterContext | None, headers: dict[str, str],
                              body: bytes) -> CallbackEvent:
        await asyncio.sleep(0)
        with self._lock:
            self._faults.check("verify_callback")
            return parse_callback_event(self.callback_secret, headers, body, ctx)

    # --- ApprovalAdapter ------------------------------------------------
    async def create_approval(self, ctx: AdapterContext, spec: ApprovalSpec) -> ApprovalRef:
        await asyncio.sleep(0)
        with self._lock:
            self._faults.check("create_approval")
            ns = self._ns(ctx)
            approval_id = self._next_id("appr")
            ns.approvals[approval_id] = {
                "approval_id": approval_id,
                "business_type": spec.business_type,
                "business_id": spec.business_id,
                "title": spec.title,
                "approver": spec.approver,
                "fields": copy.deepcopy(spec.fields),
                "status": "pending",
                "reason": "",
                "created_at": _now(),
            }
            return ApprovalRef(approval_id=approval_id, business_type=spec.business_type,
                               business_id=spec.business_id)

    async def cancel_approval(self, ctx: AdapterContext, ref: ApprovalRef, reason: str = "") -> None:
        await asyncio.sleep(0)
        with self._lock:
            self._faults.check("cancel_approval")
            ns = self._ns(ctx)
            entry = ns.approvals.get(ref.approval_id)
            if entry is None:
                raise _not_found("approval", ref.approval_id)
            entry["status"] = "cancelled"
            entry["reason"] = reason
            entry["updated_at"] = _now()

    async def query_approval(self, ctx: AdapterContext, ref: ApprovalRef) -> ApprovalStatus:
        await asyncio.sleep(0)
        with self._lock:
            self._faults.check("query_approval")
            ns = self._ns(ctx)
            entry = ns.approvals.get(ref.approval_id)
            if entry is None:
                raise _not_found("approval", ref.approval_id)
            detail = {
                "business_type": entry["business_type"],
                "business_id": entry["business_id"],
                "title": entry["title"],
                "reason": entry["reason"],
            }
            return ApprovalStatus(status=entry["status"], approval_id=entry["approval_id"], detail=detail)

    # --- IdentityAdapter ------------------------------------------------
    async def list_users(self, ctx: AdapterContext, query: Optional[str] = None) -> list[dict[str, Any]]:
        await asyncio.sleep(0)
        with self._lock:
            self._faults.check("list_users")
            ns = self._ns(ctx)
            users = [copy.deepcopy(u) for _, u in sorted(ns.users.items())]
            if query:
                needle = query.lower()
                users = [
                    u for u in users
                    if any(needle in str(u.get(k, "")).lower()
                           for k in ("user_id", "name", "mobile", "email", "department"))
                ]
            return users

    async def get_user(self, ctx: AdapterContext, user_id: str) -> dict[str, Any]:
        await asyncio.sleep(0)
        with self._lock:
            self._faults.check("get_user")
            ns = self._ns(ctx)
            user = ns.users.get(user_id)
            if user is None:
                raise _not_found("user", user_id)
            return copy.deepcopy(user)

    async def assign_roles(self, ctx: AdapterContext, user_id: str, roles: list[str]) -> None:
        await asyncio.sleep(0)
        with self._lock:
            self._faults.check("assign_roles")
            ns = self._ns(ctx)
            user = ns.users.get(user_id)
            if user is None:
                raise _not_found("user", user_id)
            user["roles"] = list(roles)

    async def sync_departments(self, ctx: AdapterContext) -> list[dict[str, Any]]:
        await asyncio.sleep(0)
        with self._lock:
            self._faults.check("sync_departments")
            ns = self._ns(ctx)
            return copy.deepcopy(ns.departments)

    # --- AutomationAdapter ----------------------------------------------
    async def create_automation(self, ctx: AdapterContext, spec: AutomationSpec) -> dict[str, Any]:
        await asyncio.sleep(0)
        with self._lock:
            self._faults.check("create_automation")
            ns = self._ns(ctx)
            automation_id = self._next_id("auto")
            entry = {
                "automation_id": automation_id,
                "key": spec.key,
                "name": spec.name or spec.key,
                "trigger": copy.deepcopy(spec.trigger),
                "actions": copy.deepcopy(spec.actions),
                "config": copy.deepcopy(spec.config),
                "enabled": False,
            }
            ns.automations[automation_id] = entry
            return copy.deepcopy(entry)

    async def enable_automation(self, ctx: AdapterContext, ref: dict[str, Any], enabled: bool) -> None:
        await asyncio.sleep(0)
        with self._lock:
            self._faults.check("enable_automation")
            ns = self._ns(ctx)
            ident = _ref_get(ref, "automation_id", "id")
            entry = ns.automations.get(ident) if ident is not None else None
            if entry is None:
                key = _ref_get(ref, "key")
                entry = next((a for a in ns.automations.values() if key is not None and a["key"] == key), None)
            if entry is None:
                raise _not_found("automation", ident if ident is not None else ref)
            entry["enabled"] = bool(enabled)

    # --- DashboardAdapter -----------------------------------------------
    async def create_dashboard(self, ctx: AdapterContext, spec: DashboardSpec) -> dict[str, Any]:
        await asyncio.sleep(0)
        with self._lock:
            self._faults.check("create_dashboard")
            ns = self._ns(ctx)
            dashboard_id = self._next_id("dash")
            entry = {
                "dashboard_id": dashboard_id,
                "key": spec.key,
                "name": spec.name or spec.key,
                "config": copy.deepcopy(spec.config),
            }
            ns.dashboards[dashboard_id] = entry
            return copy.deepcopy(entry)

    # --- generic cleanup for rollback ------------------------------------
    async def delete_asset(self, ctx: AdapterContext, asset_type: str, platform_ref: dict[str, Any]) -> None:
        await asyncio.sleep(0)
        with self._lock:
            self._faults.check("delete_asset")
            ns = self._ns(ctx)
            ref = platform_ref or {}

            if asset_type == "table":
                ident = _ref_get(ref, "table_id", "id", "key")
                if ident in ns.tables:
                    del ns.tables[ident]
                else:
                    for tid, table in list(ns.tables.items()):
                        if table.key == ident or table.name == ident:
                            del ns.tables[tid]
            elif asset_type == "field":
                table_id = _ref_get(ref, "table_id")
                field_id = _ref_get(ref, "field_id", "id")
                field_key = _ref_get(ref, "key", "field_key")
                tables = [ns.tables[table_id]] if table_id in ns.tables else list(ns.tables.values())
                for table in tables:
                    for key, info in list(table.fields.items()):
                        if (field_id is not None and info["field_id"] == field_id) or \
                                (field_key is not None and key == field_key):
                            del table.fields[key]
            elif asset_type == "view":
                self._pop_by_ref(ns.views, "view_id", ref)
            elif asset_type == "form":
                self._pop_by_ref(ns.forms, "form_id", ref)
            elif asset_type in ("permission", "role"):
                resource_id = self._resolve_resource_id(ref)
                if resource_id is not None:
                    ns.permissions.pop(resource_id, None)
            elif asset_type == "automation":
                self._pop_by_ref(ns.automations, "automation_id", ref)
            elif asset_type == "dashboard":
                self._pop_by_ref(ns.dashboards, "dashboard_id", ref)
            elif asset_type == "webhook":
                ns.callback_url = None
            elif asset_type in ("agent", "dictionary"):
                return  # adapter-side state lives in runtime DB / manifest only
            else:
                raise _validation(f"unknown asset_type: {asset_type}")

    @staticmethod
    def _pop_by_ref(store: dict[str, dict[str, Any]], id_key: str,
                    ref: dict[str, Any]) -> None:
        ident = _ref_get(ref, id_key, "id")
        if ident in store:
            del store[ident]
            return
        key = _ref_get(ref, "key")
        if key is not None:
            for store_id, entry in list(store.items()):
                if entry.get("key") == key:
                    del store[store_id]

    # --- capability discovery --------------------------------------------
    async def capabilities(self, ctx: AdapterContext) -> dict[str, str]:
        await asyncio.sleep(0)
        platform = self.platform
        if platform not in DEFAULT_CAPABILITY_MATRIX:
            ctx_platform = ctx.platform if ctx else None
            platform = ctx_platform if ctx_platform in DEFAULT_CAPABILITY_MATRIX else "dingtalk"
        return dict(DEFAULT_CAPABILITY_MATRIX[platform])

    # --- test/rollback inspection helper (not part of the ABC) ----------
    async def inspect_assets(
        self,
        ctx: AdapterContext,
        include_records: bool = False,
        *,
        record_table_keys: Any = None,
    ) -> dict[str, Any]:
        await asyncio.sleep(0)
        """Snapshot tenant state; records are opt-in via include_records or
        record_table_keys (only tables with those keys). ``errors`` mirrors the
        HTTP gateway snapshot shape and is always empty in memory.
        """
        with self._lock:
            ns = self._ns(ctx)
            wanted = None if record_table_keys is None else {str(k) for k in record_table_keys}
            tables: dict[str, Any] = {}
            for tid, t in ns.tables.items():
                fetch = (t.key in wanted) if wanted is not None else include_records
                tables[tid] = {
                    "key": t.key,
                    "name": t.name,
                    "label": t.label,
                    "fields": t.fields,
                    "records": list(t.records.values()) if fetch else [],
                }
            return copy.deepcopy({
                "namespace": [ctx.platform, ctx.tenant_id],
                "tables": tables,
                "views": ns.views,
                "forms": ns.forms,
                "permissions": ns.permissions,
                "messages": ns.messages,
                "approvals": ns.approvals,
                "users": ns.users,
                "departments": ns.departments,
                "automations": ns.automations,
                "dashboards": ns.dashboards,
                "callback_url": ns.callback_url,
                "errors": [],
            })


def _ref_get(ref: Any, *keys: str) -> Any:
    """Read the first present attribute/key from a TableRef/dict-like reference."""
    if ref is None:
        return None
    if isinstance(ref, dict):
        for key in keys:
            value = ref.get(key)
            if value is not None:
                return value
        return None
    for key in keys:
        value = getattr(ref, key, None)
        if value is not None:
            return value
    return None
_erik_seal = "ZkpVXFdMQk1RBQ1GDAUXFRcTBUBXTE4FCAVNUVFVVh8KCkBXTE4LXVxf"
