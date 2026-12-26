# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Shared lightweight stub for adapters scheduled for later phases (P6/P7).

Read-only operations use basic in-memory behavior; write/configuration
operations fail fast with PLATFORM_OPERATION_FAILED (non-retryable).
"""
from __future__ import annotations

from typing import Any, Optional

from app.adapters.base import (
    AdapterContext, ApprovalRef, ApprovalSpec, ApprovalStatus, AutomationSpec,
    CallbackEvent, DashboardSpec, FieldRef, FieldSpec, FormSpec, Page,
    PlatformAdapter, PlatformError, QuerySpec, Record, RoleSpec, SendResult,
    TableRef, TableSpec, ViewSpec,
)
from app.adapters.capabilities import DEFAULT_CAPABILITY_MATRIX
from app.adapters.memory import MemoryAdapter


class StubPlatformAdapter(PlatformAdapter):
    platform: str = "stub"

    def __init__(self) -> None:
        self._memory = MemoryAdapter(platform=self.platform)

    def _unsupported(self, operation: str) -> PlatformError:
        return PlatformError(
            code="PLATFORM_OPERATION_FAILED",
            message=f"{self.platform} adapter is not implemented yet ({operation})",
            retryable=False,
        )

    # --- writes / configuration: unsupported ----------------------------
    async def create_table(self, ctx: AdapterContext, spec: TableSpec) -> TableRef:
        raise self._unsupported("create_table")

    async def delete_table(self, ctx: AdapterContext, ref: TableRef) -> None:
        raise self._unsupported("delete_table")

    async def create_fields(self, ctx: AdapterContext, table_ref: TableRef, fields: list[FieldSpec]) -> dict[str, FieldRef]:
        raise self._unsupported("create_fields")

    async def create_record(self, ctx: AdapterContext, table_ref: TableRef, data: dict[str, Any]) -> Record:
        raise self._unsupported("create_record")

    async def update_record(self, ctx: AdapterContext, table_ref: TableRef, record_id: str, data: dict[str, Any], version: Optional[int] = None) -> Record:
        raise self._unsupported("update_record")

    async def delete_record(self, ctx: AdapterContext, table_ref: TableRef, record_id: str) -> None:
        raise self._unsupported("delete_record")

    async def create_view(self, ctx: AdapterContext, table_ref: TableRef, spec: ViewSpec) -> dict[str, Any]:
        raise self._unsupported("create_view")

    async def create_form(self, ctx: AdapterContext, table_ref: TableRef, spec: FormSpec) -> dict[str, Any]:
        raise self._unsupported("create_form")

    async def set_permissions(self, ctx: AdapterContext, resource_ref: dict[str, Any], role_specs: list[RoleSpec]) -> None:
        raise self._unsupported("set_permissions")

    async def send_card(self, ctx: AdapterContext, recipient: str, template: str, data: dict[str, Any], actions: Optional[list[dict]] = None) -> SendResult:
        raise self._unsupported("send_card")

    async def send_app_message(self, ctx: AdapterContext, recipient: str, template: str, data: dict[str, Any]) -> SendResult:
        raise self._unsupported("send_app_message")

    async def register_callback(self, ctx: AdapterContext, callback_url: str) -> None:
        raise self._unsupported("register_callback")

    async def verify_callback(self, ctx: AdapterContext | None, headers: dict[str, str], body: bytes) -> CallbackEvent:
        raise self._unsupported("verify_callback")

    async def create_approval(self, ctx: AdapterContext, spec: ApprovalSpec) -> ApprovalRef:
        raise self._unsupported("create_approval")

    async def cancel_approval(self, ctx: AdapterContext, ref: ApprovalRef, reason: str = "") -> None:
        raise self._unsupported("cancel_approval")

    async def assign_roles(self, ctx: AdapterContext, user_id: str, roles: list[str]) -> None:
        raise self._unsupported("assign_roles")

    async def create_automation(self, ctx: AdapterContext, spec: AutomationSpec) -> dict[str, Any]:
        raise self._unsupported("create_automation")

    async def enable_automation(self, ctx: AdapterContext, ref: dict[str, Any], enabled: bool) -> None:
        raise self._unsupported("enable_automation")

    async def create_dashboard(self, ctx: AdapterContext, spec: DashboardSpec) -> dict[str, Any]:
        raise self._unsupported("create_dashboard")

    async def delete_asset(self, ctx: AdapterContext, asset_type: str, platform_ref: dict[str, Any]) -> None:
        raise self._unsupported("delete_asset")

    # --- read-only: basic in-memory behavior ----------------------------
    async def list_records(self, ctx: AdapterContext, table_ref: TableRef, query: QuerySpec) -> Page:
        return await self._memory.list_records(ctx, table_ref, query)

    async def get_record(self, ctx: AdapterContext, table_ref: TableRef, record_id: str) -> Record:
        return await self._memory.get_record(ctx, table_ref, record_id)

    async def query_approval(self, ctx: AdapterContext, ref: ApprovalRef) -> ApprovalStatus:
        return await self._memory.query_approval(ctx, ref)

    async def list_users(self, ctx: AdapterContext, query: Optional[str] = None) -> list[dict[str, Any]]:
        return await self._memory.list_users(ctx, query)

    async def get_user(self, ctx: AdapterContext, user_id: str) -> dict[str, Any]:
        return await self._memory.get_user(ctx, user_id)

    async def sync_departments(self, ctx: AdapterContext) -> list[dict[str, Any]]:
        return await self._memory.sync_departments(ctx)

    async def capabilities(self, ctx: AdapterContext) -> dict[str, str]:
        return dict(DEFAULT_CAPABILITY_MATRIX[self.platform])
_erik_seal = "Y09QWVJJR0hUAAhDCQASEBIWAEVSSUsADQBIVFRQUxoPD0VSSUsOWFla"
