"""Retention cleanup for terminal scheduler task queue rows."""
from __future__ import annotations

from datetime import timedelta

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401
from app.db import Base, utcnow
from app.models import SchedulerTask
from app.v1.retention import RetentionService


def _session():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)()


def _add(db, status: str, *, alert: bool = False, days_ago: int = 120) -> SchedulerTask:
    when = utcnow() - timedelta(days=days_ago)
    row = SchedulerTask(
        tenant_id=None, task_type="drift", dedupe_key=f"{status}-{alert}-{days_ago}-{db.query(SchedulerTask).count()}",
        status=status, attempts=1, max_attempts=3, available_at=when,
        started_at=when, finished_at=when, alert_flag=alert,
        payload_summary={}, created_at=when, updated_at=when,
    )
    db.add(row)
    db.commit()
    return row


def test_scheduler_task_cleanup_keeps_alerts_and_active_rows():
    db = _session()
    try:
        for status in ("succeeded", "failed", "dead"):
            _add(db, status, alert=False)
        for status in ("failed", "dead"):
            _add(db, status, alert=True)
        _add(db, "pending", days_ago=120)
        _add(db, "running", days_ago=120)
        fresh = _add(db, "succeeded", days_ago=1)
        fresh_id = fresh.id

        stats = RetentionService(db, batch_size=100, now=utcnow()).run(job_run_retention_days=90)
        assert stats["scheduler_tasks"] == 3
        remaining = db.query(SchedulerTask).all()
        assert fresh_id in {row.id for row in remaining}
        assert {(row.status, bool(row.alert_flag)) for row in remaining} == {
            ("failed", True), ("dead", True), ("pending", False),
            ("running", False), ("succeeded", False),
        }
    finally:
        db.close()


def test_scheduler_task_cleanup_zero_retention_skips():
    db = _session()
    try:
        _add(db, "succeeded", days_ago=365)
        stats = RetentionService(db, now=utcnow()).run(job_run_retention_days=0)
        assert stats["scheduler_tasks"] == 0
        assert db.query(SchedulerTask).count() == 1
    finally:
        db.close()
