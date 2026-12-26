"""Console LLM configuration tests: admin API, Console page, storage and runtime resolution."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.adapters.registry import reset_adapters
from app.config import Settings
from app.main import create_app
from app.models import ConsoleUser, LlmConfig, RuntimeAuditLog
from app.security import hash_password
from app.v1.agents.provider_catalog import PROVIDER_PRESETS
from app.v1.agents.providers import AnthropicProvider, OpenAICompatibleProvider
from app.v1.llm_config import LlmConfigService, build_llm_provider

SECRET = "sk-console-super-secret"


@pytest.fixture(autouse=True)
def _clean_llm_env(monkeypatch):
    keys = {"LLM_PROVIDER", "LLM_BASE_URL", "LLM_MODEL", "LLM_API_KEY",
            "OPENAI_BASE_URL", "ANTHROPIC_BASE_URL", "AZURE_OPENAI_API_VERSION"}
    for preset in PROVIDER_PRESETS.values():
        keys.update(preset.env_keys)
        keys.update(preset.base_url_env)
        keys.update(preset.model_env)
        keys.add(f"{preset.name.upper()}_MODEL")
        keys.add(f"{preset.name.upper()}_BASE_URL")
    for key in keys:
        monkeypatch.delenv(key, raising=False)


@pytest.fixture
def settings(tmp_path):
    return Settings(
        database_url=f"sqlite:///{tmp_path}/llm_config.db",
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


def _login_api(client: TestClient, username: str = "admin", password: str = "AdminPass123"):
    return client.post("/admin/api/v1/auth/login", json={"username": username, "password": password})


def _console_login(client: TestClient, username: str = "admin", password: str = "AdminPass123") -> None:
    resp = client.post("/console/login", data={"username": username, "password": password},
                       follow_redirects=False)
    assert resp.status_code == 303


def _add_user(app, username: str, role: str, tenant_id: int | None = None,
              password: str = "UserPass123") -> None:
    with app.state.session_factory() as db:
        db.add(ConsoleUser(
            tenant_id=tenant_id, username=username, name=username, role=role,
            password_hash=hash_password(password), must_change_password=False, status="active",
        ))
        db.commit()


def test_llm_config_auth_catalog_and_validation(app, client):
    with TestClient(app) as anon:
        assert anon.get("/admin/api/v1/llm-config").status_code == 401
        assert anon.put("/admin/api/v1/llm-config", json={"provider": "deepseek"}).status_code == 401
        assert anon.get("/admin/api/v1/llm-config/providers").status_code == 401

    assert _login_api(client).status_code == 200
    providers = client.get("/admin/api/v1/llm-config/providers")
    assert providers.status_code == 200
    names = {p["name"] for p in providers.json()["data"]["providers"]}
    assert {"openai", "anthropic", "gemini", "deepseek", "qwen", "zhipu",
            "moonshot", "doubao", "hunyuan", "ernie"} <= names

    for body in (
        {"provider": "not-a-provider"},
        {"provider": "deepseek", "base_url": "ftp://bad.example/v1"},
        {"provider": "deepseek", "base_url": "https://user:pass@proxy.example/v1"},
        {"provider": "deepseek", "timeout_seconds": 0},
        {"provider": "deepseek", "timeout_seconds": 500},
        {"provider": "deepseek", "max_retries": 5},
        {"provider": "azure_openai", "model": "deploy"},
        {"provider": "azure_openai", "base_url": "https://demo.openai.azure.com"},
    ):
        resp = client.put("/admin/api/v1/llm-config", json=body)
        assert resp.status_code == 422, (body, resp.text)
        assert resp.json()["code"] == "VALIDATION_ERROR"
    with app.state.session_factory() as db:
        assert db.query(LlmConfig).count() == 0

    _add_user(app, "owner-llm", "tenant_owner")
    with TestClient(app) as owner:
        assert _login_api(owner, "owner-llm", "UserPass123").status_code == 200
        assert owner.get("/admin/api/v1/llm-config").status_code == 403
        assert owner.put("/admin/api/v1/llm-config", json={"provider": "deepseek"}).status_code == 403
        assert owner.get("/admin/api/v1/llm-config/providers").status_code == 403
        _console_login(owner, "owner-llm", "UserPass123")
        page = owner.get("/console/llm", follow_redirects=False)
        assert page.status_code == 303 and "/console/audit" in page.headers["location"]
        posted = owner.post("/console/llm", data={"provider": "deepseek"}, follow_redirects=False)
        assert posted.status_code == 303 and "error=" in posted.headers["location"]


def test_llm_config_update_encrypts_key_masks_and_audits(app, client):
    assert _login_api(client).status_code == 200
    initial = client.get("/admin/api/v1/llm-config").json()["data"]
    assert initial["configured"] is False and initial["source"] == "env"
    assert initial["effective"]["provider"] == "anthropic"

    updated = client.put("/admin/api/v1/llm-config", json={
        "provider": "deepseek", "base_url": "https://proxy.example/v1/",
        "model": "deepseek-chat", "api_key": SECRET,
        "timeout_seconds": 20, "max_retries": 1, "enabled": True,
    })
    assert updated.status_code == 200, updated.text
    data = updated.json()["data"]
    assert data["provider"] == "deepseek" and data["provider_label"].startswith("DeepSeek")
    assert data["base_url"] == "https://proxy.example/v1"
    assert data["api_key_configured"] is True and data["api_key_masked"] == "********"
    assert data["effective"]["api_key_source"] == "config_encrypted"
    assert data["effective"]["timeout_seconds"] == 20
    assert data["effective"]["max_retries"] == 1
    assert SECRET not in updated.text

    with app.state.session_factory() as db:
        row = db.query(LlmConfig).one()
        assert row.provider == "deepseek" and row.base_url == "https://proxy.example/v1"
        assert row.api_key_ref is None and row.api_key_enc
        assert SECRET not in row.api_key_enc
        service = LlmConfigService(db, app.state.settings)
        assert service.resolve_row_key(row) == (SECRET, "config_encrypted")
        audit = db.query(RuntimeAuditLog).filter_by(action="llm_config.update").one()
        assert audit.object_type == "llm_config" and audit.result == "ok"
        assert audit.before_json is None
        assert audit.after_json["provider"] == "deepseek"
        assert audit.after_json["api_key_configured"] is True
        assert SECRET not in json.dumps(audit.after_json)

    # Partial update (model only) keeps the existing key
    partial = client.put("/admin/api/v1/llm-config", json={"model": "deepseek-reasoner"})
    assert partial.status_code == 200, partial.text
    assert partial.json()["data"]["model"] == "deepseek-reasoner"
    assert partial.json()["data"]["api_key_configured"] is True

    # env: reference mode stores only the reference and resolves at runtime
    ref = client.put("/admin/api/v1/llm-config", json={"api_key": "env:TEST_CONSOLE_LLM_KEY"})
    assert ref.status_code == 200, ref.text
    assert ref.json()["data"]["api_key_ref"] == "env:TEST_CONSOLE_LLM_KEY"
    assert ref.json()["data"]["api_key_configured"] is False  # env var not set yet
    with app.state.session_factory() as db:
        row = db.query(LlmConfig).one()
        assert row.api_key_ref == "env:TEST_CONSOLE_LLM_KEY" and row.api_key_enc is None
        assert LlmConfigService(db, app.state.settings).resolve_row_key(row)[0] is None
    # Console page never leaks secrets and shows masked/ref status
    _console_login(client)
    page = client.get("/console/llm")
    assert page.status_code == 200
    assert "大模型配置" in page.text and "DeepSeek" in page.text
    assert "https://proxy.example/v1" in page.text
    assert SECRET not in page.text
    assert "env:TEST_CONSOLE_LLM_KEY" in page.text
    assert "/console/llm" in page.text

    cleared = client.put("/admin/api/v1/llm-config", json={"clear_api_key": True})
    assert cleared.status_code == 200
    assert cleared.json()["data"]["api_key_configured"] is False
    with app.state.session_factory() as db:
        row = db.query(LlmConfig).one()
        assert row.api_key_ref is None and row.api_key_enc is None

    disabled = client.put("/admin/api/v1/llm-config", json={"enabled": False})
    assert disabled.status_code == 200
    disabled_data = disabled.json()["data"]
    assert disabled_data["source"] == "env"
    assert disabled_data["effective"]["provider"] == "anthropic"


def test_console_llm_form_save_and_validation_errors(app, client):
    _console_login(client)
    saved = client.post("/console/llm", data={
        "provider": "qwen", "base_url": "https://dashscope.example/v1",
        "model": "qwen-max", "api_key": "sk-qwen-form-secret",
        "timeout_seconds": "15", "max_retries": "1", "enabled": "1",
    }, follow_redirects=False)
    assert saved.status_code == 303
    assert saved.headers["location"] == "/console/llm?saved=1"
    page = client.get(saved.headers["location"])
    assert "已保存" in page.text
    assert "https://dashscope.example/v1" in page.text
    assert "sk-qwen-form-secret" not in page.text
    with app.state.session_factory() as db:
        row = db.query(LlmConfig).one()
        assert row.provider == "qwen" and row.model == "qwen-max"
        assert row.timeout_seconds == 15 and row.max_retries == 1
        assert LlmConfigService(db, app.state.settings).resolve_row_key(row)[0] == "sk-qwen-form-secret"

    bad = client.post("/console/llm", data={
        "provider": "not-real", "base_url": "", "model": "",
        "api_key": "", "timeout_seconds": "30", "max_retries": "2",
    }, follow_redirects=False)
    assert bad.status_code == 303 and "error=" in bad.headers["location"]
    assert "不支持的大模型供应商" in client.get(bad.headers["location"]).text


def test_effective_settings_and_build_provider_prefer_console_config(app, settings, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-env-fallback")
    with TestClient(app):
        with app.state.session_factory() as db:
            fallback = build_llm_provider(db, settings)
            assert isinstance(fallback, AnthropicProvider)

            LlmConfigService(db, settings).update_config(
                type("U", (), {"username": "admin", "role": "platform_admin"})(),
                {
                    "provider": "deepseek", "base_url": "https://console.example/v1",
                    "model": "deepseek-chat", "api_key": SECRET,
                    "timeout_seconds": 12, "max_retries": 1, "enabled": True,
                },
            )
            effective = LlmConfigService(db, settings).effective_settings()
            assert effective.llm_provider == "deepseek"
            assert effective.llm_base_url == "https://console.example/v1"
            assert effective.llm_model == "deepseek-chat"
            assert effective.llm_api_key == SECRET
            assert effective.llm_timeout_seconds == 12 and effective.llm_max_retries == 1

            provider = build_llm_provider(db, settings)
            assert isinstance(provider, OpenAICompatibleProvider)
            assert provider.base_url == "https://console.example/v1"
            assert provider.model == "deepseek-chat"
            assert provider.api_key == SECRET
            assert provider.timeout_seconds == 12 and provider.max_retries == 1

            # Disabled console config falls back to settings/env
            LlmConfigService(db, settings).update_config(
                type("U", (), {"username": "admin", "role": "platform_admin"})(),
                {"enabled": False},
            )
            fallback_again = build_llm_provider(db, settings)
            assert isinstance(fallback_again, AnthropicProvider)
