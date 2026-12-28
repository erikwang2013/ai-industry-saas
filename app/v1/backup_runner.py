# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Scheduled maintenance cycle: backup/prune tenants and clean expired runtime data."""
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
        pruned = await asyncio.to_thread(service.prune_expired_snapshots, actor=actor)
        return {"exported": exported, "pruned": pruned}


def _backup_flags(settings) -> tuple[bool, bool]:
    interval = float(getattr(settings, "backup_interval_seconds", 86400.0) or 0)
    backup_active = bool(getattr(settings, "backup_enabled", True) and interval > 0)
    retention_active = bool(getattr(settings, "retention_enabled", True))
    return backup_active, retention_active


def _empty_backup_result(backup_error: str | None = None) -> dict[str, Any]:
    return {
        "exported": {"exported": 0, "failed": 0, "items": []},
        "pruned": {"removed": 0, "removed_ids": [], "errors": []},
        "backup_error": backup_error,
        "control_plane_backup": None,
    }


async def run_maintenance_cycle(session_factory, settings, adapter_factory=None, *,
                                snapshot_dir: str | None = None,
                                actor: str = "system:auto-backup") -> dict[str, Any]:
    """Run tenant backup/prune when enabled, then retention cleanup; failures are isolated."""
    from app.v1.retention import run_retention_cycle
    from app.v1.scheduler_runner import (
        acquire_global_lock, release_global_lock, start_lock_heartbeat, stop_lock_heartbeat,
    )

    backup_active, retention_active = _backup_flags(settings)
    lock_key = "maintenance:global"
    ttl = int(getattr(settings, "scheduler_lock_ttl_seconds", 300) or 300)
    lock = acquire_global_lock(
        session_factory, lock_key, owner_prefix="maintenance", ttl_seconds=ttl,
    )
    if lock["state"] == "locked":
        locked = _empty_backup_result()
        locked["retention"] = {
            "sessions": 0, "audit_logs": 0, "job_runs": 0, "batches": 0, "errors": [],
        }
        locked["skipped"] = "maintenance_locked"
        return locked

    failed = False
    error_text: str | None = None
    heartbeat = start_lock_heartbeat(session_factory, lock_key, lock, ttl)
    try:
        if backup_active:
            try:
                result = await run_backup_cycle(
                    session_factory, settings, adapter_factory,
                    snapshot_dir=snapshot_dir, actor=actor,
                )
                result.setdefault("backup_error", None)
            except Exception as exc:  # noqa: BLE001 - keep retention running after backup failure
                logger.exception("scheduled tenant backup cycle failed")
                result = _empty_backup_result(str(exc))
        else:
            result = _empty_backup_result()

        control_error: str | None = None
        if bool(getattr(settings, "control_plane_backup_enabled", False)):
            try:
                from app.db_backup import backup_control_plane

                backup_dir = (
                    getattr(settings, "control_plane_backup_dir", "")
                    or snapshot_dir or "data/control-plane-backups"
                )
                result["control_plane_backup"] = await asyncio.to_thread(
                    backup_control_plane,
                    settings.database_url,
                    backup_dir,
                    retention_days=int(getattr(settings, "control_plane_backup_retention_days", 30) or 0),
                )
            except Exception as exc:  # noqa: BLE001 - isolate control-plane backup failure
                logger.exception("scheduled control-plane backup failed")
                result["control_plane_backup"] = {"error": str(exc)}
                control_error = f"control-plane backup: {exc}"

        retention: dict[str, Any] = {
            "sessions": 0, "audit_logs": 0, "job_runs": 0, "batches": 0, "errors": [],
        }
        if retention_active and session_factory is not None:
            try:
                retention = await run_retention_cycle(session_factory, settings)
            except Exception as exc:  # noqa: BLE001 - backup result must survive cleanup failures
                logger.exception("scheduled retention cleanup failed")
                retention["errors"].append({"target": "cycle", "error": str(exc)})
        result["retention"] = retention
        if result.get("backup_error"):
            error_text = str(result["backup_error"])
        elif control_error:
            error_text = control_error
        elif retention.get("errors"):
            first = retention["errors"][0]
            error_text = f"{first.get('target')}: {first.get('error')}"
        return result
    except asyncio.CancelledError:
        failed = True
        error_text = "cancelled"
        raise
    except BaseException as exc:
        failed = True
        error_text = str(exc)
        raise
    finally:
        await stop_lock_heartbeat(heartbeat)
        release_global_lock(
            session_factory, lock_key, lock.get("row_id"), lock.get("owner"),
            status="failed" if failed or error_text else "succeeded", error=error_text,
        )


async def auto_backup_loop(app) -> None:
    """Run an initial maintenance pass after a short delay, then repeat every interval."""
    settings = app.state.settings
    backup_interval = float(getattr(settings, "backup_interval_seconds", 86400.0) or 0)
    interval = max(0.01, backup_interval if backup_interval > 0 else 86400.0)
    initial_delay = interval if getattr(settings, "app_env", "") == "test" else min(5.0, interval)
    await asyncio.sleep(initial_delay)
    while True:
        try:
            snapshot_dir = (
                getattr(app.state, "snapshot_dir", None)
                or (getattr(settings, "snapshot_dir", "") or None)
            )
            result = await run_maintenance_cycle(
                app.state.session_factory, settings,
                getattr(app.state, "adapter_factory", None),
                snapshot_dir=snapshot_dir,
                actor="system:auto-backup",
            )
            retention = result.get("retention") or {}
            logger.info(
                "scheduled tenant maintenance completed: exported=%s failed=%s pruned=%s "
                "backup_error=%s retention_sessions=%s retention_audit_logs=%s "
                "retention_job_runs=%s",
                result["exported"]["exported"], result["exported"]["failed"],
                result["pruned"]["removed"], result.get("backup_error"),
                retention.get("sessions", 0), retention.get("audit_logs", 0),
                retention.get("job_runs", 0),
            )
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - keep the scheduler alive
            logger.exception("scheduled tenant maintenance cycle failed")
        await asyncio.sleep(interval)
_erik_seal = "OxcIAQoRHxAMWFAbUVhKSEpOWB0KERNYVVgQDAwIC0JXVx0KERNWAAEC"
