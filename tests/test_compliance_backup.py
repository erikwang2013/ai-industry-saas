"""P8-QA-03: B16 data requests, tenant backup/verify/restore dry-run, CLI and API tests."""
from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401
from app.adapters.base import QuerySpec, TableRef
from app.adapters.memory import MemoryAdapter
from app.adapters.registry import reset_adapters
from app.cli import build_parser
from app.config import Settings
from app.db import Base
from app.errors import AppError, ErrorCode
from app.main import create_app
from app.models import (
    ConsoleUser, PackInstalledAsset, PackInstalledDefinition, PackRegistry, PackSnapshot,
    RuntimeAuditLog, TenantPackBinding,
)
from app.security import hash_password
from app.v1.compliance import BackupService, DataRequestService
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


async def prepared(db, tmp_path):
    adapter = MemoryAdapter(platform="dingtalk")
    publish_pack(db, tmp_path, "BIZ", "biz")
    tenant = seed_tenant(db, "dingtalk", "c1")
    await install_pack(db, adapter, tenant.id, "BIZ")
    await seed_rows(db, adapter, tenant, "BIZ", "biz_project", [
        {"test_no": "SUBJ-1", "title": "one", "owner": "SUBJ-1"},
        {"test_no": "OTHER-1", "title": "two", "owner": "OTHER-1"},
    ])
    await seed_rows(db, adapter, tenant, "BIZ", "biz_item", [
        {"item_no": "I-1", "project_no": "SUBJ-1", "kind": "a"},
        {"item_no": "I-2", "project_no": "OTHER-1", "kind": "b"},
    ])
    await seed_rows(db, adapter, tenant, "BIZ", "base_user", [
        {"user_id": "SUBJ-1", "name": "Subject", "mobile": "13800000001"},
    ])
    snap_dir = tmp_path / "snapshots"
    svc = DataRequestService(db, adapter_factory=lambda platform: adapter, snapshot_dir=snap_dir)
    backup = BackupService(db, adapter_factory=lambda platform: adapter, snapshot_dir=snap_dir)
    return svc, backup, adapter, tenant


async def table_rows(adapter: MemoryAdapter, db, tenant, pack_id: str, table_key: str):
    asset = asset_of(db, tenant.id, pack_id, "table", table_key)
    ref = asset.platform_ref
    tref = TableRef(table_id=ref["table_id"], name=ref["name"], key=ref["key"])
    page = await adapter.list_records(ctx_for(tenant), tref, QuerySpec(limit=100))
    return page.items


# ------------------------------------------------------------------ data requests


async def test_data_request_create_list_and_validation(db, tmp_path):
    svc, _backup, _adapter, tenant = await prepared(db, tmp_path)
    created = await svc.create_request(tenant.id, "access", "SUBJ-1", "alice", "please export")
    assert created["status"] == "pending"
    assert created["request_type"] == "access"
    assert created["subject_ref"] == "SUBJ-1"
    assert created["applicant"] == "alice"
    assert created["approver_id"] is None
    assert created["steps"][0]["step"] == "created"
    assert created["steps"][0]["description"] == "please export"

    listed = await svc.list_requests(tenant.id)
    assert [r["record_id"] for r in listed] == [created["record_id"]]

    with pytest.raises(AppError) as exc:
        await svc.create_request(tenant.id, "bogus", "SUBJ-1", "alice")
    assert exc.value.status_code == 422
    with pytest.raises(AppError) as exc:
        await svc.create_request(tenant.id, "delete", "   ", "alice")
    assert exc.value.status_code == 422

    other = seed_tenant(db, "dingtalk", "c2")
    with pytest.raises(AppError) as exc:
        await svc.create_request(other.id, "access", "SUBJ-1", "alice")
    assert exc.value.status_code == 409


async def test_data_request_approve_reject_and_dual_review(db, tmp_path):
    svc, _backup, _adapter, tenant = await prepared(db, tmp_path)
    req = await svc.create_request(tenant.id, "correct", "SUBJ-1", "alice")
    rid = req["record_id"]

    with pytest.raises(AppError) as exc:
        await svc.approve_request(tenant.id, rid, "alice")
    assert exc.value.code == ErrorCode.SELF_APPROVAL_FORBIDDEN

    with pytest.raises(AppError) as exc:
        await svc.execute_request(tenant.id, rid, "carol")
    assert exc.value.status_code == 422

    approved = await svc.approve_request(tenant.id, rid, "bob", approve=True, comment="ok")
    assert approved["status"] == "approved"
    assert approved["approver_id"] == "bob"
    assert approved["steps"][-1]["step"] == "approved"

    with pytest.raises(AppError) as exc:
        await svc.approve_request(tenant.id, rid, "bob")
    assert exc.value.status_code == 409

    with pytest.raises(AppError) as exc:
        await svc.execute_request(tenant.id, rid, "bob")
    assert exc.value.status_code == 422

    done = await svc.execute_request(tenant.id, rid, "carol")
    assert done["status"] == "completed"
    assert done["result"] == "manual_correction_recorded"
    assert done["deletion_proof"] is None
    assert done["completed_at"]
    assert done["steps"][-1]["action"] == "correct"

    req2 = await svc.create_request(tenant.id, "delete", "SUBJ-1", "alice")
    rejected = await svc.approve_request(tenant.id, req2["record_id"], "bob",
                                        approve=False, comment="no basis")
    assert rejected["status"] == "rejected"
    assert rejected["result"] == "no basis"
    assert rejected["steps"][-1]["step"] == "rejected"

    with pytest.raises(AppError) as exc:
        await svc.approve_request(tenant.id, "rec-missing", "bob")
    assert exc.value.status_code == 404

    actions = [r.action for r in db.query(RuntimeAuditLog)
               .filter(RuntimeAuditLog.tenant_id == tenant.id).all()]
    assert "data_request.create" in actions
    assert "data_request.approve" in actions
    assert "data_request.execute" in actions


async def test_data_request_access_export_snapshot(db, tmp_path):
    svc, _backup, _adapter, tenant = await prepared(db, tmp_path)
    req = await svc.create_request(tenant.id, "access", "SUBJ-1", "alice")
    await svc.approve_request(tenant.id, req["record_id"], "bob")
    done = await svc.execute_request(tenant.id, req["record_id"], "carol")

    assert done["status"] == "completed"
    assert done["snapshot_id"]
    result = json.loads(done["result"])
    assert result["snapshot_id"] == done["snapshot_id"]
    assert result["row_counts"]["biz_project"] == 2
    assert result["row_counts"]["biz_item"] == 2

    snap = db.get(PackSnapshot, done["snapshot_id"])
    assert snap.snapshot_type == "data_request_export"
    path = Path(snap.storage_path)
    assert path.is_file()
    assert hashlib.sha256(path.read_bytes()).hexdigest() == snap.checksum
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["tenant_code"] == tenant.tenant_code
    assert len(data["tables"]["biz_project"]) == 2
    assert "base_data_request" in data["tables"]


async def test_data_request_delete_proof_and_base_tables_untouched(db, tmp_path):
    svc, _backup, adapter, tenant = await prepared(db, tmp_path)
    req = await svc.create_request(tenant.id, "delete", "SUBJ-1", "alice")
    await svc.approve_request(tenant.id, req["record_id"], "bob")
    done = await svc.execute_request(tenant.id, req["record_id"], "carol")

    assert done["status"] == "completed"
    assert done["result"] == "deleted"
    proof = json.loads(done["deletion_proof"])
    assert proof["tables"]["biz_project"] == 1
    assert proof["tables"]["biz_item"] == 1
    assert proof["total_deleted"] == 2
    assert proof["errors"] == []
    assert proof["subject_ref"] == "SUBJ-1"

    project_rows = await table_rows(adapter, db, tenant, "BIZ", "biz_project")
    assert [r.fields["test_no"] for r in project_rows] == ["OTHER-1"]
    item_rows = await table_rows(adapter, db, tenant, "BIZ", "biz_item")
    assert [r.fields["item_no"] for r in item_rows] == ["I-2"]
    base_users = await table_rows(adapter, db, tenant, "BIZ", "base_user")
    assert [r.fields["user_id"] for r in base_users] == ["SUBJ-1"]
    request_rows = await table_rows(adapter, db, tenant, "BIZ", "base_data_request")
    assert any(r.id == req["record_id"] for r in request_rows)

    req2 = await svc.create_request(tenant.id, "retention_cleanup", "OTHER-1", "alice")
    await svc.approve_request(tenant.id, req2["record_id"], "bob")
    done2 = await svc.execute_request(tenant.id, req2["record_id"], "carol")
    assert done2["status"] == "completed"
    assert done2["result"] == "deleted"
    proof2 = json.loads(done2["deletion_proof"])
    assert proof2["total_deleted"] == 2
    assert await table_rows(adapter, db, tenant, "BIZ", "biz_project") == []
    assert len(await table_rows(adapter, db, tenant, "BIZ", "base_user")) == 1


# ------------------------------------------------------------------ backup


async def test_backup_export_verify_restore_dry_run_and_drift(db, tmp_path):
    _svc, backup, adapter, tenant = await prepared(db, tmp_path)
    exported = await backup.export_tenant(tenant.id, actor="cli")
    snap = db.get(PackSnapshot, exported["snapshot_id"])
    assert snap is not None
    assert snap.snapshot_type == "tenant_backup"
    assert exported["row_counts"]["biz_project"] == 2
    assert exported["table_count"] >= 4

    path = Path(exported["storage_path"])
    raw = path.read_bytes()
    assert hashlib.sha256(raw).hexdigest() == exported["checksum"]
    payload = json.loads(raw.decode("utf-8"))
    assert payload["schema_version"] == 1
    assert payload["tenant"]["tenant_code"] == tenant.tenant_code
    assert payload["tables"]["biz_project"]["platform_ref"]["key"] == "biz_project"
    assert len(payload["tables"]["biz_project"]["records"]) == 2
    assert any(p["pack_id"] == "BIZ" and p["version"] == "1.0.0" for p in payload["packs"])
    assert payload["bindings"][0]["binding_status"] == "active"

    verified = backup.verify_backup(snap.id)
    assert verified["ok"] is True, verified["issues"]
    assert verified["checksum_ok"] is True
    assert verified["issues"] == []

    dry = await backup.restore_dry_run(tenant.id, snap.id)
    assert dry["ok"] is True, dry["differences"]
    assert dry["differences"] == []
    assert dry["checked_at"]
    assert dry["confirm_token"]
    assert dry["expires_at"]

    actions = [r.action for r in db.query(RuntimeAuditLog)
               .filter(RuntimeAuditLog.tenant_id == tenant.id).all()]
    assert "tenant.backup.export" in actions

    # mutate tenant state -> dry run detects binding, asset, definition and row drift
    binding = db.query(TenantPackBinding).filter(TenantPackBinding.tenant_id == tenant.id).one()
    binding.pack_version = "9.9.9"
    defn = db.query(PackInstalledDefinition).filter(PackInstalledDefinition.tenant_id == tenant.id).first()
    db.delete(defn)
    dash = db.query(PackInstalledAsset).filter(
        PackInstalledAsset.tenant_id == tenant.id, PackInstalledAsset.asset_type == "dashboard").first()
    db.delete(dash)
    db.commit()
    asset = asset_of(db, tenant.id, "BIZ", "table", "biz_project")
    ref = asset.platform_ref
    tref = TableRef(table_id=ref["table_id"], name=ref["name"], key=ref["key"])
    await adapter.create_record(ctx_for(tenant), tref, {"test_no": "NEW-1", "title": "new"})

    drift = await backup.restore_dry_run(tenant.id, snap.id)
    assert drift["ok"] is False
    codes = {d["code"] for d in drift["differences"]}
    assert {"BINDING_VERSION_DRIFT", "ASSET_MISSING", "DEFINITION_MISSING",
            "TABLE_ROW_COUNT_DRIFT"} <= codes
    row_drift = [d for d in drift["differences"] if d["code"] == "TABLE_ROW_COUNT_DRIFT"]
    assert any(d["table"] == "biz_project" and d["snapshot"] == 2 and d["current"] == 3
               for d in row_drift)

    # tampered payload -> checksum mismatch
    tampered = json.loads(raw.decode("utf-8"))
    tampered["tenant"]["name"] = "Tampered"
    path.write_text(json.dumps(tampered, ensure_ascii=False), encoding="utf-8")
    bad = backup.verify_backup(snap.id)
    assert bad["ok"] is False
    assert bad["checksum_ok"] is False
    assert any(i["code"] == "CHECKSUM_MISMATCH" for i in bad["issues"])

    # missing file -> reported issue
    path.unlink()
    missing = backup.verify_backup(snap.id)
    assert missing["ok"] is False
    assert missing["checksum_ok"] is False
    assert missing["issues"][0]["code"] == "SNAPSHOT_FILE_MISSING"

    with pytest.raises(AppError) as exc:
        backup.verify_backup(999_999)
    assert exc.value.status_code == 404
    with pytest.raises(AppError) as exc:
        await backup.restore_dry_run(tenant.id, snap.id)
    assert exc.value.status_code == 422


async def test_backup_restore_dry_run_rejects_foreign_snapshot(db, tmp_path):
    _svc, backup, _adapter, tenant = await prepared(db, tmp_path)
    exported = await backup.export_tenant(tenant.id)
    other = seed_tenant(db, "dingtalk", "c9")
    with pytest.raises(AppError) as exc:
        await backup.restore_dry_run(other.id, exported["snapshot_id"])
    assert exc.value.status_code == 403


# ------------------------------------------------------------------ CLI


def test_cli_parser_includes_backup_commands():
    parser = build_parser()
    backup = parser.parse_args(["tenant", "backup", "7"])
    assert backup.command == "tenant" and backup.tenant_command == "backup"
    assert backup.tenant_id == 7
    verify = parser.parse_args(["tenant", "verify-backup", "3"])
    assert verify.tenant_command == "verify-backup" and verify.snapshot_id == 3
    dry = parser.parse_args(["tenant", "restore-dry-run", "7", "3"])
    assert dry.tenant_command == "restore-dry-run"
    assert dry.tenant_id == 7 and dry.snapshot_id == 3
    restore = parser.parse_args(["tenant", "restore", "7", "3", "--confirm-token", "tok-abc"])
    assert restore.tenant_command == "restore"
    assert restore.tenant_id == 7 and restore.snapshot_id == 3
    assert restore.confirm_token == "tok-abc"
    with pytest.raises(SystemExit):
        parser.parse_args(["tenant", "restore", "7", "3"])


# ------------------------------------------------------------------ API


@pytest.fixture
def settings(tmp_path):
    return Settings(
        database_url=f"sqlite:///{tmp_path}/compliance.db",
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


def _login(client: TestClient, username: str, password: str) -> None:
    resp = client.post("/admin/api/v1/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text


def _add_user(app, tenant_id: int | None, username: str, role: str, password: str = "Passw0rd!") -> None:
    with app.state.session_factory() as db:
        db.add(ConsoleUser(
            tenant_id=tenant_id, username=username, name=username, role=role,
            password_hash=hash_password(password), must_change_password=False, status="active",
        ))
        db.commit()


def _install_pack_for(db, adapter, tenant_id: int) -> None:
    from app.v1.pack.installer import PackEngine

    engine = PackEngine(db, adapter_factory=lambda platform: adapter)
    preview = asyncio.run(engine.preview(tenant_id, "BIZ", "1.0.0"))
    assert preview["compatible"], preview["blockers"]
    result = asyncio.run(engine.install(
        tenant_id, "BIZ", "1.0.0", {}, preview["confirm_token"],
        f"idem-install-BIZ-{tenant_id}", "setup"))
    activated = asyncio.run(engine.activate(tenant_id, result["operation_id"], "setup"))
    assert activated["status"] == "succeeded"


def _prepare_tenant(app, adapter, tmp_path, code: str, rows: list[dict] | None = None) -> int:
    with app.state.session_factory() as db:
        if db.query(PackRegistry).filter(PackRegistry.pack_id == "BIZ").first() is None:
            publish_pack(db, tmp_path, "BIZ", "biz")
        tenant = seed_tenant(db, "dingtalk", code)
        tid = tenant.id
        _install_pack_for(db, adapter, tid)
        if rows:
            asyncio.run(seed_rows(db, adapter, tenant, "BIZ", "biz_project", rows))
        return tid


def test_api_data_request_permissions_and_flow(app, client, adapter, tmp_path):
    tid_a = _prepare_tenant(app, adapter, tmp_path, "taa", rows=[{"test_no": "SUBJ-9", "title": "x"}])
    tid_b = _prepare_tenant(app, adapter, tmp_path, "tbb")
    _add_user(app, tid_a, "owner-a", "tenant_owner")
    _add_user(app, tid_a, "admin-a", "tenant_admin")
    _add_user(app, tid_b, "owner-b", "tenant_owner")
    base = "/admin/api/v1"

    # unauthenticated
    unauth = client.post(f"{base}/tenants/{tid_a}/data-requests",
                         json={"request_type": "delete", "subject_ref": "SUBJ-9"})
    assert unauth.status_code == 401

    _login(client, "admin", "AdminPass123")
    with TestClient(app) as owner_a, TestClient(app) as admin_a:
        _login(owner_a, "owner-a", "Passw0rd!")
        _login(admin_a, "admin-a", "Passw0rd!")

        created = owner_a.post(f"{base}/tenants/{tid_a}/data-requests", json={
            "request_type": "delete", "subject_ref": "SUBJ-9", "description": "erasure",
        })
        assert created.status_code == 200, created.text
        record = created.json()["data"]
        rid = record["record_id"]
        assert record["applicant"] == "owner-a"
        assert record["status"] == "pending"

        listed = owner_a.get(f"{base}/tenants/{tid_a}/data-requests")
        assert listed.status_code == 200, listed.text
        assert [r["record_id"] for r in listed.json()["data"]] == [rid]

        self_approve = owner_a.post(
            f"{base}/tenants/{tid_a}/data-requests/{rid}/approve", json={"approve": True})
        assert self_approve.status_code == 422
        assert self_approve.json()["code"] == "SELF_APPROVAL_FORBIDDEN"

        early = owner_a.post(f"{base}/tenants/{tid_a}/data-requests/{rid}/execute")
        assert early.status_code == 422

        # tenant isolation
        assert owner_a.get(f"{base}/tenants/{tid_b}/data-requests").status_code == 403
        assert owner_a.post(f"{base}/tenants/{tid_b}/data-requests",
                            json={"request_type": "access", "subject_ref": "X"}).status_code == 403

        # tenant_admin cannot approve / execute / backup
        assert admin_a.post(f"{base}/tenants/{tid_a}/data-requests/{rid}/approve",
                            json={}).status_code == 403
        assert admin_a.post(f"{base}/tenants/{tid_a}/data-requests/{rid}/execute").status_code == 403
        assert admin_a.post(f"{base}/tenants/{tid_a}/backup").status_code == 403

        # platform admin approves
        approved = client.post(
            f"{base}/tenants/{tid_a}/data-requests/{rid}/approve",
            json={"approve": True, "comment": "ok"})
        assert approved.status_code == 200, approved.text
        assert approved.json()["data"]["status"] == "approved"
        assert approved.json()["data"]["approver_id"] == "admin"

        executed = owner_a.post(f"{base}/tenants/{tid_a}/data-requests/{rid}/execute")
        assert executed.status_code == 200, executed.text
        data = executed.json()["data"]
        assert data["status"] == "completed"
        assert data["result"] == "deleted"
        assert json.loads(data["deletion_proof"])["total_deleted"] == 1

        # reject flow
        created2 = owner_a.post(f"{base}/tenants/{tid_a}/data-requests",
                                json={"request_type": "access", "subject_ref": "SUBJ-9"})
        rid2 = created2.json()["data"]["record_id"]
        rejected = client.post(f"{base}/tenants/{tid_a}/data-requests/{rid2}/reject",
                               json={"comment": "duplicate"})
        assert rejected.status_code == 200, rejected.text
        assert rejected.json()["data"]["status"] == "rejected"
        assert rejected.json()["data"]["result"] == "duplicate"

    with app.state.session_factory() as db:
        actions = {r.action for r in db.query(RuntimeAuditLog)
                   .filter(RuntimeAuditLog.tenant_id == tid_a).all()}
    assert {"data_request.create", "data_request.approve", "data_request.execute"} <= actions


def test_api_backup_verify_restore_permissions(app, client, adapter, tmp_path):
    tid_a = _prepare_tenant(app, adapter, tmp_path, "tba", rows=[{"test_no": "P-1", "title": "one"}])
    tid_b = _prepare_tenant(app, adapter, tmp_path, "tbb2")
    _add_user(app, tid_a, "owner-ba", "tenant_owner")
    _add_user(app, tid_a, "admin-ba", "tenant_admin")
    _add_user(app, tid_b, "owner-bb", "tenant_owner")
    base = "/admin/api/v1"

    assert client.get(f"{base}/snapshots/1/verify").status_code == 401
    assert client.post(f"{base}/tenants/{tid_a}/backup").status_code == 401

    with TestClient(app) as owner_a:
        _login(owner_a, "owner-ba", "Passw0rd!")
        backup = owner_a.post(f"{base}/tenants/{tid_a}/backup")
        assert backup.status_code == 200, backup.text
        data = backup.json()["data"]
        sid = data["snapshot_id"]
        assert data["row_counts"]["biz_project"] == 1
        assert Path(data["storage_path"]).is_file()

        verified = owner_a.get(f"{base}/snapshots/{sid}/verify")
        assert verified.status_code == 200, verified.text
        assert verified.json()["data"]["ok"] is True

        dry = owner_a.post(f"{base}/tenants/{tid_a}/backup/{sid}/restore-dry-run")
        assert dry.status_code == 200, dry.text
        assert dry.json()["data"]["ok"] is True

        wrong_path = owner_a.post(f"{base}/tenants/{tid_b}/backup/{sid}/restore-dry-run")
        assert wrong_path.status_code == 403

    with TestClient(app) as owner_b:
        _login(owner_b, "owner-bb", "Passw0rd!")
        assert owner_b.get(f"{base}/snapshots/{sid}/verify").status_code == 403
        assert owner_b.post(f"{base}/tenants/{tid_a}/backup").status_code == 403
        assert owner_b.post(
            f"{base}/tenants/{tid_b}/backup/{sid}/restore-dry-run").status_code == 403

    with TestClient(app) as admin_a:
        _login(admin_a, "admin-ba", "Passw0rd!")
        assert admin_a.post(f"{base}/tenants/{tid_a}/backup").status_code == 403

    _login(client, "admin", "AdminPass123")
    admin_backup = client.post(f"{base}/tenants/{tid_b}/backup")
    assert admin_backup.status_code == 200, admin_backup.text
    sid_b = admin_backup.json()["data"]["snapshot_id"]
    admin_verify = client.get(f"{base}/snapshots/{sid_b}/verify")
    assert admin_verify.status_code == 200, admin_verify.text
    assert admin_verify.json()["data"]["ok"] is True

    with app.state.session_factory() as db:
        actions = {r.action for r in db.query(RuntimeAuditLog)
                   .filter(RuntimeAuditLog.tenant_id.in_([tid_a, tid_b])).all()}
    assert "tenant.backup.export" in actions
