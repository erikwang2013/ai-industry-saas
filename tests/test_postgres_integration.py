"""PostgreSQL 16 integration checks gated by AIIS_TEST_DATABASE_URL."""
from __future__ import annotations

import os
import re
import subprocess
import sys
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import inspect, text

ROOT = Path(__file__).resolve().parents[1]


def _required_env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        pytest.skip(f"{name} not set")
    return value


def _run_alembic(database_url: str, *args: str) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "DATABASE_URL": database_url}
    proc = subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode == 0, f"alembic {' '.join(args)} failed:\n{proc.stdout}\n{proc.stderr}"
    return proc


def _alembic_heads(database_url: str) -> set[str]:
    stdout = _run_alembic(database_url, "heads").stdout
    heads = {
        match.group(1)
        for line in stdout.splitlines()
        if (match := re.match(r"^\s*([0-9A-Za-z_]+)\s+\(head\)", line))
    }
    assert heads, stdout
    return heads


def _upgrade_to_head(database_url: str) -> set[str]:
    heads = _alembic_heads(database_url)
    _run_alembic(database_url, "upgrade", "heads" if len(heads) > 1 else "head")
    return heads


def test_postgres_alembic_upgrade_downgrade_upgrade_cycle():
    url = _required_env("AIIS_TEST_DATABASE_URL")
    from app.db import build_engine

    heads = _upgrade_to_head(url)
    engine = build_engine(url)
    try:
        with engine.connect() as conn:
            versions = {row[0] for row in conn.execute(text("SELECT version_num FROM alembic_version"))}
        assert versions == heads
        tables = set(inspect(engine).get_table_names())
        assert {
            "erik_tenants", "erik_console_user", "erik_job_run_state",
            "erik_scheduler_task", "erik_runtime_feature_switch",
        } <= tables
        assert not ({"tenants", "pack_registry", "console_user"} & tables)
    finally:
        engine.dispose()

    _run_alembic(url, "downgrade", "base")
    engine = build_engine(url)
    try:
        tables = set(inspect(engine).get_table_names())
        assert not any(name.startswith("erik_") for name in tables)
        if "alembic_version" in tables:
            with engine.connect() as conn:
                assert conn.execute(text("SELECT count(*) FROM alembic_version")).scalar() == 0
    finally:
        engine.dispose()

    heads = _upgrade_to_head(url)
    engine = build_engine(url)
    try:
        with engine.connect() as conn:
            versions = {row[0] for row in conn.execute(text("SELECT version_num FROM alembic_version"))}
        assert versions == heads
        assert {"erik_tenants", "erik_pack_archive"} <= set(inspect(engine).get_table_names())
    finally:
        engine.dispose()


def test_postgres_json_and_timezone_roundtrip():
    url = _required_env("AIIS_TEST_DATABASE_URL")
    _upgrade_to_head(url)
    from app.db import build_engine, make_session_factory
    from app.models import JobRunState, Tenant
    from app.security import as_utc

    engine = build_engine(url)
    factory = make_session_factory(engine)
    suffix = uuid.uuid4().hex[:10]
    moment = datetime(2026, 1, 10, 20, 0, 10, 123456, tzinfo=timezone(timedelta(hours=8)))
    payload = {"nested": {"list": [1, "中文", True, None]}, "empty": {}}
    tenant_id = row_id = None
    try:
        with factory() as db:
            tenant = Tenant(
                tenant_code=f"pg-rt-{suffix}", name="PG Roundtrip",
                platform="dingtalk", platform_tenant_key=f"rt-{suffix}", status="active",
            )
            db.add(tenant)
            db.flush()
            row = JobRunState(
                job_key=f"itest:roundtrip:{suffix}", run_id=f"rt-{suffix}",
                tenant_id=tenant.id, status="pending", alert_flag=False,
                last_run_at=moment, cursor=payload, payload_summary={"key": "值"},
            )
            db.add(row)
            db.commit()
            tenant_id, row_id = tenant.id, row.id

        with factory() as db:
            stored = db.get(JobRunState, row_id)
            assert stored is not None
            assert stored.cursor == payload
            assert stored.payload_summary == {"key": "值"}
            assert stored.last_run_at.tzinfo is not None
            assert stored.last_run_at == moment
            assert as_utc(stored.last_run_at) == moment.astimezone(timezone.utc)
            assert stored.created_at.tzinfo is not None
            assert db.query(JobRunState).filter(
                JobRunState.id == row_id, JobRunState.last_run_at == moment,
            ).count() == 1
            tenant_row = db.get(Tenant, tenant_id)
            assert tenant_row is not None and tenant_row.created_at.tzinfo is not None
    finally:
        with factory() as db:
            if row_id is not None:
                db.query(JobRunState).filter(JobRunState.id == row_id).delete(synchronize_session=False)
            if tenant_id is not None:
                db.query(Tenant).filter(Tenant.id == tenant_id).delete(synchronize_session=False)
            db.commit()
        engine.dispose()


def test_postgres_global_lock_and_task_queue_concurrency():
    url = _required_env("AIIS_TEST_DATABASE_URL")
    _upgrade_to_head(url)
    from app.config import Settings
    from app.db import build_engine, make_session_factory
    from app.models import JobRunState, SchedulerTask, Tenant
    from app.v1.scheduler_queue import claim_next_task, enqueue_task, mark_success
    from app.v1.scheduler_runner import acquire_global_lock, release_global_lock

    engine = build_engine(url)
    factory = make_session_factory(engine)
    suffix = uuid.uuid4().hex[:10]
    lock_key = f"itest:lock:{suffix}"
    tenant_id = None
    workers = 8
    t0 = datetime(2026, 2, 1, 0, 0, 5, tzinfo=timezone.utc)
    try:
        with factory() as db:
            tenant = Tenant(
                tenant_code=f"pg-lock-{suffix}", name="PG Lock",
                platform="dingtalk", platform_tenant_key=f"lock-{suffix}", status="active",
            )
            db.add(tenant)
            db.commit()
            tenant_id = tenant.id

        barrier = threading.Barrier(workers)

        def try_lock(index: int):
            barrier.wait()
            return acquire_global_lock(
                factory, lock_key, owner_prefix=f"w{index}", ttl_seconds=60, now=t0,
            )

        with ThreadPoolExecutor(max_workers=workers) as pool:
            lock_results = list(pool.map(try_lock, range(workers)))
        acquired = [item for item in lock_results if item["state"] == "acquired"]
        assert len(acquired) == 1
        assert len([item for item in lock_results if item["state"] == "locked"]) == workers - 1
        lock = acquired[0]
        assert lock["row_id"] is not None and lock["owner"]
        release_global_lock(factory, lock_key, lock["row_id"], lock["owner"])
        with factory() as db:
            row = db.get(JobRunState, lock["row_id"])
            assert row is not None and row.lock_owner is None and row.status == "succeeded"

        settings = Settings(scheduler_dedupe_bucket_seconds=60, scheduler_max_attempts=3)
        barrier = threading.Barrier(workers)

        def try_enqueue(index: int):
            barrier.wait()
            return enqueue_task(factory, tenant_id, "notification", settings=settings, now=t0)

        with ThreadPoolExecutor(max_workers=workers) as pool:
            queued = list(pool.map(try_enqueue, range(workers)))
        assert sum(1 for item in queued if item["enqueued"]) == 1
        assert len({item["id"] for item in queued}) == 1
        with factory() as db:
            rows = db.query(SchedulerTask).filter(SchedulerTask.tenant_id == tenant_id).all()
            assert len(rows) == 1 and rows[0].dedupe_key == queued[0]["dedupe_key"]

        for task_type in ("automation", "approval_timeout", "drift"):
            assert enqueue_task(
                factory, tenant_id, task_type, settings=settings, now=t0,
            )["enqueued"] is True

        barrier = threading.Barrier(workers)

        def try_claim(index: int):
            barrier.wait()
            return claim_next_task(
                factory, f"claim-{index}", now=t0, lease_ttl_seconds=60, tenant_concurrency=1,
            )

        with ThreadPoolExecutor(max_workers=workers) as pool:
            claims = list(pool.map(try_claim, range(workers)))
        won = [item for item in claims if item is not None]
        assert len(won) == 1
        assert won[0]["status"] == "running" and won[0]["attempts"] == 1
        assert claim_next_task(
            factory, "other-owner", now=t0, lease_ttl_seconds=60, tenant_concurrency=1,
        ) is None
        assert mark_success(factory, won[0]["id"], won[0]["lock_owner"], now=t0) is True
        next_task = claim_next_task(
            factory, "next-owner", now=t0 + timedelta(seconds=1),
            lease_ttl_seconds=60, tenant_concurrency=1,
        )
        assert next_task is not None and next_task["id"] != won[0]["id"]
        assert next_task["status"] == "running" and next_task["attempts"] == 1
        with factory() as db:
            statuses = sorted(
                row.status for row in
                db.query(SchedulerTask).filter(SchedulerTask.tenant_id == tenant_id).all()
            )
            assert statuses == ["pending", "pending", "running", "succeeded"]
    finally:
        with factory() as db:
            if tenant_id is not None:
                db.query(SchedulerTask).filter(
                    SchedulerTask.tenant_id == tenant_id,
                ).delete(synchronize_session=False)
                db.query(Tenant).filter(Tenant.id == tenant_id).delete(synchronize_session=False)
            db.query(JobRunState).filter(
                JobRunState.job_key == lock_key,
            ).delete(synchronize_session=False)
            db.commit()
        engine.dispose()


def test_postgres_retention_cleanup_keeps_fresh_alerted_and_active_rows():
    url = _required_env("AIIS_TEST_DATABASE_URL")
    _upgrade_to_head(url)
    from app.db import build_engine, make_session_factory, utcnow
    from app.models import ConsoleSession, ConsoleUser, JobRunState, RuntimeAuditLog, SchedulerTask
    from app.v1.retention import RetentionService

    engine = build_engine(url)
    factory = make_session_factory(engine)
    suffix = uuid.uuid4().hex[:10]
    now = utcnow()
    audit_action = f"itest.retention.{suffix}"
    username = f"itest-retention-{suffix}"
    try:
        with factory() as db:
            old_audit = RuntimeAuditLog(
                action=audit_action, object_type="itest",
                created_at=now - timedelta(days=200),
            )
            fresh_audit = RuntimeAuditLog(
                action=audit_action, object_type="itest",
                created_at=now - timedelta(days=1),
            )
            db.add_all([old_audit, fresh_audit])

            job_states = {
                "old_succeeded": ("succeeded", False, 120),
                "old_skipped": ("skipped", False, 120),
                "old_failed": ("failed", False, 120),
                "old_dead": ("dead", False, 120),
                "alert_failed": ("failed", True, 120),
                "alert_dead": ("dead", True, 120),
                "running": ("running", False, 120),
                "pending": ("pending", False, 120),
                "fresh_succeeded": ("succeeded", False, 1),
            }
            jobs = {}
            for name, (status, alert, days) in job_states.items():
                row = JobRunState(
                    job_key=f"itest:retention:{suffix}:{name}",
                    run_id=f"{name}-{suffix}", status=status, alert_flag=alert,
                    created_at=now - timedelta(days=days),
                    updated_at=now - timedelta(days=days),
                )
                db.add(row)
                jobs[name] = row

            task_states = {
                "old_succeeded": ("succeeded", False, 120),
                "old_failed": ("failed", False, 120),
                "old_dead": ("dead", False, 120),
                "alert_failed": ("failed", True, 120),
                "alert_dead": ("dead", True, 120),
                "pending": ("pending", False, 120),
                "running": ("running", False, 120),
                "fresh_succeeded": ("succeeded", False, 1),
            }
            tasks = {}
            for name, (status, alert, days) in task_states.items():
                row = SchedulerTask(
                    tenant_id=None, task_type="drift",
                    dedupe_key=f"itest:retention:{suffix}:{name}",
                    status=status, attempts=1, max_attempts=3,
                    available_at=now - timedelta(days=days),
                    finished_at=now - timedelta(days=days),
                    alert_flag=alert, payload_summary={},
                    created_at=now - timedelta(days=days),
                    updated_at=now - timedelta(days=days),
                )
                db.add(row)
                tasks[name] = row

            user = ConsoleUser(
                username=username, name="Retention", role="platform_admin",
                password_hash="not-a-real-hash",
            )
            db.add(user)
            db.flush()
            expired_session = ConsoleSession(
                user_id=user.id, token_hash=f"expired-{suffix}",
                expires_at=now - timedelta(days=1),
            )
            active_session = ConsoleSession(
                user_id=user.id, token_hash=f"active-{suffix}",
                expires_at=now + timedelta(hours=1),
            )
            db.add_all([expired_session, active_session])
            db.commit()
            ids = {
                "old_audit": old_audit.id, "fresh_audit": fresh_audit.id,
                "deleted_jobs": [jobs[name].id for name in (
                    "old_succeeded", "old_skipped", "old_failed", "old_dead",
                )],
                "kept_jobs": [jobs[name].id for name in (
                    "alert_failed", "alert_dead", "running", "pending", "fresh_succeeded",
                )],
                "deleted_tasks": [tasks[name].id for name in (
                    "old_succeeded", "old_failed", "old_dead",
                )],
                "kept_tasks": [tasks[name].id for name in (
                    "alert_failed", "alert_dead", "pending", "running", "fresh_succeeded",
                )],
                "expired_session": expired_session.id,
                "active_session": active_session.id,
            }

        with factory() as db:
            stats = RetentionService(db, batch_size=2, now=now).run(
                audit_log_retention_days=180, job_run_retention_days=90,
                session_retention_days=0,
            )
        assert stats["errors"] == []
        assert stats["sessions"] >= 1 and stats["audit_logs"] >= 1
        assert stats["job_runs"] >= 4 and stats["scheduler_tasks"] >= 3

        with factory() as db:
            assert db.get(RuntimeAuditLog, ids["old_audit"]) is None
            assert db.get(RuntimeAuditLog, ids["fresh_audit"]) is not None
            for row_id in ids["deleted_jobs"]:
                assert db.get(JobRunState, row_id) is None
            for row_id in ids["kept_jobs"]:
                assert db.get(JobRunState, row_id) is not None
            for row_id in ids["deleted_tasks"]:
                assert db.get(SchedulerTask, row_id) is None
            for row_id in ids["kept_tasks"]:
                assert db.get(SchedulerTask, row_id) is not None
            assert db.get(ConsoleSession, ids["expired_session"]) is None
            assert db.get(ConsoleSession, ids["active_session"]) is not None
    finally:
        with factory() as db:
            db.query(RuntimeAuditLog).filter(
                RuntimeAuditLog.action == audit_action,
            ).delete(synchronize_session=False)
            db.query(JobRunState).filter(
                JobRunState.job_key.like(f"itest:retention:{suffix}:%"),
            ).delete(synchronize_session=False)
            db.query(SchedulerTask).filter(
                SchedulerTask.dedupe_key.like(f"itest:retention:{suffix}:%"),
            ).delete(synchronize_session=False)
            db.query(ConsoleSession).filter(
                ConsoleSession.token_hash.in_([f"expired-{suffix}", f"active-{suffix}"]),
            ).delete(synchronize_session=False)
            db.query(ConsoleUser).filter(
                ConsoleUser.username == username,
            ).delete(synchronize_session=False)
            db.commit()
        engine.dispose()


def test_postgres_pool_reuses_connections_and_limits_concurrency():
    url = _required_env("AIIS_TEST_DATABASE_URL")
    _upgrade_to_head(url)
    from sqlalchemy.exc import TimeoutError as SATimeoutError
    from sqlalchemy.pool import QueuePool

    from app.config import Settings
    from app.db import build_engine, make_session_factory
    from app.models import RuntimeAuditLog

    settings = Settings(
        database_url=url, db_pool_size=2, db_max_overflow=1,
        db_pool_timeout=1, db_pool_recycle=120, db_pool_pre_ping=True,
    )
    engine = build_engine(url, settings=settings)
    action = f"itest.pool.{uuid.uuid4().hex}"
    try:
        assert isinstance(engine.pool, QueuePool)
        assert engine.pool.size() == 2
        assert engine.pool._max_overflow == 1
        assert engine.pool._timeout == 1
        assert engine.pool._recycle == 120
        assert engine.pool._pre_ping is True

        with engine.connect() as conn:
            first_pid = conn.execute(text("SELECT pg_backend_pid()")).scalar()
            assert conn.execute(text("SELECT 1")).scalar() == 1
        assert engine.pool.checkedout() == 0
        with engine.connect() as conn:
            assert conn.execute(text("SELECT pg_backend_pid()")).scalar() == first_pid
        assert engine.pool.checkedout() == 0

        held = [engine.connect() for _ in range(3)]
        try:
            assert engine.pool.checkedout() == 3
            with pytest.raises(SATimeoutError):
                engine.connect()
        finally:
            for conn in held:
                conn.close()
        assert engine.pool.checkedout() == 0

        factory = make_session_factory(engine)

        def read_write(_index: int) -> None:
            with factory() as db:
                db.add(RuntimeAuditLog(action=action, object_type="itest", result="ok"))
                db.commit()
            with factory() as db:
                assert db.query(RuntimeAuditLog).filter(
                    RuntimeAuditLog.action == action,
                ).count() >= 1

        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(read_write, range(8)))
        assert engine.pool.checkedout() == 0
        with engine.connect() as conn:
            count = conn.execute(
                text("SELECT count(*) FROM erik_runtime_audit_log WHERE action = :action"),
                {"action": action},
            ).scalar()
            assert count == 8
    finally:
        with engine.begin() as conn:
            conn.execute(
                text("DELETE FROM erik_runtime_audit_log WHERE action = :action"),
                {"action": action},
            )
        engine.dispose()
