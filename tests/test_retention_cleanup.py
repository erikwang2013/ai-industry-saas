"""Runtime retention cleanup, CLI entry and backup maintenance integration tests."""
from __future__ import annotations

import asyncio
import json
import uuid
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401
from app.cli import build_parser, main as cli_main
from app.config import Settings
from app.db import Base, build_engine, init_db, make_session_factory, utcnow
from app.models import ConsoleSession, ConsoleUser, JobRunState, RuntimeAuditLog
from app.v1 import backup_runner
from app.v1.retention import RetentionService, run_retention_cycle


@pytest.fixture
def session_factory():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    yield factory
    engine.dispose()


@pytest.fixture
def db(session_factory):
    session = session_factory()
    yield session
    session.close()


def _add_audits(db, ages_days: list[int]) -> list[RuntimeAuditLog]:
    rows = [
        RuntimeAuditLog(
            action="retention.test", object_type="test",
            created_at=utcnow() - timedelta(days=age),
        )
        for age in ages_days
    ]
    db.add_all(rows)
    db.commit()
    return rows


def _add_job(db, status: str, *, days_ago: int = 120,
             alert_flag: bool = False) -> JobRunState:
    created = utcnow() - timedelta(days=days_ago)
    row = JobRunState(
        job_key="retention:test", run_id=f"run-{uuid.uuid4().hex}",
        status=status, alert_flag=alert_flag, created_at=created, updated_at=created,
    )
    db.add(row)
    db.commit()
    return row


def _add_user(db) -> ConsoleUser:
    user = ConsoleUser(
        username="admin", name="Admin", role="platform_admin",
        password_hash="not-a-real-hash",
    )
    db.add(user)
    db.commit()
    return user


def _add_session(db, user: ConsoleUser, *, expires_delta: timedelta) -> ConsoleSession:
    row = ConsoleSession(
        user_id=user.id, token_hash=uuid.uuid4().hex,
        expires_at=utcnow() + expires_delta,
    )
    db.add(row)
    db.commit()
    return row


def test_expired_audit_logs_deleted_and_fresh_kept(db):
    _old, fresh = _add_audits(db, [200, 1])
    fresh_id = fresh.id
    stats = RetentionService(db, batch_size=100, now=utcnow()).run(audit_log_retention_days=180)
    assert stats["audit_logs"] == 1
    assert stats["batches"] == 1
    assert stats["errors"] == []
    assert [row[0] for row in db.query(RuntimeAuditLog.id).all()] == [fresh_id]


def test_retention_days_zero_skips_audit_and_job_cleanup(db):
    _add_audits(db, [365])
    _add_job(db, "succeeded", days_ago=365)
    stats = RetentionService(db, now=utcnow()).run(
        audit_log_retention_days=0, job_run_retention_days=0, session_retention_days=0,
    )
    assert stats["audit_logs"] == 0
    assert stats["job_runs"] == 0
    assert stats["batches"] == 0
    assert db.query(RuntimeAuditLog).count() == 1
    assert db.query(JobRunState).count() == 1


def test_job_run_cleanup_only_removes_unflagged_terminal_rows(db):
    for status, alert in (("succeeded", False), ("skipped", False),
                          ("failed", False), ("dead", False)):
        _add_job(db, status, days_ago=120, alert_flag=alert)
    for status, alert in (("failed", True), ("dead", True),
                          ("running", False), ("pending", False)):
        _add_job(db, status, days_ago=120, alert_flag=alert)
    fresh = _add_job(db, "succeeded", days_ago=1)
    fresh_id = fresh.id

    stats = RetentionService(db, now=utcnow()).run(job_run_retention_days=90)
    assert stats["job_runs"] == 4
    assert stats["batches"] == 1
    remaining = db.query(JobRunState).all()
    assert len(remaining) == 5
    assert fresh_id in {row.id for row in remaining}
    assert {(row.status, bool(row.alert_flag)) for row in remaining} == {
        ("failed", True), ("dead", True), ("running", False),
        ("pending", False), ("succeeded", False),
    }


def test_expired_sessions_deleted_and_active_kept(db):
    user = _add_user(db)
    _expired = _add_session(db, user, expires_delta=-timedelta(hours=1))
    active = _add_session(db, user, expires_delta=timedelta(hours=1))
    active_id = active.id
    stats = RetentionService(db, now=utcnow()).run(session_retention_days=0)
    assert stats["sessions"] == 1
    assert [row[0] for row in db.query(ConsoleSession.id).all()] == [active_id]


def test_session_retention_days_applies_grace_period(db):
    user = _add_user(db)
    _add_session(db, user, expires_delta=-timedelta(days=10))
    recent = _add_session(db, user, expires_delta=-timedelta(days=2))
    active = _add_session(db, user, expires_delta=timedelta(days=1))
    kept_ids = {recent.id, active.id}
    stats = RetentionService(db, now=utcnow()).run(session_retention_days=7)
    assert stats["sessions"] == 1
    assert {row[0] for row in db.query(ConsoleSession.id).all()} == kept_ids


def test_audit_cleanup_respects_batch_size(db):
    _add_audits(db, [30] * 5)
    stats = RetentionService(db, batch_size=2, now=utcnow()).run(audit_log_retention_days=10)
    assert stats["audit_logs"] == 5
    assert stats["batches"] == 3
    assert db.query(RuntimeAuditLog).count() == 0


def test_retention_cleanup_is_idempotent(db):
    user = _add_user(db)
    _add_audits(db, [200])
    _add_job(db, "succeeded", days_ago=200)
    _add_session(db, user, expires_delta=-timedelta(days=1))
    service = RetentionService(db, now=utcnow())
    first = service.run(
        audit_log_retention_days=180, job_run_retention_days=90, session_retention_days=0,
    )
    assert (first["sessions"], first["audit_logs"], first["job_runs"]) == (1, 1, 1)
    assert first["batches"] == 3
    second = service.run(
        audit_log_retention_days=180, job_run_retention_days=90, session_retention_days=0,
    )
    assert (second["sessions"], second["audit_logs"],
            second["job_runs"], second["batches"]) == (0, 0, 0, 0)
    assert second["errors"] == []


def test_cleanup_failure_in_one_target_is_isolated(db):
    user = _add_user(db)
    _add_audits(db, [200])
    _add_job(db, "succeeded", days_ago=200)
    _add_session(db, user, expires_delta=-timedelta(days=1))
    service = RetentionService(db, now=utcnow())

    def boom(_days):
        raise RuntimeError("audit cleanup failed")

    service.cleanup_audit_logs = boom
    stats = service.run(
        audit_log_retention_days=180, job_run_retention_days=90, session_retention_days=0,
    )
    assert stats["sessions"] == 1
    assert stats["job_runs"] == 1
    assert stats["audit_logs"] == 0
    assert stats["batches"] == 2
    assert len(stats["errors"]) == 1
    assert stats["errors"][0]["target"] == "audit_logs"
    assert "audit cleanup failed" in stats["errors"][0]["error"]
    assert db.query(RuntimeAuditLog).count() == 1
    assert db.query(JobRunState).count() == 0
    assert db.query(ConsoleSession).count() == 0


async def test_run_retention_cycle_reads_settings_and_respects_toggle(session_factory):
    with session_factory() as db:
        _add_audits(db, [200])
    disabled = Settings(
        retention_enabled=False, audit_log_retention_days=30,
        job_run_retention_days=30, session_retention_days=0, retention_batch_size=10,
    )
    stats = await run_retention_cycle(session_factory, disabled)
    assert stats["audit_logs"] == 0 and stats["batches"] == 0
    with session_factory() as db:
        assert db.query(RuntimeAuditLog).count() == 1

    enabled = Settings(
        retention_enabled=True, audit_log_retention_days=30,
        job_run_retention_days=30, session_retention_days=0, retention_batch_size=10,
    )
    stats = await run_retention_cycle(session_factory, enabled)
    assert stats["audit_logs"] == 1
    assert stats["errors"] == []
    with session_factory() as db:
        assert db.query(RuntimeAuditLog).count() == 0


def test_cli_retention_parser_and_run(tmp_path, monkeypatch, capsys):
    parser = build_parser()
    args = parser.parse_args(["retention", "run"])
    assert args.command == "retention"
    assert args.retention_command == "run"

    url = f"sqlite:///{tmp_path / 'retention.db'}"
    engine = build_engine(url)
    init_db(engine)
    factory = make_session_factory(engine)
    with factory() as db:
        _add_audits(db, [400])
    engine.dispose()

    settings = Settings(
        database_url=url, app_env="test", snapshot_dir=str(tmp_path),
        retention_enabled=True, audit_log_retention_days=180,
        job_run_retention_days=90, session_retention_days=0, retention_batch_size=100,
    )
    monkeypatch.setattr("app.cli.get_settings", lambda: settings)

    assert cli_main(["retention", "run"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["audit_logs"] == 1
    assert payload["errors"] == []

    check_engine = build_engine(url)
    check_factory = make_session_factory(check_engine)
    with check_factory() as db:
        assert db.query(RuntimeAuditLog).count() == 0
    check_engine.dispose()


async def test_run_maintenance_cycle_runs_backup_and_retention(session_factory, tmp_path):
    with session_factory() as db:
        _add_audits(db, [200])
    settings = Settings(
        backup_enabled=True, backup_retention_days=30, snapshot_dir=str(tmp_path),
        retention_enabled=True, audit_log_retention_days=180,
        job_run_retention_days=90, session_retention_days=0, retention_batch_size=100,
    )
    result = await backup_runner.run_maintenance_cycle(session_factory, settings)
    assert result["exported"] == {"exported": 0, "failed": 0, "items": []}
    assert result["pruned"]["removed"] == 0
    assert result["retention"]["audit_logs"] == 1
    with session_factory() as db:
        assert db.query(RuntimeAuditLog).count() == 0


async def test_maintenance_cycle_survives_retention_failure(monkeypatch):
    async def fake_backup(session_factory, settings, adapter_factory=None, **kwargs):
        return {"exported": {"exported": 1, "failed": 0}, "pruned": {"removed": 0}}

    async def boom(session_factory, settings):
        raise RuntimeError("retention down")

    monkeypatch.setattr(backup_runner, "run_backup_cycle", fake_backup)
    monkeypatch.setattr("app.v1.retention.run_retention_cycle", boom)
    settings = Settings(retention_enabled=True)
    result = await backup_runner.run_maintenance_cycle(lambda: None, settings)
    assert result["exported"]["exported"] == 1
    assert result["retention"]["errors"][0]["target"] == "cycle"
    assert "retention down" in result["retention"]["errors"][0]["error"]


async def test_auto_backup_loop_uses_maintenance_cycle(monkeypatch):
    calls = []

    async def fake_maintenance(session_factory, settings, adapter_factory=None, **kwargs):
        calls.append(kwargs)
        return {
            "exported": {"exported": 0, "failed": 0},
            "pruned": {"removed": 0},
            "retention": {"sessions": 0, "audit_logs": 0, "job_runs": 0,
                          "batches": 0, "errors": []},
        }

    monkeypatch.setattr(backup_runner, "run_maintenance_cycle", fake_maintenance)
    settings = Settings(
        backup_enabled=True, backup_interval_seconds=0.01,
        snapshot_dir="/tmp/snapshots",
    )
    fake_app = SimpleNamespace(state=SimpleNamespace(
        settings=settings, session_factory=None, adapter_factory=None,
        snapshot_dir="/tmp/snapshots",
    ))
    task = asyncio.create_task(backup_runner.auto_backup_loop(fake_app))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert calls and calls[0]["actor"] == "system:auto-backup"
    assert calls[0]["snapshot_dir"] == "/tmp/snapshots"
