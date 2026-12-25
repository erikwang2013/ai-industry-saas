"""FURN pack end-to-end happy path on the in-memory platform adapter.

Covers validate/publish FURN, then preview/install/health/activate on
DingTalk-like and WeCom-like capability profiles.
"""
from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.models as models
from app.adapters.base import AdapterContext
from app.adapters.capabilities import seed_default_capabilities
from app.adapters.memory import MemoryAdapter
from app.db import Base
from app.v1.pack.installer import PackEngine
from app.v1.pack.registry import PackRegistryService

FURN_DIR = Path(__file__).resolve().parents[1] / "packs" / "furn"


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    session = Session()
    yield session
    session.close()
    engine.dispose()


def seed_tenant(db, platform: str, code: str) -> models.Tenant:
    tenant = models.Tenant(
        tenant_code=code, name=f"FURN {platform}", platform=platform,
        platform_tenant_key=f"corp-{code}", status="provisioning", timezone="Asia/Shanghai",
    )
    db.add(tenant)
    db.commit()
    db.refresh(tenant)
    return tenant


@pytest.mark.asyncio
@pytest.mark.parametrize("platform,code", [("dingtalk", "furn-dt"), ("wecom", "furn-wc")])
async def test_furn_pack_install_and_activate(db, platform, code):
    seed_default_capabilities(db)
    repo = PackRegistryService(db)
    validation = repo.validate_dir(str(FURN_DIR))
    assert validation["valid"] is True, validation["errors"]
    assert validation["errors"] == []
    assert validation["blockers"] == []
    assert validation["counts"] == {
        "tables": 31, "roles": 18, "forms": 32,
        "automations": 27, "agents": 9, "dashboards": 11,
    }

    pack = repo.publish(str(FURN_DIR))
    assert pack.status == "published"
    defs = repo.get_definitions(pack)
    assert len(defs["entities"]["entities"]) == 31
    assert len(defs["forms"]["forms"]) == 32
    assert len(defs["automations"]["automations"]) == 27
    assert len(defs["agents"]["agents"]) == 9
    assert len(defs["dashboards"]["dashboards"]) == 11
    assert len(defs["poka_yoke"]["poka_yoke"]) == 28

    tenant = seed_tenant(db, platform, code)
    adapter = MemoryAdapter(platform=platform)
    engine = PackEngine(db, adapter_factory=lambda _platform: adapter)

    preview = await engine.preview(tenant.id, "FURN", "1.0.0", actor="e2e")
    assert preview["compatible"] is True, preview["blockers"]
    op = await engine.install(tenant.id, "FURN", "1.0.0", {}, preview["confirm_token"], f"idem-{code}", "e2e")
    assert op["status"] == "running"
    health = await engine.operation_health(op["operation_id"])
    assert health["ok"] is True, health["issues"]
    await engine.activate(tenant.id, op["operation_id"], "e2e")
    db.refresh(tenant)
    assert tenant.status == "active" and tenant.current_pack_id == "FURN"

    info = await adapter.inspect_assets(AdapterContext(tenant_id=tenant.id, platform=platform))
    assert len(info["tables"]) == 36  # 14 base + 22 pack-local tables
    assert {"furniture_order", "design_split", "base_operation_log", "base_notification_outbox"}.issubset(
        {t["key"] for t in info["tables"].values()}
    )
