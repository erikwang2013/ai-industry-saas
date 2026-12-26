"""Console page tests: /console/channels and /console/automations."""
from __future__ import annotations

import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from app.adapters.base import AdapterContext, TableRef
from app.adapters.registry import get_adapter, reset_adapters
from app.config import Settings
from app.main import create_app
from app.models import (
    ConsoleUser, PackInstalledAsset, RuntimeAuditLog, TenantPackOverride,
)
from app.security import hash_password
from app.v1.flow.notifications import NotificationService
from test_manifest import write_pack


@pytest.fixture
def settings(tmp_path):
    return Settings(
        database_url=f"sqlite:///{tmp_path}/console_ops_pages.db",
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


def _api_login(client: TestClient, username: str = "admin", password: str = "AdminPass123") -> None:
    resp = client.post(
        "/admin/api/v1/auth/login", json={"username": username, "password": password},
    )
    assert resp.status_code == 200, resp.text


def _console_login(client: TestClient, username: str = "admin",
                   password: str = "AdminPass123") -> None:
    resp = client.post(
        "/console/login", data={"username": username, "password": password},
        follow_redirects=False,
    )
    assert resp.status_code == 303, resp.text


def _create_tenant(client: TestClient, code: str, owner: bool = True) -> dict:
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


def _add_user(app, username: str, role: str, tenant_id: int | None = None,
              password: str = "UserPass123") -> None:
    with app.state.session_factory() as db:
        db.add(ConsoleUser(
            tenant_id=tenant_id, username=username, name=username, role=role,
            password_hash=hash_password(password), must_change_password=False, status="active",
        ))
        db.commit()


def _publish(client: TestClient, pack_dir) -> dict:
    resp = client.post("/admin/api/v1/packs/publish", json={"pack_dir": str(pack_dir)})
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]


def _install(client: TestClient, tenant_id: int, pack_id: str = "TEST",
             version: str = "1.0.0") -> None:
    preview = client.post(
        f"/admin/api/v1/tenants/{tenant_id}/pack-preview",
        json={"pack_id": pack_id, "version": version},
    )
    assert preview.status_code == 200, preview.text
    data = preview.json()["data"]
    assert data["compatible"] is True, data.get("blockers")
    install = client.post(
        f"/admin/api/v1/tenants/{tenant_id}/pack-install",
        json={"pack_id": pack_id, "version": version, "confirm_token": data["confirm_token"]},
        headers={"Idempotency-Key": f"install-{tenant_id}-{pack_id}-{version}"},
    )
    assert install.status_code == 200, install.text
    body = install.json()["data"]
    op_id = body.get("operation_id") or body.get("id")
    activate = client.post(
        f"/admin/api/v1/tenants/{tenant_id}/activate",
        json={"operation_id": int(op_id)},
    )
    assert activate.status_code == 200, activate.text


def _seed_outbox(app, tenant_id: int, records: list[dict]) -> list[str]:
    with app.state.session_factory() as db:
        asset = db.query(PackInstalledAsset).filter_by(
            tenant_id=tenant_id, asset_type="table",
            asset_key="base_notification_outbox", status="active",
        ).one()
        ref = dict(asset.platform_ref)
    adapter = get_adapter("dingtalk")
    ctx = AdapterContext(tenant_id=tenant_id, platform="dingtalk")
    table_ref = TableRef(table_id=ref["table_id"], name=ref["name"], key=ref["key"])

    async def seed():
        ids = []
        for fields in records:
            rec = await adapter.create_record(ctx, table_ref, fields)
            ids.append(str(rec.id))
        return ids

    return asyncio.run(seed())


def _failed_record(dedupe_key: str, channel: str = "card") -> dict:
    return {
        "rule_id": "R1", "dedupe_key": dedupe_key, "recipient_type": "user",
        "recipient_id": "u001", "channel": channel, "fallback_channel": None,
        "template_code": "notification",
        "payload_json": json.dumps({"title": "页面通知", "body": "内容"}),
        "status": "failed", "retry_count": 5, "next_retry_at": None,
        "error": "page send failed", "scheduled_at": "2026-03-10T10:00:00+00:00",
        "sent_at": None, "delivered_at": None, "read_at": None,
        "receipt_json": None, "alert_flag": True,
    }


def _setup_tenants(app, client, tmp_path):
    _api_login(client)
    _publish(client, write_pack(tmp_path / "pack"))
    tid_a = _create_tenant(client, "page-a")["id"]
    tid_b = _create_tenant(client, "page-b")["id"]
    _install(client, tid_a)
    _install(client, tid_b)
    _add_user(app, "admin-page-a", "tenant_admin", tenant_id=tid_a)
    _add_user(app, "member-page-a", "member", tenant_id=tid_a)
    with app.state.session_factory() as db:
        row = db.query(ConsoleUser).filter_by(username="owner-page-a").one()
        row.must_change_password = False
        db.commit()
    return tid_a, tid_b


def test_channels_page_platform_admin_view_replay_and_csrf(app, client, tmp_path, monkeypatch):
    tid_a, tid_b = _setup_tenants(app, client, tmp_path)
    ids = _seed_outbox(app, tid_a, [
        _failed_record("page-card-1"),
        _failed_record("page-email-1", channel="email"),
    ])
    calls: list[str] = []
    original_send = NotificationService._send

    async def counted_send(self, fields, now_dt):
        calls.append(str(fields.get("dedupe_key")))
        return await original_send(self, fields, now_dt)

    monkeypatch.setattr(NotificationService, "_send", counted_send)

    with TestClient(app) as anon:
        resp = anon.get("/console/channels", follow_redirects=False)
        assert resp.status_code == 303 and resp.headers["location"] == "/console/login"
    _console_login(client)
    no_tenant = client.get("/console/channels")
    assert no_tenant.status_code == 200
    assert "请选择租户" in no_tenant.text and "通知渠道健康与失败重放" in no_tenant.text
    assert "/console/channels" in no_tenant.text and "/console/automations" in no_tenant.text

    page = client.get("/console/channels", params={"tenant_id": tid_a})
    assert page.status_code == 200, page.text
    assert "通知渠道健康" in page.text and "page send failed" in page.text
    assert "page-card-1" in page.text and ids[0] in page.text
    assert f"/console/channels/{tid_a}/outbox/{ids[0]}/replay" in page.text
    assert f"/console/channels/{tid_a}/outbox/replay-failed" in page.text
    assert "租户 page-a" in page.text
    # default filter failed, status filter and empty tenant selection
    all_page = client.get("/console/channels", params={"tenant_id": tid_a, "status": ""})
    assert all_page.status_code == 200
    bad_status = client.get(
        "/console/channels", params={"tenant_id": tid_a, "status": "weird"},
        follow_redirects=False,
    )
    assert bad_status.status_code == 303 and "error=" in bad_status.headers["location"]
    bad_offset = client.get(
        "/console/channels", params={"tenant_id": tid_a, "offset": "x"},
        follow_redirects=False,
    )
    assert bad_offset.status_code == 303 and "error=" in bad_offset.headers["location"]
    missing_tenant = client.get(
        "/console/channels", params={"tenant_id": 99999}, follow_redirects=False,
    )
    assert missing_tenant.status_code == 303 and "error=" in missing_tenant.headers["location"]

    # cross-origin POST rejected before route; no replay
    for headers in ({"Origin": "https://evil.example"},
                    {"Referer": "https://evil.example/page"}):
        blocked = client.post(
            f"/console/channels/{tid_a}/outbox/{ids[0]}/replay",
            headers=headers, follow_redirects=False,
        )
        assert blocked.status_code == 403 and "CSRF_FAILED" in blocked.text
        blocked_batch = client.post(
            f"/console/channels/{tid_a}/outbox/replay-failed",
            data={"limit": "10"}, headers=headers, follow_redirects=False,
        )
        assert blocked_batch.status_code == 403 and "CSRF_FAILED" in blocked_batch.text
        blocked_toggle = client.post(
            f"/console/automations/{tid_a}/A1",
            data={"enabled": "false", "reason": "evil"}, headers=headers,
            follow_redirects=False,
        )
        assert blocked_toggle.status_code == 403 and "CSRF_FAILED" in blocked_toggle.text
    assert calls == []

    # single replay through form with same-origin header
    replay = client.post(
        f"/console/channels/{tid_a}/outbox/{ids[0]}/replay",
        headers={"Origin": "http://testserver"}, follow_redirects=False,
    )
    assert replay.status_code == 303, replay.text
    loc = replay.headers["location"]
    assert loc.startswith(f"/console/channels?tenant_id={tid_a}") and "message=" in loc
    assert len(calls) == 1 and calls[0] == "page-card-1"
    again = client.post(
        f"/console/channels/{tid_a}/outbox/{ids[0]}/replay", follow_redirects=False,
    )
    assert again.status_code == 303 and "error=" in again.headers["location"]
    assert len(calls) == 1
    with app.state.session_factory() as db:
        audits = db.query(RuntimeAuditLog).filter_by(
            action="notification.replay", tenant_id=tid_a,
        ).all()
        assert len(audits) == 1 and audits[0].object_id == ids[0]

    # batch replay via form (limit invalid then valid)
    bad_limit = client.post(
        f"/console/channels/{tid_a}/outbox/replay-failed",
        data={"limit": "abc"}, follow_redirects=False,
    )
    assert bad_limit.status_code == 303 and "error=" in bad_limit.headers["location"]
    assert len(calls) == 1
    batch = client.post(
        f"/console/channels/{tid_a}/outbox/replay-failed",
        data={"limit": "10"}, follow_redirects=False,
    )
    assert batch.status_code == 303 and "message=" in batch.headers["location"]
    assert len(calls) == 2
    with app.state.session_factory() as db:
        assert db.query(RuntimeAuditLog).filter_by(
            action="notification.replay", tenant_id=tid_a,
        ).count() == 2

    # updated page reflects delivered records when showing all
    refreshed = client.get(
        "/console/channels", params={"tenant_id": tid_a, "status": ""},
    )
    assert refreshed.status_code == 200 and "delivered" in refreshed.text
    # tenant B has no failed records (isolation)
    other = client.get("/console/channels", params={"tenant_id": tid_b})
    assert other.status_code == 200
    assert "page-card-1" not in other.text and "暂无通知 outbox 记录" in other.text


def test_channels_page_tenant_admin_scope_and_member_denied(app, client, tmp_path, monkeypatch):
    tid_a, tid_b = _setup_tenants(app, client, tmp_path)
    ids = _seed_outbox(app, tid_a, [_failed_record("tenant-a-1")])
    calls: list[str] = []
    original_send = NotificationService._send

    async def counted_send(self, fields, now_dt):
        calls.append(str(fields.get("dedupe_key")))
        return await original_send(self, fields, now_dt)

    monkeypatch.setattr(NotificationService, "_send", counted_send)

    with TestClient(app) as owner:
        _console_login(owner, "owner-page-a", "OwnerPass123")
        page = owner.get("/console/channels")
        assert page.status_code == 200
        assert "租户 page-a" in page.text and "tenant-a-1" in page.text
        assert "请选择租户" not in page.text
        # explicit other tenant rejected
        cross = owner.get(
            "/console/channels", params={"tenant_id": tid_b}, follow_redirects=False,
        )
        assert cross.status_code == 303 and "error=" in cross.headers["location"]
        cross_replay = owner.post(
            f"/console/channels/{tid_b}/outbox/{ids[0]}/replay", follow_redirects=False,
        )
        assert cross_replay.status_code == 303 and "error=" in cross_replay.headers["location"]
        assert calls == []
        own_replay = owner.post(
            f"/console/channels/{tid_a}/outbox/{ids[0]}/replay", follow_redirects=False,
        )
        assert own_replay.status_code == 303 and "message=" in own_replay.headers["location"]
        assert calls == ["tenant-a-1"]

    with TestClient(app) as admin_a:
        _console_login(admin_a, "admin-page-a", "UserPass123")
        page = admin_a.get("/console/channels", params={"status": ""})
        assert page.status_code == 200 and "tenant-a-1" in page.text
        assert "/console/automations" in page.text
        cross = admin_a.get(
            "/console/channels", params={"tenant_id": tid_b}, follow_redirects=False,
        )
        assert cross.status_code == 303 and "error=" in cross.headers["location"]
        cross_auto = admin_a.get(
            "/console/automations", params={"tenant_id": tid_b}, follow_redirects=False,
        )
        assert cross_auto.status_code == 303 and "error=" in cross_auto.headers["location"]

    with TestClient(app) as member:
        _console_login(member, "member-page-a", "UserPass123")
        denied_channels = member.get("/console/channels", follow_redirects=False)
        assert denied_channels.status_code == 303
        assert denied_channels.headers["location"].startswith("/console/account")
        denied_auto = member.get("/console/automations", follow_redirects=False)
        assert denied_auto.status_code == 303
        assert denied_auto.headers["location"].startswith("/console/account")
        denied_post = member.post(
            f"/console/channels/{tid_a}/outbox/replay-failed",
            data={"limit": "5"}, follow_redirects=False,
        )
        assert denied_post.status_code == 303
        assert denied_post.headers["location"].startswith("/console/account")
        account = member.get("/console/account")
        assert account.status_code == 200
        assert "/console/channels" not in account.text and "/console/automations" not in account.text
        assert calls == ["tenant-a-1"]

    with TestClient(app) as anon:
        for path in ("/console/channels", "/console/automations"):
            resp = anon.get(path, follow_redirects=False)
            assert resp.status_code == 303 and resp.headers["location"] == "/console/login"
        post = anon.post(
            f"/console/channels/{tid_a}/outbox/replay-failed", follow_redirects=False,
        )
        assert post.status_code == 303 and post.headers["location"] == "/console/login"


def test_automations_page_toggle_reason_and_tenant_isolation(app, client, tmp_path):
    tid_a, tid_b = _setup_tenants(app, client, tmp_path)
    auto_alone = _create_tenant(client, "page-c")["id"]

    with TestClient(app) as anon:
        resp = anon.get("/console/automations", follow_redirects=False)
        assert resp.status_code == 303 and resp.headers["location"] == "/console/login"
    _console_login(client)
    page = client.get("/console/automations", params={"tenant_id": tid_a})
    assert page.status_code == 200, page.text
    assert "自动化规则管理" in page.text
    assert "A1" in page.text and "项目通知" in page.text
    assert "启用" in page.text and f"/console/automations/{tid_a}/A1" in page.text
    assert 'name="reason"' in page.text and 'value="false"' in page.text
    assert "行业包 TEST@1.0.0" in page.text

    # tenant without installed pack shows reason instead of crash
    no_pack = client.get("/console/automations", params={"tenant_id": auto_alone})
    assert no_pack.status_code == 200 and "尚未激活行业包" in no_pack.text
    missing_tenant = client.get(
        "/console/automations", params={"tenant_id": 99999}, follow_redirects=False,
    )
    assert missing_tenant.status_code == 303 and "error=" in missing_tenant.headers["location"]

    # disable with reason
    disabled = client.post(
        f"/console/automations/{tid_a}/A1",
        data={"enabled": "false", "reason": "页面维护"},
        headers={"Origin": "http://testserver"}, follow_redirects=False,
    )
    assert disabled.status_code == 303
    assert disabled.headers["location"].startswith(f"/console/automations?tenant_id={tid_a}")
    assert "message=" in disabled.headers["location"]
    with app.state.session_factory() as db:
        row = db.query(TenantPackOverride).filter_by(
            tenant_id=tid_a, override_type="automation", target_ref="A1",
        ).one()
        assert row.override_json == {"enabled": False, "reason": "页面维护"}
        audit = db.query(RuntimeAuditLog).filter_by(
            action="automation.rule.update", object_id="A1", tenant_id=tid_a,
        ).one()
        assert audit.actor_id == "admin" and audit.reason == "页面维护"

    disabled_page = client.get("/console/automations", params={"tenant_id": tid_a})
    assert "停用" in disabled_page.text and "页面维护" in disabled_page.text
    assert 'value="true"' in disabled_page.text
    # tenant B unaffected
    other_page = client.get("/console/automations", params={"tenant_id": tid_b})
    assert other_page.status_code == 200 and "项目通知" in other_page.text
    assert 'value="false"' in other_page.text

    # invalid enabled value rejected with redirect error
    bad = client.post(
        f"/console/automations/{tid_a}/A1",
        data={"enabled": "maybe", "reason": "x"}, follow_redirects=False,
    )
    assert bad.status_code == 303 and "error=" in bad.headers["location"]
    # unknown rule redirects with error
    unknown = client.post(
        f"/console/automations/{tid_a}/NOPE",
        data={"enabled": "false", "reason": "x"}, follow_redirects=False,
    )
    assert unknown.status_code == 303 and "error=" in unknown.headers["location"]

    # tenant admin toggles own tenant and is blocked cross-tenant
    with TestClient(app) as admin_a:
        _console_login(admin_a, "admin-page-a", "UserPass123")
        own_page = admin_a.get("/console/automations")
        assert own_page.status_code == 200 and "项目通知" in own_page.text
        assert "请选择租户" not in own_page.text
        cross_post = admin_a.post(
            f"/console/automations/{tid_b}/A1",
            data={"enabled": "false", "reason": "越权"}, follow_redirects=False,
        )
        assert cross_post.status_code == 303 and "error=" in cross_post.headers["location"]
        reenable = admin_a.post(
            f"/console/automations/{tid_a}/A1",
            data={"enabled": "true", "reason": "租户恢复"}, follow_redirects=False,
        )
        assert reenable.status_code == 303 and "message=" in reenable.headers["location"]
        auto_page = admin_a.get("/console/automations")
        assert "启用" in auto_page.text and "租户恢复" in auto_page.text
    with app.state.session_factory() as db:
        row = db.query(TenantPackOverride).filter_by(
            tenant_id=tid_a, override_type="automation", target_ref="A1",
        ).one()
        assert row.override_json["enabled"] is True and row.version == 2
        assert db.query(TenantPackOverride).filter_by(tenant_id=tid_b).count() == 0
        assert db.query(RuntimeAuditLog).filter_by(
            action="automation.rule.update", tenant_id=tid_b,
        ).count() == 0

    # owner role also allowed for own tenant
    with TestClient(app) as owner_b:
        _console_login(owner_b, "owner-page-b", "OwnerPass123")
        owner_page = owner_b.get("/console/automations")
        assert owner_page.status_code == 200 and "租户 page-b" in owner_page.text
        toggle = owner_b.post(
            f"/console/automations/{tid_b}/A1",
            data={"enabled": "false", "reason": "owner 停用"}, follow_redirects=False,
        )
        assert toggle.status_code == 303 and "message=" in toggle.headers["location"]
