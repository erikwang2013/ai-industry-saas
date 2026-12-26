"""Persistent scheduler queue: dedupe, leases, retries, concurrency, CLI/API and migration."""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401
from app import cli
from app.adapters.registry import reset_adapters
from app.config import Settings
from app.db import Base, build_engine, init_db, make_session_factory, utcnow
from app.errors import AppError
from app.main import create_app
from app.models import (
    ConsoleUser, JobRunState, PackRegistry, RuntimeAuditLog, SchedulerTask, Tenant,
    TenantPackBinding,
)
from app.security import as_utc, hash_password
from app.v1 import scheduler_runner
from app.v1.scheduler_queue import (
    SchedulerTaskError, claim_next_task, drain_due_tasks, enqueue_task,
    execute_claimed_task, heartbeat_task, list_tasks, mark_failure, mark_success,
    retry_task,
)

ROOT = Path(__file__).resolve().parents[1]
T0 = datetime(2026, 1, 10, 12, 0, 10, tzinfo=timezone.utc)


def _iso_dt(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else as_utc(parsed)


@pytest.fixture
def session_factory():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    yield factory
    engine.dispose()


def _seed_tenant(factory, code="t1") -> int:
    with factory() as db:
        if db.query(PackRegistry).filter_by(pack_id="TEST", version="1.0.0").first() is None:
            db.add(PackRegistry(
                pack_id="TEST", version="1.0.0", name="Test", core_version_range=">=1.0",
                manifest={"definitions": {}}, manifest_checksum="checksum", status="published",
            ))
        tenant = Tenant(
            tenant_code=code, name=code, platform="test",
            platform_tenant_key=f"key-{code}", status="active", timezone="Asia/Shanghai",
        )
        db.add(tenant)
        db.flush()
        db.add(TenantPackBinding(
            tenant_id=tenant.id, pack_id="TEST", pack_version="1.0.0",
            binding_status="active", resource_namespace=f"t{tenant.id}",
        ))
        db.commit()
        return tenant.id


def _task(db, **overrides) -> SchedulerTask:
    values = {
        "tenant_id": None, "task_type": "notification",
        "dedupe_key": f"manual:{overrides.get('task_type', 'notification')}:{utcnow().timestamp()}",
        "status": "pending", "attempts": 0, "max_attempts": 3,
        "available_at": utcnow(), "payload_summary": {}, "alert_flag": False,
    }
    values.update(overrides)
    row = SchedulerTask(**values)
    db.add(row)
    db.flush()
    return row


def test_enqueue_dedupe_by_tenant_type_and_time_bucket(session_factory):
    settings = Settings(scheduler_dedupe_bucket_seconds=60, scheduler_max_attempts=3)
    first = enqueue_task(session_factory, 1, "notification", settings=settings, now=T0)
    assert first["enqueued"] is True and first["id"] and first["max_attempts"] == 3
    assert first["dedupe_key"] == f"1:notification:{int(T0.timestamp() // 60)}"

    same_bucket = enqueue_task(
        session_factory, 1, "notification", settings=settings, now=T0 + timedelta(seconds=20),
    )
    assert same_bucket["enqueued"] is False and same_bucket["id"] == first["id"]
    assert enqueue_task(session_factory, 1, "automation", settings=settings, now=T0)["enqueued"] is True
    assert enqueue_task(session_factory, 2, "notification", settings=settings, now=T0)["enqueued"] is True
    next_bucket = enqueue_task(
        session_factory, 1, "notification", settings=settings, now=T0 + timedelta(seconds=60),
    )
    assert next_bucket["enqueued"] is True and next_bucket["id"] != first["id"]

    custom = enqueue_task(
        session_factory, 3, "drift",
        settings=Settings(scheduler_dedupe_bucket_seconds=30, scheduler_max_attempts=5), now=T0,
    )
    assert custom["max_attempts"] == 5
    with session_factory() as db:
        row = db.get(SchedulerTask, first["id"])
        assert row.status == "pending" and row.attempts == 0
        assert row.lock_owner is None and row.alert_flag is False
        assert as_utc(row.available_at) == as_utc(T0)
        assert row.payload_summary == {"cycle_bucket": int(T0.timestamp() // 60)}

    with pytest.raises(ValueError):
        enqueue_task(session_factory, 1, "bogus")
    assert enqueue_task(None, 1, "notification")["enqueued"] is False


def test_claim_success_retry_backoff_and_dead_letter(session_factory):
    settings = Settings(scheduler_max_attempts=2, scheduler_retry_base_seconds=10)
    enqueued = enqueue_task(session_factory, 1, "notification", settings=settings, now=T0)
    claimed = claim_next_task(session_factory, "w1", now=T0, lease_ttl_seconds=30)
    assert claimed["id"] == enqueued["id"] and claimed["status"] == "running"
    assert claimed["attempts"] == 1 and claimed["lock_owner"] == "w1"
    assert _iso_dt(claimed["lock_expires_at"]) == T0 + timedelta(seconds=30)
    assert _iso_dt(claimed["started_at"]) == T0
    assert mark_success(session_factory, claimed["id"], "w1", now=T0 + timedelta(seconds=1)) is True
    assert mark_success(session_factory, claimed["id"], "w1") is False
    with session_factory() as db:
        row = db.get(SchedulerTask, claimed["id"])
        assert row.status == "succeeded" and row.lock_owner is None
        assert row.finished_at is not None and row.last_error is None and row.alert_flag is False
    assert claim_next_task(session_factory, "w2", now=T0) is None

    failed_task = enqueue_task(
        session_factory, 1, "automation", settings=settings, now=T0,
    )
    claimed = claim_next_task(session_factory, "w1", now=T0, lease_ttl_seconds=30)
    assert claimed["id"] == failed_task["id"] and claimed["attempts"] == 1
    outcome = mark_failure(
        session_factory, claimed["id"], "w1", "RuntimeError: boom",
        retryable=True, settings=settings, now=T0,
    )
    assert outcome == {"status": "pending", "attempts": 1, "alert_flag": False, "retry_in": 10.0}
    with session_factory() as db:
        row = db.get(SchedulerTask, claimed["id"])
        assert row.status == "pending" and row.alert_flag is False
        assert row.last_error == "RuntimeError: boom"
        assert as_utc(row.available_at) == as_utc(T0 + timedelta(seconds=10))
    assert claim_next_task(session_factory, "w2", now=T0 + timedelta(seconds=9)) is None

    second = claim_next_task(session_factory, "w2", now=T0 + timedelta(seconds=10), lease_ttl_seconds=30)
    assert second["id"] == claimed["id"] and second["attempts"] == 2
    outcome = mark_failure(
        session_factory, second["id"], "w2", "RuntimeError: boom again",
        retryable=True, settings=settings, now=T0 + timedelta(seconds=10),
    )
    assert outcome == {"status": "dead", "attempts": 2, "alert_flag": True, "retry_in": 0.0}
    with session_factory() as db:
        row = db.get(SchedulerTask, second["id"])
        assert row.status == "dead" and row.alert_flag is True
        assert row.lock_owner is None and row.finished_at is not None
        assert row.last_error == "RuntimeError: boom again"

    non_retryable = enqueue_task(
        session_factory, 1, "approval_timeout",
        settings=Settings(scheduler_max_attempts=3), now=T0 + timedelta(minutes=5),
    )
    claimed = claim_next_task(session_factory, "w3", now=T0 + timedelta(minutes=5), lease_ttl_seconds=30)
    assert claimed["id"] == non_retryable["id"]
    outcome = mark_failure(
        session_factory, claimed["id"], "w3", "bad config",
        retryable=False, settings=settings, now=T0 + timedelta(minutes=5),
    )
    assert outcome["status"] == "dead" and outcome["alert_flag"] is True and outcome["attempts"] == 1


def test_manual_retry_resets_dead_and_validates_status(session_factory):
    with session_factory() as db:
        dead = _task(db, status="dead", attempts=3, alert_flag=True, last_error="fatal",
                     finished_at=utcnow(), lock_owner="old")
        pending = _task(db, status="pending")
        succeeded = _task(db, status="succeeded")
        db.commit()
        dead_id, pending_id, succeeded_id = dead.id, pending.id, succeeded.id

    with session_factory() as db:
        before, row = retry_task(db, dead_id, now=T0)
        assert before == {"status": "dead", "attempts": 3, "alert_flag": True}
        assert row.status == "pending" and row.attempts == 0 and row.alert_flag is False
        assert row.last_error is None and row.lock_owner is None
        assert row.started_at is None and row.finished_at is None
        assert as_utc(row.available_at) == as_utc(T0)
    with session_factory() as db:
        assert db.get(SchedulerTask, dead_id).status == "pending"
        for bad_id in (pending_id, succeeded_id):
            with pytest.raises(AppError) as exc:
                retry_task(db, bad_id)
            assert exc.value.status_code == 409 and exc.value.code == "CONFLICT"
        with pytest.raises(AppError) as exc:
            retry_task(db, 99999)
        assert exc.value.status_code == 404


def test_lease_conflict_heartbeat_and_expired_reclaim(session_factory):
    enqueued = enqueue_task(
        session_factory, 1, "notification",
        settings=Settings(scheduler_max_attempts=3), now=T0,
    )
    first = claim_next_task(session_factory, "w1", now=T0, lease_ttl_seconds=30)
    assert first["id"] == enqueued["id"]
    assert claim_next_task(session_factory, "w2", now=T0 + timedelta(seconds=5)) is None
    assert heartbeat_task(session_factory, first["id"], "w2", lease_ttl_seconds=30,
                          now=T0 + timedelta(seconds=5)) is False
    assert heartbeat_task(session_factory, first["id"], "w1", lease_ttl_seconds=30,
                          now=T0 + timedelta(seconds=5)) is True
    with session_factory() as db:
        row = db.get(SchedulerTask, first["id"])
        assert as_utc(row.lock_expires_at) == as_utc(T0 + timedelta(seconds=35))
    assert claim_next_task(session_factory, "w2", now=T0 + timedelta(seconds=34)) is None

    takeover = claim_next_task(
        session_factory, "w2", now=T0 + timedelta(seconds=36), lease_ttl_seconds=30,
    )
    assert takeover["id"] == first["id"] and takeover["lock_owner"] == "w2"
    assert takeover["attempts"] == 2
    assert _iso_dt(takeover["started_at"]) == T0 + timedelta(seconds=36)
    assert mark_success(session_factory, first["id"], "w1") is False
    assert heartbeat_task(session_factory, first["id"], "w1") is False
    lost = mark_failure(session_factory, first["id"], "w1", "late", settings=Settings(), now=T0)
    assert lost["status"] == "lease_lost"
    with session_factory() as db:
        row = db.get(SchedulerTask, first["id"])
        assert row.status == "running" and row.lock_owner == "w2" and row.attempts == 2


def test_expired_lease_at_max_attempts_reaped_as_dead_with_alert(session_factory):
    enqueued = enqueue_task(
        session_factory, 1, "automation",
        settings=Settings(scheduler_max_attempts=1), now=T0,
    )
    claimed = claim_next_task(session_factory, "w1", now=T0, lease_ttl_seconds=10)
    assert claimed["id"] == enqueued["id"] and claimed["attempts"] == 1
    assert claim_next_task(
        session_factory, "w2", now=T0 + timedelta(seconds=11), lease_ttl_seconds=10,
    ) is None
    with session_factory() as db:
        row = db.get(SchedulerTask, enqueued["id"])
        assert row.status == "dead" and row.alert_flag is True
        assert row.lock_owner is None and row.lock_expires_at is None
        assert row.finished_at is not None and row.last_error == "lease expired"


def test_tenant_concurrency_limits_running_tasks(session_factory):
    settings = Settings(scheduler_tenant_concurrency=1, scheduler_max_attempts=2)
    t1_first = enqueue_task(session_factory, 1, "notification", settings=settings, now=T0)
    t1_second = enqueue_task(session_factory, 1, "automation", settings=settings, now=T0)
    t2_first = enqueue_task(session_factory, 2, "notification", settings=settings, now=T0)
    claimed_first = claim_next_task(
        session_factory, "w1", now=T0, lease_ttl_seconds=60, tenant_concurrency=1,
    )
    assert claimed_first["id"] == t1_first["id"]
    claimed_other = claim_next_task(
        session_factory, "w2", now=T0, lease_ttl_seconds=60, tenant_concurrency=1,
    )
    assert claimed_other["id"] == t2_first["id"]
    assert claim_next_task(
        session_factory, "w3", now=T0, lease_ttl_seconds=60, tenant_concurrency=1,
    ) is None
    assert mark_success(session_factory, claimed_first["id"], "w1") is True
    claimed_second = claim_next_task(
        session_factory, "w2", now=T0 + timedelta(seconds=1), lease_ttl_seconds=60,
        tenant_concurrency=1,
    )
    assert claimed_second["id"] == t1_second["id"]


def test_tenant_concurrency_allows_parallel_when_configured(session_factory):
    settings = Settings(scheduler_tenant_concurrency=2)
    first = enqueue_task(session_factory, 1, "notification", settings=settings, now=T0)
    second = enqueue_task(session_factory, 1, "drift", settings=settings, now=T0)
    claimed_a = claim_next_task(
        session_factory, "w1", now=T0, lease_ttl_seconds=60, tenant_concurrency=2,
    )
    claimed_b = claim_next_task(
        session_factory, "w2", now=T0, lease_ttl_seconds=60, tenant_concurrency=2,
    )
    assert {claimed_a["id"], claimed_b["id"]} == {first["id"], second["id"]}
    assert claim_next_task(
        session_factory, "w3", now=T0, lease_ttl_seconds=60, tenant_concurrency=2,
    ) is None


async def test_drain_isolates_timeout_and_non_retryable_failures(session_factory):
    settings = Settings(
        scheduler_tenant_concurrency=3, scheduler_max_attempts=2,
        scheduler_retry_base_seconds=5, scheduler_task_timeout_seconds=0.02,
        scheduler_task_lease_ttl_seconds=5,
    )
    enqueue_task(session_factory, 1, "notification", settings=settings, now=T0)
    enqueue_task(session_factory, 1, "automation", settings=settings, now=T0)
    enqueue_task(session_factory, 1, "approval_timeout", settings=settings, now=T0)
    drift_ran = []

    async def handler(task, stats):
        if task["task_type"] == "notification":
            await asyncio.sleep(0.2)
        elif task["task_type"] == "automation":
            raise SchedulerTaskError("bad rule", task_label="automation", retryable=False)
        else:
            drift_ran.append(task["id"])

    stats = {"queue": {"enqueued": 0, "deduped": 0, "claimed": 0, "succeeded": 0,
                       "failed": 0, "retried": 0, "dead": 0}, "errors": []}
    summary = await drain_due_tasks(
        session_factory, settings, handler, stats, actor="test", now=T0,
    )
    assert summary == {"claimed": 3, "succeeded": 1, "failed": 2, "retried": 1, "dead": 1}
    assert stats["queue"]["claimed"] == 3 and stats["queue"]["succeeded"] == 1
    assert stats["queue"]["failed"] == 2 and stats["queue"]["retried"] == 1
    assert stats["queue"]["dead"] == 1
    assert len(drift_ran) == 1
    error_tasks = {e["task"] for e in stats["errors"]}
    assert error_tasks == {"notifications", "automation"}
    timeout_error = next(e["error"] for e in stats["errors"] if e["task"] == "notifications")
    assert "TimeoutError" in timeout_error and "timed out" in timeout_error
    with session_factory() as db:
        rows = {r.task_type: r for r in db.query(SchedulerTask).all()}
        assert rows["notification"].status == "pending"
        assert rows["notification"].attempts == 1
        assert "timed out" in rows["notification"].last_error
        assert as_utc(rows["notification"].available_at) == as_utc(T0 + timedelta(seconds=5))
        assert rows["automation"].status == "dead" and rows["automation"].alert_flag is True
        assert rows["automation"].attempts == 1 and "bad rule" in rows["automation"].last_error
        assert rows["approval_timeout"].status == "succeeded"


async def test_execute_claimed_task_heartbeat_extends_lease(session_factory):
    settings = Settings(
        scheduler_task_lease_ttl_seconds=0.15, scheduler_task_timeout_seconds=5,
    )
    enqueued = enqueue_task(session_factory, 1, "notification", settings=settings, now=T0)
    claimed = claim_next_task(
        session_factory, "w-hb", now=T0, lease_ttl_seconds=0.15, tenant_concurrency=1,
    )
    assert claimed["id"] == enqueued["id"]
    initial_expiry = _iso_dt(claimed["lock_expires_at"])
    observed = {}

    async def handler(task, stats):
        await asyncio.sleep(0.13)
        with session_factory() as db:
            row = db.get(SchedulerTask, task["id"])
            observed["owner"] = row.lock_owner
            observed["expiry"] = as_utc(row.lock_expires_at)
        return None

    result = await execute_claimed_task(
        session_factory, claimed, handler, settings, now=T0,
    )
    assert result["status"] == "succeeded"
    assert observed["owner"] == "w-hb"
    assert observed["expiry"] > initial_expiry
    with session_factory() as db:
        row = db.get(SchedulerTask, enqueued["id"])
        assert row.status == "succeeded" and row.lock_owner is None


async def test_run_scheduler_cycle_queues_dedupes_and_queue_worker_entry(session_factory, monkeypatch):
    tenant_id = _seed_tenant(session_factory, "tq")
    calls = []

    async def fake_run_tenant_task(sf, tid, task_type, adapter_factory, now_value, stats):
        calls.append((tid, task_type))
        if task_type == "notification":
            stats["notifications"]["processed"] += 1

    monkeypatch.setattr(scheduler_runner, "_run_tenant_task", fake_run_tenant_task)
    settings = Settings(scheduler_dedupe_bucket_seconds=60, scheduler_tenant_concurrency=4)
    stats = await scheduler_runner.run_scheduler_cycle(
        session_factory, settings, adapter_factory=None, now=T0,
    )
    assert stats["skipped"] is None and stats["errors"] == []
    assert stats["tenants_processed"] == 1
    assert stats["queue"]["enqueued"] == 4 and stats["queue"]["deduped"] == 0
    assert stats["queue"]["claimed"] == 4 and stats["queue"]["succeeded"] == 4
    assert stats["notifications"]["processed"] == 1
    assert sorted(call[1] for call in calls) == sorted(scheduler_runner.SCHEDULER_TASK_TYPES)
    with session_factory() as db:
        rows = db.query(SchedulerTask).all()
        assert len(rows) == 4 and all(r.status == "succeeded" for r in rows)
        assert {r.task_type for r in rows} == set(scheduler_runner.SCHEDULER_TASK_TYPES)
        lock_rows = db.query(JobRunState).filter_by(job_key="scheduler:global").all()
        assert len(lock_rows) == 1 and lock_rows[0].status == "succeeded"

    second = await scheduler_runner.run_scheduler_cycle(
        session_factory, settings, adapter_factory=None, now=T0 + timedelta(seconds=5),
    )
    assert second["queue"]["enqueued"] == 0 and second["queue"]["deduped"] == 4
    assert second["queue"]["claimed"] == 0 and len(calls) == 4


async def test_queue_worker_entry_drains_without_global_lock(session_factory, monkeypatch):
    tenant_id = _seed_tenant(session_factory, "qw")
    settings = Settings(scheduler_tenant_concurrency=1)
    queued = enqueue_task(session_factory, tenant_id, "drift", settings=settings,
                          now=T0 + timedelta(minutes=5))
    worker_calls = []

    async def fake_worker_task(sf, tid, task_type, adapter_factory, now_value, stats):
        worker_calls.append((tid, task_type))

    monkeypatch.setattr(scheduler_runner, "_run_tenant_task", fake_worker_task)
    worker_stats = await scheduler_runner.run_scheduler_queue_cycle(
        session_factory, settings, adapter_factory=None,
        now=T0 + timedelta(minutes=5), enqueue=False,
    )
    assert worker_stats["errors"] == [] and worker_stats["queue"]["claimed"] == 1
    assert worker_calls == [(tenant_id, "drift")]
    with session_factory() as db:
        assert db.query(JobRunState).filter_by(job_key="scheduler:global").count() == 0
        assert db.get(SchedulerTask, queued["id"]).status == "succeeded"


def test_list_tasks_filters_pagination_and_validation(session_factory):
    with session_factory() as db:
        old = _task(db, tenant_id=1, task_type="automation", status="dead",
                    alert_flag=True, updated_at=T0)
        new = _task(db, tenant_id=2, task_type="drift", status="pending",
                    alert_flag=False, updated_at=T0 + timedelta(minutes=1))
        db.commit()
        old_id, new_id = old.id, new.id

    with session_factory() as db:
        everything = list_tasks(db)
        assert everything["total"] == 2 and everything["limit"] == 100 and everything["offset"] == 0
        assert [item["id"] for item in everything["items"]] == [new_id, old_id]
        dead = list_tasks(db, status="dead")
        assert [item["id"] for item in dead["items"]] == [old_id]
        assert dead["items"][0]["alert_flag"] is True and dead["items"][0]["stale"] is False
        assert [i["id"] for i in list_tasks(db, tenant_id=2)["items"]] == [new_id]
        assert [i["id"] for i in list_tasks(db, task_type="drift")["items"]] == [new_id]
        assert [i["id"] for i in list_tasks(db, alert_flag="true")["items"]] == [old_id]
        page = list_tasks(db, limit=1, offset=1)
        assert page["total"] == 2 and [i["id"] for i in page["items"]] == [old_id]
        for kwargs in ({"status": "bogus"}, {"task_type": "bogus"}, {"limit": 0},
                       {"limit": 501}, {"offset": -1}, {"alert_flag": "maybe"}):
            with pytest.raises(AppError) as exc:
                list_tasks(db, **kwargs)
            assert exc.value.status_code == 422


def test_scheduler_tasks_cli_and_manual_retry(tmp_path, monkeypatch, capsys):
    settings = Settings(
        database_url=f"sqlite:///{tmp_path / 'queue-cli.db'}", adapter_mode="memory",
    )
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    engine = build_engine(settings.database_url)
    init_db(engine)
    factory = make_session_factory(engine)
    with factory() as db:
        tenant = Tenant(
            tenant_code="cli-q", name="CLI Q", platform="dingtalk",
            platform_tenant_key="corp-cli-q", status="active", timezone="Asia/Shanghai",
        )
        db.add(tenant)
        db.flush()
        dead = _task(db, tenant_id=tenant.id, task_type="automation", status="dead",
                     attempts=3, alert_flag=True, last_error="fatal",
                     dedupe_key="cli:automation:dead")
        ok = _task(db, tenant_id=tenant.id, task_type="drift", status="succeeded",
                   attempts=1, dedupe_key="cli:drift:ok")
        db.commit()
        tenant_id, dead_id, ok_id = tenant.id, dead.id, ok.id
    engine.dispose()

    assert cli.main([
        "scheduler", "tasks", "--status", "dead", "--tenant-id", str(tenant_id),
        "--task-type", "automation", "--limit", "10",
    ]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert listed["total"] == 1 and listed["items"][0]["id"] == dead_id
    assert listed["items"][0]["alert_flag"] is True
    assert listed["limit"] == 10 and listed["offset"] == 0

    assert cli.main(["scheduler", "tasks", "--status", "bogus"]) == 1
    assert "VALIDATION_ERROR" in capsys.readouterr().err

    assert cli.main(["scheduler", "retry", str(dead_id)]) == 0
    retried = json.loads(capsys.readouterr().out)
    assert retried["id"] == dead_id and retried["status"] == "pending"
    assert retried["attempts"] == 0 and retried["alert_flag"] is False
    assert retried["last_error"] is None

    assert cli.main(["scheduler", "retry", str(dead_id)]) == 1
    assert "CONFLICT" in capsys.readouterr().err
    assert cli.main(["scheduler", "retry", "99999"]) == 1
    assert "NOT_FOUND" in capsys.readouterr().err

    engine = build_engine(settings.database_url)
    factory = make_session_factory(engine)
    try:
        with factory() as db:
            row = db.get(SchedulerTask, dead_id)
            assert row.status == "pending" and row.attempts == 0 and row.alert_flag is False
            logs = db.query(RuntimeAuditLog).filter_by(action="scheduler_task.retry").all()
            assert len(logs) == 1
            log = logs[0]
            assert log.actor_id == "cli" and log.object_type == "scheduler_task"
            assert log.object_id == str(dead_id) and log.tenant_id == tenant_id
            assert log.before_json["status"] == "dead" and log.after_json["status"] == "pending"
            assert log.reason == "automation"
    finally:
        engine.dispose()


@pytest.fixture
def api_client(tmp_path):
    settings = Settings(
        database_url=f"sqlite:///{tmp_path}/queue-api.db", adapter_mode="memory",
        secret_key="test-secret", bootstrap_admin_username="admin",
        bootstrap_admin_password="AdminPass123", app_env="test",
        rate_limit_enabled=False,
    )
    reset_adapters()
    app = create_app(settings)
    with TestClient(app) as client:
        resp = client.post(
            "/admin/api/v1/auth/login",
            json={"username": "admin", "password": "AdminPass123"},
        )
        assert resp.status_code == 200, resp.text
        yield app, client


def test_scheduler_tasks_api_filters_retry_audit_and_roles(api_client):
    app, client = api_client
    now = utcnow()
    with app.state.session_factory() as db:
        tenant_a = Tenant(
            tenant_code="api-q-a", name="API Q A", platform="dingtalk",
            platform_tenant_key="corp-api-q-a", status="active", timezone="Asia/Shanghai",
        )
        tenant_b = Tenant(
            tenant_code="api-q-b", name="API Q B", platform="dingtalk",
            platform_tenant_key="corp-api-q-b", status="active", timezone="Asia/Shanghai",
        )
        db.add_all([tenant_a, tenant_b])
        db.flush()
        db.add(ConsoleUser(
            tenant_id=tenant_a.id, username="tenant-admin-q", name="Tenant Admin",
            role="tenant_admin", password_hash=hash_password("UserPass123"),
            must_change_password=False, status="active",
        ))
        dead = _task(db, tenant_id=tenant_a.id, task_type="automation", status="dead",
                     attempts=3, alert_flag=True, last_error="fatal",
                     dedupe_key="api:dead", updated_at=now)
        failed = _task(db, tenant_id=tenant_b.id, task_type="notification", status="failed",
                       attempts=2, alert_flag=False, last_error="boom",
                       dedupe_key="api:failed", updated_at=now - timedelta(seconds=1))
        succeeded = _task(db, tenant_id=tenant_a.id, task_type="drift", status="succeeded",
                          attempts=1, dedupe_key="api:ok",
                          updated_at=now - timedelta(seconds=2))
        stale = _task(db, tenant_id=tenant_a.id, task_type="approval_timeout", status="running",
                      attempts=1, lock_owner="w1", lock_expires_at=now - timedelta(seconds=5),
                      dedupe_key="api:stale", updated_at=now - timedelta(seconds=3))
        fresh = _task(db, tenant_id=tenant_b.id, task_type="approval_timeout", status="running",
                      attempts=1, lock_owner="w2", lock_expires_at=now + timedelta(seconds=60),
                      dedupe_key="api:fresh", updated_at=now - timedelta(seconds=4))
        db.commit()
        ids = {"dead": dead.id, "failed": failed.id, "succeeded": succeeded.id,
               "stale": stale.id, "fresh": fresh.id}
        tid_a, tid_b = tenant_a.id, tenant_b.id

    with TestClient(app) as anon:
        assert anon.get("/admin/api/v1/scheduler-tasks").status_code == 401
        assert anon.post(f"/admin/api/v1/scheduler-tasks/{ids['dead']}/retry").status_code == 401

    resp = client.get("/admin/api/v1/scheduler-tasks")
    assert resp.status_code == 200, resp.text
    body = resp.json()["data"]
    assert body["total"] == 5 and body["limit"] == 100 and body["offset"] == 0
    items = {item["id"]: item for item in body["items"]}
    assert set(ids.values()) <= set(items)
    assert items[ids["stale"]]["stale"] is True and items[ids["fresh"]]["stale"] is False
    assert items[ids["dead"]]["alert_flag"] is True and items[ids["dead"]]["attempts"] == 3
    assert items[ids["dead"]]["dedupe_key"] == "api:dead"

    dead_only = client.get("/admin/api/v1/scheduler-tasks", params={"status": "dead"}).json()["data"]
    assert [i["id"] for i in dead_only["items"]] == [ids["dead"]]
    by_type = client.get("/admin/api/v1/scheduler-tasks", params={"task_type": "automation"}).json()["data"]
    assert [i["id"] for i in by_type["items"]] == [ids["dead"]]
    by_tenant = client.get(
        "/admin/api/v1/scheduler-tasks", params={"tenant_id": tid_b},
    ).json()["data"]
    assert {i["id"] for i in by_tenant["items"]} == {ids["failed"], ids["fresh"]}
    alerted = client.get("/admin/api/v1/scheduler-tasks", params={"alert_flag": "true"}).json()["data"]
    assert [i["id"] for i in alerted["items"]] == [ids["dead"]]
    page = client.get("/admin/api/v1/scheduler-tasks", params={"limit": 2, "offset": 1}).json()["data"]
    assert len(page["items"]) == 2 and page["total"] == 5 and page["offset"] == 1
    for params in ({"status": "bogus"}, {"task_type": "bogus"}, {"limit": 0},
                   {"limit": 501}, {"offset": -1}):
        bad = client.get("/admin/api/v1/scheduler-tasks", params=params)
        assert bad.status_code == 422, (params, bad.text)
        assert bad.json()["code"] == "VALIDATION_ERROR"

    retried = client.post(f"/admin/api/v1/scheduler-tasks/{ids['dead']}/retry")
    assert retried.status_code == 200, retried.text
    data = retried.json()["data"]
    assert data["status"] == "pending" and data["attempts"] == 0
    assert data["alert_flag"] is False and data["last_error"] is None
    assert data["lock_owner"] is None and data["stale"] is False
    with app.state.session_factory() as db:
        row = db.get(SchedulerTask, ids["dead"])
        assert row.status == "pending" and row.attempts == 0 and row.alert_flag is False
        logs = db.query(RuntimeAuditLog).filter_by(action="scheduler_task.retry").all()
        assert len(logs) == 1
        log = logs[0]
        assert log.actor_id == "admin" and log.object_type == "scheduler_task"
        assert log.object_id == str(ids["dead"]) and log.tenant_id == tid_a
        assert log.before_json["status"] == "dead" and log.after_json["status"] == "pending"
        assert log.reason == "automation"
    conflict = client.post(f"/admin/api/v1/scheduler-tasks/{ids['succeeded']}/retry")
    assert conflict.status_code == 409 and conflict.json()["code"] == "CONFLICT"
    missing = client.post("/admin/api/v1/scheduler-tasks/99999/retry")
    assert missing.status_code == 404 and missing.json()["code"] == "NOT_FOUND"

    with TestClient(app) as tenant_admin:
        login = tenant_admin.post(
            "/admin/api/v1/auth/login",
            json={"username": "tenant-admin-q", "password": "UserPass123"},
        )
        assert login.status_code == 200, login.text
        assert tenant_admin.get("/admin/api/v1/scheduler-tasks").status_code == 403
        assert tenant_admin.post(
            f"/admin/api/v1/scheduler-tasks/{ids['failed']}/retry",
        ).status_code == 403


def test_scheduler_task_migration_0005_upgrade_downgrade(tmp_path):
    db_path = tmp_path / "queue-migration.db"
    url = f"sqlite:///{db_path}"
    env = {**os.environ, "DATABASE_URL": url}

    def alembic(*args: str):
        proc = subprocess.run(
            [sys.executable, "-m", "alembic", *args],
            cwd=ROOT, env=env, capture_output=True, text=True, timeout=60,
        )
        assert proc.returncode == 0, proc.stderr
        return proc

    alembic("upgrade", "head")
    con = sqlite3.connect(db_path)
    try:
        columns = {row[1] for row in con.execute("PRAGMA table_info(erik_scheduler_task)")}
        indexes = {row[1] for row in con.execute("PRAGMA index_list(erik_scheduler_task)")}
        version = con.execute("SELECT version_num FROM alembic_version").fetchone()
    finally:
        con.close()
    assert {
        "id", "tenant_id", "task_type", "dedupe_key", "status", "attempts",
        "max_attempts", "available_at", "lock_owner", "lock_expires_at",
        "started_at", "finished_at", "last_error", "payload_summary",
        "alert_flag", "created_at", "updated_at",
    } <= columns
    assert {"idx_scheduler_task_due", "idx_scheduler_task_tenant_type"} <= indexes
    assert version == ("0005",)

    alembic("downgrade", "0004")
    con = sqlite3.connect(db_path)
    try:
        tables = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        version = con.execute("SELECT version_num FROM alembic_version").fetchone()
    finally:
        con.close()
    assert "erik_scheduler_task" not in tables and version == ("0004",)

    alembic("upgrade", "head")
    con = sqlite3.connect(db_path)
    try:
        tables = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        version = con.execute("SELECT version_num FROM alembic_version").fetchone()
    finally:
        con.close()
    assert "erik_scheduler_task" in tables and version == ("0005",)
