"""Production hardening: CSRF/security headers, fail-closed secret references and switch metrics."""
from __future__ import annotations

from fastapi.testclient import TestClient

from app.config import Settings
from app.errors import ErrorCode
from app.main import create_app
from app import secrets as secrets_module
from app.secrets import resolve_secret_ref
from app.v1.agents import providers as providers_module


def _settings(tmp_path, **overrides) -> Settings:
    values = {
        "database_url": f"sqlite:///{tmp_path}/hardening.db",
        "adapter_mode": "memory",
        "secret_key": "test-secret",
        "bootstrap_admin_username": "admin",
        "bootstrap_admin_password": "AdminPass123",
        "app_env": "test",
    }
    values.update(overrides)
    return Settings(**values)


def test_security_headers_and_csrf_origin_guard(tmp_path):
    settings = _settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        health = client.get("/healthz")
        assert health.status_code == 200
        assert health.headers["X-Content-Type-Options"] == "nosniff"
        assert health.headers["X-Frame-Options"] == "DENY"
        assert health.headers["Referrer-Policy"] == "strict-origin-when-cross-origin"
        assert "frame-ancestors 'none'" in health.headers["Content-Security-Policy"]
        assert "Strict-Transport-Security" not in health.headers

        evil = client.post(
            "/admin/api/v1/auth/login",
            json={"username": "admin", "password": "AdminPass123"},
            headers={"Origin": "https://evil.example"},
        )
        assert evil.status_code == 403
        assert evil.json()["code"] == ErrorCode.CSRF_FAILED

        evil_html = client.post(
            "/console/login", data={"username": "admin", "password": "AdminPass123"},
            headers={"Origin": "https://evil.example"},
        )
        assert evil_html.status_code == 403
        assert "CSRF_FAILED" in evil_html.text

        bad_referer = client.post(
            "/admin/api/v1/auth/login",
            json={"username": "admin", "password": "AdminPass123"},
            headers={"Referer": "https://evil.example/page"},
        )
        assert bad_referer.status_code == 403

        good = client.post(
            "/console/login", data={"username": "admin", "password": "AdminPass123"},
            headers={"Origin": "http://testserver"}, follow_redirects=False,
        )
        assert good.status_code == 303

        # Platform callbacks are cross-origin by design and are not CSRF-blocked here,
        # but unsigned callbacks must fail closed.
        callback = client.post(
            "/api/v1/platform/memory/callback", json={},
            headers={"Origin": "https://platform.example"},
        )
        assert callback.status_code == 401
        assert callback.json()["code"] == ErrorCode.PLATFORM_AUTH_FAILED


def test_production_security_headers_include_hsts(tmp_path):
    settings = _settings(
        tmp_path, app_env="production",
        secret_key="prod-hardening-secret-0123456789",
        snapshot_encryption_key="prod-snapshot-key",
        allow_memory_adapter_in_production=True,
        db_auto_init=True,
    )
    with TestClient(create_app(settings)) as client:
        resp = client.get("/healthz")
        assert resp.status_code == 200
        assert resp.headers["Strict-Transport-Security"] == "max-age=31536000; includeSubDomains"


def test_feature_switch_metrics_exposed(tmp_path, monkeypatch):
    settings = _settings(tmp_path, feature_forms_enabled=False)
    with TestClient(create_app(settings)) as client:
        metrics = client.get("/metrics")
        assert metrics.status_code == 200
        assert 'aiis_feature_enabled{feature="forms"} 0' in metrics.text
        assert 'aiis_feature_enabled{feature="dashboards"} 1' in metrics.text


def test_scheduler_loop_is_wired_and_exposed(tmp_path):
    settings = _settings(tmp_path, scheduler_enabled=True, scheduler_interval_seconds=3600)
    with TestClient(create_app(settings)) as client:
        health = client.get("/healthz")
        assert health.status_code == 200
        scheduler = health.json()["scheduler"]
        assert scheduler["status"] == "running" and scheduler["mode"] == "apscheduler"
        assert scheduler["interval_seconds"] == 3600
        metrics = client.get("/metrics")
        assert "aiis_scheduler_running 1" in metrics.text
        assert "aiis_scheduler_loops_total" in metrics.text


def test_secret_reference_resolver_fails_closed_for_unconfigured_providers(monkeypatch):
    warnings: list[str] = []
    monkeypatch.setattr(
        secrets_module.logger, "warning",
        lambda message, *args, **kwargs: warnings.append(str(message) % args if args else str(message)),
    )
    monkeypatch.setenv("AIIS_TEST_SECRET", "s3cret")
    assert resolve_secret_ref("env:AIIS_TEST_SECRET") == "s3cret"
    assert resolve_secret_ref("env:AIIS_TEST_MISSING") is None
    assert resolve_secret_ref("raw-key-value") == "raw-key-value"
    for ref in ("vault:secret/data/x", "kms:alias/foo", "secret:bar"):
        assert resolve_secret_ref(ref) is None
        assert providers_module.resolve_secret_ref(ref) is None
    assert any("not configured" in message for message in warnings)
