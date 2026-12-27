"""P9-SEC-04/SEC-03: audit export masking/hash, compliance report and scoping tests."""
from __future__ import annotations

import csv
import hashlib
import io
import json
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from app.adapters.registry import reset_adapters
from app.config import Settings
from app.main import create_app
from app.models import RuntimeAuditLog
from app.v1.compliance_audit import EXPORT_COLUMNS
from app.v1.data_classification import (
    FIELD_PII, FIELD_PUBLIC, FIELD_SECRET, classify_field, mask_pii_text, mask_value,
)
from test_console_admin import _add_user, _create_tenant, _install, _login, _publish
from test_manifest import write_pack

BASE = "/admin/api/v1"
EXPORT_URL = f"{BASE}/audit-logs/export"
REPORT_URL = f"{BASE}/compliance/report"
EXPORT_KEYS = set(EXPORT_COLUMNS)


@pytest.fixture
def settings(tmp_path):
    return Settings(
        database_url=f"sqlite:///{tmp_path}/compliance_audit.db",
        adapter_mode="memory",
        secret_key="compliance-audit-secret-key",
        bootstrap_admin_username="admin",
        bootstrap_admin_password="AdminPass123",
        app_env="test",
    )


@pytest.fixture
def app(settings, tmp_path):
    reset_adapters()
    application = create_app(settings)
    application.state.snapshot_dir = tmp_path / "snapshots"
    return application


@pytest.fixture
def client(app):
    with TestClient(app) as c:
        yield c


def _seed_audit(app, **kwargs) -> int:
    values = {
        "tenant_id": None, "actor_type": "human", "actor_id": "tester",
        "action": "legacy.action", "object_type": "legacy", "object_id": "1",
        "result": "ok", "reason": None, "request_id": "req-1",
        "pack_id": "TEST", "pack_version": "1.0.0", "before_json": None, "after_json": None,
        "created_at": datetime(2026, 1, 1, 8, 0, tzinfo=timezone.utc),
    }
    values.update(kwargs)
    for short, full in (("before", "before_json"), ("after", "after_json")):
        if short in values:
            values[full] = values.pop(short)
    with app.state.session_factory() as db:
        row = RuntimeAuditLog(**values)
        db.add(row)
        db.commit()
        db.refresh(row)
        return row.id


def _canonical_sha(rows: list[dict]) -> str:
    payload = json.dumps(rows, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _export_audits(app, *, actor_id=None, fmt=None, tenant_id="__any__"):
    with app.state.session_factory() as db:
        query = db.query(RuntimeAuditLog).filter(RuntimeAuditLog.action == "audit.export")
        if actor_id is not None:
            query = query.filter(RuntimeAuditLog.actor_id == actor_id)
        if tenant_id != "__any__":
            if tenant_id is None:
                query = query.filter(RuntimeAuditLog.tenant_id.is_(None))
            else:
                query = query.filter(RuntimeAuditLog.tenant_id == tenant_id)
        rows = query.order_by(RuntimeAuditLog.id.asc()).all()
        if fmt is not None:
            rows = [row for row in rows if (row.after_json or {}).get("format") == fmt]
        return [(row.tenant_id, row.actor_id, dict(row.after_json or {})) for row in rows]


def test_data_classification_and_masking_rules():
    assert classify_field("password") == FIELD_SECRET
    assert classify_field("user_password") == FIELD_SECRET
    assert classify_field("access_token") == FIELD_SECRET
    assert classify_field("secret_ref") == FIELD_SECRET
    assert classify_field("email") == FIELD_PII
    assert classify_field("contact_phone") == FIELD_PII
    assert classify_field("id_card") == FIELD_PII
    assert classify_field("note") == FIELD_PUBLIC

    assert mask_pii_text("alice@example.com") == "a***@example.com"
    assert mask_pii_text("a@b.com") == "a***@b.com"
    assert mask_pii_text("13800000000") == "138****0000"
    assert mask_pii_text("+86 138-0000-0000") == "+86 138****0000"
    assert mask_pii_text("110101199001011234") == "110101********1234"
    assert mask_pii_text("110101900101123") == "110101******123"
    assert mask_pii_text("联系 alice@example.com / 13800000000 / 110101199001011234 完成") == (
        "联系 a***@example.com / 138****0000 / 110101********1234 完成"
    )

    masked = mask_value({
        "password": "hunter2", "nested": {"api_key": "k-1", "ok": 1},
        "email": "alice@example.com", "contact_phone": "13700001111",
        "note": "mail bob@example.com phone 13912345678",
        "emails": ["carol@example.com"], "id_card": "bad-value", "count": 2,
    })
    assert masked == {
        "password": "***", "nested": {"api_key": "***", "ok": 1},
        "email": "a***@example.com", "contact_phone": "137****1111",
        "note": "mail b***@example.com phone 139****5678",
        "emails": ["c***@example.com"], "id_card": "***", "count": 2,
    }


def test_audit_export_json_masking_hash_filters_and_self_audit(app, client):
    _login(client)
    tid_a = _create_tenant(client, "iso-a")["id"]
    tid_b = _create_tenant(client, "iso-b")["id"]
    r1 = _seed_audit(
        app, tenant_id=tid_a, action="legacy.alpha", result="failed", actor_id="old-user",
        created_at=datetime(2020, 1, 1, 8, 0, tzinfo=timezone.utc),
        reason="联系 alice@example.com 手机 13800000000 身份证 110101199001011234",
        before={"password": "hunter2", "token": "tok-abc",
                "nested": {"secret_ref": "env:LEAK", "api_key": "k-1"}, "safe": "ok"},
        after={"email": "alice@example.com", "mobile": "13912345678",
               "id_card": "110101199001011234", "contact_phone": "13700001111",
               "note": "邮箱 bob@example.com 手机 +86 138-0000-0000 身份证 110101199001011234",
               "raw": "plain text"},
    )
    r2 = _seed_audit(
        app, tenant_id=tid_a, action="legacy.alpha", result="ok", actor_id="alice",
        created_at=datetime(2026, 1, 1, 8, 0, tzinfo=timezone.utc), reason="second",
        after={"ok": True},
    )
    r3 = _seed_audit(
        app, tenant_id=tid_b, action="legacy.beta", result="ok", actor_id="bob",
        created_at=datetime(2026, 1, 2, 8, 0, tzinfo=timezone.utc),
        reason="BETA-ONLY-MARKER", after={"marker": "BETA-PAYLOAD"},
    )
    r4 = _seed_audit(
        app, tenant_id=tid_a, action="legacy.gamma", result="failed",
        actor_id="alice@example.com",
        created_at=datetime(2026, 1, 2, 9, 0, tzinfo=timezone.utc), reason="gamma",
    )

    resp = client.get(EXPORT_URL)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert set(body) == {"code", "message", "data", "request_id"}
    assert body["code"] == 0
    data = body["data"]
    assert data["format"] == "json"
    assert data["ordering"] == "created_at desc, id desc"
    assert data["limit"] == 1000
    assert data["tenant_id"] is None
    assert data["count"] == len(data["rows"])
    assert data["export_sha256"] == _canonical_sha(data["rows"])
    rows = data["rows"]
    assert all(set(row) == EXPORT_KEYS for row in rows)
    ids = [row["id"] for row in rows]
    assert ids.index(r4) < ids.index(r3) < ids.index(r2) < ids.index(r1)

    by_id = {row["id"]: row for row in rows}
    masked = by_id[r1]
    assert masked["before_json"] == {
        "password": "***", "token": "***",
        "nested": {"secret_ref": "***", "api_key": "***"}, "safe": "ok",
    }
    assert masked["after_json"]["email"] == "a***@example.com"
    assert masked["after_json"]["mobile"] == "139****5678"
    assert masked["after_json"]["id_card"] == "110101********1234"
    assert masked["after_json"]["contact_phone"] == "137****1111"
    assert masked["after_json"]["note"] == "邮箱 b***@example.com 手机 +86 138****0000 身份证 110101********1234"
    assert masked["after_json"]["raw"] == "plain text"
    assert "a***@example.com" in masked["reason"]
    assert "138****0000" in masked["reason"]
    assert "110101********1234" in masked["reason"]
    assert by_id[r4]["actor_id"] == "a***@example.com"
    for secret in (
        "hunter2", "tok-abc", "env:LEAK", "k-1", "alice@example.com",
        "13800000000", "110101199001011234", "bob@example.com", "13912345678",
        "13700001111",
    ):
        assert secret not in resp.text

    exports = _export_audits(app, tenant_id=None)
    assert len(exports) == 1
    tenant_id, actor_id, after = exports[0]
    assert tenant_id is None and actor_id == "admin"
    assert after["operator"] == "admin" and after["format"] == "json"
    assert after["count"] == len(rows)
    assert after["export_sha256"] == data["export_sha256"]

    resp2 = client.get(EXPORT_URL)
    data2 = resp2.json()["data"]
    assert data2["count"] == len(rows) + 1
    assert any(row["action"] == "audit.export" for row in data2["rows"])
    assert data2["export_sha256"] != data["export_sha256"]
    assert len(_export_audits(app, tenant_id=None)) == 2

    alpha = client.get(EXPORT_URL, params={"action": "legacy.alpha"}).json()["data"]
    assert [row["id"] for row in alpha["rows"]] == [r2, r1]
    failed_alpha = client.get(
        EXPORT_URL, params={"action": "legacy.alpha", "result": "failed"},
    ).json()["data"]
    assert [row["id"] for row in failed_alpha["rows"]] == [r1]
    tenant_b = client.get(
        EXPORT_URL, params={"tenant_id": tid_b, "action": "legacy.beta"},
    ).json()["data"]
    assert [row["id"] for row in tenant_b["rows"]] == [r3]
    empty = client.get(
        EXPORT_URL, params={"action": "legacy.beta", "tenant_id": tid_a},
    ).json()["data"]
    assert empty["rows"] == [] and empty["count"] == 0
    assert empty["export_sha256"] == _canonical_sha([])
    day = client.get(EXPORT_URL, params={
        "action": "legacy.alpha", "date_from": "2026-01-01", "date_to": "2026-01-01",
    }).json()["data"]
    assert [row["id"] for row in day["rows"]] == [r2]
    from_dt = client.get(EXPORT_URL, params={
        "action": "legacy.gamma", "date_from": "2026-01-02T09:00:00Z",
    }).json()["data"]
    assert [row["id"] for row in from_dt["rows"]] == [r4]
    to_old = client.get(
        EXPORT_URL, params={"action": "legacy.alpha", "date_to": "2020-12-31"},
    ).json()["data"]
    assert [row["id"] for row in to_old["rows"]] == [r1]
    limited = client.get(EXPORT_URL, params={"action": "legacy.alpha", "limit": 1}).json()["data"]
    assert [row["id"] for row in limited["rows"]] == [r2] and limited["limit"] == 1
    assert client.get(EXPORT_URL, params={"limit": 5000}).status_code == 200
    for bad in (
        {"limit": 0}, {"limit": 5001}, {"limit": "abc"}, {"format": "xml"},
        {"date_from": "bad-date"}, {"date_to": "2026-13-99"},
    ):
        bad_resp = client.get(EXPORT_URL, params=bad)
        assert bad_resp.status_code == 422, (bad, bad_resp.text)
        assert bad_resp.json()["code"] == "VALIDATION_ERROR"


def test_audit_export_csv_hash_bom_and_audit(app, client):
    _login(client)
    tid = _create_tenant(client, "csv-a")["id"]
    r1 = _seed_audit(
        app, tenant_id=tid, action="legacy.alpha", actor_id="old-user",
        created_at=datetime(2020, 1, 1, 8, 0, tzinfo=timezone.utc),
        reason="中文原因 alice@example.com",
        before={"secret": "s3cr3t"}, after={"phone": "13800000000", "note": "保留"},
    )
    r2 = _seed_audit(
        app, tenant_id=tid, action="legacy.alpha", actor_id="new-user",
        created_at=datetime(2026, 1, 1, 8, 0, tzinfo=timezone.utc),
        reason="新记录", after={"ok": True},
    )
    params = {"action": "legacy.alpha", "tenant_id": tid}
    json_resp = client.get(EXPORT_URL, params=params)
    assert json_resp.status_code == 200, json_resp.text
    json_data = json_resp.json()["data"]
    assert [row["id"] for row in json_data["rows"]] == [r2, r1]

    csv_resp = client.get(EXPORT_URL, params={**params, "format": "csv"})
    assert csv_resp.status_code == 200, csv_resp.text
    assert csv_resp.headers["content-type"].startswith("text/csv")
    disposition = csv_resp.headers["content-disposition"]
    assert disposition.startswith("attachment;") and ".csv" in disposition
    assert csv_resp.headers["x-export-sha256"] == json_data["export_sha256"]
    assert csv_resp.headers["x-export-sha256"] == _canonical_sha(json_data["rows"])
    assert csv_resp.content.startswith(b"\xef\xbb\xbf")
    decoded = csv_resp.content.decode("utf-8-sig")
    parsed = list(csv.reader(io.StringIO(decoded)))
    assert parsed[0] == list(EXPORT_COLUMNS)
    assert len(parsed) == 3
    rows = [dict(zip(parsed[0], line)) for line in parsed[1:]]
    assert [int(row["id"]) for row in rows] == [r2, r1]
    first = rows[1]
    assert first["reason"] == "中文原因 a***@example.com"
    assert json.loads(first["before_json"]) == {"secret": "***"}
    assert json.loads(first["after_json"]) == {"phone": "138****0000", "note": "保留"}
    assert "s3cr3t" not in decoded and "alice@example.com" not in decoded
    assert "13800000000" not in decoded

    csv_audits = _export_audits(app, actor_id="admin", fmt="csv")
    assert len(csv_audits) == 1
    tenant_id, actor_id, after = csv_audits[0]
    assert tenant_id == tid and actor_id == "admin"
    assert after["count"] == 2 and after["export_sha256"] == json_data["export_sha256"]

    empty_resp = client.get(EXPORT_URL, params={
        "action": "legacy.none", "tenant_id": tid, "format": "csv",
    })
    assert empty_resp.status_code == 200
    assert empty_resp.headers["x-export-sha256"] == _canonical_sha([])
    empty_rows = list(csv.reader(io.StringIO(empty_resp.content.decode("utf-8-sig"))))
    assert empty_rows == [list(EXPORT_COLUMNS)]


def test_audit_export_and_report_permissions(app, client):
    _login(client)
    tid_a = _create_tenant(client, "perm-a")["id"]
    tid_b = _create_tenant(client, "perm-b")["id"]
    _add_user(app, "admin-a", "tenant_admin", tenant_id=tid_a)
    _add_user(app, "viewer-a", "viewer", tenant_id=tid_a)
    _add_user(app, "auditor", "auditor", tenant_id=None)
    _seed_audit(app, tenant_id=tid_a, action="legacy.alpha", actor_id="alice-a",
                reason="ALPHA-ONLY-MARKER")
    _seed_audit(app, tenant_id=tid_b, action="legacy.beta", actor_id="bob-b",
                reason="BETA-ONLY-MARKER")

    with TestClient(app) as anon:
        assert anon.get(EXPORT_URL).status_code == 401
        assert anon.get(EXPORT_URL).json()["code"] == "UNAUTHORIZED"
        assert anon.get(REPORT_URL).status_code == 401

    admin_all = client.get(EXPORT_URL).json()["data"]
    assert {row["tenant_id"] for row in admin_all["rows"]} >= {tid_a, tid_b}
    admin_a_resp = client.get(EXPORT_URL, params={"tenant_id": tid_a})
    assert admin_a_resp.status_code == 200
    admin_a = admin_a_resp.json()["data"]
    assert admin_a["tenant_id"] == tid_a
    assert admin_a["rows"] and all(row["tenant_id"] == tid_a for row in admin_a["rows"])
    assert "BETA-ONLY-MARKER" not in admin_a_resp.text

    with TestClient(app) as owner_a:
        _login(owner_a, "owner-perm-a", "OwnerPass123")
        resp = owner_a.get(EXPORT_URL)
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert data["tenant_id"] == tid_a
        assert data["rows"] and all(row["tenant_id"] == tid_a for row in data["rows"])
        assert "BETA-ONLY-MARKER" not in resp.text
        own = owner_a.get(EXPORT_URL, params={"tenant_id": tid_a})
        assert own.status_code == 200
        assert own.json()["data"]["tenant_id"] == tid_a
        cross = owner_a.get(EXPORT_URL, params={"tenant_id": tid_b})
        assert cross.status_code == 403 and cross.json()["code"] == "FORBIDDEN"
        assert "BETA-ONLY-MARKER" not in cross.text
        cross_csv = owner_a.get(EXPORT_URL, params={"tenant_id": tid_b, "format": "csv"})
        assert cross_csv.status_code == 403
        assert "BETA-ONLY-MARKER" not in cross_csv.text
        report = owner_a.get(REPORT_URL)
        assert report.status_code == 200, report.text
        rdata = report.json()["data"]
        assert rdata["scope"]["tenant_id"] == tid_a
        assert [tenant["tenant_id"] for tenant in rdata["tenants"]] == [tid_a]
        assert "BETA-ONLY-MARKER" not in report.text
        assert "perm-b" not in report.text
        cross_report = owner_a.get(REPORT_URL, params={"tenant_id": tid_b})
        assert cross_report.status_code == 403
        assert "BETA-ONLY-MARKER" not in cross_report.text
        audits = _export_audits(app, actor_id="owner-perm-a")
        assert len(audits) == 2
        assert all(tenant_id == tid_a for tenant_id, _, _ in audits)

    with TestClient(app) as admin_a:
        _login(admin_a, "admin-a", "UserPass123")
        resp = admin_a.get(EXPORT_URL)
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert data["tenant_id"] == tid_a
        assert all(row["tenant_id"] == tid_a for row in data["rows"])
        assert "BETA-ONLY-MARKER" not in resp.text
        assert admin_a.get(EXPORT_URL, params={"tenant_id": tid_b}).status_code == 403
        assert admin_a.get(REPORT_URL).status_code == 403

    with TestClient(app) as viewer_a:
        _login(viewer_a, "viewer-a", "UserPass123")
        assert viewer_a.get(EXPORT_URL).status_code == 403
        assert viewer_a.get(EXPORT_URL, params={"tenant_id": tid_a}).status_code == 403
        assert viewer_a.get(REPORT_URL).status_code == 403
    with TestClient(app) as auditor:
        _login(auditor, "auditor", "UserPass123")
        export_resp = auditor.get(EXPORT_URL)
        assert export_resp.status_code == 200, export_resp.text
        export_data = export_resp.json()["data"]
        assert "ALPHA-ONLY-MARKER" in export_resp.text
        assert "BETA-ONLY-MARKER" in export_resp.text
        assert {row["tenant_id"] for row in export_data["rows"]} >= {tid_a, tid_b}
        filtered_resp = auditor.get(EXPORT_URL, params={"tenant_id": tid_a})
        assert filtered_resp.status_code == 200
        assert "ALPHA-ONLY-MARKER" in filtered_resp.text
        assert "BETA-ONLY-MARKER" not in filtered_resp.text
        report_resp = auditor.get(REPORT_URL)
        assert report_resp.status_code == 200, report_resp.text
        report_data = report_resp.json()["data"]
        assert {row["tenant_id"] for row in report_data["tenants"]} >= {tid_a, tid_b}
        filtered_report = auditor.get(REPORT_URL, params={"tenant_id": tid_a})
        assert filtered_report.status_code == 200
        assert filtered_report.json()["data"]["scope"]["tenant_id"] == tid_a


def test_compliance_report_stats_isolation_and_empty(app, client, settings, tmp_path):
    _login(client)
    empty_resp = client.get(REPORT_URL)
    assert empty_resp.status_code == 200, empty_resp.text
    empty = empty_resp.json()["data"]
    assert empty["scope"] == {"all_tenants": True, "tenant_id": None, "tenant_code": None}
    assert empty["tenants"] == []
    assert empty["audit_logs"]["total"] >= 1
    assert "auth.login" in empty["audit_logs"]["by_action"]
    assert empty["data_requests"] == {"total": 0, "by_status": {}}
    assert empty["backup_snapshots"] == {"total": 0, "by_type": {}}
    retention = empty["retention"]
    assert retention == {
        "retention_enabled": settings.retention_enabled,
        "audit_log_retention_days": settings.audit_log_retention_days,
        "job_run_retention_days": settings.job_run_retention_days,
        "session_retention_days": settings.session_retention_days,
        "retention_batch_size": settings.retention_batch_size,
        "backup_retention_days": settings.backup_retention_days,
        "control_plane_backup_retention_days": settings.control_plane_backup_retention_days,
    }
    assert settings.secret_key not in empty_resp.text
    assert settings.bootstrap_admin_password not in empty_resp.text
    assert "secret_key" not in retention and "database_url" not in retention

    tid_a = _create_tenant(client, "rep-a")["id"]
    tid_b = _create_tenant(client, "rep-b")["id"]
    _publish(client, write_pack(tmp_path / "pack"))
    _install(client, tid_a)
    _seed_audit(app, tenant_id=tid_b, action="legacy.beta", result="failed",
                reason="B-ONLY-MARKER")

    with TestClient(app) as owner_a:
        _login(owner_a, "owner-rep-a", "OwnerPass123")
        created = owner_a.post(f"{BASE}/tenants/{tid_a}/data-requests", json={
            "request_type": "access", "subject_ref": "SUBJ-1", "description": "report",
        })
        assert created.status_code == 200, created.text
        created2 = owner_a.post(f"{BASE}/tenants/{tid_a}/data-requests", json={
            "request_type": "delete", "subject_ref": "SUBJ-2",
        })
        assert created2.status_code == 200, created2.text
        rid2 = created2.json()["data"]["record_id"]
    rejected = client.post(f"{BASE}/tenants/{tid_a}/data-requests/{rid2}/reject",
                           json={"comment": "duplicate"})
    assert rejected.status_code == 200, rejected.text
    backup = client.post(f"{BASE}/tenants/{tid_a}/backup")
    assert backup.status_code == 200, backup.text

    with TestClient(app) as owner_a:
        _login(owner_a, "owner-rep-a", "OwnerPass123")
        report = owner_a.get(REPORT_URL)
        assert report.status_code == 200, report.text
        data = report.json()["data"]
        assert data["scope"] == {
            "all_tenants": False, "tenant_id": tid_a, "tenant_code": "rep-a",
        }
        assert data["data_requests"] == {"total": 2, "by_status": {"pending": 1, "rejected": 1}}
        assert data["backup_snapshots"] == {"total": 1, "by_type": {"tenant_backup": 1}}
        assert data["audit_logs"]["by_action"].get("data_request.create") == 2
        assert data["audit_logs"]["by_result"].get("ok", 0) >= 2
        assert [tenant["tenant_id"] for tenant in data["tenants"]] == [tid_a]
        assert "rep-b" not in report.text
        cross = owner_a.get(REPORT_URL, params={"tenant_id": tid_b})
        assert cross.status_code == 403
        assert "rep-b" not in cross.text

    with TestClient(app) as owner_b:
        _login(owner_b, "owner-rep-b", "OwnerPass123")
        report_b = owner_b.get(REPORT_URL)
        assert report_b.status_code == 200, report_b.text
        data_b = report_b.json()["data"]
        assert data_b["scope"]["tenant_id"] == tid_b
        assert data_b["data_requests"] == {"total": 0, "by_status": {}}
        assert data_b["backup_snapshots"] == {"total": 0, "by_type": {}}
        assert data_b["audit_logs"]["by_action"].get("legacy.beta") == 1
        assert data_b["audit_logs"]["by_result"].get("failed") == 1
        assert "data_request.create" not in data_b["audit_logs"]["by_action"]
        assert "rep-a" not in report_b.text

    global_resp = client.get(REPORT_URL)
    assert global_resp.status_code == 200, global_resp.text
    report_global = global_resp.json()["data"]
    assert report_global["scope"]["all_tenants"] is True
    assert [tenant["tenant_id"] for tenant in report_global["tenants"]] == [tid_a, tid_b]
    assert report_global["data_requests"] == {"total": 2, "by_status": {"pending": 1, "rejected": 1}}
    assert report_global["backup_snapshots"] == {"total": 1, "by_type": {"tenant_backup": 1}}
    assert report_global["audit_logs"]["by_action"].get("legacy.beta") == 1
    by_tid = {tenant["tenant_id"]: tenant for tenant in report_global["tenants"]}
    assert by_tid[tid_a]["data_requests"]["total"] == 2
    assert by_tid[tid_b]["data_requests"]["total"] == 0
    assert by_tid[tid_b]["backup_snapshots"]["total"] == 0
    assert by_tid[tid_b]["audit_logs"]["by_action"]["legacy.beta"] == 1
    assert report_global["retention"]["audit_log_retention_days"] == settings.audit_log_retention_days
    assert settings.secret_key not in global_resp.text
    assert settings.bootstrap_admin_password not in global_resp.text
    scoped = client.get(REPORT_URL, params={"tenant_id": tid_a})
    assert scoped.status_code == 200
    scoped_data = scoped.json()["data"]
    assert scoped_data["scope"] == {"all_tenants": False, "tenant_id": tid_a, "tenant_code": "rep-a"}
    assert scoped_data["data_requests"]["total"] == 2
    assert [tenant["tenant_id"] for tenant in scoped_data["tenants"]] == [tid_a]
    missing = client.get(REPORT_URL, params={"tenant_id": 999999})
    assert missing.status_code == 404 and missing.json()["code"] == "NOT_FOUND"
