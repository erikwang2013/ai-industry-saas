"""CHGR pack end-to-end happy path on the in-memory platform adapter.

Covers validate/publish CHGR, preview/install/activate on DingTalk-like and
WeCom-like capability profiles, base-table aliasing, and a charger_batch flow
through RecordService (F1 create -> state machine actions -> guard -> B12 audit).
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
from app.errors import AppError
from app.v1.flow.records import RecordService
from app.v1.flow.state_machine import StateMachine
from app.v1.pack.installer import PackEngine
from app.v1.pack.registry import PackRegistryService

CHGR_DIR = Path(__file__).resolve().parents[1] / "packs" / "chgr"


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
        tenant_code=code, name=f"CHGR {platform}", platform=platform,
        platform_tenant_key=f"corp-{code}", status="provisioning", timezone="Asia/Shanghai",
    )
    db.add(tenant)
    db.commit()
    db.refresh(tenant)
    return tenant


@pytest.mark.asyncio
@pytest.mark.parametrize("platform,code", [("dingtalk", "chgr-dt"), ("wecom", "chgr-wc")])
async def test_chgr_pack_install_and_first_transition(db, platform, code):
    seed_default_capabilities(db)
    repo = PackRegistryService(db)
    validation = repo.validate_dir(str(CHGR_DIR))
    assert validation["valid"] is True, validation["errors"]
    assert validation["errors"] == []
    assert validation["blockers"] == []
    assert validation["counts"] == {
        "tables": 32, "roles": 18, "forms": 32,
        "automations": 27, "agents": 9, "dashboards": 11,
    }

    pack = repo.publish(str(CHGR_DIR))
    assert pack.status == "published"
    defs = repo.get_definitions(pack)
    assert len(defs["entities"]["entities"]) == 32
    assert len(defs["forms"]["forms"]) == 32

    tenant = seed_tenant(db, platform, code)
    adapter = MemoryAdapter(platform=platform)
    engine = PackEngine(db, adapter_factory=lambda _platform: adapter)

    preview = await engine.preview(tenant.id, "CHGR", "1.0.0", actor="e2e")
    assert preview["compatible"] is True, preview["blockers"]
    op = await engine.install(tenant.id, "CHGR", "1.0.0", {}, preview["confirm_token"], f"idem-{code}", "e2e")
    assert op["status"] == "running"
    health = await engine.operation_health(op["operation_id"])
    assert health["ok"] is True, health["issues"]
    await engine.activate(tenant.id, op["operation_id"], "e2e")
    db.refresh(tenant)
    assert tenant.status == "active" and tenant.current_pack_id == "CHGR"

    binding = db.query(models.TenantPackBinding).filter_by(tenant_id=tenant.id, binding_status="active").one()
    assets = db.query(models.PackInstalledAsset).filter_by(tenant_id=tenant.id, asset_type="table").all()
    table_refs = {
        a.asset_key: TableRef(table_id=a.platform_ref["table_id"], name=a.platform_ref["name"], key=a.asset_key)
        for a in assets
    }
    assert "charger_batch" in table_refs and "base_operation_log" in table_refs

    # 14 base tables + 22 pack-local tables; base_* entities alias existing base tables.
    info = await adapter.inspect_assets(AdapterContext(tenant_id=tenant.id, platform=platform))
    assert len(info["tables"]) == 36
    assert {"charger_batch", "sales_order", "base_operation_log"}.issubset(
        {t["key"] for t in info["tables"].values()}
    )

    state_machine = StateMachine.from_definition(defs["states"])
    entities = {e["key"]: e for e in defs["entities"]["entities"]}
    forms = {f["key"]: f for f in defs["forms"]["forms"]}
    service = RecordService(
        adapter, AdapterContext(tenant_id=tenant.id, platform=platform, request_id="req-chgr"),
        tenant=tenant, binding=binding, state_machine=state_machine,
        forms=forms, entities=entities, tables=table_refs, audit_table="base_operation_log",
    )

    order = await service.submit_form(
        "sales_order",
        {
            "order_no": "SO261226-0001", "customer": "CUST-001", "external_po_no": "PO-EXT-001",
            "order_date": "2026-12-25", "delivery_date": "2027-01-10", "product_model": "20W PD",
            "product_type": "快充头", "quantity": 1000, "spec_summary": "20W Type-C PD 快充头",
            "sales_owner": "u-sales",
        },
        form_key="F1", actor={"id": "u-sales", "roles": ["R2"]}, request_id="req-order",
    )
    assert order["record"]["status"] == "待评审"

    # charger_batch has several forms, so form_key=None skips single-form resolution
    # and creates the record at the state machine's initial state.
    created = await service.submit_form(
        "charger_batch",
        {
            "batch_no": "CH2612-A01-0001", "order_no": "SO261226-0001", "customer": "CUST-001",
            "product_model": "20W PD", "product_type": "快充头", "rated_power": 20,
            "interface_type": "Type-C PD", "certification_standards": [],
            "plan_quantity": 1000, "batch_owner": "u-plan", "notes": "e2e",
        },
        form_key=None, actor={"id": "u-plan", "roles": ["R9"]}, request_id="req-create",
    )
    record = created["record"]
    assert record["status"] == "待评审"
    assert record["record_status"] == "active"

    moved = await service.action(
        "charger_batch", record["id"], "submit_spec_review", {},
        actor={"id": "u-rd", "roles": ["R3"]}, request_id="req-review",
    )
    assert moved["record"]["status"] == "评审中"
    moved = await service.action(
        "charger_batch", record["id"], "approve_spec_review", {},
        actor={"id": "u-rd", "roles": ["R3"]}, request_id="req-approve",
    )
    assert moved["record"]["status"] == "采购中"
    moved = await service.action(
        "charger_batch", record["id"], "ready_for_production", {},
        actor={"id": "u-buy", "roles": ["R5"]}, request_id="req-ready",
    )
    assert moved["record"]["status"] == "待生产"

    # Guard has_cert_scope blocks release_batch until certification_standards is non-empty.
    with pytest.raises(AppError) as excinfo:
        await service.action(
            "charger_batch", record["id"], "release_batch", {},
            actor={"id": "u-plan", "roles": ["R9"]}, request_id="req-release-denied",
        )
    assert excinfo.value.code == "INVALID_TRANSITION"
    assert excinfo.value.details.get("reason") == "action_not_allowed"

    # Attach certification scope and retry the transition as R9.
    await adapter.update_record(
        AdapterContext(tenant_id=tenant.id, platform=platform), table_refs["charger_batch"], record["id"],
        {"certification_standards": ["CCC"]},
    )
    released = await service.action(
        "charger_batch", record["id"], "release_batch", {},
        actor={"id": "u-plan", "roles": ["R9"]}, request_id="req-release",
    )
    assert released["record"]["status"] == "生产中"

    audits = await adapter.list_records(
        AdapterContext(tenant_id=tenant.id, platform=platform), table_refs["base_operation_log"],
        QuerySpec(limit=50),
    )
    assert len(audits.items) >= 3
    assert {r.fields.get("action") for r in audits.items} >= {
        "create", "submit_spec_review", "approve_spec_review", "ready_for_production", "release_batch",
    }
    assert any(r.fields.get("action") == "release_batch" and r.fields.get("result") == "denied"
               for r in audits.items)
