"""Scheduled worker cycle, global JobRunState locks, maintenance lock and loop tests."""
from __future__ import annotations

import asyncio
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401
from app.adapters.memory import MemoryAdapter
from app.config import Settings
from app.db import Base, utcnow
from app.models import (
    JobRunState, PackInstalledAsset, PackRegistry, Tenant, TenantPackBinding,
)
from app.v1 import backup_runner, scheduler_runner
from app.v1.flow.approval import ApprovalService
from app.v1.flow.automation import AutomationEngine
from app.v1.flow.notifications import NotificationService
from app.v1.pack.drift import DriftService


@pytest.fixture
def session_factory():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    yield factory
    engine.dispose()


def _pack(factory, definitions=None):
    with factory() as db:
        if db.query(PackRegistry).filter_by(pack_id="TEST", version="1.0.0").first() is None:
            db.add(PackRegistry(
                pack_id="TEST", version="1.0.0", name="Test", core_version_range=">=1.0",
                manifest={"definitions": definitions or {}}, manifest_checksum="checksum",
                status="published",
            ))
            db.commit()


def _tenant(factory, code, *, status="active", binding_status="active",
            pack_id="TEST", version="1.0.0"):
    with factory() as db:
        tenant = Tenant(
            tenant_code=code, name=code, platform="test",
            platform_tenant_key=f"key-{code}", status=status, timezone="Asia/Shanghai",
        )
        db.add(tenant)
        db.flush()
        if binding_status:
            db.add(TenantPackBinding(
                tenant_id=tenant.id, pack_id=pack_id, pack_version=version,
                binding_status=binding_status, resource_namespace=f"t{tenant.id}",
            ))
        db.commit()
        db.refresh(tenant)
        return tenant.id


def _table_asset(factory, tenant_id, key, *, pack_id="TEST", version="1.0.0"):
    with factory() as db:
        db.add(PackInstalledAsset(
            tenant_id=tenant_id, pack_id=pack_id, pack_version=version,
            asset_type="table", asset_key=key,
            platform_ref={"table_id": f"tbl-{tenant_id}-{key}", "name": key, "key": key},
            status="active",
        ))
        db.commit()


def _seed_lock(factory, job_key, *, owner="other", expires_at=None):
    with factory() as db:
        row = JobRunState(
            tenant_id=None, job_key=job_key, run_id="run-other",
            idempotency_key=f"lock:{job_key}", lock_owner=owner,
            lock_expires_at=expires_at, status="running", last_run_at=utcnow(),
        )
        db.add(row)
        db.commit()
        db.refresh(row)
        return row.id


def _patch_services(monkeypatch, calls, fail=None, *, patch_drift=True):
    fail = fail or set()

    def should_fail(task, tenant_id):
        return task in fail or (task, tenant_id) in fail

    async def dispatch_due(self, now=None, max_retries=5):
        tid = self.tenant.id
        calls.append(("notifications", tid, self))
        if should_fail("notifications", tid):
            raise RuntimeError("notify boom")
        return {"processed": 1, "sent": 1, "delivered": 1, "failed": 0,
                "retried": 0, "dead": 0, "fallback": 0}

    async def scan_due(self, tenant=None, binding=None, definitions=None,
                       adapter=None, ctx=None, *, now=None, cursor=None):
        tid = getattr(tenant, "id", tenant)
        calls.append(("automation", tid, self))
        if should_fail("automation", tid):
            raise RuntimeError("automation boom")
        return {"executed": 2, "skipped": 0, "errors": 0, "cursor": {}, "results": []}

    async def check_timeout(self, now=None):
        tid = self.ctx.tenant_id
        calls.append(("approvals", tid, self))
        if should_fail("approvals", tid):
            raise RuntimeError("approval boom")
        return {"checked": 3, "reminded": [{"business_id": "a"}], "escalated": [],
                "reminded_count": 1, "escalated_count": 0}

    async def inspect_drift(self, tenant_id, persist=True):
        calls.append(("drift", tenant_id, self))
        if should_fail("drift", tenant_id):
            raise RuntimeError("drift boom")
        return {"ok": True, "drift": False, "issues": [], "tenant_id": tenant_id}

    monkeypatch.setattr(NotificationService, "dispatch_due", dispatch_due)
    monkeypatch.setattr(AutomationEngine, "scan_due", scan_due)
    monkeypatch.setattr(ApprovalService, "check_timeout", check_timeout)
    if patch_drift:
        monkeypatch.setattr(DriftService, "inspect_drift", inspect_drift)


def _factory_for(adapter):
    return lambda _platform: adapter


async def test_cycle_processes_tenants_and_runs_all_tasks(session_factory, monkeypatch):
    _pack(session_factory)
    t1 = _tenant(session_factory, "t1")
    t2 = _tenant(session_factory, "t2", status="provisioning")
    _tenant(session_factory, "frozen", status="frozen")
    _tenant(session_factory, "archived", binding_status="archived")
    _tenant(session_factory, "unbound", binding_status=None)
    _table_asset(session_factory, t1, "base_notification_outbox")
    calls = []
    _patch_services(monkeypatch, calls)

    stats = await scheduler_runner.run_scheduler_cycle(
        session_factory, Settings(adapter_mode="memory"),
        adapter_factory=_factory_for(MemoryAdapter(platform="test")),
    )

    assert stats["skipped"] is None
    assert stats["tenants_processed"] == 2
    assert stats["errors"] == []
    assert stats["notifications"]["processed"] == 2
    assert stats["automation"]["executed"] == 4
    assert stats["approvals"] == {"checked": 6, "reminded": 2, "escalated": 0}
    assert stats["drift"] == {"checked": 2, "drift": 0, "issues": 0}
    assert len(calls) == 8
    assert {task for task, _, _ in calls} == {"notifications", "automation", "approvals", "drift"}
    notif_t1 = next(svc for task, tid, svc in calls if task == "notifications" and tid == t1)
    assert notif_t1.outbox is not None
    assert notif_t1.outbox.table_id == f"tbl-{t1}-base_notification_outbox"
    with session_factory() as db:
        rows = db.query(JobRunState).filter_by(job_key="scheduler:global").all()
        assert len(rows) == 1
        assert rows[0].idempotency_key == "lock:scheduler:global"
        assert rows[0].lock_owner is None and rows[0].lock_expires_at is None
        assert rows[0].status == "succeeded"


async def test_cycle_isolates_tenant_task_failures_and_missing_pack(session_factory, monkeypatch):
    _pack(session_factory)
    t1 = _tenant(session_factory, "t1")
    t2 = _tenant(session_factory, "t2")
    t_missing = _tenant(session_factory, "missing", pack_id="NOPE")
    calls = []
    _patch_services(monkeypatch, calls, fail={("notifications", t1), ("drift", t2)})

    stats = await scheduler_runner.run_scheduler_cycle(
        session_factory, Settings(),
        adapter_factory=_factory_for(MemoryAdapter(platform="test")),
    )

    assert stats["tenants_processed"] == 3
    errors = {(e["task"], e["tenant_id"]) for e in stats["errors"]}
    assert ("notifications", t1) in errors
    assert ("drift", t2) in errors
    assert ("resolve", t_missing) in errors
    assert stats["automation"]["executed"] == 4
    assert stats["approvals"]["checked"] == 6
    assert stats["drift"]["checked"] == 1
    assert not any(tid == t_missing for _, tid, _ in calls)
    with session_factory() as db:
        row = db.query(JobRunState).filter_by(job_key="scheduler:global").one()
        assert row.lock_owner is None and row.lock_expires_at is None
        assert row.status == "failed"


async def test_cycle_skips_adapter_tasks_when_adapter_unavailable(session_factory, monkeypatch):
    _pack(session_factory)
    _tenant(session_factory, "t1")
    calls = []
    _patch_services(monkeypatch, calls, patch_drift=False)

    def broken(_platform):
        raise RuntimeError("adapter down")

    stats = await scheduler_runner.run_scheduler_cycle(
        session_factory, Settings(), adapter_factory=broken,
    )

    assert stats["tenants_processed"] == 1
    assert stats["notifications"]["processed"] == 0
    assert calls == []
    tasks = {e["task"] for e in stats["errors"]}
    assert "adapter" in tasks and "drift" in tasks
    drift_error = next(e["error"] for e in stats["errors"] if e["task"] == "drift")
    assert "ADAPTER_UNAVAILABLE" in drift_error
    assert stats["drift"]["checked"] == 1 and stats["drift"]["drift"] == 1
    with session_factory() as db:
        row = db.query(JobRunState).filter_by(job_key="scheduler:global").one()
        assert row.lock_owner is None and row.lock_expires_at is None


async def test_cycle_skips_without_session_factory():
    stats = await scheduler_runner.run_scheduler_cycle(None, Settings())
    assert stats["skipped"] == "scheduler_unavailable"
    assert stats["tenants_processed"] == 0
    assert stats["errors"] == []
    assert set(stats) >= {"tenants_processed", "notifications", "automation",
                          "approvals", "drift", "errors", "skipped"}

    lazy_none = await scheduler_runner.run_scheduler_cycle(lambda: None, Settings())
    assert lazy_none["skipped"] == "scheduler_unavailable"


async def test_cycle_skips_when_global_lock_held(session_factory, monkeypatch):
    _pack(session_factory)
    _tenant(session_factory, "t1")
    row_id = _seed_lock(session_factory, "scheduler:global",
                        expires_at=utcnow() + timedelta(minutes=5))
    calls = []
    _patch_services(monkeypatch, calls)

    stats = await scheduler_runner.run_scheduler_cycle(
        session_factory, Settings(),
        adapter_factory=_factory_for(MemoryAdapter(platform="test")),
    )

    assert stats["skipped"] == "scheduler_locked"
    assert stats["tenants_processed"] == 0
    assert calls == []
    with session_factory() as db:
        row = db.get(JobRunState, row_id)
        assert row.lock_owner == "other" and row.status == "running"
        assert row.lock_expires_at is not None


async def test_cycle_preempts_expired_global_lock(session_factory, monkeypatch):
    _pack(session_factory)
    _tenant(session_factory, "t1")
    row_id = _seed_lock(session_factory, "scheduler:global", owner="stale",
                        expires_at=utcnow() - timedelta(seconds=1))
    calls = []
    _patch_services(monkeypatch, calls)

    stats = await scheduler_runner.run_scheduler_cycle(
        session_factory, Settings(),
        adapter_factory=_factory_for(MemoryAdapter(platform="test")),
    )

    assert stats["skipped"] is None and stats["tenants_processed"] == 1
    assert len(calls) == 4
    with session_factory() as db:
        rows = db.query(JobRunState).filter_by(job_key="scheduler:global").all()
        assert len(rows) == 1 and rows[0].id == row_id
        assert rows[0].lock_owner is None and rows[0].lock_expires_at is None
        assert rows[0].status == "succeeded"


async def test_cycle_global_lock_mutual_exclusion_with_concurrent_run(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'scheduler-lock.db'}"
    engine = create_engine(url, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    try:
        _pack(factory)
        _tenant(factory, "t1")
        calls = []
        _patch_services(monkeypatch, calls)
        entered = asyncio.Event()
        release = asyncio.Event()

        async def blocking_dispatch(self, now=None, max_retries=5):
            calls.append(("notifications", self.tenant.id, self))
            if not entered.is_set():
                entered.set()
                await release.wait()
            return {"processed": 1}

        monkeypatch.setattr(NotificationService, "dispatch_due", blocking_dispatch)
        first_task = asyncio.create_task(scheduler_runner.run_scheduler_cycle(
            factory, Settings(),
            adapter_factory=_factory_for(MemoryAdapter(platform="test")),
        ))
        await asyncio.wait_for(entered.wait(), timeout=2)
        second = await scheduler_runner.run_scheduler_cycle(
            factory, Settings(),
            adapter_factory=_factory_for(MemoryAdapter(platform="test")),
        )
        assert second["skipped"] == "scheduler_locked"
        assert second["tenants_processed"] == 0
        release.set()
        first = await asyncio.wait_for(first_task, timeout=2)
        assert first["skipped"] is None and first["tenants_processed"] == 1
    finally:
        engine.dispose()


async def test_cycle_releases_lock_when_cycle_raises(session_factory, monkeypatch):
    _pack(session_factory)
    _tenant(session_factory, "t1")

    def boom(_factory):
        raise RuntimeError("tenant lookup exploded")

    monkeypatch.setattr(scheduler_runner, "_load_cycle_tenants", boom)
    stats = await scheduler_runner.run_scheduler_cycle(
        session_factory, Settings(),
        adapter_factory=_factory_for(MemoryAdapter(platform="test")),
    )

    assert stats["skipped"] is None
    assert stats["errors"] and stats["errors"][0]["task"] == "cycle"
    assert "tenant lookup exploded" in stats["errors"][0]["error"]
    with session_factory() as db:
        row = db.query(JobRunState).filter_by(job_key="scheduler:global").one()
        assert row.lock_owner is None and row.lock_expires_at is None
        assert row.status == "failed"


async def test_maintenance_cycle_skips_when_lock_held(session_factory, monkeypatch):
    row_id = _seed_lock(session_factory, "maintenance:global",
                        expires_at=utcnow() + timedelta(minutes=5))
    calls = []

    async def unexpected_backup(*args, **kwargs):
        calls.append("backup")
        raise AssertionError("backup should not run")

    async def unexpected_retention(*args, **kwargs):
        calls.append("retention")
        raise AssertionError("retention should not run")

    monkeypatch.setattr(backup_runner, "run_backup_cycle", unexpected_backup)
    monkeypatch.setattr("app.v1.retention.run_retention_cycle", unexpected_retention)
    settings = Settings(backup_enabled=True, backup_interval_seconds=3600, retention_enabled=True)

    result = await backup_runner.run_maintenance_cycle(session_factory, settings)

    assert result["skipped"] == "maintenance_locked"
    assert result["exported"] == {"exported": 0, "failed": 0, "items": []}
    assert result["pruned"]["removed"] == 0
    assert result["retention"]["errors"] == []
    assert calls == []
    with session_factory() as db:
        row = db.get(JobRunState, row_id)
        assert row.lock_owner == "other" and row.status == "running"


async def test_maintenance_cycle_releases_lock_after_run(session_factory, monkeypatch):
    async def fake_backup(*args, **kwargs):
        return {"exported": {"exported": 1, "failed": 0, "items": []},
                "pruned": {"removed": 0, "removed_ids": [], "errors": []}}

    async def fake_retention(*args, **kwargs):
        return {"sessions": 0, "audit_logs": 0, "job_runs": 0, "batches": 0, "errors": []}

    monkeypatch.setattr(backup_runner, "run_backup_cycle", fake_backup)
    monkeypatch.setattr("app.v1.retention.run_retention_cycle", fake_retention)
    settings = Settings(backup_enabled=True, backup_interval_seconds=3600, retention_enabled=True)

    result = await backup_runner.run_maintenance_cycle(session_factory, settings)

    assert result["exported"]["exported"] == 1
    assert result.get("skipped") is None
    with session_factory() as db:
        row = db.query(JobRunState).filter_by(job_key="maintenance:global").one()
        assert row.idempotency_key == "lock:maintenance:global"
        assert row.lock_owner is None and row.lock_expires_at is None
        assert row.status == "succeeded"


async def test_maintenance_cycle_releases_lock_on_backup_error_and_runs_retention(
        session_factory, monkeypatch):
    async def failing_backup(*args, **kwargs):
        raise RuntimeError("backup exploded")

    retention_calls = []

    async def fake_retention(*args, **kwargs):
        retention_calls.append(True)
        return {"sessions": 0, "audit_logs": 1, "job_runs": 0, "batches": 1, "errors": []}

    monkeypatch.setattr(backup_runner, "run_backup_cycle", failing_backup)
    monkeypatch.setattr("app.v1.retention.run_retention_cycle", fake_retention)
    settings = Settings(backup_enabled=True, backup_interval_seconds=3600, retention_enabled=True)

    result = await backup_runner.run_maintenance_cycle(session_factory, settings)

    assert result["backup_error"] == "backup exploded"
    assert result["retention"]["audit_logs"] == 1
    assert retention_calls == [True]
    with session_factory() as db:
        row = db.query(JobRunState).filter_by(job_key="maintenance:global").one()
        assert row.lock_owner is None and row.lock_expires_at is None
        assert row.status == "failed"
        assert "backup exploded" in (row.error or "")


async def test_maintenance_cycle_without_session_factory_skips_lock(monkeypatch):
    calls = []

    async def fake_backup(*args, **kwargs):
        calls.append("backup")
        return {"exported": {"exported": 0, "failed": 0}, "pruned": {"removed": 0}}

    monkeypatch.setattr(backup_runner, "run_backup_cycle", fake_backup)
    settings = Settings(backup_enabled=True, backup_interval_seconds=3600, retention_enabled=True)

    result = await backup_runner.run_maintenance_cycle(None, settings)

    assert calls == ["backup"]
    assert result["exported"]["exported"] == 0
    assert result["retention"]["errors"] == []


async def test_auto_scheduler_loop_waits_catches_errors_and_cancels(monkeypatch):
    calls = []
    attempts = {"n": 0}

    async def fake_cycle(session_factory, settings, adapter_factory=None, **kwargs):
        attempts["n"] += 1
        calls.append(kwargs)
        if attempts["n"] == 1:
            raise RuntimeError("cycle exploded")
        return {
            "tenants_processed": 1, "notifications": {"processed": 1},
            "automation": {"executed": 0}, "approvals": {"checked": 0},
            "drift": {"checked": 1}, "errors": [], "skipped": None,
        }

    monkeypatch.setattr(scheduler_runner, "run_scheduler_cycle", fake_cycle)
    settings = Settings(scheduler_interval_seconds=0.01)
    app = SimpleNamespace(state=SimpleNamespace(
        settings=settings, session_factory="factory", adapter_factory="adapter",
    ))

    defaults = scheduler_runner.get_scheduler_status(app)
    assert defaults["running"] is False and defaults["loops"] == 0

    task = asyncio.create_task(scheduler_runner.auto_scheduler_loop(app))
    try:
        await asyncio.sleep(0)
        assert calls == []
        deadline = asyncio.get_running_loop().time() + 1.0
        while attempts["n"] < 2 and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.01)
        assert attempts["n"] >= 2
        status = scheduler_runner.get_scheduler_status(app)
        assert status["running"] is True
        assert status["loops"] >= 2
        assert status["last_run_at"] and status["last_error"] is None
        assert status["last_result"]["tenants_processed"] == 1
        assert calls[0]["actor"] == "system:scheduler"
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    status = scheduler_runner.get_scheduler_status(app)
    assert status["running"] is False
    assert status["loops"] >= 2


def test_scheduler_interval_seconds_override_and_fallback():
    explicit = Settings(scheduler_interval_seconds=0.5, scheduler_scan_interval_minutes=10)
    assert scheduler_runner.scheduler_interval_seconds(explicit) == 0.5
    fallback = Settings(scheduler_interval_seconds=0, scheduler_scan_interval_minutes=2)
    assert scheduler_runner.scheduler_interval_seconds(fallback) == 120.0
