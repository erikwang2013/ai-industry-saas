"""Regression tests for the v2.11.0 security and reliability audit fixes."""
from __future__ import annotations

import asyncio
import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.adapters.base import PlatformError
from app.adapters.dingtalk import DingTalkAdapter, InMemoryDingTalkGateway
from app.adapters.feishu import FeishuAdapter, InMemoryFeishuGateway
from app.adapters.memory import MemoryAdapter
from app.adapters.wecom import InMemoryWeComGateway, WeComAdapter
from app.config import Settings
from app.db import Base
from app.errors import AppError, ErrorCode
from app.main import create_app
from app.models import ConsoleUser, LlmConfig, RuntimeAuditLog, Tenant
from app.security import generate_totp_secret, hash_password, totp_code
from app.v1.api import forms as forms_router_module
from app.v1.api.deps import get_db
from app.v1.compliance import _row_matches_subject
from app.v1.flow.callbacks import verify_platform_callback
from app.v1.llm_config import _validate_base_url, LlmConfigService
from app.v1.mfa import disable_mfa


def test_production_rejects_placeholders_memory_and_accepts_real_config():
    base = dict(
        app_env="production",
        database_url="sqlite:///:memory:",
        secret_key="real-prod-secret-0123456789abcdef",
        bootstrap_admin_password="StrongPassw0rd!",
        snapshot_encryption_key="real-snapshot-key-0123456789",
    )
    with pytest.raises(RuntimeError):
        Settings(**{**base, "secret_key": "REPLACE_ME_STRONG_SECRET"}).validate_production()
    with pytest.raises(RuntimeError):
        Settings(**{**base, "bootstrap_admin_password": "REPLACE_ME_ADMIN_PASSWORD"}).validate_production()
    with pytest.raises(RuntimeError):
        Settings(**{**base, "adapter_mode": "memory"}).validate_production()
    with pytest.raises(RuntimeError):
        Settings(**{**base, "adapter_mode": "dingtalk",
                    "database_url": "postgresql+psycopg://aiis:REPLACE_ME_DB_PASSWORD@db:5432/aiis"}).validate_production()
    with pytest.raises(RuntimeError):
        Settings(**{**base, "adapter_mode": "dingtalk",
                    "redis_url": "redis://:REPLACE_ME_REDIS_PASSWORD@redis:6379/0"}).validate_production()
    Settings(**base, adapter_mode="dingtalk").validate_production()


def test_livez_does_not_depend_on_database(tmp_path):
    app = create_app(Settings(
        database_url=f"sqlite:///{tmp_path}/livez.db",
        adapter_mode="memory", app_env="test", secret_key="livez-secret",
        bootstrap_admin_password="AdminPass123",
        scheduler_enabled=False, backup_enabled=False, retention_enabled=False,
    ))

    def broken_db():
        raise RuntimeError("db down")

    app.dependency_overrides[get_db] = broken_db
    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.get("/livez").status_code == 200


def test_platform_callback_adapters_fail_closed_without_secrets():
    body = json.dumps({"event_id": "e1", "event_type": "form.submit"}).encode()

    async def _check():
        adapters = (
            MemoryAdapter(platform="dingtalk"),
            DingTalkAdapter(gateway=InMemoryDingTalkGateway()),
            FeishuAdapter(gateway=InMemoryFeishuGateway()),
            WeComAdapter(gateway=InMemoryWeComGateway()),
        )
        for adapter in adapters:
            with pytest.raises(PlatformError) as exc:
                await adapter.verify_callback(None, {}, body)
            assert exc.value.code == "PLATFORM_AUTH_FAILED"

    asyncio.run(_check())

    with pytest.raises(AppError) as exc:
        asyncio.run(verify_platform_callback("memory", {}, body))
    assert exc.value.code == ErrorCode.PLATFORM_AUTH_FAILED


def test_audit_chain_model_has_unique_sequence_index():
    indexes = {index.name: index for index in RuntimeAuditLog.__table__.indexes}
    assert "uq_runtime_audit_tenant_chain_seq" in indexes
    assert indexes["uq_runtime_audit_tenant_chain_seq"].unique is True


def test_compliance_deletion_matches_identity_fields_only():
    assert _row_matches_subject({"status": "SUBJ-1", "title": "x"}, "SUBJ-1") is False
    assert _row_matches_subject({"test_no": "SUBJ-1"}, "SUBJ-1") is True
    assert _row_matches_subject({"project_no": "SUBJ-1"}, "SUBJ-1") is True
    assert _row_matches_subject(
        {"status": "SUBJ-1", "custom_ref": "SUBJ-1"}, "SUBJ-1", {"custom_ref"},
    ) is True


def test_mfa_disable_requires_password_and_mfa_factor():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    with Session() as db:
        secret = generate_totp_secret()
        user = ConsoleUser(
            username="mfa-user", name="MFA", role="platform_admin",
            password_hash=hash_password("AdminPass123"), status="active",
            mfa_enabled=True, mfa_secret=secret,
        )
        db.add(user)
        db.commit()
        db.refresh(user)
        with pytest.raises(AppError):
            disable_mfa(db, user, password="AdminPass123")
        result = disable_mfa(db, user, password="AdminPass123", code=totp_code(secret))
        assert result["disabled"] is True
    engine.dispose()


def test_llm_custom_base_url_never_inherits_env_key_and_blocks_metadata():
    settings = Settings(
        database_url="sqlite:///:memory:", adapter_mode="memory", app_env="test",
        llm_provider="deepseek", llm_api_key="sk-env-secret",
    )
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    with Session() as db:
        db.add(LlmConfig(provider="deepseek", base_url="https://proxy.example/v1", enabled=True))
        db.commit()
        effective = LlmConfigService(db, settings).effective_settings()
        assert effective.llm_base_url == "https://proxy.example/v1"
        assert effective.llm_api_key == ""
    engine.dispose()
    with pytest.raises(AppError):
        _validate_base_url("http://169.254.169.254/latest", "deepseek")
    with pytest.raises(AppError):
        _validate_base_url("http://10.0.0.8/v1", "deepseek")
    assert _validate_base_url("http://localhost:11434/v1", "ollama") == "http://localhost:11434/v1"


def test_hosted_form_schema_record_scope_and_frozen_read_denied(tmp_path):
    from test_hosted_forms import _auth, _create_project, _login, _onboard, _pack_docs, _token
    from test_manifest import write_pack

    settings = Settings(
        database_url=f"sqlite:///{tmp_path}/scope.db", adapter_mode="memory",
        secret_key="scope-test-secret", bootstrap_admin_username="admin",
        bootstrap_admin_password="AdminPass123", app_env="test", rate_limit_enabled=False,
    )
    docs = _pack_docs()
    docs["forms"]["forms"].append({
        "key": "F3", "name": "我的项目", "entity": "test_project",
        "roles": ["R2"], "fields": ["test_no", "title", "status", "owner"],
    })
    app = create_app(settings)
    app.include_router(forms_router_module.router)
    app.state.upload_root = tmp_path / "uploads"
    with TestClient(app) as client:
        _login(client)
        published = client.post("/admin/api/v1/packs/publish", json={
            "pack_dir": str(write_pack(tmp_path / "pack", docs_overrides=docs)),
        })
        assert published.status_code == 200, published.text
        tenant = _onboard(client, "scope")
        r1 = _token(settings, tenant, ["R1"], user_id="u1")
        r2 = _token(settings, tenant, ["R2"], user_id="u1")
        other = _create_project(client, r1, {"test_no": "S-1", "title": "other", "owner": "u2"},
                                tenant_code="scope")
        own = _create_project(client, r1, {"test_no": "S-2", "title": "own", "owner": "u1"},
                              tenant_code="scope")
        denied = client.get("/api/v1/forms/F3/schema", headers=_auth(r2),
                            params={"record_id": other["record"]["record_id"]})
        assert denied.status_code == 403
        allowed = client.get("/api/v1/forms/F3/schema", headers=_auth(r2),
                             params={"record_id": own["record"]["record_id"]})
        assert allowed.status_code == 200
        lookup = client.get("/api/v1/lookup/test_project", headers=_auth(r2))
        assert lookup.status_code == 200
        assert [item["test_no"] for item in lookup.json()["data"]["items"]] == ["S-2"]
        with app.state.session_factory() as db:
            db.get(Tenant, tenant["id"]).status = "frozen"
            db.commit()
        frozen = client.get("/api/v1/lookup/test_project", headers=_auth(r1))
        assert frozen.status_code == 423

def test_llm_base_url_rejects_hostnames_resolving_to_private_ips(monkeypatch):
    import socket

    from app.v1.llm_config import _validate_base_url

    def fake_getaddrinfo(host, port, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", 0))]

    monkeypatch.setattr("app.v1.llm_config.socket.getaddrinfo", fake_getaddrinfo)
    with pytest.raises(AppError):
        _validate_base_url("https://internal.example.com/v1", "deepseek")
