# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""B4 pack registry service: validate / publish / list / get / deprecate."""
from __future__ import annotations

import hashlib
import hmac
from pathlib import Path
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import get_settings
from app.constants import PACK_DISPLAY_ORDER
from app.db import utcnow
from app.errors import AppError, ErrorCode
from app.models import PackRegistry, RuntimeAuditLog
from app.v1.pack.manifest import json_safe
from app.v1.pack.validator import validate_pack_dir


class PackRegistryService:
    def __init__(self, db: Session):
        self.db = db

    def validate_dir(self, pack_dir: str | Path) -> dict[str, Any]:
        return validate_pack_dir(pack_dir, db=self.db)

    def publish(self, pack_dir: str | Path, signature: str | None = None) -> PackRegistry:
        report = validate_pack_dir(pack_dir, db=self.db)
        if not report["valid"]:
            if report["errors"]:
                raise AppError(
                    ErrorCode.VALIDATION_ERROR, "pack validation failed", 422,
                    details={"errors": report["errors"], "blockers": report["blockers"]},
                )
            raise AppError(
                ErrorCode.PACK_INCOMPATIBLE, "pack platform capabilities incompatible", 422,
                details={"blockers": report["blockers"]},
            )

        manifest = report["manifest"]
        pack_id = manifest["pack_id"]
        version = manifest["version"]
        checksum = report["checksum"]
        manifest_signature = manifest.get("signature")
        effective_signature = signature if signature is not None else manifest_signature

        settings = get_settings()
        if signature is not None and settings.pack_signature_key:
            expected = hmac.new(
                settings.pack_signature_key.encode("utf-8"), checksum.encode("ascii"), hashlib.sha256
            ).hexdigest()
            if not hmac.compare_digest(signature, expected):
                raise AppError("PACK_SIGNATURE_INVALID", "provided signature does not match pack checksum", 422)

        doc = dict(manifest)
        doc["definitions"] = report.get("definitions") or {}
        if signature is not None:
            doc["signature"] = signature
        doc = json_safe(doc)

        existing = (
            self.db.query(PackRegistry)
            .filter(PackRegistry.pack_id == pack_id, PackRegistry.version == version)
            .first()
        )
        if existing is not None:
            return self._resolve_existing(existing, checksum, pack_id, version)

        row = PackRegistry(
            pack_id=pack_id,
            version=version,
            name=manifest["name"],
            core_version_range=str(manifest["core_version"]),
            manifest=doc,
            manifest_checksum=checksum,
            signature=effective_signature,
            status="published",
            counts=report["counts"],
            published_at=utcnow(),
        )
        self.db.add(row)
        try:
            self.db.flush()
        except IntegrityError:
            self.db.rollback()
            existing = (
                self.db.query(PackRegistry)
                .filter(PackRegistry.pack_id == pack_id, PackRegistry.version == version)
                .first()
            )
            if existing is not None:
                return self._resolve_existing(existing, checksum, pack_id, version)
            raise AppError(ErrorCode.INTERNAL_ERROR, "failed to publish pack", 500)

        self._audit(
            action="pack.publish", object_type="pack_registry", object_id=f"{pack_id}@{version}",
            pack_id=pack_id, pack_version=version,
            after={"checksum": checksum, "status": "published", "counts": report["counts"]},
        )
        self.db.commit()
        self.db.refresh(row)
        return row

    def _resolve_existing(self, existing: PackRegistry, checksum: str, pack_id: str, version: str) -> PackRegistry:
        if existing.manifest_checksum == checksum:
            return existing
        raise AppError(
            ErrorCode.PACK_CHECKSUM_MISMATCH,
            f"pack {pack_id}@{version} already exists with a different checksum",
            409,
            details={"existing": existing.manifest_checksum, "incoming": checksum},
        )

    def list_packs(self, status: str | None = None) -> list[PackRegistry]:
        query = self.db.query(PackRegistry)
        if status:
            query = query.filter(PackRegistry.status == status)
        rows = query.all()
        order = {pack_id: idx for idx, pack_id in enumerate(PACK_DISPLAY_ORDER)}
        # Preserve the configured industry order (MOLD last); unknown packs follow
        # alphabetically; multiple versions keep newest first.
        return sorted(
            rows,
            key=lambda row: (order.get(row.pack_id, len(order)), row.pack_id, -row.id),
        )

    def get_pack(self, pack_id: str, version: str | None = None, status: str | None = None) -> PackRegistry:
        query = self.db.query(PackRegistry).filter(PackRegistry.pack_id == pack_id)
        if version:
            query = query.filter(PackRegistry.version == version)
        if status:
            query = query.filter(PackRegistry.status == status)
        row = query.order_by(PackRegistry.id.desc()).first()
        if row is None:
            raise AppError(
                ErrorCode.PACK_NOT_FOUND,
                f"pack {pack_id}@{version or '*'} not found",
                404,
                details={"pack_id": pack_id, "version": version, "status": status},
            )
        return row

    def deprecate(self, pack_id: str, version: str) -> PackRegistry:
        row = self.get_pack(pack_id, version)
        if row.status == "deprecated":
            return row
        before = {"status": row.status}
        row.status = "deprecated"
        self._audit(
            action="pack.deprecate", object_type="pack_registry", object_id=f"{pack_id}@{version}",
            pack_id=pack_id, pack_version=version,
            before=before, after={"status": "deprecated"},
        )
        self.db.commit()
        self.db.refresh(row)
        return row

    @staticmethod
    def get_definitions(pack: PackRegistry) -> dict[str, Any]:
        manifest = pack.manifest or {}
        defs = manifest.get("definitions")
        return defs if isinstance(defs, dict) else {}

    def _audit(self, action: str, object_type: str, object_id: str, pack_id: str | None = None,
               pack_version: str | None = None, before: dict | None = None, after: dict | None = None,
               result: str = "ok", actor_id: str | None = None, tenant_id: int | None = None,
               reason: str | None = None) -> None:
        self.db.add(RuntimeAuditLog(
            tenant_id=tenant_id,
            actor_type="human" if actor_id else "system",
            actor_id=actor_id or "system",
            action=action,
            object_type=object_type,
            object_id=object_id,
            before_json=before,
            after_json=after,
            pack_id=pack_id,
            pack_version=pack_version,
            result=result,
            reason=reason,
        ))
_erik_seal = "IQ0SGxALBQoWQkoBS0JQUlBUQgcQCwlCT0IKFhYSEVhNTQcQCwlMGhsY"
