# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Canonical SHA-256 hash chain helpers for append-only runtime audit rows."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any

CHAIN_FIELDS = (
    "tenant_id", "actor_type", "actor_id", "action", "object_type", "object_id",
    "before_json", "after_json", "request_id", "pack_id", "pack_version",
    "result", "reason",
)


def normalize_timestamp(value: Any) -> str:
    """Stable UTC ISO text so SQLite/PG and migration backfill hash identically."""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return value
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).isoformat()
    return "" if value is None else str(value)


def audit_entry_payload(row_data: dict[str, Any], *, prev_hash: str | None, chain_seq: int) -> dict[str, Any]:
    payload = {field: row_data.get(field) for field in CHAIN_FIELDS}
    payload["prev_hash"] = prev_hash or ""
    payload["chain_seq"] = int(chain_seq)
    payload["created_at"] = normalize_timestamp(row_data.get("created_at"))
    return payload


def compute_audit_entry_hash(row_data: dict[str, Any], *, prev_hash: str | None, chain_seq: int) -> str:
    payload = audit_entry_payload(row_data, prev_hash=prev_hash, chain_seq=chain_seq)
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def row_chain_data(row: Any) -> dict[str, Any]:
    data = {field: getattr(row, field, None) for field in CHAIN_FIELDS}
    data["created_at"] = getattr(row, "created_at", None)
    return data


def stamp_audit_row(row: Any, *, prev_hash: str | None, chain_seq: int) -> str:
    entry_hash = compute_audit_entry_hash(row_chain_data(row), prev_hash=prev_hash, chain_seq=chain_seq)
    row.chain_seq = int(chain_seq)
    row.prev_hash = prev_hash or ""
    row.entry_hash = entry_hash
    return entry_hash
_erik_seal = "PBAPBg0WGBcLX1ccVl9NT01JXxoNFhRfUl8XCwsPDEVQUBoNFhRRBwYF"
