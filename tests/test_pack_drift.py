"""Drift inspection, reconcile and repair plan tests (MP-ENG-13)."""
from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401
from app.adapters.base import AdapterContext, TableSpec
from app.adapters.memory import MemoryAdapter
from app.db import Base, utcnow
from app.models import (
    JobRunState, PackInstalledAsset, PackInstalledDefinition, PackOperationRecord,
    PackSnapshot, PlatformCapability, RuntimeAuditLog, Tenant,
)
from app.v1.pack.drift import DriftService
from app.v1.pack.installer import PackEngine
from app.v1.pack.registry import PackRegistryService
from test_manifest import write_pack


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


def publish(db, tmp_path: Path):
    return PackRegistryService(db).publish(write_pack(tmp_path / "pack"))


async def install_and_activate(db, tmp_path: Path, platform: str = "dingtalk", code: str = "drift1"):
    adapter = MemoryAdapter(platform=platform)
    pack = publish(db, tmp_path)
    tenant = seed_tenant(db, platform, code)
    engine = PackEngine(db, adapter_factory=lambda p: adapter)
    preview = await engine.preview(tenant.id, "TEST", "1.0.0")
    assert preview["compatible"] is True, preview["blockers"]
    result = await engine.install(
        tenant.id, "TEST", "1.0.0", {}, preview["confirm_token"], f"idem-{code}", "tester")
    await engine.activate(tenant.id, result["operation_id"], "tester")
    db.expire_all()
    return adapter, engine, db.get(Tenant, tenant.id), pack


def ctx_for(tenant: Tenant) -> AdapterContext:
    return AdapterContext(tenant_id=tenant.id, platform=tenant.platform)


async def test_clean_install_drift_and_reconcile_ok(db, tmp_path):
    adapter, engine, tenant, pack = await install_and_activate(db, tmp_path)
    svc = DriftService(db, adapter_factory=lambda p: adapter)

    drift = await svc.inspect_drift(tenant.id)
    assert drift["ok"] is True, drift["issues"]
    assert drift["issues"] == []
    assert drift["drift"] is False
    assert drift["tenant_id"] == tenant.id
    assert drift["pack_id"] == "TEST" and drift["version"] == "1.0.0"
    assert drift["checked_assets"] > 0
    assert drift["checked_at"]
    assert db.query(RuntimeAuditLog).filter_by(action="pack.drift.detected").count() == 0
    row = db.query(JobRunState).filter_by(job_key=f"drift:{tenant.id}").one()
    assert row.status == "succeeded" and row.alert_flag is False
    assert row.last_run_at is not None
    assert row.payload_summary["issues"] == 0

    rec = await svc.reconcile(tenant.id)
    assert rec["ok"] is True, rec["issues"]
    assert rec["issues"] == []
    assert rec["tenant_id"] == tenant.id
    assert rec["checked_at"]
    assert rec["counts"]["orphan_assets"] == 0
    assert rec["counts"]["stale_locks"] == 0
    rec_row = db.query(JobRunState).filter_by(job_key=f"reconcile:{tenant.id}").one()
    assert rec_row.status == "succeeded" and rec_row.alert_flag is False
    audit = db.query(RuntimeAuditLog).filter_by(tenant_id=tenant.id, action="pack.reconcile").one()
    assert audit.result == "ok"
    assert audit.pack_id == "TEST" and audit.pack_version == "1.0.0"


async def test_drift_detects_missing_and_extra_assets(db, tmp_path):
    adapter, engine, tenant, pack = await install_and_activate(db, tmp_path)
    ctx = ctx_for(tenant)

    view_asset = db.query(PackInstalledAsset).filter_by(
        tenant_id=tenant.id, asset_type="view", asset_key="F2").one()
    await adapter.delete_asset(ctx, "view", view_asset.platform_ref)
    field_asset = db.query(PackInstalledAsset).filter_by(
        tenant_id=tenant.id, asset_type="field", asset_key="test_item.item_no").one()
    await adapter.delete_asset(ctx, "field", field_asset.platform_ref)
    table_asset = db.query(PackInstalledAsset).filter_by(
        tenant_id=tenant.id, asset_type="table", asset_key="test_project").one()
    await adapter.delete_asset(ctx, "table", table_asset.platform_ref)
    await adapter.create_table(ctx, TableSpec(key="stray_table", name="stray_table", label="Stray"))

    svc = DriftService(db, adapter_factory=lambda p: adapter)
    result = await svc.inspect_drift(tenant.id)
    assert result["ok"] is False and result["drift"] is True
    by_asset = {i["asset"]: i for i in result["issues"] if "asset" in i}

    for asset_ref, action in (
        ("view:F2", "recreate_asset"),
        ("table:test_project", "recreate_asset"),
        ("field:test_item.item_no", "reapply_mapping"),
    ):
        issue = by_asset[asset_ref]
        assert issue["code"] == "ASSET_MISSING_ON_PLATFORM"
        assert issue["severity"] == "error"
        assert issue["repair"]["action"] == action
        assert issue["repair"]["asset_type"] == asset_ref.split(":")[0]
        assert issue["repair"]["asset_key"] == asset_ref.split(":", 1)[1]
        assert issue["repair"]["description"]

    extra = by_asset["table:stray_table"]
    assert extra["code"] == "ASSET_EXTRA_ON_PLATFORM"
    assert extra["severity"] == "warning"
    assert extra["repair"]["action"] == "review_remove"

    audit = db.query(RuntimeAuditLog).filter_by(
        tenant_id=tenant.id, action="pack.drift.detected").one()
    assert audit.object_type == "tenant" and audit.object_id == str(tenant.id)
    assert audit.pack_id == "TEST" and audit.pack_version == "1.0.0"
    assert audit.result == "failed"
    assert "ASSET_MISSING_ON_PLATFORM" in audit.reason
    assert "ASSET_EXTRA_ON_PLATFORM" in audit.reason
    assert audit.after_json["checked_assets"] == result["checked_assets"]
    assert len(audit.after_json["issues"]) == len(result["issues"])

    row = db.query(JobRunState).filter_by(job_key=f"drift:{tenant.id}").one()
    assert row.status == "failed" and row.alert_flag is True
    assert row.payload_summary["issues"] == len(result["issues"])
    assert "ASSET_MISSING_ON_PLATFORM" in row.payload_summary["codes"]

    plan = svc.repair_plan(tenant.id, result["issues"])
    assert plan and all(step["auto"] is False for step in plan)


async def test_tampered_definition_and_trigger_owner(db, tmp_path):
    adapter, engine, tenant, pack = await install_and_activate(db, tmp_path)
    role_def = db.query(PackInstalledDefinition).filter_by(
        tenant_id=tenant.id, def_type="role", code="R1").one()
    role_def.body_json = {**role_def.body_json, "name": "tampered"}
    auto_def = db.query(PackInstalledDefinition).filter_by(
        tenant_id=tenant.id, def_type="automation", code="A1").one()
    auto_def.body_json = {**auto_def.body_json, "trigger_owner": "sideways"}
    db.commit()

    svc = DriftService(db, adapter_factory=lambda p: adapter)
    result = await svc.inspect_drift(tenant.id)
    assert result["ok"] is False and result["drift"] is True
    codes = {(i["code"], i.get("asset")) for i in result["issues"]}
    assert ("DEFINITION_CHECKSUM_MISMATCH", "role:R1") in codes
    assert ("DEFINITION_CHECKSUM_MISMATCH", "automation:A1") in codes
    assert ("TRIGGER_OWNER_INVALID", "automation:A1") in codes

    mismatch = next(i for i in result["issues"]
                    if i["code"] == "DEFINITION_CHECKSUM_MISMATCH" and i["asset"] == "role:R1")
    assert mismatch["severity"] == "error"
    assert mismatch["repair"]["action"] == "reload_definition_from_pack"
    invalid = next(i for i in result["issues"] if i["code"] == "TRIGGER_OWNER_INVALID")
    assert invalid["severity"] == "error"
    assert invalid["repair"]["action"] == "set_trigger_owner"

    # duplicate platform automation id across two assets
    auto_asset = db.query(PackInstalledAsset).filter_by(
        tenant_id=tenant.id, asset_type="automation").one()
    dup = PackInstalledAsset(
        tenant_id=tenant.id, pack_id="TEST", pack_version="1.0.0",
        asset_type="automation", asset_key="A_dup",
        platform_ref=dict(auto_asset.platform_ref), meta=dict(auto_asset.meta), status="active",
    )
    db.add(dup)
    db.commit()
    result2 = await svc.inspect_drift(tenant.id, persist=False)
    assert any(i["code"] == "DUPLICATE_TRIGGER_OWNER" for i in result2["issues"])


async def test_capability_matrix_drift(db, tmp_path):
    adapter, engine, tenant, pack = await install_and_activate(db, tmp_path)
    svc = DriftService(db, adapter_factory=lambda p: adapter)

    # no DB capability rows -> no failed-inspection noise; no warnings
    assert (await svc.inspect_drift(tenant.id, persist=False))["issues"] == []

    db.add(PlatformCapability(platform="dingtalk", capability="table.create", level="native", detail={}))
    db.commit()
    assert (await svc.inspect_drift(tenant.id, persist=False))["issues"] == []

    row = db.query(PlatformCapability).filter_by(platform="dingtalk", capability="table.create").one()
    row.level = "workaround"
    db.commit()
    result = await svc.inspect_drift(tenant.id, persist=True)
    cap_issues = [i for i in result["issues"] if i["code"] == "CAPABILITY_MATRIX_DRIFT"]
    assert len(cap_issues) == 1
    assert cap_issues[0]["severity"] == "warning"
    assert cap_issues[0]["asset"] == "capability:table.create"
    assert cap_issues[0]["repair"]["action"] == "update_capability_matrix"
    assert result["drift"] is True

    audit = db.query(RuntimeAuditLog).filter_by(
        tenant_id=tenant.id, action="pack.drift.detected").one()
    assert audit.result == "warning"
    job = db.query(JobRunState).filter_by(job_key=f"drift:{tenant.id}").one()
    assert job.status == "failed" and job.alert_flag is True


async def test_reconcile_detects_stale_state(db, tmp_path):
    adapter, engine, tenant, pack = await install_and_activate(db, tmp_path)
    svc = DriftService(db, adapter_factory=lambda p: adapter)

    clean = await svc.reconcile(tenant.id)
    assert clean["ok"] is True and clean["issues"] == []

    now = utcnow()
    db.add(JobRunState(
        tenant_id=tenant.id, job_key=f"worker:{tenant.id}", run_id="stale-run-1",
        lock_owner="w1", lock_expires_at=now - timedelta(hours=1), status="running",
    ))
    db.add(PackOperationRecord(
        tenant_id=tenant.id, op_type="upgrade", to_pack_id="TEST", to_version="1.0.0",
        status="running", requested_by="tester", idempotency_key="idem-stuck-1",
        started_at=now - timedelta(hours=2),
    ))
    db.add(PackOperationRecord(
        tenant_id=tenant.id, op_type="install", to_pack_id="TEST", to_version="1.0.0",
        status="previewed", requested_by="tester", idempotency_key="idem-expired-preview",
        confirm_token="tok-expired", preview_report={"_confirm_expires_at": (now - timedelta(minutes=1)).isoformat()},
    ))
    db.add(PackSnapshot(
        tenant_id=tenant.id, snapshot_type="json_export", storage_path="/tmp/expired-snapshot.json",
        checksum="0" * 64, expires_at=now - timedelta(hours=1),
    ))
    db.add(PackInstalledAsset(
        tenant_id=tenant.id, pack_id="TEST", pack_version="1.0.0", asset_type="table",
        asset_key="orphan_table", platform_ref={"table_id": "tbl_orphan"}, status="orphan",
    ))
    db.add(PackInstalledAsset(
        tenant_id=tenant.id, pack_id="TEST", pack_version="1.0.0", asset_type="agent",
        asset_key="G_missing_def", platform_ref={"runtime": "service"}, status="active",
    ))
    db.commit()

    result = await svc.reconcile(tenant.id)
    assert result["ok"] is False
    codes = {i["code"] for i in result["issues"]}
    assert {"STALE_LOCK", "STUCK_OPERATION", "SNAPSHOT_EXPIRED", "ORPHAN_ASSETS",
            "ASSET_DEFINITION_GAP", "EXPIRED_PREVIEW"} <= codes
    assert result["counts"]["orphan_assets"] == 1
    assert result["counts"]["stuck_operations"] == 1
    assert result["counts"]["stale_locks"] == 1
    assert result["counts"]["expired_snapshots"] == 1
    assert result["counts"]["expired_previews"] == 1
    assert result["counts"]["asset_definition_gaps"] == 1

    snap_issue = next(i for i in result["issues"] if i["code"] == "SNAPSHOT_EXPIRED")
    assert snap_issue["repair"]["action"] == "archive_or_delete_snapshot"
    gap_issue = next(i for i in result["issues"] if i["code"] == "ASSET_DEFINITION_GAP")
    assert gap_issue["repair"]["action"] == "reload_definition_from_pack"

    audit = (
        db.query(RuntimeAuditLog)
        .filter_by(tenant_id=tenant.id, action="pack.reconcile")
        .order_by(RuntimeAuditLog.id.desc())
        .first()
    )
    assert audit.result == "failed"
    row = db.query(JobRunState).filter_by(job_key=f"reconcile:{tenant.id}").one()
    assert row.status == "failed" and row.alert_flag is True

    plan = svc.repair_plan(tenant.id, result["issues"])
    assert len(plan) == len({(s["action"], s["target"]) for s in plan})
    assert all(step["auto"] is False for step in plan)

    # tenant/binding consistency mismatch
    tenant.status = "frozen"
    db.commit()
    mismatch = await svc.reconcile(tenant.id, persist=False)
    assert any(i["code"] == "BINDING_TENANT_MISMATCH" for i in mismatch["issues"])


def test_repair_plan_dedupes_and_orders(db):
    svc = DriftService(db, adapter_factory=lambda p: None)
    issues = [
        {"code": "ASSET_MISSING_ON_PLATFORM", "severity": "error", "asset": "view:F2",
         "message": "view F2 missing",
         "repair": {"action": "recreate_asset", "asset_type": "view", "asset_key": "F2",
                    "description": "recreate view F2"}},
        {"code": "ASSET_MISSING_ON_PLATFORM", "severity": "error", "asset": "view:F2",
         "message": "duplicate",
         "repair": {"action": "recreate_asset", "asset_type": "view", "asset_key": "F2",
                    "description": "duplicate"}},
        {"code": "DEFINITION_CHECKSUM_MISMATCH", "severity": "error", "asset": "role:R1",
         "message": "checksum",
         "repair": {"action": "reload_definition_from_pack", "asset_type": "role", "asset_key": "R1",
                    "description": "reload role R1"}},
        {"code": "CAPABILITY_MATRIX_DRIFT", "severity": "warning", "asset": "capability:table.create",
         "message": "drift",
         "repair": {"action": "update_capability_matrix", "capability": "table.create",
                    "description": "update capability"}},
        {"code": "NO_REPAIR", "severity": "warning", "message": "nothing to suggest"},
    ]
    plan = svc.repair_plan(tenant_id=7, issues=issues)
    assert [s["order"] for s in plan] == [1, 2, 3, 4]
    assert all(s["auto"] is False for s in plan)
    assert len({(s["action"], s["target"]) for s in plan}) == 4
    assert plan[0] == {
        "order": 1, "action": "recreate_asset", "target": "view:F2",
        "description": "recreate view F2", "auto": False,
    }
    assert plan[1]["action"] == "reload_definition_from_pack" and plan[1]["target"] == "role:R1"
    assert plan[2]["action"] == "update_capability_matrix"
    assert plan[2]["target"] == "capability:table.create"
    assert plan[3]["action"] == "manual_review" and plan[3]["target"] == "tenant:7"


class _BrokenInspectAdapter(MemoryAdapter):
    async def inspect_assets(self, ctx):
        raise RuntimeError("inspection endpoint down")


class _BrokenCapsAdapter(MemoryAdapter):
    async def capabilities(self, ctx):
        raise RuntimeError("capability endpoint down")


async def test_adapter_failures_report_issue_without_crash(db, tmp_path):
    adapter, engine, tenant, pack = await install_and_activate(db, tmp_path)

    broken = _BrokenInspectAdapter(platform="dingtalk")
    svc = DriftService(db, adapter_factory=lambda p: broken)
    result = await svc.inspect_drift(tenant.id, persist=False)
    assert result["ok"] is False and result["drift"] is True
    failed = [i for i in result["issues"] if i["code"] == "ADAPTER_INSPECTION_FAILED"]
    assert failed and failed[0]["repair"]["action"] == "check_platform_credentials"
    assert "inspection endpoint down" in failed[0]["message"]
    assert not any(i["code"] == "ASSET_MISSING_ON_PLATFORM" for i in result["issues"])
    assert db.query(JobRunState).filter_by(job_key=f"drift:{tenant.id}").count() == 0

    broken_caps = _BrokenCapsAdapter(platform="dingtalk")
    svc_caps = DriftService(db, adapter_factory=lambda p: broken_caps)
    result_caps = await svc_caps.inspect_drift(tenant.id, persist=False)
    assert any(i["code"] == "ADAPTER_INSPECTION_FAILED" and "capability" in i["message"]
               for i in result_caps["issues"])

    def boom(platform):
        raise RuntimeError("no adapter configured")

    svc_down = DriftService(db, adapter_factory=boom)
    result_down = await svc_down.inspect_drift(tenant.id, persist=False)
    unavailable = [i for i in result_down["issues"] if i["code"] == "ADAPTER_UNAVAILABLE"]
    assert unavailable and unavailable[0]["repair"]["action"] == "check_platform_credentials"

    persisted = await svc.inspect_drift(tenant.id, persist=True)
    assert persisted["ok"] is False
    row = db.query(JobRunState).filter_by(job_key=f"drift:{tenant.id}").one()
    assert row.status == "failed" and row.alert_flag is True
    audit = db.query(RuntimeAuditLog).filter_by(
        tenant_id=tenant.id, action="pack.drift.detected").one()
    assert audit.result == "failed" and "ADAPTER_INSPECTION_FAILED" in audit.reason
