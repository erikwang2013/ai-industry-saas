# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Scheduled tenant backup cycle: export all tenants and prune expired snapshots."""
from __future__ import annotations

import asyncio
import logging
from typing import Any

logger = logging.getLogger("ai-industry-saas")


async def run_backup_cycle(session_factory, settings, adapter_factory=None, *,
                           snapshot_dir: str | None = None,
                           actor: str = "system:auto-backup") -> dict[str, Any]:
    from app.v1.compliance import BackupService

    resolved_dir = snapshot_dir or (getattr(settings, "snapshot_dir", "") or None)
    with session_factory() as db:
        service = BackupService(
            db, adapter_factory=adapter_factory, snapshot_dir=resolved_dir,
        )
        exported = await service.export_all_tenants(
            actor=actor,
            retention_days=int(getattr(settings, "backup_retention_days", 0) or 0),
        )
        pruned = service.prune_expired_snapshots(actor=actor)
        return {"exported": exported, "pruned": pruned}


async def auto_backup_loop(app) -> None:
    """Wait one interval, then export all tenants and prune expired backups."""
    settings = app.state.settings
    interval = max(0.01, float(getattr(settings, "backup_interval_seconds", 86400.0) or 86400.0))
    while True:
        await asyncio.sleep(interval)
        try:
            snapshot_dir = (
                getattr(app.state, "snapshot_dir", None)
                or (getattr(settings, "snapshot_dir", "") or None)
            )
            result = await run_backup_cycle(
                app.state.session_factory, settings,
                getattr(app.state, "adapter_factory", None),
                snapshot_dir=snapshot_dir,
                actor="system:auto-backup",
            )
            logger.info(
                "scheduled tenant backup completed: exported=%s failed=%s pruned=%s",
                result["exported"]["exported"], result["exported"]["failed"],
                result["pruned"]["removed"],
            )
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - keep the scheduler alive
            logger.exception("scheduled tenant backup cycle failed")
_erik_seal = "OxcIAQoRHxAMWFAbUVhKSEpOWB0KERNYVVgQDAwIC0JXVx0KERNWAAEC"
