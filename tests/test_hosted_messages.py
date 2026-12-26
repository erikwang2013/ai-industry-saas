"""Hosted message center, notification read and preference API integration tests."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.adapters.base import AdapterContext, TableRef
from app.adapters.registry import get_adapter, reset_adapters
from app.config import Settings
from app.errors import ErrorCode
from app.main import create_app
from app.v1.hosted_forms import issue_form_token
from test_manifest import default_docs, write_pack

PACK_ID = "TEST"
PACK_VERSION = "1.0.0"


@pytest.fixture
def settings(tmp_path):
    return Settings(
        database_url=f"sqlite:///{tmp_path}/messages.db",
        adapter_mode="memory",
        secret_key="hosted-messages-secret",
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


def _extract(data, *keys):
    if not isinstance(data, dict):
        return None
    for key in keys:
        if data.get(key) is not None:
            return data[key]
    for nested_key in ("operation", "preview", "preview_report"):
        nested = data.get(nested_key)
        if isinstance(nested, dict):
            for key in keys:
                if nested.get(key) is not None:
                    return nested[key]
    return None


def _login(client: TestClient) -> None:
    resp = client.post("/admin/api/v1/auth/login", json={
        "username": "admin", "password": "AdminPass123"})
    assert resp.status_code == 200, resp.text


def _publish_test_pack(client: TestClient, tmp_path: Path) -> None:
    pack_dir = write_pack(tmp_path / "pack", docs_overrides=default_docs())
    resp = client.post("/admin/api/v1/packs/publish", json={"pack_dir": str(pack_dir)})
    assert resp.status_code == 200, resp.text


def _onboard(client: TestClient, tenant_code: str) -> dict:
    resp = client.post("/admin/api/v1/tenants", json={
        "tenant_code": tenant_code, "name": f"租户 {tenant_code}",
        "platform": "dingtalk", "platform_tenant_key": f"corp-{tenant_code}",
    })
    assert resp.status_code == 200, resp.text
    tenant = resp.json()["data"]
    tid = tenant["id"]
    preview = client.post(f"/admin/api/v1/tenants/{tid}/pack-preview", json={
        "pack_id": PACK_ID, "version": PACK_VERSION})
    assert preview.status_code == 200, preview.text
    confirm = _extract(preview.json()["data"], "confirm_token")
    install = client.post(f"/admin/api/v1/tenants/{tid}/pack-install", json={
        "pack_id": PACK_ID, "version": PACK_VERSION, "confirm_token": confirm},
        headers={"Idempotency-Key": f"install-{tenant_code}"})
    assert install.status_code == 200, install.text
    op_id = _extract(install.json()["data"], "operation_id", "op_id", "id")
    activate = client.post(f"/admin/api/v1/tenants/{tid}/activate", json={"operation_id": op_id})
    assert activate.status_code == 200, activate.text
    return tenant


def _token(settings: Settings, tenant: dict, *, user_id="u1", roles=("R1",),
           ttl: int = 3600, tenant_id=None, tenant_code=None) -> str:
    payload = {
        "tenant_id": tenant["id"] if tenant_id is None else tenant_id,
        "tenant_code": tenant["tenant_code"] if tenant_code is None else tenant_code,
        "user_id": user_id,
        "roles": list(roles),
    }
    return issue_form_token(settings.secret_key, payload, ttl_seconds=ttl)


def _auth(token: str, **extra_headers) -> dict:
    return {"X-Form-Token": token, **extra_headers}


def _table_for(assets: dict, key: str) -> TableRef:
    for table_id, info in assets["tables"].items():
        if info.get("key") == key or info.get("name") == key:
            return TableRef(table_id=str(table_id), name=info.get("name") or key, key=key)
    raise AssertionError(f"table not found: {key}")


def _seed(tenant: dict, table_key: str, rows: list[dict]) -> list[str]:
    adapter = get_adapter(tenant["platform"])
    ctx = AdapterContext(tenant_id=tenant["id"], platform=tenant["platform"])

    async def run():
        assets = await adapter.inspect_assets(ctx, include_records=True)
        ref = _table_for(assets, table_key)
        ids = []
        for row in rows:
            rec = await adapter.create_record(ctx, ref, row)
            ids.append(rec.id)
        return ids

    return asyncio.run(run())


def _outbox_row(recipient: str, title: str, *, read: bool = False, channel: str = "inapp",
                dedupe: str | None = None) -> dict:
    dedupe = dedupe or f"rule:{recipient}:{title}"
    payload = {
        "title": title, "body": f"正文 {title}", "rule_node": "project_due",
        "notify_type": "notify", "object_ref": "P-1", "recipient_id": recipient,
        "channel": channel, "dedupe_key": dedupe, "mandatory": False,
    }
    return {
        "rule_id": "project_due", "dedupe_key": dedupe, "recipient_type": "user",
        "recipient_id": recipient, "channel": channel, "fallback_channel": None,
        "template_code": None, "payload_json": json.dumps(payload, ensure_ascii=False),
        "status": "sent", "retry_count": 0,
        "read_at": "2026-01-01T00:00:00+00:00" if read else None,
        "mandatory": False,
    }


def _setup(client: TestClient, tmp_path: Path, *tenant_codes: str) -> dict[str, dict]:
    _login(client)
    _publish_test_pack(client, tmp_path)
    return {code: _onboard(client, code) for code in (tenant_codes or ("acme",))}


def test_message_center_and_notification_apis(client, settings, tmp_path):
    tenants = _setup(client, tmp_path, "acme", "beta")
    acme, beta = tenants["acme"], tenants["beta"]
    unread_id, read_id = _seed(acme, "base_notification_outbox", [
        _outbox_row("u1", "待办提醒", channel="inapp", dedupe="d-1"),
        _outbox_row("u1", "已读提醒", read=True, channel="email", dedupe="d-2"),
    ])
    other_user_id, = _seed(acme, "base_notification_outbox", [
        _outbox_row("u2", "他人通知", dedupe="d-3")])
    beta_id, = _seed(beta, "base_notification_outbox", [
        _outbox_row("u1", "跨租户通知", dedupe="d-4")])

    token = _token(settings, acme, user_id="u1", roles=("R1",))

    # no-token handling: API JSON 401, hosted page HTML 401
    anon_api = client.get("/api/v1/notifications")
    assert anon_api.status_code == 401
    assert anon_api.json()["code"] == ErrorCode.UNAUTHORIZED
    assert "bearer" in anon_api.headers.get("www-authenticate", "").lower()
    assert client.post(f"/api/v1/notifications/{unread_id}/read").status_code == 401
    assert client.get("/api/v1/me/notification-preferences").status_code == 401
    assert client.put("/api/v1/me/notification-preferences", json={}).status_code == 401
    anon_page = client.get("/messages/acme")
    assert anon_page.status_code == 401
    assert "text/html" in anon_page.headers["content-type"]
    assert "缺少表单令牌" in anon_page.text

    # hosted HTML page: current user only, unread/read shown, tenant isolated
    page = client.get("/messages/acme", headers=_auth(token))
    assert page.status_code == 200, page.text
    assert "text/html" in page.headers["content-type"]
    assert "消息中心" in page.text and "待办提醒" in page.text and "已读提醒" in page.text
    assert "他人通知" not in page.text and "跨租户通知" not in page.text
    assert "未读" in page.text and "已读" in page.text
    assert client.get("/messages/acme", params={"token": token}).status_code == 200
    assert client.get("/messages/beta", headers=_auth(token)).status_code == 403

    # list current user's notifications
    listed = client.get("/api/v1/notifications", headers=_auth(token))
    assert listed.status_code == 200, listed.text
    data = listed.json()["data"]
    assert data["user_id"] == "u1"
    assert data["total"] == 2 and data["unread_count"] == 1
    assert {item["id"] for item in data["items"]} == {unread_id, read_id}
    assert all(item["recipient_id"] == "u1" for item in data["items"])
    assert all(item["id"] not in (other_user_id, beta_id) for item in data["items"])

    # Bearer + query token + optional unread/channel filters
    bearer = client.get("/api/v1/notifications", headers={"Authorization": f"Bearer {token}"})
    assert bearer.status_code == 200 and bearer.json()["data"]["total"] == 2
    via_query = client.get("/api/v1/notifications", params={"token": token})
    assert via_query.status_code == 200 and via_query.json()["data"]["total"] == 2
    only_unread = client.get("/api/v1/notifications", headers=_auth(token),
                             params={"unread": "true"})
    assert [item["id"] for item in only_unread.json()["data"]["items"]] == [unread_id]
    only_read = client.get("/api/v1/notifications", headers=_auth(token),
                           params={"unread": "false"})
    assert [item["id"] for item in only_read.json()["data"]["items"]] == [read_id]
    by_channel = client.get("/api/v1/notifications", headers=_auth(token),
                            params={"channel": "email"})
    assert [item["id"] for item in by_channel.json()["data"]["items"]] == [read_id]
    assert client.get("/api/v1/notifications", headers=_auth(token),
                      params={"limit": 0}).status_code == 422

    # cross-tenant rejection and forged tenant claim
    cross = client.get("/api/v1/notifications", headers=_auth(token),
                       params={"tenant_code": "beta"})
    assert cross.status_code == 403 and cross.json()["code"] == ErrorCode.FORBIDDEN
    forged = _token(settings, acme, user_id="u1", tenant_id=acme["id"], tenant_code="beta")
    forged_resp = client.get("/api/v1/notifications", headers=_auth(forged))
    assert forged_resp.status_code == 403 and forged_resp.json()["code"] == ErrorCode.FORBIDDEN

    # mark read: own record, idempotent, no cross-user access
    read_resp = client.post(f"/api/v1/notifications/{unread_id}/read", headers=_auth(token))
    assert read_resp.status_code == 200, read_resp.text
    read_data = read_resp.json()["data"]
    assert read_data["id"] == unread_id and read_data["read"] is True
    first_read_at = read_data["read_at"]
    assert first_read_at
    replay = client.post(f"/api/v1/notifications/{unread_id}/read", headers=_auth(token))
    assert replay.status_code == 200 and replay.json()["data"]["read_at"] == first_read_at
    after = client.get("/api/v1/notifications", headers=_auth(token)).json()["data"]
    assert after["unread_count"] == 0
    assert all(item["read"] for item in after["items"])
    other = client.post(f"/api/v1/notifications/{other_user_id}/read", headers=_auth(token))
    assert other.status_code == 404 and other.json()["code"] == ErrorCode.NOT_FOUND
    beta_rec = client.post(f"/api/v1/notifications/{beta_id}/read", headers=_auth(token))
    assert beta_rec.status_code == 404
    missing = client.post("/api/v1/notifications/rec_missing/read", headers=_auth(token))
    assert missing.status_code == 404
    cross_read = client.post(f"/api/v1/notifications/{read_id}/read", headers=_auth(token),
                             params={"tenant_code": "beta"})
    assert cross_read.status_code == 403


def test_notification_preferences_and_mandatory_rules(client, settings, tmp_path):
    acme = _setup(client, tmp_path, "acme")["acme"]
    _seed(acme, "base_sys_config", [{
        "config_key": "notification.mandatory",
        "value_json": json.dumps(["approval_result"]), "version": 1,
    }])
    token = _token(settings, acme, user_id="u1", roles=("R1",))
    other = _token(settings, acme, user_id="u2", roles=("R2",))

    empty = client.get("/api/v1/me/notification-preferences", headers=_auth(token))
    assert empty.status_code == 200
    assert empty.json()["data"]["items"] == []
    _seed(acme, "base_notification_preference", [{
        "user_id": "u1", "rule_node": "legacy_mandatory", "subscribed": False,
        "mandatory_note": "必须通知", "preferred_channel": "card",
    }])

    created = client.put("/api/v1/me/notification-preferences", headers=_auth(token), json={
        "rule_node": "order_due", "subscribed": False, "quiet_hours": "22:00-08:00",
        "preferred_channel": "email", "fallback_channel": "sms",
    })
    assert created.status_code == 200, created.text
    pref = created.json()["data"]
    assert pref["rule_node"] == "order_due" and pref["subscribed"] is False
    assert pref["quiet_hours"] == "22:00-08:00"
    assert pref["preferred_channel"] == "email" and pref["fallback_channel"] == "sms"
    assert pref["mandatory"] is False and pref["can_disable"] is True
    assert pref["record_id"]

    updated = client.put("/api/v1/me/notification-preferences", headers=_auth(token), json={
        "rule_node": "order_due", "fallback_channel": "inapp",
    })
    assert updated.status_code == 200, updated.text
    pref2 = updated.json()["data"]
    assert pref2["record_id"] == pref["record_id"]
    assert pref2["subscribed"] is False and pref2["quiet_hours"] == "22:00-08:00"
    assert pref2["preferred_channel"] == "email" and pref2["fallback_channel"] == "inapp"

    fetched = client.get("/api/v1/me/notification-preferences", headers=_auth(token),
                         params={"rule_node": "order_due"})
    assert fetched.status_code == 200
    items = fetched.json()["data"]["items"]
    assert len(items) == 1 and items[0]["fallback_channel"] == "inapp"

    listed = client.get("/api/v1/me/notification-preferences", headers=_auth(token))
    assert listed.status_code == 200
    nodes = {item["rule_node"]: item for item in listed.json()["data"]["items"]}
    assert set(nodes) == {"order_due", "legacy_mandatory"}
    assert nodes["legacy_mandatory"]["mandatory"] is True
    assert nodes["legacy_mandatory"]["subscribed"] is True
    assert nodes["legacy_mandatory"]["can_disable"] is False

    # mandatory rule (B14) cannot be disabled, even before a preference row exists
    denied = client.put("/api/v1/me/notification-preferences", headers=_auth(token), json={
        "rule_node": "approval_result", "subscribed": False,
    })
    assert denied.status_code == 422
    assert denied.json()["code"] == ErrorCode.VALIDATION_ERROR
    assert "subscribed" in denied.json()["data"]["errors"]
    assert client.get("/api/v1/me/notification-preferences", headers=_auth(token),
                      params={"rule_node": "approval_result"}).json()["data"]["items"][0]["subscribed"] is True

    mand = client.put("/api/v1/me/notification-preferences", headers=_auth(token), json={
        "rule_node": "approval_result", "subscribed": True,
        "preferred_channel": "inapp", "quiet_hours": "23:00-06:00",
    })
    assert mand.status_code == 200, mand.text
    mand_pref = mand.json()["data"]
    assert mand_pref["mandatory"] is True and mand_pref["can_disable"] is False
    assert mand_pref["subscribed"] is True and mand_pref["preferred_channel"] == "inapp"
    denied_again = client.put("/api/v1/me/notification-preferences", headers=_auth(token), json={
        "rule_node": "approval_result", "subscribed": False,
    })
    assert denied_again.status_code == 422
    legacy_denied = client.put("/api/v1/me/notification-preferences", headers=_auth(token), json={
        "rule_node": "legacy_mandatory", "subscribed": False,
    })
    assert legacy_denied.status_code == 422

    # validation
    bad_quiet = client.put("/api/v1/me/notification-preferences", headers=_auth(token), json={
        "rule_node": "order_due", "quiet_hours": "not-a-window"})
    assert bad_quiet.status_code == 422
    bad_channel = client.put("/api/v1/me/notification-preferences", headers=_auth(token), json={
        "rule_node": "order_due", "preferred_channel": "bad channel!"})
    assert bad_channel.status_code == 422
    no_fields = client.put("/api/v1/me/notification-preferences", headers=_auth(token), json={
        "rule_node": "order_due"})
    assert no_fields.status_code == 422
    unknown = client.put("/api/v1/me/notification-preferences", headers=_auth(token), json={
        "rule_node": "order_due", "nope": 1})
    assert unknown.status_code == 422
    cross = client.put("/api/v1/me/notification-preferences", headers=_auth(token), json={
        "tenant_code": "beta", "rule_node": "order_due", "subscribed": True})
    assert cross.status_code == 403

    # preferences are per user and per tenant
    other_prefs = client.get("/api/v1/me/notification-preferences", headers=_auth(other))
    assert other_prefs.status_code == 200 and other_prefs.json()["data"]["items"] == []
    with_query_token = client.get("/api/v1/me/notification-preferences",
                                  params={"token": token, "rule_node": "order_due"})
    assert with_query_token.status_code == 200
    assert with_query_token.json()["data"]["items"][0]["subscribed"] is False
