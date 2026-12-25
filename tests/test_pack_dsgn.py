"""DSGN pack end-to-end happy path on the in-memory platform adapter.

Covers validate/publish DSGN, preview/install/health/activate on DingTalk-like
and WeCom-like capability profiles, and checks the installed table assets.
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

DSGN_DIR = Path(__file__).resolve().parents[1] / "packs" / "dsgn"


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
        tenant_code=code, name=f"DSGN {platform}", platform=platform,
        platform_tenant_key=f"corp-{code}", status="provisioning", timezone="Asia/Shanghai",
    )
    db.add(tenant)
    db.commit()
    db.refresh(tenant)
    return tenant


@pytest.mark.asyncio
@pytest.mark.parametrize("platform,code", [("dingtalk", "dsgn-dt"), ("wecom", "dsgn-wc")])
async def test_dsgn_pack_install_and_activate(db, platform, code):
    seed_default_capabilities(db)
    repo = PackRegistryService(db)
    validation = repo.validate_dir(str(DSGN_DIR))
    assert validation["valid"] is True, validation["errors"]
    assert validation["errors"] == []
    assert validation["blockers"] == []
    assert validation["counts"] == {
        "tables": 26, "roles": 14, "forms": 29,
        "automations": 25, "agents": 9, "dashboards": 10,
    }

    pack = repo.publish(str(DSGN_DIR))
    assert pack.status == "published"
    defs = repo.get_definitions(pack)
    assert len(defs["entities"]["entities"]) == 26
    assert len(defs["roles"]["roles"]) == 14
    assert len(defs["forms"]["forms"]) == 29
    assert len(defs["automations"]["automations"]) == 25
    assert len(defs["agents"]["agents"]) == 9
    assert len(defs["dashboards"]["dashboards"]) == 10

    tenant = seed_tenant(db, platform, code)
    adapter = MemoryAdapter(platform=platform)
    engine = PackEngine(db, adapter_factory=lambda _platform: adapter)

    preview = await engine.preview(tenant.id, "DSGN", "1.0.0", actor="e2e")
    assert preview["compatible"] is True, preview["blockers"]
    op = await engine.install(tenant.id, "DSGN", "1.0.0", {}, preview["confirm_token"], f"idem-{code}", "e2e")
    assert op["status"] == "running"
    health = await engine.operation_health(op["operation_id"])
    assert health["ok"] is True, health["issues"]
    await engine.activate(tenant.id, op["operation_id"], "e2e")
    db.refresh(tenant)
    assert tenant.status == "active" and tenant.current_pack_id == "DSGN"

    info = await adapter.inspect_assets(AdapterContext(tenant_id=tenant.id, platform=platform))
    assert len(info["tables"]) == 31  # 14 base + 17 pack-local tables
    assert {"design_project", "deliverable_item", "base_operation_log"}.issubset(
        {t["key"] for t in info["tables"].values()}
    )
