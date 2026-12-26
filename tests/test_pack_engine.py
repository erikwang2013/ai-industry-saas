"""Pack engine tests: preview/install/activate, compensation, tokens, locks, health, rollback."""
from __future__ import annotations

import hashlib
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import create_engine, func
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401
from app.adapters.base import AdapterContext, TableRef
from app.adapters.memory import MemoryAdapter
from app.db import Base, utcnow
from app.errors import AppError, ErrorCode
from app.models import (
    JobRunState, PackInstalledAsset, PackInstalledDefinition, PackOperationRecord,
    PackRegistry, PackSnapshot, PlatformCapability, RuntimeAuditLog, Tenant, TenantPackBinding,
)
from app.v1.pack.installer import PackEngine
from app.v1.pack.manifest import canonical_json
from app.v1.pack.registry import PackRegistryService
from app.v1.pack.snapshot import write_snapshot
from test_manifest import default_docs, default_platforms, write_pack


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


def publish(db, tmp_path: Path, name: str = "pack") -> PackRegistry:
    return PackRegistryService(db).publish(write_pack(tmp_path / name))


def make_engine(db, adapter) -> PackEngine:
    return PackEngine(db, adapter_factory=lambda platform: adapter)


def ctx_for(tenant: Tenant) -> AdapterContext:
    return AdapterContext(tenant_id=tenant.id, platform=tenant.platform)


def asset_type_counts(db, tenant_id: int) -> dict[str, int]:
    rows = (
        db.query(PackInstalledAsset.asset_type, func.count())
        .filter(PackInstalledAsset.tenant_id == tenant_id)
        .group_by(PackInstalledAsset.asset_type)
        .all()
    )
    return {asset_type: count for asset_type, count in rows}


async def test_install_activate_happy_path(db, tmp_path):
    adapter = MemoryAdapter(platform="dingtalk")
    pack = publish(db, tmp_path)
    tenant = seed_tenant(db, "dingtalk", "happy")
    engine = make_engine(db, adapter)

    preview = await engine.preview(tenant.id, "TEST", "1.0.0", {"coding_prefix": "T1"}, actor="tester")
    assert preview["compatible"] is True, preview["blockers"]
    assert preview["pack"]["checksum"] == pack.manifest_checksum
    assert preview["defaults"]["attachment_max_mb"] == 20
    assert preview["defaults"]["scan_interval_min"] == 10
    assert preview["defaults"]["timezone"] == "Asia/Shanghai"
    assert preview["defaults"]["coding_prefix"] == "T1"
    assert preview["rollback_plan"]
    plan = preview["platform_resources"]
    assert len(plan["base_tables"]) == 14
    assert len(plan["tables"]) == 2
    assert plan["tables"][0]["name"] == "test_test_project"
    assert plan["fields"] == 7 and plan["forms"] == 2 and plan["views"] == 2
    assert plan["roles"] == 2 and plan["automations"] == 1 and plan["agents"] == 1
    assert plan["dashboards"] == 1 and plan["dictionaries"] == 1
    assert preview["confirm_token"]
    assert preview["operation_id"] == preview["preview_operation_id"]
    token = preview["confirm_token"]

    # preview must not create platform resources or a binding
    assert (await adapter.inspect_assets(ctx_for(tenant)))["tables"] == {}
    assert db.query(TenantPackBinding).filter_by(tenant_id=tenant.id).count() == 0
    preview_op = db.get(PackOperationRecord, preview["operation_id"])
    assert preview_op.status == "previewed" and preview_op.op_type == "install"
    assert preview_op.idempotency_key.startswith(f"preview:{tenant.id}:TEST:1.0.0:")

    result = await engine.install(
        tenant.id, "TEST", "1.0.0", {"coding_prefix": "T1"}, token, "idem-happy", "tester",
    )
    op_id = result["operation_id"]
    assert result["status"] == "running"
    assert result["binding"]["binding_status"] == "installing"
    assert result["binding"]["resource_namespace"] == f"t{tenant.id}_test"
    assert result["assets_count"] == 35
    assert result["definitions_count"] == 9
    assert result["migration_log"]

    assert asset_type_counts(db, tenant.id) == {
        "table": 16, "field": 7, "view": 2, "form": 2, "role": 2,
        "permission": 2, "automation": 1, "dashboard": 1, "agent": 1, "dictionary": 1,
    }
    auto_asset = db.query(PackInstalledAsset).filter_by(
        tenant_id=tenant.id, asset_type="automation").one()
    assert auto_asset.meta["trigger_owner"] == "platform"
    assert auto_asset.platform_ref.get("automation_id")
    auto_def = db.query(PackInstalledDefinition).filter_by(
        tenant_id=tenant.id, def_type="automation").one()
    assert auto_def.body_json["trigger_owner"] == "platform"
    dash_asset = db.query(PackInstalledAsset).filter_by(
        tenant_id=tenant.id, asset_type="dashboard").one()
    assert dash_asset.meta["mode"] == "native"
    form_defs = {
        row.code: row.body_json
        for row in db.query(PackInstalledDefinition).filter_by(tenant_id=tenant.id, def_type="form").all()
    }
    assert form_defs["F1"]["hosted"] is True  # requires_server_validation
    assert form_defs["F2"]["hosted"] is False
    def_types = {
        row.def_type: row.code
        for row in db.query(PackInstalledDefinition).filter_by(tenant_id=tenant.id).all()
    }
    assert def_types["state"] == "test_project"
    assert {"role", "form", "automation", "dashboard", "agent", "poka_yoke"} <= {
        row[0] for row in db.query(PackInstalledDefinition.def_type).filter_by(tenant_id=tenant.id).distinct().all()
    }
    # permissions recorded per pack table
    perm_assets = db.query(PackInstalledAsset).filter_by(
        tenant_id=tenant.id, asset_type="permission").all()
    assert {a.asset_key for a in perm_assets} == {"test_project", "test_item"}
    assert all(a.meta["roles"] == 2 for a in perm_assets)

    # platform-side inspection
    info = await adapter.inspect_assets(ctx_for(tenant), include_records=True)
    assert len(info["tables"]) == 16
    assert len(info["views"]) == 2 and len(info["forms"]) == 2
    assert len(info["permissions"]) == 2
    assert len(info["automations"]) == 1 and len(info["dashboards"]) == 1
    assert "test_test_project" in {t["name"] for t in info["tables"].values()}
    dict_table = next(t for t in info["tables"].values() if t["key"] == "base_dictionary_item")
    assert len(dict_table["records"]) == 2

    # still installing until activate
    db.refresh(tenant)
    assert tenant.status == "provisioning"
    op = db.get(PackOperationRecord, op_id)
    db.refresh(op)
    assert op.status == "running"
    binding = db.query(TenantPackBinding).filter_by(tenant_id=tenant.id).one()
    assert binding.binding_status == "installing"

    # idempotent replay returns the same operation and creates nothing new
    replay = await engine.install(
        tenant.id, "TEST", "1.0.0", {"coding_prefix": "T1"}, token, "idem-happy", "tester",
    )
    assert replay["operation_id"] == op_id and replay["status"] == "running"
    assert db.query(PackInstalledAsset).filter_by(tenant_id=tenant.id).count() == 35

    # same idempotency key with another request -> conflict
    with pytest.raises(AppError) as ei:
        await engine.install(tenant.id, "OTHER", "1.0.0", {}, token, "idem-happy", "tester")
    assert ei.value.code == ErrorCode.IDEMPOTENCY_CONFLICT
    other_tenant = seed_tenant(db, "dingtalk", "other")
    with pytest.raises(AppError) as ei2:
        await engine.install(other_tenant.id, "TEST", "1.0.0", {}, token, "idem-happy", "tester")
    assert ei2.value.code == ErrorCode.IDEMPOTENCY_CONFLICT

    health = await engine.operation_health(op_id)
    assert health["ok"] is True, health["issues"]
    assert health["checked_assets"] == 35
    assert health["assets_count"] == 35 and health["definitions_count"] == 9

    activated = await engine.activate(tenant.id, op_id, "tester")
    assert activated["status"] == "succeeded" and activated["activated"] is True
    assert activated["tenant_status"] == "active"
    db.refresh(tenant)
    assert tenant.status == "active"
    assert tenant.current_pack_id == "TEST" and tenant.current_pack_version == "1.0.0"
    db.refresh(binding)
    assert binding.binding_status == "active" and binding.activated_at is not None
    op = db.get(PackOperationRecord, op_id)
    db.refresh(op)
    assert op.status == "succeeded" and op.finished_at is not None

    tenant_health = await engine.health(tenant.id)
    assert tenant_health["ok"] is True
    assert tenant_health["tenant_status"] == "active"
    assert tenant_health["binding"]["binding_status"] == "active"

    report = await engine.get_operation(op_id)
    assert report["status"] == "succeeded"
    assert report["binding"]["binding_status"] == "active"
    assert report["pack_id"] == "TEST" and report["version"] == "1.0.0"

    # replay after activation still returns original op
    replay_after = await engine.install(tenant.id, "TEST", "1.0.0", {}, token, "idem-happy", "tester")
    assert replay_after["operation_id"] == op_id and replay_after["status"] == "succeeded"

    actions = {row.action for row in db.query(RuntimeAuditLog).filter_by(tenant_id=tenant.id).all()}
    assert "pack.activate" in actions

    with pytest.raises(AppError) as ei3:
        await engine.preview(tenant.id, "TEST", "1.0.0")
    assert ei3.value.code == ErrorCode.PACK_ALREADY_BOUND


async def test_install_wecom_service_fallbacks(db, tmp_path):
    adapter = MemoryAdapter(platform="wecom")
    publish(db, tmp_path)
    tenant = seed_tenant(db, "wecom", "wecom1")
    engine = make_engine(db, adapter)

    preview = await engine.preview(tenant.id, "TEST", "1.0.0")
    assert preview["compatible"] is True, preview["blockers"]
    plan = preview["platform_resources"]
    assert plan["service_scheduler_rules"] == 1
    assert plan["dashboards_service"] == 1
    assert plan["forms_hosted"] == 2

    result = await engine.install(tenant.id, "TEST", "1.0.0", {}, preview["confirm_token"], "idem-wecom", "t")
    op_id = result["operation_id"]
    auto_asset = db.query(PackInstalledAsset).filter_by(
        tenant_id=tenant.id, asset_type="automation").one()
    assert auto_asset.meta["trigger_owner"] == "service"
    assert auto_asset.platform_ref["source"] == "service_scheduler"
    dash_asset = db.query(PackInstalledAsset).filter_by(
        tenant_id=tenant.id, asset_type="dashboard").one()
    assert dash_asset.meta["mode"] == "service_fallback"
    auto_def = db.query(PackInstalledDefinition).filter_by(
        tenant_id=tenant.id, def_type="automation").one()
    assert auto_def.body_json["trigger_owner"] == "service"
    form_def = db.query(PackInstalledDefinition).filter_by(
        tenant_id=tenant.id, def_type="form", code="F1").one()
    assert form_def.body_json["hosted"] is True

    info = await adapter.inspect_assets(ctx_for(tenant))
    assert info["automations"] == {} and info["dashboards"] == {}

    health = await engine.operation_health(op_id)
    assert health["ok"] is True, health["issues"]
    activated = await engine.activate(tenant.id, op_id, "tester")
    assert activated["status"] == "succeeded"


async def test_failed_install_compensates_and_token_reuse_rejected(db, tmp_path):
    adapter = MemoryAdapter(platform="dingtalk", fail_on=["create_form"])
    publish(db, tmp_path)
    tenant = seed_tenant(db, "dingtalk", "fail1")
    engine = make_engine(db, adapter)

    preview = await engine.preview(tenant.id, "TEST", "1.0.0")
    token = preview["confirm_token"]
    with pytest.raises(AppError) as ei:
        await engine.install(tenant.id, "TEST", "1.0.0", {}, token, "idem-fail", "tester")
    err = ei.value
    assert err.code == ErrorCode.PLATFORM_OPERATION_FAILED
    assert err.status_code == 502
    op_id = err.details["operation_id"]

    db.expire_all()
    op = db.get(PackOperationRecord, op_id)
    assert op.status == "failed" and op.finished_at is not None
    assert "injected failure: create_form" in op.error_message
    steps = {entry["step"]: entry for entry in op.migration_log}
    assert steps["install"]["status"] == "failed"
    assert steps["compensate"]["status"] == "done"
    assert steps["compensate"]["orphans"] == []
    assert steps["compensate"]["deleted"] > 0

    assert db.query(TenantPackBinding).filter_by(tenant_id=tenant.id).count() == 0
    assert db.query(PackInstalledAsset).filter_by(tenant_id=tenant.id).count() == 0
    assert db.query(PackInstalledDefinition).filter_by(tenant_id=tenant.id).count() == 0
    info = await adapter.inspect_assets(ctx_for(tenant))
    assert info["tables"] == {}
    assert info["views"] == {} and info["forms"] == {}
    assert info["permissions"] == {}
    assert info["automations"] == {} and info["dashboards"] == {}
    tenant = db.get(Tenant, tenant.id)
    assert tenant.status == "provisioning"

    lock = db.query(JobRunState).filter_by(job_key=f"pack:tenant:{tenant.id}").one()
    assert lock.lock_owner is None and lock.status == "failed"

    preview_op = db.get(PackOperationRecord, preview["operation_id"])
    assert preview_op.status == "approved"

    # consumed token cannot be reused
    with pytest.raises(AppError) as ei2:
        await engine.install(tenant.id, "TEST", "1.0.0", {}, token, "idem-fail-retry", "tester")
    assert ei2.value.code == ErrorCode.PACK_CONFIRM_TOKEN_INVALID

    # tenant can be retried with a fresh preview/install
    fresh = await engine.preview(tenant.id, "TEST", "1.0.0")
    assert fresh["compatible"] is True and fresh["confirm_token"] != token
    with pytest.raises(AppError) as ei3:
        await engine.install(tenant.id, "TEST", "1.0.0", {}, fresh["confirm_token"], "idem-fail-2", "tester")
    assert ei3.value.code == ErrorCode.PLATFORM_OPERATION_FAILED


async def test_failed_install_orphans_flagged_partial_failure(db, tmp_path):
    adapter = MemoryAdapter(platform="dingtalk", fail_on=["create_form", "delete_asset", "delete_table"])
    publish(db, tmp_path)
    tenant = seed_tenant(db, "dingtalk", "orphan1")
    engine = make_engine(db, adapter)

    preview = await engine.preview(tenant.id, "TEST", "1.0.0")
    with pytest.raises(AppError) as ei:
        await engine.install(tenant.id, "TEST", "1.0.0", {}, preview["confirm_token"], "idem-orphan", "t")
    err = ei.value
    assert err.code == ErrorCode.PACK_INSTALL_PARTIAL_FAILED
    assert err.status_code == 500
    assert err.details["orphans"]
    op_id = err.details["operation_id"]

    db.expire_all()
    op = db.get(PackOperationRecord, op_id)
    assert op.status == "failed"
    steps = {entry["step"]: entry for entry in op.migration_log}
    assert steps["compensate"]["status"] == "partial"
    assert len(steps["compensate"]["orphans"]) == len(err.details["orphans"])
    rows = db.query(PackInstalledAsset).filter_by(tenant_id=tenant.id).all()
    assert len(rows) >= 20
    assert all(row.status == "orphan" and (row.meta or {}).get("orphan") is True for row in rows)
    assert db.query(TenantPackBinding).filter_by(tenant_id=tenant.id).count() == 0
    lock = db.query(JobRunState).filter_by(job_key=f"pack:tenant:{tenant.id}").one()
    assert lock.lock_owner is None and lock.status == "failed"


async def test_confirm_token_expiry_mismatch_and_preview_stale(db, tmp_path):
    adapter = MemoryAdapter(platform="dingtalk")
    publish(db, tmp_path)
    tenant = seed_tenant(db, "dingtalk", "tok1")
    engine = make_engine(db, adapter)
    preview = await engine.preview(tenant.id, "TEST", "1.0.0")
    token = preview["confirm_token"]

    with pytest.raises(AppError) as ei:
        await engine.install(tenant.id, "TEST", "1.0.0", {}, "not-a-token", "idem-a", "t")
    assert ei.value.code == ErrorCode.PACK_CONFIRM_TOKEN_INVALID

    preview_op = db.get(PackOperationRecord, preview["operation_id"])
    report = dict(preview_op.preview_report)
    report["_confirm_expires_at"] = (utcnow() - timedelta(minutes=1)).isoformat()
    preview_op.preview_report = report
    db.commit()
    with pytest.raises(AppError) as ei2:
        await engine.install(tenant.id, "TEST", "1.0.0", {}, token, "idem-b", "t")
    assert ei2.value.code == ErrorCode.PACK_CONFIRM_TOKEN_EXPIRED

    # token bound to other tenant/pack is rejected
    other = seed_tenant(db, "dingtalk", "tok2")
    fresh = await engine.preview(tenant.id, "TEST", "1.0.0")
    with pytest.raises(AppError) as ei3:
        await engine.install(other.id, "TEST", "1.0.0", {}, fresh["confirm_token"], "idem-c", "t")
    assert ei3.value.code == ErrorCode.PACK_CONFIRM_TOKEN_INVALID

    # changed pack checksum makes preview stale
    pack = db.query(PackRegistry).filter_by(pack_id="TEST", version="1.0.0").one()
    pack.manifest_checksum = "0" * 64
    db.commit()
    with pytest.raises(AppError) as ei4:
        await engine.install(tenant.id, "TEST", "1.0.0", {}, fresh["confirm_token"], "idem-d", "t")
    assert ei4.value.code == ErrorCode.PACK_PREVIEW_STALE


async def test_deprecated_pack_cannot_be_installed(db, tmp_path):
    adapter = MemoryAdapter(platform="dingtalk")
    publish(db, tmp_path)
    tenant = seed_tenant(db, "dingtalk", "dep1")
    engine = make_engine(db, adapter)
    preview = await engine.preview(tenant.id, "TEST", "1.0.0")
    PackRegistryService(db).deprecate("TEST", "1.0.0")
    with pytest.raises(AppError) as ei:
        await engine.install(tenant.id, "TEST", "1.0.0", {}, preview["confirm_token"], "idem-dep", "t")
    assert ei.value.code == ErrorCode.PACK_NOT_FOUND
    with pytest.raises(AppError) as ei2:
        await engine.preview(tenant.id, "TEST", "1.0.0")
    assert ei2.value.code == ErrorCode.PACK_NOT_FOUND


async def test_capability_blockers_prevent_preview_and_install(db, tmp_path):
    adapter = MemoryAdapter(platform="dingtalk")
    publish(db, tmp_path)
    tenant = seed_tenant(db, "dingtalk", "cap1")
    db.add(PlatformCapability(platform="dingtalk", capability="table.create", level="native", detail={}))
    db.commit()
    engine = make_engine(db, adapter)

    preview = await engine.preview(tenant.id, "TEST", "1.0.0")
    assert preview["compatible"] is False
    assert any(b["code"] == "PLATFORM_CAPABILITY_MISSING" for b in preview["blockers"])
    with pytest.raises(AppError) as ei:
        await engine.install(tenant.id, "TEST", "1.0.0", {}, preview["confirm_token"], "idem-cap", "t")
    assert ei.value.code == ErrorCode.PLATFORM_CAPABILITY_MISSING
    assert ei.value.status_code == 422
    assert ei.value.details["blockers"]
    assert db.query(TenantPackBinding).filter_by(tenant_id=tenant.id).count() == 0
    assert db.query(PackInstalledAsset).filter_by(tenant_id=tenant.id).count() == 0

    # rejection does not consume the confirm token; fixing capability rows requires a fresh preview
    db.query(PlatformCapability).filter_by(platform="dingtalk").delete()
    db.commit()
    with pytest.raises(AppError) as ei_stale:
        await engine.install(tenant.id, "TEST", "1.0.0", {}, preview["confirm_token"], "idem-cap", "t")
    assert ei_stale.value.code == ErrorCode.PACK_PREVIEW_STALE
    fresh = await engine.preview(tenant.id, "TEST", "1.0.0")
    assert fresh["compatible"] is True
    result = await engine.install(tenant.id, "TEST", "1.0.0", {}, fresh["confirm_token"], "idem-cap", "t")
    assert result["status"] == "running"


async def test_unsupported_platform_blocked(db, tmp_path):
    platforms = {"dingtalk": default_platforms()["dingtalk"], "fallback_allow": []}
    PackRegistryService(db).publish(
        write_pack(tmp_path / "pack2", pack_id="TEST2", manifest_overrides={"platforms": platforms}))
    adapter = MemoryAdapter(platform="wecom")
    tenant = seed_tenant(db, "wecom", "nope1")
    engine = make_engine(db, adapter)
    preview = await engine.preview(tenant.id, "TEST2", "1.0.0")
    assert preview["compatible"] is False
    assert any(b["code"] == "PACK_INCOMPATIBLE" for b in preview["blockers"])
    with pytest.raises(AppError) as ei:
        await engine.install(tenant.id, "TEST2", "1.0.0", {}, preview["confirm_token"], "idem-nope", "t")
    assert ei.value.code == ErrorCode.PACK_INCOMPATIBLE
    assert ei.value.status_code == 422


async def test_tenant_lock_conflict_and_expired_lock_recovery(db, tmp_path):
    adapter = MemoryAdapter(platform="dingtalk")
    publish(db, tmp_path)
    tenant = seed_tenant(db, "dingtalk", "lock1")
    engine = make_engine(db, adapter)
    preview = await engine.preview(tenant.id, "TEST", "1.0.0")
    token = preview["confirm_token"]

    lock_row = JobRunState(
        tenant_id=tenant.id, job_key=f"pack:tenant:{tenant.id}", run_id="run-lock-1",
        lock_owner="other-worker", lock_expires_at=utcnow() + timedelta(minutes=5), status="running",
    )
    db.add(lock_row)
    db.commit()
    with pytest.raises(AppError) as ei:
        await engine.install(tenant.id, "TEST", "1.0.0", {}, token, "idem-lock", "t")
    assert ei.value.code == ErrorCode.PACK_LOCK_TIMEOUT
    assert ei.value.status_code == 409
    db.expire_all()
    preview_op = db.get(PackOperationRecord, preview["operation_id"])
    assert preview_op.status == "previewed"
    assert db.query(PackInstalledAsset).filter_by(tenant_id=tenant.id).count() == 0

    lock_row = db.get(JobRunState, lock_row.id)
    lock_row.lock_expires_at = utcnow() - timedelta(seconds=1)
    db.commit()
    result = await engine.install(tenant.id, "TEST", "1.0.0", {}, token, "idem-lock", "t")
    assert result["status"] == "running"
    db.expire_all()
    lock_row = db.get(JobRunState, lock_row.id)
    assert lock_row.lock_owner is None and lock_row.status == "succeeded"


async def test_health_detects_missing_asset_and_blocks_activation(db, tmp_path):
    adapter = MemoryAdapter(platform="dingtalk")
    publish(db, tmp_path)
    tenant = seed_tenant(db, "dingtalk", "health1")
    engine = make_engine(db, adapter)
    preview = await engine.preview(tenant.id, "TEST", "1.0.0")
    result = await engine.install(tenant.id, "TEST", "1.0.0", {}, preview["confirm_token"], "idem-h", "t")
    op_id = result["operation_id"]
    assert (await engine.operation_health(op_id))["ok"] is True

    asset = db.query(PackInstalledAsset).filter_by(
        tenant_id=tenant.id, asset_type="table", asset_key="test_project").one()
    ref = asset.platform_ref
    await adapter.delete_table(
        ctx_for(tenant),
        TableRef(table_id=ref["table_id"], name=ref["name"], key=ref["key"]),
    )
    health = await engine.operation_health(op_id)
    assert health["ok"] is False
    assert any(i["code"] == "ASSET_MISSING_ON_PLATFORM" and i["asset"] == "table:test_project"
               for i in health["issues"])

    with pytest.raises(AppError) as ei:
        await engine.activate(tenant.id, op_id, "tester")
    assert ei.value.code == ErrorCode.PLATFORM_OPERATION_FAILED
    assert ei.value.status_code == 422
    assert ei.value.details["health"]["ok"] is False
    db.expire_all()
    tenant = db.get(Tenant, tenant.id)
    assert tenant.status == "provisioning"
    op = db.get(PackOperationRecord, op_id)
    assert op.status == "running"
    assert any(step.get("step") == "health_check" for step in op.migration_log)

    tenant_health = await engine.health(tenant.id)
    assert tenant_health["ok"] is False
    assert tenant_health["issues"]


async def test_rollback_removes_assets_and_archives_binding(db, tmp_path):
    adapter = MemoryAdapter(platform="dingtalk")
    publish(db, tmp_path)
    tenant = seed_tenant(db, "dingtalk", "rb1")
    engine = make_engine(db, adapter)
    preview = await engine.preview(tenant.id, "TEST", "1.0.0")
    result = await engine.install(tenant.id, "TEST", "1.0.0", {}, preview["confirm_token"], "idem-rb", "t")
    op_id = result["operation_id"]
    await engine.activate(tenant.id, op_id, "tester")

    rolled = await engine.rollback(tenant.id, op_id, "tester")
    assert rolled["status"] == "rolled_back"
    assert rolled["orphans"] == []
    assert rolled["deleted"] >= 30
    assert rolled["binding"]["binding_status"] == "archived"

    db.expire_all()
    tenant = db.get(Tenant, tenant.id)
    assert tenant.status == "provisioning"
    assert tenant.current_pack_id is None and tenant.current_pack_version is None
    binding = db.query(TenantPackBinding).filter_by(tenant_id=tenant.id).one()
    assert binding.binding_status == "archived" and binding.archived_at is not None
    assert db.query(PackInstalledAsset).filter_by(tenant_id=tenant.id).count() == 0
    assert db.query(PackInstalledDefinition).filter_by(tenant_id=tenant.id).count() == 0
    info = await adapter.inspect_assets(ctx_for(tenant))
    assert info["tables"] == {} and info["forms"] == {}
    assert info["automations"] == {} and info["dashboards"] == {}
    assert info["permissions"] == {}


async def test_base_entity_maps_to_base_table(db, tmp_path):
    entities = {"entities": [*default_docs()["entities"]["entities"], {
        "key": "base_notification_outbox", "name": "D14", "label": "通知发件箱",
        "main_object": False,
        "fields": [
            {"key": "rule_id", "label": "规则", "type": "string", "required": True},
            {"key": "dedupe_key", "label": "去重", "type": "string", "required": True, "unique": True},
            {"key": "extra_note", "label": "备注", "type": "text"},
        ],
    }]}
    forms = {"forms": [*default_docs()["forms"]["forms"], {
        "key": "F3", "name": "发件箱", "entity": "base_notification_outbox", "roles": ["R2"],
    }]}
    PackRegistryService(db).publish(write_pack(
        tmp_path / "pack", docs_overrides={"entities": entities, "forms": forms}))
    adapter = MemoryAdapter(platform="dingtalk")
    tenant = seed_tenant(db, "dingtalk", "base1")
    engine = make_engine(db, adapter)

    preview = await engine.preview(tenant.id, "TEST", "1.0.0")
    assert preview["compatible"] is True, preview["blockers"]
    base_plan = next(t for t in preview["platform_resources"]["tables"]
                     if t["key"] == "base_notification_outbox")
    assert base_plan["name"] == "base_notification_outbox" and base_plan["base"] is True

    result = await engine.install(tenant.id, "TEST", "1.0.0", {}, preview["confirm_token"], "idem-base", "t")
    table_rows = db.query(PackInstalledAsset).filter_by(
        tenant_id=tenant.id, asset_type="table", asset_key="base_notification_outbox").all()
    assert len(table_rows) == 1 and table_rows[0].meta["kind"] == "base"
    field_asset = db.query(PackInstalledAsset).filter_by(
        tenant_id=tenant.id, asset_type="field", asset_key="base_notification_outbox.extra_note").one()
    assert field_asset.meta["type"] == "text"

    info = await adapter.inspect_assets(ctx_for(tenant))
    base_table_id = next(tid for tid, t in info["tables"].items() if t["key"] == "base_notification_outbox")
    assert "extra_note" in info["tables"][base_table_id]["fields"]
    assert not any(t["name"].startswith("test_base_") for t in info["tables"].values())
    form_f3 = next(f for f in info["forms"].values() if f["key"] == "F3")
    assert form_f3["table_id"] == base_table_id

    health = await engine.operation_health(result["operation_id"])
    assert health["ok"] is True, health["issues"]


def test_write_snapshot_creates_file_and_row(db, tmp_path):
    tenant = seed_tenant(db, "dingtalk", "snap")
    data = {"pack_id": "TEST", "rows": [1, 2]}
    row = write_snapshot(
        db, tenant.id, None, data, storage_dir=tmp_path / "snapshots", row_counts={"rows": 2},
    )
    path = Path(row.storage_path)
    assert path.is_file()
    assert path.parent == tmp_path / "snapshots"
    expected = canonical_json(data).encode("utf-8")
    assert path.read_bytes() == expected
    assert row.checksum == hashlib.sha256(expected).hexdigest()
    assert row.size_bytes == len(expected)
    assert row.row_counts == {"rows": 2}
    assert db.query(PackSnapshot).filter_by(tenant_id=tenant.id).count() == 1
