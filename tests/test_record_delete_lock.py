"""Record delete policy (soft/hard + double confirmation) and record locking (approvals)."""
from __future__ import annotations

import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from app.adapters.base import AdapterContext, TableRef
from app.adapters.registry import get_adapter, reset_adapters
from app.config import Settings
from app.errors import ErrorCode
from app.main import create_app
from app.models import ConsoleUser, RecordLock
from app.security import hash_password
from app.v1.api import forms as forms_router_module
from test_hosted_forms import (
    _auth, _create_project, _login, _onboard, _pack_docs, _publish_test_pack, _token,
)
from test_manifest import write_pack


@pytest.fixture
def settings(tmp_path):
    return Settings(
        database_url=f"sqlite:///{tmp_path}/record_ops.db",
        adapter_mode="memory",
        secret_key="record-ops-secret",
        bootstrap_admin_username="admin",
        bootstrap_admin_password="AdminPass123",
        app_env="test",
    )


@pytest.fixture
def app(settings, tmp_path):
    reset_adapters()
    application = create_app(settings)
    application.include_router(forms_router_module.router)
    application.state.upload_root = tmp_path / "uploads"
    return application


@pytest.fixture
def client(app):
    with TestClient(app) as c:
        yield c


def _setup(client: TestClient, tmp_path) -> dict:
    _login(client)
    _publish_test_pack(client, tmp_path)
    return _onboard(client, "acme")


def _seed_approval_route(tenant: dict, approver: str = "u003") -> None:
    adapter = get_adapter(tenant["platform"])
    ctx = AdapterContext(tenant_id=tenant["id"], platform=tenant["platform"])

    async def run():
        assets = await adapter.inspect_assets(ctx)
        ref = None
        for table_id, info in assets["tables"].items():
            if info.get("key") == "base_sys_config" or info.get("name") == "base_sys_config":
                ref = TableRef(table_id=str(table_id), name=info.get("name") or "base_sys_config",
                               key="base_sys_config")
                break
        assert ref is not None
        await adapter.create_record(ctx, ref, {
            "config_key": "approval.route.default",
            "value_json": json.dumps({"approver": approver}),
            "version": 1,
            "description": "test route",
        })

    asyncio.run(run())


def _delete_url(record_id: str) -> str:
    return f"/api/v1/forms/F1/records/{record_id}/delete"


def test_record_delete_requires_double_confirm_and_soft_deletes_by_default(client, settings, tmp_path):
    tenant = _setup(client, tmp_path)
    r1 = _token(settings, tenant, ["R1"], user_id="u1")
    created = _create_project(client, r1, {"test_no": "TP-DEL1", "title": "待删", "owner": "u1"})
    rid = created["record"]["record_id"]

    no_confirm = client.post(_delete_url(rid), headers=_auth(r1), json={"tenant_code": "acme"})
    assert no_confirm.status_code == 409
    assert no_confirm.json()["code"] == ErrorCode.CONFIRM_REQUIRED

    soft = client.post(_delete_url(rid), headers=_auth(r1),
                       json={"tenant_code": "acme", "confirm": True, "reason": "取消订单"})
    assert soft.status_code == 200, soft.text
    assert soft.json()["data"]["record"]["record_status"] == "cancelled"
    # soft-deleted record still exists (readable via schema for an all-scope role)
    schema = client.get("/api/v1/forms/F1/schema", headers=_auth(r1), params={"record_id": rid})
    assert schema.status_code == 200
    assert schema.json()["data"]["record"]["record_status"] == "cancelled"

    # non-super roles cannot hard delete
    denied = client.post(_delete_url(rid), headers=_auth(r1),
                         json={"tenant_code": "acme", "confirm": True, "mode": "hard",
                               "confirm_text": rid})
    assert denied.status_code == 403
    assert denied.json()["code"] == ErrorCode.FORBIDDEN
    # bad mode is rejected
    bad_mode = client.post(_delete_url(rid), headers=_auth(r1),
                           json={"tenant_code": "acme", "confirm": True, "mode": "purge"})
    assert bad_mode.status_code == 422


def test_record_hard_delete_requires_super_role_and_typed_confirmation(client, settings, tmp_path):
    tenant = _setup(client, tmp_path)
    r1 = _token(settings, tenant, ["R1"], user_id="u1")
    super_token = _token(settings, tenant, ["R1", "platform_admin"], user_id="root")
    created = _create_project(client, r1, {"test_no": "TP-HARD1", "title": "硬删", "owner": "u1"})
    rid = created["record"]["record_id"]

    missing_text = client.post(_delete_url(rid), headers=_auth(super_token),
                               json={"tenant_code": "acme", "confirm": True, "mode": "hard"})
    assert missing_text.status_code == 409
    assert missing_text.json()["code"] == ErrorCode.CONFIRM_REQUIRED
    wrong_text = client.post(_delete_url(rid), headers=_auth(super_token),
                             json={"tenant_code": "acme", "confirm": True, "mode": "hard",
                                   "confirm_text": "other"})
    assert wrong_text.status_code == 409
    ok = client.post(_delete_url(rid), headers=_auth(super_token),
                     json={"tenant_code": "acme", "confirm": True, "mode": "hard",
                           "confirm_text": rid})
    assert ok.status_code == 200, ok.text
    assert ok.json()["data"] == {"record_id": rid, "deleted": True, "mode": "hard"}
    gone = client.get("/api/v1/forms/F1/schema", headers=_auth(r1), params={"record_id": rid})
    assert gone.status_code == 404


def test_approval_submit_locks_record_until_terminal_action(client, app, settings, tmp_path):
    tenant = _setup(client, tmp_path)
    _seed_approval_route(tenant, approver="u003")
    r1 = _token(settings, tenant, ["R1"], user_id="u1")
    approver = _token(settings, tenant, ["R1"], user_id="u003")
    created = _create_project(client, r1, {"test_no": "TP-LOCK1", "title": "锁单", "owner": "u1"})
    rid = created["record"]["record_id"]

    submitted = client.post(f"/api/v1/approvals/test_project/{rid}/submit", headers=_auth(r1),
                            json={"tenant_code": "acme", "title": "订单变更审批"})
    assert submitted.status_code == 200, submitted.text
    data = submitted.json()["data"]
    assert data["status"] == "pending" and data["approver_id"] == "u003"
    with app.state.session_factory() as db:
        lock = db.query(RecordLock).filter_by(
            tenant_id=tenant["id"], entity_key="test_project", record_id=rid,
        ).one()
        assert lock.lock_type == "approval" and lock.locked_by == "u1"

    duplicate = client.post(f"/api/v1/approvals/test_project/{rid}/submit", headers=_auth(r1),
                            json={"tenant_code": "acme"})
    assert duplicate.status_code == 423
    assert duplicate.json()["code"] == ErrorCode.RECORD_LOCKED

    blocked_edit = client.post("/api/v1/forms/F1/submit", headers=_auth(r1),
                               json={"tenant_code": "acme", "record_id": rid,
                                     "data": {"title": "改标题"}})
    assert blocked_edit.status_code == 423
    assert blocked_edit.json()["code"] == ErrorCode.RECORD_LOCKED
    blocked_delete = client.post(_delete_url(rid), headers=_auth(r1),
                                 json={"tenant_code": "acme", "confirm": True})
    assert blocked_delete.status_code == 423
    blocked_action = client.post("/api/v1/forms/F1/actions/start", headers=_auth(r1),
                                 json={"tenant_code": "acme", "record_id": rid})
    assert blocked_action.status_code == 423

    approved = client.post(f"/api/v1/approvals/test_project/{rid}/approve", headers=_auth(approver),
                           json={"tenant_code": "acme", "comment": "同意"})
    assert approved.status_code == 200, approved.text
    with app.state.session_factory() as db:
        assert db.query(RecordLock).filter_by(
            tenant_id=tenant["id"], entity_key="test_project", record_id=rid,
        ).count() == 0
    unlocked = client.post("/api/v1/forms/F1/submit", headers=_auth(r1),
                           json={"tenant_code": "acme", "record_id": rid,
                                 "data": {"title": "已解锁"}})
    assert unlocked.status_code == 200, unlocked.text


def test_approval_withdraw_releases_record_lock(client, settings, tmp_path):
    tenant = _setup(client, tmp_path)
    _seed_approval_route(tenant, approver="u003")
    r1 = _token(settings, tenant, ["R1"], user_id="u1")
    created = _create_project(client, r1, {"test_no": "TP-LOCK2", "title": "撤回解锁", "owner": "u1"})
    rid = created["record"]["record_id"]
    assert client.post(f"/api/v1/approvals/test_project/{rid}/submit", headers=_auth(r1),
                       json={"tenant_code": "acme"}).status_code == 200
    withdrawn = client.post(f"/api/v1/approvals/test_project/{rid}/withdraw", headers=_auth(r1),
                            json={"tenant_code": "acme", "comment": "不做了"})
    assert withdrawn.status_code == 200, withdrawn.text
    unlocked = client.post("/api/v1/forms/F1/submit", headers=_auth(r1),
                           json={"tenant_code": "acme", "record_id": rid,
                                 "data": {"title": "撤回后可改"}})
    assert unlocked.status_code == 200, unlocked.text


def test_admin_record_delete_enforces_soft_hard_and_double_confirm(client, app, settings, tmp_path):
    tenant = _setup(client, tmp_path)
    r1 = _token(settings, tenant, ["R1"], user_id="u1")
    created = _create_project(client, r1, {"test_no": "TP-ADM1", "title": "管理员删除", "owner": "u1"})
    rid = created["record"]["record_id"]
    created2 = _create_project(client, r1, {"test_no": "TP-ADM2", "title": "硬删除", "owner": "u1"})
    rid2 = created2["record"]["record_id"]

    # Non-super tenant admin may only soft-delete.
    with app.state.session_factory() as db:
        db.add(ConsoleUser(
            tenant_id=tenant["id"], username="tadmin", name="TA", role="tenant_admin",
            password_hash=hash_password("UserPass123"), must_change_password=False,
            status="active",
        ))
        db.commit()
    tlogin = client.post("/admin/api/v1/auth/login",
                         json={"username": "tadmin", "password": "UserPass123"})
    assert tlogin.status_code == 200, tlogin.text
    base2 = f"/admin/api/v1/tenants/{tenant['id']}/records/test_project/{rid2}"
    denied = client.delete(base2, params={"confirm": "true", "mode": "hard",
                                          "confirm_text": rid2})
    assert denied.status_code == 403
    assert denied.json()["code"] == ErrorCode.FORBIDDEN

    # Base/system tables are never deletable through the admin record route.
    base_denied = client.delete(
        f"/admin/api/v1/tenants/{tenant['id']}/records/base_sys_config/any-id",
        params={"confirm": "true", "mode": "soft"},
    )
    assert base_denied.status_code == 403

    # Platform admin: soft delete needs confirm; hard delete needs typed confirm_text.
    alogin = client.post("/admin/api/v1/auth/login",
                         json={"username": "admin", "password": "AdminPass123"})
    assert alogin.status_code == 200, alogin.text
    base = f"/admin/api/v1/tenants/{tenant['id']}/records/test_project/{rid}"
    no_confirm = client.delete(base)
    assert no_confirm.status_code == 409
    assert no_confirm.json()["code"] == ErrorCode.CONFIRM_REQUIRED
    bad_mode = client.delete(base, params={"confirm": "true", "mode": "purge"})
    assert bad_mode.status_code == 422
    soft = client.delete(base, params={"confirm": "true", "reason": "admin 软删"})
    assert soft.status_code == 200, soft.text
    assert soft.json()["data"]["record"]["record_status"] == "cancelled"

    missing_text = client.delete(base2, params={"confirm": "true", "mode": "hard"})
    assert missing_text.status_code == 409
    hard = client.delete(base2, params={"confirm": "true", "mode": "hard",
                                        "confirm_text": rid2})
    assert hard.status_code == 200, hard.text
    assert hard.json()["data"] == {"record_id": rid2, "deleted": True, "mode": "hard"}
    gone = client.get("/api/v1/forms/F1/schema", headers=_auth(r1), params={"record_id": rid2})
    assert gone.status_code == 404


def test_approval_submit_requires_entity_roles_and_existing_record(client, settings, tmp_path):
    tenant = _setup(client, tmp_path)
    _seed_approval_route(tenant, approver="u003")
    r1 = _token(settings, tenant, ["R1"], user_id="u1")
    no_role = _token(settings, tenant, ["NO_ROLE"], user_id="u9")
    created = _create_project(client, r1, {"test_no": "TP-AUTH1", "title": "鉴权", "owner": "u1"})
    rid = created["record"]["record_id"]
    denied = client.post(f"/api/v1/approvals/test_project/{rid}/submit", headers=_auth(no_role),
                         json={"tenant_code": "acme"})
    assert denied.status_code == 403
    missing = client.post("/api/v1/approvals/test_project/NO-SUCH-ID/submit",
                          headers=_auth(r1), json={"tenant_code": "acme"})
    assert missing.status_code == 404


def test_admin_can_release_orphaned_record_lock_with_confirm(client, app, settings, tmp_path):
    tenant = _setup(client, tmp_path)
    _seed_approval_route(tenant, approver="u003")
    r1 = _token(settings, tenant, ["R1"], user_id="u1")
    created = _create_project(client, r1, {"test_no": "TP-UNLOCK", "title": "解锁", "owner": "u1"})
    rid = created["record"]["record_id"]
    assert client.post(f"/api/v1/approvals/test_project/{rid}/submit", headers=_auth(r1),
                       json={"tenant_code": "acme"}).status_code == 200
    login = client.post("/admin/api/v1/auth/login",
                        json={"username": "admin", "password": "AdminPass123"})
    assert login.status_code == 200
    url = f"/admin/api/v1/tenants/{tenant['id']}/record-locks/test_project/{rid}"
    assert client.delete(url).status_code == 409
    released = client.delete(url, params={"confirm": "true", "reason": "orphan cleanup"})
    assert released.status_code == 200, released.text
    assert released.json()["data"]["released"] is True
    unlocked = client.post("/api/v1/forms/F1/submit", headers=_auth(r1),
                           json={"tenant_code": "acme", "record_id": rid,
                                 "data": {"title": "解锁后可改"}})
    assert unlocked.status_code == 200, unlocked.text
