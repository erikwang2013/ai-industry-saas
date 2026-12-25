"""CONS 3C pack end-to-end happy path on the in-memory platform adapter.

Covers: validate/publish CONS, preview/install/activate on DingTalk-like and
WeCom-like capability profiles, and run a work_order through RecordService
(F1 create -> approve_work_order -> guarded start_procurement -> B12 audit).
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

CONS_DIR = Path(__file__).resolve().parents[1] / "packs" / "cons"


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
        tenant_code=code, name=f"CONS {platform}", platform=platform,
        platform_tenant_key=f"corp-{code}", status="provisioning", timezone="Asia/Shanghai",
    )
    db.add(tenant)
    db.commit()
    db.refresh(tenant)
    return tenant


@pytest.mark.asyncio
@pytest.mark.parametrize("platform,code", [("dingtalk", "cons-dt"), ("wecom", "cons-wc")])
async def test_cons_pack_install_and_first_transition(db, platform, code):
    seed_default_capabilities(db)
    repo = PackRegistryService(db)
    validation = repo.validate_dir(str(CONS_DIR))
    assert validation["valid"] is True, validation["errors"]
    assert validation["blockers"] == []
    assert validation["counts"] == {
        "tables": 35, "roles": 17, "forms": 30,
        "automations": 26, "agents": 9, "dashboards": 10,
    }

    pack = repo.publish(str(CONS_DIR))
    assert pack.status == "published"
    defs = repo.get_definitions(pack)
    assert len(defs["entities"]["entities"]) == 35
    assert len(defs["forms"]["forms"]) == 30

    tenant = seed_tenant(db, platform, code)
    adapter = MemoryAdapter(platform=platform)
    engine = PackEngine(db, adapter_factory=lambda _platform: adapter)

    preview = await engine.preview(tenant.id, "CONS", "1.0.0", actor="e2e")
    assert preview["compatible"] is True, preview["blockers"]
    op = await engine.install(tenant.id, "CONS", "1.0.0", {}, preview["confirm_token"], f"idem-{code}", "e2e")
    assert op["status"] == "running"
    health = await engine.operation_health(op["operation_id"])
    assert health["ok"] is True, health["issues"]
    await engine.activate(tenant.id, op["operation_id"], "e2e")
    db.refresh(tenant)
    assert tenant.status == "active" and tenant.current_pack_id == "CONS"

    binding = db.query(models.TenantPackBinding).filter_by(tenant_id=tenant.id, binding_status="active").one()
    assets = db.query(models.PackInstalledAsset).filter_by(tenant_id=tenant.id, asset_type="table").all()
    table_refs = {
        a.asset_key: TableRef(table_id=a.platform_ref["table_id"], name=a.platform_ref["name"], key=a.asset_key)
        for a in assets
    }
    assert len(table_refs) == 40  # 14 base assets + 26 pack-local tables
    assert {"work_order", "shipment_record", "cons_pack_override", "base_operation_log"}.issubset(table_refs)

    # Platform-side resources actually exist in the tenant namespace.
    info = await adapter.inspect_assets(AdapterContext(tenant_id=tenant.id, platform=platform))
    assert len(info["tables"]) == 40  # 14 base + 26 pack-local tables
    assert {"work_order", "cons_pack_override", "base_operation_log"}.issubset(
        {t["key"] for t in info["tables"].values()}
    )

    state_machine = StateMachine.from_definition(defs["states"])
    entities = {e["key"]: e for e in defs["entities"]["entities"]}
    forms = {f["key"]: f for f in defs["forms"]["forms"]}
    service = RecordService(
        adapter, AdapterContext(tenant_id=tenant.id, platform=platform, request_id="req-cons"),
        tenant=tenant, binding=binding, state_machine=state_machine,
        forms=forms, entities=entities, tables=table_refs, audit_table="base_operation_log",
    )
    actor = {"id": "u-sales", "roles": ["R4"]}
    created = await service.submit_form(
        "work_order",
        {
            "work_order_no": "WO2612-000001", "work_order_type": "量产", "npi_stage": "MP",
            "customer": "CUST-001", "customer_order_no": "PO-CUST-001", "product_code": "TWS-100",
            "plan_qty": 1000, "plan_finish": "2026-12-31T18:00:00",
            "order_attachment": ["order.pdf"], "notes": "e2e",
        },
        form_key="F1", actor=actor, request_id="req-create",
    )
    record = created["record"]
    assert record["status"] == "待立项"
    assert record["record_status"] == "active"

    moved = await service.action(
        "work_order", record["id"], "approve_work_order", {},
        actor={"id": "u-pmc", "roles": ["R2"]}, request_id="req-approve",
    )
    assert moved["record"]["status"] == "待备料"

    # Guard blocks start_procurement until the work order has a BOM version attached.
    with pytest.raises(Exception) as excinfo:
        await service.action(
            "work_order", record["id"], "start_procurement", {},
            actor={"id": "u-buy", "roles": ["R5"]}, request_id="req-procurement-denied",
        )
    assert getattr(excinfo.value, "code", "") == "INVALID_TRANSITION"

    await adapter.update_record(
        AdapterContext(tenant_id=tenant.id, platform=platform), table_refs["work_order"], record["id"],
        {"current_bom_version": "V1.0"},
    )
    moved2 = await service.action(
        "work_order", record["id"], "start_procurement", {"purchase_category": "IC"},
        actor={"id": "u-buy", "roles": ["R5"]}, request_id="req-procurement",
    )
    assert moved2["record"]["status"] == "备料中"

    audits = await adapter.list_records(
        AdapterContext(tenant_id=tenant.id, platform=platform), table_refs["base_operation_log"],
        QuerySpec(limit=50),
    )
    assert len(audits.items) >= 4
    assert {r.fields.get("action") for r in audits.items} >= {"create", "approve_work_order", "start_procurement"}
    assert any(r.fields.get("result") == "denied" for r in audits.items)
