"""P9 Console ops UX: task/alert center, diagnostics, i18n, mobile CSS, outbox selection."""
from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime, timedelta, timezone
from urllib.parse import unquote

import pytest
from fastapi.testclient import TestClient

import app as app_package
from app.adapters.base import AdapterContext, TableRef
from app.adapters.registry import get_adapter, reset_adapters
from app.config import Settings
from app.db import utcnow
from app.main import create_app
from app.models import (
    ConsoleUser, JobRunState, PackInstalledAsset, RuntimeAuditLog, SchedulerTask, Tenant,
)
from app.security import hash_password
from app.v1 import console_diagnostics as diagnostics_module
from app.v1.flow.notifications import NotificationService
from app.v1.runtime_switches import RuntimeSwitchService
from test_manifest import write_pack

ORIGIN = {"Origin": "http://testserver"}


@pytest.fixture
def settings(tmp_path):
    return Settings(
        database_url=f"sqlite:///{tmp_path}/console_ops_ux.db",
        adapter_mode="memory",
        secret_key="test-secret",
        bootstrap_admin_username="admin",
        bootstrap_admin_password="AdminPass123",
        app_env="test",
        rate_limit_enabled=False,
        control_plane_backup_dir=str(tmp_path / "backups"),
        snapshot_dir=str(tmp_path / "snapshots"),
    )


@pytest.fixture
def app(settings):
    reset_adapters()
    return create_app(settings)


@pytest.fixture
def client(app):
    with TestClient(app) as c:
        yield c


def _console_login(client, username="admin", password="AdminPass123"):
    resp = client.post(
        "/console/login", data={"username": username, "password": password},
        follow_redirects=False,
    )
    assert resp.status_code == 303, resp.text


def _api_login(client, username="admin", password="AdminPass123"):
    resp = client.post("/admin/api/v1/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text


def _add_user(app, username, role, tenant_id=None, password="UserPass123"):
    with app.state.session_factory() as db:
        db.add(ConsoleUser(
            tenant_id=tenant_id, username=username, name=username, role=role,
            password_hash=hash_password(password), must_change_password=False, status="active",
        ))
        db.commit()


def _seed_tenants_and_tasks(app):
    now = utcnow()
    with app.state.session_factory() as db:
        ta = Tenant(tenant_code="ux-a", name="UX A", platform="dingtalk",
                    platform_tenant_key="corp-ux-a", status="active", timezone="Asia/Shanghai")
        tb = Tenant(tenant_code="ux-b", name="UX B", platform="dingtalk",
                    platform_tenant_key="corp-ux-b", status="active", timezone="Asia/Shanghai")
        db.add_all([ta, tb])
        db.flush()
        raw = {
            "dead": dict(tenant_id=ta.id, task_type="automation", dedupe_key="ux:dead",
                         status="dead", attempts=3, alert_flag=True, last_error="fatal error",
                         created_at=datetime(2026, 3, 10, 10, 0, tzinfo=timezone.utc),
                         available_at=now, updated_at=now),
            "failed": dict(tenant_id=tb.id, task_type="notification", dedupe_key="ux:failed",
                           status="failed", attempts=2, alert_flag=False, last_error="boom",
                           created_at=datetime(2026, 3, 11, 10, 0, tzinfo=timezone.utc),
                           available_at=now, updated_at=now - timedelta(seconds=1)),
            "succeeded": dict(tenant_id=ta.id, task_type="drift", dedupe_key="ux:ok",
                              status="succeeded", attempts=1, alert_flag=False,
                              created_at=datetime(2026, 3, 11, 12, 0, tzinfo=timezone.utc),
                              available_at=now, updated_at=now - timedelta(seconds=2)),
            "failed2": dict(tenant_id=ta.id, task_type="notification", dedupe_key="ux:failed2",
                            status="failed", attempts=1, alert_flag=True, last_error="second",
                            created_at=datetime(2026, 3, 12, 10, 0, tzinfo=timezone.utc),
                            available_at=now, updated_at=now - timedelta(seconds=3)),
        }
        rows = {}
        for key, values in raw.items():
            row = SchedulerTask(
                max_attempts=3, payload_summary={}, tenant_id=values["tenant_id"],
                task_type=values["task_type"], dedupe_key=values["dedupe_key"],
                status=values["status"], attempts=values["attempts"],
                alert_flag=values["alert_flag"], last_error=values.get("last_error"),
                created_at=values["created_at"], available_at=values["available_at"],
                updated_at=values["updated_at"],
            )
            db.add(row)
            rows[key] = row
        db.add(JobRunState(
            tenant_id=ta.id, job_key="ux:job", run_id="ux-run-1", status="failed",
            alert_flag=True, error="job failed",
        ))
        db.commit()
        ids = {k: row.id for k, row in rows.items()}
        return ta.id, tb.id, ids


def _publish_and_install(client, tenant_id, pack_dir):
    resp = client.post("/admin/api/v1/packs/publish", json={"pack_dir": str(pack_dir)})
    assert resp.status_code == 200, resp.text
    preview = client.post(
        f"/admin/api/v1/tenants/{tenant_id}/pack-preview",
        json={"pack_id": "TEST", "version": "1.0.0"},
    )
    assert preview.status_code == 200, preview.text
    data = preview.json()["data"]
    install = client.post(
        f"/admin/api/v1/tenants/{tenant_id}/pack-install",
        json={"pack_id": "TEST", "version": "1.0.0", "confirm_token": data["confirm_token"]},
        headers={"Idempotency-Key": f"ux-install-{tenant_id}"},
    )
    assert install.status_code == 200, install.text
    body = install.json()["data"]
    activate = client.post(
        f"/admin/api/v1/tenants/{tenant_id}/activate",
        json={"operation_id": int(body.get("operation_id") or body.get("id"))},
    )
    assert activate.status_code == 200, activate.text


def _create_tenant_api(client, code):
    resp = client.post("/admin/api/v1/tenants", json={
        "tenant_code": code, "name": f"租户 {code}", "platform": "dingtalk",
        "platform_tenant_key": f"corp-{code}",
        "owner_username": f"owner-{code}", "owner_password": "OwnerPass123", "owner_name": "Owner",
    })
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]


def _seed_outbox(app, tenant_id, records):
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


def _failed_record(dedupe_key: str) -> dict:
    return {
        "rule_id": "R1", "dedupe_key": dedupe_key, "recipient_type": "user",
        "recipient_id": "u001", "channel": "card", "fallback_channel": None,
        "template_code": "notification",
        "payload_json": json.dumps({"title": "页面通知", "body": "内容"}),
        "status": "failed", "retry_count": 5, "next_retry_at": None,
        "error": "page send failed", "scheduled_at": "2026-03-10T10:00:00+00:00",
        "sent_at": None, "delivered_at": None, "read_at": None,
        "receipt_json": None, "alert_flag": True,
    }


def test_tasks_page_filters_summary_retry_audit_and_roles(app, client):
    tid_a, tid_b, ids = _seed_tenants_and_tasks(app)
    _add_user(app, "ux-tenant-admin", "tenant_admin", tenant_id=tid_a)
    _add_user(app, "ux-member", "member", tenant_id=tid_a)

    # Cross-origin retries rejected with no state change.
    for path, data in (
        (f"/console/tasks/{ids['failed']}/retry", None),
        ("/console/tasks/retry-batch", {"task_ids": [str(ids["failed"])]}),
    ):
        blocked = client.post(path, data=data, headers={"Origin": "https://evil.example"},
                              follow_redirects=False)
        assert blocked.status_code == 403 and "CSRF_FAILED" in blocked.text
    with app.state.session_factory() as db:
        assert db.get(SchedulerTask, ids["failed"]).status == "failed"

    # Role isolation: tenant admin / member redirected away.
    for username, role in (("ux-tenant-admin", "tenant_admin"), ("ux-member", "member")):
        with TestClient(app) as non_admin:
            _console_login(non_admin, username, "UserPass123")
            denied = non_admin.get("/console/tasks", follow_redirects=False)
            assert denied.status_code == 303
            assert "/console/audit" in denied.headers["location"]
            assert "仅平台管理员" in unquote(denied.headers["location"])
            for path, data in (
                (f"/console/tasks/{ids['failed']}/retry", None),
                ("/console/tasks/retry-batch", {"task_ids": str(ids["failed"])}),
            ):
                resp = non_admin.post(path, data=data, headers=ORIGIN, follow_redirects=False)
                assert resp.status_code == 303 and "error=" in resp.headers["location"]

    with TestClient(app) as anon:
        assert anon.get("/console/tasks", follow_redirects=False).status_code == 303

    _console_login(client)
    page = client.get("/console/tasks")
    assert page.status_code == 200, page.text
    text = page.text
    for expected in ("任务与告警中心", "告警摘要", "失败任务", "死信任务", "告警任务",
                     "失败通知 outbox", "失败 Job", "ux:dead", "ux:failed", "fatal error",
                     f"/console/tasks/{ids['failed']}/retry",
                     f'name="task_ids" value="{ids["dead"]}" form="tasks-batch-form"',
                     "批量重试选中任务", "共 4 条"):
        assert expected in text, expected
    assert "job failed" not in text  # jobs only counted in summary

    # Filters: status, type, tenant, alert, date range.
    assert "ux:dead" in client.get("/console/tasks", params={"status": "dead"}).text
    assert "ux:failed" not in client.get("/console/tasks", params={"status": "dead"}).text
    by_type = client.get("/console/tasks", params={"task_type": "notification"}).text
    assert "ux:failed2" in by_type and "ux:dead" not in by_type
    by_tenant = client.get("/console/tasks", params={"tenant_id": tid_b}).text
    assert "ux:failed" in by_tenant and "ux:failed2" not in by_tenant
    alerted = client.get("/console/tasks", params={"alert_flag": "true"}).text
    assert "ux:dead" in alerted and "ux:failed</td>" not in alerted
    ranged = client.get(
        "/console/tasks", params={"date_from": "2026-03-11", "date_to": "2026-03-11"},
    ).text
    assert "ux:failed" in ranged, "missing failed"
    assert "ux:dead" not in ranged and "ux:failed2" not in ranged, "date bounds leaked"
    assert "ux:ok" in ranged, "missing succeeded"
    bad_date = client.get("/console/tasks", params={"date_to": "not-a-date"},
                          follow_redirects=False)
    assert bad_date.status_code == 303 and "error=" in bad_date.headers["location"]
    bad_status = client.get("/console/tasks", params={"status": "weird"},
                            follow_redirects=False)
    assert bad_status.status_code == 303 and "error=" in bad_status.headers["location"]

    # Pagination with limit/offset and filter preservation.
    paged = client.get("/console/tasks", params={"limit": "2", "page": "2"})
    assert paged.status_code == 200 and "第 2 / 2 页" in paged.text
    assert "共 4 条" in paged.text and "page=1" in paged.text
    filtered_page = client.get("/console/tasks", params={"status": "failed", "limit": "1"})
    assert "第 1 / 2 页" in filtered_page.text and "page=2" in filtered_page.text
    assert "status=failed" in filtered_page.text

    # Single retry: failed -> pending with audit; succeeded task rejected.
    retry = client.post(f"/console/tasks/{ids['failed2']}/retry", headers=ORIGIN,
                        follow_redirects=False)
    assert retry.status_code == 303 and "message=" in retry.headers["location"]
    with app.state.session_factory() as db:
        row = db.get(SchedulerTask, ids["failed2"])
        assert row.status == "pending" and row.attempts == 0 and row.alert_flag is False
        assert row.last_error is None
        audits = db.query(RuntimeAuditLog).filter_by(
            action="scheduler_task.retry", object_id=str(ids["failed2"]),
        ).all()
        assert len(audits) == 1 and audits[0].after_json["status"] == "pending"
        assert audits[0].before_json["status"] == "failed"
    rejected = client.post(f"/console/tasks/{ids['succeeded']}/retry", headers=ORIGIN,
                           follow_redirects=False)
    assert rejected.status_code == 303 and "error=" in rejected.headers["location"]
    missing = client.post("/console/tasks/99999/retry", headers=ORIGIN, follow_redirects=False)
    assert missing.status_code == 303 and "error=" in missing.headers["location"]

    # Batch retry: partial failure reports counts and isolates errors.
    batch = client.post(
        "/console/tasks/retry-batch",
        data={"task_ids": [str(ids["dead"]), str(ids["succeeded"]), str(ids["failed2"])]},
        headers=ORIGIN, follow_redirects=False,
    )
    assert batch.status_code == 303
    loc = unquote(batch.headers["location"])
    assert "批量重试：成功 1 条，失败 2 条" in loc
    with app.state.session_factory() as db:
        dead = db.get(SchedulerTask, ids["dead"])
        assert dead.status == "pending" and dead.attempts == 0
        assert db.query(RuntimeAuditLog).filter_by(action="scheduler_task.retry").count() == 2

    # Fresh failed tasks all succeed in one batch.
    with app.state.session_factory() as db:
        extra = []
        for n in (1, 2):
            row = SchedulerTask(
                tenant_id=tid_a, task_type="automation", dedupe_key=f"ux:extra:{n}",
                status="failed", attempts=2, max_attempts=3, alert_flag=False,
                available_at=utcnow(), payload_summary={},
            )
            db.add(row)
            extra.append(row)
        db.commit()
        extra_ids = [row.id for row in extra]
    ok_batch = client.post(
        "/console/tasks/retry-batch",
        data={"task_ids": ",".join(str(i) for i in extra_ids)},
        headers=ORIGIN, follow_redirects=False,
    )
    assert ok_batch.status_code == 303
    assert "批量重试完成：成功 2 条" in unquote(ok_batch.headers["location"])
    empty = client.post("/console/tasks/retry-batch", data={}, headers=ORIGIN,
                        follow_redirects=False)
    assert empty.status_code == 303 and "error=" in empty.headers["location"]
    too_many = client.post(
        "/console/tasks/retry-batch",
        data={"task_ids": ",".join(str(i) for i in range(1, 52))},
        headers=ORIGIN, follow_redirects=False,
    )
    assert too_many.status_code == 303 and "error=" in too_many.headers["location"]


def test_tasks_and_diagnostics_api_helper_endpoints(app, client):
    tid_a, tid_b, ids = _seed_tenants_and_tasks(app)
    _add_user(app, "ux-api-tenant", "tenant_admin", tenant_id=tid_a)

    with TestClient(app) as anon:
        assert anon.get("/admin/api/v1/ops/diagnostics").status_code == 401
        assert anon.post("/admin/api/v1/scheduler-tasks/retry-batch",
                         json={"task_ids": [ids["failed"]]}).status_code == 401

    _api_login(client)
    listed = client.get("/admin/api/v1/scheduler-tasks", params={
        "date_from": "2026-03-10", "date_to": "2026-03-10",
    })
    assert listed.status_code == 200, listed.text
    assert [item["id"] for item in listed.json()["data"]["items"]] == [ids["dead"]]
    batch = client.post("/admin/api/v1/scheduler-tasks/retry-batch", json={
        "task_ids": [ids["dead"], ids["succeeded"]],
    })
    assert batch.status_code == 200, batch.text
    data = batch.json()["data"]
    assert data["requested"] == 2 and data["succeeded"] == 1 and data["failed"] == 1
    assert [r["task_id"] for r in data["results"] if r["ok"]] == [ids["dead"]]
    too_many = client.post("/admin/api/v1/scheduler-tasks/retry-batch", json={
        "task_ids": list(range(1, 52)),
    })
    assert too_many.status_code == 422

    diag = client.get("/admin/api/v1/ops/diagnostics")
    assert diag.status_code == 200, diag.text
    body = diag.json()["data"]
    assert body["database"]["ok"] is True and body["database"]["backend"] == "sqlite"
    assert body["versions"]["app"] == app_package.__version__
    assert body["scheduler"]["queue"]["total"] == 4
    assert body["scheduler"]["queue"]["alert"] == 1
    assert body["scheduler"]["jobs"]["failed"] == 1
    assert any(f["key"] == "notifications" for f in body["features"]["items"])
    assert body["backups"]["control_plane"]["exists"] is False
    assert body["backups"]["control_plane"]["missing"] is True
    callbacks = body["callbacks"]
    assert callbacks["base"]
    assert callbacks["urls"]["dingtalk"] == callbacks["base"] + "/api/v1/platform/dingtalk/callback"

    with TestClient(app) as non_admin:
        _api_login(non_admin, "ux-api-tenant", "UserPass123")
        assert non_admin.get("/admin/api/v1/ops/diagnostics").status_code == 403
        assert non_admin.post("/admin/api/v1/scheduler-tasks/retry-batch",
                              json={"task_ids": [ids["failed"]]}).status_code == 403


def test_diagnostics_page_data_permissions_and_degradation(app, client, monkeypatch):
    tid_a, _tid_b, _ids = _seed_tenants_and_tasks(app)
    _add_user(app, "ux-diag-tenant", "tenant_admin", tenant_id=tid_a)
    settings = app.state.settings
    backup_dir = settings.control_plane_backup_dir
    os.makedirs(backup_dir, exist_ok=True)
    backup_file = os.path.join(backup_dir, "runtime-20260310T100000000000Z.db")
    with open(backup_file, "wb") as fh:
        fh.write(b"sqlite-backup")

    denied = client.get("/console/diagnostics", follow_redirects=False)
    assert denied.status_code == 303 and denied.headers["location"] == "/console/login"
    with TestClient(app) as non_admin:
        _console_login(non_admin, "ux-diag-tenant", "UserPass123")
        resp = non_admin.get("/console/diagnostics", follow_redirects=False)
        assert resp.status_code == 303 and "/console/audit" in resp.headers["location"]
        assert "仅平台管理员" in unquote(resp.headers["location"])

    _console_login(client)
    page = client.get("/console/diagnostics")
    assert page.status_code == 200, page.text
    text = page.text
    for expected in ("系统健康诊断", "数据库", "连接正常", "sqlite",
                     app_package.__version__, "调度器", "运行时功能开关",
                     "通知渠道健康摘要", "备份状态", "runtime-20260310T100000000000Z.db",
                     "待处理"):
        assert expected in text, expected

    # Partial failure degrades only the failing sections, page stays 200.
    def boom(self):
        raise RuntimeError("feature table unavailable")

    def db_boom(db, cfg):
        raise RuntimeError("diagnostics db probe failed")

    monkeypatch.setattr(RuntimeSwitchService, "list_status", boom)
    monkeypatch.setattr(diagnostics_module, "_database_section", db_boom)
    degraded = client.get("/console/diagnostics")
    assert degraded.status_code == 200, degraded.text
    dtext = degraded.text
    assert "降级" in dtext and "diagnostics db probe failed" in dtext
    assert "feature table unavailable" in dtext
    assert app_package.__version__ in dtext and "调度器" in dtext
    assert "数据库" in dtext and "连接失败" in dtext

    # Async channel section raising still keeps page and API alive.
    async def channels_boom(*args, **kwargs):
        raise RuntimeError("channel scan failed")

    monkeypatch.setattr(diagnostics_module, "_channels_section", channels_boom)
    degraded2 = client.get("/console/diagnostics")
    assert degraded2.status_code == 200 and "channel scan failed" in degraded2.text


def test_i18n_switch_and_mobile_css(app, client):
    with TestClient(app) as anon:
        zh_login = anon.get("/console/login")
        assert zh_login.status_code == 200
        assert "lang=\"zh-CN\"" in zh_login.text and "登录" in zh_login.text
        assert "用户名" in zh_login.text and "?lang=en" in zh_login.text
        en_login = anon.get("/console/login?lang=en")
        assert en_login.status_code == 200
        assert 'lang="en"' in en_login.text and "Sign in" in en_login.text
        assert "Username" in en_login.text and "Password" in en_login.text
        assert "lang=zh" in en_login.text and "@media (max-width: 760px)" in en_login.text
        bad = anon.post("/console/login?lang=fr", data={"username": "x", "password": "y"},
                        follow_redirects=False)
        assert bad.status_code in (400, 401)

    _console_login(client)
    zh_home = client.get("/console/")
    assert zh_home.status_code == 200
    for expected in ("概览", "任务中心", "系统诊断", "平台管理员", "退出",
                     "/console/tasks", "/console/diagnostics", "?lang=en"):
        assert expected in zh_home.text, expected
    en_home = client.get("/console/?lang=en")
    assert en_home.status_code == 200
    for expected in ("Overview", "Task Center", "Diagnostics", "Platform Admin", "Sign out",
                     "/console/tasks?lang=en", "/console/diagnostics?lang=en"):
        assert expected in en_home.text, expected
    assert ">Overview</a>" in en_home.text and ">概览</a>" not in en_home.text
    assert ">Task Center</a>" in en_home.text and ">任务中心</a>" not in en_home.text

    zh_tasks = client.get("/console/tasks")
    assert "任务与告警中心" in zh_tasks.text and "批量重试选中任务" in zh_tasks.text
    en_tasks = client.get("/console/tasks?lang=en&status=dead")
    assert en_tasks.status_code == 200
    for expected in ("Task &amp; Alert Center", "Alert Summary", "Retry selected",
                     "Status", "Created from", "lang=zh"):
        assert expected in en_tasks.text, expected
    assert "status=dead" in en_tasks.text and "任务与告警中心" not in en_tasks.text

    en_diag = client.get("/console/diagnostics?lang=en")
    assert en_diag.status_code == 200
    for expected in ("System Health Diagnostics", "Database", "Versions",
                     "Scheduler", "Runtime Feature Switches",
                     "Notification Channel Health Summary", "Backup Status"):
        assert expected in en_diag.text, expected

    # Mobile rules live in a max-width media query, desktop declarations untouched.
    css = zh_home.text
    media = css[css.index("@media (max-width: 760px)"):]
    assert "overflow-x:auto" in media and "min-width:560px" in media
    assert "form.inline { flex-direction:column" in media
    assert "min-height:40px" in media
    desktop = css[:css.index("@media (max-width: 760px)")]
    assert ".topbar { display:flex" in desktop and "max-width:1120px" in desktop


def test_channels_selected_outbox_batch_replay(app, client, tmp_path):
    with TestClient(app) as api:
        _api_login(api)
        tenant = _create_tenant_api(api, "ux-outbox")
        tid = tenant["id"]
        _publish_and_install(api, tid, write_pack(tmp_path / "pack"))
    # Seed outbox records directly (2 failed selected, 1 left failed).
    ids = _seed_outbox(app, tid, [
        _failed_record("ux-out-1"), _failed_record("ux-out-2"), _failed_record("ux-out-3"),
    ])
    calls: list[str] = []
    original_send = NotificationService._send

    async def counted_send(self, fields, now_dt):
        calls.append(str(fields.get("dedupe_key")))
        return await original_send(self, fields, now_dt)

    NotificationService._send = counted_send
    try:
        _console_login(client)
        page = client.get("/console/channels", params={"tenant_id": tid, "status": "failed"})
        assert page.status_code == 200, page.text
        assert 'id="outbox-batch-form"' in page.text
        for rid in ids:
            assert f'name="record_ids" value="{rid}" form="outbox-batch-form"' in page.text
        assert "仅重放所选" in page.text

        # Select two of three records via console form.
        batch = client.post(
            f"/console/channels/{tid}/outbox/replay-failed",
            data={"record_ids": [ids[0], ids[2]], "limit": "10"},
            headers=ORIGIN, follow_redirects=False,
        )
        assert batch.status_code == 303, batch.text
        assert "成功 2 条" in unquote(batch.headers["location"])
        assert sorted(calls) == ["ux-out-1", "ux-out-3"]
        with app.state.session_factory() as db:
            assert db.query(RuntimeAuditLog).filter_by(
                action="notification.replay", tenant_id=tid).count() == 2

        # API selects the remaining record explicitly.
        with TestClient(app) as api2:
            _api_login(api2)
            resp = api2.post(
                f"/admin/api/v1/tenants/{tid}/notification-outbox/replay-failed",
                json={"record_ids": [ids[1]]}, headers=ORIGIN,
            )
            assert resp.status_code == 200, resp.text
            data = resp.json()["data"]
            assert data["attempted"] == 1 and data["succeeded"] == 1 and data["selected"] == 1
            assert calls[-1] == "ux-out-2"
            bad = api2.post(
                f"/admin/api/v1/tenants/{tid}/notification-outbox/replay-failed",
                json={"record_ids": [f"r{i}" for i in range(101)]}, headers=ORIGIN,
            )
            assert bad.status_code == 422
    finally:
        NotificationService._send = original_send
