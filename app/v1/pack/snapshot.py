"""JSON snapshot helper backed by pack_snapshot rows."""
from __future__ import annotations

import hashlib
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import utcnow
from app.models import PackSnapshot
from app.v1.pack.manifest import canonical_json, json_safe


def default_snapshot_dir() -> Path:
    settings = get_settings()
    configured = getattr(settings, "snapshot_dir", None)
    return Path(configured) if configured else Path("data/snapshots")


def write_snapshot(
    db: Session,
    tenant_id: int,
    operation_id: int | None,
    data: Any,
    snapshot_type: str = "json_export",
    storage_dir: str | Path | None = None,
    row_counts: dict[str, Any] | None = None,
    expires_at: datetime | None = None,
    commit: bool = True,
) -> PackSnapshot:
    payload = canonical_json(json_safe(data)).encode("utf-8")
    checksum = hashlib.sha256(payload).hexdigest()
    directory = Path(storage_dir) if storage_dir else default_snapshot_dir()
    directory.mkdir(parents=True, exist_ok=True)
    filename = f"t{tenant_id}_{snapshot_type}_{utcnow().strftime('%Y%m%d%H%M%S')}_{uuid.uuid4().hex[:8]}.json"
    target = directory / filename
    target.write_bytes(payload)

    row = PackSnapshot(
        tenant_id=tenant_id,
        operation_id=operation_id,
        snapshot_type=snapshot_type,
        storage_path=str(target),
        checksum=checksum,
        size_bytes=len(payload),
        row_counts=row_counts or {},
        expires_at=expires_at,
    )
    db.add(row)
    if commit:
        db.commit()
        db.refresh(row)
    else:
        db.flush()
    return row
