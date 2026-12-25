"""P8-QA-03 follow-up: full pagination scans and restore apply with one-time confirm token."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401
from app.adapters.base import AdapterContext, QuerySpec, TableRef
from app.adapters.memory import MemoryAdapter
from app.adapters.registry import reset_adapters
from app.config import Settings
from app.db import Base, utcnow
from app.errors import AppError, ErrorCode
from app.main import create_app
from app.models import (
    JobRunState, PackInstalledAsset, PackSnapshot, RuntimeAuditLog,
    TenantPackBinding, TenantPackOverride,
)
from app.security import hash_token
from app.v1 import compliance
from app.v1.compliance import BackupService, DataRequestService, _iso
from test_compliance_backup import _add_user, _login, _prepare_tenant
from test_pack_switch import (
    asset_of, ctx_for, install_pack, publish_pack, seed_rows, seed_tenant,
)


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    session = Session()
    yield session
    session.close()
    engine.dispose()


def _tref(db, tenant_id: int, table_key: str, pack_id: str = "BIZ") -> TableRef:
    ref = asset_of(db, tenant_id, pack_id, "table", table_key).platform_ref
    return TableRef(table_id=ref["table_id"], name=ref["name"], key=ref["key"])


async def _all_rows(adapter, tenant, tref: TableRef):
    items, cursor = [], None
    while True:
        page = await adapter.list_records(ctx_for(tenant), tref, QuerySpec(limit=100, cursor=cursor))
        items.extend(page.items)
        if not page.next_cursor:
            return items
        cursor = page.next_cursor


def _row_by(rows, field: str, value):
    return next(r for r in rows if r.fields.get(field) == value)


async def _setup(db, tmp_path, code: str = "t1"):
    adapter = MemoryAdapter(platform="dingtalk")
    publish_pack(db, tmp_path, "BIZ", "biz")
    tenant = seed_tenant(db, "dingtalk", code)
    await install_pack(db, adapter, tenant.id, "BIZ")
    await seed_rows(db, adapter, tenant, "BIZ", "biz_project", [
        {"test_no": "P-1", "title": "one", "owner": "u1"},
        {"test_no": "P-2", "title": "two", "owner": "u2"},
    ])
    await seed_rows(db, adapter, tenant, "BIZ", "biz_item", [
        {"item_no": "I-1", "project_no": "P-1", "kind": "a"},
        {"item_no": "I-2", "project_no": "P-2", "kind": "b"},
    ])
    await seed_rows(db, adapter, tenant, "BIZ", "base_user", [
        {"user_id": "U-1", "name": "Subject"},
    ])
    snap_dir = tmp_path / "snapshots"
    backup = BackupService(db, adapter_factory=lambda platform: adapter, snapshot_dir=snap_dir)
    return backup, adapter, tenant


def _restore_jobs(db, tenant_id: int, snapshot_id: int) -> list[JobRunState]:
    return (
        db.query(JobRunState)
        .filter(JobRunState.job_key == f"restore:{tenant_id}:{snapshot_id}")
        .order_by(JobRunState.id.asc())
        .all()
    )


def _add_override(db, tenant_id: int, target_ref: str = "biz_project.title",
                  status: str = "effective") -> None:
    db.add(TenantPackOverride(
        tenant_id=tenant_id, pack_id="BIZ", override_type="rename_label",
        target_ref=target_ref, override_json={"label": "标题"}, version=1,
        status=status, requested_by="alice", approved_by="bob",
        effective_at=datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc),
    ))
    db.commit()


def _total_records(payload: dict) -> int:
    return sum(
        len(entry["records"]) for entry in payload["tables"].values()
        if isinstance(entry, dict) and isinstance(entry.get("records"), list)
    )


def _snapshot_payload(exported: dict) -> dict:
    return json.loads(Path(exported["storage_path"]).read_text(encoding="utf-8"))


# ------------------------------------------------------------------ restore apply


async def test_restore_apply_full_flow(db, tmp_path):
    backup, adapter, tenant = await _setup(db, tmp_path)
    _add_override(db, tenant.id)
    exported = await backup.export_tenant(tenant.id, actor="owner")
    sid = exported["snapshot_id"]
    payload = _snapshot_payload(exported)
    total = _total_records(payload)
    project_records = payload["tables"]["biz_project"]["records"]
    p1_id = next(r["id"] for r in project_records if r["fields"]["test_no"] == "P-1")
    p2_id = next(r["id"] for r in project_records if r["fields"]["test_no"] == "P-2")

    pref = _tref(db, tenant.id, "biz_project")
    await adapter.update_record(ctx_for(tenant), pref, p1_id, {"title": "changed"}, version=1)
    await adapter.delete_record(ctx_for(tenant), pref, p2_id)
    await seed_rows(db, adapter, tenant, "BIZ", "biz_project", [
        {"test_no": "P-3", "title": "extra3"}, {"test_no": "P-4", "title": "extra4"},
    ])
    db.query(TenantPackOverride).filter(TenantPackOverride.tenant_id == tenant.id).delete()
    _add_override(db, tenant.id, target_ref="biz_item.kind", status="draft")

    dry = await backup.restore_dry_run(tenant.id, sid)
    assert dry["ok"] is False
    token = dry["confirm_token"]
    assert token and dry["expires_at"]
    assert datetime.fromisoformat(dry["expires_at"]) > utcnow()
    codes = {d["code"] for d in dry["differences"]}
    assert {"TABLE_ROW_COUNT_DRIFT", "OVERRIDE_MISSING", "OVERRIDE_EXTRA"} <= codes

    jobs = _restore_jobs(db, tenant.id, sid)
    assert len(jobs) == 1 and jobs[0].status == "pending"
    stored = jobs[0].payload_summary
    assert stored["token_hash"] == hash_token(token)
    assert stored["used"] is False
    assert stored["tenant_id"] == tenant.id and stored["snapshot_id"] == sid
    assert token not in json.dumps(stored) and token not in jobs[0].run_id

    with pytest.raises(AppError) as exc:
        await backup.restore_apply(tenant.id, sid, "wrong-token", "owner")
    assert exc.value.code == ErrorCode.PACK_CONFIRM_TOKEN_INVALID and exc.value.status_code == 409
    with pytest.raises(AppError) as exc:
        await backup.restore_apply(tenant.id, sid, "", "owner")
    assert exc.value.code == ErrorCode.PACK_CONFIRM_TOKEN_INVALID

    result = await backup.restore_apply(tenant.id, sid, token, "owner")
    assert result["status"] == "restored"
    assert result["snapshot_id"] == sid and result["tenant_id"] == tenant.id
    assert result["created"] == 1 and result["updated"] == 1 and result["errors"] == []
    assert result["overrides_restored"] == 1
    assert result["checksum"] == exported["checksum"]
    assert result["created"] + result["updated"] + result["unchanged"] == total

    rows = await _all_rows(adapter, tenant, pref)
    by_no: dict = {}
    for row in rows:
        by_no.setdefault(row.fields.get("test_no"), []).append(row)
    assert by_no["P-1"][0].id == p1_id and by_no["P-1"][0].fields["title"] == "one"
    assert by_no["P-2"][0].id != p2_id and by_no["P-2"][0].fields["title"] == "two"
    assert by_no["P-3"] and by_no["P-4"]  # extra records created after backup remain

    db.expire_all()
    overrides = db.query(TenantPackOverride).filter(TenantPackOverride.tenant_id == tenant.id).all()
    assert len(overrides) == 1
    ov = overrides[0]
    assert (ov.pack_id, ov.override_type, ov.target_ref) == ("BIZ", "rename_label", "biz_project.title")
    assert ov.override_json == {"label": "标题"}
    assert ov.version == 1 and ov.status == "effective"
    assert ov.requested_by == "alice" and ov.approved_by == "bob"
    assert _iso(ov.effective_at) == "2026-01-02T03:04:05+00:00"

    audits = db.query(RuntimeAuditLog).filter(
        RuntimeAuditLog.action == "tenant.backup.restore",
        RuntimeAuditLog.tenant_id == tenant.id).all()
    assert len(audits) == 1
    audit = audits[0]
    assert audit.object_type == "pack_snapshot" and audit.object_id == str(sid)
    assert audit.result == "ok" and audit.actor_id == "owner" and audit.actor_type == "human"
    assert audit.after_json == {
        "created": 1, "updated": 1, "unchanged": result["unchanged"],
        "errors_count": 0, "overrides_restored": 1, "actor": "owner",
    }
    assert token not in json.dumps(audit.after_json)

    db.expire_all()
    job = db.get(JobRunState, jobs[0].id)
    assert job.status == "succeeded"
    assert job.payload_summary["used"] is True
    assert token not in json.dumps(job.payload_summary)

    with pytest.raises(AppError) as exc:
        await backup.restore_apply(tenant.id, sid, token, "owner")
    assert exc.value.code == ErrorCode.PACK_CONFIRM_TOKEN_INVALID and exc.value.status_code == 409
    assert db.query(RuntimeAuditLog).filter(
        RuntimeAuditLog.action == "tenant.backup.restore").count() == 1


async def test_restore_apply_second_run_is_unchanged(db, tmp_path):
    backup, adapter, tenant = await _setup(db, tmp_path)
    exported = await backup.export_tenant(tenant.id)
    sid = exported["snapshot_id"]
    total = _total_records(_snapshot_payload(exported))
    pref = _tref(db, tenant.id, "biz_project")
    p1 = _row_by(await _all_rows(adapter, tenant, pref), "test_no", "P-1")
    await adapter.update_record(ctx_for(tenant), pref, p1.id, {"title": "changed"}, version=p1.version)

    dry = await backup.restore_dry_run(tenant.id, sid)
    first = await backup.restore_apply(tenant.id, sid, dry["confirm_token"], "owner")
    assert (first["created"], first["updated"]) == (0, 1)
    assert first["unchanged"] == total - 1 and first["overrides_restored"] == 0

    dry2 = await backup.restore_dry_run(tenant.id, sid)
    assert dry2["ok"] is True and dry2["differences"] == []
    assert dry2["confirm_token"] != dry["confirm_token"]
    second = await backup.restore_apply(tenant.id, sid, dry2["confirm_token"], "owner")
    assert second["status"] == "restored"
    assert (second["created"], second["updated"]) == (0, 0)
    assert second["unchanged"] == total and second["errors"] == []
    with pytest.raises(AppError) as exc:
        await backup.restore_apply(tenant.id, sid, dry2["confirm_token"], "owner")
    assert exc.value.code == ErrorCode.PACK_CONFIRM_TOKEN_INVALID


async def test_restore_apply_token_expiry_and_scope(db, tmp_path):
    backup, _adapter, tenant = await _setup(db, tmp_path)
    exported = await backup.export_tenant(tenant.id)
    sid = exported["snapshot_id"]
    dry = await backup.restore_dry_run(tenant.id, sid)
    token = dry["confirm_token"]

    other = seed_tenant(db, "dingtalk", "t2")
    with pytest.raises(AppError) as exc:
        await backup.restore_apply(other.id, sid, token, "owner")
    assert exc.value.status_code == 403
    with pytest.raises(AppError) as exc:
        await backup.restore_apply(999_999, sid, token, "owner")
    assert exc.value.status_code == 404
    with pytest.raises(AppError) as exc:
        await backup.restore_apply(tenant.id, 999_999, token, "owner")
    assert exc.value.status_code == 404

    # a token issued for another snapshot is not accepted for this snapshot
    second = await backup.export_tenant(tenant.id)
    dry_other = await backup.restore_dry_run(tenant.id, second["snapshot_id"])
    with pytest.raises(AppError) as exc:
        await backup.restore_apply(tenant.id, sid, dry_other["confirm_token"], "owner")
    assert exc.value.code == ErrorCode.PACK_CONFIRM_TOKEN_INVALID

    job = _restore_jobs(db, tenant.id, sid)[0]
    job.payload_summary = {
        **job.payload_summary,
        "expires_at": (utcnow() - timedelta(seconds=5)).isoformat(),
    }
    db.commit()
    with pytest.raises(AppError) as exc:
        await backup.restore_apply(tenant.id, sid, token, "owner")
    assert exc.value.code == ErrorCode.PACK_CONFIRM_TOKEN_EXPIRED and exc.value.status_code == 409

    dry_new = await backup.restore_dry_run(tenant.id, sid)
    assert dry_new["ok"] is True
    result = await backup.restore_apply(tenant.id, sid, dry_new["confirm_token"], "owner")
    assert result["status"] == "restored" and (result["created"], result["updated"]) == (0, 0)


async def test_restore_apply_rejects_tampered_snapshot(db, tmp_path):
    backup, adapter, tenant = await _setup(db, tmp_path)
    exported = await backup.export_tenant(tenant.id)
    sid = exported["snapshot_id"]
    pref = _tref(db, tenant.id, "biz_project")
    p1 = _row_by(await _all_rows(adapter, tenant, pref), "test_no", "P-1")
    await adapter.update_record(ctx_for(tenant), pref, p1.id, {"title": "changed"}, version=p1.version)
    dry = await backup.restore_dry_run(tenant.id, sid)

    path = Path(exported["storage_path"])
    data = json.loads(path.read_text(encoding="utf-8"))
    data["tenant"]["name"] = "Tampered"
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(AppError) as exc:
        await backup.restore_apply(tenant.id, sid, dry["confirm_token"], "owner")
    assert exc.value.code == ErrorCode.VALIDATION_ERROR and exc.value.status_code == 422
    assert any(i["code"] == "CHECKSUM_MISMATCH" for i in exc.value.details["issues"])

    job = _restore_jobs(db, tenant.id, sid)[0]
    assert job.status == "failed" and job.payload_summary["used"] is True
    rows = await _all_rows(adapter, tenant, pref)
    assert _row_by(rows, "test_no", "P-1").fields["title"] == "changed"
    with pytest.raises(AppError) as exc:
        await backup.restore_apply(tenant.id, sid, dry["confirm_token"], "owner")
    assert exc.value.status_code == 409


async def test_restore_apply_binding_mismatch_no_writes(db, tmp_path):
    backup, adapter, tenant = await _setup(db, tmp_path)
    exported = await backup.export_tenant(tenant.id)
    sid = exported["snapshot_id"]
    pref = _tref(db, tenant.id, "biz_project")
    p1 = _row_by(await _all_rows(adapter, tenant, pref), "test_no", "P-1")
    await adapter.update_record(ctx_for(tenant), pref, p1.id, {"title": "changed"}, version=p1.version)
    _add_override(db, tenant.id, target_ref="biz_item.kind", status="draft")
    dry = await backup.restore_dry_run(tenant.id, sid)

    binding = db.query(TenantPackBinding).filter(TenantPackBinding.tenant_id == tenant.id).one()
    binding.pack_version = "9.9.9"
    db.commit()
    with pytest.raises(AppError) as exc:
        await backup.restore_apply(tenant.id, sid, dry["confirm_token"], "owner")
    assert exc.value.code == ErrorCode.CONFLICT and exc.value.status_code == 409
    assert exc.value.details == {
        "current": {"pack_id": "BIZ", "pack_version": "9.9.9"},
        "snapshot": {"pack_id": "BIZ", "pack_version": "1.0.0"},
    }
    assert _row_by(await _all_rows(adapter, tenant, pref), "test_no", "P-1").fields["title"] == "changed"
    assert db.query(TenantPackOverride).filter(
        TenantPackOverride.tenant_id == tenant.id,
        TenantPackOverride.target_ref == "biz_item.kind").count() == 1
    assert db.query(RuntimeAuditLog).filter(RuntimeAuditLog.action == "tenant.backup.restore").count() == 0
    assert _restore_jobs(db, tenant.id, sid)[0].status == "failed"

    binding = db.query(TenantPackBinding).filter(TenantPackBinding.tenant_id == tenant.id).one()
    binding.pack_version = "1.0.0"
    db.commit()
    dry2 = await backup.restore_dry_run(tenant.id, sid)
    result = await backup.restore_apply(tenant.id, sid, dry2["confirm_token"], "owner")
    assert result["status"] == "restored"
    assert _row_by(await _all_rows(adapter, tenant, pref), "test_no", "P-1").fields["title"] == "one"


async def test_restore_apply_missing_table_preflight_no_writes(db, tmp_path):
    backup, adapter, tenant = await _setup(db, tmp_path)
    exported = await backup.export_tenant(tenant.id)
    sid = exported["snapshot_id"]
    pref = _tref(db, tenant.id, "biz_project")
    p1 = _row_by(await _all_rows(adapter, tenant, pref), "test_no", "P-1")
    await adapter.update_record(ctx_for(tenant), pref, p1.id, {"title": "changed"}, version=p1.version)
    _add_override(db, tenant.id, target_ref="biz_item.kind", status="draft")
    dry = await backup.restore_dry_run(tenant.id, sid)

    item_asset = asset_of(db, tenant.id, "BIZ", "table", "biz_item")
    item_asset.status = "archived"
    db.commit()
    with pytest.raises(AppError) as exc:
        await backup.restore_apply(tenant.id, sid, dry["confirm_token"], "owner")
    assert exc.value.code == ErrorCode.VALIDATION_ERROR and exc.value.status_code == 422
    assert exc.value.details == {"missing_tables": ["biz_item"]}
    assert _row_by(await _all_rows(adapter, tenant, pref), "test_no", "P-1").fields["title"] == "changed"
    assert db.query(TenantPackOverride).filter(
        TenantPackOverride.tenant_id == tenant.id,
        TenantPackOverride.target_ref == "biz_item.kind").count() == 1
    assert db.query(RuntimeAuditLog).filter(RuntimeAuditLog.action == "tenant.backup.restore").count() == 0

    item_asset.status = "active"
    db.commit()
    dry2 = await backup.restore_dry_run(tenant.id, sid)
    result = await backup.restore_apply(tenant.id, sid, dry2["confirm_token"], "owner")
    assert result["status"] == "restored"
    assert _row_by(await _all_rows(adapter, tenant, pref), "test_no", "P-1").fields["title"] == "one"


# ------------------------------------------------------------------ full pagination


async def test_full_pagination_export_delete_and_counts(db, tmp_path, monkeypatch):
    monkeypatch.setattr(compliance, "SCAN_PAGE_SIZE", 4)
    adapter = MemoryAdapter(platform="dingtalk")
    publish_pack(db, tmp_path, "BIZ", "biz")
    tenant = seed_tenant(db, "dingtalk", "pg1")
    await install_pack(db, adapter, tenant.id, "BIZ")
    projects = [{"test_no": "BULK-1", "title": f"p{i}"} for i in range(9)]
    projects += [{"test_no": "OTHER-1", "title": "o1"}, {"test_no": "OTHER-2", "title": "o2"}]
    await seed_rows(db, adapter, tenant, "BIZ", "biz_project", projects)
    await seed_rows(db, adapter, tenant, "BIZ", "biz_item", [
        {"item_no": f"I-{i}", "project_no": "BULK-1", "kind": "a"} for i in range(6)
    ])
    snap_dir = tmp_path / "snapshots"
    backup = BackupService(db, adapter_factory=lambda platform: adapter, snapshot_dir=snap_dir)
    svc = DataRequestService(db, adapter_factory=lambda platform: adapter, snapshot_dir=snap_dir)

    req = await svc.create_request(tenant.id, "access", "ANY", "alice")
    await svc.approve_request(tenant.id, req["record_id"], "bob")
    done = await svc.execute_request(tenant.id, req["record_id"], "carol")
    result = json.loads(done["result"])
    assert result["row_counts"]["biz_project"] == 11
    assert result["row_counts"]["biz_item"] == 6
    access_snap = db.get(PackSnapshot, done["snapshot_id"])
    access_data = json.loads(Path(access_snap.storage_path).read_text(encoding="utf-8"))
    assert len(access_data["tables"]["biz_project"]) == 11
    assert len(access_data["tables"]["biz_item"]) == 6

    exported = await backup.export_tenant(tenant.id)
    assert exported["row_counts"]["biz_project"] == 11
    assert exported["row_counts"]["biz_item"] == 6
    payload = _snapshot_payload(exported)
    assert len(payload["tables"]["biz_project"]["records"]) == 11
    assert len(payload["tables"]["biz_item"]["records"]) == 6

    pref = _tref(db, tenant.id, "biz_project")
    other = _row_by(await _all_rows(adapter, tenant, pref), "test_no", "OTHER-2")
    await adapter.delete_record(ctx_for(tenant), pref, other.id)
    dry = await backup.restore_dry_run(tenant.id, exported["snapshot_id"])
    assert any(d["code"] == "TABLE_ROW_COUNT_DRIFT" and d["table"] == "biz_project"
               and d["snapshot"] == 11 and d["current"] == 10 for d in dry["differences"])

    del_req = await svc.create_request(tenant.id, "delete", "BULK-1", "alice")
    await svc.approve_request(tenant.id, del_req["record_id"], "bob")
    deleted = await svc.execute_request(tenant.id, del_req["record_id"], "carol")
    proof = json.loads(deleted["deletion_proof"])
    assert proof["tables"]["biz_project"] == 9
    assert proof["tables"]["biz_item"] == 6
    assert proof["total_deleted"] == 15 and proof["errors"] == []
    remaining = await _all_rows(adapter, tenant, pref)
    assert [r.fields["test_no"] for r in remaining] == ["OTHER-1"]


async def test_scan_safety_cap_reports_truncation(db, tmp_path, monkeypatch):
    monkeypatch.setattr(compliance, "SCAN_PAGE_SIZE", 2)
    monkeypatch.setattr(compliance, "SCAN_MAX_RECORDS", 5)
    adapter = MemoryAdapter(platform="dingtalk")
    publish_pack(db, tmp_path, "BIZ", "biz")
    tenant = seed_tenant(db, "dingtalk", "cap1")
    await install_pack(db, adapter, tenant.id, "BIZ")
    await seed_rows(db, adapter, tenant, "BIZ", "biz_project", [
        {"test_no": f"C-{i}", "title": f"t{i}"} for i in range(8)
    ])
    snap_dir = tmp_path / "snapshots"
    backup = BackupService(db, adapter_factory=lambda platform: adapter, snapshot_dir=snap_dir)
    exported = await backup.export_tenant(tenant.id)
    assert exported["row_counts"]["biz_project"] == 5
    payload = _snapshot_payload(exported)
    entry = payload["tables"]["biz_project"]
    assert len(entry["records"]) == 5
    assert entry["warnings"][0]["code"] == "SCAN_TRUNCATED"
    assert entry["warnings"][0]["max_records"] == 5
    assert backup.verify_backup(exported["snapshot_id"])["ok"] is True
    dry = await backup.restore_dry_run(tenant.id, exported["snapshot_id"])
    assert any(d["code"] == "SCAN_TRUNCATED" and d["table"] == "biz_project"
               for d in dry["differences"])


# ------------------------------------------------------------------ API / CLI


@pytest.fixture
def settings(tmp_path):
    return Settings(
        database_url=f"sqlite:///{tmp_path}/restore.db",
        adapter_mode="memory",
        secret_key="test-secret",
        bootstrap_admin_username="admin",
        bootstrap_admin_password="AdminPass123",
        app_env="test",
    )


@pytest.fixture
def adapter():
    return MemoryAdapter(platform="dingtalk")


@pytest.fixture
def app(settings, adapter, tmp_path):
    reset_adapters()
    application = create_app(settings, adapter_factory=lambda platform: adapter)
    application.state.snapshot_dir = tmp_path / "api_snapshots"
    return application


@pytest.fixture
def client(app):
    with TestClient(app) as c:
        yield c


def _project_ref(app, tenant_id: int) -> dict:
    with app.state.session_factory() as db:
        asset = db.query(PackInstalledAsset).filter_by(
            tenant_id=tenant_id, pack_id="BIZ", asset_type="table", asset_key="biz_project").one()
        return dict(asset.platform_ref)


def test_api_restore_apply_permissions_and_flow(app, client, adapter, tmp_path):
    tid_a = _prepare_tenant(app, adapter, tmp_path, "rsa", rows=[
        {"test_no": "R-1", "title": "one"}, {"test_no": "R-2", "title": "two"},
    ])
    tid_b = _prepare_tenant(app, adapter, tmp_path, "rsb")
    _add_user(app, tid_a, "owner-ra", "tenant_owner")
    _add_user(app, tid_a, "admin-ra", "tenant_admin")
    _add_user(app, tid_b, "owner-rb", "tenant_owner")
    base = "/admin/api/v1"

    assert client.post(f"{base}/tenants/{tid_a}/backup/1/restore",
                       json={"confirm_token": "x"}).status_code == 401

    with TestClient(app) as owner_a, TestClient(app) as admin_a:
        _login(owner_a, "owner-ra", "Passw0rd!")
        _login(admin_a, "admin-ra", "Passw0rd!")
        backup_resp = owner_a.post(f"{base}/tenants/{tid_a}/backup")
        assert backup_resp.status_code == 200, backup_resp.text
        sid = backup_resp.json()["data"]["snapshot_id"]
        ref = _project_ref(app, tid_a)
        ctx = AdapterContext(tenant_id=tid_a, platform="dingtalk")
        tref = TableRef(table_id=ref["table_id"], name=ref["name"], key=ref["key"])
        rows = asyncio.run(adapter.list_records(ctx, tref, QuerySpec(limit=100))).items
        target = next(r for r in rows if r.fields.get("test_no") == "R-1")
        asyncio.run(adapter.delete_record(ctx, tref, target.id))

        dry = owner_a.post(f"{base}/tenants/{tid_a}/backup/{sid}/restore-dry-run")
        assert dry.status_code == 200, dry.text
        dry_data = dry.json()["data"]
        token = dry_data["confirm_token"]
        assert dry_data["ok"] is False and dry_data["expires_at"]
        assert any(d["code"] == "TABLE_ROW_COUNT_DRIFT" for d in dry_data["differences"])

        assert admin_a.post(f"{base}/tenants/{tid_a}/backup/{sid}/restore",
                            json={"confirm_token": token}).status_code == 403
        assert owner_a.post(f"{base}/tenants/{tid_b}/backup/{sid}/restore",
                            json={"confirm_token": token}).status_code == 403
        assert owner_a.post(f"{base}/tenants/{tid_a}/backup/{sid}/restore",
                            json={}).status_code == 422
        wrong = owner_a.post(f"{base}/tenants/{tid_a}/backup/{sid}/restore",
                             json={"confirm_token": "nope"})
        assert wrong.status_code == 409
        assert wrong.json()["code"] == ErrorCode.PACK_CONFIRM_TOKEN_INVALID

        ok = owner_a.post(f"{base}/tenants/{tid_a}/backup/{sid}/restore",
                          json={"confirm_token": token})
        assert ok.status_code == 200, ok.text
        data = ok.json()["data"]
        assert data["status"] == "restored" and data["created"] == 1 and data["errors"] == []
        assert data["snapshot_id"] == sid
        rows_after = asyncio.run(adapter.list_records(ctx, tref, QuerySpec(limit=100))).items
        assert {r.fields["test_no"] for r in rows_after} == {"R-1", "R-2"}

        again = owner_a.post(f"{base}/tenants/{tid_a}/backup/{sid}/restore",
                             json={"confirm_token": token})
        assert again.status_code == 409

    with TestClient(app) as owner_b:
        _login(owner_b, "owner-rb", "Passw0rd!")
        assert owner_b.post(f"{base}/tenants/{tid_a}/backup/{sid}/restore",
                            json={"confirm_token": token}).status_code == 403

    _login(client, "admin", "AdminPass123")
    backup_b = client.post(f"{base}/tenants/{tid_b}/backup")
    assert backup_b.status_code == 200, backup_b.text
    sid_b = backup_b.json()["data"]["snapshot_id"]
    dry_b = client.post(f"{base}/tenants/{tid_b}/backup/{sid_b}/restore-dry-run")
    assert dry_b.status_code == 200
    token_b = dry_b.json()["data"]["confirm_token"]
    restored_b = client.post(f"{base}/tenants/{tid_b}/backup/{sid_b}/restore",
                             json={"confirm_token": token_b})
    assert restored_b.status_code == 200, restored_b.text
    assert restored_b.json()["data"]["status"] == "restored"

    with app.state.session_factory() as db:
        audits = db.query(RuntimeAuditLog).filter(
            RuntimeAuditLog.action == "tenant.backup.restore").all()
        by_tenant: dict = {}
        for audit in audits:
            by_tenant.setdefault(audit.tenant_id, []).append(audit)
    assert len(by_tenant[tid_a]) == 1
    assert by_tenant[tid_a][0].actor_id == "owner-ra"
    assert by_tenant[tid_a][0].object_id == str(sid)
    assert by_tenant[tid_a][0].result == "ok"
    assert by_tenant[tid_a][0].after_json["actor"] == "owner-ra"
    assert len(by_tenant[tid_b]) == 1 and by_tenant[tid_b][0].actor_id == "admin"
