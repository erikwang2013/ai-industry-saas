"""TEXT pack end-to-end happy path on the in-memory platform adapter.

Covers validate/publish TEXT, preview/install/activate on DingTalk-like and
WeCom-like capability profiles, installed table/entity coverage, and an
order-acceptance flow through RecordService (F1 create -> state action -> B12).
"""
from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.models as models
from app.adapters.base import AdapterContext, TableRef
from app.adapters.capabilities import seed_default_capabilities
from app.adapters.memory import MemoryAdapter
from app.db import Base
from app.v1.flow.records import RecordService
from app.v1.flow.state_machine import StateMachine
from app.v1.pack.installer import PackEngine
from app.v1.pack.registry import PackRegistryService

TEXT_DIR = Path(__file__).resolve().parents[1] / "packs" / "text"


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
        tenant_code=code, name=f"TEXT {platform}", platform=platform,
        platform_tenant_key=f"corp-{code}", status="provisioning", timezone="Asia/Shanghai",
    )
    db.add(tenant)
    db.commit()
    db.refresh(tenant)
    return tenant


@pytest.mark.asyncio
@pytest.mark.parametrize("platform,code", [("dingtalk", "text-dt"), ("wecom", "text-wc")])
async def test_text_pack_install_and_first_transition(db, platform, code):
    seed_default_capabilities(db)
    repo = PackRegistryService(db)
    validation = repo.validate_dir(str(TEXT_DIR))
    assert validation["valid"] is True, validation["errors"]
    assert validation["errors"] == []
    assert validation["blockers"] == []
    assert validation["counts"] == {
        "tables": 31, "roles": 16, "forms": 32,
        "automations": 24, "agents": 8, "dashboards": 9,
    }

    pack = repo.publish(str(TEXT_DIR))
    assert pack.status == "published"
    defs = repo.get_definitions(pack)
    assert len(defs["entities"]["entities"]) == 31
    assert len(defs["forms"]["forms"]) == 32

    tenant = seed_tenant(db, platform, code)
    adapter = MemoryAdapter(platform=platform)
    engine = PackEngine(db, adapter_factory=lambda _platform: adapter)

    preview = await engine.preview(tenant.id, "TEXT", "1.0.0", actor="e2e")
    assert preview["compatible"] is True, preview["blockers"]
    op = await engine.install(tenant.id, "TEXT", "1.0.0", {}, preview["confirm_token"], f"idem-{code}", "e2e")
    assert op["status"] == "running"
    health = await engine.operation_health(op["operation_id"])
    assert health["ok"] is True, health["issues"]
    await engine.activate(tenant.id, op["operation_id"], "e2e")
    db.refresh(tenant)
    assert tenant.status == "active" and tenant.current_pack_id == "TEXT"

    binding = db.query(models.TenantPackBinding).filter_by(tenant_id=tenant.id, binding_status="active").one()
    assets = db.query(models.PackInstalledAsset).filter_by(tenant_id=tenant.id, asset_type="table").all()
    table_refs = {
        a.asset_key: TableRef(table_id=a.platform_ref["table_id"], name=a.platform_ref["name"], key=a.asset_key)
        for a in assets
    }
    entity_keys = {e["key"] for e in defs["entities"]["entities"]}
    assert entity_keys.issubset(set(table_refs))
    assert len(table_refs) == 36  # 14 base + 22 pack-local tables
    assert "fabric_master" in table_refs and "base_operation_log" in table_refs

    # Platform-side resources actually exist in the tenant namespace.
    info = await adapter.inspect_assets(AdapterContext(tenant_id=tenant.id, platform=platform))
    assert len(info["tables"]) == 36
    installed_keys = {t["key"] for t in info["tables"].values()}
    assert {"fabric_master", "process_design", "textile_notification_rule", "base_operation_log"}.issubset(installed_keys)

    state_machine = StateMachine.from_definition(defs["states"])
    entities = {e["key"]: e for e in defs["entities"]["entities"]}
    forms = {f["key"]: f for f in defs["forms"]["forms"]}
    service = RecordService(
        adapter, AdapterContext(tenant_id=tenant.id, platform=platform, request_id="req-text"),
        tenant=tenant, binding=binding, state_machine=state_machine,
        forms=forms, entities=entities, tables=table_refs, audit_table="base_operation_log",
    )
    actor = {"id": "u-follow", "roles": ["R2"]}
    created = await service.submit_form(
        "fabric_master",
        {
            "fabric_no": "BL202600001", "order_no": "SO2026120001", "customer": "CUST-001",
            "style_name": "纯棉府绸", "composition": "100%棉", "color": "漂白",
            "width_cm": 150, "gram_weight": 120, "order_qty": 5000, "unit": "米",
            "original_delivery_date": "2027-01-20", "sample_attachment": ["sample.pdf"],
            "notes": "e2e",
        },
        form_key="F1", actor=actor, request_id="req-create",
    )
    record = created["record"]
    assert record["status"] == "已受理"
    assert record["record_status"] == "active"

    accepted = await service.action(
        "fabric_master", record["id"], "accept_order", {}, actor=actor, request_id="req-accept",
    )
    assert accepted["record"]["status"] == "工艺设计中"

    audits = await adapter.list_records(
        AdapterContext(tenant_id=tenant.id, platform=platform), table_refs["base_operation_log"],
        __import__("app.adapters.base", fromlist=["QuerySpec"]).QuerySpec(limit=50),
    )
    assert len(audits.items) >= 2
    assert {r.fields.get("action") for r in audits.items} >= {"create", "accept_order"}
