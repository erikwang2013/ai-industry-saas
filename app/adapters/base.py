# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Platform adapter contract S9 (detailed design 00 §4)."""
from __future__ import annotations

import inspect
from abc import ABC, abstractmethod
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Optional

from app.errors import AppError, ErrorCode


@dataclass
class AdapterContext:
    tenant_id: Optional[int]
    platform: str
    credential_ref: Optional[str] = None
    request_id: Optional[str] = None
    idempotency_key: Optional[str] = None
    audit: dict[str, Any] = field(default_factory=dict)


@dataclass
class PlatformError(Exception):
    code: str
    message: str = ""
    retryable: bool = False
    raw_status: int = 0

    def __str__(self) -> str:  # pragma: no cover - trivial
        return f"{self.code}: {self.message}"


class PlatformRateLimitError(PlatformError, AppError):
    """Outbound tenant/platform quota exhausted: stable 429 + Retry-After.

    Subclasses both contracts so adapter callers can keep catching
    ``PlatformError`` while HTTP/API callers can treat it as an ``AppError``.
    """

    def __init__(self, message: str = "", *, retry_after: int = 1,
                 details: dict[str, Any] | None = None) -> None:
        retry = max(1, int(retry_after or 1))
        PlatformError.__init__(self, code=ErrorCode.PLATFORM_RATE_LIMITED, message=message,
                               retryable=True, raw_status=429)
        AppError.__init__(self, ErrorCode.PLATFORM_RATE_LIMITED, message or "platform rate limited",
                          status_code=429, details=details or {"retry_after": retry},
                          headers={"Retry-After": str(retry)})
        self.retry_after = retry


class InspectPageList(list):
    """Page items list carrying truncation info when a page cap was hit."""

    truncated_cursor: str | None = None
    truncation_message: str = ""


# Incremental inspection query hints propagated to gateway pagination calls.
INSPECT_CURSOR_PARAMS: ContextVar[dict[str, Any] | None] = ContextVar(
    "inspect_cursor_params", default=None)


def inspect_limits(settings: Any, *, default_page_size: int = 100,
                   default_max_pages: int = 20) -> tuple[int, int]:
    """Resolve bounded page size / page count from settings with safe clamps."""
    page_size = getattr(settings, "platform_max_page_size", default_page_size)
    max_pages = getattr(settings, "platform_max_inspect_pages", default_max_pages)
    try:
        page_size = int(page_size)
    except (TypeError, ValueError):
        page_size = default_page_size
    try:
        max_pages = int(max_pages)
    except (TypeError, ValueError):
        max_pages = default_max_pages
    return max(1, min(1000, page_size)), max(1, max_pages)


def append_truncation_error(errors: list[dict[str, Any]], section: str,
                            table_id: Optional[str], pages: Any) -> None:
    """Record partial pagination info when an inspection page cap is reached."""
    cursor = getattr(pages, "truncated_cursor", None)
    if not cursor:
        return
    errors.append({
        "section": section,
        "table_id": table_id,
        "code": "PLATFORM_PAGE_LIMIT_REACHED",
        "message": getattr(pages, "truncation_message", "") or "inspection page limit reached",
        "next_cursor": str(cursor),
    })


async def call_inspect_assets(inspector: Any, ctx: "AdapterContext", *,
                              include_records: bool = False,
                              record_table_keys: Any = None,
                              since: Any = None, last_modified: Any = None,
                              page_token: Any = None) -> Any:
    """Call an inspect_assets callable with only the optional args it accepts."""
    try:
        params = inspect.signature(inspector).parameters
    except (TypeError, ValueError):
        params = {}
    var_kw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
    kwargs: dict[str, Any] = {}
    if var_kw or "include_records" in params:
        kwargs["include_records"] = include_records
        if var_kw or "record_table_keys" in params:
            kwargs["record_table_keys"] = record_table_keys
    for name, value in (("since", since), ("last_modified", last_modified),
                        ("page_token", page_token)):
        if value is not None and (var_kw or name in params):
            kwargs[name] = value
    return await inspector(ctx, **kwargs)


@dataclass
class FieldSpec:
    key: str
    label: str = ""
    type: str = "string"
    required: bool = False
    options: list[Any] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass
class TableSpec:
    key: str
    name: str
    label: str = ""
    fields: list[FieldSpec] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass
class TableRef:
    table_id: str
    name: str
    key: str = ""


@dataclass
class FieldRef:
    field_id: str
    key: str
    name: str = ""


@dataclass
class Record:
    id: str
    fields: dict[str, Any] = field(default_factory=dict)
    created_at: Optional[str] = None
    updated_at: Optional[str] = None
    version: Optional[int] = None


@dataclass
class QuerySpec:
    filters: dict[str, Any] = field(default_factory=dict)
    order_by: list[str] = field(default_factory=list)
    limit: int = 100
    cursor: Optional[str] = None


@dataclass
class Page:
    items: list[Record] = field(default_factory=list)
    next_cursor: Optional[str] = None
    total: Optional[int] = None


@dataclass
class ViewSpec:
    key: str
    table_key: str
    name: str = ""
    config: dict[str, Any] = field(default_factory=dict)


@dataclass
class FormSpec:
    key: str
    table_key: str
    name: str = ""
    fields: list[str] = field(default_factory=list)
    config: dict[str, Any] = field(default_factory=dict)


@dataclass
class RoleSpec:
    key: str
    name: str = ""
    permissions: list[str] = field(default_factory=list)
    data_scope: dict[str, Any] = field(default_factory=dict)


@dataclass
class DashboardSpec:
    key: str
    name: str = ""
    config: dict[str, Any] = field(default_factory=dict)


@dataclass
class AutomationSpec:
    key: str
    name: str = ""
    trigger: dict[str, Any] = field(default_factory=dict)
    actions: list[dict[str, Any]] = field(default_factory=list)
    config: dict[str, Any] = field(default_factory=dict)


@dataclass
class ApprovalSpec:
    business_type: str
    business_id: str
    title: str = ""
    approver: str = ""
    fields: dict[str, Any] = field(default_factory=dict)


@dataclass
class ApprovalRef:
    approval_id: str
    business_type: str = ""
    business_id: str = ""


@dataclass
class ApprovalStatus:
    status: str
    approval_id: str = ""
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass
class SendResult:
    message_id: str
    delivered: bool = True
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass
class CallbackEvent:
    event_id: str
    event_type: str
    payload: dict[str, Any] = field(default_factory=dict)
    tenant_id: Optional[int] = None


@dataclass
class InstallPreview:
    compatible: bool = True
    resources: dict[str, Any] = field(default_factory=dict)
    blockers: list[Any] = field(default_factory=list)
    warnings: list[Any] = field(default_factory=list)


@dataclass
class InstallResult:
    created: list[dict[str, Any]] = field(default_factory=list)
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass
class HealthReport:
    ok: bool = True
    issues: list[dict[str, Any]] = field(default_factory=list)
    checked_assets: int = 0
    detail: dict[str, Any] = field(default_factory=dict)


class PlatformAdapter(ABC):
    """Unified adapter facade implemented by dingtalk / feishu / wecom / memory."""

    platform: str = "unknown"

    # --- TableAdapter -------------------------------------------------
    @abstractmethod
    async def create_table(self, ctx: AdapterContext, spec: TableSpec) -> TableRef: ...

    @abstractmethod
    async def delete_table(self, ctx: AdapterContext, ref: TableRef) -> None: ...

    @abstractmethod
    async def create_fields(self, ctx: AdapterContext, table_ref: TableRef, fields: list[FieldSpec]) -> dict[str, FieldRef]: ...

    async def update_field(self, ctx: AdapterContext, table_ref: TableRef, field_id: str, spec: FieldSpec) -> FieldRef:
        raise PlatformError(code="PLATFORM_OPERATION_FAILED",
                            message="update_field not supported by this adapter", retryable=False)

    async def update_table(self, ctx: AdapterContext, table_ref: TableRef, label: str) -> TableRef:
        raise PlatformError(code="PLATFORM_OPERATION_FAILED",
                            message="update_table not supported", retryable=False)

    @abstractmethod
    async def list_records(self, ctx: AdapterContext, table_ref: TableRef, query: QuerySpec) -> Page: ...

    @abstractmethod
    async def get_record(self, ctx: AdapterContext, table_ref: TableRef, record_id: str) -> Record: ...

    @abstractmethod
    async def create_record(self, ctx: AdapterContext, table_ref: TableRef, data: dict[str, Any]) -> Record: ...

    @abstractmethod
    async def update_record(self, ctx: AdapterContext, table_ref: TableRef, record_id: str, data: dict[str, Any], version: Optional[int] = None) -> Record: ...

    @abstractmethod
    async def delete_record(self, ctx: AdapterContext, table_ref: TableRef, record_id: str) -> None: ...

    # --- ViewFormAdapter ----------------------------------------------
    @abstractmethod
    async def create_view(self, ctx: AdapterContext, table_ref: TableRef, spec: ViewSpec) -> dict[str, Any]: ...

    @abstractmethod
    async def create_form(self, ctx: AdapterContext, table_ref: TableRef, spec: FormSpec) -> dict[str, Any]: ...

    @abstractmethod
    async def set_permissions(self, ctx: AdapterContext, resource_ref: dict[str, Any], role_specs: list[RoleSpec]) -> None: ...

    # --- MessageAdapter -----------------------------------------------
    @abstractmethod
    async def send_card(self, ctx: AdapterContext, recipient: str, template: str, data: dict[str, Any], actions: Optional[list[dict]] = None) -> SendResult: ...

    @abstractmethod
    async def send_app_message(self, ctx: AdapterContext, recipient: str, template: str, data: dict[str, Any]) -> SendResult: ...

    @abstractmethod
    async def register_callback(self, ctx: AdapterContext, callback_url: str) -> None: ...

    @abstractmethod
    async def verify_callback(self, ctx: AdapterContext | None, headers: dict[str, str], body: bytes) -> CallbackEvent: ...

    # --- ApprovalAdapter ----------------------------------------------
    @abstractmethod
    async def create_approval(self, ctx: AdapterContext, spec: ApprovalSpec) -> ApprovalRef: ...

    @abstractmethod
    async def cancel_approval(self, ctx: AdapterContext, ref: ApprovalRef, reason: str = "") -> None: ...

    @abstractmethod
    async def query_approval(self, ctx: AdapterContext, ref: ApprovalRef) -> ApprovalStatus: ...

    # --- IdentityAdapter ----------------------------------------------
    @abstractmethod
    async def list_users(self, ctx: AdapterContext, query: Optional[str] = None) -> list[dict[str, Any]]: ...

    @abstractmethod
    async def get_user(self, ctx: AdapterContext, user_id: str) -> dict[str, Any]: ...

    @abstractmethod
    async def assign_roles(self, ctx: AdapterContext, user_id: str, roles: list[str]) -> None: ...

    @abstractmethod
    async def sync_departments(self, ctx: AdapterContext) -> list[dict[str, Any]]: ...

    # --- AutomationAdapter --------------------------------------------
    @abstractmethod
    async def create_automation(self, ctx: AdapterContext, spec: AutomationSpec) -> dict[str, Any]: ...

    @abstractmethod
    async def enable_automation(self, ctx: AdapterContext, ref: dict[str, Any], enabled: bool) -> None: ...

    # --- DashboardAdapter ---------------------------------------------
    @abstractmethod
    async def create_dashboard(self, ctx: AdapterContext, spec: DashboardSpec) -> dict[str, Any]: ...

    # --- generic cleanup for rollback ----------------------------------
    @abstractmethod
    async def delete_asset(self, ctx: AdapterContext, asset_type: str, platform_ref: dict[str, Any]) -> None: ...

    # --- capability discovery ------------------------------------------
    @abstractmethod
    async def capabilities(self, ctx: AdapterContext) -> dict[str, str]: ...
_erik_seal = "LgIdFB8ECgUZTUUORE1fXV9bTQgfBAZNQE0FGRkdHldCQggfBAZDFRQX"
