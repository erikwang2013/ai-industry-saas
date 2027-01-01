"""Runtime feature switch overrides: persistence, API, console, audit and migration."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.errors import AppError, ErrorCode
from app.feature_switches import (
    FEATURE_SWITCHES, disabled_feature_for_request, ensure_feature_enabled,
    feature_status, is_feature_enabled,
)
from app.main import create_app
from app.models import ConsoleUser, RuntimeAuditLog, RuntimeFeatureSwitch
from app.security import hash_password
from app.v1 import runtime_switches as runtime_switches_module

ROOT = Path(__file__).resolve().parents[1]
STATUS_KEYS = {
    "key", "label", "env_default", "effective", "override", "source",
    "updated_by", "reason", "updated_at",
}


def _settings(tmp_path, name: str = "runtime-switches.db", **overrides) -> Settings:
    values = {
        "database_url": f"sqlite:///{tmp_path / name}",
        "adapter_mode": "memory",
        "secret_key": "runtime-switch-secret",
        "bootstrap_admin_username": "admin",
        "bootstrap_admin_password": "AdminPass123",
        "app_env": "test",
    }
    values.update(overrides)
    return Settings(**values)


def _login_api(client: TestClient, username: str = "admin", password: str = "AdminPass123") -> None:
    resp = client.post(
        "/admin/api/v1/auth/login", json={"username": username, "password": password},
    )
    assert resp.status_code == 200, resp.text


def _console_login(client: TestClient, username: str = "admin", password: str = "AdminPass123") -> None:
    resp = client.post(
        "/console/login", data={"username": username, "password": password},
        follow_redirects=False,
    )
    assert resp.status_code == 303, resp.text


def _create_tenant(client: TestClient, code: str) -> dict:
    resp = client.post("/admin/api/v1/tenants", json={
        "tenant_code": code, "name": f"租户 {code}", "platform": "dingtalk",
        "platform_tenant_key": f"corp-{code}",
        "owner_username": f"owner-{code}", "owner_password": "OwnerPass123",
        "owner_name": "Owner",
    })
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]


def _add_user(app, username: str, role: str, tenant_id: int | None = None) -> None:
    with app.state.session_factory() as db:
        db.add(ConsoleUser(
            tenant_id=tenant_id, username=username, name=username, role=role,
            password_hash=hash_password("UserPass123"), must_change_password=False,
            status="active",
        ))
        db.commit()


def test_runtime_override_effective_immediately_without_restart(tmp_path):
    settings = _settings(tmp_path)
    app = create_app(settings)

    # No override falls back to Settings environment defaults.
    plain = Settings(database_url="sqlite:///:memory:")
    assert all(feature_status(plain).values())
    assert is_feature_enabled(plain, "forms") is True

    with TestClient(app) as client:
        _login_api(client)
        assert client.get("/healthz").json()["features"]["forms"] is True
        assert 'aiis_feature_enabled{feature="forms"} 1' in client.get("/metrics").text

        resp = client.put(
            "/admin/api/v1/feature-switches/forms",
            json={"enabled": False, "reason": "计划维护"},
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert data["key"] == "forms" and data["env_default"] is True
        assert data["effective"] is False and data["override"] is False
        assert data["source"] == "runtime" and data["updated_by"] == "admin"
        assert data["reason"] == "计划维护" and data["updated_at"]

        listed = client.get("/admin/api/v1/feature-switches")
        assert listed.status_code == 200
        items = listed.json()["data"]
        assert len(items) == len(FEATURE_SWITCHES) == 9
        for item in items:
            assert set(item) == STATUS_KEYS
        by_key = {item["key"]: item for item in items}
        assert by_key["forms"]["source"] == "runtime"
        assert by_key["dashboards"]["source"] == "env"
        assert by_key["dashboards"]["override"] is None
        assert by_key["dashboards"]["effective"] is True

        # Effective state changes immediately for health, metrics, middleware and services.
        assert client.get("/healthz").json()["features"]["forms"] is False
        assert 'aiis_feature_enabled{feature="forms"} 0' in client.get("/metrics").text
        blocked = client.get("/api/v1/forms/F1/schema")
        assert blocked.status_code == 503
        assert blocked.json()["code"] == ErrorCode.FEATURE_DISABLED
        assert blocked.json()["data"]["feature"] == "forms"
        assert blocked.headers.get("Retry-After") == "60"
        html_blocked = client.get("/f/demo/F1")
        assert html_blocked.status_code == 503 and "FEATURE_DISABLED" in html_blocked.text
        zh_blocked = client.get("/f/demo/F1", headers={"Accept-Language": "zh"})
        assert zh_blocked.status_code == 503 and "托管表单与附件已关停" in zh_blocked.text
        assert disabled_feature_for_request(settings, "GET", "/api/v1/forms/F1/schema") is not None
        assert is_feature_enabled(settings, "forms") is False
        with pytest.raises(AppError) as ei:
            ensure_feature_enabled(settings, "forms")
        assert ei.value.code == ErrorCode.FEATURE_DISABLED

        # Other switches remain enabled; reset restores the env default.
        assert client.get("/admin/api/v1/packs").status_code == 200
        assert client.delete("/admin/api/v1/feature-switches/forms").status_code == 409
        reset = client.delete("/admin/api/v1/feature-switches/forms?confirm=true")
        assert reset.status_code == 200, reset.text
        reset_data = reset.json()["data"]
        assert reset_data["effective"] is True and reset_data["override"] is None
        assert reset_data["source"] == "env" and reset_data["updated_by"] is None
        assert client.get("/healthz").json()["features"]["forms"] is True
        assert 'aiis_feature_enabled{feature="forms"} 1' in client.get("/metrics").text
        assert client.get("/api/v1/forms/F1/schema").status_code == 401


def test_runtime_override_persists_across_app_restart_and_cache_refresh(tmp_path, monkeypatch):
    settings = _settings(tmp_path, feature_forms_enabled=False)
    with TestClient(create_app(settings)) as client1:
        _login_api(client1)
        # Env default false without override, then override to enabled.
        assert client1.get("/healthz").json()["features"]["forms"] is False
        put = client1.put(
            "/admin/api/v1/feature-switches/forms", json={"enabled": True, "reason": "恢复"},
        )
        assert put.status_code == 200, put.text
        assert client1.get("/healthz").json()["features"]["forms"] is True
        assert client1.get("/api/v1/forms/F1/schema").status_code == 401

    # New app process/instance loads the persisted override from DB at startup.
    with TestClient(create_app(_settings(tmp_path, feature_forms_enabled=False))) as client2:
        assert client2.get("/healthz").json()["features"]["forms"] is True
        assert 'aiis_feature_enabled{feature="forms"} 1' in client2.get("/metrics").text
        assert client2.get("/api/v1/forms/F1/schema").status_code != 503

        # Simulate another process mutating the DB; lazy TTL refresh picks it up.
        monkeypatch.setattr(runtime_switches_module, "REFRESH_TTL_SECONDS", 0.0)
        with client2.app.state.session_factory() as db:
            row = db.query(RuntimeFeatureSwitch).filter_by(feature_key="forms").one()
            row.enabled = False
            db.commit()
        assert client2.get("/healthz").json()["features"]["forms"] is False
        assert client2.get("/api/v1/forms/F1/schema").status_code == 503

        _login_api(client2)
        reset = client2.delete("/admin/api/v1/feature-switches/forms?confirm=true")
        assert reset.status_code == 200, reset.text
        assert reset.json()["data"]["effective"] is False  # env default false
        assert client2.get("/healthz").json()["features"]["forms"] is False

    # Clearing persists; a further new app falls back to the env default.
    with TestClient(create_app(_settings(tmp_path, feature_forms_enabled=False))) as client3:
        assert client3.get("/healthz").json()["features"]["forms"] is False
        with client3.app.state.session_factory() as db:
            assert db.query(RuntimeFeatureSwitch).count() == 0


def test_feature_switch_api_permissions_validation_and_audit(tmp_path):
    app = create_app(_settings(tmp_path))
    with TestClient(app) as anon:
        assert anon.get("/admin/api/v1/feature-switches").status_code == 401
        assert anon.put(
            "/admin/api/v1/feature-switches/forms", json={"enabled": False},
        ).status_code == 401
        assert anon.delete("/admin/api/v1/feature-switches/forms").status_code == 401

    with TestClient(app) as admin:
        _login_api(admin)
        tid = _create_tenant(admin, "sw")["id"]
    _add_user(app, "sw-admin", "tenant_admin", tenant_id=tid)

    for username, password in (("owner-sw", "OwnerPass123"), ("sw-admin", "UserPass123")):
        with TestClient(app) as tenant_client:
            _login_api(tenant_client, username, password)
            assert tenant_client.get("/admin/api/v1/feature-switches").status_code == 403
            assert tenant_client.put(
                "/admin/api/v1/feature-switches/forms", json={"enabled": False},
            ).status_code == 403
            assert tenant_client.delete("/admin/api/v1/feature-switches/forms").status_code == 403

    with TestClient(app) as admin:
        _login_api(admin)
        for key in ("unknown", "forms;drop"):
            resp = admin.put(f"/admin/api/v1/feature-switches/{key}", json={"enabled": False})
            assert resp.status_code == 422, resp.text
            assert resp.json()["code"] == ErrorCode.VALIDATION_ERROR
            resp = admin.delete(f"/admin/api/v1/feature-switches/{key}?confirm=true")
            assert resp.status_code == 422
        for body in ({}, {"enabled": "maybe"}, {"enabled": "false"}, {"enabled": None},
                     {"enabled": False, "reason": 123}, {"enabled": False, "extra": 1}, []):
            resp = admin.put("/admin/api/v1/feature-switches/forms", json=body)
            assert resp.status_code == 422, (body, resp.text)

        upd = admin.put(
            "/admin/api/v1/feature-switches/forms",
            json={"enabled": False, "reason": "reason-a"},
        )
        assert upd.status_code == 200, upd.text
        upd_again = admin.put(
            "/admin/api/v1/feature-switches/forms",
            json={"enabled": True, "reason": "reason-b"},
        )
        assert upd_again.status_code == 200, upd_again.text
        reset = admin.delete("/admin/api/v1/feature-switches/forms?confirm=true")
        assert reset.status_code == 200, reset.text

        with app.state.session_factory() as db:
            updates = (
                db.query(RuntimeAuditLog)
                .filter_by(action="feature_switch.update", object_type="feature_switch")
                .order_by(RuntimeAuditLog.id.asc()).all()
            )
            assert len(updates) == 2
            first, second = updates
            assert first.object_id == "forms" and first.actor_id == "admin"
            assert first.reason == "reason-a"
            assert first.before_json["override"] is None
            assert first.after_json["override"] is False
            assert first.after_json["source"] == "runtime"
            assert second.before_json["override"] is False
            assert second.after_json["override"] is True
            assert second.reason == "reason-b"
            resets = (
                db.query(RuntimeAuditLog)
                .filter_by(action="feature_switch.reset", object_type="feature_switch")
                .all()
            )
            assert len(resets) == 1
            assert resets[0].object_id == "forms" and resets[0].actor_id == "admin"
            assert resets[0].before_json["override"] is True
            assert resets[0].after_json["override"] is None
            assert resets[0].after_json["source"] == "env"

        audit_api = admin.get(
            "/admin/api/v1/audit-logs", params={"action": "feature_switch.update"},
        )
        assert audit_api.status_code == 200
        assert audit_api.json()["data"]["total"] == 2


def test_console_switches_page_toggle_reset_and_permissions(tmp_path):
    app = create_app(_settings(tmp_path))
    with TestClient(app) as admin:
        _login_api(admin)
        tid = _create_tenant(admin, "csw")["id"]
        page = admin.get("/console/switches")
        assert page.status_code == 200
        for key in FEATURE_SWITCHES:
            assert key in page.text
            assert f"/console/switches/{key}" in page.text
        assert "托管表单与附件" in page.text
        assert "环境默认" in page.text
        assert "/console/switches/forms/reset" not in page.text
        assert "/console/switches" in admin.get("/console/").text

        toggled = admin.post(
            "/console/switches/forms",
            data={"enabled": "false", "reason": "页面切换"},
            follow_redirects=False,
        )
        assert toggled.status_code == 303
        assert toggled.headers["location"].startswith("/console/switches?")
        page = admin.get("/console/switches")
        assert "运行时覆盖" in page.text and "页面切换" in page.text
        assert "admin" in page.text
        assert "/console/switches/forms/reset" in page.text
        assert admin.get("/healthz").json()["features"]["forms"] is False

        csrf = admin.post(
            "/console/switches/forms",
            data={"enabled": "true"},
            headers={"Origin": "https://evil.example"},
            follow_redirects=False,
        )
        assert csrf.status_code == 403 and "CSRF_FAILED" in csrf.text
        assert admin.get("/healthz").json()["features"]["forms"] is False

        bad = admin.post(
            "/console/switches/nope", data={"enabled": "false"}, follow_redirects=False,
        )
        assert bad.status_code == 303 and "error=" in bad.headers["location"]
        assert "未知的功能开关" in admin.get(bad.headers["location"]).text
        bad_value = admin.post(
            "/console/switches/forms", data={"enabled": "maybe"}, follow_redirects=False,
        )
        assert bad_value.status_code == 303 and "error=" in bad_value.headers["location"]

        missing_confirm = admin.post("/console/switches/forms/reset", follow_redirects=False)
        assert missing_confirm.status_code == 303 and "error=" in missing_confirm.headers["location"]
        reset = admin.post("/console/switches/forms/reset", data={"confirm": "1"},
                           follow_redirects=False)
        assert reset.status_code == 303
        assert reset.headers["location"].startswith("/console/switches?message=")
        page = admin.get("/console/switches")
        assert "/console/switches/forms/reset" not in page.text
        assert admin.get("/healthz").json()["features"]["forms"] is True
        with app.state.session_factory() as db:
            actions = [
                row.action for row in db.query(RuntimeAuditLog)
                .filter_by(object_type="feature_switch").order_by(RuntimeAuditLog.id).all()
            ]
        assert actions == ["feature_switch.update", "feature_switch.reset"]

    _add_user(app, "csw-admin", "tenant_admin", tenant_id=tid)
    for username, password in (("owner-csw", "OwnerPass123"), ("csw-admin", "UserPass123")):
        with TestClient(app) as tenant_client:
            _console_login(tenant_client, username, password)
            denied = tenant_client.get("/console/switches", follow_redirects=False)
            assert denied.status_code == 303
            assert denied.headers["location"].startswith("/console/audit?error=")
            assert "仅平台管理员" in tenant_client.get(denied.headers["location"]).text
            assert "/console/switches" not in tenant_client.get("/console/audit").text
            denied_post = tenant_client.post(
                "/console/switches/forms", data={"enabled": "false"},
                follow_redirects=False,
            )
            assert denied_post.status_code == 303
            assert denied_post.headers["location"].startswith("/console/audit?error=")
        with app.state.session_factory() as db:
            assert db.query(RuntimeFeatureSwitch).count() == 0


def test_migration_0006_upgrade_downgrade_chain(tmp_path):
    db_path = tmp_path / "migration-0006.db"
    env = {**os.environ, "DATABASE_URL": f"sqlite:///{db_path}"}

    def alembic(*args: str):
        proc = subprocess.run(
            [sys.executable, "-m", "alembic", *args],
            cwd=ROOT, env=env, capture_output=True, text=True, timeout=60,
        )
        assert proc.returncode == 0, proc.stderr
        return proc

    import sqlite3

    alembic("upgrade", "head")
    con = sqlite3.connect(db_path)
    try:
        columns = {row[1] for row in con.execute(
            "PRAGMA table_info(erik_runtime_feature_switch)"
        )}
        indexes = {row[1] for row in con.execute(
            "PRAGMA index_list(erik_runtime_feature_switch)"
        )}
        table_sql = con.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' "
            "AND name='erik_runtime_feature_switch'"
        ).fetchone()[0]
        version = con.execute("SELECT version_num FROM alembic_version").fetchone()
    finally:
        con.close()
    assert {"id", "feature_key", "enabled", "reason", "updated_by",
            "created_at", "updated_at"} <= columns
    assert "uq_runtime_feature_switch_key" in table_sql
    assert any(name.startswith("sqlite_autoindex_erik_runtime_feature_switch") for name in indexes)
    assert version == ("0015",)

    alembic("downgrade", "0005")
    con = sqlite3.connect(db_path)
    try:
        tables = {row[0] for row in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )}
        version = con.execute("SELECT version_num FROM alembic_version").fetchone()
    finally:
        con.close()
    assert "erik_runtime_feature_switch" not in tables
    assert version == ("0005",)
