"""P9-SEC-04: tenant retention policies, legal hold, audit hash chain and external archive."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.adapters.registry import reset_adapters
from app.audit import audit_action, write_runtime_audit
from app.audit_chain import compute_audit_entry_hash, row_chain_data
from app.cli import build_parser, main as cli_main
from app.config import Settings, get_settings
from app.db import Base, build_engine, init_db, make_session_factory, utcnow
from app.errors import AppError, ErrorCode
from app.main import create_app
from app.models import (
    AuditArchive, ConsoleSession, ConsoleUser, JobRunState, PackArchive, PackSnapshot,
    RetentionRun, RuntimeAuditLog, Tenant, TenantRetentionPolicy,
)
from app.v1.audit_archive import AuditArchiveService
from app.v1.audit_chain_verify import verify_audit_chain
from app.v1.compliance_audit import rows_sha256
from app.v1.retention import RetentionService
from app.v1.retention_policy import RetentionPolicyService, list_retention_runs
from test_console_admin import _add_user, _create_tenant, _login

ROOT = Path(__file__).resolve().parents[1]
BASE = "/admin/api/v1"
LEGACY_RETENTION_KEYS = {
    "retention_enabled", "audit_log_retention_days", "job_run_retention_days",
    "session_retention_days", "retention_batch_size", "backup_retention_days",
    "control_plane_backup_retention_days",
}


def _settings(tmp_path, **overrides) -> Settings:
    values = dict(
        database_url=f"sqlite:///{tmp_path / 'unit.db'}", app_env="test",
        secret_key="compliance-chain-secret", bootstrap_admin_username="admin",
        bootstrap_admin_password="AdminPass123", adapter_mode="memory",
        audit_log_retention_days=180, job_run_retention_days=90,
        session_retention_days=0, snapshot_retention_days=0, retention_batch_size=100,
        audit_archive_dir=str(tmp_path / "archive"), audit_archive_retention_days=0,
    )
    values.update(overrides)
    return Settings(**values)


@pytest.fixture
def factory():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    yield sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    engine.dispose()


@pytest.fixture
def db(factory):
    session = factory()
    yield session
    session.close()


def _tenant(db, code: str) -> Tenant:
    row = Tenant(
        tenant_code=code, name=code, platform="dingtalk",
        platform_tenant_key=f"corp-{code}",
    )
    db.add(row)
    db.commit()
    return row


def _audit(db, *, tenant_id=None, age_days: float = 0, action="test.action") -> RuntimeAuditLog:
    row = RuntimeAuditLog(
        tenant_id=tenant_id, actor_type="human", actor_id="tester", action=action,
        object_type="test", object_id="1", result="ok",
        created_at=utcnow() - timedelta(days=age_days),
    )
    db.add(row)
    db.commit()
    return row


def _job(db, tenant_id, *, age_days: float = 200) -> JobRunState:
    stamp = utcnow() - timedelta(days=age_days)
    row = JobRunState(
        tenant_id=tenant_id, job_key="retention.test", run_id=uuid.uuid4().hex,
        status="succeeded", alert_flag=False, created_at=stamp, updated_at=stamp,
    )
    db.add(row)
    db.commit()
    return row


def _user_session(db, tenant_id, *, expired_days: float) -> ConsoleSession:
    user = ConsoleUser(
        tenant_id=tenant_id, username=f"u-{uuid.uuid4().hex[:8]}", name="U",
        role="viewer", password_hash="x",
    )
    db.add(user)
    db.commit()
    row = ConsoleSession(
        user_id=user.id, token_hash=uuid.uuid4().hex,
        expires_at=utcnow() - timedelta(days=expired_days),
    )
    db.add(row)
    db.commit()
    index = row.id
    return row if index else row


def _snapshot(db, tenant_id, tmp_path, *, age_days: float = 20) -> PackSnapshot:
    path = tmp_path / f"snap-{uuid.uuid4().hex}.json"
    payload = b'{"snapshot":true}'
    path.write_bytes(payload)
    row = PackSnapshot(
        tenant_id=tenant_id, snapshot_type="tenant_backup", storage_path=str(path),
        checksum="a" * 64, size_bytes=len(payload),
        created_at=utcnow() - timedelta(days=age_days),
    )
    db.add(row)
    db.commit()
    return row


def _policy(db, tenant_id, **values) -> TenantRetentionPolicy:
    row = TenantRetentionPolicy(tenant_id=tenant_id, enabled=True, dry_run=False, legal_hold=False)
    for key, value in values.items():
        setattr(row, key, value)
    db.add(row)
    db.commit()
    return row


def test_migration_upgrade_backfills_chain_and_downgrade(tmp_path, monkeypatch):
    db_path = tmp_path / "migrations.db"
    url = f"sqlite:///{db_path}"
    monkeypatch.setenv("DATABASE_URL", url)
    get_settings.cache_clear()
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "alembic"))
    try:
        command.upgrade(cfg, "0008")
        con = sqlite3.connect(db_path)
        insert = (
            "INSERT INTO erik_runtime_audit_log (tenant_id, actor_type, actor_id, action, "
            "object_type, object_id, before_json, after_json, request_id, pack_id, "
            "pack_version, result, reason, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
        )
        con.execute(insert, (
            None, "human", "legacy", "legacy.one", "test", "1", None, None,
            None, None, None, "ok", None, "2026-01-01 08:00:00.000000",
        ))
        con.execute(insert, (
            None, "human", "legacy", "legacy.two", "test", "2", "null",
            json.dumps({"note": "旧数据"}, ensure_ascii=False), "req-2", "TEST", "1.0.0",
            "ok", "legacy", "2026-01-02 09:30:00.000000",
        ))
        con.execute(insert, (
            None, "job", None, "legacy.three", "test", "3", None, None,
            None, None, None, "failed", None, "2026-01-03 10:00:00.000000",
        ))
        con.commit()
        con.close()

        command.upgrade(cfg, "head")
        con = sqlite3.connect(db_path)
        try:
            version = con.execute("SELECT version_num FROM alembic_version").fetchone()
            columns = {row[1] for row in con.execute("PRAGMA table_info(erik_runtime_audit_log)")}
            tables = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        finally:
            con.close()
        assert version == ("0015",)
        assert {"prev_hash", "entry_hash", "chain_seq"} <= columns
        assert {"erik_tenant_retention_policy", "erik_retention_run", "erik_audit_archive"} <= tables

        engine = create_engine(url)
        with sessionmaker(bind=engine)() as check_db:
            rows = check_db.query(RuntimeAuditLog).order_by(RuntimeAuditLog.id.asc()).all()
            assert [row.chain_seq for row in rows] == [1, 2, 3]
            assert rows[0].prev_hash == ""
            assert rows[1].prev_hash == rows[0].entry_hash
            assert rows[2].prev_hash == rows[1].entry_hash
            outcome = verify_audit_chain(check_db)
            assert outcome["ok"] is True and outcome["checked"] == 3
            assert outcome["legacy_unhashed"] == 0 and outcome["bad_count"] == 0
        engine.dispose()

        command.downgrade(cfg, "0008")
        con = sqlite3.connect(db_path)
        try:
            version = con.execute("SELECT version_num FROM alembic_version").fetchone()
            columns = {row[1] for row in con.execute("PRAGMA table_info(erik_runtime_audit_log)")}
            tables = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            count = con.execute("SELECT COUNT(*) FROM erik_runtime_audit_log").fetchone()[0]
        finally:
            con.close()
        assert version == ("0008",)
        assert not ({"prev_hash", "entry_hash", "chain_seq"} & columns)
        assert not ({"erik_tenant_retention_policy", "erik_retention_run", "erik_audit_archive"} & tables)
        assert count == 3
    finally:
        get_settings.cache_clear()


def test_tenant_policy_overrides_global_retention_and_cleanup_stats(tmp_path, db):
    tenant_a, tenant_b = _tenant(db, "t-alpha"), _tenant(db, "t-beta")
    now = utcnow()
    _policy(
        db, tenant_a.id,
        audit_log_retention_days=10, job_run_retention_days=5,
        session_retention_days=30, snapshot_retention_days=10,
    )
    a_old = _audit(db, tenant_id=tenant_a.id, age_days=30)
    a_fresh = _audit(db, tenant_id=tenant_a.id, age_days=2)
    b_old = _audit(db, tenant_id=tenant_b.id, age_days=30)
    null_old = _audit(db, tenant_id=None, age_days=200)
    a_job = _job(db, tenant_a.id, age_days=30)
    b_job = _job(db, tenant_b.id, age_days=30)
    null_job = _job(db, None, age_days=100)
    a_session = _user_session(db, tenant_a.id, expired_days=10)
    _user_session(db, tenant_b.id, expired_days=1)
    a_snap = _snapshot(db, tenant_a.id, tmp_path, age_days=20)
    b_snap = _snapshot(db, tenant_b.id, tmp_path, age_days=20)
    protected_snap = _snapshot(db, tenant_a.id, tmp_path, age_days=20)
    db.add(PackArchive(
        tenant_id=tenant_a.id, pack_id="TEST", pack_version="1.0.0",
        archive_namespace="ns-protected", snapshot_id=protected_snap.id, status="archived",
    ))
    db.commit()

    stats = RetentionService(db, batch_size=10, now=now).run(
        audit_log_retention_days=180, job_run_retention_days=90,
        session_retention_days=0, snapshot_retention_days=0,
        actor="tester", trigger_source="test",
    )
    assert stats["errors"] == [] and stats["skipped"] == []
    assert stats["policy_tenants"] == 1
    assert (stats["audit_logs"], stats["job_runs"], stats["sessions"], stats["snapshots"]) == (2, 2, 1, 1)
    assert {row.id for row in db.query(RuntimeAuditLog).all()} == {a_fresh.id, b_old.id}
    assert {row.id for row in db.query(JobRunState).all()} == {b_job.id}
    assert {row.id for row in db.query(ConsoleSession).all()} == {a_session.id}
    assert {row.id for row in db.query(PackSnapshot).all()} == {b_snap.id, protected_snap.id}
    assert not Path(a_snap.storage_path).exists()
    assert Path(b_snap.storage_path).exists()
    assert Path(protected_snap.storage_path).exists()
    assert null_old.id not in {row.id for row in db.query(RuntimeAuditLog).all()}
    assert null_job.id not in {row.id for row in db.query(JobRunState).all()}
    runs = list_retention_runs(db)
    assert runs["total"] == 1 and runs["items"][0]["actor"] == "tester"
    assert runs["items"][0]["stats"]["audit_logs"] == 2
    assert db.query(RetentionRun).count() == 1


def test_legal_hold_dry_run_disabled_and_expired_hold(tmp_path, db):
    tenant_a, tenant_b, tenant_c = _tenant(db, "hold-a"), _tenant(db, "hold-b"), _tenant(db, "hold-c")
    now = utcnow()
    _policy(
        db, tenant_a.id, legal_hold=True, legal_hold_reason="诉讼保全",
        legal_hold_by="admin", legal_hold_set_at=now,
        legal_hold_until=now + timedelta(days=10),
    )
    _policy(db, tenant_b.id, dry_run=True, audit_log_retention_days=1)
    _policy(db, tenant_c.id, enabled=False, audit_log_retention_days=1)
    held = _audit(db, tenant_id=tenant_a.id, age_days=400)
    dry_old = _audit(db, tenant_id=tenant_b.id, age_days=400)
    dry_fresh = _audit(db, tenant_id=tenant_b.id, age_days=0)
    disabled = _audit(db, tenant_id=tenant_c.id, age_days=400)
    null_old = _audit(db, tenant_id=None, age_days=400)

    stats = RetentionService(db, now=now).run(audit_log_retention_days=180)
    assert stats["errors"] == [] and stats["dry_run"] is True
    assert stats["audit_logs"] == 1
    skipped = {entry.get("tenant_id"): entry for entry in stats["skipped"] if "tenant_id" in entry}
    assert skipped[tenant_a.id]["reason"] == "legal_hold"
    assert skipped[tenant_a.id]["legal_hold_reason"] == "诉讼保全"
    assert "audit_logs" in skipped[tenant_a.id]["targets"]
    assert skipped[tenant_b.id]["reason"] == "dry_run"
    assert skipped[tenant_b.id]["would_delete"]["audit_logs"] == 1
    assert skipped[tenant_c.id]["reason"] == "policy_disabled"
    assert stats["would_delete"]["audit_logs"] == 1
    remaining = {row.id for row in db.query(RuntimeAuditLog).all()}
    assert remaining == {held.id, dry_old.id, dry_fresh.id, disabled.id}
    assert null_old.id not in remaining
    held_id = held.id
    db.expunge_all()

    tenant_d = _tenant(db, "hold-d")
    _policy(
        db, tenant_d.id, legal_hold=True, legal_hold_reason="expired",
        legal_hold_until=now - timedelta(days=1),
    )
    expired_row = _audit(db, tenant_id=tenant_d.id, age_days=400)
    expired_id = expired_row.id
    stats2 = RetentionService(db, now=now).run(audit_log_retention_days=180)
    assert stats2["audit_logs"] == 1
    assert not any(entry.get("tenant_id") == tenant_d.id and entry["reason"] == "legal_hold"
                   for entry in stats2["skipped"])
    db.expunge_all()
    assert db.get(RuntimeAuditLog, expired_id) is None
    assert db.get(RuntimeAuditLog, held_id) is not None


def test_retention_policy_service_validation_audit_and_effective_defaults(tmp_path, db):
    tenant = _tenant(db, "policy-unit")
    settings = _settings(tmp_path)
    service = RetentionPolicyService(db, settings)
    initial = service.get_policy(tenant.id)
    assert initial["configured"] is False
    assert initial["effective"]["audit_log_retention_days"] == settings.audit_log_retention_days
    assert initial["legal_hold"]["active"] is False
    with pytest.raises(AppError) as exc:
        service.update_policy(tenant.id, {"legal_hold": True}, actor="admin")
    assert exc.value.status_code == 422
    for bad in ({"audit_log_retention_days": -1}, {"enabled": "yes"},
                {"unknown": 1}, {"legal_hold_until": "bad-date"},
                {"legal_hold": True, "legal_hold_reason": "r",
                 "legal_hold_until": (utcnow() - timedelta(days=1)).isoformat()}):
        with pytest.raises(AppError) as exc:
            service.update_policy(tenant.id, bad, actor="admin")
        assert exc.value.status_code == 422
    with pytest.raises(AppError) as exc:
        service.get_policy(999999)
    assert exc.value.status_code == 404

    until = utcnow() + timedelta(days=5)
    updated = service.update_policy(tenant.id, {
        "audit_log_retention_days": 30, "legal_hold": True,
        "legal_hold_reason": "诉讼保全", "legal_hold_approval_ref": "APR-9",
        "legal_hold_until": until.isoformat(),
    }, actor="admin")
    assert updated["configured"] is True
    assert updated["overrides"]["audit_log_retention_days"] == 30
    assert updated["effective"]["audit_log_retention_days"] == 30
    assert updated["effective"]["job_run_retention_days"] == settings.job_run_retention_days
    hold = updated["legal_hold"]
    assert hold["enabled"] is True and hold["active"] is True
    assert hold["by"] == "admin" and hold["approval_ref"] == "APR-9"
    assert hold["until"] is not None and hold["set_at"] is not None
    assert updated["updated_by"] == "admin"
    audits = (
        db.query(RuntimeAuditLog)
        .filter(RuntimeAuditLog.action == "retention.policy.update",
                RuntimeAuditLog.tenant_id == tenant.id)
        .order_by(RuntimeAuditLog.id.asc()).all()
    )
    assert len(audits) == 1 and audits[0].before_json is None
    assert audits[0].after_json["legal_hold"]["enabled"] is True

    cleared = service.update_policy(tenant.id, {"legal_hold": False}, actor="admin2")
    assert cleared["legal_hold"]["enabled"] is False
    assert cleared["legal_hold"]["active"] is False
    assert cleared["legal_hold"]["by"] is None and cleared["legal_hold"]["set_at"] is None
    audits = (
        db.query(RuntimeAuditLog)
        .filter(RuntimeAuditLog.action == "retention.policy.update",
                RuntimeAuditLog.tenant_id == tenant.id)
        .order_by(RuntimeAuditLog.id.asc()).all()
    )
    assert len(audits) == 2
    assert audits[1].before_json["legal_hold"]["enabled"] is True
    assert audits[1].after_json["legal_hold"]["enabled"] is False


def test_audit_hash_chain_append_verify_and_tamper_detection(db):
    tenant = _tenant(db, "chain-t")
    write_runtime_audit(db, action="a.one", object_type="test", actor_id="u")
    write_runtime_audit(db, action="a.two", object_type="test", actor_id="u")
    write_runtime_audit(db, action="a.tenant", object_type="test", tenant_id=tenant.id, actor_id="u")
    direct = RuntimeAuditLog(
        tenant_id=None, action="a.direct", object_type="test", object_id="9", result="ok",
    )
    db.add(direct)
    db.commit()
    audit_action(db, actor="operator", action="a.action", object_type="test", object_id="1")

    rows = db.query(RuntimeAuditLog).order_by(RuntimeAuditLog.id.asc()).all()
    null_chain = [row for row in rows if row.tenant_id is None]
    tenant_chain = [row for row in rows if row.tenant_id == tenant.id]
    assert [row.chain_seq for row in null_chain] == [1, 2, 3, 4]
    assert [row.chain_seq for row in tenant_chain] == [1]
    assert null_chain[0].prev_hash == "" and tenant_chain[0].prev_hash == ""
    for previous, current in zip(null_chain, null_chain[1:]):
        assert current.prev_hash == previous.entry_hash
    for row in rows:
        assert row.entry_hash and len(row.entry_hash) == 64

    outcome = verify_audit_chain(db)
    assert outcome["ok"] is True
    assert outcome["checked"] == 5 and outcome["chains_checked"] == 2
    assert outcome["bad_count"] == 0 and outcome["legacy_unhashed"] == 0
    assert outcome["chain_head"]["id"] == rows[-1].id
    scoped = verify_audit_chain(db, tenant_id=tenant.id)
    assert scoped["ok"] is True and scoped["checked"] == 1

    tampered = rows[1]
    tampered.after_json = {"tampered": True}
    db.commit()
    outcome = verify_audit_chain(db)
    assert outcome["ok"] is False and outcome["bad_count"] >= 1
    assert outcome["first_bad"]["id"] == tampered.id
    assert outcome["first_bad"]["code"] == "entry_hash_mismatch"
    assert outcome["checked"] == 5


def test_audit_hash_chain_prev_link_truncation_and_tenant_scope(db):
    tenant_a, tenant_b = _tenant(db, "scope-a"), _tenant(db, "scope-b")
    for action in ("g.one", "g.two", "g.three", "g.four"):
        write_runtime_audit(db, action=action, object_type="test", actor_id="u")
    rows = db.query(RuntimeAuditLog).order_by(RuntimeAuditLog.id.asc()).all()

    second = rows[1]
    second.action = "g.two.tampered"
    second.entry_hash = compute_audit_entry_hash(
        row_chain_data(second), prev_hash=second.prev_hash, chain_seq=second.chain_seq,
    )
    db.commit()
    outcome = verify_audit_chain(db)
    assert outcome["ok"] is False
    assert outcome["first_bad"]["id"] == rows[2].id
    assert outcome["first_bad"]["code"] == "prev_hash_mismatch"

    db.query(RuntimeAuditLog).filter(RuntimeAuditLog.id.in_([rows[0].id, rows[1].id])).delete(
        synchronize_session=False,
    )
    db.commit()
    truncated = verify_audit_chain(db)
    assert truncated["ok"] is True and truncated["checked"] == 2
    assert truncated["scope"]["truncated_prefix"] is True

    write_runtime_audit(db, action="a.1", object_type="test", tenant_id=tenant_a.id, actor_id="u")
    write_runtime_audit(db, action="b.1", object_type="test", tenant_id=tenant_b.id, actor_id="u")
    write_runtime_audit(db, action="a.2", object_type="test", tenant_id=tenant_a.id, actor_id="u")
    write_runtime_audit(db, action="b.2", object_type="test", tenant_id=tenant_b.id, actor_id="u")
    scoped_before = verify_audit_chain(db, tenant_id=tenant_a.id)
    assert scoped_before["ok"] is True and scoped_before["checked"] == 2
    b_first = (
        db.query(RuntimeAuditLog)
        .filter(RuntimeAuditLog.tenant_id == tenant_b.id)
        .order_by(RuntimeAuditLog.chain_seq.asc()).first()
    )
    b_first.action = "b.1.tampered"
    db.commit()
    assert verify_audit_chain(db, tenant_id=tenant_a.id)["ok"] is True
    bad_b = verify_audit_chain(db, tenant_id=tenant_b.id)
    assert bad_b["ok"] is False and bad_b["first_bad"]["tenant_id"] == tenant_b.id
    assert bad_b["first_bad"]["code"] == "entry_hash_mismatch"
    bad_all = verify_audit_chain(db)
    assert bad_all["ok"] is False and bad_all["chains_checked"] >= 3

    old = RuntimeAuditLog(
        tenant_id=tenant_a.id, actor_type="human", actor_id="u", action="dated",
        object_type="test", object_id="1", result="ok",
        created_at=datetime(2025, 1, 1, 8, 0, tzinfo=timezone.utc),
    )
    db.add(old)
    db.commit()
    dated = verify_audit_chain(db, tenant_id=tenant_a.id, date_from="2025-01-01", date_to="2025-01-01")
    assert dated["checked"] == 1 and dated["ok"] is True


def test_archive_export_verify_chain_and_prune(tmp_path, db):
    settings = _settings(tmp_path)
    tenant = _tenant(db, "archive-t")
    write_runtime_audit(
        db, action="archive.test", object_type="test", tenant_id=tenant.id,
        actor_id="u", after={"note": "保留"},
    )
    service = AuditArchiveService(db, settings)
    result = service.archive_export(tenant_id=tenant.id, actor="archiver")
    file_path = Path(result["file_path"])
    manifest_path = Path(result["manifest_path"])
    assert file_path.is_file() and manifest_path.is_file()
    raw = file_path.read_bytes()
    assert hashlib.sha256(raw).hexdigest() == result["sha256"]
    payload = json.loads(raw)
    assert payload["archive_id"] == result["archive_id"]
    assert payload["record_count"] == 1 and payload["rows"][0]["action"] == "archive.test"
    assert payload["export_sha256"] == rows_sha256(payload["rows"]) == result["export_sha256"]
    assert db.query(RuntimeAuditLog).filter(
        RuntimeAuditLog.action == "audit.archive.write",
        RuntimeAuditLog.object_id == result["archive_id"],
        RuntimeAuditLog.tenant_id == tenant.id,
    ).count() == 1
    verified = service.verify_archive(result["archive_id"])
    assert verified["ok"] is True
    assert verified["checksum_ok"] and verified["manifest_ok"] and verified["json_ok"]
    assert verify_audit_chain(db)["ok"] is True

    chain_result = service.archive_chain_verification(tenant_id=tenant.id, actor="archiver")
    assert chain_result["verification"]["ok"] is True
    assert service.verify_archive(chain_result["archive_id"])["ok"] is True
    chain_payload = json.loads(Path(chain_result["file_path"]).read_text(encoding="utf-8"))
    assert chain_payload["verification"]["ok"] is True

    file_path.write_bytes(raw + b" ")
    corrupted = service.verify_archive(result["archive_id"])
    assert corrupted["ok"] is False and corrupted["checksum_ok"] is False
    assert any(issue["code"] == "ARCHIVE_CHECKSUM_MISMATCH" for issue in corrupted["issues"])
    file_path.write_bytes(raw)
    manifest_path.write_text(json.dumps({"archive_id": "wrong"}), encoding="utf-8")
    broken_manifest = service.verify_archive(result["archive_id"])
    assert broken_manifest["ok"] is False and broken_manifest["manifest_ok"] is False

    row = db.query(AuditArchive).filter_by(archive_id=result["archive_id"]).one()
    row.created_at = utcnow() - timedelta(days=100)
    db.commit()
    pruned = service.prune(retention_days=30, actor="archiver")
    assert result["archive_id"] in pruned["removed_ids"] and pruned["errors"] == []
    assert not file_path.exists() and not manifest_path.exists()
    assert db.query(AuditArchive).filter_by(archive_id=result["archive_id"]).first() is None
    assert db.query(RuntimeAuditLog).filter(RuntimeAuditLog.action == "audit.archive.prune").count() == 1
    index_text = (Path(settings.audit_archive_dir) / "manifest.jsonl").read_text(encoding="utf-8")
    assert '"event":"archive.prune"' in index_text
    assert service.prune(retention_days=30)["removed"] == 0
    assert service.prune(retention_days=0)["skipped"] is True


def test_archive_overwrite_prevention_auto_prune_and_unconfigured(tmp_path, db, monkeypatch):
    tenant = _tenant(db, "archive-guard")
    fixed_now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
    monkeypatch.setattr("app.v1.audit_archive.utcnow", lambda: fixed_now)
    monkeypatch.setattr("app.v1.audit_archive.uuid.uuid4", lambda: SimpleNamespace(hex="a" * 32))
    settings = _settings(tmp_path, audit_archive_dir=str(tmp_path / "guard"))
    service = AuditArchiveService(db, settings)
    first = service.archive_export(tenant_id=tenant.id, actor="archiver")
    original = Path(first["file_path"]).read_bytes()
    with pytest.raises(AppError) as exc:
        service.archive_export(tenant_id=tenant.id, actor="archiver")
    assert exc.value.status_code == 409
    assert Path(first["file_path"]).read_bytes() == original

    monkeypatch.undo()
    auto_settings = _settings(tmp_path, audit_archive_retention_days=30)
    auto = AuditArchiveService(db, auto_settings)
    old = auto.archive_export(tenant_id=tenant.id, actor="archiver")
    old_row = db.query(AuditArchive).filter_by(archive_id=old["archive_id"]).one()
    old_row.created_at = utcnow() - timedelta(days=90)
    db.commit()
    fresh = auto.archive_export(tenant_id=tenant.id, actor="archiver")
    assert db.query(AuditArchive).filter_by(archive_id=old["archive_id"]).first() is None
    assert not Path(old["file_path"]).exists()
    assert db.query(AuditArchive).filter_by(archive_id=fresh["archive_id"]).count() == 1

    unconfigured = AuditArchiveService(db, _settings(tmp_path, audit_archive_dir=""))
    with pytest.raises(AppError) as exc:
        unconfigured.archive_export(tenant_id=tenant.id, actor="archiver")
    assert exc.value.status_code == 422 and exc.value.code == ErrorCode.VALIDATION_ERROR


@pytest.fixture
def api_settings(tmp_path):
    return Settings(
        database_url=f"sqlite:///{tmp_path / 'api.db'}", adapter_mode="memory",
        secret_key="api-compliance-secret", bootstrap_admin_username="admin",
        bootstrap_admin_password="AdminPass123", app_env="test",
        audit_archive_dir=str(tmp_path / "api-archive"),
        audit_archive_retention_days=0, audit_log_retention_days=180,
        job_run_retention_days=90, session_retention_days=0,
        snapshot_retention_days=0, retention_batch_size=100,
    )


@pytest.fixture
def app(api_settings, tmp_path):
    reset_adapters()
    application = create_app(api_settings)
    application.state.snapshot_dir = tmp_path / "snapshots"
    return application


@pytest.fixture
def client(app):
    with TestClient(app) as c:
        yield c


def _seed_old_audit(app, tenant_id: int | None, age_days: float = 400) -> int:
    with app.state.session_factory() as db:
        row = RuntimeAuditLog(
            tenant_id=tenant_id, actor_type="human", actor_id="seeder",
            action="legacy.old", object_type="test", object_id="old", result="ok",
            created_at=utcnow() - timedelta(days=age_days),
        )
        db.add(row)
        db.commit()
        return row.id


def test_compliance_api_policy_chain_archive_permissions_isolation_and_report(
    app, client, api_settings, tmp_path,
):
    _login(client)
    tid_a = _create_tenant(client, "cpalpha")["id"]
    tid_b = _create_tenant(client, "cpbeta")["id"]
    _add_user(app, "admin-cpalpha", "tenant_admin", tid_a)
    _add_user(app, "viewer-cpalpha", "viewer", tid_a)
    _add_user(app, "auditor-cpalpha", "auditor", tid_a)
    policy_url = f"{BASE}/tenants/{tid_a}/retention-policy"

    initial = client.get(policy_url)
    assert initial.status_code == 200, initial.text
    initial_data = initial.json()["data"]
    assert initial_data["configured"] is False
    assert initial_data["effective"]["audit_log_retention_days"] == api_settings.audit_log_retention_days
    assert initial_data["legal_hold"]["active"] is False

    with TestClient(app) as owner_a:
        _login(owner_a, "owner-cpalpha", "OwnerPass123")
        assert owner_a.get(policy_url).status_code == 200
        assert owner_a.put(policy_url, json={"enabled": False}).status_code == 403
        assert owner_a.post(f"{BASE}/compliance/retention/run", json={}).status_code == 403
        assert owner_a.get(f"{BASE}/compliance/retention/runs").status_code == 403
        assert owner_a.get(f"{BASE}/compliance/audit-chain/verify").status_code == 403
        assert owner_a.post(f"{BASE}/compliance/audit-archives", json={}).status_code == 403
        assert owner_a.get(f"{BASE}/compliance/audit-archives").status_code == 403
    with TestClient(app) as admin_a:
        _login(admin_a, "admin-cpalpha", "UserPass123")
        assert admin_a.get(policy_url).status_code == 200
        assert admin_a.put(policy_url, json={"enabled": False}).status_code == 403
    with TestClient(app) as viewer_a:
        _login(viewer_a, "viewer-cpalpha", "UserPass123")
        assert viewer_a.get(policy_url).status_code == 403
    with TestClient(app) as auditor_a:
        _login(auditor_a, "auditor-cpalpha", "UserPass123")
        assert auditor_a.get(policy_url).status_code == 403
    with TestClient(app) as owner_b:
        _login(owner_b, "owner-cpbeta", "OwnerPass123")
        assert owner_b.get(policy_url).status_code == 403
    with app.state.session_factory() as db:
        denial = db.query(RuntimeAuditLog).filter(
            RuntimeAuditLog.action == "tenant.access_denied",
            RuntimeAuditLog.actor_id == "owner-cpbeta",
            RuntimeAuditLog.tenant_id == tid_a,
        ).first()
        assert denial is not None

    future = (utcnow() + timedelta(days=30)).isoformat()
    invalid_payloads = (
        {"legal_hold": True}, {"audit_log_retention_days": -1},
        {"snapshot_retention_days": "x"}, {"bogus": 1},
        {"legal_hold_until": "not-a-date"},
        {"legal_hold": True, "legal_hold_reason": "r",
         "legal_hold_until": (utcnow() - timedelta(days=1)).isoformat()},
    )
    for payload in invalid_payloads:
        resp = client.put(policy_url, json=payload)
        assert resp.status_code == 422, (payload, resp.text)

    updated = client.put(policy_url, json={
        "audit_log_retention_days": 10, "snapshot_retention_days": 15,
    })
    assert updated.status_code == 200, updated.text
    u_data = updated.json()["data"]
    assert u_data["configured"] is True and u_data["enabled"] is True
    assert u_data["overrides"]["audit_log_retention_days"] == 10
    assert u_data["effective"]["audit_log_retention_days"] == 10
    assert u_data["effective"]["snapshot_retention_days"] == 15
    held = client.put(policy_url, json={
        "legal_hold": True, "legal_hold_reason": "诉讼保全",
        "legal_hold_approval_ref": "APR-1", "legal_hold_until": future,
    })
    assert held.status_code == 200, held.text
    h_data = held.json()["data"]
    assert h_data["legal_hold"]["active"] is True
    assert h_data["legal_hold"]["reason"] == "诉讼保全"
    assert h_data["legal_hold"]["by"] == "admin"
    assert h_data["legal_hold"]["approval_ref"] == "APR-1"
    assert h_data["legal_hold"]["until"] is not None
    assert h_data["legal_hold"]["set_at"] is not None
    assert h_data["overrides"]["audit_log_retention_days"] == 10
    with app.state.session_factory() as db:
        updates = db.query(RuntimeAuditLog).filter(
            RuntimeAuditLog.action == "retention.policy.update",
            RuntimeAuditLog.tenant_id == tid_a,
        ).order_by(RuntimeAuditLog.id.asc()).all()
        assert len(updates) >= 2
        assert updates[-1].after_json["legal_hold"]["active"] is True

    old_a = _seed_old_audit(app, tid_a)
    old_b = _seed_old_audit(app, tid_b)
    dry = client.post(f"{BASE}/compliance/retention/run", json={"dry_run": True})
    assert dry.status_code == 200, dry.text
    dry_stats = dry.json()["data"]
    assert dry_stats["dry_run"] is True and dry_stats["errors"] == []
    assert any(entry.get("tenant_id") == tid_a and entry["reason"] == "legal_hold"
               for entry in dry_stats["skipped"])
    assert dry_stats["would_delete"]["audit_logs"] == 1
    with app.state.session_factory() as db:
        assert db.get(RuntimeAuditLog, old_a) is not None
        assert db.get(RuntimeAuditLog, old_b) is not None

    actual = client.post(f"{BASE}/compliance/retention/run", json={})
    assert actual.status_code == 200, actual.text
    stats = actual.json()["data"]
    assert stats["errors"] == [] and stats["audit_logs"] == 1
    assert any(entry.get("tenant_id") == tid_a and entry["reason"] == "legal_hold"
               for entry in stats["skipped"])
    with app.state.session_factory() as db:
        assert db.get(RuntimeAuditLog, old_a) is not None
        assert db.get(RuntimeAuditLog, old_b) is None
    runs = client.get(f"{BASE}/compliance/retention/runs")
    assert runs.status_code == 200
    runs_data = runs.json()["data"]
    assert runs_data["total"] >= 2
    assert runs_data["items"][0]["trigger_source"] == "api"

    verify_resp = client.get(f"{BASE}/compliance/audit-chain/verify")
    assert verify_resp.status_code == 200, verify_resp.text
    verify_data = verify_resp.json()["data"]
    assert verify_data["ok"] is True and verify_data["checked"] >= 1
    assert verify_data["legacy_unhashed"] == 0
    scoped = client.get(f"{BASE}/compliance/audit-chain/verify", params={"tenant_id": tid_a})
    assert scoped.status_code == 200
    assert scoped.json()["data"]["scope"]["tenant_id"] == tid_a
    assert scoped.json()["data"]["ok"] is True
    assert client.get(
        f"{BASE}/compliance/audit-chain/verify", params={"tenant_id": 999999},
    ).status_code == 404

    created = client.post(f"{BASE}/compliance/audit-archives", json={
        "archive_type": "audit_export", "tenant_id": tid_a,
    })
    assert created.status_code == 200, created.text
    archive = created.json()["data"]
    assert Path(archive["file_path"]).is_file()
    assert archive["record_count"] >= 1
    verified = client.get(f"{BASE}/compliance/audit-archives/{archive['archive_id']}/verify")
    assert verified.status_code == 200 and verified.json()["data"]["ok"] is True
    chain_created = client.post(f"{BASE}/compliance/audit-archives", json={
        "archive_type": "chain_verification", "tenant_id": tid_a,
    })
    assert chain_created.status_code == 200, chain_created.text
    assert chain_created.json()["data"]["verification"]["ok"] is True
    listing = client.get(f"{BASE}/compliance/audit-archives", params={"tenant_id": tid_a})
    assert listing.status_code == 200
    assert listing.json()["data"]["total"] >= 2
    assert client.post(f"{BASE}/compliance/audit-archives", json={
        "archive_type": "bogus",
    }).status_code == 422
    assert client.get(f"{BASE}/compliance/audit-archives/nope/verify").status_code == 404
    with app.state.session_factory() as db:
        row = db.query(AuditArchive).filter_by(archive_id=archive["archive_id"]).one()
        row.created_at = utcnow() - timedelta(days=10)
        db.commit()
    pruned = client.post(f"{BASE}/compliance/audit-archives/prune", json={"retention_days": 3})
    assert pruned.status_code == 200, pruned.text
    assert archive["archive_id"] in pruned.json()["data"]["removed_ids"]
    assert not Path(archive["file_path"]).exists()

    report = client.get(f"{BASE}/compliance/report")
    assert report.status_code == 200, report.text
    report_data = report.json()["data"]
    assert set(report_data["retention"]) == LEGACY_RETENTION_KEYS
    assert report_data["tenant_retention"]["configured_tenants"] == [tid_a]
    assert report_data["tenant_retention"]["legal_hold_active_tenants"] == [tid_a]
    assert report_data["tenant_retention"]["legal_hold_active_count"] == 1
    assert report_data["tenant_retention"]["latest_run"] is not None
    assert report_data["audit_chain"]["ok"] is True
    assert report_data["audit_archives"]["total"] >= 1
    assert api_settings.secret_key not in report.text
    by_tid = {item["tenant_id"]: item for item in report_data["tenants"]}
    assert by_tid[tid_a]["retention_policy"]["legal_hold"]["active"] is True
    assert by_tid[tid_b]["retention_policy"]["configured"] is False

    with TestClient(app) as owner_a:
        _login(owner_a, "owner-cpalpha", "OwnerPass123")
        own_report = owner_a.get(f"{BASE}/compliance/report")
        assert own_report.status_code == 200, own_report.text
        own_data = own_report.json()["data"]
        assert own_data["tenant_retention"]["legal_hold_active_tenants"] == [tid_a]
        assert [p["tenant_id"] for p in own_data["tenant_retention"]["policies"]] == [tid_a]
        assert own_data["audit_chain"]["ok"] is True
        assert "cpbeta" not in own_report.text
        assert owner_a.get(f"{BASE}/compliance/audit-archives/{archive['archive_id']}/verify").status_code == 403
        assert owner_a.post(f"{BASE}/compliance/audit-archives/prune", json={}).status_code == 403
    with TestClient(app) as owner_b:
        _login(owner_b, "owner-cpbeta", "OwnerPass123")
        report_b = owner_b.get(f"{BASE}/compliance/report")
        assert report_b.status_code == 200, report_b.text
        assert "cpalpha" not in report_b.text


def test_cli_audit_and_retention_commands(tmp_path, monkeypatch, capsys):
    parser = build_parser()
    assert parser.parse_args(["audit", "verify-chain"]).audit_command == "verify-chain"
    assert parser.parse_args(["retention", "runs"]).retention_command == "runs"
    settings = _settings(
        tmp_path, database_url=f"sqlite:///{tmp_path / 'cli.db'}",
        audit_archive_dir=str(tmp_path / "cli-archive"),
    )
    engine = build_engine(settings.database_url)
    init_db(engine)
    factory = make_session_factory(engine)
    with factory() as db:
        write_runtime_audit(db, action="cli.test", object_type="test", actor_id="u")
        db.commit()
    engine.dispose()
    monkeypatch.setattr("app.cli.get_settings", lambda: settings)

    assert cli_main(["audit", "verify-chain"]) == 0
    outcome = json.loads(capsys.readouterr().out)
    assert outcome["ok"] is True and outcome["checked"] >= 1
    assert cli_main(["audit", "archive"]) == 0
    archive = json.loads(capsys.readouterr().out)
    assert Path(archive["file_path"]).is_file()
    assert cli_main(["audit", "verify-archive", archive["archive_id"]]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True
    assert cli_main(["audit", "archives"]) == 0
    assert json.loads(capsys.readouterr().out)["total"] == 1
    assert cli_main(["audit", "prune-archives"]) == 0
    assert json.loads(capsys.readouterr().out)["removed"] == 0
    assert cli_main(["retention", "runs"]) == 0
    assert json.loads(capsys.readouterr().out)["total"] == 0
    assert cli_main(["retention", "policies"]) == 0
    assert json.loads(capsys.readouterr().out) == []
