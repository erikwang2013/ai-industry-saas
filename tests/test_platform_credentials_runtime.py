"""Runtime platform credential resolution and adapter construction tests."""
from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401
from app.adapters.dingtalk import DingTalkAdapter
from app.adapters.feishu import FeishuAdapter
from app.adapters.memory import MemoryAdapter
from app.adapters.wecom import WeComAdapter
from app.config import Settings
from app.db import Base
from app.models import PlatformCredential, Tenant
from app.v1 import platform_credentials
from app.v1.pack.installer import PackEngine


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    session = Session()
    yield session
    session.close()
    engine.dispose()


def _tenant(db, code: str, platform: str) -> Tenant:
    tenant = Tenant(
        tenant_code=code, name=code, platform=platform,
        platform_tenant_key=f"key-{code}", status="active", timezone="Asia/Shanghai",
    )
    db.add(tenant)
    db.commit()
    db.refresh(tenant)
    return tenant


def _cred(db, platform: str, key: str, ref: str, *, tenant_id=None, status="active"):
    row = PlatformCredential(
        tenant_id=tenant_id, platform=platform, credential_key=key,
        secret_ref=ref, status=status,
    )
    db.add(row)
    db.commit()
    return row


def test_resolve_platform_credentials_tenant_override_and_unresolved_fail_closed(db, monkeypatch):
    tenant = _tenant(db, "cred-dt", "dingtalk")
    monkeypatch.setenv("GLOBAL_DT_KEY", "global-key")
    monkeypatch.setenv("GLOBAL_DT_SECRET", "global-secret")
    monkeypatch.setenv("TENANT_DT_KEY", "tenant-key")
    _cred(db, "dingtalk", "app_key", "env:GLOBAL_DT_KEY")
    _cred(db, "dingtalk", "app_secret", "env:GLOBAL_DT_SECRET")
    _cred(db, "dingtalk", "app.key", "env:TENANT_DT_KEY", tenant_id=tenant.id)
    _cred(db, "dingtalk", "app_secret", "vault:secret/data/x", status="revoked")

    resolved = platform_credentials.resolve_platform_credentials(db, tenant.id, "dingtalk")
    assert resolved == {"app_key": "tenant-key", "app_secret": "global-secret"}

    other = _tenant(db, "cred-vault", "feishu")
    _cred(db, "feishu", "app_id", "vault:secret/data/app", tenant_id=other.id)
    assert platform_credentials.resolve_platform_credentials(db, other.id, "feishu") == {}


def test_resolve_adapter_builds_platform_specific_adapters_from_db_credentials(db, monkeypatch):
    monkeypatch.setenv("DT_KEY", "dt-key")
    monkeypatch.setenv("DT_SECRET", "dt-secret")
    dt = _tenant(db, "rt-dt", "dingtalk")
    _cred(db, "dingtalk", "app_key", "env:DT_KEY", tenant_id=dt.id)
    _cred(db, "dingtalk", "app_secret", "env:DT_SECRET", tenant_id=dt.id)
    adapter = platform_credentials.resolve_adapter(
        db, dt, settings=Settings(adapter_mode="dingtalk"),
    )
    assert isinstance(adapter, DingTalkAdapter)
    assert adapter.gateway.app_key == "dt-key" and adapter.gateway.app_secret == "dt-secret"

    monkeypatch.setenv("FS_ID", "fs-id")
    monkeypatch.setenv("FS_SECRET", "fs-secret")
    feishu = _tenant(db, "rt-fs", "feishu")
    _cred(db, "feishu", "app_id", "env:FS_ID", tenant_id=feishu.id)
    _cred(db, "feishu", "app_secret", "env:FS_SECRET", tenant_id=feishu.id)
    _cred(db, "feishu", "app_token", "env:FS_TOKEN", tenant_id=feishu.id)
    monkeypatch.setenv("FS_TOKEN", "app-token-1")
    adapter = platform_credentials.resolve_adapter(
        db, feishu, settings=Settings(adapter_mode="feishu"),
    )
    assert isinstance(adapter, FeishuAdapter)
    assert adapter.gateway.app_id == "fs-id" and adapter.gateway.app_token == "app-token-1"

    monkeypatch.setenv("WC_CORP", "corp-1")
    monkeypatch.setenv("WC_SECRET", "wc-secret")
    monkeypatch.setenv("WC_TOKEN", "callback-token")
    wecom = _tenant(db, "rt-wc", "wecom")
    _cred(db, "wecom", "corp_id", "env:WC_CORP", tenant_id=wecom.id)
    _cred(db, "wecom", "secret", "env:WC_SECRET", tenant_id=wecom.id)
    _cred(db, "wecom", "callback_token", "env:WC_TOKEN", tenant_id=wecom.id)
    adapter = platform_credentials.resolve_adapter(
        db, wecom, settings=Settings(adapter_mode="wecom"),
    )
    assert isinstance(adapter, WeComAdapter)
    assert adapter.gateway.corp_id == "corp-1" and adapter.gateway.secret == "wc-secret"
    assert adapter.callback_token == "callback-token"


def test_resolve_adapter_precedence_factory_memory_and_pack_engine(db, monkeypatch):
    tenant = _tenant(db, "rt-mem", "dingtalk")
    _cred(db, "dingtalk", "app_key", "env:DT_KEY", tenant_id=tenant.id)
    monkeypatch.setenv("DT_KEY", "dt-key")
    memory = platform_credentials.resolve_adapter(
        db, tenant, settings=Settings(adapter_mode="memory"),
    )
    assert isinstance(memory, MemoryAdapter)

    sentinel = object()
    assert platform_credentials.resolve_adapter(
        db, tenant, adapter_factory=lambda _platform: sentinel,
        settings=Settings(adapter_mode="dingtalk"),
    ) is sentinel

    monkeypatch.setattr(
        platform_credentials, "get_settings",
        lambda: Settings(adapter_mode="dingtalk"),
    )
    engine_adapter = PackEngine(db)._get_adapter(tenant)
    assert isinstance(engine_adapter, DingTalkAdapter)
    assert engine_adapter.gateway.app_key == "dt-key"
