"""Scheduler lock lease renewal/heartbeat and scheduler CLI tests."""
from __future__ import annotations

import asyncio
import json
from datetime import timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401
from app import cli
from app.config import Settings
from app.db import Base, utcnow
from app.models import JobRunState
from app.v1 import scheduler_runner


@pytest.fixture
def session_factory():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    yield factory
    engine.dispose()


def test_renew_global_lock_only_by_owner(session_factory):
    lock = scheduler_runner.acquire_global_lock(
        session_factory, "scheduler:global", owner_prefix="test", ttl_seconds=60,
    )
    assert lock["state"] == "acquired"
    with session_factory() as db:
        row = db.get(JobRunState, lock["row_id"])
        before = row.lock_expires_at
    assert scheduler_runner.renew_global_lock(
        session_factory, "scheduler:global", lock["row_id"], "wrong-owner", 120,
    ) is False
    assert scheduler_runner.renew_global_lock(
        session_factory, "scheduler:global", lock["row_id"], lock["owner"], 120,
        now=utcnow() + timedelta(seconds=10),
    ) is True
    with session_factory() as db:
        row = db.get(JobRunState, lock["row_id"])
        assert row.lock_expires_at > before
        assert row.lock_owner == lock["owner"]
    scheduler_runner.release_global_lock(
        session_factory, "scheduler:global", lock["row_id"], lock["owner"],
    )
    assert scheduler_runner.renew_global_lock(
        session_factory, "scheduler:global", lock["row_id"], lock["owner"], 120,
    ) is False


async def test_lock_heartbeat_extends_lease_until_stopped(session_factory):
    lock = scheduler_runner.acquire_global_lock(
        session_factory, "scheduler:global", owner_prefix="test", ttl_seconds=30,
    )
    with session_factory() as db:
        initial = db.get(JobRunState, lock["row_id"]).lock_expires_at
    heartbeat = scheduler_runner.start_lock_heartbeat(
        session_factory, "scheduler:global", lock, 30, interval_seconds=0.01,
    )
    assert heartbeat is not None
    await asyncio.sleep(0.06)
    with session_factory() as db:
        extended = db.get(JobRunState, lock["row_id"]).lock_expires_at
    assert extended > initial
    await scheduler_runner.stop_lock_heartbeat(heartbeat)
    scheduler_runner.release_global_lock(
        session_factory, "scheduler:global", lock["row_id"], lock["owner"],
    )

    unavailable = scheduler_runner.start_lock_heartbeat(
        session_factory, "scheduler:global", {"state": "locked"}, 30,
    )
    assert unavailable is None


def test_scheduler_cli_run_and_status(tmp_path, monkeypatch, capsys):
    settings = Settings(
        database_url=f"sqlite:///{tmp_path}/scheduler-cli.db",
        adapter_mode="memory",
        scheduler_lock_ttl_seconds=60,
    )
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    assert cli.main(["scheduler", "run"]) == 0
    stats = json.loads(capsys.readouterr().out)
    assert stats["tenants_processed"] == 0 and stats["errors"] == []

    assert cli.main(["scheduler", "status"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["job_key"] == "scheduler:global"
    assert status["status"] == "succeeded"
    assert status["lock_owner"] is None


def test_scheduler_cli_returns_nonzero_when_cycle_has_errors(tmp_path, monkeypatch, capsys):
    settings = Settings(
        database_url=f"sqlite:///{tmp_path}/scheduler-cli-err.db",
        adapter_mode="memory",
    )
    monkeypatch.setattr(cli, "get_settings", lambda: settings)

    async def boom(*args, **kwargs):
        return {"tenants_processed": 1, "errors": [{"task": "cycle", "error": "boom"}]}

    monkeypatch.setattr(scheduler_runner, "run_scheduler_cycle", boom)
    assert cli.main(["scheduler", "run"]) == 1
    assert json.loads(capsys.readouterr().out)["errors"][0]["error"] == "boom"
