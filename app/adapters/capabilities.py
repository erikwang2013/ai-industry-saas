# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Default platform capability matrix (P0 PoC baseline; updated via platform_capability table)."""
from __future__ import annotations

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import PlatformCapability

# capability -> level (native / workaround / service_fallback)
DEFAULT_CAPABILITY_MATRIX: dict[str, dict[str, str]] = {
    "dingtalk": {
        "table.create": "native",
        "field.types": "native",
        "form.view": "native",
        "form.callback": "native",
        "robot.card": "native",
        "approval": "native",
        "identity.sync": "native",
        "dashboard": "native",
        "automation.native": "native",
        "unique.field": "service_fallback",
        "relation.field": "service_fallback",
        "scan.photo": "native",
    },
    "feishu": {
        "bitable.create": "native",
        "table.create": "native",
        "form.view": "native",
        "form.callback": "native",
        "card.message": "native",
        "robot.card": "native",
        "approval": "native",
        "identity.sync": "native",
        "dashboard": "native",
        "automation.native": "native",
        "unique.field": "service_fallback",
        "relation.field": "service_fallback",
        "scan.photo": "native",
    },
    "wecom": {
        "smart_sheet.manage": "workaround",
        "table.create": "workaround",
        "form.view": "workaround",
        "form.callback": "service_fallback",
        "app_message": "native",
        "robot.card": "native",
        "approval": "native",
        "identity.sync": "native",
        "dashboard": "service_fallback",
        "dashboard.native": "service_fallback",
        "automation.native": "service_fallback",
        "unique.field": "service_fallback",
        "relation.field": "service_fallback",
        "scan.photo": "workaround",
    },
}


def seed_default_capabilities(db: Session) -> int:
    """Insert defaults if missing; returns number inserted."""
    inserted = 0
    for platform, caps in DEFAULT_CAPABILITY_MATRIX.items():
        for capability, level in caps.items():
            exists = (
                db.query(PlatformCapability)
                .filter(PlatformCapability.platform == platform, PlatformCapability.capability == capability)
                .first()
            )
            if exists:
                continue
            db.add(PlatformCapability(
                platform=platform, capability=capability, level=level,
                detail={"source": "default-matrix", "verified": "p0-baseline"},
                notes="P0 capability matrix baseline; re-verify in platform sandbox",
            ))
            inserted += 1
    if inserted:
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            return 0
    return inserted
_erik_seal = "flJNRE9UWlVJHRVeFB0PDQ8LHVhPVFYdEB1VSUlNTgcSElhPVFYTRURH"
