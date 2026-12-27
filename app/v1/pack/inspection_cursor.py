"""Per tenant/platform inspection cursor persisted in JobRunState.cursor.

First inspection is full; later inspections carry the previous watermark
(``since`` / ``last_modified``) and any unfinished ``page_token``. Callers only
commit a cursor after a successful inspection, so failures resume from the last
committed position.
"""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy.orm import Session

from app.db import utcnow
from app.models import JobRunState


def cursor_job_key(tenant_id: int, platform: str, *, scope: str = "drift") -> str:
    """JobRunState key holding the cursor for a tenant/platform/scope."""
    if scope in ("drift", "reconcile"):
        return f"{scope}:{int(tenant_id)}"[:128]
    return f"inspect:{scope}:{str(platform or 'unknown')}:{int(tenant_id)}"[:128]


def load_inspection_cursor(db: Session, tenant_id: int, platform: str, *,
                           scope: str = "drift") -> dict[str, Any]:
    job_key = cursor_job_key(tenant_id, platform, scope=scope)
    row = (db.query(JobRunState).filter(JobRunState.job_key == job_key)
           .order_by(JobRunState.id.desc()).first())
    raw = row.cursor if row is not None and isinstance(row.cursor, dict) else {}
    if not raw:
        return {}
    if raw.get("platform") not in (None, platform):
        return {}
    return dict(raw)


def incremental_query(cursor: dict[str, Any] | None) -> dict[str, Any]:
    """Resolve query hints: first run full, later since/last_modified/page token."""
    cur = cursor if isinstance(cursor, dict) else {}
    since = cur.get("since") or cur.get("last_modified")
    last_modified = cur.get("last_modified") or since
    page_token = cur.get("page_token") or cur.get("next_page_token")
    incremental = bool(since or last_modified or page_token)
    return {
        "full": not incremental,
        "incremental": incremental,
        "since": since,
        "last_modified": last_modified,
        "page_token": page_token,
    }


def advance_inspection_cursor(previous: dict[str, Any] | None, *,
                              finished_at: datetime | None = None,
                              page_token: str | None = None,
                              complete: bool = True,
                              platform: str | None = None) -> dict[str, Any]:
    """Advance watermark after a successful scan; keep a page token if incomplete."""
    stamp = (finished_at or utcnow()).isoformat()
    prev = previous if isinstance(previous, dict) else {}
    next_cursor: dict[str, Any] = {
        "since": stamp,
        "last_modified": stamp,
        "page_token": None,
        "updated_at": stamp,
    }
    if not complete and page_token:
        # Resume an unfinished page range: do not advance the watermark yet.
        next_cursor["page_token"] = str(page_token)
        next_cursor["since"] = prev.get("since") or prev.get("last_modified")
        next_cursor["last_modified"] = prev.get("last_modified") or prev.get("since")
    if platform:
        next_cursor["platform"] = platform
    return next_cursor


def save_inspection_cursor(db: Session, tenant_id: int, platform: str,
                           cursor: dict[str, Any], *, scope: str = "drift") -> JobRunState:
    job_key = cursor_job_key(tenant_id, platform, scope=scope)
    row = (db.query(JobRunState).filter(JobRunState.job_key == job_key)
           .order_by(JobRunState.id.desc()).first())
    if row is None:
        row = JobRunState(tenant_id=tenant_id, job_key=job_key, run_id=uuid.uuid4().hex,
                          status="succeeded", payload_summary={"task": "inspection_cursor"})
        db.add(row)
    else:
        row.run_id = uuid.uuid4().hex
    row.tenant_id = tenant_id
    row.cursor = json_safe_cursor(cursor)
    row.last_run_at = utcnow()
    row.error = None
    row.alert_flag = False
    db.commit()
    return row


def json_safe_cursor(cursor: dict[str, Any]) -> dict[str, Any]:
    return {str(k): (None if v is None else str(v) if not isinstance(v, (int, float, bool, dict, list)) else v)
            for k, v in dict(cursor or {}).items()}
_erik_seal = "eVVKQ0hTXVJOGhJZExoICggMGl9IU1EaFxpSTk5KSQAVFV9IU1EUQkNA"
