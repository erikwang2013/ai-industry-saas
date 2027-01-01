"""Offline real-adapter E2E: real packs over in-memory platform gateways.

Uses the shipped industry packs and the three production adapter classes with
their in-memory gateways, so the full pack lifecycle (preview/install/health/
activate/drift/inspect) runs through the real adapter routing without network.
"""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.models as models
from app.adapters.base import AdapterContext
from app.adapters.capabilities import seed_default_capabilities
from app.adapters.dingtalk import DingTalkAdapter, InMemoryDingTalkGateway
from app.adapters.feishu import FeishuAdapter, InMemoryFeishuGateway
from app.adapters.wecom import InMemoryWeComGateway, WeComAdapter
from app.db import Base
from app.v1.pack.base_tables import BASE_TABLE_KEYS
from app.v1.pack.drift import DriftService
from app.v1.pack.installer import PackEngine
from app.v1.pack.manifest import platform_table_name
from app.v1.pack.registry import PackRegistryService

PACKS_DIR = Path(__file__).resolve().parents[1] / "packs"
PACK_DIRS = ("mold", "text", "cons", "chgr", "light", "furn", "dsgn", "hw", "comp", "craft", "toy", "pkg", "med", "garm")
BASE_TABLE_KEY_SET = set(BASE_TABLE_KEYS)
E2E_PACK_SUB = "dsgn"
E2E_PACK_ID = "DSGN"
E2E_VERSION = "1.0.0"
_YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    session = Session()
    yield session
    session.close()
    engine.dispose()


def _manifest_of(pack_sub: str) -> dict:
    path = PACKS_DIR / pack_sub / "manifest.yaml"
    return yaml.load(path.read_text(encoding="utf-8"), Loader=_YAML_LOADER)


def _gateway_adapter(platform_name: str):
    if platform_name == "dingtalk":
        gateway = InMemoryDingTalkGateway()
        return gateway, DingTalkAdapter(gateway=gateway)
    if platform_name == "feishu":
        gateway = InMemoryFeishuGateway()
        return gateway, FeishuAdapter(gateway=gateway)
    gateway = InMemoryWeComGateway()
    return gateway, WeComAdapter(gateway=gateway)


def _seed_tenant(db, platform: str, code: str) -> models.Tenant:
    tenant = models.Tenant(
        tenant_code=code, name=f"Offline {code}", platform=platform,
        platform_tenant_key=f"corp-{code}", status="provisioning", timezone="Asia/Shanghai",
    )
    db.add(tenant)
    db.commit()
    db.refresh(tenant)
    return tenant


def _table_by_key(snapshot: dict, key: str) -> dict:
    return next(t for t in snapshot["tables"].values() if t["key"] == key)


def test_all_seven_real_packs_validate(db):
    repo = PackRegistryService(db)
    for sub in PACK_DIRS:
        manifest = _manifest_of(sub)
        assert {"dingtalk", "feishu", "wecom"}.issubset(set(manifest["platforms"]))
        validation = repo.validate_dir(str(PACKS_DIR / sub))
        assert validation["valid"] is True, validation["errors"]
        assert not validation["errors"] and not validation["blockers"]
        assert validation["counts"] == manifest["counts"]


@pytest.mark.parametrize("platform_name", ["dingtalk", "feishu", "wecom"])
async def test_real_pack_lifecycle_through_in_memory_gateway(db, platform_name):
    seed_default_capabilities(db)
    repo = PackRegistryService(db)
    validation = repo.validate_dir(str(PACKS_DIR / E2E_PACK_SUB))
    assert validation["valid"] is True, validation["errors"]
    pack = repo.publish(str(PACKS_DIR / E2E_PACK_SUB))
    assert (pack.pack_id, pack.version) == (E2E_PACK_ID, E2E_VERSION)
    defs = repo.get_definitions(pack)

    gateway, adapter = _gateway_adapter(platform_name)
    tenant = _seed_tenant(db, platform_name, f"offline-{platform_name}")
    engine = PackEngine(db, adapter_factory=lambda _platform: adapter)

    preview = await engine.preview(tenant.id, E2E_PACK_ID, E2E_VERSION, actor="offline-e2e")
    assert preview["compatible"] is True and preview["blockers"] == [], preview["blockers"]
    resources = preview["platform_resources"]
    if platform_name == "wecom":
        assert resources["service_scheduler_rules"] > 0
        assert resources["dashboards_service"] > 0
    else:
        assert resources["service_scheduler_rules"] == 0
        assert resources["dashboards_service"] == 0

    op = await engine.install(
        tenant.id, E2E_PACK_ID, E2E_VERSION, {}, preview["confirm_token"],
        f"idem-offline-{platform_name}", "offline-e2e",
    )
    assert op["status"] == "running"
    install_health = await engine.operation_health(op["operation_id"])
    assert install_health["ok"] is True, install_health["issues"]
    activated = await engine.activate(tenant.id, op["operation_id"], "offline-e2e")
    assert activated["status"] == "succeeded"
    health = await engine.health(tenant.id)
    assert health["ok"] is True, health["issues"]
    db.expire_all()

    tenant = db.get(models.Tenant, tenant.id)
    assert (tenant.status, tenant.current_pack_id, tenant.current_pack_version) == (
        "active", E2E_PACK_ID, E2E_VERSION)

    drift = await DriftService(db, adapter_factory=lambda _p: adapter).inspect_drift(tenant.id)
    assert drift["ok"] is True, drift["issues"]
    assert drift["issues"] == []
    assert drift["checked_assets"] > 0

    ctx = AdapterContext(tenant_id=tenant.id, platform=platform_name)
    snapshot = await adapter.inspect_assets(ctx)
    entity_keys = {e["key"] for e in defs["entities"]["entities"]}
    table_keys = {t["key"] for t in snapshot["tables"].values()}
    assert BASE_TABLE_KEY_SET <= table_keys
    assert entity_keys <= table_keys
    assert table_keys == BASE_TABLE_KEY_SET | entity_keys
    pack_table_keys = entity_keys - BASE_TABLE_KEY_SET
    assert pack_table_keys
    for key in pack_table_keys:
        assert _table_by_key(snapshot, key)["name"] == platform_table_name(E2E_PACK_ID, key)

    # Routing was exercised end-to-end: adapter calls reached the gateway and
    # landed in the same backing store that inspect_assets reads.
    assert gateway.request_count > 0
    memory_snapshot = await gateway.memory.inspect_assets(ctx)
    assert {t["key"] for t in memory_snapshot["tables"].values()} == table_keys
