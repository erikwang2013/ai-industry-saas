"""MOLD pack end-to-end happy path on the in-memory platform adapter.

Covers P0/P1/P2 integration: validate/publish MOLD, preview/install/activate on
DingTalk-like and WeCom-like capability profiles, and run a mold_project through
RecordService (F1 create -> state machine action -> B12 audit).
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

MOLD_DIR = Path(__file__).resolve().parents[1] / "packs" / "mold"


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
        tenant_code=code, name=f"MOLD {platform}", platform=platform,
        platform_tenant_key=f"corp-{code}", status="provisioning", timezone="Asia/Shanghai",
    )
    db.add(tenant)
    db.commit()
    db.refresh(tenant)
    return tenant


@pytest.mark.asyncio
@pytest.mark.parametrize("platform,code", [("dingtalk", "mold-dt"), ("wecom", "mold-wc")])
async def test_mold_pack_install_and_first_transition(db, platform, code):
    seed_default_capabilities(db)
    repo = PackRegistryService(db)
    validation = repo.validate_dir(str(MOLD_DIR))
    assert validation["valid"] is True, validation["errors"]
    assert validation["blockers"] == []
    assert validation["counts"] == {
        "tables": 25, "roles": 14, "forms": 26,
        "automations": 22, "agents": 8, "dashboards": 9,
    }

    pack = repo.publish(str(MOLD_DIR))
    assert pack.status == "published"
    defs = repo.get_definitions(pack)
    assert len(defs["entities"]["entities"]) == 25
    assert len(defs["forms"]["forms"]) == 26

    tenant = seed_tenant(db, platform, code)
    adapter = MemoryAdapter(platform=platform)
    engine = PackEngine(db, adapter_factory=lambda _platform: adapter)

    preview = await engine.preview(tenant.id, "MOLD", "1.0.0", actor="e2e")
    assert preview["compatible"] is True, preview["blockers"]
    op = await engine.install(tenant.id, "MOLD", "1.0.0", {}, preview["confirm_token"], f"idem-{code}", "e2e")
    assert op["status"] == "running"
    health = await engine.operation_health(op["operation_id"])
    assert health["ok"] is True, health["issues"]
    await engine.activate(tenant.id, op["operation_id"], "e2e")
    db.refresh(tenant)
    assert tenant.status == "active" and tenant.current_pack_id == "MOLD"

    binding = db.query(models.TenantPackBinding).filter_by(tenant_id=tenant.id, binding_status="active").one()
    assets = db.query(models.PackInstalledAsset).filter_by(tenant_id=tenant.id, asset_type="table").all()
    table_refs = {
        a.asset_key: TableRef(table_id=a.platform_ref["table_id"], name=a.platform_ref["name"], key=a.asset_key)
        for a in assets
    }
    assert "mold_project" in table_refs and "base_operation_log" in table_refs

    # Platform-side resources actually exist in the tenant namespace.
    info = await adapter.inspect_assets(AdapterContext(tenant_id=tenant.id, platform=platform))
    assert len(info["tables"]) == 30  # 14 base + 16 pack-local tables
    assert {"mold_project", "design_task"}.issubset({t["key"] for t in info["tables"].values()})

    state_machine = StateMachine.from_definition(defs["states"])
    entities = {e["key"]: e for e in defs["entities"]["entities"]}
    forms = {f["key"]: f for f in defs["forms"]["forms"]}
    service = RecordService(
        adapter, AdapterContext(tenant_id=tenant.id, platform=platform, request_id="req-mold"),
        tenant=tenant, binding=binding, state_machine=state_machine,
        forms=forms, entities=entities, tables=table_refs, audit_table="base_operation_log",
    )
    actor = {"id": "u-pm", "roles": ["R2"]}
    created = await service.submit_form(
        "mold_project",
        {
            "mold_no": "M-2026-0001", "customer": "CUST-001", "contract_no": "HT-2026-001",
            "mold_type": "注塑模具", "project_manager": "u-pm", "start_time": "2026-12-25",
            "notes": "e2e",
        },
        form_key="F1", actor=actor, request_id="req-create",
    )
    record = created["record"]
    assert record["status"] == "设计中"
    assert record["record_status"] == "active"

    # Guard blocks purchase_split until the material list attachment exists.
    with pytest.raises(Exception) as excinfo:
        await service.action("mold_project", record["id"], "purchase_split", {}, actor={"id": "u-buy", "roles": ["R5"]})
    assert "INVALID_TRANSITION" in str(getattr(excinfo.value, "code", "")) or getattr(excinfo.value, "code", "") == "INVALID_TRANSITION"

    # Attach material list and retry the transition as R5.
    await adapter.update_record(
        AdapterContext(tenant_id=tenant.id, platform=platform), table_refs["mold_project"], record["id"],
        {"material_list": ["materials.pdf"]},
    )
    moved = await service.action(
        "mold_project", record["id"], "purchase_split", {"purchase_category": "钢料"},
        actor={"id": "u-buy", "roles": ["R5"]}, request_id="req-split",
    )
    assert moved["record"]["status"] == "采购中"

    audits = await adapter.list_records(
        AdapterContext(tenant_id=tenant.id, platform=platform), table_refs["base_operation_log"],
        __import__("app.adapters.base", fromlist=["QuerySpec"]).QuerySpec(limit=50),
    )
    assert len(audits.items) >= 3
    assert {r.fields.get("action") for r in audits.items} >= {"create", "purchase_split"}
