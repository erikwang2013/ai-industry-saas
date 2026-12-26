"""Automatic backup cycle, retention cleanup, CLI commands and pre-restore safety snapshot."""
from __future__ import annotations

import asyncio
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401
from app.cli import build_parser
from app.config import Settings
from app.db import Base, utcnow
from app.models import PackSnapshot, RuntimeAuditLog
from app.v1 import backup_runner
from test_pack_switch import ctx_for
from test_restore_apply import _all_rows, _row_by, _setup, _tref


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    session = Session()
    yield session
    session.close()
    engine.dispose()


async def test_export_all_tenants_sets_retention_and_prunes_expired(db, tmp_path):
    backup, _adapter, tenant = await _setup(db, tmp_path)
    result = await backup.export_all_tenants(actor="system:auto-backup", retention_days=30)
    assert result["exported"] == 1 and result["failed"] == 0
    item = result["items"][0]
    assert item["ok"] is True and item["tenant_id"] == tenant.id and item["expires_at"]
    snap = db.get(PackSnapshot, item["snapshot_id"])
    assert snap is not None and snap.snapshot_type == "tenant_backup"
    assert snap.expires_at is not None

    # A second, non-expiring snapshot must survive pruning.
    keep = await backup.export_tenant(tenant.id, actor="cli")
    keep_snap = db.get(PackSnapshot, keep["snapshot_id"])
    assert keep_snap.expires_at is None

    snap.expires_at = utcnow() - timedelta(days=1)
    db.commit()
    pruned = backup.prune_expired_snapshots(actor="system:auto-backup")
    assert pruned["removed"] == 1 and pruned["removed_ids"] == [snap.id]
    assert db.get(PackSnapshot, snap.id) is None
    assert not Path(snap.storage_path).exists()
    assert db.get(PackSnapshot, keep_snap.id) is not None
    audit = db.query(RuntimeAuditLog).filter_by(action="tenant.backup.prune").one()
    assert audit.object_id == str(snap.id) and audit.tenant_id == tenant.id
    assert backup.prune_expired_snapshots()["removed"] == 0


async def test_restore_apply_creates_pre_restore_safety_snapshot(db, tmp_path):
    backup, adapter, tenant = await _setup(db, tmp_path)
    exported = await backup.export_tenant(tenant.id)
    sid = exported["snapshot_id"]
    pref = _tref(db, tenant.id, "biz_project")
    p1 = _row_by(await _all_rows(adapter, tenant, pref), "test_no", "P-1")
    await adapter.update_record(ctx_for(tenant), pref, p1.id, {"title": "changed"}, version=p1.version)

    dry = await backup.restore_dry_run(tenant.id, sid)
    result = await backup.restore_apply(tenant.id, sid, dry["confirm_token"], "owner")
    assert result["status"] == "restored"
    pre_id = result["pre_restore_snapshot_id"]
    assert pre_id and pre_id != sid
    pre = db.get(PackSnapshot, pre_id)
    assert pre is not None and pre.snapshot_type == "tenant_backup"
    verified = backup.verify_backup(pre_id)
    assert verified["ok"] is True
    # The pre-restore snapshot captured the state right before restore (the changed title).
    restored_rows = await _all_rows(adapter, tenant, pref)
    assert _row_by(restored_rows, "test_no", "P-1").fields["title"] == "one"
    import json
    raw = json.loads(Path(pre.storage_path).read_text(encoding="utf-8"))
    pre_titles = {
        r["fields"].get("test_no"): r["fields"].get("title")
        for r in raw["tables"]["biz_project"]["records"]
    }
    assert pre_titles["P-1"] == "changed"


async def test_auto_backup_loop_runs_and_cli_commands(monkeypatch):
    calls = []

    async def fake_cycle(session_factory, settings, adapter_factory=None, **kwargs):
        calls.append(kwargs)
        return {"exported": {"exported": 0, "failed": 0}, "pruned": {"removed": 0}}

    monkeypatch.setattr(backup_runner, "run_backup_cycle", fake_cycle)
    settings = Settings(
        backup_enabled=True, backup_interval_seconds=0.01,
        backup_retention_days=7, snapshot_dir="/tmp/snapshots",
    )
    fake_app = SimpleNamespace(state=SimpleNamespace(
        settings=settings, session_factory=None, adapter_factory=None, snapshot_dir="/tmp/snapshots",
    ))
    task = asyncio.create_task(backup_runner.auto_backup_loop(fake_app))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert calls and calls[0]["actor"] == "system:auto-backup"
    assert calls[0]["snapshot_dir"] == "/tmp/snapshots"

    parser = build_parser()
    assert parser.parse_args(["tenant", "backup-all", "--retention-days", "7"]).tenant_command == "backup-all"
    assert parser.parse_args(["tenant", "prune-snapshots"]).tenant_command == "prune-snapshots"
