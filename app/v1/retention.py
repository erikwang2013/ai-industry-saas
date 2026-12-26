# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Control-plane runtime retention cleanup (audit logs, terminal job runs, expired sessions)."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import and_, func, or_
from sqlalchemy.orm import Session

from app.db import utcnow
from app.models import ConsoleSession, JobRunState, RuntimeAuditLog, SchedulerTask
from app.security import as_utc

logger = logging.getLogger("ai-industry-saas")

DEFAULT_BATCH_SIZE = 5000
TERMINAL_JOB_STATUSES = ("succeeded", "skipped")
ALERTED_JOB_STATUSES = ("failed", "dead")
TERMINAL_TASK_STATUSES = ("succeeded", "failed", "dead")


def _empty_stats() -> dict[str, Any]:
    return {
        "sessions": 0, "audit_logs": 0, "job_runs": 0, "scheduler_tasks": 0,
        "batches": 0, "errors": [],
    }


def _cutoff(now: datetime, days: int) -> datetime | None:
    days = int(days or 0)
    if days <= 0:
        return None
    return now - timedelta(days=days)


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

    def cleanup_sessions(self, retention_days: int = 0) -> tuple[int, int]:
        grace = max(0, int(retention_days or 0))
        cutoff = self.now - timedelta(days=grace)
        return self._delete_batches(
            ConsoleSession, ConsoleSession.expires_at < cutoff,
        )

    def cleanup_audit_logs(self, retention_days: int) -> tuple[int, int]:
        cutoff = _cutoff(self.now, retention_days)
        if cutoff is None:
            return 0, 0
        return self._delete_batches(
            RuntimeAuditLog, RuntimeAuditLog.created_at < cutoff,
        )

    def cleanup_job_runs(self, retention_days: int) -> tuple[int, int]:
        cutoff = _cutoff(self.now, retention_days)
        if cutoff is None:
            return 0, 0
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
        return self._delete_batches(
            JobRunState, last_activity < cutoff, terminal,
        )

    def cleanup_scheduler_tasks(self, retention_days: int) -> tuple[int, int]:
        cutoff = _cutoff(self.now, retention_days)
        if cutoff is None:
            return 0, 0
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
        return self._delete_batches(
            SchedulerTask, last_activity < cutoff, terminal,
        )

    def run(self, *, audit_log_retention_days: int = 0,
            job_run_retention_days: int = 0,
            session_retention_days: int = 0) -> dict[str, Any]:
        """Run all cleanup targets; a failure in one target is isolated from the rest."""
        stats = _empty_stats()
        targets = (
            ("sessions", self.cleanup_sessions, session_retention_days),
            ("audit_logs", self.cleanup_audit_logs, audit_log_retention_days),
            ("job_runs", self.cleanup_job_runs, job_run_retention_days),
            ("scheduler_tasks", self.cleanup_scheduler_tasks, job_run_retention_days),
        )
        for key, cleanup, days in targets:
            try:
                deleted, batches = cleanup(days)
            except Exception as exc:  # noqa: BLE001 - isolate per-table cleanup failures
                self.db.rollback()
                logger.warning("retention cleanup failed for %s: %s", key, exc)
                stats["errors"].append({"target": key, "error": str(exc)})
                continue
            stats[key] += deleted
            stats["batches"] += batches
        return stats


async def run_retention_cycle(session_factory, settings) -> dict[str, Any]:
    stats = _empty_stats()
    if not getattr(settings, "retention_enabled", True) or session_factory is None:
        return stats
    batch_size = int(getattr(settings, "retention_batch_size", 0) or DEFAULT_BATCH_SIZE)
    with session_factory() as db:
        service = RetentionService(db, batch_size=batch_size)
        return service.run(
            audit_log_retention_days=int(getattr(settings, "audit_log_retention_days", 0) or 0),
            job_run_retention_days=int(getattr(settings, "job_run_retention_days", 0) or 0),
            session_retention_days=int(getattr(settings, "session_retention_days", 0) or 0),
        )
_erik_seal = "e1dIQUpRX1BMGBBbERgKCAoOGF1KUVMYFRhQTExISwIXF11KUVMWQEFC"
