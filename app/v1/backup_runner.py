# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Scheduled maintenance cycle: backup/prune tenants and clean expired runtime data."""
from __future__ import annotations

import asyncio
import logging
import os
import subprocess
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

    def _prune() -> dict[str, Any]:
        # Worker threads must open their own Session (SQLAlchemy sessions are not thread-safe).
        with session_factory() as prune_db:
            prune_service = BackupService(
                prune_db, adapter_factory=adapter_factory, snapshot_dir=resolved_dir,
            )
            return prune_service.prune_expired_snapshots(actor=actor)

    pruned = await asyncio.to_thread(_prune)
    return {"exported": exported, "pruned": pruned}


def _backup_flags(settings) -> tuple[bool, bool]:
    interval = float(getattr(settings, "backup_interval_seconds", 86400.0) or 0)
    backup_active = bool(getattr(settings, "backup_enabled", True) and interval > 0)
    retention_active = bool(getattr(settings, "retention_enabled", True))
    return backup_active, retention_active


def _run_offsite_hook(settings, backup_result: dict[str, Any] | None) -> dict[str, Any] | None:
    """Copy the fresh control-plane backup offsite using the configured operator command."""
    cmd = str(getattr(settings, "control_plane_backup_offsite_cmd", "") or "").strip()
    if not cmd or not backup_result or not backup_result.get("path"):
        return None
    env = {
        **os.environ,
        "AIIS_BACKUP_FILE": str(backup_result["path"]),
        "AIIS_BACKUP_BACKEND": str(backup_result.get("backend") or ""),
    }
    try:
        proc = subprocess.run(
            cmd, shell=True, env=env, capture_output=True, text=True, timeout=600,  # nosec B602 - operator-configured trusted command
        )
    except Exception as exc:  # noqa: BLE001 - offsite failure must not hide local backup
        _record_offsite_failure()
        return {"status": "failed", "error": f"{type(exc).__name__}: {exc}", "command": cmd}
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[:500]
        _record_offsite_failure()
        return {"status": "failed", "returncode": proc.returncode,
                "error": detail or f"exit {proc.returncode}", "command": cmd}
    return {"status": "succeeded", "returncode": 0, "command": cmd}


def _record_offsite_failure() -> None:
    try:
        from app import obs_metrics

        obs_metrics.record_backup_control_plane(False, 0.0)
    except Exception:  # noqa: BLE001 - metrics must never break backup
        pass


def _record_offsite_audit(session_factory, actor: str, offsite: dict[str, Any]) -> None:
    if session_factory is None:
        return
    try:
        from app.audit import write_runtime_audit

        with session_factory() as adb:
            write_runtime_audit(
                adb, action="backup.offsite", object_type="backup", actor_type="system",
                actor_id=actor,
                after={"status": offsite.get("status"), "command": offsite.get("command"),
                       "error": offsite.get("error")},
                result="ok" if offsite.get("status") == "succeeded" else "error",
                reason=offsite.get("error"),
            )
            adb.commit()
    except Exception:  # noqa: BLE001 - audit is best effort
        logger.warning("failed to persist offsite backup audit", exc_info=True)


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
                offsite = await asyncio.to_thread(
                    _run_offsite_hook, settings, result["control_plane_backup"],
                )
                if offsite is not None:
                    result["control_plane_backup"]["offsite"] = offsite
                    _record_offsite_audit(session_factory, actor, offsite)
                    if offsite.get("status") != "succeeded":
                        control_error = f"offsite backup: {offsite.get('error')}"
                        logger.warning("control-plane offsite backup failed: %s", offsite.get("error"))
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


def _last_maintenance_at(session_factory) -> Any:
    """Return the last recorded maintenance run time (UTC), or None."""
    from app.models import JobRunState
    from app.security import as_utc

    if session_factory is None:
        return None
    try:
        with session_factory() as db:
            row = (
                db.query(JobRunState)
                .filter(JobRunState.job_key == "maintenance:global")
                .order_by(JobRunState.id.desc())
                .first()
            )
            if row is None or row.last_run_at is None:
                return None
            return as_utc(row.last_run_at)
    except Exception:  # noqa: BLE001 - never block startup on this lookup
        logger.warning("failed to read last maintenance time", exc_info=True)
        return None


async def auto_backup_loop(app) -> None:
    """Run maintenance every interval; pods starting mid-interval wait instead of re-running."""
    from app.db import utcnow

    settings = app.state.settings
    backup_interval = float(getattr(settings, "backup_interval_seconds", 86400.0) or 0)
    interval = max(0.01, backup_interval if backup_interval > 0 else 86400.0)
    if getattr(settings, "app_env", "") == "test":
        initial_delay = interval
    else:
        initial_delay = min(5.0, interval)
        last = await asyncio.to_thread(_last_maintenance_at, app.state.session_factory)
        if last is not None:
            remaining = interval - (utcnow() - last).total_seconds()
            if remaining > initial_delay:
                initial_delay = min(remaining, interval)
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
            cp_backup = result.get("control_plane_backup") or {}
            offsite = cp_backup.get("offsite") if isinstance(cp_backup, dict) else None
            if offsite is not None:
                logger.info(
                    "control-plane offsite backup status=%s error=%s",
                    offsite.get("status"), offsite.get("error"),
                )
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
