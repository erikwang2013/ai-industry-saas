"""LIGHT pack end-to-end happy path on the in-memory platform adapter.

Covers validate/publish LIGHT, preview/install/activate on DingTalk-like and
WeCom-like capability profiles, and runs lighting_order through RecordService
(F1 create -> guard blocks lock_bom -> bom_version set -> lock_bom succeeds ->
B12 audit).
"""
from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.models as models
from app.adapters.base import AdapterContext, QuerySpec, TableRef
from app.adapters.capabilities import seed_default_capabilities
from app.adapters.memory import MemoryAdapter
from app.db import Base
from app.v1.flow.records import RecordService
from app.v1.flow.state_machine import StateMachine
from app.v1.pack.installer import PackEngine
from app.v1.pack.registry import PackRegistryService

LIGHT_DIR = Path(__file__).resolve().parents[1] / "packs" / "light"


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
        tenant_code=code, name=f"LIGHT {platform}", platform=platform,
        platform_tenant_key=f"corp-{code}", status="provisioning", timezone="Asia/Shanghai",
    )
    db.add(tenant)
    db.commit()
    db.refresh(tenant)
    return tenant


@pytest.mark.asyncio
@pytest.mark.parametrize("platform,code", [("dingtalk", "light-dt"), ("wecom", "light-wc")])
async def test_light_pack_install_and_first_transition(db, platform, code):
    seed_default_capabilities(db)
    repo = PackRegistryService(db)
    validation = repo.validate_dir(str(LIGHT_DIR))
    assert validation["valid"] is True, validation["errors"]
    assert validation["blockers"] == []
    assert validation["counts"] == {
        "tables": 29, "roles": 17, "forms": 30,
        "automations": 26, "agents": 9, "dashboards": 10,
    }

    pack = repo.publish(str(LIGHT_DIR))
    assert pack.status == "published"
    defs = repo.get_definitions(pack)
    assert len(defs["entities"]["entities"]) == 29
    assert len(defs["forms"]["forms"]) == 30

    tenant = seed_tenant(db, platform, code)
    adapter = MemoryAdapter(platform=platform)
    engine = PackEngine(db, adapter_factory=lambda _platform: adapter)

    preview = await engine.preview(tenant.id, "LIGHT", "1.0.0", actor="e2e")
    assert preview["compatible"] is True, preview["blockers"]
    op = await engine.install(tenant.id, "LIGHT", "1.0.0", {}, preview["confirm_token"], f"idem-{code}", "e2e")
    assert op["status"] == "running"
    health = await engine.operation_health(op["operation_id"])
    assert health["ok"] is True, health["issues"]
    await engine.activate(tenant.id, op["operation_id"], "e2e")
    db.refresh(tenant)
    assert tenant.status == "active" and tenant.current_pack_id == "LIGHT"

    binding = db.query(models.TenantPackBinding).filter_by(tenant_id=tenant.id, binding_status="active").one()
    assets = db.query(models.PackInstalledAsset).filter_by(tenant_id=tenant.id, asset_type="table").all()
    table_refs = {
        a.asset_key: TableRef(table_id=a.platform_ref["table_id"], name=a.platform_ref["name"], key=a.asset_key)
        for a in assets
    }
    assert "lighting_order" in table_refs and "base_operation_log" in table_refs

    # Platform-side resources actually exist in the tenant namespace.
    info = await adapter.inspect_assets(AdapterContext(tenant_id=tenant.id, platform=platform))
    assert len(info["tables"]) == 34  # 14 base + 20 pack-local tables
    assert {"lighting_order", "lighting_bom", "lighting_work_order"}.issubset(
        {t["key"] for t in info["tables"].values()}
    )

    state_machine = StateMachine.from_definition(defs["states"])
    entities = {e["key"]: e for e in defs["entities"]["entities"]}
    forms = {f["key"]: f for f in defs["forms"]["forms"]}
    service = RecordService(
        adapter, AdapterContext(tenant_id=tenant.id, platform=platform, request_id="req-light"),
        tenant=tenant, binding=binding, state_machine=state_machine,
        forms=forms, entities=entities, tables=table_refs, audit_table="base_operation_log",
    )
    actor = {"id": "u-sales", "roles": ["R2"]}
    created = await service.submit_form(
        "lighting_order",
        {
            "order_no": "SO2612-0001", "customer": "CUST-001", "contract_no": "HT-2026-001",
            "order_type": "标准品配置", "product_model": "PL-24W-4000K-60D-V1",
            "fixture_category": "商业照明", "quantity": 100, "required_delivery": "2027-01-15",
            "sales_merchandiser": "u-sales", "notes": "e2e",
        },
        form_key="F1", actor=actor, request_id="req-create",
    )
    record = created["record"]
    assert record["status"] == "设计中"
    assert record["record_status"] == "active"

    # Guard blocks lock_bom until the BOM version is set on the order.
    with pytest.raises(Exception) as excinfo:
        await service.action("lighting_order", record["id"], "lock_bom", {}, actor={"id": "u-design", "roles": ["R3"]})
    assert getattr(excinfo.value, "code", "") == "INVALID_TRANSITION"

    # BOM locked (F4 auto=A4) then lock_bom moves the order to 采购中.
    await adapter.update_record(
        AdapterContext(tenant_id=tenant.id, platform=platform), table_refs["lighting_order"], record["id"],
        {"bom_version": "V1"},
    )
    moved = await service.action(
        "lighting_order", record["id"], "lock_bom", {},
        actor={"id": "u-design", "roles": ["R3"]}, request_id="req-lock",
    )
    assert moved["record"]["status"] == "采购中"

    audits = await adapter.list_records(
        AdapterContext(tenant_id=tenant.id, platform=platform), table_refs["base_operation_log"],
        QuerySpec(limit=50),
    )
    assert len(audits.items) >= 3
    assert {r.fields.get("action") for r in audits.items} >= {"create", "lock_bom"}
