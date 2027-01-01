"""Business feature shutdown switches: config, routing guard and service hooks."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.adapters.base import AdapterContext
from app.config import Settings
from app.errors import AppError, ErrorCode
from app.feature_switches import (
    FEATURE_SWITCHES, disabled_feature_for_request, ensure_feature_enabled, feature_status,
)
from app.main import create_app
from app.v1.agents.qa import QAService
from app.v1.agents.runner import AgentRunner
from app.v1.flow import notifications as notifications_module
from app.v1.flow.notifications import NotificationService


def _settings(**overrides) -> Settings:
    return Settings(
        adapter_mode="memory",
        secret_key="test-secret",
        bootstrap_admin_username="admin",
        bootstrap_admin_password="AdminPass123",
        app_env="test",
        **overrides,
    )


def test_feature_switch_defaults_and_path_matching():
    defaults = Settings()
    assert all(feature_status(defaults).values())
    assert set(feature_status(defaults)) == set(FEATURE_SWITCHES)

    off = Settings(**{f.setting: False for f in FEATURE_SWITCHES.values()})
    cases = {
        ("GET", "/api/v1/forms/F1/schema"): "forms",
        ("GET", "/f/demo/F1"): "forms",
        ("GET", "/api/v1/attachments/1/download"): "forms",
        ("GET", "/api/v1/lookup/test_project"): "forms",
        ("GET", "/api/v1/meta/manifest"): "forms",
        ("GET", "/api/v1/work-calendar"): "forms",
        ("GET", "/messages/demo"): "forms",
        ("GET", "/api/v1/notifications"): "forms",
        ("POST", "/api/v1/notifications/rec_1/read"): "forms",
        ("GET", "/api/v1/me/notification-preferences"): "forms",
        ("PUT", "/api/v1/me/notification-preferences"): "forms",
        ("GET", "/api/v1/approvals/order/1"): "forms",
        ("POST", "/api/v1/approvals/order/1/approve"): "forms",
        ("GET", "/dashboard/demo/DB1"): "dashboards",
        ("GET", "/api/v1/dashboards/DB1/data"): "dashboards",
        ("POST", "/api/v1/qa/ask"): "ai",
        ("GET", "/qa/demo"): "ai",
        ("POST", "/api/v1/platform/memory/callback"): "callbacks",
        ("GET", "/admin/api/v1/tenants/1/import/template/test_project"): "imports",
        ("POST", "/console/tenants/1/import"): "imports",
        ("POST", "/admin/api/v1/tenants/1/data-requests"): "compliance",
        ("POST", "/admin/api/v1/tenants/1/backup"): "compliance",
        ("GET", "/admin/api/v1/snapshots/1/verify"): "compliance",
        ("GET", "/admin/api/v1/tenants/1/wecom-template"): "wecom_template",
        ("POST", "/console/tenants/1/wecom-template/takeover"): "wecom_template",
        ("POST", "/admin/api/v1/packs/validate"): "pack_lifecycle",
        ("PUT", "/admin/api/v1/platform-capability/memory/forms"): "pack_lifecycle",
        ("POST", "/admin/api/v1/tenants/1/pack-install"): "pack_lifecycle",
        ("POST", "/admin/api/v1/tenants/1/pack-overrides"): "pack_lifecycle",
        ("POST", "/admin/api/v1/pack-switch/1/approve"): "pack_lifecycle",
        ("POST", "/admin/api/v1/archives/1/cleanup"): "pack_lifecycle",
        ("POST", "/admin/api/v1/tenants/1/drift/inspect"): "pack_lifecycle",
        ("POST", "/console/tenants/1/upgrade-execute"): "pack_lifecycle",
        ("POST", "/console/switch/1/approve"): "pack_lifecycle",
    }
    for (method, path), expected in cases.items():
        feature = disabled_feature_for_request(off, method, path)
        assert feature is not None and feature.key == expected, (method, path, feature)

    allowed = [
        ("GET", "/healthz"),
        ("GET", "/metrics"),
        ("GET", "/admin/api/v1/packs"),
        ("GET", "/admin/api/v1/tenants/1/pack-overrides"),
        ("GET", "/admin/api/v1/tenants/1/drift"),
        ("GET", "/console/tenants/1"),
    ]
    for method, path in allowed:
        assert disabled_feature_for_request(off, method, path) is None

    assert disabled_feature_for_request(defaults, "GET", "/api/v1/forms/F1/schema") is None
    with pytest.raises(AppError) as ei:
        ensure_feature_enabled(off, "forms")
    assert ei.value.code == ErrorCode.FEATURE_DISABLED and ei.value.status_code == 503
    ensure_feature_enabled(defaults, "forms")


def test_http_guards_return_503_and_healthz_exposes_switches(tmp_path):
    overrides = {f.setting: False for f in FEATURE_SWITCHES.values()}
    settings = _settings(database_url=f"sqlite:///{tmp_path}/features.db", **overrides)
    with TestClient(create_app(settings)) as client:
        cases = [
            ("GET", "/api/v1/forms/F1/schema", None, "forms"),
            ("GET", "/api/v1/notifications", None, "forms"),
            ("POST", "/api/v1/notifications/rec_1/read", {}, "forms"),
            ("GET", "/api/v1/me/notification-preferences", None, "forms"),
            ("PUT", "/api/v1/me/notification-preferences", {"subscribed": True}, "forms"),
            ("GET", "/api/v1/dashboards/DB1/data", None, "dashboards"),
            ("POST", "/api/v1/qa/ask", {"question": "hi"}, "ai"),
            ("POST", "/api/v1/platform/memory/callback", {}, "callbacks"),
            ("GET", "/admin/api/v1/tenants/1/import/template/test_project", None, "imports"),
            ("POST", "/admin/api/v1/tenants/1/data-requests", {}, "compliance"),
            ("GET", "/admin/api/v1/tenants/1/wecom-template", None, "wecom_template"),
            ("POST", "/admin/api/v1/packs/validate", {}, "pack_lifecycle"),
        ]
        for method, path, payload, expected in cases:
            resp = client.request(method, path, json=payload) if payload is not None else client.request(method, path)
            assert resp.status_code == 503, (path, resp.status_code, resp.text)
            body = resp.json()
            assert body["code"] == ErrorCode.FEATURE_DISABLED
            assert body["data"]["feature"] == expected
            assert resp.headers.get("Retry-After") == "60"
            assert resp.headers.get("X-Request-ID")

        html = client.get("/f/demo/F1")
        assert html.status_code == 503 and "FEATURE_DISABLED" in html.text
        messages_html = client.get("/messages/demo")
        assert messages_html.status_code == 503 and "FEATURE_DISABLED" in messages_html.text
        zh_headers = {"Accept-Language": "zh-CN,zh;q=0.9"}
        html_zh = client.get("/f/demo/F1", headers=zh_headers)
        assert html_zh.status_code == 503 and "托管表单与附件已关停" in html_zh.text
        messages_zh = client.get("/messages/demo", headers=zh_headers)
        assert messages_zh.status_code == 503 and "托管表单与附件已关停" in messages_zh.text
        admin = client.get("/admin/api/v1/packs")
        assert admin.status_code == 401  # read-only stays reachable; auth applies
        health = client.get("/healthz")
        assert health.status_code == 200
        assert all(v is False for v in health.json()["features"].values())


def test_ai_service_hooks_respect_switch():
    disabled = Settings(feature_ai_enabled=False)
    qa = object.__new__(QAService)
    qa.runner = SimpleNamespace(settings=disabled)
    with pytest.raises(AppError) as ei:
        asyncio.run(qa.ask("问题"))
    assert ei.value.code == ErrorCode.FEATURE_DISABLED

    runner = object.__new__(AgentRunner)
    runner.settings = disabled
    with pytest.raises(AppError) as ei:
        asyncio.run(runner.run("agent"))
    assert ei.value.code == ErrorCode.FEATURE_DISABLED


def test_notification_dispatch_is_skipped_when_disabled(monkeypatch):
    svc = NotificationService(
        adapter=object(),
        ctx=AdapterContext(tenant_id=1, platform="memory", request_id="feature-test"),
        table_refs={},
        channel_senders={},
    )
    monkeypatch.setattr(
        notifications_module, "get_settings", lambda: Settings(feature_notifications_enabled=False),
    )
    result = asyncio.run(svc.dispatch_due())
    assert result["disabled"] is True and result["skipped"] == "feature_disabled"
    assert result["processed"] == 0
