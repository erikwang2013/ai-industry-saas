"""Console ops API tests: channel health, outbox replay and automation rules."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from app.adapters.base import AdapterContext, TableRef
from app.adapters.memory import MemoryAdapter
from app.adapters.registry import get_adapter, reset_adapters
from app.config import Settings
from app.errors import AppError
from app.main import create_app
from app.models import (
    ConsoleUser, PackInstalledAsset, RuntimeAuditLog, TenantPackBinding, TenantPackOverride,
)
from app.security import hash_password
from app.v1.flow.automation import AutomationEngine
from app.v1.flow.notifications import NotificationService
from app.v1.pack.base_tables import BASE_TABLE_SPECS
from test_manifest import write_pack


@pytest.fixture
def settings(tmp_path):
    return Settings(
        database_url=f"sqlite:///{tmp_path}/console_ops_api.db",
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


def _login(client: TestClient, username: str = "admin", password: str = "AdminPass123") -> dict:
    resp = client.post(
        "/admin/api/v1/auth/login", json={"username": username, "password": password},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]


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


def _install(client: TestClient, tenant_id: int, pack_id: str = "TEST", version: str = "1.0.0") -> int:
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
    return int(op_id)


def _table_target(app, tenant_id: int, asset_key: str):
    with app.state.session_factory() as db:
        asset = db.query(PackInstalledAsset).filter_by(
            tenant_id=tenant_id, asset_type="table", asset_key=asset_key, status="active",
        ).one()
        ref = dict(asset.platform_ref)
    adapter = get_adapter("dingtalk")
    ctx = AdapterContext(tenant_id=tenant_id, platform="dingtalk")
    table_ref = TableRef(table_id=ref["table_id"], name=ref["name"], key=ref["key"])
    return adapter, ctx, table_ref


def _seed_records(app, tenant_id: int, asset_key: str, records: list[dict]) -> list[str]:
    adapter, ctx, table_ref = _table_target(app, tenant_id, asset_key)

    async def seed():
        ids = []
        for fields in records:
            rec = await adapter.create_record(ctx, table_ref, fields)
            ids.append(str(rec.id))
        return ids

    return asyncio.run(seed())


def _outbox_record(dedupe_key: str, *, status: str = "failed", channel: str = "card",
                   **overrides) -> dict:
    fields = {
        "rule_id": "R1", "dedupe_key": dedupe_key, "recipient_type": "user",
        "recipient_id": "u001", "channel": channel, "fallback_channel": None,
        "template_code": "notification",
        "payload_json": json.dumps({"title": "测试通知", "body": "内容"}),
        "status": status, "retry_count": 5 if status == "failed" else 0,
        "next_retry_at": None, "error": "send failed" if status == "failed" else None,
        "scheduled_at": "2026-03-10T10:00:00+00:00", "sent_at": None,
        "delivered_at": None, "read_at": None, "receipt_json": None,
        "alert_flag": status == "failed",
    }
    fields.update(overrides)
    return fields


def _health_config(channel: str, status: str, **overrides) -> dict:
    value = {
        "channel": channel, "status": status,
        "consecutive_failures": 0 if status == "ok" else 2,
        "total_failures": 0 if status == "ok" else 2,
        "last_error": None if status == "ok" else f"{channel} down",
        "last_success_at": "2026-03-10T09:00:00+00:00" if status == "ok" else None,
        "last_failure_at": None if status == "ok" else "2026-03-10T09:30:00+00:00",
        "updated_at": "2026-03-10T09:30:00+00:00",
    }
    value.update(overrides)
    return {
        "scope": "tenant", "pack_id": None,
        "config_key": f"notification.channel_health.{channel}",
        "value_json": json.dumps(value),
        "description": "channel health", "effective_at": "2026-03-10T09:30:00+00:00",
        "updated_by": "system", "version": 1,
    }


# ---------------------------------------------------------------- notification ops


def test_channel_health_outbox_listing_replay_and_isolation(app, client, tmp_path, monkeypatch):
    _login(client)
    _publish(client, write_pack(tmp_path / "pack"))
    tid_a = _create_tenant(client, "ops-a")["id"]
    tid_b = _create_tenant(client, "ops-b")["id"]
    _install(client, tid_a)
    _install(client, tid_b)
    _add_user(app, "admin-ops-a", "tenant_admin", tenant_id=tid_a)
    _add_user(app, "member-ops-a", "member", tenant_id=tid_a)

    failed_ids = _seed_records(app, tid_a, "base_notification_outbox", [
        _outbox_record("d-card-1", channel="card"),
        _outbox_record("d-email-1", channel="email", error="email timeout"),
        _outbox_record("d-card-2", channel="card"),
    ])
    pending_id = _seed_records(app, tid_a, "base_notification_outbox", [
        _outbox_record("d-pending", status="pending", channel="card", retry_count=1,
                       error="retry later", alert_flag=False),
    ])[0]
    _seed_records(app, tid_a, "base_sys_config", [
        _health_config("email", "ok"),
        _health_config("sms", "degraded", last_error="sms gateway error"),
        _health_config("inapp", "ok"),
    ])

    # channel health combines sys_config and failed outbox
    health = client.get(f"/admin/api/v1/tenants/{tid_a}/notification-channels/health")
    assert health.status_code == 200, health.text
    hdata = health.json()["data"]
    assert hdata["available"] is True and hdata["tenant_id"] == tid_a
    channels = {c["channel"]: c for c in hdata["items"]}
    assert set(channels) >= {"card", "email", "sms", "inapp"}
    assert channels["card"]["healthy"] is False and channels["card"]["failed_count"] == 2
    assert channels["card"]["status"] == "degraded"
    assert "send failed" in channels["card"]["last_error"]
    assert channels["email"]["healthy"] is False and channels["email"]["failed_count"] == 1
    assert channels["email"]["last_error"] == "email timeout"
    assert channels["sms"]["healthy"] is False and channels["sms"]["consecutive_failures"] == 2
    assert channels["inapp"]["healthy"] is True and channels["inapp"]["status"] == "ok"
    assert channels["inapp"]["last_checked_at"] == "2026-03-10T09:30:00+00:00"
    assert hdata["channels"] == hdata["items"]

    # outbox listing with filters and pagination
    failed = client.get(
        f"/admin/api/v1/tenants/{tid_a}/notification-outbox", params={"status": "failed"},
    )
    assert failed.status_code == 200, failed.text
    fdata = failed.json()["data"]
    assert fdata["available"] is True and fdata["total"] == 3
    assert len(fdata["items"]) == 3
    assert all(i["status"] == "failed" and i["dead_letter"] for i in fdata["items"])
    assert {i["dedupe_key"] for i in fdata["items"]} == {"d-card-1", "d-email-1", "d-card-2"}
    first = fdata["items"][0]
    assert {"record_id", "channel", "status", "retry_count", "error",
            "next_retry_at", "dedupe_key", "dead_letter", "pending_retry"} <= set(first)
    page1 = client.get(
        f"/admin/api/v1/tenants/{tid_a}/notification-outbox",
        params={"status": "failed", "limit": 1, "offset": 0},
    ).json()["data"]
    page2 = client.get(
        f"/admin/api/v1/tenants/{tid_a}/notification-outbox",
        params={"status": "failed", "limit": 1, "offset": 1},
    ).json()["data"]
    assert len(page1["items"]) == 1 and len(page2["items"]) == 1
    assert page1["items"][0]["record_id"] != page2["items"][0]["record_id"]
    assert page1["total"] == 3 and page1["has_more"] is True
    pending = client.get(
        f"/admin/api/v1/tenants/{tid_a}/notification-outbox", params={"status": "pending"},
    ).json()["data"]
    assert pending["total"] == 1 and pending["items"][0]["record_id"] == pending_id
    assert pending["items"][0]["pending_retry"] is True
    for bad_params in ({"status": "bogus"}, {"limit": 0}, {"limit": 201}, {"offset": -1}):
        bad = client.get(
            f"/admin/api/v1/tenants/{tid_a}/notification-outbox", params=bad_params,
        )
        assert bad.status_code == 422, (bad_params, bad.text)
        assert bad.json()["code"] == "VALIDATION_ERROR"

    # count actual send calls
    calls: list[dict] = []
    original_send = NotificationService._send

    async def counted_send(self, fields, now_dt):
        calls.append(fields)
        return await original_send(self, fields, now_dt)

    monkeypatch.setattr(NotificationService, "_send", counted_send)

    # single replay: failed -> pending reset -> dispatched -> delivered
    resp = client.post(
        f"/admin/api/v1/tenants/{tid_a}/notification-outbox/{failed_ids[0]}/replay",
    )
    assert resp.status_code == 200, resp.text
    rdata = resp.json()["data"]
    assert rdata["record_id"] == failed_ids[0]
    assert rdata["previous_status"] == "failed"
    assert rdata["status"] == "delivered" and rdata["delivered"] is True
    assert rdata["success"] is True and rdata["before"]["status"] == "failed"
    assert rdata["record"]["status"] == "delivered"
    assert len(calls) == 1
    # replaying again / non-failed must not resend
    again = client.post(
        f"/admin/api/v1/tenants/{tid_a}/notification-outbox/{failed_ids[0]}/replay",
    )
    assert again.status_code == 409 and again.json()["code"] == "CONFLICT"
    not_failed = client.post(
        f"/admin/api/v1/tenants/{tid_a}/notification-outbox/{pending_id}/replay",
    )
    assert not_failed.status_code == 409 and not_failed.json()["code"] == "CONFLICT"
    assert len(calls) == 1
    missing = client.post(
        f"/admin/api/v1/tenants/{tid_a}/notification-outbox/rec-missing/replay",
    )
    assert missing.status_code == 404 and missing.json()["code"] == "NOT_FOUND"
    assert len(calls) == 1

    with app.state.session_factory() as db:
        audits = db.query(RuntimeAuditLog).filter_by(action="notification.replay").all()
        assert len(audits) == 1
        row = audits[0]
        assert row.tenant_id == tid_a and row.object_type == "notification_outbox"
        assert row.object_id == failed_ids[0] and row.actor_id == "admin"
        assert row.before_json["status"] == "failed"
        assert row.after_json["status"] == "delivered" and row.after_json["delivered"] is True
        assert row.reason == "d-card-1"

    # record isolation: platform admin using tenant B path cannot see tenant A record
    cross_record = client.post(
        f"/admin/api/v1/tenants/{tid_b}/notification-outbox/{failed_ids[1]}/replay",
    )
    assert cross_record.status_code == 404 and cross_record.json()["code"] == "NOT_FOUND"
    assert len(calls) == 1

    # role and tenant scoping
    with TestClient(app) as owner_a:
        _login(owner_a, "owner-ops-a", "OwnerPass123")
        ok = owner_a.get(f"/admin/api/v1/tenants/{tid_a}/notification-channels/health")
        assert ok.status_code == 200
        own_list = owner_a.get(f"/admin/api/v1/tenants/{tid_a}/notification-outbox")
        assert own_list.status_code == 200
        for method, path, kwargs in (
            ("get", f"/admin/api/v1/tenants/{tid_b}/notification-channels/health", {}),
            ("get", f"/admin/api/v1/tenants/{tid_b}/notification-outbox", {}),
            ("post", f"/admin/api/v1/tenants/{tid_b}/notification-outbox/{failed_ids[1]}/replay", {}),
            ("post", f"/admin/api/v1/tenants/{tid_b}/notification-outbox/replay-failed", {}),
        ):
            denied = getattr(owner_a, method)(path, **kwargs)
            assert denied.status_code == 403, (path, denied.text)
            assert denied.json()["code"] == "FORBIDDEN"
    with TestClient(app) as admin_a:
        _login(admin_a, "admin-ops-a", "UserPass123")
        assert admin_a.get(
            f"/admin/api/v1/tenants/{tid_a}/notification-outbox",
        ).status_code == 200
        assert admin_a.get(
            f"/admin/api/v1/tenants/{tid_b}/notification-outbox",
        ).status_code == 403
    with TestClient(app) as member_a:
        _login(member_a, "member-ops-a", "UserPass123")
        denied = member_a.get(f"/admin/api/v1/tenants/{tid_a}/notification-outbox")
        assert denied.status_code == 403 and denied.json()["code"] == "FORBIDDEN"
        denied_replay = member_a.post(
            f"/admin/api/v1/tenants/{tid_a}/notification-outbox/replay-failed", json={},
        )
        assert denied_replay.status_code == 403
    with TestClient(app) as anon:
        assert anon.get(
            f"/admin/api/v1/tenants/{tid_a}/notification-channels/health",
        ).status_code == 401
        assert anon.post(
            f"/admin/api/v1/tenants/{tid_a}/notification-outbox/replay-failed", json={},
        ).status_code == 401
    assert client.get("/admin/api/v1/tenants/99999/notification-channels/health").status_code == 404
    tid_c = _create_tenant(client, "ops-c")["id"]
    no_binding = client.get(
        f"/admin/api/v1/tenants/{tid_c}/notification-channels/health",
    ).json()["data"]
    assert no_binding["available"] is False and no_binding["items"] == []
    no_binding_list = client.get(
        f"/admin/api/v1/tenants/{tid_c}/notification-outbox",
    ).json()["data"]
    assert no_binding_list["available"] is False and no_binding_list["items"] == []

    # health reflects recovery after successful replay (card has one failed record left)
    after_one = client.get(
        f"/admin/api/v1/tenants/{tid_a}/notification-channels/health",
    ).json()["data"]
    card_after_one = {c["channel"]: c for c in after_one["items"]}["card"]
    assert card_after_one["healthy"] is False and card_after_one["failed_count"] == 1
    # replay remaining failed card records and check healthy
    for rid in (failed_ids[2],):
        replay = client.post(
            f"/admin/api/v1/tenants/{tid_a}/notification-outbox/{rid}/replay",
        )
        assert replay.status_code == 200 and replay.json()["data"]["status"] == "delivered"
    # email failed record still makes email unhealthy; card now has no failed outbox and ok health
    health_final = client.get(
        f"/admin/api/v1/tenants/{tid_a}/notification-channels/health",
    ).json()["data"]
    final_map = {c["channel"]: c for c in health_final["items"]}
    assert final_map["card"]["healthy"] is True
    assert final_map["card"]["failed_count"] == 0
    assert final_map["email"]["healthy"] is False


def test_batch_replay_error_isolation_limit_and_feature_switch(app, client, tmp_path, monkeypatch):
    _login(client)
    _publish(client, write_pack(tmp_path / "pack"))
    tid = _create_tenant(client, "ops-batch")["id"]
    _install(client, tid)
    ids = _seed_records(app, tid, "base_notification_outbox", [
        _outbox_record("batch-1"),
        _outbox_record("batch-bad"),
        _outbox_record("batch-3"),
        _outbox_record("batch-4"),
    ])
    bad_id = ids[1]
    calls: list[str] = []
    original_send = NotificationService._send
    original_replay = NotificationService.replay_outbox_record

    async def counted_send(self, fields, now_dt):
        calls.append(str(fields.get("dedupe_key")))
        return await original_send(self, fields, now_dt)

    async def flaky_replay(self, record_id, **kwargs):
        if str(record_id) == bad_id:
            raise RuntimeError("unexpected replay failure")
        return await original_replay(self, record_id, **kwargs)

    monkeypatch.setattr(NotificationService, "_send", counted_send)

    # limit=1 replays only one record
    limited = client.post(
        f"/admin/api/v1/tenants/{tid}/notification-outbox/replay-failed",
        json={"limit": 1},
    )
    assert limited.status_code == 200, limited.text
    ldata = limited.json()["data"]
    assert ldata["attempted"] == 1 and ldata["succeeded"] == 1 and ldata["failed"] == 0
    assert ldata["results"][0]["record_id"] == ids[0] and ldata["results"][0]["ok"] is True
    assert len(calls) == 1
    bad_limit = client.post(
        f"/admin/api/v1/tenants/{tid}/notification-outbox/replay-failed",
        json={"limit": 0},
    )
    assert bad_limit.status_code == 422 and bad_limit.json()["code"] == "VALIDATION_ERROR"
    bad_limit2 = client.post(
        f"/admin/api/v1/tenants/{tid}/notification-outbox/replay-failed",
        json={"limit": 101},
    )
    assert bad_limit2.status_code == 422

    # batch with one unexpected failure: others still replay; failed record remains
    monkeypatch.setattr(NotificationService, "replay_outbox_record", flaky_replay)
    batch = client.post(
        f"/admin/api/v1/tenants/{tid}/notification-outbox/replay-failed",
    )
    assert batch.status_code == 200, batch.text
    bdata = batch.json()["data"]
    assert bdata["attempted"] == 3
    assert bdata["succeeded"] == 2 and bdata["failed"] == 1
    by_id = {item["record_id"]: item for item in bdata["results"]}
    assert by_id[bad_id]["ok"] is False and "unexpected replay failure" in by_id[bad_id]["message"]
    assert by_id[ids[2]]["ok"] is True and by_id[ids[3]]["ok"] is True
    assert len(calls) == 3
    assert set(calls) == {"batch-1", "batch-3", "batch-4"}
    with app.state.session_factory() as db:
        audits = db.query(RuntimeAuditLog).filter_by(
            action="notification.replay", tenant_id=tid,
        ).all()
        assert len(audits) == 3
        assert {a.object_id for a in audits} == {ids[0], ids[2], ids[3]}
    monkeypatch.setattr(NotificationService, "replay_outbox_record", original_replay)
    remaining = client.get(
        f"/admin/api/v1/tenants/{tid}/notification-outbox", params={"status": "failed"},
    ).json()["data"]
    assert remaining["total"] == 1 and remaining["items"][0]["record_id"] == bad_id

    # feature switch closes replay endpoints with 503 and Retry-After
    app.state.settings = app.state.settings.model_copy(
        update={"feature_notifications_enabled": False})
    disabled_single = client.post(
        f"/admin/api/v1/tenants/{tid}/notification-outbox/{bad_id}/replay",
    )
    assert disabled_single.status_code == 503, disabled_single.text
    assert disabled_single.json()["code"] == "FEATURE_DISABLED"
    assert disabled_single.headers.get("Retry-After") == "60"
    disabled_batch = client.post(
        f"/admin/api/v1/tenants/{tid}/notification-outbox/replay-failed", json={},
    )
    assert disabled_batch.status_code == 503
    assert disabled_batch.json()["code"] == "FEATURE_DISABLED"
    assert len(calls) == 3


# ---------------------------------------------------------------- automation rules


def test_automation_rules_list_toggle_audit_and_validation(app, client, tmp_path):
    _login(client)
    _publish(client, write_pack(tmp_path / "pack"))
    tid_a = _create_tenant(client, "auto-a")["id"]
    tid_b = _create_tenant(client, "auto-b")["id"]
    _install(client, tid_a)
    _install(client, tid_b)
    _add_user(app, "admin-auto-a", "tenant_admin", tenant_id=tid_a)
    _add_user(app, "member-auto-a", "member", tenant_id=tid_a)
    tid_c = _create_tenant(client, "auto-c")["id"]

    listed = client.get(f"/admin/api/v1/tenants/{tid_a}/automations")
    assert listed.status_code == 200, listed.text
    data = listed.json()["data"]
    assert data["available"] is True and data["tenant_id"] == tid_a
    assert data["pack_id"] == "TEST" and data["total"] == 1
    rule = data["items"][0]
    assert rule["rule_code"] == "A1" and rule["name"] == "项目通知"
    assert rule["enabled"] is True and rule["status"] == "enabled"
    assert rule["trigger_type"] == "record.created" and rule["entity"] == "test_project"
    assert rule["notify_roles"] == ["R1"] and rule["actions"] == ["notify"]
    assert rule["guard"] is None and rule["reason"] is None
    assert rule["trigger_owner"] in ("platform", "service")

    unknown = client.put(
        f"/admin/api/v1/tenants/{tid_a}/automations/NOPE",
        json={"enabled": False, "reason": "无此规则"},
    )
    assert unknown.status_code == 404 and unknown.json()["code"] == "NOT_FOUND"
    for payload in (
        {"enabled": "maybe"},
        {"enabled": True, "reason": 123},
        {"enabled": True, "reason": "x" * 501},
        {},
    ):
        bad = client.put(f"/admin/api/v1/tenants/{tid_a}/automations/A1", json=payload)
        assert bad.status_code == 422, (payload, bad.text)
        assert bad.json()["code"] == "VALIDATION_ERROR"
    no_binding_rule = client.put(
        f"/admin/api/v1/tenants/{tid_c}/automations/A1", json={"enabled": False},
    )
    assert no_binding_rule.status_code == 404

    # disable with reason
    disabled = client.put(
        f"/admin/api/v1/tenants/{tid_a}/automations/A1",
        json={"enabled": False, "reason": "维护窗口"},
    )
    assert disabled.status_code == 200, disabled.text
    ddata = disabled.json()["data"]
    assert ddata["enabled"] is False and ddata["status"] == "disabled"
    assert ddata["reason"] == "维护窗口" and ddata["updated_by"] == "admin"
    assert ddata["override_version"] == 1
    with app.state.session_factory() as db:
        rows = db.query(TenantPackOverride).filter_by(
            tenant_id=tid_a, override_type="automation", target_ref="A1",
        ).all()
        assert len(rows) == 1
        row = rows[0]
        assert row.status == "effective" and row.pack_id == "TEST"
        assert row.override_json == {"enabled": False, "reason": "维护窗口"}
        assert row.requested_by == "admin" and row.approved_by == "admin"
        assert row.version == 1
        audit = db.query(RuntimeAuditLog).filter_by(
            action="automation.rule.update", object_id="A1", tenant_id=tid_a,
        ).one()
        assert audit.object_type == "automation_rule" and audit.actor_id == "admin"
        assert audit.before_json["enabled"] is True
        assert audit.after_json["enabled"] is False and audit.after_json["reason"] == "维护窗口"
        assert audit.reason == "维护窗口" and audit.pack_id == "TEST"

    listed_disabled = client.get(f"/admin/api/v1/tenants/{tid_a}/automations").json()["data"]
    rule_disabled = listed_disabled["items"][0]
    assert rule_disabled["enabled"] is False and rule_disabled["status"] == "disabled"
    assert rule_disabled["reason"] == "维护窗口" and rule_disabled["updated_by"] == "admin"
    assert rule_disabled["override_id"] == row.id

    # re-enable updates same override row and bumps version
    enabled = client.put(
        f"/admin/api/v1/tenants/{tid_a}/automations/A1",
        json={"enabled": True, "reason": "恢复运行"},
    )
    assert enabled.status_code == 200, enabled.text
    edata = enabled.json()["data"]
    assert edata["enabled"] is True and edata["status"] == "enabled"
    assert edata["reason"] == "恢复运行" and edata["override_version"] == 2
    with app.state.session_factory() as db:
        row = db.query(TenantPackOverride).filter_by(
            tenant_id=tid_a, override_type="automation", target_ref="A1",
        ).one()
        assert row.version == 2 and row.override_json["enabled"] is True
        assert db.query(RuntimeAuditLog).filter_by(
            action="automation.rule.update", tenant_id=tid_a,
        ).count() == 2
        # tenant B unaffected
        assert db.query(TenantPackOverride).filter_by(tenant_id=tid_b).count() == 0

    # scoping and roles
    with TestClient(app) as owner_a:
        _login(owner_a, "owner-auto-a", "OwnerPass123")
        own = owner_a.get(f"/admin/api/v1/tenants/{tid_a}/automations")
        assert own.status_code == 200 and own.json()["data"]["items"][0]["rule_code"] == "A1"
        own_toggle = owner_a.put(
            f"/admin/api/v1/tenants/{tid_a}/automations/A1",
            json={"enabled": False, "reason": "租户停用"},
        )
        assert own_toggle.status_code == 200 and own_toggle.json()["data"]["enabled"] is False
        cross_get = owner_a.get(f"/admin/api/v1/tenants/{tid_b}/automations")
        assert cross_get.status_code == 403 and cross_get.json()["code"] == "FORBIDDEN"
        cross_put = owner_a.put(
            f"/admin/api/v1/tenants/{tid_b}/automations/A1", json={"enabled": False},
        )
        assert cross_put.status_code == 403
    with TestClient(app) as admin_a:
        _login(admin_a, "admin-auto-a", "UserPass123")
        assert admin_a.get(f"/admin/api/v1/tenants/{tid_a}/automations").status_code == 200
        assert admin_a.put(
            f"/admin/api/v1/tenants/{tid_b}/automations/A1", json={"enabled": False},
        ).status_code == 403
    with TestClient(app) as member_a:
        _login(member_a, "member-auto-a", "UserPass123")
        assert member_a.get(f"/admin/api/v1/tenants/{tid_a}/automations").status_code == 403
        assert member_a.put(
            f"/admin/api/v1/tenants/{tid_a}/automations/A1", json={"enabled": True},
        ).status_code == 403
    with TestClient(app) as anon:
        assert anon.get(f"/admin/api/v1/tenants/{tid_a}/automations").status_code == 401
        assert anon.put(
            f"/admin/api/v1/tenants/{tid_a}/automations/A1", json={"enabled": False},
        ).status_code == 401
    assert client.get("/admin/api/v1/tenants/99999/automations").status_code == 404
    no_binding = client.get(f"/admin/api/v1/tenants/{tid_c}/automations").json()["data"]
    assert no_binding["available"] is False and no_binding["items"] == []

    # platform admin can toggle tenant B independently
    b_toggle = client.put(
        f"/admin/api/v1/tenants/{tid_b}/automations/A1",
        json={"enabled": False, "reason": "B 停用"},
    )
    assert b_toggle.status_code == 200 and b_toggle.json()["data"]["enabled"] is False
    b_list = client.get(f"/admin/api/v1/tenants/{tid_a}/automations").json()["data"]
    assert b_list["items"][0]["enabled"] is False  # tenant A was disabled by owner above


async def _scan_env():
    adapter = MemoryAdapter(platform="test")
    ctx = AdapterContext(tenant_id=1, platform="test", request_id="req-ops-scan")
    refs = {}
    for spec in BASE_TABLE_SPECS:
        refs[spec.key] = await adapter.create_table(ctx, spec)
    from app.adapters.base import TableSpec
    refs["order"] = await adapter.create_table(
        ctx, TableSpec(key="order", name="order", label="订单", fields=[]))
    return adapter, ctx, refs


def test_disabled_rule_skipped_by_scan_due_and_reenable_restores(app, client, tmp_path):
    _login(client)
    _publish(client, write_pack(tmp_path / "pack"))
    tid = _create_tenant(client, "auto-scan")["id"]
    _install(client, tid)
    with app.state.session_factory() as db:
        binding = db.query(TenantPackBinding).filter_by(tenant_id=tid).one()
        pack_id = binding.pack_id
    adapter, ctx, refs = asyncio.run(_scan_env())
    asyncio.run(adapter.create_record(ctx, refs["order"], {
        "order_no": "DUE-1", "expected_date": "2026-03-12", "status": "open",
    }))
    now = datetime(2026, 3, 10, 8, 0, tzinfo=timezone.utc)
    definitions = [{
        "key": "A1", "trigger_owner": "service",
        "trigger": {"type": "schedule", "scan_type": "purchase_due",
                    "entity": "order", "cron": "*/5 * * * *"},
        "actions": [{"type": "notify"}],
    }]
    calls: list[str] = []

    async def executor(action, context):
        calls.append(context["object_id"])
        return {"ok": True}

    toggle = client.put(
        f"/admin/api/v1/tenants/{tid}/automations/A1",
        json={"enabled": False, "reason": "停用扫描"},
    )
    assert toggle.status_code == 200 and toggle.json()["data"]["enabled"] is False
    with app.state.session_factory() as db:
        disabled_engine = AutomationEngine(
            action_executor=executor, table_refs=refs, db=db)
        result = asyncio.run(disabled_engine.scan_due(
            tenant={"id": tid}, binding={"pack_id": pack_id}, definitions=definitions,
            adapter=adapter, ctx=ctx, now=now,
        ))
        assert result["executed"] == 0 and result["errors"] == 0
        assert result["skipped"] == 1 and calls == []
        assert any(r.get("rule_key") == "A1" and r.get("reason") == "disabled"
                   for r in result["results"])

    reenable = client.put(
        f"/admin/api/v1/tenants/{tid}/automations/A1",
        json={"enabled": True, "reason": "恢复扫描"},
    )
    assert reenable.status_code == 200 and reenable.json()["data"]["enabled"] is True
    with app.state.session_factory() as db:
        enabled_engine = AutomationEngine(
            action_executor=executor, table_refs=refs, db=db)
        restored = asyncio.run(enabled_engine.scan_due(
            tenant={"id": tid}, binding={"pack_id": pack_id}, definitions=definitions,
            adapter=adapter, ctx=ctx, now=now,
        ))
        assert restored["executed"] == 1 and restored["errors"] == 0
        assert len(calls) == 1
        assert any(r.get("rule_key") == "A1" and r.get("status") == "succeeded"
                   for r in restored["results"])


def test_automation_update_requires_pack_bound_rule_not_owned_by_forbidden(app):
    # service-level validation stays defensive for direct callers
    from app.v1.flow.automation import update_tenant_automation_rule

    assert callable(update_tenant_automation_rule)
    with pytest.raises(AppError):
        update_tenant_automation_rule(None, 1, "A1", {"enabled": "no"}, None)
