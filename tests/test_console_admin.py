"""Console admin tests: audit query, platform credentials, jobs, tenant agent runs."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app.adapters.base import AdapterContext, TableRef
from app.adapters.memory import MemoryAdapter
from app.adapters.registry import get_adapter, reset_adapters
from app.audit import write_runtime_audit
from app.config import Settings
from app.db import utcnow
from app.main import create_app
from app.models import (
    ConsoleUser, JobRunState, PackInstalledAsset, PlatformCredential, RuntimeAuditLog,
)
from app.security import hash_password
from test_manifest import write_pack

AUDIT_KEYS = {
    "id", "tenant_id", "actor_type", "actor_id", "action", "object_type",
    "object_id", "before_json", "after_json", "request_id", "pack_id",
    "pack_version", "result", "reason", "created_at",
}
AGENT_RUN_KEYS = {
    "record_id", "agent_code", "trigger_type", "trigger_source", "model",
    "prompt_version", "status", "report_type", "error", "token_input",
    "token_output", "cost", "feedback_type", "feedback_note", "started_at",
    "finished_at", "input_summary", "output_json",
}


@pytest.fixture
def settings(tmp_path):
    return Settings(
        database_url=f"sqlite:///{tmp_path}/console_admin.db",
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


def _console_login(client: TestClient, username: str = "admin", password: str = "AdminPass123") -> None:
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


# ---------------------------------------------------------------- auth


def test_console_admin_endpoints_require_auth(app):
    with TestClient(app) as anon:
        cases = [
            ("get", "/admin/api/v1/audit-logs", {}),
            ("get", "/admin/api/v1/platform-credentials", {}),
            ("post", "/admin/api/v1/platform-credentials", {
                "json": {"platform": "dingtalk", "credential_key": "k1", "secret_ref": "env:K1"},
            }),
            ("put", "/admin/api/v1/platform-credentials/1", {"json": {"status": "revoked"}}),
            ("delete", "/admin/api/v1/platform-credentials/1", {}),
            ("get", "/admin/api/v1/jobs", {}),
            ("post", "/admin/api/v1/jobs/1/retry", {}),
            ("get", "/admin/api/v1/tenants/1/agent-runs", {}),
        ]
        for method, path, kwargs in cases:
            resp = getattr(anon, method)(path, **kwargs)
            assert resp.status_code == 401, (method, path, resp.text)
            assert resp.json()["code"] == "UNAUTHORIZED"
        for path in (
            "/console/audit", "/console/credentials", "/console/jobs",
            "/console/tenants/1/agent-runs",
        ):
            resp = anon.get(path, follow_redirects=False)
            assert resp.status_code == 303, (path, resp.text)
            assert resp.headers["location"] == "/console/login"


# ---------------------------------------------------------------- audit


def test_audit_logs_scoping_filters_pagination_and_scrubbing(app, client):
    _login(client)
    tid_a = _create_tenant(client, "aud-a")["id"]
    tid_b = _create_tenant(client, "aud-b")["id"]
    _add_user(app, "admin-aud-a", "tenant_admin", tenant_id=tid_a)

    with app.state.session_factory() as db:
        old = write_runtime_audit(
            db, action="legacy.action", object_type="legacy", object_id="1",
            tenant_id=tid_a, actor_id="old-user", result="failed",
            before={"password": "hunter2", "nested": {"secret_ref": "env:LEAK", "token": "tok-123"}},
            after={"secret": "s3cr3t", "ok": True}, reason="legacy reason",
        )
        recent1 = write_runtime_audit(
            db, action="tenant.pack.install", object_type="pack_operation_record",
            object_id="42", tenant_id=tid_a, actor_id="alice", result="ok",
            before={"pack_id": "TEST"}, after={"status": "succeeded"},
        )
        recent2 = write_runtime_audit(
            db, action="tenant.pack.install", object_type="pack_operation_record",
            object_id="43", tenant_id=tid_b, actor_id="bob", result="ok",
            before={"pack_id": "TEST"}, after={"status": "succeeded"},
        )
        old.created_at = datetime(2020, 1, 1, 8, 0, tzinfo=timezone.utc)
        recent1.created_at = datetime(2026, 1, 1, 8, 0, tzinfo=timezone.utc)
        recent2.created_at = datetime(2026, 1, 2, 8, 0, tzinfo=timezone.utc)
        db.commit()
        old_id, recent1_id, recent2_id = old.id, recent1.id, recent2.id

    # platform admin sees all; keys are fixed, secrets scrubbed
    resp = client.get("/admin/api/v1/audit-logs")
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert set(data.keys()) == {"items", "total", "limit", "offset"}
    assert data["limit"] == 100 and data["offset"] == 0
    assert data["total"] >= 3
    assert all(set(item.keys()) == AUDIT_KEYS for item in data["items"])
    raw_text = resp.text
    for secret in ("hunter2", "tok-123", "s3cr3t", "env:LEAK"):
        assert secret not in raw_text
    del data

    legacy = client.get("/admin/api/v1/audit-logs", params={"action": "legacy.action"}).json()["data"]
    assert legacy["total"] == 1
    row = legacy["items"][0]
    assert row["id"] == old_id
    assert row["before_json"]["password"] == "***"
    assert row["before_json"]["nested"]["secret_ref"] == "***"
    assert row["before_json"]["nested"]["token"] == "***"
    assert row["after_json"]["secret"] == "***"
    assert row["after_json"]["ok"] is True

    # filters
    by_action = client.get(
        "/admin/api/v1/audit-logs", params={"action": "tenant.pack.install"},
    ).json()["data"]
    assert by_action["total"] == 2
    assert [i["id"] for i in by_action["items"]] == [recent2_id, recent1_id]
    by_tenant = client.get(
        "/admin/api/v1/audit-logs",
        params={"action": "tenant.pack.install", "tenant_id": tid_a},
    ).json()["data"]
    assert [i["id"] for i in by_tenant["items"]] == [recent1_id]
    assert client.get(
        "/admin/api/v1/audit-logs", params={"result": "failed"},
    ).json()["data"]["items"][0]["id"] == old_id
    assert client.get(
        "/admin/api/v1/audit-logs", params={"object_type": "legacy"},
    ).json()["data"]["items"][0]["id"] == old_id
    assert client.get(
        "/admin/api/v1/audit-logs", params={"object_id": "43"},
    ).json()["data"]["items"][0]["id"] == recent2_id
    assert client.get(
        "/admin/api/v1/audit-logs", params={"actor_id": "bob"},
    ).json()["data"]["items"][0]["id"] == recent2_id
    by_tenant_b = client.get(
        "/admin/api/v1/audit-logs",
        params={"action": "tenant.pack.install", "tenant_id": tid_b},
    ).json()["data"]
    assert [i["id"] for i in by_tenant_b["items"]] == [recent2_id]

    # date filters (date-only date_to is inclusive of the whole UTC day)
    assert client.get(
        "/admin/api/v1/audit-logs",
        params={"action": "tenant.pack.install", "date_from": "2025-12-31"},
    ).json()["data"]["total"] == 2
    dt_to = client.get(
        "/admin/api/v1/audit-logs",
        params={"action": "legacy.action", "date_to": "2020-12-31"},
    ).json()["data"]
    assert [i["id"] for i in dt_to["items"]] == [old_id]
    dt_from = client.get(
        "/admin/api/v1/audit-logs",
        params={"action": "tenant.pack.install", "date_from": "2026-01-02T00:00:00Z"},
    ).json()["data"]
    assert [i["id"] for i in dt_from["items"]] == [recent2_id]
    for bad in ({"date_from": "bad-date"}, {"date_to": "2026-13-99"}):
        resp = client.get("/admin/api/v1/audit-logs", params=bad)
        assert resp.status_code == 422
        assert resp.json()["code"] == "VALIDATION_ERROR"

    # pagination
    page1 = client.get(
        "/admin/api/v1/audit-logs",
        params={"action": "tenant.pack.install", "limit": 1, "offset": 0},
    ).json()["data"]
    assert page1["total"] == 2 and page1["limit"] == 1 and page1["offset"] == 0
    assert [i["id"] for i in page1["items"]] == [recent2_id]
    page2 = client.get(
        "/admin/api/v1/audit-logs",
        params={"action": "tenant.pack.install", "limit": 1, "offset": 1},
    ).json()["data"]
    assert [i["id"] for i in page2["items"]] == [recent1_id]
    for bad in ({"limit": 0}, {"limit": 501}, {"offset": -1}):
        resp = client.get("/admin/api/v1/audit-logs", params=bad)
        assert resp.status_code == 422
        assert resp.json()["code"] == "VALIDATION_ERROR"

    # tenant_owner scoping
    with TestClient(app) as owner:
        _login(owner, "owner-aud-a", "OwnerPass123")
        own = owner.get("/admin/api/v1/audit-logs")
        assert own.status_code == 200
        own_items = own.json()["data"]["items"]
        assert own_items and all(i["tenant_id"] == tid_a for i in own_items)
        own_ids = {i["id"] for i in own_items}
        assert old_id in own_ids and recent1_id in own_ids
        assert recent2_id not in own_ids
        cross = owner.get("/admin/api/v1/audit-logs", params={"tenant_id": tid_b})
        assert cross.status_code == 403
        assert cross.json()["code"] == "FORBIDDEN"
        same = owner.get("/admin/api/v1/audit-logs", params={"tenant_id": tid_a})
        assert same.status_code == 200

    # tenant_admin scoping
    with TestClient(app) as admin_a:
        _login(admin_a, "admin-aud-a", "UserPass123")
        own = admin_a.get("/admin/api/v1/audit-logs", params={"action": "legacy.action"})
        assert own.status_code == 200
        assert own.json()["data"]["total"] == 1
        cross = admin_a.get("/admin/api/v1/audit-logs", params={"tenant_id": tid_b})
        assert cross.status_code == 403


# ---------------------------------------------------------------- credentials


def test_platform_credentials_crud_validation_and_audit(app, client):
    _login(client)
    tid = _create_tenant(client, "cred")["id"]
    _add_user(app, "admin-cred", "tenant_admin", tenant_id=tid)

    with TestClient(app) as tenant_admin:
        _login(tenant_admin, "admin-cred", "UserPass123")
        denied = tenant_admin.get("/admin/api/v1/platform-credentials")
        assert denied.status_code == 403
        denied = tenant_admin.post("/admin/api/v1/platform-credentials", json={
            "platform": "dingtalk", "credential_key": "k1", "secret_ref": "env:K1",
        })
        assert denied.status_code == 403
        assert denied.json()["code"] == "FORBIDDEN"
        assert tenant_admin.put(
            "/admin/api/v1/platform-credentials/1", json={"status": "revoked"},
        ).status_code == 403
        assert tenant_admin.delete("/admin/api/v1/platform-credentials/1").status_code == 403

    base = {
        "platform": "dingtalk", "credential_key": "app.key-1",
        "secret_ref": "env:DINGTALK_APP_KEY", "scope": {"region": "cn"}, "tenant_id": tid,
    }
    created = client.post("/admin/api/v1/platform-credentials", json=base)
    assert created.status_code == 200, created.text
    data = created.json()["data"]
    cid = data["id"]
    assert data["secret_ref"] == "env:DINGTALK_APP_KEY"
    assert data["scope"] == {"region": "cn"}
    assert data["status"] == "active"
    assert data["tenant_id"] == tid
    assert data["platform"] == "dingtalk"
    assert "password" not in data

    dup = client.post("/admin/api/v1/platform-credentials", json=base)
    assert dup.status_code == 409
    assert dup.json()["code"] == "CONFLICT"
    global_body = dict(base, tenant_id=None, credential_key="global.key")
    global_created = client.post("/admin/api/v1/platform-credentials", json=global_body)
    assert global_created.status_code == 200, global_created.text
    global_id = global_created.json()["data"]["id"]
    assert client.post(
        "/admin/api/v1/platform-credentials", json=global_body,
    ).status_code == 409

    bad_bodies = [
        dict(base, platform="slack"),
        dict(base, credential_key="1bad"),
        dict(base, credential_key="a"),
        dict(base, credential_key="bad key"),
        dict(base, secret_ref="sk-live-plaintext"),
        dict(base, secret_ref="plain:abc"),
        dict(base, secret_ref="env:" + "x" * 201),
        dict(base, status="disabled"),
        dict(base, scope=[1, 2]),
    ]
    for bad in bad_bodies:
        resp = client.post("/admin/api/v1/platform-credentials", json=bad)
        assert resp.status_code == 422, (bad, resp.text)
    missing_tenant = client.post(
        "/admin/api/v1/platform-credentials",
        json=dict(base, tenant_id=99999, credential_key="missing.t"),
    )
    assert missing_tenant.status_code == 404

    listed = client.get("/admin/api/v1/platform-credentials")
    assert listed.status_code == 200
    assert {cid, global_id} <= {c["id"] for c in listed.json()["data"]}
    by_tenant = client.get(
        "/admin/api/v1/platform-credentials", params={"tenant_id": tid},
    ).json()["data"]
    assert [c["id"] for c in by_tenant] == [cid]
    assert client.get(
        "/admin/api/v1/platform-credentials", params={"platform": "wecom"},
    ).json()["data"] == []
    assert client.get(
        "/admin/api/v1/platform-credentials", params={"platform": "slack"},
    ).status_code == 422
    assert client.get(
        "/admin/api/v1/platform-credentials", params={"status": "bad"},
    ).status_code == 422

    updated = client.put(
        f"/admin/api/v1/platform-credentials/{cid}",
        json={"secret_ref": "vault:secret/data/dingtalk", "status": "revoked"},
    )
    assert updated.status_code == 200, updated.text
    ud = updated.json()["data"]
    assert ud["secret_ref"] == "vault:secret/data/dingtalk"
    assert ud["status"] == "revoked"
    assert ud["scope"] == {"region": "cn"}
    upd2 = client.put(f"/admin/api/v1/platform-credentials/{cid}", json={"scope": {"region": "us"}})
    assert upd2.json()["data"]["scope"] == {"region": "us"}
    upd3 = client.put(f"/admin/api/v1/platform-credentials/{cid}", json={"scope": None})
    assert upd3.json()["data"]["scope"] is None
    for bad_body in (
        {"secret_ref": "plain-secret"}, {"secret_ref": None}, {"status": "nope"},
        {"scope": [1]}, {}, {"tenant_id": 1},
    ):
        resp = client.put(f"/admin/api/v1/platform-credentials/{cid}", json=bad_body)
        assert resp.status_code == 422, (bad_body, resp.text)
    assert client.put(
        "/admin/api/v1/platform-credentials/99999", json={"status": "revoked"},
    ).status_code == 404

    assert client.delete(f"/admin/api/v1/platform-credentials/{cid}").status_code == 409
    assert client.delete(f"/admin/api/v1/platform-credentials/{cid}?confirm=true").status_code == 409
    deleted = client.delete(f"/admin/api/v1/platform-credentials/{cid}",
                            params={"confirm": "true", "confirm_text": str(cid)})
    assert deleted.status_code == 200
    assert deleted.json()["data"]["deleted"] is True
    assert client.delete(f"/admin/api/v1/platform-credentials/{cid}",
                         params={"confirm": "true", "confirm_text": str(cid)}).status_code == 404
    assert client.delete("/admin/api/v1/platform-credentials/99999",
                         params={"confirm": "true", "confirm_text": "99999"}).status_code == 404
    listed_after = client.get("/admin/api/v1/platform-credentials").json()["data"]
    assert cid not in {c["id"] for c in listed_after}
    assert global_id in {c["id"] for c in listed_after}

    # audit rows scrub secret_ref and never store the raw reference
    with app.state.session_factory() as db:
        rows = db.query(RuntimeAuditLog).filter(
            RuntimeAuditLog.action.like("platform_credential.%"),
        ).all()
        assert {"platform_credential.create", "platform_credential.update",
                "platform_credential.delete"} <= {r.action for r in rows}
        dumped = json.dumps([
            {"before": r.before_json, "after": r.after_json, "reason": r.reason}
            for r in rows
        ], ensure_ascii=False)
        for ref in (
            "env:DINGTALK_APP_KEY", "vault:secret/data/dingtalk",
            "env:" + "x" * 201, "sk-live-plaintext",
        ):
            assert ref not in dumped
        create_rows = [
            r for r in rows
            if r.action == "platform_credential.create" and r.object_id == str(cid)
        ]
        assert len(create_rows) == 1
        create_row = create_rows[0]
        assert create_row.after_json["secret_ref"] == "***"
        assert create_row.after_json["credential_key"] == "app.key-1"
        assert create_row.reason == "dingtalk:app.key-1"
        assert create_row.tenant_id == tid
        assert create_row.actor_id == "admin"
        update_rows = [
            r for r in rows
            if r.action == "platform_credential.update" and r.object_id == str(cid)
        ]
        assert update_rows and all(r.after_json["secret_ref"] == "***" for r in update_rows)
        delete_rows = [
            r for r in rows
            if r.action == "platform_credential.delete" and r.object_id == str(cid)
        ]
        assert len(delete_rows) == 1
        assert delete_rows[0].before_json["secret_ref"] == "***"


# ---------------------------------------------------------------- jobs


def test_jobs_list_scoping_filters_stale_and_retry(app, client):
    _login(client)
    tid_a = _create_tenant(client, "job-a")["id"]
    tid_b = _create_tenant(client, "job-b")["id"]
    _add_user(app, "admin-job-a", "tenant_admin", tenant_id=tid_a)
    now = utcnow()
    with app.state.session_factory() as db:
        failed = JobRunState(
            job_key="sync", run_id="run-failed", tenant_id=tid_a, status="failed",
            retries=2, error="boom", alert_flag=True,
        )
        stale = JobRunState(
            job_key="sync", run_id="run-stale", tenant_id=tid_a, status="running",
            alert_flag=True, lock_owner="w1", lock_expires_at=now - timedelta(minutes=5),
        )
        fresh = JobRunState(
            job_key="sync", run_id="run-fresh", tenant_id=tid_a, status="running",
            lock_owner="w2", lock_expires_at=now + timedelta(minutes=10),
        )
        dead = JobRunState(
            job_key="report", run_id="run-dead", tenant_id=tid_b, status="dead",
            retries=3, error="fatal",
        )
        global_job = JobRunState(
            job_key="global", run_id="run-global", tenant_id=None, status="succeeded",
        )
        db.add_all([failed, stale, fresh, dead, global_job])
        db.commit()
        ids = {
            "failed": failed.id, "stale": stale.id, "fresh": fresh.id,
            "dead": dead.id, "ok": global_job.id,
        }

    resp = client.get("/admin/api/v1/jobs")
    assert resp.status_code == 200, resp.text
    body = resp.json()["data"]
    items = {j["id"]: j for j in body["items"]}
    assert set(ids.values()) <= set(items)
    assert body["total"] >= 5
    assert items[ids["stale"]]["stale"] is True
    assert items[ids["fresh"]]["stale"] is False
    assert items[ids["failed"]]["stale"] is False
    assert items[ids["failed"]]["alert_flag"] is True
    assert items[ids["failed"]]["retries"] == 2

    running = client.get("/admin/api/v1/jobs", params={"status": "running"}).json()["data"]
    assert {j["status"] for j in running["items"]} == {"running"}
    assert {ids["stale"], ids["fresh"]} <= {j["id"] for j in running["items"]}
    alerted = client.get("/admin/api/v1/jobs", params={"alert_flag": "true"}).json()["data"]
    assert all(j["alert_flag"] is True for j in alerted["items"])
    assert {ids["failed"], ids["stale"]} <= {j["id"] for j in alerted["items"]}
    assert ids["fresh"] not in {j["id"] for j in alerted["items"]}
    not_alerted = client.get("/admin/api/v1/jobs", params={"alert_flag": "false"}).json()["data"]
    assert all(j["alert_flag"] is False for j in not_alerted["items"])
    by_key = client.get("/admin/api/v1/jobs", params={"job_key": "report"}).json()["data"]
    assert [j["id"] for j in by_key["items"]] == [ids["dead"]]
    by_tenant = client.get("/admin/api/v1/jobs", params={"tenant_id": tid_a}).json()["data"]
    assert all(j["tenant_id"] == tid_a for j in by_tenant["items"])
    assert {ids["failed"], ids["stale"], ids["fresh"]} <= {j["id"] for j in by_tenant["items"]}
    limited = client.get("/admin/api/v1/jobs", params={"limit": 2}).json()["data"]
    assert len(limited["items"]) == 2 and limited["total"] >= 5
    for params in ({"status": "bogus"}, {"limit": 0}, {"limit": 201}):
        bad = client.get("/admin/api/v1/jobs", params=params)
        assert bad.status_code == 422, (params, bad.text)
        assert bad.json()["code"] == "VALIDATION_ERROR"

    # tenant scoping
    with TestClient(app) as owner:
        _login(owner, "owner-job-a", "OwnerPass123")
        own = owner.get("/admin/api/v1/jobs")
        assert own.status_code == 200
        assert all(j["tenant_id"] == tid_a for j in own.json()["data"]["items"])
        assert ids["dead"] not in {j["id"] for j in own.json()["data"]["items"]}
        cross = owner.get("/admin/api/v1/jobs", params={"tenant_id": tid_b})
        assert cross.status_code == 403 and cross.json()["code"] == "FORBIDDEN"
        denied = owner.post(f"/admin/api/v1/jobs/{ids['failed']}/retry")
        assert denied.status_code == 403
    with TestClient(app) as admin_a:
        _login(admin_a, "admin-job-a", "UserPass123")
        own = admin_a.get("/admin/api/v1/jobs")
        assert own.status_code == 200
        assert all(j["tenant_id"] == tid_a for j in own.json()["data"]["items"])
        assert admin_a.get(
            "/admin/api/v1/jobs", params={"tenant_id": tid_b},
        ).status_code == 403
        assert admin_a.post(f"/admin/api/v1/jobs/{ids['failed']}/retry").status_code == 403

    # retry failed / dead
    retried = client.post(f"/admin/api/v1/jobs/{ids['failed']}/retry")
    assert retried.status_code == 200, retried.text
    rd = retried.json()["data"]
    assert rd["status"] == "pending"
    assert rd["retries"] == 0 and rd["error"] is None
    assert rd["lock_owner"] is None and rd["lock_expires_at"] is None
    assert rd["alert_flag"] is False and rd["stale"] is False
    with app.state.session_factory() as db:
        row = db.get(JobRunState, ids["failed"])
        assert row.status == "pending" and row.retries == 0
        assert row.error is None and row.alert_flag is False
    dead_retry = client.post(f"/admin/api/v1/jobs/{ids['dead']}/retry")
    assert dead_retry.status_code == 200
    assert dead_retry.json()["data"]["status"] == "pending"
    for jid in (ids["stale"], ids["fresh"], ids["ok"]):
        conflict = client.post(f"/admin/api/v1/jobs/{jid}/retry")
        assert conflict.status_code == 409, (jid, conflict.text)
        assert conflict.json()["code"] == "CONFLICT"
    assert client.post("/admin/api/v1/jobs/99999/retry").status_code == 404

    with app.state.session_factory() as db:
        rows = db.query(RuntimeAuditLog).filter_by(action="job.retry").all()
        assert len(rows) == 2
        by_obj = {r.object_id: r for r in rows}
        row = by_obj[str(ids["failed"])]
        assert row.tenant_id == tid_a
        assert row.actor_id == "admin"
        assert row.before_json["status"] == "failed"
        assert row.after_json["status"] == "pending"
        assert row.reason == "sync"


# ---------------------------------------------------------------- agent runs


def test_agent_runs_api_scoping_filters_and_platform_error(app, client, tmp_path):
    _login(client)
    _publish(client, write_pack(tmp_path / "pack"))
    tid_a = _create_tenant(client, "ar-a")["id"]
    tid_b = _create_tenant(client, "ar-b")["id"]
    _install(client, tid_a)
    _add_user(app, "admin-ar-a", "tenant_admin", tenant_id=tid_a)

    with app.state.session_factory() as db:
        asset = db.query(PackInstalledAsset).filter_by(
            tenant_id=tid_a, asset_type="table", asset_key="base_agent_run", status="active",
        ).one()
        ref_data = dict(asset.platform_ref)
    adapter = get_adapter("dingtalk")
    ctx = AdapterContext(tenant_id=tid_a, platform="dingtalk")
    table_ref = TableRef(table_id=ref_data["table_id"], name=ref_data["name"], key=ref_data["key"])
    records = [
        {
            "agent_code": "G1", "trigger_type": "schedule", "trigger_source": "cron",
            "model": "m1", "prompt_version": "v1", "status": "succeeded",
            "report_type": "daily", "error": None, "token_input": 10, "token_output": 20,
            "cost": 0.5, "feedback_type": "like", "feedback_note": "good",
            "started_at": "2026-01-01T10:00:00", "finished_at": "2026-01-01T10:01:00",
            "input_summary": "sum1", "output_json": '{"a": 1}',
        },
        {
            "agent_code": "G1", "trigger_type": "event", "trigger_source": "record.created",
            "model": "m1", "prompt_version": "v1", "status": "failed",
            "report_type": "daily", "error": "LLM_TIMEOUT", "token_input": 5,
            "token_output": 0, "cost": 0.0, "feedback_type": None, "feedback_note": None,
            "started_at": "2026-01-02T10:00:00", "finished_at": "2026-01-02T10:00:05",
            "input_summary": "sum2", "output_json": None,
        },
        {
            "agent_code": "G2", "trigger_type": "manual", "trigger_source": "api",
            "model": "m2", "prompt_version": "v2", "status": "succeeded",
            "report_type": "weekly", "error": None, "token_input": 7, "token_output": 3,
            "cost": 0.1, "feedback_type": None, "feedback_note": None,
            "started_at": "2026-01-03T10:00:00", "finished_at": "2026-01-03T10:00:02",
            "input_summary": "sum3", "output_json": '{"b": 2}',
        },
    ]
    created_ids = [
        str(asyncio.run(adapter.create_record(ctx, table_ref, fields)).id)
        for fields in records
    ]

    resp = client.get(f"/admin/api/v1/tenants/{tid_a}/agent-runs")
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["available"] is True
    assert data["total"] == 3
    assert [i["record_id"] for i in data["items"]] == [
        created_ids[2], created_ids[1], created_ids[0],
    ]
    first = data["items"][0]
    assert set(first.keys()) == AGENT_RUN_KEYS
    assert first["agent_code"] == "G2"
    assert first["model"] == "m2" and first["cost"] == 0.1
    assert first["started_at"] == "2026-01-03T10:00:00"

    f1 = client.get(
        f"/admin/api/v1/tenants/{tid_a}/agent-runs", params={"agent_code": "G1"},
    ).json()["data"]
    assert f1["total"] == 2 and all(i["agent_code"] == "G1" for i in f1["items"])
    f2 = client.get(
        f"/admin/api/v1/tenants/{tid_a}/agent-runs", params={"status": "failed"},
    ).json()["data"]
    assert f2["total"] == 1 and f2["items"][0]["error"] == "LLM_TIMEOUT"
    f3 = client.get(
        f"/admin/api/v1/tenants/{tid_a}/agent-runs",
        params={"agent_code": "G1", "status": "succeeded"},
    ).json()["data"]
    assert f3["total"] == 1
    lim = client.get(
        f"/admin/api/v1/tenants/{tid_a}/agent-runs", params={"limit": 2},
    ).json()["data"]
    assert lim["total"] == 2 and len(lim["items"]) == 2
    for bad_limit in (0, 201):
        bad = client.get(
            f"/admin/api/v1/tenants/{tid_a}/agent-runs", params={"limit": bad_limit},
        )
        assert bad.status_code == 422
        assert bad.json()["code"] == "VALIDATION_ERROR"

    # tenant scoping
    with TestClient(app) as owner:
        _login(owner, "owner-ar-a", "OwnerPass123")
        own = owner.get(f"/admin/api/v1/tenants/{tid_a}/agent-runs")
        assert own.status_code == 200 and own.json()["data"]["total"] == 3
        cross = owner.get(f"/admin/api/v1/tenants/{tid_b}/agent-runs")
        assert cross.status_code == 403 and cross.json()["code"] == "FORBIDDEN"
        empty = owner.get(
            f"/admin/api/v1/tenants/{tid_a}/agent-runs", params={"agent_code": "nope"},
        )
        assert empty.status_code == 200 and empty.json()["data"]["total"] == 0
    with TestClient(app) as admin_a:
        _login(admin_a, "admin-ar-a", "UserPass123")
        assert admin_a.get(f"/admin/api/v1/tenants/{tid_b}/agent-runs").status_code == 403
    with TestClient(app) as owner_b:
        _login(owner_b, "owner-ar-b", "OwnerPass123")
        no_binding = owner_b.get(f"/admin/api/v1/tenants/{tid_b}/agent-runs")
        assert no_binding.status_code == 200
        nbd = no_binding.json()["data"]
        assert nbd["available"] is False
        assert nbd["items"] == [] and nbd["total"] == 0 and nbd["reason"]
    assert client.get("/admin/api/v1/tenants/99999/agent-runs").status_code == 404

    # console agent runs page (tenant user) + tenant detail links
    with TestClient(app) as browser:
        _console_login(browser, "owner-ar-a", "OwnerPass123")
        page = browser.get(f"/console/tenants/{tid_a}/agent-runs")
        assert page.status_code == 200
        assert "Agent 运行记录" in page.text
        assert "G2" in page.text and "LLM_TIMEOUT" in page.text
        filtered = browser.get(
            f"/console/tenants/{tid_a}/agent-runs", params={"agent_code": "G2"},
        )
        assert filtered.status_code == 200
        assert "G2" in filtered.text and "LLM_TIMEOUT" not in filtered.text
        detail = browser.get(f"/console/tenants/{tid_a}")
        assert detail.status_code == 200
        assert f"/console/tenants/{tid_a}/agent-runs" in detail.text
        assert f"/console/tenants/{tid_a}/import" in detail.text

    # adapter failure surfaces as PLATFORM_OPERATION_FAILED (502)
    app.state.adapter_factory = lambda _platform: MemoryAdapter(
        platform="dingtalk", fail_on="list_records",
    )
    try:
        failed = client.get(f"/admin/api/v1/tenants/{tid_a}/agent-runs")
        assert failed.status_code == 502, failed.text
        assert failed.json()["code"] == "PLATFORM_OPERATION_FAILED"
    finally:
        app.state.adapter_factory = None


def test_agent_runs_filter_paginates_beyond_first_page(app, client, tmp_path, monkeypatch):
    import app.v1.console_admin as console_admin_module

    _login(client)
    _publish(client, write_pack(tmp_path / "pack"))
    tid = _create_tenant(client, "ar-page")["id"]
    _install(client, tid)
    with app.state.session_factory() as db:
        asset = db.query(PackInstalledAsset).filter_by(
            tenant_id=tid, asset_type="table", asset_key="base_agent_run", status="active",
        ).one()
        ref = dict(asset.platform_ref)
    adapter = get_adapter("dingtalk")
    ctx = AdapterContext(tenant_id=tid, platform="dingtalk")
    table_ref = TableRef(table_id=ref["table_id"], name=ref["name"], key=ref["key"])

    async def seed():
        for i in range(150):
            await adapter.create_record(ctx, table_ref, {
                "agent_code": "G-OTHER", "status": "succeeded",
                "started_at": f"2026-02-01T00:{i // 60:02d}:{i % 60:02d}",
            })
        for idx in range(2):
            await adapter.create_record(ctx, table_ref, {
                "agent_code": "G-TARGET", "status": "failed" if idx == 1 else "succeeded",
                "started_at": f"2026-01-01T00:{idx + 1:02d}:00",
            })

    asyncio.run(seed())
    resp = client.get(
        f"/admin/api/v1/tenants/{tid}/agent-runs",
        params={"agent_code": "G-TARGET", "limit": 5},
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["available"] is True and data["total"] == 2
    assert [i["agent_code"] for i in data["items"]] == ["G-TARGET", "G-TARGET"]
    assert [i["status"] for i in data["items"]] == ["failed", "succeeded"]
    assert data["scanned"] == 152 and data["truncated"] is False

    status_only = client.get(
        f"/admin/api/v1/tenants/{tid}/agent-runs", params={"status": "failed"},
    ).json()["data"]
    assert status_only["total"] == 1 and status_only["items"][0]["agent_code"] == "G-TARGET"

    # pagination with small pages: collect 5 matches sitting on the last page
    with app.state.session_factory() as db:
        asset = db.query(PackInstalledAsset).filter_by(
            tenant_id=tid, asset_type="table", asset_key="base_agent_run", status="active",
        ).one()
        ref = dict(asset.platform_ref)
    table_ref = TableRef(table_id=ref["table_id"], name=ref["name"], key=ref["key"])
    tid2 = _create_tenant(client, "ar-page2")["id"]
    _install(client, tid2)
    with app.state.session_factory() as db:
        asset2 = db.query(PackInstalledAsset).filter_by(
            tenant_id=tid2, asset_type="table", asset_key="base_agent_run", status="active",
        ).one()
        ref2 = dict(asset2.platform_ref)
    ctx2 = AdapterContext(tenant_id=tid2, platform="dingtalk")
    table_ref2 = TableRef(table_id=ref2["table_id"], name=ref2["name"], key=ref2["key"])

    async def seed2():
        for i in range(95):
            await adapter.create_record(ctx2, table_ref2, {
                "agent_code": "G-OTHER", "status": "succeeded",
                "started_at": f"2026-02-01T00:{i // 60:02d}:{i % 60:02d}",
            })
        for idx in range(1, 6):
            await adapter.create_record(ctx2, table_ref2, {
                "agent_code": "G-TARGET", "status": "succeeded",
                "started_at": f"2026-01-0{idx}T00:00:00",
            })

    asyncio.run(seed2())
    monkeypatch.setattr(console_admin_module, "AGENT_RUN_PAGE_SIZE", 40)
    paged = client.get(
        f"/admin/api/v1/tenants/{tid2}/agent-runs",
        params={"agent_code": "G-TARGET", "limit": 5},
    ).json()["data"]
    assert paged["total"] == 5 and len(paged["items"]) == 5
    assert all(i["agent_code"] == "G-TARGET" for i in paged["items"])
    assert paged["scanned"] == 100 and paged["truncated"] is False

    monkeypatch.setattr(console_admin_module, "AGENT_RUN_PAGE_SIZE", 30)
    monkeypatch.setattr(console_admin_module, "AGENT_RUN_SCAN_LIMIT", 50)
    capped = client.get(
        f"/admin/api/v1/tenants/{tid2}/agent-runs",
        params={"agent_code": "NO-SUCH", "limit": 5},
    ).json()["data"]
    assert capped["total"] == 0 and capped["items"] == []
    assert capped["scanned"] == 50 and capped["truncated"] is True


# ---------------------------------------------------------------- console pages


def test_console_admin_pages_scoping_and_forms(app, client):
    _login(client)
    tid_a = _create_tenant(client, "con-a")["id"]
    tid_b = _create_tenant(client, "con-b")["id"]
    now = utcnow()
    with app.state.session_factory() as db:
        write_runtime_audit(
            db, action="tenant.a.only", object_type="demo", tenant_id=tid_a,
            actor_id="alice", result="ok", after={"note": "a"},
        )
        write_runtime_audit(
            db, action="tenant.b.only", object_type="demo", tenant_id=tid_b,
            actor_id="bob", result="failed", reason="secret-reason-b",
        )
        failed = JobRunState(
            job_key="console.sync", run_id="run-console-failed", tenant_id=tid_a,
            status="failed", retries=1, error="kaboom", alert_flag=True,
        )
        stale = JobRunState(
            job_key="console.sync", run_id="run-console-stale", tenant_id=tid_a,
            status="running", lock_owner="w1", alert_flag=True,
            lock_expires_at=now - timedelta(minutes=3),
        )
        db.add_all([failed, stale])
        db.commit()
        failed_id, stale_id = failed.id, stale.id

    with TestClient(app) as admin:
        _console_login(admin)
        audit_page = admin.get("/console/audit")
        assert audit_page.status_code == 200
        assert "审计查询" in audit_page.text
        assert "tenant.a.only" in audit_page.text
        assert "tenant.b.only" in audit_page.text
        assert "/console/credentials" in audit_page.text
        assert "/console/jobs" in audit_page.text
        filtered = admin.get("/console/audit", params={"action": "tenant.a.only"})
        assert filtered.status_code == 200
        assert "tenant.a.only" in filtered.text and "tenant.b.only" not in filtered.text

        cred_page = admin.get("/console/credentials")
        assert cred_page.status_code == 200
        assert "平台凭据" in cred_page.text
        created = admin.post("/console/credentials", data={
            "platform": "wecom", "credential_key": "corp.secret",
            "secret_ref": "env:WECOM_CORP_SECRET", "tenant_id": str(tid_a),
            "scope_json": '{"dept": "all"}', "status": "active",
        }, follow_redirects=False)
        assert created.status_code == 303
        assert created.headers["location"] == "/console/credentials"
        cred_page = admin.get("/console/credentials")
        assert "corp.secret" in cred_page.text
        assert "env:WECOM_CORP_SECRET" in cred_page.text
        assert "wecom" in cred_page.text
        with app.state.session_factory() as db:
            cid = db.query(PlatformCredential).filter_by(credential_key="corp.secret").one().id
        updated = admin.post(f"/console/credentials/{cid}/update", data={
            "secret_ref": "vault:wecom/corp-secret",
            "scope_json": '{"dept": "sales"}', "status": "revoked",
        }, follow_redirects=False)
        assert updated.status_code == 303
        cred_page = admin.get("/console/credentials")
        assert "vault:wecom/corp-secret" in cred_page.text
        with app.state.session_factory() as db:
            cred = db.get(PlatformCredential, cid)
            assert cred.secret_ref == "vault:wecom/corp-secret"
            assert cred.scope == {"dept": "sales"} and cred.status == "revoked"
        bad = admin.post("/console/credentials", data={
            "platform": "wecom", "credential_key": "plain.key",
            "secret_ref": "sk-raw-secret", "tenant_id": "", "scope_json": "",
            "status": "active",
        }, follow_redirects=False)
        assert bad.status_code == 303 and "error=" in bad.headers["location"]
        bad_page = admin.get(bad.headers["location"])
        assert "禁止填写明文密钥" in bad_page.text
        assert "plain.key" not in bad_page.text
        missing = admin.post(f"/console/credentials/{cid}/delete", follow_redirects=False)
        assert missing.status_code == 303 and "error=" in missing.headers["location"]
        deleted = admin.post(f"/console/credentials/{cid}/delete",
                             data={"confirm": "1"}, follow_redirects=False)
        assert deleted.status_code == 303
        assert "corp.secret" not in admin.get("/console/credentials").text

        jobs_page = admin.get("/console/jobs")
        assert jobs_page.status_code == 200
        assert "console.sync" in jobs_page.text
        assert "告警" in jobs_page.text and "锁超时" in jobs_page.text
        assert f"/console/jobs/{failed_id}/retry" in jobs_page.text
        assert f"/console/jobs/{stale_id}/retry" not in jobs_page.text
        retried = admin.post(f"/console/jobs/{failed_id}/retry", follow_redirects=False)
        assert retried.status_code == 303 and retried.headers["location"] == "/console/jobs"
        with app.state.session_factory() as db:
            assert db.get(JobRunState, failed_id).status == "pending"
        conflict = admin.post(f"/console/jobs/{stale_id}/retry", follow_redirects=False)
        assert conflict.status_code == 303 and "error=" in conflict.headers["location"]
        assert "仅 failed/dead" in admin.get(conflict.headers["location"]).text

    with TestClient(app) as tenant_browser:
        _console_login(tenant_browser, "owner-con-a", "OwnerPass123")
        t_audit = tenant_browser.get("/console/audit")
        assert t_audit.status_code == 200
        assert "tenant.a.only" in t_audit.text
        assert "tenant.b.only" not in t_audit.text
        assert "/console/credentials" not in t_audit.text
        assert "/console/jobs" not in t_audit.text
        cross = tenant_browser.get(
            "/console/audit", params={"tenant_id": tid_b}, follow_redirects=False,
        )
        assert cross.status_code == 303 and "error=" in cross.headers["location"]

        r = tenant_browser.get("/console/credentials", follow_redirects=False)
        assert r.status_code == 303
        assert r.headers["location"].startswith("/console/audit?error=")
        assert "仅平台管理员" in tenant_browser.get(r.headers["location"]).text
        r = tenant_browser.post("/console/credentials", data={
            "platform": "wecom", "credential_key": "denied.key",
            "secret_ref": "env:DENIED", "tenant_id": str(tid_a),
            "scope_json": "", "status": "active",
        }, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"].startswith("/console/audit?error=")
        r = tenant_browser.get("/console/jobs", follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"].startswith("/console/audit?error=")
        r = tenant_browser.post(
            f"/console/jobs/{failed_id}/retry", follow_redirects=False,
        )
        assert r.status_code == 303 and r.headers["location"].startswith("/console/audit?error=")
        r = tenant_browser.get(
            f"/console/tenants/{tid_b}/agent-runs", follow_redirects=False,
        )
        assert r.status_code == 303
        assert r.headers["location"].startswith("/console/tenants?error=")
        assert tenant_browser.get(f"/console/tenants/{tid_a}/agent-runs").status_code == 200
        error_page = tenant_browser.get("/console/audit", params={"error": "显式错误提示"})
        assert error_page.status_code == 200
        assert '<div class="error">显式错误提示</div>' in error_page.text

    with app.state.session_factory() as db:
        assert db.query(PlatformCredential).filter_by(credential_key="denied.key").count() == 0
        assert db.get(JobRunState, failed_id).status == "pending"
