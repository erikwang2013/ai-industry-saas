"""P4 lifecycle API + console tests: overrides, upgrade, switch, archives cleanup, drift."""
from __future__ import annotations

import asyncio
import re
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from app.adapters.base import AdapterContext
from app.adapters.registry import get_adapter, reset_adapters
from app.config import Settings
from app.db import utcnow
from app.main import create_app
from app.models import (
    ConsoleUser, PackArchive, PackInstalledAsset, RuntimeAuditLog,
)
from app.security import hash_password
from test_manifest import default_docs, write_pack


@pytest.fixture
def settings(tmp_path):
    return Settings(
        database_url=f"sqlite:///{tmp_path}/lifecycle.db",
        adapter_mode="memory",
        secret_key="test-secret",
        bootstrap_admin_username="admin",
        bootstrap_admin_password="AdminPass123",
        app_env="test",
    )


@pytest.fixture
def app(settings):
    reset_adapters()
    return create_app(settings)


@pytest.fixture
def client(app):
    with TestClient(app) as c:
        yield c


def _login(client: TestClient, username: str = "admin", password: str = "AdminPass123") -> None:
    resp = client.post("/admin/api/v1/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text


def _create_tenant(client: TestClient, code: str, owner: bool = False) -> dict:
    payload = {
        "tenant_code": code, "name": f"租户 {code}", "platform": "dingtalk",
        "platform_tenant_key": f"corp-{code}",
    }
    if owner:
        payload.update(
            owner_username=f"owner-{code}", owner_password="OwnerPass123", owner_name="Owner",
        )
    resp = client.post("/admin/api/v1/tenants", json=payload)
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]


def _publish(client: TestClient, pack_dir) -> dict:
    resp = client.post("/admin/api/v1/packs/publish", json={"pack_dir": str(pack_dir)})
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]


def _op_id(data: dict) -> int:
    op_id = data.get("operation_id") or data.get("id")
    assert op_id is not None, data
    return int(op_id)


def _install(client: TestClient, tenant_id: int, pack_id: str, version: str) -> int:
    preview = client.post(f"/admin/api/v1/tenants/{tenant_id}/pack-preview", json={
        "pack_id": pack_id, "version": version,
    })
    assert preview.status_code == 200, preview.text
    data = preview.json()["data"]
    assert data["compatible"] is True, data.get("blockers")
    install = client.post(
        f"/admin/api/v1/tenants/{tenant_id}/pack-install",
        json={"pack_id": pack_id, "version": version, "confirm_token": data["confirm_token"]},
        headers={"Idempotency-Key": f"install-{tenant_id}-{pack_id}-{version}"},
    )
    assert install.status_code == 200, install.text
    op_id = _op_id(install.json()["data"])
    activate = client.post(f"/admin/api/v1/tenants/{tenant_id}/activate", json={"operation_id": op_id})
    assert activate.status_code == 200, activate.text
    return op_id


def _add_admin(app, username: str, password: str) -> None:
    with app.state.session_factory() as db:
        db.add(ConsoleUser(
            username=username, name=username, role="platform_admin",
            password_hash=hash_password(password), must_change_password=False, status="active",
        ))
        db.commit()


def _add_tenant_user(app, tenant_id: int, username: str, role: str, password: str) -> None:
    with app.state.session_factory() as db:
        db.add(ConsoleUser(
            tenant_id=tenant_id, username=username, name=username, role=role,
            password_hash=hash_password(password), must_change_password=False, status="active",
        ))
        db.commit()


def test_override_api_flow(app, client, tmp_path):
    _login(client)
    _publish(client, write_pack(tmp_path / "v1"))
    tenant = _create_tenant(client, "ovr", owner=True)
    tid = tenant["id"]
    _install(client, tid, "TEST", "1.0.0")

    with TestClient(app) as owner:
        _login(owner, "owner-ovr", "OwnerPass123")
        submitted = owner.post(f"/admin/api/v1/tenants/{tid}/pack-overrides", json={
            "pack_id": "TEST",
            "override_type": "add_field",
            "target_ref": "test_project",
            "override_json": {"field": {"key": "extra_note", "label": "补充备注", "type": "string"}},
        })
        assert submitted.status_code == 200, submitted.text
        override = submitted.json()["data"]
        assert override["status"] == "requested"
        listed = owner.get(f"/admin/api/v1/tenants/{tid}/pack-overrides")
        assert len(listed.json()["data"]) == 1
        forbidden_self = owner.post(
            f"/admin/api/v1/pack-overrides/{override['id']}/approve", json={"approve": True},
        )
        assert forbidden_self.status_code == 422
        assert forbidden_self.json()["code"] == "SELF_APPROVAL_FORBIDDEN"

    approved = client.post(
        f"/admin/api/v1/pack-overrides/{override['id']}/approve", json={"approve": True},
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()["data"]["status"] == "effective"
    with app.state.session_factory() as db:
        override_assets = (
            db.query(PackInstalledAsset)
            .filter(PackInstalledAsset.tenant_id == tid, PackInstalledAsset.asset_type == "field")
            .filter(PackInstalledAsset.asset_key.like("override:%"))
            .all()
        )
        assert len(override_assets) == 1

    rolled = client.post(f"/admin/api/v1/pack-overrides/{override['id']}/rollback")
    assert rolled.status_code == 200, rolled.text
    assert rolled.json()["data"]["status"] == "rolled_back"

    bad = client.post(f"/admin/api/v1/tenants/{tid}/pack-overrides", json={
        "pack_id": "TEST", "override_type": "delete_field",
        "target_ref": "test_project.title", "override_json": {},
    })
    assert bad.status_code == 422
    assert bad.json()["code"] == "PACK_OVERRIDE_FORBIDDEN"

    compat = client.get(f"/admin/api/v1/tenants/{tid}/pack-overrides/upgrade-compat", params={
        "pack_id": "TEST", "to_version": "1.0.0",
    })
    assert compat.status_code == 200, compat.text
    assert isinstance(compat.json()["data"], list)


def test_upgrade_api_flow(app, client, tmp_path):
    _login(client)
    _publish(client, write_pack(tmp_path / "v1"))
    docs = default_docs()
    docs["entities"]["entities"][0]["fields"].append(
        {"key": "extra_note", "label": "扩展备注", "type": "string"})
    docs["forms"]["forms"].append({
        "key": "F3", "name": "补充表单", "entity": "test_project",
        "roles": ["R1"], "fields": ["test_no", "extra_note"],
    })
    _publish(client, write_pack(
        tmp_path / "v11", version="1.1.0",
        docs_overrides={"entities": docs["entities"], "forms": docs["forms"]},
    ))
    tenant = _create_tenant(client, "upg")
    tid = tenant["id"]
    _install(client, tid, "TEST", "1.0.0")

    preview = client.post(
        f"/admin/api/v1/tenants/{tid}/pack-upgrade/preview", json={"to_version": "1.1.0"},
    )
    assert preview.status_code == 200, preview.text
    data = preview.json()["data"]
    assert data["compatible"] is True, data.get("blockers")
    op_id = _op_id(data)
    token = data["confirm_token"]

    execute = client.post(f"/admin/api/v1/tenants/{tid}/pack-upgrade/execute", json={
        "operation_id": op_id, "confirm_token": token, "idempotency_key": "upg-1",
    })
    assert execute.status_code == 200, execute.text
    assert execute.json()["data"]["status"] == "succeeded"
    detail = client.get(f"/admin/api/v1/tenants/{tid}").json()["data"]
    assert detail["current_pack_version"] == "1.1.0"

    rollback = client.post(f"/admin/api/v1/tenants/{tid}/pack-upgrade/{op_id}/rollback")
    assert rollback.status_code == 200, rollback.text
    assert rollback.json()["data"]["status"] == "rolled_back"
    detail = client.get(f"/admin/api/v1/tenants/{tid}").json()["data"]
    assert detail["current_pack_version"] == "1.0.0"


def test_switch_api_flow_and_archive_cleanup(app, client, tmp_path):
    _login(client)
    _publish(client, write_pack(tmp_path / "old", pack_id="OLD"))
    _publish(client, write_pack(tmp_path / "new", pack_id="NEW"))
    tenant = _create_tenant(client, "sw", owner=True)
    tid = tenant["id"]
    _install(client, tid, "OLD", "1.0.0")

    requested = client.post(f"/admin/api/v1/tenants/{tid}/pack-switch/requests", json={
        "to_pack_id": "NEW", "to_version": "1.0.0", "reason": "业务调整",
    })
    # only tenant_owner may initiate a switch
    assert requested.status_code == 403
    with TestClient(app) as owner:
        _login(owner, "owner-sw", "OwnerPass123")
        requested = owner.post(f"/admin/api/v1/tenants/{tid}/pack-switch/requests", json={
            "to_pack_id": "NEW", "to_version": "1.0.0", "reason": "业务调整",
        })
        assert requested.status_code == 200, requested.text
        op_id = _op_id(requested.json()["data"])
        impact = owner.get(f"/admin/api/v1/pack-switch/{op_id}/impact")
        assert impact.status_code == 200, impact.text
        intent = impact.json()["data"]["impact"]
        assert "table_row_counts" in intent and "total_rows" in intent
        self_approve = owner.post(f"/admin/api/v1/pack-switch/{op_id}/approve", json={"approve": True})
        assert self_approve.status_code == 422
        assert self_approve.json()["code"] == "SELF_APPROVAL_FORBIDDEN"

    _add_tenant_user(app, tid, "owner2-sw", "tenant_owner", "Owner2Pass123")
    with TestClient(app) as owner2:
        _login(owner2, "owner2-sw", "Owner2Pass123")
        first = owner2.post(f"/admin/api/v1/pack-switch/{op_id}/approve", json={"approve": True})
        assert first.status_code == 200, first.text
        assert first.json()["data"]["status"] == "pending"

    # freeze before the second approval is rejected
    early = client.post(f"/admin/api/v1/pack-switch/{op_id}/freeze")
    assert early.status_code == 403
    assert early.json()["code"] == "PACK_SWITCH_APPROVAL_REQUIRED"

    second = client.post(f"/admin/api/v1/pack-switch/{op_id}/approve", json={"approve": True})
    assert second.status_code == 200, second.text
    assert second.json()["data"]["status"] == "approved"

    for step in ("freeze", "snapshot", "archive"):
        resp = client.post(f"/admin/api/v1/pack-switch/{op_id}/{step}")
        assert resp.status_code == 200, f"{step}: {resp.text}"
    # after archive the console page must still expose the remaining switch steps
    with TestClient(app) as browser:
        browser.post(
            "/console/login", data={"username": "admin", "password": "AdminPass123"},
            follow_redirects=False,
        )
        page = browser.get(f"/console/tenants/{tid}")
        assert page.status_code == 200
        assert "受控行业切换" in page.text
        assert "安装目标行业包" in page.text
    resp = client.post(f"/admin/api/v1/pack-switch/{op_id}/install")
    assert resp.status_code == 200, f"install: {resp.text}"
    assert client.post(f"/admin/api/v1/pack-switch/{op_id}/mapping-preview").status_code == 200
    assert client.post(f"/admin/api/v1/pack-switch/{op_id}/migrate", json={"data": None}).status_code == 200
    activated = client.post(f"/admin/api/v1/pack-switch/{op_id}/activate")
    assert activated.status_code == 200, activated.text
    assert activated.json()["data"]["status"] == "succeeded"

    detail = client.get(f"/admin/api/v1/tenants/{tid}").json()["data"]
    assert detail["status"] == "active"
    assert detail["current_pack_id"] == "NEW"
    assert detail["current_pack_version"] == "1.0.0"

    archives = client.get("/admin/api/v1/archives").json()["data"]
    assert len(archives) == 1
    archive = archives[0]
    assert archive["pack_id"] == "OLD" and archive["pack_version"] == "1.0.0"
    assert archive["status"] == "archived"
    aid = archive["id"]

    _add_admin(app, "admin2", "Admin2Pass123")
    assert client.post(f"/admin/api/v1/archives/{aid}/cleanup-request").status_code == 200
    with TestClient(app) as admin2:
        _login(admin2, "admin2", "Admin2Pass123")
        approved = admin2.post(f"/admin/api/v1/archives/{aid}/cleanup-approve", json={"approve": True})
        assert approved.status_code == 200, approved.text
        assert approved.json()["data"]["status"] == "cleanup_requested"
    _add_admin(app, "admin3", "Admin3Pass123")
    with TestClient(app) as admin3:
        _login(admin3, "admin3", "Admin3Pass123")
        approved = admin3.post(f"/admin/api/v1/archives/{aid}/cleanup-approve", json={"approve": True})
        assert approved.status_code == 200, approved.text
        assert approved.json()["data"]["status"] == "cleanup_approved"
        too_early = admin3.post(f"/admin/api/v1/archives/{aid}/cleanup")
        assert too_early.status_code == 403
        assert too_early.json()["code"] == "PACK_CLEANUP_NOT_APPROVED"

    with app.state.session_factory() as db:
        row = db.get(PackArchive, aid)
        row.retention_until = utcnow() - timedelta(days=1)
        db.commit()
    cleaned = client.post(f"/admin/api/v1/archives/{aid}/cleanup")
    assert cleaned.status_code == 200, cleaned.text
    assert cleaned.json()["data"]["status"] == "cleaned"
    assert cleaned.json()["data"]["proof_json"]

    # SW3 reject path on a fresh request
    with TestClient(app) as owner:
        _login(owner, "owner-sw", "OwnerPass123")
        again = owner.post(f"/admin/api/v1/tenants/{tid}/pack-switch/requests", json={
            "to_pack_id": "OLD", "to_version": "1.0.0", "reason": "回切评估",
        })
        assert again.status_code == 200, again.text
        reject_op = _op_id(again.json()["data"])
        assert owner.get(f"/admin/api/v1/pack-switch/{reject_op}/impact").status_code == 200
    rejected = client.post(f"/admin/api/v1/pack-switch/{reject_op}/reject", json={"comment": "暂不切换"})
    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["data"]["status"] == "rejected"


def test_drift_and_reconcile_api(app, client, tmp_path):
    _login(client)
    _publish(client, write_pack(tmp_path / "pack"))
    tenant = _create_tenant(client, "drift")
    tid = tenant["id"]
    _install(client, tid, "TEST", "1.0.0")

    clean = client.get(f"/admin/api/v1/tenants/{tid}/drift")
    assert clean.status_code == 200, clean.text
    assert clean.json()["data"]["ok"] is True

    with app.state.session_factory() as db:
        asset = db.query(PackInstalledAsset).filter_by(
            tenant_id=tid, asset_type="view", status="active").first()
        ref = dict(asset.platform_ref)
    adapter = get_adapter("dingtalk")
    asyncio.run(adapter.delete_asset(AdapterContext(tenant_id=tid, platform="dingtalk"), "view", ref))

    drifted = client.get(f"/admin/api/v1/tenants/{tid}/drift")
    assert drifted.status_code == 200, drifted.text
    data = drifted.json()["data"]
    assert data["ok"] is False
    assert any(i["code"] == "ASSET_MISSING_ON_PLATFORM" for i in data["issues"])
    assert all("repair" in issue for issue in data["issues"])

    persisted = client.post(f"/admin/api/v1/tenants/{tid}/drift/inspect")
    assert persisted.status_code == 200, persisted.text
    with app.state.session_factory() as db:
        assert db.query(RuntimeAuditLog).filter_by(action="pack.drift.detected").count() >= 1

    reconciled = client.post(f"/admin/api/v1/tenants/{tid}/reconcile")
    assert reconciled.status_code == 200, reconciled.text
    assert "issues" in reconciled.json()["data"]


def test_console_tenant_wizard_flow(app, client, tmp_path):
    _login(client)
    _publish(client, write_pack(tmp_path / "pack"))
    tenant = _create_tenant(client, "wiz")
    tid = tenant["id"]

    with TestClient(app) as browser:
        login = browser.post(
            "/console/login", data={"username": "admin", "password": "AdminPass123"},
            follow_redirects=False,
        )
        assert login.status_code == 303
        page = browser.get(f"/console/tenants/{tid}")
        assert page.status_code == 200
        assert "选行业安装向导" in page.text

        preview = browser.post(
            f"/console/tenants/{tid}/preview",
            data={"pack_id": "TEST", "version": "1.0.0"}, follow_redirects=False,
        )
        assert preview.status_code == 303
        page = browser.get(f"/console/tenants/{tid}")
        assert "兼容" in page.text
        op_id = re.search(r'name="operation_id" value="(\d+)"', page.text).group(1)
        token = re.search(r'name="confirm_token" value="([^"]+)"', page.text).group(1)

        installed = browser.post(
            f"/console/tenants/{tid}/install",
            data={"operation_id": op_id, "confirm_token": token}, follow_redirects=False,
        )
        assert installed.status_code == 303
        page = browser.get(f"/console/tenants/{tid}")
        assert "安装进度" in page.text
        activate_op = re.search(r'name="operation_id" value="(\d+)"', page.text).group(1)
        activated = browser.post(
            f"/console/tenants/{tid}/activate",
            data={"operation_id": activate_op}, follow_redirects=False,
        )
        assert activated.status_code == 303
        page = browser.get(f"/console/tenants/{tid}")
        assert "TEST@1.0.0" in page.text
        assert "同包升级" in page.text
        assert "受控行业切换" in page.text
        assert "健康检查 / 漂移巡检" in page.text
