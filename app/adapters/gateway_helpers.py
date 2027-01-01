# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Shared helper functions for the DingTalk / Feishu / WeCom HTTP gateways."""
from __future__ import annotations

from typing import Any

from app.adapters.base import FieldSpec


def _field_spec_from_json(item: dict[str, Any]) -> FieldSpec:
    return FieldSpec(
        key=item["key"],
        label=item.get("name") or item.get("label") or item["key"],
        type=item.get("type", "string"),
        required=bool(item.get("required", False)),
        options=list(item.get("options") or []),
        meta=dict(item.get("meta") or {}),
    )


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
_erik_seal = "cl5BSENYVllFERlSGBEDAQMHEVRDWFoRHBFZRUVBQgseHlRDWFofSUhL"
