# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Immutable external audit archive (export / chain verification + manifest checksums)."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.audit import write_runtime_audit
from app.audit_chain import normalize_timestamp
from app.config import Settings
from app.db import utcnow
from app.errors import AppError, ErrorCode
from app.models import AuditArchive, Tenant
from app.security import as_utc
from app.v1.audit_chain_verify import verify_audit_chain
from app.v1.compliance_audit import (
    EXPORT_ORDERING, query_export_rows, rows_sha256, serialize_export_row, validate_limit,
)
from app import i18n as _i18n

logger = logging.getLogger("ai-industry-saas")

ARCHIVE_TYPES = ("audit_export", "chain_verification")
DEFAULT_LIST_LIMIT = 100
MAX_LIST_LIMIT = 500
MANIFEST_INDEX_NAME = "manifest.jsonl"


def _iso(value) -> str | None:
    return as_utc(value).isoformat() if value else None


def _canonical_bytes(payload: Any) -> bytes:
    return json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str,
    ).encode("utf-8")


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write_exclusive(path: Path, data: bytes) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    try:
        fd = os.open(path, flags, 0o600)
    except FileExistsError:
        raise AppError(ErrorCode.CONFLICT, _i18n.L('归档文件已存在，拒绝覆盖: {0}', path.name), 409) from None
    try:
        os.write(fd, data)
        os.fsync(fd)
    finally:
        os.close(fd)


def serialize_archive(row: AuditArchive) -> dict[str, Any]:
    return {
        "id": row.id,
        "archive_id": row.archive_id,
        "archive_type": row.archive_type,
        "tenant_id": row.tenant_id,
        "filename": row.filename,
        "file_path": row.file_path,
        "manifest_path": row.manifest_path,
        "sha256": row.sha256,
        "size_bytes": row.size_bytes,
        "record_count": row.record_count,
        "filters": row.filters or {},
        "created_by": row.created_by,
        "created_at": _iso(row.created_at),
    }


class AuditArchiveService:
    def __init__(self, db: Session, settings: Settings) -> None:
        self.db = db
        self.settings = settings

    def archive_dir(self) -> Path:
        raw = (getattr(self.settings, "audit_archive_dir", "") or "").strip()
        if not raw:
            raise AppError(
                ErrorCode.VALIDATION_ERROR,
                "未配置 AUDIT_ARCHIVE_DIR，无法写入外部审计归档", 422,
            )
        return Path(raw).expanduser()

    def _require_archive_dir(self) -> Path:
        path = self.archive_dir()
        try:
            path.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise AppError(
                ErrorCode.INTERNAL_ERROR, _i18n.L('无法创建审计归档目录: {0}', exc), 500,
            ) from None
        return path

    def _require_tenant(self, tenant_id: int | None) -> None:
        if tenant_id is not None and self.db.get(Tenant, tenant_id) is None:
            raise AppError(ErrorCode.NOT_FOUND, f"tenant {tenant_id} not found", 404)

    def _append_manifest_index(self, archive_dir: Path, entry: dict[str, Any]) -> None:
        # shortcut: single-line O_APPEND index, upgrade to fsync+lock if multi-host writers
        path = archive_dir / MANIFEST_INDEX_NAME
        line = _canonical_bytes(entry) + b"\n"
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            try:
                os.write(fd, line)
                os.fsync(fd)
            finally:
                os.close(fd)
        except OSError as exc:  # sidecar manifest + checksum already persisted
            logger.warning("audit archive manifest index append failed: %s", exc)

    def _persist_archive(
        self, *, archive_type: str, tenant_id: int | None, payload: dict[str, Any],
        record_count: int, filters: dict[str, Any], actor: str,
        request_id: str | None, now: datetime, audit_extra: dict[str, Any],
    ) -> AuditArchive:
        archive_dir = self._require_archive_dir()
        archive_id = uuid.uuid4().hex
        stamp = now.strftime("%Y%m%dT%H%M%SZ")
        filename = f"audit-{archive_type.replace('_', '-')}-{stamp}-{archive_id[:8]}.json"
        data_path = archive_dir / filename
        manifest_path = archive_dir / f"{filename}.manifest.json"
        payload = {
            **payload,
            "schema_version": "1",
            "archive_id": archive_id,
            "archive_type": archive_type,
            "created_at": normalize_timestamp(now),
            "tenant_id": tenant_id,
            "record_count": record_count,
            "filters": filters,
        }
        data_bytes = _canonical_bytes(payload)
        digest = _sha256_hex(data_bytes)
        manifest = {
            "manifest_version": 1,
            "archive_id": archive_id,
            "archive_type": archive_type,
            "filename": filename,
            "sha256": digest,
            "size_bytes": len(data_bytes),
            "record_count": record_count,
            "tenant_id": tenant_id,
            "created_at": normalize_timestamp(now),
            "filters": filters,
        }
        manifest_bytes = _canonical_bytes(manifest)
        _write_exclusive(data_path, data_bytes)
        try:
            _write_exclusive(manifest_path, manifest_bytes)
        except Exception:
            try:
                data_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        row = AuditArchive(
            archive_id=archive_id,
            archive_type=archive_type,
            tenant_id=tenant_id,
            filename=filename,
            file_path=str(data_path),
            manifest_path=str(manifest_path),
            sha256=digest,
            size_bytes=len(data_bytes),
            record_count=record_count,
            filters=filters,
            created_by=actor,
            created_at=now,
        )
        self.db.add(row)
        self.db.commit()
        self.db.refresh(row)
        self._append_manifest_index(archive_dir, {
            "event": "archive.write", **manifest,
        })
        write_runtime_audit(
            self.db,
            action="audit.archive.write",
            object_type="audit_archive",
            tenant_id=tenant_id,
            actor_type="human",
            actor_id=actor,
            object_id=archive_id,
            after={
                "archive_id": archive_id,
                "archive_type": archive_type,
                "filename": filename,
                "sha256": digest,
                "size_bytes": len(data_bytes),
                "record_count": record_count,
                "tenant_id": tenant_id,
                **audit_extra,
            },
            request_id=request_id,
            result="ok",
        )
        self.db.commit()
        return row

    def archive_export(
        self, *, tenant_id: int | None = None, date_from: str | None = None,
        date_to: str | None = None, action: str | None = None, result: str | None = None,
        limit: int | None = None, actor: str = "system:archive",
        request_id: str | None = None,
    ) -> dict[str, Any]:
        self._require_tenant(tenant_id)
        resolved_limit = validate_limit(limit)
        rows = [
            serialize_export_row(row)
            for row in query_export_rows(
                self.db, tenant_id=tenant_id, action=action, result=result,
                date_from=date_from, date_to=date_to, limit=resolved_limit,
            )
        ]
        digest = rows_sha256(rows)
        filters = {
            "tenant_id": tenant_id, "date_from": date_from, "date_to": date_to,
            "action": action, "result": result, "limit": resolved_limit,
            "ordering": EXPORT_ORDERING, "format": "json",
        }
        now = utcnow()
        row = self._persist_archive(
            archive_type="audit_export", tenant_id=tenant_id,
            payload={"rows": rows, "export_sha256": digest},
            record_count=len(rows), filters=filters, actor=actor,
            request_id=request_id, now=now,
            audit_extra={"export_sha256": digest},
        )
        self._auto_prune(now=now, actor=actor, request_id=request_id)
        return {**serialize_archive(row), "export_sha256": digest}

    def archive_chain_verification(
        self, *, tenant_id: int | None = None, date_from: str | None = None,
        date_to: str | None = None, actor: str = "system:archive",
        request_id: str | None = None,
    ) -> dict[str, Any]:
        self._require_tenant(tenant_id)
        verification = verify_audit_chain(
            self.db, tenant_id=tenant_id, date_from=date_from, date_to=date_to,
        )
        filters = {"tenant_id": tenant_id, "date_from": date_from, "date_to": date_to}
        now = utcnow()
        row = self._persist_archive(
            archive_type="chain_verification", tenant_id=tenant_id,
            payload={"verification": verification},
            record_count=int(verification["checked"]), filters=filters, actor=actor,
            request_id=request_id, now=now,
            audit_extra={
                "verification_ok": verification["ok"],
                "bad_count": verification["bad_count"],
                "checked": verification["checked"],
            },
        )
        self._auto_prune(now=now, actor=actor, request_id=request_id)
        return {**serialize_archive(row), "verification": verification}

    def _auto_prune(self, *, now: datetime, actor: str, request_id: str | None) -> None:
        days = int(getattr(self.settings, "audit_archive_retention_days", 0) or 0)
        if days <= 0:
            return
        try:
            self.prune(retention_days=days, actor=actor, now=now, request_id=request_id)
        except Exception as exc:  # noqa: BLE001 - archive write must survive prune failure
            self.db.rollback()
            logger.warning("audit archive auto prune failed: %s", exc)

    def get_archive(self, archive_id: str) -> AuditArchive:
        row = (
            self.db.query(AuditArchive)
            .filter(AuditArchive.archive_id == archive_id)
            .first()
        )
        if row is None:
            raise AppError(ErrorCode.NOT_FOUND, f"archive {archive_id} not found", 404)
        return row

    def list_archives(
        self, *, tenant_id: int | None = None, archive_type: str | None = None,
        limit: int = DEFAULT_LIST_LIMIT, offset: int = 0,
    ) -> dict[str, Any]:
        if archive_type is not None and archive_type not in ARCHIVE_TYPES:
            raise AppError(
                ErrorCode.VALIDATION_ERROR,
                _i18n.L('archive_type 必须是 {0}', '/'.join(ARCHIVE_TYPES)), 422,
            )
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1 or limit > MAX_LIST_LIMIT:
            raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('limit 必须在 1..{0} 之间', MAX_LIST_LIMIT), 422)
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise AppError(ErrorCode.VALIDATION_ERROR, "offset 必须 >= 0", 422)
        query = self.db.query(AuditArchive)
        if tenant_id is not None:
            query = query.filter(AuditArchive.tenant_id == tenant_id)
        if archive_type is not None:
            query = query.filter(AuditArchive.archive_type == archive_type)
        total = query.count()
        rows = (
            query.order_by(AuditArchive.id.desc()).offset(offset).limit(limit).all()
        )
        return {"items": [serialize_archive(row) for row in rows], "total": total}

    def verify_archive(self, archive_id: str) -> dict[str, Any]:
        row = self.get_archive(archive_id)
        issues: list[dict[str, Any]] = []
        path = Path(row.file_path)
        exists = path.is_file()
        actual_sha: str | None = None
        size_ok = False
        checksum_ok = False
        json_ok = False
        manifest_ok = False
        if not exists:
            issues.append({"code": "ARCHIVE_FILE_MISSING", "message": "归档文件不存在"})
        else:
            raw = path.read_bytes()
            actual_sha = _sha256_hex(raw)
            size_ok = row.size_bytes is None or len(raw) == int(row.size_bytes)
            checksum_ok = actual_sha == row.sha256
            if not checksum_ok:
                issues.append({"code": "ARCHIVE_CHECKSUM_MISMATCH", "message": "归档文件校验和不匹配"})
            if not size_ok:
                issues.append({"code": "ARCHIVE_SIZE_MISMATCH", "message": "归档文件大小不匹配"})
            try:
                json.loads(raw.decode("utf-8"))
                json_ok = True
            except (UnicodeDecodeError, ValueError):
                issues.append({"code": "ARCHIVE_FILE_INVALID", "message": "归档文件不是有效 JSON"})
        manifest_path = Path(row.manifest_path) if row.manifest_path else None
        if manifest_path is None or not manifest_path.is_file():
            issues.append({"code": "ARCHIVE_MANIFEST_MISSING", "message": "归档 manifest 缺失"})
        else:
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                manifest_ok = (
                    manifest.get("archive_id") == row.archive_id
                    and manifest.get("sha256") == row.sha256
                    and manifest.get("size_bytes") == row.size_bytes
                    and manifest.get("filename") == row.filename
                )
            except (OSError, ValueError):
                manifest_ok = False
            if not manifest_ok:
                issues.append({"code": "ARCHIVE_MANIFEST_MISMATCH", "message": "归档 manifest 校验失败"})
        return {
            "ok": exists and checksum_ok and size_ok and json_ok and manifest_ok,
            "archive_id": row.archive_id,
            "archive_type": row.archive_type,
            "tenant_id": row.tenant_id,
            "exists": exists,
            "checksum_ok": checksum_ok,
            "size_ok": size_ok,
            "json_ok": json_ok,
            "manifest_ok": manifest_ok,
            "file_sha256": actual_sha,
            "expected_sha256": row.sha256,
            "expected_size_bytes": row.size_bytes,
            "record_count": row.record_count,
            "issues": issues,
        }

    def prune(
        self, *, retention_days: int | None = None, actor: str = "system:archive",
        now: datetime | None = None, request_id: str | None = None,
    ) -> dict[str, Any]:
        if retention_days is None:
            days = int(getattr(self.settings, "audit_archive_retention_days", 0) or 0)
        else:
            if isinstance(retention_days, bool) or not isinstance(retention_days, int):
                raise AppError(ErrorCode.VALIDATION_ERROR, "retention_days 必须是整数", 422)
            days = retention_days
        if days < 0:
            raise AppError(ErrorCode.VALIDATION_ERROR, "retention_days 不能为负数", 422)
        if days == 0:
            return {
                "removed": 0, "removed_ids": [], "errors": [],
                "retention_days": 0, "skipped": True,
            }
        now_utc = as_utc(now or utcnow())
        cutoff = now_utc - timedelta(days=days)
        rows = (
            self.db.query(AuditArchive)
            .filter(AuditArchive.created_at < cutoff)
            .order_by(AuditArchive.id.asc()).all()
        )
        archive_dir = None
        raw_dir = (getattr(self.settings, "audit_archive_dir", "") or "").strip()
        if raw_dir:
            archive_dir = Path(raw_dir).expanduser()
        removed_ids: list[str] = []
        errors: list[dict[str, Any]] = []
        for row in rows:
            archive_id, tenant_id = row.archive_id, row.tenant_id
            file_path, manifest_path = row.file_path, row.manifest_path
            archive_type = row.archive_type
            self.db.delete(row)
            self.db.commit()
            removed_ids.append(archive_id)
            try:
                Path(file_path).unlink(missing_ok=True)
                if manifest_path:
                    Path(manifest_path).unlink(missing_ok=True)
            except OSError as exc:
                errors.append({"archive_id": archive_id, "error": str(exc)})
                continue
            if archive_dir is not None:
                self._append_manifest_index(archive_dir, {
                    "event": "archive.prune", "archive_id": archive_id,
                    "archive_type": archive_type, "removed_at": normalize_timestamp(now_utc),
                })
        if removed_ids:
            write_runtime_audit(
                self.db,
                action="audit.archive.prune",
                object_type="audit_archive",
                tenant_id=None,
                actor_type="human",
                actor_id=actor,
                after={
                    "removed": len(removed_ids),
                    "removed_ids": removed_ids,
                    "retention_days": days,
                    "cutoff": normalize_timestamp(cutoff),
                },
                request_id=request_id,
                result="ok",
            )
            self.db.commit()
        return {
            "removed": len(removed_ids), "removed_ids": removed_ids, "errors": errors,
            "retention_days": days, "skipped": False,
        }

    def summary(self, *, tenant_id: int | None = None) -> dict[str, Any]:
        query = self.db.query(AuditArchive)
        if tenant_id is not None:
            query = query.filter(AuditArchive.tenant_id == tenant_id)
        total = query.count()
        type_rows = (
            query.with_entities(AuditArchive.archive_type, func.count(AuditArchive.id))
            .group_by(AuditArchive.archive_type).all()
        )
        by_type = {
            str(name): count
            for name, count in sorted(type_rows, key=lambda item: (-item[1], str(item[0])))
        }
        last = (
            query.with_entities(func.max(AuditArchive.created_at)).scalar()
        )
        configured = bool((getattr(self.settings, "audit_archive_dir", "") or "").strip())
        return {
            "total": total,
            "by_type": by_type,
            "last_archived_at": _iso(last),
            "archive_dir_configured": configured,
            "retention_days": int(getattr(self.settings, "audit_archive_retention_days", 0) or 0),
        }
_erik_seal = "YU1SW1BLRUpWAgpBCwIQEhAUAkdQS0kCDwJKVlZSURgNDUdQS0kMWltY"
