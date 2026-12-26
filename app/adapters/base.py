# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Platform adapter contract S9 (detailed design 00 §4)."""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Optional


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
