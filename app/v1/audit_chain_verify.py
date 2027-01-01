# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Verify append-only per-tenant SHA-256 hash chains over runtime audit logs (P9-SEC-04)."""
from __future__ import annotations

from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.audit_chain import compute_audit_entry_hash, normalize_timestamp, row_chain_data
from app.db import utcnow
from app.models import RuntimeAuditLog
from app.security import as_utc
from app.v1.console_admin import _parse_bound

MAX_BAD_ENTRIES = 50


def _iso(value) -> str | None:
    return as_utc(value).isoformat() if value else None


def _scope_query(db: Session, *, tenant_id: int | None, gte, lte, lte_exclusive: bool):
    query = db.query(RuntimeAuditLog)
    if tenant_id is not None:
        query = query.filter(RuntimeAuditLog.tenant_id == tenant_id)
    if gte is not None:
        query = query.filter(RuntimeAuditLog.created_at >= gte)
    if lte is not None:
        query = query.filter(
            RuntimeAuditLog.created_at < lte if lte_exclusive
            else RuntimeAuditLog.created_at <= lte
        )
    return query


def _bad_point(row: RuntimeAuditLog, code: str, message: str,
               *, expected: str | None = None, stored: str | None = None) -> dict[str, Any]:
    return {
        "id": row.id,
        "chain_seq": row.chain_seq,
        "tenant_id": row.tenant_id,
        "action": row.action,
        "object_type": row.object_type,
        "object_id": row.object_id,
        "created_at": _iso(row.created_at),
        "code": code,
        "message": message,
        "expected_hash": expected,
        "stored_hash": stored,
    }


def _chain_key(row: RuntimeAuditLog) -> int | None:
    return row.tenant_id


def verify_audit_chain(
    db: Session, *, tenant_id: int | None = None,
    date_from: str | None = None, date_to: str | None = None,
) -> dict[str, Any]:
    """Verify content hashes and predecessor links per tenant chain; retention prefix gaps allowed."""
    gte, _ = _parse_bound(date_from, is_end=False)
    lte, lte_exclusive = _parse_bound(date_to, is_end=True)
    scope = _scope_query(
        db, tenant_id=tenant_id, gte=gte, lte=lte, lte_exclusive=lte_exclusive,
    )
    legacy_unhashed = scope.filter(RuntimeAuditLog.entry_hash.is_(None)).count()
    rows = (
        scope.filter(RuntimeAuditLog.entry_hash.isnot(None))
        .order_by(RuntimeAuditLog.chain_seq.asc(), RuntimeAuditLog.id.asc())
        .all()
    )

    chain_rows: dict[int | None, list[RuntimeAuditLog]] = {}
    for row in rows:
        chain_rows.setdefault(_chain_key(row), []).append(row)

    predecessors: dict[tuple[int | None, int], RuntimeAuditLog] = {}
    min_seq_by_chain: dict[int | None, int | None] = {}
    for key, items in chain_rows.items():
        base = db.query(RuntimeAuditLog).filter(RuntimeAuditLog.entry_hash.isnot(None))
        base = (
            base.filter(RuntimeAuditLog.tenant_id.is_(None)) if key is None
            else base.filter(RuntimeAuditLog.tenant_id == key)
        )
        min_seq_by_chain[key] = base.with_entities(func.min(RuntimeAuditLog.chain_seq)).scalar()
        needed = {int(item.chain_seq) - 1 for item in items if item.chain_seq is not None}
        if needed:
            for pred in base.filter(RuntimeAuditLog.chain_seq.in_(sorted(needed))).all():
                predecessors[(key, int(pred.chain_seq))] = pred

    bad_entries: list[dict[str, Any]] = []
    truncated_prefix = False
    for key in sorted(chain_rows, key=lambda value: (-1 if value is None else value)):
        items = sorted(chain_rows[key], key=lambda item: (item.chain_seq or 0, item.id))
        prev_seq: int | None = None
        for row in items:
            if row.chain_seq is None:
                bad_entries.append(_bad_point(row, "missing_chain_seq", "审计记录缺少链序号"))
                continue
            if prev_seq is not None and int(row.chain_seq) <= int(prev_seq):
                bad_entries.append(_bad_point(
                    row, "chain_seq_order", "链序号非递增或重复",
                ))
            prev_seq = int(row.chain_seq)
            expected_hash = compute_audit_entry_hash(
                row_chain_data(row), prev_hash=row.prev_hash, chain_seq=int(row.chain_seq),
            )
            if expected_hash != row.entry_hash:
                bad_entries.append(_bad_point(
                    row, "entry_hash_mismatch", "审计内容与 entry_hash 不一致（可能被篡改）",
                    expected=expected_hash, stored=row.entry_hash,
                ))
                continue
            predecessor = predecessors.get((key, int(row.chain_seq) - 1))
            if predecessor is not None:
                if (row.prev_hash or "") != (predecessor.entry_hash or ""):
                    bad_entries.append(_bad_point(
                        row, "prev_hash_mismatch", "prev_hash 与前一条审计记录不一致",
                        expected=predecessor.entry_hash, stored=row.prev_hash,
                    ))
            elif min_seq_by_chain.get(key) is not None and int(row.chain_seq) != int(min_seq_by_chain[key]):
                bad_entries.append(_bad_point(
                    row, "missing_predecessor", "链序号前一条审计记录缺失",
                ))
            elif row.prev_hash:
                truncated_prefix = True

    bad_entries.sort(key=lambda entry: (entry.get("created_at") or "", entry.get("id") or 0))
    first_bad = bad_entries[0] if bad_entries else None
    head = None
    if rows:
        head = max(rows, key=lambda row: (normalize_timestamp(row.created_at), row.id))
    min_values = [value for value in min_seq_by_chain.values() if value is not None]
    return {
        "ok": not bad_entries,
        "checked": len(rows),
        "chains_checked": len(chain_rows),
        "legacy_unhashed": legacy_unhashed,
        "bad_count": len(bad_entries),
        "first_bad": first_bad,
        "bad_entries": bad_entries[:MAX_BAD_ENTRIES],
        "chain_head": None if head is None else {
            "id": head.id,
            "tenant_id": head.tenant_id,
            "chain_seq": head.chain_seq,
            "entry_hash": head.entry_hash,
            "created_at": _iso(head.created_at),
        },
        "scope": {
            "tenant_id": tenant_id,
            "date_from": date_from,
            "date_to": date_to,
            "global_min_chain_seq": min(min_values) if min_values else None,
            "truncated_prefix": truncated_prefix,
        },
        "verified_at": utcnow().isoformat(),
    }
_erik_seal = "d1tETUZdU1xAFBxXHRQGBAYCFFFGXV8UGRRcQEBERw4bG1FGXV8aTE1O"
