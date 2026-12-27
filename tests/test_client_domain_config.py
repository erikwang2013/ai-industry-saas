"""Configurable client-facing API and platform interface domains."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.adapters.dingtalk import HttpDingTalkGateway
from app.adapters.feishu_gateway import HttpFeishuGateway
from app.adapters.wecom_gateway import HttpWeComGateway
from app.adapters.registry import reset_adapters
from app.client_urls import join_url, normalize_base_url
from app.config import Settings
from app.main import create_app
from app.v1.api import forms as forms_router_module
from test_hosted_forms import _auth, _create_project, _setup, _token


def _settings(tmp_path, **overrides) -> Settings:
    values = dict(
        database_url=f"sqlite:///{tmp_path}/client-domain.db",
        adapter_mode="memory",
        secret_key="client-domain-secret",
        bootstrap_admin_username="admin",
        bootstrap_admin_password="AdminPass123",
        app_env="test",
    )
    values.update(overrides)
    return Settings(**values)


def test_client_and_platform_base_urls_normalized_and_validated():
    settings = Settings(
        client_api_base_url="https://api.example.com/prefix/",
        dingtalk_api_base_url="https://dt.example/",
        feishu_api_base_url="https://fs.example/base/",
        wecom_api_base_url="https://wc.example/",
    )
    assert settings.client_api_base_url == "https://api.example.com/prefix"
    assert settings.dingtalk_api_base_url == "https://dt.example"
    assert settings.feishu_api_base_url == "https://fs.example/base"
    assert settings.wecom_api_base_url == "https://wc.example"
    for bad in (
        "ftp://api.example.com",
        "https://user:pass@api.example.com",
        "https://api.example.com/?x=1",
        "https://api.example.com/#frag",
        "not-a-url",
    ):
        with pytest.raises(ValidationError):
            Settings(client_api_base_url=bad)
    assert normalize_base_url("  https://api.example.com/  ") == "https://api.example.com"
    assert normalize_base_url("") == ""
    assert join_url("", "/api/v1/forms") == "/api/v1/forms"
    assert join_url("https://api.example.com/base", "/api/v1/forms") == "https://api.example.com/base/api/v1/forms"


def test_platform_gateways_use_configured_domains_with_explicit_override():
    settings = Settings(
        dingtalk_api_base_url="https://dt.example/",
        feishu_api_base_url="https://fs.example",
        wecom_api_base_url="https://wc.example/",
    )
    assert HttpDingTalkGateway("k", "s", settings=settings).base_url == "https://dt.example"
    assert HttpFeishuGateway("a", "s", settings=settings).base_url == "https://fs.example"
    assert HttpWeComGateway("c", "s", settings=settings).base_url == "https://wc.example"
    assert HttpDingTalkGateway(
        "k", "s", base_url="https://override.example/", settings=settings
    ).base_url == "https://override.example"
    assert HttpFeishuGateway(
        "a", "s", base_url="https://override.example", settings=settings
    ).base_url == "https://override.example"
    assert HttpWeComGateway(
        "c", "s", base_url="https://override.example", settings=settings
    ).base_url == "https://override.example"


def test_hosted_pages_and_attachment_links_use_configured_client_domain(tmp_path):
    reset_adapters()
    settings = _settings(tmp_path, client_api_base_url="https://api.example.test/prefix/")
    app = create_app(settings)
    app.include_router(forms_router_module.router)
    app.state.upload_root = tmp_path / "uploads"
    with TestClient(app) as client:
        tenant = _setup(client, tmp_path)
        token = _token(settings, tenant, ["R1"], user_id="u1")
        created = _create_project(client, token, {"test_no": "CD-1", "title": "Client domain"})
        rid = created["record"]["record_id"]

        page = client.get("/f/acme/F1", params={"token": token, "record_id": rid})
        assert page.status_code == 200
        assert 'const API_BASE = "https://api.example.test/prefix"' in page.text
        assert "https://api.example.test/prefix/api/v1/forms/F1/submit" in page.text

        upload = client.post(
            "/api/v1/attachments", headers=_auth(token),
            data={"tenant_code": "acme", "form_code": "F1", "business_type": "test_project",
                  "business_id": rid, "field_code": "files"},
            files={"file": ("client.txt", b"payload", "text/plain")},
        )
        assert upload.status_code == 200, upload.text
        meta = upload.json()["data"]
        assert meta["download_url"] == (
            f"https://api.example.test/prefix/api/v1/attachments/{meta['id']}/download"
        )
        assert meta["url"] == meta["download_url"]

        messages = client.get("/messages/acme", headers=_auth(token))
        assert messages.status_code == 200
        assert 'var API_BASE = "https://api.example.test/prefix";' in messages.text


def test_openapi_servers_expose_configured_client_domain(tmp_path):
    app = create_app(_settings(tmp_path, client_api_base_url="https://api.example.test/api/"))
    with TestClient(app) as client:
        spec = client.get("/openapi.json").json()
    assert spec["servers"] == [{"url": "https://api.example.test/api"}]
    default_dir = tmp_path / "default"
    default_dir.mkdir()
    default_app = create_app(_settings(default_dir))
    with TestClient(default_app) as client:
        assert "servers" not in client.get("/openapi.json").json()


def test_client_cors_origins_configurable_for_cross_domain_clients(tmp_path):
    settings = _settings(
        tmp_path,
        client_api_base_url="https://api.example.test",
        client_cors_origins="https://app.example.test/, https://admin.example.test",
    )
    assert settings.client_cors_origins == "https://app.example.test,https://admin.example.test"
    with pytest.raises(ValidationError):
        Settings(client_cors_origins="https://app.example.test/path")
    app = create_app(settings)
    with TestClient(app) as client:
        allowed = client.get("/healthz", headers={"Origin": "https://app.example.test"})
        assert allowed.headers.get("access-control-allow-origin") == "https://app.example.test"
        denied = client.get("/healthz", headers={"Origin": "https://evil.example.test"})
        assert "access-control-allow-origin" not in denied.headers
        preflight = client.options(
            "/api/v1/forms/F1/submit",
            headers={
                "Origin": "https://app.example.test",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "X-Form-Token,Content-Type",
            },
        )
        assert preflight.status_code in (200, 204)
        assert preflight.headers.get("access-control-allow-origin") == "https://app.example.test"
