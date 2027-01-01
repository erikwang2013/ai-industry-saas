"""Controlled pack switch SW1-SW9 and archive cleanup (MP-ENG-09/10/14) tests."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401
from app.adapters.base import AdapterContext, QuerySpec, TableRef
from app.adapters.memory import MemoryAdapter
from app.db import Base
from app.errors import AppError, ErrorCode
from app.v1.flow.write_gate import WriteGate
from app.models import (
    PackArchive, PackInstalledAsset, PackInstalledDefinition, PackOperationRecord,
    PackSnapshot, RuntimeAuditLog, Tenant, TenantPackBinding,
)
from app.v1.pack.installer import PackEngine
from app.v1.pack.registry import PackRegistryService
from app.v1.pack.switch import SwitchService
from test_manifest import default_docs, write_pack


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    session = Session()
    yield session
    session.close()
    engine.dispose()


def seed_tenant(db, platform: str = "dingtalk", code: str = "t1") -> Tenant:
    tenant = Tenant(
        tenant_code=code, name=f"Tenant {code}", platform=platform,
        platform_tenant_key=f"corp-{code}", status="provisioning", timezone="Asia/Shanghai",
    )
    db.add(tenant)
    db.commit()
    db.refresh(tenant)
    return tenant


def publish_pack(db, tmp_path: Path, pack_id: str, prefix: str) -> None:
    mapping = {"test_project": f"{prefix}_project", "test_item": f"{prefix}_item"}

    def rename(obj):
        if isinstance(obj, str):
            for src, dst in mapping.items():
                obj = obj.replace(src, dst)
            return obj
        if isinstance(obj, list):
            return [rename(x) for x in obj]
        if isinstance(obj, dict):
            return {k: rename(v) for k, v in obj.items()}
        return obj

    docs = {key: rename(doc) for key, doc in default_docs().items()}
    path = write_pack(
        tmp_path / pack_id.lower(), pack_id=pack_id,
        manifest_overrides={
            "name": f"{pack_id} 行业包",
            "main_object": {"key": "test_no", "label": "测试编号", "entity": f"{prefix}_project"},
        },
        docs_overrides=docs,
    )
    PackRegistryService(db).publish(path)


def ctx_for(tenant: Tenant) -> AdapterContext:
    return AdapterContext(tenant_id=tenant.id, platform=tenant.platform)


def asset_of(db, tenant_id: int, pack_id: str, asset_type: str, asset_key: str) -> PackInstalledAsset:
    return db.query(PackInstalledAsset).filter_by(
        tenant_id=tenant_id, pack_id=pack_id, asset_type=asset_type, asset_key=asset_key).one()


async def count_rows(adapter: MemoryAdapter, tenant: Tenant, asset: PackInstalledAsset) -> int:
    ref = asset.platform_ref
    tref = TableRef(table_id=ref["table_id"], name=ref["name"], key=ref["key"])
    total = 0
    cursor = None
    while True:
        page = await adapter.list_records(ctx_for(tenant), tref, QuerySpec(limit=100, cursor=cursor))
        total += len(page.items)
        if not page.next_cursor:
            return total
        cursor = page.next_cursor


async def seed_rows(db, adapter: MemoryAdapter, tenant: Tenant, pack_id: str,
                    table_key: str, rows: list[dict]) -> None:
    asset = asset_of(db, tenant.id, pack_id, "table", table_key)
    ref = asset.platform_ref
    tref = TableRef(table_id=ref["table_id"], name=ref["name"], key=ref["key"])
    for fields in rows:
        await adapter.create_record(ctx_for(tenant), tref, fields)


async def install_pack(db, adapter: MemoryAdapter, tenant_id: int, pack_id: str) -> None:
    engine = PackEngine(db, adapter_factory=lambda platform: adapter)
    preview = await engine.preview(tenant_id, pack_id, "1.0.0")
    assert preview["compatible"], preview["blockers"]
    result = await engine.install(
        tenant_id, pack_id, "1.0.0", {}, preview["confirm_token"], f"idem-install-{pack_id}", "setup")
    activated = await engine.activate(tenant_id, result["operation_id"], "setup")
    assert activated["status"] == "succeeded"


async def prepared(db, tmp_path: Path, *, retention_days: int = 90, fail_on=None):
    adapter = MemoryAdapter(platform="dingtalk", fail_on=fail_on)
    publish_pack(db, tmp_path, "OLD", "old")
    publish_pack(db, tmp_path, "NEW", "new")
    tenant = seed_tenant(db, "dingtalk", "t1")
    await install_pack(db, adapter, tenant.id, "OLD")
    await seed_rows(db, adapter, tenant, "OLD", "old_project", [
        {"test_no": "P-1", "title": "one"}, {"test_no": "P-2", "title": "two"},
        {"test_no": "P-3", "title": "three"},
    ])
    await seed_rows(db, adapter, tenant, "OLD", "old_item", [
        {"item_no": "I-1", "kind": "a"}, {"item_no": "I-2", "kind": "b"},
    ])
    await seed_rows(db, adapter, tenant, "OLD", "base_partner_master", [
        {"code": "C1", "name": "Partner One"}, {"code": "C2", "name": "Partner Two"},
    ])
    svc = SwitchService(
        db, adapter_factory=lambda platform: adapter,
        snapshot_dir=tmp_path / "snapshots", retention_days=retention_days)
    return svc, adapter, tenant


async def run_switch(svc: SwitchService, tenant_id: int, stage: str = "activate") -> dict:
    req = await svc.request_switch(tenant_id, "NEW", "1.0.0", "upgrade", "requester")
    op_id = req["operation_id"]
    await svc.impact_report(op_id, "analyst")
    await svc.approve(op_id, "owner1", "tenant_owner", True, "ok")
    await svc.approve(op_id, "admin1", "platform_admin", True, "ok")
    out = {"op_id": op_id, "request": req}
    if stage == "approved":
        return out
    out["freeze"] = await svc.freeze(op_id, "operator1")
    if stage == "frozen":
        return out
    out["snapshot"] = await svc.snapshot(op_id, "operator1")
    if stage == "snapshot":
        return out
    out["archive"] = await svc.archive(op_id, "operator1")
    if stage == "archived":
        return out
    out["install"] = await svc.install_target(op_id, "operator1")
    if stage == "installed":
        return out
    out["activate"] = await svc.activate(op_id, "operator1")
    return out


async def test_switch_happy_path_sw1_to_sw9(db, tmp_path):
    svc, adapter, tenant = await prepared(db, tmp_path)

    with pytest.raises(AppError) as ei_same:
        await svc.request_switch(tenant.id, "OLD", "1.0.0", "noop", "requester")
    assert ei_same.value.code == ErrorCode.VALIDATION_ERROR and ei_same.value.status_code == 422

    req = await svc.request_switch(tenant.id, "NEW", "1.0.0", "upgrade to new pack", "requester")
    op_id = req["operation_id"]
    assert req["status"] == "pending" and req["op_type"] == "switch"
    assert req["from_pack_id"] == "OLD" and req["from_version"] == "1.0.0"
    assert req["to_pack_id"] == "NEW" and req["to_version"] == "1.0.0"
    assert req["preview_report"]["reason"] == "upgrade to new pack"
    assert req["binding"]["pack_id"] == "OLD"
    for key in ("operation_id", "id", "tenant_id", "op_type", "from_pack_id", "from_version",
                "to_pack_id", "to_version", "status", "preview_report", "migration_log",
                "error_message", "rollback_point", "requested_by", "executed_by", "started_at",
                "finished_at", "created_at", "updated_at", "binding"):
        assert key in req

    with pytest.raises(AppError) as ei_freeze:
        await svc.freeze(op_id, "operator1")
    assert ei_freeze.value.code == ErrorCode.PACK_SWITCH_APPROVAL_REQUIRED
    assert ei_freeze.value.status_code == 403
    with pytest.raises(AppError) as ei_no_impact:
        await svc.approve(op_id, "owner1", "tenant_owner")
    assert ei_no_impact.value.code == ErrorCode.VALIDATION_ERROR
    with pytest.raises(AppError) as ei_snap_early:
        await svc.snapshot(op_id, "operator1")
    assert ei_snap_early.value.code == ErrorCode.VALIDATION_ERROR

    impact = await svc.impact_report(op_id, "analyst")
    rep = impact["impact"]
    assert impact["operation_id"] == op_id
    assert rep["table_row_counts"]["old_project"] == 3
    assert rep["table_row_counts"]["old_item"] == 2
    assert rep["total_rows"] >= 7
    assert rep["target_resources"]["tables"]
    assert rep["archive_policy"]["retention_days"] == 90
    assert rep["attachments_note"]
    op_row = db.get(PackOperationRecord, op_id)
    assert op_row.preview_report["impact"]["total_rows"] == rep["total_rows"]

    with pytest.raises(AppError) as ei_self:
        await svc.approve(op_id, "requester", "tenant_owner")
    assert ei_self.value.code == ErrorCode.SELF_APPROVAL_FORBIDDEN and ei_self.value.status_code == 422
    with pytest.raises(AppError) as ei_role:
        await svc.approve(op_id, "owner1", "tenant_admin")
    assert ei_role.value.code == ErrorCode.VALIDATION_ERROR

    first = await svc.approve(op_id, "owner1", "tenant_owner", True, "looks good")
    assert first["status"] == "pending"
    assert first["preview_report"]["approvals"]["tenant_owner"]["approver"] == "owner1"
    second = await svc.approve(op_id, "admin1", "platform_admin", True, "approved")
    assert second["status"] == "approved"
    assert set(second["preview_report"]["approvals"]) == {"tenant_owner", "platform_admin"}

    frozen = await svc.freeze(op_id, "operator1")
    assert frozen["preview_report"]["switch"]["frozen"] is True
    assert frozen["started_at"] is not None
    db.refresh(tenant)
    old_binding = db.get(TenantPackBinding, req["binding"]["id"])
    db.refresh(old_binding)
    assert tenant.status == "frozen" and old_binding.binding_status == "frozen"
    with pytest.raises(AppError) as ei_wg:
        WriteGate().check_write(tenant=tenant, binding=old_binding, actor="u1", form_spec=None, payload={})
    assert ei_wg.value.code == ErrorCode.TENANT_FROZEN and ei_wg.value.status_code == 423

    snap = await svc.snapshot(op_id, "operator1")
    snapshot_id = snap["snapshot"]["id"]
    assert snap["rollback_point"] == str(snapshot_id)
    assert snap["preview_report"]["switch"]["snapshot_id"] == snapshot_id
    snap_row = db.get(PackSnapshot, snapshot_id)
    assert snap_row.snapshot_type == "switch_export"
    snap_path = Path(snap_row.storage_path)
    assert snap_path.is_file() and snap_path.parent == tmp_path / "snapshots"
    payload = json.loads(snap_path.read_text(encoding="utf-8"))
    assert len(payload["tables"]["old_project"]) == 3
    assert len(payload["tables"]["old_item"]) == 2
    assert len(payload["assets"]) == 35 and len(payload["definitions"]) == 9

    arc = await svc.archive(op_id, "operator1")
    assert arc["archive"]["status"] == "archived"
    assert arc["archive"]["archive_namespace"].startswith(f"archive_{tenant.id}_")
    assert arc["archive_id"] == arc["archive"]["id"]
    archive_row = db.get(PackArchive, arc["archive_id"])
    assert archive_row.retention_until is not None
    db.expire_all()
    old_binding = db.get(TenantPackBinding, req["binding"]["id"])
    assert old_binding.binding_status == "archived" and old_binding.archived_at is not None
    prefix = f"a{op_id}:"
    old_assets = db.query(PackInstalledAsset).filter_by(tenant_id=tenant.id, pack_id="OLD").all()
    assert len(old_assets) == 35
    assert all(a.asset_key.startswith(prefix) and a.status == "archived" for a in old_assets)
    old_defs = db.query(PackInstalledDefinition).filter_by(tenant_id=tenant.id, pack_id="OLD").all()
    assert len(old_defs) == 9 and all(d.code.startswith(prefix) for d in old_defs)
    old_auto = next(a for a in old_assets if a.asset_type == "automation")
    info = await adapter.inspect_assets(ctx_for(tenant))
    assert info["automations"][old_auto.platform_ref["automation_id"]]["enabled"] is False

    installed = await svc.install_target(op_id, "operator1")
    assert installed["target_install_operation_id"] and installed["target_binding_id"]
    assert installed["preview_report"]["switch"]["target_binding_id"] == installed["target_binding_id"]
    target_binding = db.get(TenantPackBinding, installed["target_binding_id"])
    assert target_binding.binding_status == "installing"
    db.refresh(tenant)
    assert tenant.status == "frozen"
    engine = PackEngine(db, adapter_factory=lambda platform: adapter)
    health = await engine.operation_health(installed["target_install_operation_id"])
    assert health["ok"] is True, health["issues"]
    target_op = db.get(PackOperationRecord, installed["target_install_operation_id"])
    assert target_op.op_type == "install" and target_op.status == "running"
    new_assets = db.query(PackInstalledAsset).filter_by(tenant_id=tenant.id, pack_id="NEW").all()
    assert len(new_assets) == 35
    assert all(not a.asset_key.startswith(prefix) for a in new_assets)
    assert db.query(PackInstalledAsset).filter_by(tenant_id=tenant.id).count() == 70
    assert db.query(PackInstalledDefinition).filter_by(tenant_id=tenant.id).count() == 18

    mapping = await svc.mapping_preview(op_id, "operator1")
    mp = mapping["mapping_preview"]
    assert {(r["old_role"], r["new_role"], r["matched"]) for r in mp["role_mapping"]} == {
        ("R1", "R1", True), ("R2", "R2", True)}
    assert mp["dictionaries"]["shared_codes"] == ["DICT1"]
    assert mp["base_master_data"]["base_user"] == 0
    assert mp["base_master_data"]["base_partner_master"] == 2

    migrated = await svc.migrate(op_id, "operator1")
    mig = migrated["migration"]
    assert mig["migrated"] == 2
    assert mig["tables"]["base_partner_master"]["migrated"] == 2
    assert mig["tables"]["base_dictionary_item"]["existing"] == 2
    again = await svc.migrate(op_id, "operator1")
    assert again["migration"]["migrated"] == 0
    assert again["migration"]["tables"]["base_partner_master"]["existing"] == 2
    new_partner = asset_of(db, tenant.id, "NEW", "table", "base_partner_master")
    assert await count_rows(adapter, tenant, new_partner) == 2

    activated = await svc.activate(op_id, "operator1")
    assert activated["status"] == "succeeded"
    assert activated["finished_at"] is not None and activated["executed_by"] == "operator1"
    assert activated["preview_report"]["switch"]["activated"] is True
    db.refresh(tenant)
    assert tenant.status == "active"
    assert tenant.current_pack_id == "NEW" and tenant.current_pack_version == "1.0.0"
    db.refresh(target_binding)
    assert target_binding.binding_status == "active" and target_binding.activated_at is not None
    db.refresh(archive_row)
    assert archive_row.status == "archived"
    new_defs = db.query(PackInstalledDefinition).filter_by(tenant_id=tenant.id, pack_id="NEW").all()
    assert len(new_defs) == 9 and all(not d.code.startswith(prefix) for d in new_defs)
    old_project = asset_of(db, tenant.id, "OLD", "table", f"{prefix}old_project")
    assert await count_rows(adapter, tenant, old_project) == 3

    actions = {r.action for r in db.query(RuntimeAuditLog).filter_by(tenant_id=tenant.id).all()}
    for action in ("pack.switch.request", "pack.switch.impact", "pack.switch.approve",
                   "pack.switch.freeze", "pack.switch.snapshot", "pack.switch.archive",
                   "pack.switch.install", "pack.switch.mapping", "pack.switch.migrate",
                   "pack.switch.activate"):
        assert action in actions
    listed = svc.list_archives(tenant.id)
    assert len(listed) == 1 and listed[0]["status"] == "archived" and listed[0]["id"] == archive_row.id
    assert svc.list_archives(tenant.id, "cleaned") == []


async def test_rollback_after_archive_and_target_install(db, tmp_path):
    svc, adapter, tenant = await prepared(db, tmp_path)
    out = await run_switch(svc, tenant.id, stage="installed")
    op_id = out["op_id"]
    old_binding_id = out["request"]["binding"]["id"]
    target_binding_id = out["install"]["target_binding_id"]
    other = seed_tenant(db, "dingtalk", "other")
    with pytest.raises(AppError) as ei_forb:
        await svc.rollback(op_id, "operator1", tenant_id=other.id)
    assert ei_forb.value.code == ErrorCode.FORBIDDEN

    rolled = await svc.rollback(op_id, "operator1")
    assert rolled["status"] == "rolled_back" and rolled["finished_at"] is not None
    assert rolled["preview_report"]["switch"]["rolled_back"] is True
    db.expire_all()
    tenant = db.get(Tenant, tenant.id)
    assert tenant.status == "active"
    assert tenant.current_pack_id == "OLD" and tenant.current_pack_version == "1.0.0"
    old_binding = db.get(TenantPackBinding, old_binding_id)
    assert old_binding.binding_status == "active" and old_binding.archived_at is None
    target_binding = db.get(TenantPackBinding, target_binding_id)
    assert target_binding.binding_status == "archived"
    prefix = f"a{op_id}:"
    old_assets = db.query(PackInstalledAsset).filter_by(tenant_id=tenant.id, pack_id="OLD").all()
    assert len(old_assets) == 35
    assert all(not a.asset_key.startswith(prefix) and a.status == "active" for a in old_assets)
    old_defs = db.query(PackInstalledDefinition).filter_by(tenant_id=tenant.id, pack_id="OLD").all()
    assert len(old_defs) == 9 and all(not d.code.startswith(prefix) for d in old_defs)
    archive_row = db.query(PackArchive).filter_by(operation_id=op_id).one()
    assert archive_row.status == "rolled_back"
    target_op = db.get(PackOperationRecord, out["install"]["target_install_operation_id"])
    assert target_op.status == "rolled_back"
    assert db.query(PackInstalledAsset).filter_by(tenant_id=tenant.id, pack_id="NEW").count() == 0
    assert db.query(PackInstalledDefinition).filter_by(tenant_id=tenant.id, pack_id="NEW").count() == 0
    old_project = asset_of(db, tenant.id, "OLD", "table", "old_project")
    assert await count_rows(adapter, tenant, old_project) == 3
    info = await adapter.inspect_assets(ctx_for(tenant))
    assert not any(t["key"] == "new_project" for t in info["tables"].values())
    old_auto = asset_of(db, tenant.id, "OLD", "automation", "A1")
    assert info["automations"][old_auto.platform_ref["automation_id"]]["enabled"] is True
    with pytest.raises(AppError) as ei_again:
        await svc.rollback(op_id, "operator1")
    assert ei_again.value.code == ErrorCode.VALIDATION_ERROR
    actions = {r.action for r in db.query(RuntimeAuditLog).filter_by(tenant_id=tenant.id).all()}
    assert "pack.switch.rollback" in actions

    # Hosted forms must keep resolving the active (older) binding, never the
    # newest archived row left behind by the rolled-back switch.
    from app.v1.hosted_forms import HostedFormService, dev_user_context

    hosted = HostedFormService(
        db, adapter_factory=lambda platform: adapter, secret="switch-test-secret")
    resolved = await hosted._resolve(
        tenant.tenant_code, dev_user_context(tenant.id, tenant.tenant_code, "u1", ["R1"]),
    )
    assert resolved.binding.binding_status == "active"
    assert resolved.binding.pack_id == "OLD"


async def test_rollback_before_archive_restores_binding(db, tmp_path):
    svc, adapter, tenant = await prepared(db, tmp_path)
    out = await run_switch(svc, tenant.id, stage="snapshot")
    op_id = out["op_id"]
    rolled = await svc.rollback(tenant.id, op_id, "operator1")  # legacy 3-arg form
    assert rolled["status"] == "rolled_back"
    db.expire_all()
    tenant = db.get(Tenant, tenant.id)
    old_binding = db.query(TenantPackBinding).filter_by(tenant_id=tenant.id, pack_id="OLD").one()
    assert tenant.status == "active" and tenant.current_pack_id == "OLD"
    assert old_binding.binding_status == "active" and old_binding.archived_at is None
    assert db.query(PackInstalledAsset).filter_by(
        tenant_id=tenant.id, pack_id="OLD", status="active").count() == 35
    assert db.query(PackArchive).filter_by(operation_id=op_id).count() == 0


async def test_install_target_failure_keeps_frozen_and_allows_rollback(db, tmp_path):
    svc, adapter, tenant = await prepared(db, tmp_path, fail_on=["create_form:3"])
    out = await run_switch(svc, tenant.id, stage="archived")
    op_id = out["op_id"]
    with pytest.raises(AppError) as ei:
        await svc.install_target(op_id, "operator1")
    assert ei.value.code == ErrorCode.PLATFORM_OPERATION_FAILED
    db.expire_all()
    tenant = db.get(Tenant, tenant.id)
    assert tenant.status == "frozen"
    op = db.get(PackOperationRecord, op_id)
    assert op.status == "approved"
    steps = [e for e in op.migration_log if e.get("step") == "install_target"]
    assert steps and steps[-1]["status"] == "failed" and "create_form" in steps[-1]["error"]
    assert db.query(TenantPackBinding).filter_by(tenant_id=tenant.id, pack_id="NEW").count() == 0
    assert db.query(PackInstalledAsset).filter_by(tenant_id=tenant.id, pack_id="NEW").count() == 0
    info = await adapter.inspect_assets(ctx_for(tenant))
    assert not any(t["key"] == "new_project" for t in info["tables"].values())
    assert len(info["tables"]) == 16 and len(info["forms"]) == 2 and len(info["views"]) == 2
    old_project = asset_of(db, tenant.id, "OLD", "table", f"a{op_id}:old_project")
    assert await count_rows(adapter, tenant, old_project) == 3
    old_binding = db.query(TenantPackBinding).filter_by(tenant_id=tenant.id, pack_id="OLD").one()
    assert old_binding.binding_status == "archived"

    rolled = await svc.rollback(op_id, "operator1")
    assert rolled["status"] == "rolled_back"
    db.expire_all()
    tenant = db.get(Tenant, tenant.id)
    old_binding = db.query(TenantPackBinding).filter_by(tenant_id=tenant.id, pack_id="OLD").one()
    assert tenant.status == "active" and tenant.current_pack_id == "OLD"
    assert old_binding.binding_status == "active"
    assert db.query(PackInstalledAsset).filter_by(
        tenant_id=tenant.id, pack_id="OLD", status="active").count() == 35
    old_project = asset_of(db, tenant.id, "OLD", "table", "old_project")
    assert await count_rows(adapter, tenant, old_project) == 3


async def test_activate_failure_restores_old_pack(db, tmp_path):
    svc, adapter, tenant = await prepared(db, tmp_path)
    out = await run_switch(svc, tenant.id, stage="installed")
    op_id = out["op_id"]
    new_table = asset_of(db, tenant.id, "NEW", "table", "new_project")
    ref = new_table.platform_ref
    await adapter.delete_table(
        ctx_for(tenant), TableRef(table_id=ref["table_id"], name=ref["name"], key=ref["key"]))
    with pytest.raises(AppError) as ei:
        await svc.activate(op_id, "operator1")
    err = ei.value
    assert err.code == ErrorCode.PLATFORM_OPERATION_FAILED
    assert "pack switch activation failed" in err.message
    assert err.details["operation_id"] == op_id

    db.expire_all()
    tenant = db.get(Tenant, tenant.id)
    assert tenant.status == "active"
    assert tenant.current_pack_id == "OLD" and tenant.current_pack_version == "1.0.0"
    old_binding = db.query(TenantPackBinding).filter_by(tenant_id=tenant.id, pack_id="OLD").one()
    assert old_binding.binding_status == "active" and old_binding.archived_at is None
    target_binding = db.get(TenantPackBinding, out["install"]["target_binding_id"])
    assert target_binding.binding_status == "archived"
    op = db.get(PackOperationRecord, op_id)
    assert op.status == "rolled_back" and op.finished_at is not None
    assert "pack switch activation failed" in op.error_message
    assert db.query(PackArchive).filter_by(operation_id=op_id).one().status == "rolled_back"
    target_op = db.get(PackOperationRecord, out["install"]["target_install_operation_id"])
    assert target_op.status == "rolled_back"
    assert db.query(PackInstalledAsset).filter_by(tenant_id=tenant.id, pack_id="NEW").count() == 0
    assert db.query(PackInstalledDefinition).filter_by(tenant_id=tenant.id, pack_id="NEW").count() == 0
    prefix = f"a{op_id}:"
    old_assets = db.query(PackInstalledAsset).filter_by(tenant_id=tenant.id, pack_id="OLD").all()
    assert len(old_assets) == 35
    assert all(not a.asset_key.startswith(prefix) and a.status == "active" for a in old_assets)
    old_defs = db.query(PackInstalledDefinition).filter_by(tenant_id=tenant.id, pack_id="OLD").all()
    assert len(old_defs) == 9 and all(not d.code.startswith(prefix) for d in old_defs)
    old_project = asset_of(db, tenant.id, "OLD", "table", "old_project")
    assert await count_rows(adapter, tenant, old_project) == 3
    info = await adapter.inspect_assets(ctx_for(tenant))
    assert not any(t["key"] == "new_project" for t in info["tables"].values())
    assert len(info["tables"]) == 16
    with pytest.raises(AppError) as ei2:
        await svc.activate(op_id, "operator1")
    assert ei2.value.code == ErrorCode.VALIDATION_ERROR


async def test_archive_cleanup_dual_approval_and_cleanup(db, tmp_path):
    svc, adapter, tenant = await prepared(db, tmp_path, retention_days=0)
    out = await run_switch(svc, tenant.id, stage="activate")
    op_id = out["op_id"]
    archives = svc.list_archives(tenant.id)
    assert len(archives) == 1 and archives[0]["status"] == "archived"
    archive_id = archives[0]["id"]
    for key in ("id", "tenant_id", "pack_id", "pack_version", "binding_id", "operation_id",
                "archive_namespace", "status", "snapshot_id", "retention_until", "requested_by",
                "first_approver", "second_approver", "cleaned_at", "proof_json",
                "created_at", "updated_at"):
        assert key in archives[0]
    with pytest.raises(AppError) as ei_missing:
        svc.request_cleanup(9999, "requester")
    assert ei_missing.value.code == ErrorCode.PACK_ARCHIVE_NOT_FOUND and ei_missing.value.status_code == 404

    req = svc.request_cleanup(archive_id, "requester")
    assert req["status"] == "cleanup_requested" and req["requested_by"] == "requester"
    with pytest.raises(AppError) as ei_unapproved:
        await svc.cleanup(archive_id, "operator2")
    assert ei_unapproved.value.code == ErrorCode.PACK_CLEANUP_NOT_APPROVED
    assert ei_unapproved.value.status_code == 403
    with pytest.raises(AppError) as ei_self:
        svc.approve_cleanup(archive_id, "requester")
    assert ei_self.value.code == ErrorCode.VALIDATION_ERROR
    first = svc.approve_cleanup(archive_id, "approver1")
    assert first["status"] == "cleanup_requested"
    assert first["first_approver"] == "approver1" and first["second_approver"] is None
    with pytest.raises(AppError) as ei_same:
        svc.approve_cleanup(archive_id, "approver1")
    assert ei_same.value.code == ErrorCode.VALIDATION_ERROR
    second = svc.approve_cleanup(archive_id, "approver2")
    assert second["status"] == "cleanup_approved" and second["second_approver"] == "approver2"

    cleaned = await svc.cleanup(archive_id, "operator2")
    assert cleaned["status"] == "cleaned" and cleaned["cleaned_at"] is not None
    proof = cleaned["proof_json"]
    assert proof["deleted"] > 0 and proof["snapshot_id"] is not None
    assert "service_side_only" in {r["reason"] for r in proof["retained"]}
    assert {r["asset_type"] for r in proof["retained"]} >= {"role", "agent", "dictionary"}
    cleanup_snap = db.get(PackSnapshot, proof["snapshot_id"])
    assert cleanup_snap.snapshot_type == "archive_cleanup"
    assert Path(cleanup_snap.storage_path).is_file()
    db.expire_all()
    old_assets = db.query(PackInstalledAsset).filter_by(tenant_id=tenant.id, pack_id="OLD").all()
    assert len(old_assets) == 35 and all(a.status == "cleaned" for a in old_assets)
    info = await adapter.inspect_assets(ctx_for(tenant))
    assert not any(t["key"] == "old_project" for t in info["tables"].values())
    assert any(t["key"] == "new_project" for t in info["tables"].values())
    assert len(info["tables"]) == 16 and len(info["forms"]) == 2 and len(info["views"]) == 2
    assert len(info["automations"]) == 1 and len(info["dashboards"]) == 1
    new_assets = db.query(PackInstalledAsset).filter_by(tenant_id=tenant.id, pack_id="NEW").all()
    assert len(new_assets) == 35 and all(a.status == "active" for a in new_assets)
    assert svc.list_archives(tenant.id, "cleaned")[0]["id"] == archive_id
    with pytest.raises(AppError) as ei_re:
        svc.request_cleanup(archive_id, "requester")
    assert ei_re.value.code == ErrorCode.VALIDATION_ERROR
    actions = {r.action for r in db.query(RuntimeAuditLog).filter_by(tenant_id=tenant.id).all()}
    assert {"pack.archive.cleanup_request", "pack.archive.cleanup_approve", "pack.archive.cleanup"} <= actions
    op_row = db.get(PackOperationRecord, op_id)
    assert op_row.status == "succeeded"


async def test_cleanup_rejection_and_retention_guard(db, tmp_path):
    svc, adapter, tenant = await prepared(db, tmp_path, retention_days=90)
    await run_switch(svc, tenant.id, stage="activate")
    archive_id = svc.list_archives(tenant.id)[0]["id"]

    svc.request_cleanup(archive_id, "requester")
    rejected = svc.approve_cleanup(archive_id, "approver1", approve=False)
    assert rejected["status"] == "archived"
    assert rejected["first_approver"] is None and rejected["second_approver"] is None
    with pytest.raises(AppError) as ei_status:
        svc.approve_cleanup(archive_id, "approver1")
    assert ei_status.value.code == ErrorCode.VALIDATION_ERROR

    svc.request_cleanup(archive_id, "requester")
    svc.approve_cleanup(archive_id, "approver1")
    svc.approve_cleanup(archive_id, "approver2")
    with pytest.raises(AppError) as ei_ret:
        await svc.cleanup(archive_id, "operator2")
    assert ei_ret.value.code == ErrorCode.PACK_CLEANUP_NOT_APPROVED and ei_ret.value.status_code == 403
    assert "retention_until" in ei_ret.value.details
    row = db.get(PackArchive, archive_id)
    db.refresh(row)
    assert row.status == "cleanup_approved" and row.cleaned_at is None
    assert db.query(PackInstalledAsset).filter_by(
        tenant_id=tenant.id, pack_id="OLD", status="archived").count() == 35
    info = await adapter.inspect_assets(ctx_for(tenant))
    assert any(t["key"] == "old_project" for t in info["tables"].values())


async def test_switch_rejection_and_step_guards(db, tmp_path):
    svc, adapter, tenant = await prepared(db, tmp_path)
    with pytest.raises(AppError) as ei_nf:
        await svc.request_switch(tenant.id, "NOPE", "1.0.0", "x", "requester")
    assert ei_nf.value.code == ErrorCode.PACK_NOT_FOUND
    req = await svc.request_switch(tenant.id, "NEW", "1.0.0", "try", "requester")
    op_id = req["operation_id"]
    await svc.impact_report(op_id, "analyst")
    with pytest.raises(AppError) as ei_arc:
        await svc.archive(op_id, "operator1")
    assert ei_arc.value.code == ErrorCode.VALIDATION_ERROR
    with pytest.raises(AppError) as ei_ins:
        await svc.install_target(op_id, "operator1")
    assert ei_ins.value.code == ErrorCode.VALIDATION_ERROR
    with pytest.raises(AppError) as ei_act:
        await svc.activate(op_id, "operator1")
    assert ei_act.value.code == ErrorCode.VALIDATION_ERROR
    with pytest.raises(AppError) as ei_map:
        await svc.mapping_preview(op_id, "operator1")
    assert ei_map.value.code == ErrorCode.VALIDATION_ERROR
    rejected = await svc.approve(op_id, "owner1", "tenant_owner", approve=False, comment="not now")
    assert rejected["status"] == "rejected" and rejected["finished_at"] is not None
    with pytest.raises(AppError) as ei_term:
        await svc.approve(op_id, "admin1", "platform_admin")
    assert ei_term.value.code == ErrorCode.VALIDATION_ERROR
    with pytest.raises(AppError) as ei_freeze:
        await svc.freeze(op_id, "operator1")
    assert ei_freeze.value.code == ErrorCode.VALIDATION_ERROR
    with pytest.raises(AppError) as ei_rb:
        await svc.rollback(op_id, "operator1")
    assert ei_rb.value.code == ErrorCode.VALIDATION_ERROR
    db.expire_all()
    tenant = db.get(Tenant, tenant.id)
    assert tenant.status == "active" and tenant.current_pack_id == "OLD"
