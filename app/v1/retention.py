# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Control-plane runtime retention cleanup (tenant policies, legal hold, audits, jobs, snapshots)."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.db import utcnow
from app.models import (
    ConsoleSession, ConsoleUser, JobRunState, PackArchive, PackSnapshot, RetentionRun,
    RuntimeAuditLog, SchedulerTask, TenantRetentionPolicy,
)
from app.security import as_utc
from app.v1.retention_policy import effective_days, global_defaults, legal_hold_active

logger = logging.getLogger("ai-industry-saas")

DEFAULT_BATCH_SIZE = 5000
TERMINAL_JOB_STATUSES = ("succeeded", "skipped")
ALERTED_JOB_STATUSES = ("failed", "dead")
TERMINAL_TASK_STATUSES = ("succeeded", "failed", "dead")
TARGETS = ("sessions", "audit_logs", "job_runs", "scheduler_tasks", "snapshots")
TARGET_DAY_FIELDS = {
    "sessions": "session_retention_days",
    "audit_logs": "audit_log_retention_days",
    "job_runs": "job_run_retention_days",
    "scheduler_tasks": "job_run_retention_days",
    "snapshots": "snapshot_retention_days",
}


def _empty_stats() -> dict[str, Any]:
    return {
        "sessions": 0, "audit_logs": 0, "job_runs": 0, "scheduler_tasks": 0,
        "snapshots": 0, "batches": 0, "errors": [], "skipped": [],
        "would_delete": {key: 0 for key in TARGETS}, "dry_run": False,
        "policy_tenants": 0,
    }


def _cutoff(now: datetime, days: int) -> datetime | None:
    days = int(days or 0)
    if days <= 0:
        return None
    return now - timedelta(days=days)


def _job_run_criteria(cutoff: datetime, *, tenant_id: int | None = None,
                      exclude_tenant_ids: set[int] | None = None) -> list:
    terminal = or_(
        JobRunState.status.in_(TERMINAL_JOB_STATUSES),
        and_(
            JobRunState.status.in_(ALERTED_JOB_STATUSES),
            JobRunState.alert_flag.is_(False),
        ),
    )
    last_activity = func.coalesce(
        JobRunState.last_run_at, JobRunState.updated_at, JobRunState.created_at,
    )
    criteria = [last_activity < cutoff, terminal]
    if tenant_id is not None:
        criteria.append(JobRunState.tenant_id == tenant_id)
    if exclude_tenant_ids:
        criteria.append(or_(
            JobRunState.tenant_id.is_(None),
            JobRunState.tenant_id.notin_(sorted(exclude_tenant_ids)),
        ))
    return criteria


def _scheduler_task_criteria(cutoff: datetime, *, tenant_id: int | None = None,
                             exclude_tenant_ids: set[int] | None = None) -> list:
    terminal = or_(
        SchedulerTask.status == "succeeded",
        and_(
            SchedulerTask.status.in_(("failed", "dead")),
            SchedulerTask.alert_flag.is_(False),
        ),
    )
    last_activity = func.coalesce(
        SchedulerTask.finished_at, SchedulerTask.updated_at, SchedulerTask.created_at,
    )
    criteria = [last_activity < cutoff, terminal]
    if tenant_id is not None:
        criteria.append(SchedulerTask.tenant_id == tenant_id)
    if exclude_tenant_ids:
        criteria.append(or_(
            SchedulerTask.tenant_id.is_(None),
            SchedulerTask.tenant_id.notin_(sorted(exclude_tenant_ids)),
        ))
    return criteria


def _session_criteria(cutoff: datetime, *, tenant_id: int | None = None,
                      exclude_tenant_ids: set[int] | None = None) -> list:
    criteria = [ConsoleSession.expires_at < cutoff]
    if tenant_id is not None:
        criteria.append(ConsoleSession.user_id.in_(
            select(ConsoleUser.id).where(ConsoleUser.tenant_id == tenant_id),
        ))
    if exclude_tenant_ids:
        criteria.append(~ConsoleSession.user_id.in_(
            select(ConsoleUser.id).where(ConsoleUser.tenant_id.in_(sorted(exclude_tenant_ids))),
        ))
    return criteria


def _snapshot_criteria(cutoff: datetime, *, tenant_id: int | None = None,
                       exclude_tenant_ids: set[int] | None = None) -> list:
    referenced = select(PackArchive.snapshot_id).where(PackArchive.snapshot_id.isnot(None))
    criteria = [PackSnapshot.created_at < cutoff, ~PackSnapshot.id.in_(referenced)]
    if tenant_id is not None:
        criteria.append(PackSnapshot.tenant_id == tenant_id)
    if exclude_tenant_ids:
        criteria.append(PackSnapshot.tenant_id.notin_(sorted(exclude_tenant_ids)))
    return criteria


class RetentionService:
    def __init__(self, db: Session, batch_size: int = DEFAULT_BATCH_SIZE,
                 now: datetime | None = None) -> None:
        self.db = db
        self.batch_size = max(1, int(batch_size or DEFAULT_BATCH_SIZE))
        self.now = as_utc(now or utcnow())

    def _delete_batches(self, model, *criteria) -> tuple[int, int]:
        """Delete matching rows by id in batches, re-checking criteria on DELETE."""
        deleted = batches = 0
        while True:
            ids = [
                row[0]
                for row in self.db.query(model.id)
                .filter(*criteria)
                .order_by(model.id.asc())
                .limit(self.batch_size)
                .all()
            ]
            if not ids:
                break
            removed = (
                self.db.query(model)
                .filter(model.id.in_(ids), *criteria)
                .delete(synchronize_session=False)
            )
            self.db.commit()
            deleted += removed
            batches += 1
            if len(ids) < self.batch_size:
                break
        return deleted, batches

    def cleanup_sessions(self, retention_days: int = 0, *, tenant_id: int | None = None,
                         exclude_tenant_ids: set[int] | None = None) -> tuple[int, int]:
        grace = max(0, int(retention_days or 0))
        cutoff = self.now - timedelta(days=grace)
        return self._delete_batches(
            ConsoleSession,
            *_session_criteria(cutoff, tenant_id=tenant_id, exclude_tenant_ids=exclude_tenant_ids),
        )

    def cleanup_audit_logs(self, retention_days: int, *, tenant_id: int | None = None,
                           exclude_tenant_ids: set[int] | None = None) -> tuple[int, int]:
        cutoff = _cutoff(self.now, retention_days)
        if cutoff is None:
            return 0, 0
        criteria = [RuntimeAuditLog.created_at < cutoff]
        if tenant_id is not None:
            criteria.append(RuntimeAuditLog.tenant_id == tenant_id)
        if exclude_tenant_ids:
            criteria.append(or_(
                RuntimeAuditLog.tenant_id.is_(None),
                RuntimeAuditLog.tenant_id.notin_(sorted(exclude_tenant_ids)),
            ))
        return self._delete_batches(RuntimeAuditLog, *criteria)

    def cleanup_job_runs(self, retention_days: int, *, tenant_id: int | None = None,
                         exclude_tenant_ids: set[int] | None = None) -> tuple[int, int]:
        cutoff = _cutoff(self.now, retention_days)
        if cutoff is None:
            return 0, 0
        return self._delete_batches(
            JobRunState,
            *_job_run_criteria(cutoff, tenant_id=tenant_id, exclude_tenant_ids=exclude_tenant_ids),
        )

    def cleanup_scheduler_tasks(self, retention_days: int, *, tenant_id: int | None = None,
                                exclude_tenant_ids: set[int] | None = None) -> tuple[int, int]:
        cutoff = _cutoff(self.now, retention_days)
        if cutoff is None:
            return 0, 0
        return self._delete_batches(
            SchedulerTask,
            *_scheduler_task_criteria(
                cutoff, tenant_id=tenant_id, exclude_tenant_ids=exclude_tenant_ids,
            ),
        )

    def cleanup_snapshots(self, retention_days: int, *, tenant_id: int | None = None,
                          exclude_tenant_ids: set[int] | None = None) -> tuple[int, int]:
        cutoff = _cutoff(self.now, retention_days)
        if cutoff is None:
            return 0, 0
        criteria = _snapshot_criteria(
            cutoff, tenant_id=tenant_id, exclude_tenant_ids=exclude_tenant_ids,
        )
        deleted = batches = 0
        while True:
            rows = (
                self.db.query(PackSnapshot)
                .filter(*criteria)
                .order_by(PackSnapshot.id.asc())
                .limit(self.batch_size).all()
            )
            if not rows:
                break
            ids = [row.id for row in rows]
            storage_paths = [row.storage_path for row in rows if row.storage_path]
            removed = (
                self.db.query(PackSnapshot)
                .filter(PackSnapshot.id.in_(ids), *criteria)
                .delete(synchronize_session=False)
            )
            self.db.commit()
            if removed == len(ids):
                for storage_path in storage_paths:
                    try:
                        Path(storage_path).unlink(missing_ok=True)
                    except OSError as exc:  # noqa: BLE001 - row already deleted
                        logger.warning("snapshot file unlink failed path=%s: %s", storage_path, exc)
            deleted += removed
            batches += 1
            if len(rows) < self.batch_size:
                break
        return deleted, batches

    # --- policy-aware helpers --------------------------------------------
    def _load_policies(self) -> dict[int, TenantRetentionPolicy]:
        try:
            rows = self.db.query(TenantRetentionPolicy).all()
        except SQLAlchemyError as exc:  # pre-migration DB: behave as no policies
            self.db.rollback()
            logger.warning("tenant retention policies unavailable: %s", exc)
            return {}
        return {int(row.tenant_id): row for row in rows}

    def _criteria(self, key: str, days: int, *, tenant_id: int | None = None,
                  exclude_tenant_ids: set[int] | None = None) -> list | None:
        if key == "sessions":
            cutoff = self.now - timedelta(days=max(0, int(days or 0)))
            return _session_criteria(
                cutoff, tenant_id=tenant_id, exclude_tenant_ids=exclude_tenant_ids,
            )
        cutoff = _cutoff(self.now, days)
        if cutoff is None:
            return None
        if key == "audit_logs":
            criteria = [RuntimeAuditLog.created_at < cutoff]
            if tenant_id is not None:
                criteria.append(RuntimeAuditLog.tenant_id == tenant_id)
            if exclude_tenant_ids:
                criteria.append(or_(
                    RuntimeAuditLog.tenant_id.is_(None),
                    RuntimeAuditLog.tenant_id.notin_(sorted(exclude_tenant_ids)),
                ))
            return criteria
        if key == "job_runs":
            return _job_run_criteria(
                cutoff, tenant_id=tenant_id, exclude_tenant_ids=exclude_tenant_ids,
            )
        if key == "scheduler_tasks":
            return _scheduler_task_criteria(
                cutoff, tenant_id=tenant_id, exclude_tenant_ids=exclude_tenant_ids,
            )
        if key == "snapshots":
            return _snapshot_criteria(
                cutoff, tenant_id=tenant_id, exclude_tenant_ids=exclude_tenant_ids,
            )
        raise ValueError(f"unknown retention target: {key}")

    def _count(self, key: str, days: int, *, tenant_id: int | None = None,
               exclude_tenant_ids: set[int] | None = None) -> int:
        criteria = self._criteria(key, days, tenant_id=tenant_id, exclude_tenant_ids=exclude_tenant_ids)
        if criteria is None:
            return 0
        model = {
            "sessions": ConsoleSession, "audit_logs": RuntimeAuditLog,
            "job_runs": JobRunState, "scheduler_tasks": SchedulerTask,
            "snapshots": PackSnapshot,
        }[key]
        return self.db.query(model).filter(*criteria).count()

    def _cleanup(self, key: str, days: int, *, tenant_id: int | None = None,
                 exclude_tenant_ids: set[int] | None = None) -> tuple[int, int]:
        method = {
            "sessions": self.cleanup_sessions,
            "audit_logs": self.cleanup_audit_logs,
            "job_runs": self.cleanup_job_runs,
            "scheduler_tasks": self.cleanup_scheduler_tasks,
            "snapshots": self.cleanup_snapshots,
        }[key]
        kwargs: dict[str, Any] = {}
        if tenant_id is not None:
            kwargs["tenant_id"] = tenant_id
        if exclude_tenant_ids:
            kwargs["exclude_tenant_ids"] = exclude_tenant_ids
        return method(days, **kwargs) if kwargs else method(days)

    def _run_legacy(self, stats: dict[str, Any], *, audit_log_retention_days: int,
                    job_run_retention_days: int, session_retention_days: int,
                    snapshot_retention_days: int) -> None:
        targets = (
            ("sessions", session_retention_days),
            ("audit_logs", audit_log_retention_days),
            ("job_runs", job_run_retention_days),
            ("scheduler_tasks", job_run_retention_days),
            ("snapshots", snapshot_retention_days),
        )
        for key, days in targets:
            try:
                deleted, batches = self._cleanup(key, days)
            except Exception as exc:  # noqa: BLE001 - isolate per-table cleanup failures
                self.db.rollback()
                logger.warning("retention cleanup failed for %s: %s", key, exc)
                stats["errors"].append({"target": key, "error": str(exc)})
                continue
            stats[key] += deleted
            stats["batches"] += batches

    def _skip(self, stats: dict[str, Any], entry: dict[str, Any], counts: dict[str, int]) -> None:
        stats["skipped"].append(entry)
        for key, value in counts.items():
            stats["would_delete"][key] += int(value or 0)

    def _run_with_policies(self, stats: dict[str, Any],
                           policies: dict[int, TenantRetentionPolicy], *,
                           defaults: dict[str, int], global_dry_run: bool) -> None:
        policy_ids = set(policies)
        stats["policy_tenants"] = len(policy_ids)
        for tenant_id in sorted(policy_ids):
            policy = policies[tenant_id]
            if legal_hold_active(policy, self.now):
                stats["skipped"].append({
                    "tenant_id": tenant_id,
                    "reason": "legal_hold",
                    "legal_hold_reason": policy.legal_hold_reason,
                    "legal_hold_until": policy.legal_hold_until.isoformat() if policy.legal_hold_until else None,
                    "targets": list(TARGETS),
                })
                continue
            if not bool(policy.enabled):
                stats["skipped"].append({"tenant_id": tenant_id, "reason": "policy_disabled"})
                continue
            days = effective_days(policy, defaults)
            if global_dry_run or bool(policy.dry_run):
                stats["dry_run"] = True
                counts = {
                    key: self._count(key, days[TARGET_DAY_FIELDS[key]], tenant_id=tenant_id)
                    for key in TARGETS
                }
                self._skip(
                    stats,
                    {"tenant_id": tenant_id, "reason": "dry_run", "would_delete": counts},
                    counts,
                )
                continue
            for key in TARGETS:
                try:
                    deleted, batches = self._cleanup(
                        key, days[TARGET_DAY_FIELDS[key]], tenant_id=tenant_id,
                    )
                except Exception as exc:  # noqa: BLE001 - isolate per-tenant/target failures
                    self.db.rollback()
                    logger.warning(
                        "retention cleanup failed tenant_id=%s target=%s: %s", tenant_id, key, exc,
                    )
                    stats["errors"].append({
                        "tenant_id": tenant_id, "target": key, "error": str(exc),
                    })
                    continue
                stats[key] += deleted
                stats["batches"] += batches

        if global_dry_run:
            stats["dry_run"] = True
            counts = {
                key: self._count(
                    key, defaults[TARGET_DAY_FIELDS[key]], exclude_tenant_ids=policy_ids,
                )
                for key in TARGETS
            }
            self._skip(
                stats,
                {"scope": "default", "reason": "dry_run", "would_delete": counts},
                counts,
            )
            return
        for key in TARGETS:
            try:
                deleted, batches = self._cleanup(
                    key, defaults[TARGET_DAY_FIELDS[key]],
                    exclude_tenant_ids=policy_ids or None,
                )
            except Exception as exc:  # noqa: BLE001 - isolate global default failures
                self.db.rollback()
                logger.warning("retention cleanup failed scope=default target=%s: %s", key, exc)
                stats["errors"].append({"scope": "default", "target": key, "error": str(exc)})
                continue
            stats[key] += deleted
            stats["batches"] += batches

    def _record_run(self, stats: dict[str, Any], actor: str | None,
                    trigger_source: str | None) -> None:
        row = RetentionRun(
            actor=actor or "system",
            trigger_source=trigger_source or "system",
            dry_run=bool(stats.get("dry_run")),
            stats=stats,
            created_at=self.now,
        )
        try:
            self.db.add(row)
            self.db.commit()
        except Exception as exc:  # noqa: BLE001 - cleanup result must survive stats logging failure
            self.db.rollback()
            logger.warning("retention run stats persistence failed: %s", exc)

    def run(self, *, audit_log_retention_days: int = 0,
            job_run_retention_days: int = 0,
            session_retention_days: int = 0,
            snapshot_retention_days: int = 0,
            actor: str | None = None, trigger_source: str = "system",
            dry_run: bool = False) -> dict[str, Any]:
        """Run all cleanup targets; tenant policies override defaults and legal hold skips data."""
        stats = _empty_stats()
        defaults = {
            "audit_log_retention_days": int(audit_log_retention_days or 0),
            "job_run_retention_days": int(job_run_retention_days or 0),
            "session_retention_days": int(session_retention_days or 0),
            "snapshot_retention_days": int(snapshot_retention_days or 0),
        }
        policies = self._load_policies()
        if not policies and not dry_run:
            self._run_legacy(
                stats,
                audit_log_retention_days=defaults["audit_log_retention_days"],
                job_run_retention_days=defaults["job_run_retention_days"],
                session_retention_days=defaults["session_retention_days"],
                snapshot_retention_days=defaults["snapshot_retention_days"],
            )
        else:
            self._run_with_policies(
                stats, policies, defaults=defaults, global_dry_run=bool(dry_run),
            )
        self._record_run(stats, actor, trigger_source)
        return stats


async def run_retention_cycle(session_factory, settings, *, actor: str | None = None,
                              trigger_source: str = "system",
                              dry_run: bool = False) -> dict[str, Any]:
    stats = _empty_stats()
    if not getattr(settings, "retention_enabled", True) or session_factory is None:
        return stats
    batch_size = int(getattr(settings, "retention_batch_size", 0) or DEFAULT_BATCH_SIZE)
    days = global_defaults(settings)
    def _run_sync() -> dict[str, Any]:
        with session_factory() as db:
            service = RetentionService(db, batch_size=batch_size)
            return service.run(
                audit_log_retention_days=days["audit_log_retention_days"],
                job_run_retention_days=days["job_run_retention_days"],
                session_retention_days=days["session_retention_days"],
                snapshot_retention_days=days["snapshot_retention_days"],
                actor=actor,
                trigger_source=trigger_source,
                dry_run=dry_run,
            )

    return await asyncio.to_thread(_run_sync)
_erik_seal = "e1dIQUpRX1BMGBBbERgKCAoOGF1KUVMYFRhQTExISwIXF11KUVMWQEFC"
