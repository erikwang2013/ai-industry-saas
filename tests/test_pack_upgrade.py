"""Same-pack upgrade tests: preview diff, execute/compensation/idempotency, rollback."""
from __future__ import annotations

import json
import shutil
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401
from app.adapters.base import AdapterContext, TableRef
from app.adapters.memory import MemoryAdapter
from app.db import Base, utcnow
from app.errors import AppError, ErrorCode
from app.models import (
    PackInstalledAsset, PackInstalledDefinition, PackOperationRecord, PackRegistry,
    PackSnapshot, RuntimeAuditLog, Tenant, TenantPackBinding, TenantPackOverride,
)
from app.v1.pack.installer import PackEngine
from app.v1.pack.registry import PackRegistryService
from app.v1.pack.upgrade import UpgradeService
from test_manifest import edit_yaml, write_pack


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


def publish(db, pack_dir: Path) -> PackRegistry:
    return PackRegistryService(db).publish(pack_dir)


def ctx_for(tenant: Tenant) -> AdapterContext:
    return AdapterContext(tenant_id=tenant.id, platform=tenant.platform)


def asset_for(db, tenant_id: int, asset_type: str, asset_key: str) -> PackInstalledAsset:
    return db.query(PackInstalledAsset).filter_by(
        tenant_id=tenant_id, asset_type=asset_type, asset_key=asset_key).one()


def table_ref_for(db, tenant_id: int, ekey: str) -> TableRef:
    ref = asset_for(db, tenant_id, "table", ekey).platform_ref
    return TableRef(table_id=ref["table_id"], name=ref["name"], key=ekey)


def make_service(db, adapter, tmp_path: Path) -> UpgradeService:
    return UpgradeService(db, adapter_factory=lambda platform: adapter, snapshot_dir=tmp_path / "snapshots")


async def install_v100(db, adapter, tmp_path: Path, code: str = "t1") -> Tenant:
    v1 = write_pack(tmp_path / "v100", version="1.0.0")
    publish(db, v1)
    tenant = seed_tenant(db, "dingtalk", code)
    engine = PackEngine(db, adapter_factory=lambda platform: adapter)
    preview = await engine.preview(tenant.id, "TEST", "1.0.0", {"coding_prefix": "T1"}, actor="tester")
    assert preview["compatible"] is True, preview["blockers"]
    result = await engine.install(
        tenant.id, "TEST", "1.0.0", {"coding_prefix": "T1"}, preview["confirm_token"],
        f"idem-install-{code}", "tester")
    activated = await engine.activate(tenant.id, result["operation_id"], "tester")
    assert activated["status"] == "succeeded"
    db.expire_all()
    return tenant


def write_v110(src: Path, dst: Path) -> Path:
    shutil.copytree(src, dst)
    edit_yaml(dst / "manifest.yaml", lambda d: d.update({
        "version": "1.1.0",
        "counts": {"tables": 3, "roles": 3, "forms": 4, "automations": 1, "agents": 1, "dashboards": 1},
    }))

    def _entities(doc):
        for ent in doc["entities"]:
            if ent["key"] == "test_project":
                ent["fields"].append({
                    "key": "priority", "label": "优先级", "type": "enum", "options": ["low", "high"],
                })
            if ent["key"] == "test_item":
                for field in ent["fields"]:
                    if field["key"] == "kind":
                        field["options"] = ["a", "b", "c"]
        doc["entities"].append({
            "key": "test_note", "name": "测试备注", "label": "测试备注",
            "fields": [
                {"key": "note_no", "label": "备注编号", "type": "string", "required": True, "unique": True},
                {"key": "content", "label": "内容", "type": "text"},
                {"key": "project_no", "label": "项目", "type": "reference", "ref": "test_project.test_no"},
            ],
        })
        return doc
    edit_yaml(dst / "entities.yaml", _entities)

    def _roles(doc):
        doc["roles"].append({
            "key": "R3", "name": "审核员", "archetype": "reviewer", "entry": False,
            "permissions": ["view"], "data_scope": {"type": "own"},
        })
        return doc
    edit_yaml(dst / "roles.yaml", _roles)

    def _forms(doc):
        doc["forms"].append({
            "key": "F3", "name": "优先级", "entity": "test_project", "roles": ["R1"],
            "fields": ["test_no", "priority"],
        })
        doc["forms"].append({
            "key": "F4", "name": "备注", "entity": "test_note", "roles": ["R3"],
            "fields": ["note_no", "content", "project_no"],
        })
        return doc
    edit_yaml(dst / "forms.yaml", _forms)

    def _dicts(doc):
        doc["dictionaries"][0]["items"].append({"code": "c", "label": "丙"})
        return doc
    edit_yaml(dst / "dictionaries.yaml", _dicts)
    return dst


def write_destructive(src: Path, dst: Path) -> Path:
    shutil.copytree(src, dst)
    edit_yaml(dst / "manifest.yaml", lambda d: d.update({"version": "1.2.0"}))

    def _entities(doc):
        ent = doc["entities"][0]
        ent["fields"] = [f for f in ent["fields"] if f["key"] != "title"]
        for field in ent["fields"]:
            if field["key"] == "owner":
                field["type"] = "string"
        return doc
    edit_yaml(dst / "entities.yaml", _entities)
    return dst


def write_states_changed(src: Path, dst: Path) -> Path:
    shutil.copytree(src, dst)
    edit_yaml(dst / "manifest.yaml", lambda d: d.update({"version": "1.3.0"}))

    def _states(doc):
        doc["states"].append({"key": "paused", "label": "暂停"})
        return doc
    edit_yaml(dst / "states.yaml", _states)
    return dst


# ---------------------------------------------------------------- preview

async def test_preview_additive_diff_and_no_side_effects(db, tmp_path):
    adapter = MemoryAdapter(platform="dingtalk")
    tenant = await install_v100(db, adapter, tmp_path)
    publish(db, write_v110(tmp_path / "v100", tmp_path / "pack_v110"))
    ctx = ctx_for(tenant)
    # overrides: compatible (already included / still applicable) + needs_review, plus an inert draft row
    db.add(TenantPackOverride(tenant_id=tenant.id, pack_id="TEST", override_type="enum",
                              target_ref="test_item.kind", override_json={"add_options": ["c"]}, status="effective"))
    db.add(TenantPackOverride(tenant_id=tenant.id, pack_id="TEST", override_type="field",
                              target_ref="test_project.priority",
                              override_json={"type": "enum", "label": "优先级"}, status="effective"))
    db.add(TenantPackOverride(tenant_id=tenant.id, pack_id="TEST", override_type="dashboard",
                              target_ref="D1", override_json={"widgets": []}, status="effective"))
    db.add(TenantPackOverride(tenant_id=tenant.id, pack_id="TEST", override_type="field",
                              target_ref="test_project.legacy_flag",
                              override_json={"label": "旧字段"}, status="effective"))
    db.add(TenantPackOverride(tenant_id=tenant.id, pack_id="TEST", override_type="form",
                              target_ref="F9.sections", override_json={"sections": ["basic"]}, status="effective"))
    db.add(TenantPackOverride(tenant_id=tenant.id, pack_id="TEST", override_type="field",
                              target_ref="test_project.title", override_json={"label": "草稿"}, status="draft"))
    db.commit()

    svc = make_service(db, adapter, tmp_path)
    before_assets = db.query(PackInstalledAsset).filter_by(tenant_id=tenant.id).count()
    before_defs = db.query(PackInstalledDefinition).filter_by(tenant_id=tenant.id).count()
    before_platform = await adapter.inspect_assets(ctx)

    report = await svc.preview(tenant.id, "1.1.0", "tester")
    assert report["operation_id"] == report["id"] and isinstance(report["id"], int)
    assert report["tenant_id"] == tenant.id
    assert report["op_type"] == "upgrade" and report["status"] == "previewed"
    assert report["from_pack_id"] == "TEST" and report["from_version"] == "1.0.0"
    assert report["to_pack_id"] == "TEST" and report["to_version"] == "1.1.0"
    assert report["compatible"] is True and report["blockers"] == []
    assert report["confirm_token"] and report["expires_at"]
    assert report["requested_by"] == "tester" and report["created_at"]
    assert report["defaults"]["coding_prefix"] == "T1"
    assert report["defaults"]["timezone"] == "Asia/Shanghai"
    assert report["rollback_plan"]
    assert report["migration_steps"]
    assert report["impact"]["fields_added"] == 4
    assert report["impact"]["forms_added"] == 2
    assert report["impact"]["overrides_total"] == 5
    assert report["impact"]["overrides_needs_review"] == 2

    diff = report["diff"]
    assert diff["tables_added"] == ["test_note"]
    assert sorted(diff["fields_added"]) == [
        "test_note.content", "test_note.note_no", "test_note.project_no", "test_project.priority",
    ]
    changed = {f"{c['entity']}.{c['field']}": c for c in diff["fields_changed"]}
    assert list(changed) == ["test_item.kind"]
    assert changed["test_item.kind"]["changes"] == ["options"]
    assert changed["test_item.kind"]["from"]["options"] == ["a", "b"]
    assert changed["test_item.kind"]["to"]["options"] == ["a", "b", "c"]
    assert diff["roles_added"] == ["R3"]
    assert diff["forms_added"] == ["F3", "F4"] and diff["views_added"] == ["F3", "F4"]
    assert diff["dictionaries_added"] == [{"dictionary": "DICT1", "code": "c", "label": "丙", "sort": 3}]
    assert diff["removed"]["tables"] == [] and diff["removed"]["fields"] == []
    assert diff["removed"]["forms"] == [] and diff["removed"]["roles"] == []
    assert "entities" in diff["definitions_changed"] and "dictionaries" in diff["definitions_changed"]

    overrides = {o["target_ref"]: o for o in report["overrides"]}
    assert len(overrides) == 5
    assert overrides["test_item.kind"]["status"] == "compatible"
    assert overrides["test_item.kind"]["compatible"] is True
    assert "already included" in overrides["test_item.kind"]["reason"]
    assert overrides["test_project.priority"]["status"] == "compatible"
    assert overrides["D1"]["status"] == "compatible"
    assert overrides["test_project.legacy_flag"]["status"] == "needs_review"
    assert overrides["test_project.legacy_flag"]["compatible"] is False
    assert overrides["F9.sections"]["status"] == "needs_review"

    # preview persisted the operation, changed nothing else
    op = db.get(PackOperationRecord, report["operation_id"])
    assert op.op_type == "upgrade" and op.status == "previewed"
    assert op.from_pack_id == "TEST" and op.from_version == "1.0.0"
    assert op.to_pack_id == "TEST" and op.to_version == "1.1.0"
    assert op.requested_by == "tester"
    assert op.idempotency_key.startswith(f"upgrade-preview:{tenant.id}:TEST:1.1.0:")
    assert op.preview_report["_confirm_expires_at"] == report["expires_at"]
    assert op.preview_report["_confirm_tenant_id"] == tenant.id
    assert op.preview_report["_confirm_pack_id"] == "TEST"
    assert op.preview_report["_confirm_to_version"] == "1.1.0"
    assert db.query(PackInstalledAsset).filter_by(tenant_id=tenant.id).count() == before_assets
    assert db.query(PackInstalledDefinition).filter_by(tenant_id=tenant.id).count() == before_defs
    assert db.query(PackSnapshot).filter_by(tenant_id=tenant.id).count() == 0
    db.expire_all()
    binding = db.query(TenantPackBinding).filter_by(tenant_id=tenant.id).one()
    assert binding.pack_version == "1.0.0" and binding.binding_status == "active"
    assert db.get(Tenant, tenant.id).status == "active"
    assert await adapter.inspect_assets(ctx) == before_platform

    # validation errors
    with pytest.raises(AppError) as ei_same:
        await svc.preview(tenant.id, "1.0.0", "tester")
    assert ei_same.value.code == ErrorCode.VALIDATION_ERROR and ei_same.value.status_code == 422
    with pytest.raises(AppError) as ei_missing:
        await svc.preview(tenant.id, "9.9.9", "tester")
    assert ei_missing.value.code == ErrorCode.PACK_NOT_FOUND and ei_missing.value.status_code == 404
    orphan_tenant = seed_tenant(db, "dingtalk", "nobind")
    with pytest.raises(AppError) as ei_conflict:
        await svc.preview(orphan_tenant.id, "1.1.0", "tester")
    assert ei_conflict.value.code == ErrorCode.CONFLICT and ei_conflict.value.status_code == 409


# ---------------------------------------------------------------- execute

async def test_execute_additive_upgrade_success_and_idempotent_replay(db, tmp_path):
    adapter = MemoryAdapter(platform="dingtalk")
    tenant = await install_v100(db, adapter, tmp_path)
    ctx = ctx_for(tenant)
    await adapter.create_record(ctx, table_ref_for(db, tenant.id, "test_project"),
                                {"test_no": "TP-001", "title": "种子记录", "status": "draft", "owner": "u001"})
    publish(db, write_v110(tmp_path / "v100", tmp_path / "pack_v110"))
    db.add(TenantPackOverride(tenant_id=tenant.id, pack_id="TEST", override_type="enum",
                              target_ref="test_item.kind", override_json={"add_options": ["c"]},
                              status="effective"))
    db.commit()
    new_checksum = db.query(PackRegistry).filter_by(pack_id="TEST", version="1.1.0").one().manifest_checksum
    svc = make_service(db, adapter, tmp_path)

    preview = await svc.preview(tenant.id, "1.1.0", "tester")
    assert preview["compatible"] is True
    result = await svc.execute(tenant.id, preview["operation_id"], preview["confirm_token"],
                               "idem-upgrade-1", "tester")

    assert result["operation_id"] == preview["operation_id"]
    assert result["id"] == preview["operation_id"]
    assert result["status"] == "succeeded"
    assert result["from_version"] == "1.0.0" and result["to_version"] == "1.1.0"
    assert result["executed_by"] == "tester" and result["finished_at"] and result["started_at"]
    assert result["error_message"] is None
    assert result["rollback_point"]
    assert result["binding"]["pack_version"] == "1.1.0"
    assert result["binding"]["binding_status"] == "active"
    assert result["binding"]["tenant_id"] == tenant.id
    assert result["binding"]["config_snapshot"]["pack_checksum"] == new_checksum
    assert result["binding"]["config_snapshot"]["params"]["coding_prefix"] == "T1"
    assert result["binding"]["config_snapshot"]["upgraded_from_version"] == "1.0.0"
    steps = [entry["step"] for entry in result["migration_log"]]
    for step in ("freeze", "snapshot", "tables", "dictionaries", "roles", "forms_views",
                 "automations", "dashboards", "agents", "permissions", "definitions",
                 "remove_obsolete", "finalize"):
        assert step in steps, (step, steps)
    assert all(entry.get("status") in ("done", "partial") for entry in result["migration_log"])

    # tenant / binding rows updated
    db.expire_all()
    tenant_row = db.get(Tenant, tenant.id)
    assert tenant_row.status == "active"
    assert tenant_row.current_pack_id == "TEST" and tenant_row.current_pack_version == "1.1.0"
    binding = db.query(TenantPackBinding).filter_by(tenant_id=tenant.id).one()
    assert binding.pack_version == "1.1.0" and binding.binding_status == "active"

    # snapshot row + file
    snap = db.query(PackSnapshot).filter_by(tenant_id=tenant.id, snapshot_type="upgrade_snapshot").one()
    assert result["rollback_point"] == str(snap.id)
    snap_path = Path(snap.storage_path)
    assert snap_path.is_file() and snap_path.parent == tmp_path / "snapshots"
    snap_data = json.loads(snap_path.read_text(encoding="utf-8"))
    assert snap_data["binding"]["pack_version"] == "1.0.0"
    assert snap_data["tenant"]["current_pack_version"] == "1.0.0"
    assert snap_data["assets"] and snap_data["definitions"]
    assert snap.checksum

    # platform resources: additive, records preserved
    info = await adapter.inspect_assets(ctx, include_records=True)
    project_table = next(t for t in info["tables"].values() if t["key"] == "test_project")
    assert "priority" in project_table["fields"]
    assert project_table["fields"]["priority"]["type"] == "enum"
    assert len(project_table["records"]) == 1
    assert project_table["records"][0].fields["test_no"] == "TP-001"
    note_table = next(t for t in info["tables"].values() if t["key"] == "test_note")
    assert note_table["name"] == "test_test_note"
    assert {"note_no", "content", "project_no"} <= set(note_table["fields"])
    assert {"F1", "F2", "F3", "F4"} <= {f["key"] for f in info["forms"].values()}
    assert {"F1", "F2", "F3", "F4"} <= {v["key"] for v in info["views"].values()}
    f3 = next(f for f in info["forms"].values() if f["key"] == "F3")
    assert f3["config"]["hosted"] is False and f3["table_key"] == "test_project"
    f4 = next(f for f in info["forms"].values() if f["key"] == "F4")
    assert f4["table_key"] == "test_note"
    dict_table = next(t for t in info["tables"].values() if t["key"] == "base_dictionary_item")
    assert len(dict_table["records"]) == 3
    assert {"a", "b", "c"} <= {r.fields["item_code"] for r in dict_table["records"]}
    assert len(info["permissions"]) == 3  # test_note got its own permission record
    assert info["automations"] and info["dashboards"]

    # definitions: all moved to 1.1.0, new ones cached
    defs = {(d.def_type, d.code): d for d in db.query(PackInstalledDefinition).filter_by(tenant_id=tenant.id).all()}
    assert len(defs) == 12
    assert all(d.pack_version == "1.1.0" for d in defs.values())
    assert defs[("role", "R3")].body_json["name"] == "审核员"
    assert defs[("form", "F3")].body_json["hosted"] is False
    assert defs[("form", "F1")].body_json["hosted"] is True
    assert defs[("state", "test_project")].body_json["initial_state"] == "draft"
    assert defs[("automation", "A1")].body_json["trigger_owner"] == "platform"
    assert defs[("dashboard", "D1")].body_json["mode"] == "native"
    assert ("form", "F4") in defs and ("poka_yoke", "PK1") in defs

    # assets: every row moved to 1.1.0 and new ones exist
    assets = db.query(PackInstalledAsset).filter_by(tenant_id=tenant.id).all()
    assert len(assets) == 46
    assert all(a.pack_version == "1.1.0" for a in assets)
    keys = {(a.asset_type, a.asset_key) for a in assets}
    for expected in (("table", "test_note"), ("field", "test_project.priority"),
                     ("field", "test_note.note_no"), ("role", "R3"), ("form", "F3"), ("view", "F3"),
                     ("form", "F4"), ("view", "F4"), ("permission", "test_note")):
        assert expected in keys, expected
    dict_asset = asset_for(db, tenant.id, "dictionary", "DICT1")
    assert len(dict_asset.platform_ref["record_ids"]) == 3 and dict_asset.meta["items"] == 3
    perm_asset = asset_for(db, tenant.id, "permission", "test_note")
    assert perm_asset.meta["roles"] == 3

    # audit + health
    audit = db.query(RuntimeAuditLog).filter_by(tenant_id=tenant.id, action="pack.upgrade").one()
    assert audit.result == "ok" and audit.pack_version == "1.1.0"
    health = await PackEngine(db, adapter_factory=lambda p: adapter).operation_health(preview["operation_id"])
    assert health["ok"] is True, health["issues"]

    # idempotent replay returns the same op without touching anything
    replay = await svc.execute(tenant.id, preview["operation_id"], preview["confirm_token"],
                               "idem-upgrade-1", "tester")
    assert replay["operation_id"] == result["operation_id"]
    assert replay["status"] == "succeeded" and replay["rollback_point"] == result["rollback_point"]
    assert db.query(PackInstalledAsset).filter_by(tenant_id=tenant.id).count() == 46
    assert db.query(PackSnapshot).filter_by(tenant_id=tenant.id).count() == 1


# ---------------------------------------------------------------- destructive

async def test_destructive_upgrade_blocked(db, tmp_path):
    adapter = MemoryAdapter(platform="dingtalk")
    tenant = await install_v100(db, adapter, tmp_path)
    publish(db, write_destructive(tmp_path / "v100", tmp_path / "pack_v120"))
    svc = make_service(db, adapter, tmp_path)

    preview = await svc.preview(tenant.id, "1.2.0", "tester")
    assert preview["compatible"] is False
    assert preview["blockers"]
    assert {b["code"] for b in preview["blockers"]} == {"PACK_UPGRADE_DESTRUCTIVE"}
    paths = {b["path"] for b in preview["blockers"]}
    assert "fields.test_project.title" in paths
    assert "fields.test_project.owner" in paths
    owner_blocker = next(b for b in preview["blockers"] if b["path"] == "fields.test_project.owner")
    assert "type change" in owner_blocker["message"]
    assert all(b["message"] for b in preview["blockers"])

    with pytest.raises(AppError) as ei:
        await svc.execute(tenant.id, preview["operation_id"], preview["confirm_token"], "idem-destr", "tester")
    assert ei.value.code == ErrorCode.VALIDATION_ERROR and ei.value.status_code == 422
    assert ei.value.details["blockers"] == preview["blockers"]
    db.expire_all()
    assert db.query(TenantPackBinding).filter_by(tenant_id=tenant.id).one().pack_version == "1.0.0"
    assert db.get(Tenant, tenant.id).current_pack_version == "1.0.0"
    assert db.query(PackSnapshot).filter_by(tenant_id=tenant.id).count() == 0
    op = db.get(PackOperationRecord, preview["operation_id"])
    assert op.status == "previewed"

    # state machine changes are destructive too
    publish(db, write_states_changed(tmp_path / "v100", tmp_path / "pack_v130"))
    states_preview = await svc.preview(tenant.id, "1.3.0", "tester")
    assert states_preview["compatible"] is False
    assert {"code": "PACK_UPGRADE_DESTRUCTIVE", "path": "states",
            "message": states_preview["blockers"][0]["message"]} in states_preview["blockers"]
    assert states_preview["diff"]["states_added"] == ["paused"]


# ---------------------------------------------------------------- token / stale checks

async def test_execute_token_and_stale_checks(db, tmp_path):
    adapter = MemoryAdapter(platform="dingtalk")
    tenant = await install_v100(db, adapter, tmp_path)
    publish(db, write_v110(tmp_path / "v100", tmp_path / "pack_v110"))
    svc = make_service(db, adapter, tmp_path)

    preview = await svc.preview(tenant.id, "1.1.0", "tester")
    with pytest.raises(AppError) as ei_key:
        await svc.execute(tenant.id, preview["operation_id"], preview["confirm_token"], "", "tester")
    assert ei_key.value.code == ErrorCode.VALIDATION_ERROR and ei_key.value.status_code == 422
    with pytest.raises(AppError) as ei_op:
        await svc.execute(tenant.id, 999999, "tok", "idem-x", "tester")
    assert ei_op.value.code == ErrorCode.NOT_FOUND and ei_op.value.status_code == 404
    other = seed_tenant(db, "dingtalk", "other-tenant")
    with pytest.raises(AppError) as ei_forbid:
        await svc.execute(other.id, preview["operation_id"], preview["confirm_token"], "idem-x", "tester")
    assert ei_forbid.value.code == ErrorCode.FORBIDDEN and ei_forbid.value.status_code == 403
    with pytest.raises(AppError) as ei_tok:
        await svc.execute(tenant.id, preview["operation_id"], "bad-token", "idem-x", "tester")
    assert ei_tok.value.code == ErrorCode.PACK_CONFIRM_TOKEN_INVALID and ei_tok.value.status_code == 409

    # expired token
    op = db.get(PackOperationRecord, preview["operation_id"])
    stored = dict(op.preview_report)
    stored["_confirm_expires_at"] = (utcnow() - timedelta(minutes=1)).isoformat()
    op.preview_report = stored
    db.commit()
    with pytest.raises(AppError) as ei_exp:
        await svc.execute(tenant.id, preview["operation_id"], preview["confirm_token"], "idem-x", "tester")
    assert ei_exp.value.code == ErrorCode.PACK_CONFIRM_TOKEN_EXPIRED and ei_exp.value.status_code == 409

    # stale binding (version moved underneath the preview)
    fresh = await svc.preview(tenant.id, "1.1.0", "tester")
    binding = db.query(TenantPackBinding).filter_by(tenant_id=tenant.id).one()
    binding.pack_version = "1.0.1"
    db.commit()
    with pytest.raises(AppError) as ei_stale:
        await svc.execute(tenant.id, fresh["operation_id"], fresh["confirm_token"], "idem-y", "tester")
    assert ei_stale.value.code == ErrorCode.PACK_PREVIEW_STALE and ei_stale.value.status_code == 409
    db.refresh(binding)
    assert binding.binding_status == "active" and db.get(Tenant, tenant.id).status == "active"
    binding.pack_version = "1.0.0"
    db.commit()
    # binding_status inactive is stale too
    binding.binding_status = "archived"
    db.commit()
    with pytest.raises(AppError) as ei_stale2:
        await svc.execute(tenant.id, fresh["operation_id"], fresh["confirm_token"], "idem-y", "tester")
    assert ei_stale2.value.code == ErrorCode.PACK_PREVIEW_STALE
    binding.binding_status = "active"
    db.commit()

    # token still works after the rejected attempts
    result = await svc.execute(tenant.id, fresh["operation_id"], fresh["confirm_token"], "idem-y", "tester")
    assert result["status"] == "succeeded"
    db.expire_all()
    assert db.get(PackOperationRecord, fresh["operation_id"]).status == "succeeded"

    # reusing the same token with a new idempotency key is rejected
    with pytest.raises(AppError) as ei_reuse:
        await svc.execute(tenant.id, fresh["operation_id"], fresh["confirm_token"], "idem-z", "tester")
    assert ei_reuse.value.code == ErrorCode.PACK_CONFIRM_TOKEN_INVALID and ei_reuse.value.status_code == 409
    # replay with the original key still returns the finished op
    replay = await svc.execute(tenant.id, fresh["operation_id"], fresh["confirm_token"], "idem-y", "tester")
    assert replay["status"] == "succeeded" and replay["operation_id"] == result["operation_id"]

    # an install operation cannot be executed through the upgrade service
    install_op = db.query(PackOperationRecord).filter_by(tenant_id=tenant.id, op_type="install").first()
    with pytest.raises(AppError) as ei_type:
        await svc.execute(tenant.id, install_op.id, "whatever", "idem-q", "tester")
    assert ei_type.value.code == ErrorCode.VALIDATION_ERROR


# ---------------------------------------------------------------- failure + compensation

async def test_execute_failure_compensates_and_restores(db, tmp_path):
    # install calls create_form twice (F1, F2); the 3rd call (upgrade's F3) fails
    adapter = MemoryAdapter(platform="dingtalk", fail_once=["create_form:3"])
    tenant = await install_v100(db, adapter, tmp_path)
    ctx = ctx_for(tenant)
    await adapter.create_record(ctx, table_ref_for(db, tenant.id, "test_project"),
                                {"test_no": "TP-001", "title": "种子记录"})
    db.expire_all()
    old_config = dict(db.query(TenantPackBinding).filter_by(tenant_id=tenant.id).one().config_snapshot)
    publish(db, write_v110(tmp_path / "v100", tmp_path / "pack_v110"))
    svc = make_service(db, adapter, tmp_path)

    preview = await svc.preview(tenant.id, "1.1.0", "tester")
    with pytest.raises(AppError) as ei:
        await svc.execute(tenant.id, preview["operation_id"], preview["confirm_token"], "idem-fail", "tester")
    err = ei.value
    assert err.code == ErrorCode.PLATFORM_OPERATION_FAILED
    assert err.status_code == 502
    assert err.details["operation_id"] == preview["operation_id"]
    assert err.details["cause"] == "PlatformError"
    assert "create_form" in err.message

    db.expire_all()
    op = db.get(PackOperationRecord, preview["operation_id"])
    assert op.status == "failed" and op.finished_at is not None
    assert "PlatformError" in op.error_message and "create_form" in op.error_message
    log = op.migration_log
    failed_entry = next(e for e in log if e.get("step") == "upgrade" and e.get("status") == "failed")
    assert failed_entry["error_type"] == "PlatformError"
    comp = next(e for e in log if e.get("step") == "compensate")
    assert comp["status"] == "done" and comp["orphans"] == [] and comp["deleted"] > 0

    # binding + tenant restored
    binding = db.query(TenantPackBinding).filter_by(tenant_id=tenant.id).one()
    assert binding.pack_version == "1.0.0" and binding.binding_status == "active"
    assert binding.config_snapshot["pack_checksum"] == old_config["pack_checksum"]
    assert binding.config_snapshot["params"]["coding_prefix"] == "T1"
    tenant_row = db.get(Tenant, tenant.id)
    assert tenant_row.status == "active"
    assert tenant_row.current_pack_id == "TEST" and tenant_row.current_pack_version == "1.0.0"

    # DB assets/definitions restored from snapshot under old version
    assets = db.query(PackInstalledAsset).filter_by(tenant_id=tenant.id).all()
    assert len(assets) == 35 and all(a.pack_version == "1.0.0" for a in assets)
    keys = {(a.asset_type, a.asset_key) for a in assets}
    assert ("field", "test_project.priority") not in keys and ("table", "test_note") not in keys
    assert ("form", "F3") not in keys and ("role", "R3") not in keys
    defs = db.query(PackInstalledDefinition).filter_by(tenant_id=tenant.id).all()
    assert len(defs) == 9 and all(d.pack_version == "1.0.0" for d in defs)

    # platform compensated: new field/table/view gone, old data intact
    info = await adapter.inspect_assets(ctx, include_records=True)
    project_table = next(t for t in info["tables"].values() if t["key"] == "test_project")
    assert "priority" not in project_table["fields"]
    assert len(project_table["records"]) == 1
    assert not any(t["key"] == "test_note" for t in info["tables"].values())
    assert {f["key"] for f in info["forms"].values()} == {"F1", "F2"}
    assert {v["key"] for v in info["views"].values()} == {"F1", "F2"}
    dict_table = next(t for t in info["tables"].values() if t["key"] == "base_dictionary_item")
    assert len(dict_table["records"]) == 2  # added DICT1:c record cleaned up
    assert len(info["permissions"]) == 2

    # snapshot still exists; op failed audit recorded
    assert db.query(PackSnapshot).filter_by(tenant_id=tenant.id).count() == 1
    audits = db.query(RuntimeAuditLog).filter_by(tenant_id=tenant.id, action="pack.upgrade").all()
    assert audits and audits[-1].result == "failed" and "create_form" in (audits[-1].reason or "")

    # replaying the failed execution with the same idempotency key returns the failed op
    replay = await svc.execute(tenant.id, preview["operation_id"], preview["confirm_token"], "idem-fail", "tester")
    assert replay["status"] == "failed"
    assert replay["operation_id"] == preview["operation_id"]
    # and the original health is intact
    engine = PackEngine(db, adapter_factory=lambda p: adapter)
    assert (await engine.health(tenant.id))["ok"] is True


# ---------------------------------------------------------------- rollback

async def test_rollback_after_success_restores_previous_version(db, tmp_path):
    adapter = MemoryAdapter(platform="dingtalk")
    tenant = await install_v100(db, adapter, tmp_path)
    ctx = ctx_for(tenant)
    await adapter.create_record(ctx, table_ref_for(db, tenant.id, "test_project"),
                                {"test_no": "TP-001", "title": "种子记录"})
    db.expire_all()
    old_config = dict(db.query(TenantPackBinding).filter_by(tenant_id=tenant.id).one().config_snapshot)
    publish(db, write_v110(tmp_path / "v100", tmp_path / "pack_v110"))
    svc = make_service(db, adapter, tmp_path)

    preview = await svc.preview(tenant.id, "1.1.0", "tester")
    result = await svc.execute(tenant.id, preview["operation_id"], preview["confirm_token"],
                               "idem-rb", "tester")
    op_id = result["operation_id"]
    assert result["status"] == "succeeded"

    rolled = await svc.rollback(tenant.id, op_id, "rollback-actor")
    assert rolled["operation_id"] == op_id
    assert rolled["status"] == "rolled_back"
    assert rolled["finished_at"] is not None
    assert rolled["binding"]["pack_version"] == "1.0.0"
    assert rolled["binding"]["binding_status"] == "active"
    assert rolled["binding"]["config_snapshot"]["pack_checksum"] == old_config["pack_checksum"]
    assert rolled["binding"]["config_snapshot"]["params"]["coding_prefix"] == "T1"
    assert rolled["deleted"] > 0 and rolled["orphans"] == []

    db.expire_all()
    op = db.get(PackOperationRecord, op_id)
    assert op.status == "rolled_back" and op.finished_at is not None
    assert op.migration_log[-1]["step"] == "rollback" and op.migration_log[-1]["status"] == "done"
    tenant_row = db.get(Tenant, tenant.id)
    assert tenant_row.status == "active"
    assert tenant_row.current_pack_id == "TEST" and tenant_row.current_pack_version == "1.0.0"
    binding = db.query(TenantPackBinding).filter_by(tenant_id=tenant.id).one()
    assert binding.pack_version == "1.0.0" and binding.binding_status == "active"

    # DB assets/definitions are the snapshot rows under the old version
    assets = db.query(PackInstalledAsset).filter_by(tenant_id=tenant.id).all()
    assert len(assets) == 35 and all(a.pack_version == "1.0.0" for a in assets)
    keys = {(a.asset_type, a.asset_key) for a in assets}
    assert ("field", "test_project.priority") not in keys
    assert ("table", "test_note") not in keys
    assert ("form", "F3") not in keys and ("view", "F3") not in keys and ("role", "R3") not in keys
    assert ("form", "F1") in keys and ("field", "test_project.title") in keys
    defs = db.query(PackInstalledDefinition).filter_by(tenant_id=tenant.id).all()
    assert len(defs) == 9 and all(d.pack_version == "1.0.0" for d in defs)
    assert {d.code for d in defs if d.def_type == "form"} == {"F1", "F2"}
    assert not any(d.code == "R3" for d in defs)

    # platform resources restored
    info = await adapter.inspect_assets(ctx, include_records=True)
    project_table = next(t for t in info["tables"].values() if t["key"] == "test_project")
    assert "priority" not in project_table["fields"]
    assert len(project_table["records"]) == 1
    assert not any(t["key"] == "test_note" for t in info["tables"].values())
    assert {f["key"] for f in info["forms"].values()} == {"F1", "F2"}
    assert {v["key"] for v in info["views"].values()} == {"F1", "F2"}
    assert len(info["permissions"]) == 2
    dict_table = next(t for t in info["tables"].values() if t["key"] == "base_dictionary_item")
    assert {r.fields["item_code"] for r in dict_table["records"]} == {"a", "b"}

    # audit + engine health consistent with old version
    audits = db.query(RuntimeAuditLog).filter_by(tenant_id=tenant.id, action="pack.upgrade.rollback").all()
    assert len(audits) == 1 and audits[0].result == "ok"
    engine = PackEngine(db, adapter_factory=lambda p: adapter)
    health = await engine.health(tenant.id)
    assert health["ok"] is True, health["issues"]

    # second rollback / unknown op / wrong tenant rejected
    with pytest.raises(AppError) as ei_again:
        await svc.rollback(tenant.id, op_id, "tester")
    assert ei_again.value.code == ErrorCode.VALIDATION_ERROR and ei_again.value.status_code == 409
    with pytest.raises(AppError) as ei_missing:
        await svc.rollback(tenant.id, 999999, "tester")
    assert ei_missing.value.code == ErrorCode.NOT_FOUND
    other = seed_tenant(db, "dingtalk", "other-rb")
    with pytest.raises(AppError) as ei_tenant:
        await svc.rollback(other.id, op_id, "tester")
    assert ei_tenant.value.code == ErrorCode.FORBIDDEN
    install_op = db.query(PackOperationRecord).filter_by(tenant_id=tenant.id, op_type="install").first()
    with pytest.raises(AppError) as ei_install:
        await svc.rollback(tenant.id, install_op.id, "tester")
    assert ei_install.value.code == ErrorCode.VALIDATION_ERROR and ei_install.value.status_code == 409


def test_classify_override_supports_b_20_override_types():
    from app.v1.pack.upgrade import classify_override
    from test_manifest import default_docs

    defs = default_docs()

    def row(otype, ref, payload):
        return TenantPackOverride(
            tenant_id=1, pack_id="TEST", override_type=otype, target_ref=ref,
            override_json=payload, status="effective",
        )

    cases = [
        (row("add_field", "test_project",
             {"field": {"key": "priority", "label": "优先级", "type": "string"}}), "compatible"),
        (row("add_field", "test_project",
             {"field": {"key": "title", "label": "x", "type": "integer"}}), "needs_review"),
        (row("add_field", "missing_entity",
             {"field": {"key": "x", "label": "x", "type": "string"}}), "needs_review"),
        (row("add_enum_option", "test_project.status", {"options": ["done"]}), "compatible"),
        (row("add_enum_option", "test_project.title", {"options": ["x"]}), "needs_review"),
        (row("add_enum_option", "test_project.missing", {"options": ["x"]}), "needs_review"),
        (row("rename_label", "test_project.title", {"label": "新标题"}), "compatible"),
        (row("rename_label", "F1", {"label": "新名称"}), "compatible"),
        (row("rename_label", "missing_entity", {"label": "x"}), "needs_review"),
        (row("form_layout", "F1", {"fields": ["test_no", "title"]}), "compatible"),
        (row("form_layout", "F1", {"fields": ["unknown_field"]}), "needs_review"),
        (row("form_layout", "F9", {"fields": []}), "needs_review"),
        (row("form_default", "F1", {"defaults": {"title": "默认"}}), "compatible"),
        (row("form_default", "F1", {"defaults": {"nope": "x"}}), "needs_review"),
        (row("dashboard_filter", "D1", {"filters": []}), "compatible"),
        (row("dashboard_filter", "D9", {"filters": []}), "needs_review"),
    ]
    for override, expected in cases:
        status, reason = classify_override(override, defs)
        assert status == expected, (override.override_type, override.target_ref, status, reason)
