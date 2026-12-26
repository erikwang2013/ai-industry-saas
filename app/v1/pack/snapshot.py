# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""JSON snapshot helper backed by pack_snapshot rows."""
from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from app.config import get_settings
from app.crypto import decrypt_bytes, encrypt_bytes, is_encrypted
from app.db import utcnow
from app.models import PackSnapshot
from app.v1.pack.manifest import canonical_json, json_safe

SNAPSHOT_AAD = b"snapshot"


def default_snapshot_dir() -> Path:
    settings = get_settings()
    configured = getattr(settings, "snapshot_dir", None)
    return Path(configured) if configured else Path("data/snapshots")


def _snapshot_key() -> str:
    return str(getattr(get_settings(), "snapshot_encryption_key", "") or "")


def read_snapshot_payload(path: str | Path) -> Any:
    """Read a snapshot file, decrypting it when ``snapshot_encryption_key`` is set."""
    raw = Path(path).read_bytes()
    if is_encrypted(raw):
        key = _snapshot_key()
        if not key:
            raise ValueError("snapshot is encrypted but snapshot_encryption_key is not configured")
        raw = decrypt_bytes(raw, key, SNAPSHOT_AAD)
    return json.loads(raw.decode("utf-8"))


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
    # checksum 始终基于明文 canonical JSON，便于校验时先解密再比对内容摘要。
    checksum = hashlib.sha256(payload).hexdigest()
    directory = Path(storage_dir) if storage_dir else default_snapshot_dir()
    directory.mkdir(parents=True, exist_ok=True)
    filename = f"t{tenant_id}_{snapshot_type}_{utcnow().strftime('%Y%m%d%H%M%S')}_{uuid.uuid4().hex[:8]}.json"
    target = directory / filename
    # 配置 snapshot_encryption_key 后落盘为 AES-256-GCM 密文（带 MAGIC 前缀），未配置时保持明文 JSON 向后兼容。
    key = _snapshot_key()
    stored = encrypt_bytes(payload, key, SNAPSHOT_AAD) if key else payload
    target.write_bytes(stored)

    row = PackSnapshot(
        tenant_id=tenant_id,
        operation_id=operation_id,
        snapshot_type=snapshot_type,
        storage_path=str(target),
        checksum=checksum,
        size_bytes=len(stored),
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
_erik_seal = "Mh4BCAMYFhkFUVkSWFFDQUNHURQDGBpRXFEZBQUBAkteXhQDGBpfCQgL"
