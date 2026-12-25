"""Tenant override layer (B20) tests: validate, submit/approve/apply/rollback, versioning, upgrade."""
from __future__ import annotations

import copy
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401
from app.adapters.base import AdapterContext
from app.adapters.memory import MemoryAdapter
from app.db import Base
from app.errors import AppError, ErrorCode
from app.models import (
    PackInstalledAsset, PackInstalledDefinition, PackRegistry, RuntimeAuditLog,
    Tenant, TenantPackBinding,
)
from app.v1.pack.installer import PackEngine, _sha
from app.v1.pack.override import OverrideService
from app.v1.pack.registry import PackRegistryService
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


def ctx_for(tenant: Tenant) -> AdapterContext:
    return AdapterContext(tenant_id=tenant.id, platform=tenant.platform)


def publish_pack(db, tmp_path: Path, version: str = "1.0.0", docs: dict | None = None) -> PackRegistry:
    return PackRegistryService(db).publish(
        write_pack(tmp_path / f"pack-{version}", version=version, docs_overrides=docs)
    )


async def setup_tenant(db, tmp_path: Path, code: str = "t1"):
    adapter = MemoryAdapter(platform="dingtalk")
    if db.query(PackRegistry).filter_by(pack_id="TEST", version="1.0.0").first() is None:
        publish_pack(db, tmp_path, "1.0.0")
    tenant = seed_tenant(db, "dingtalk", code)
    engine = PackEngine(db, adapter_factory=lambda platform: adapter)
    preview = await engine.preview(tenant.id, "TEST", "1.0.0", {})
    installed = await engine.install(
        tenant.id, "TEST", "1.0.0", {}, preview["confirm_token"], f"idem-{code}", "tester",
    )
    await engine.activate(tenant.id, installed["operation_id"], "tester")
    svc = OverrideService(db, adapter_factory=lambda platform: adapter)
    return tenant, adapter, svc


async def submit_and_approve(svc, tenant, override_type, target_ref, payload,
                             requester: str = "alice", approver: str = "bob"):
    sub = svc.submit(tenant.id, "TEST", override_type, target_ref, payload, requester)
    return await svc.approve(sub["id"], approver)


async def test_add_field_submit_approve_apply_rollback(db, tmp_path):
    tenant, adapter, svc = await setup_tenant(db, tmp_path, "addfield")
    payload = {"field": {"key": "priority", "label": "优先级", "type": "integer"}}

    result = svc.validate_override("TEST", "1.0.0", "add_field", "test_project", payload)
    assert result["allowed"] is True
    assert result["override_json"]["field"]["key"] == "priority"

    sub = svc.submit(tenant.id, "TEST", "add_field", "test_project", payload, "alice")
    assert sub["status"] == "requested"
    assert sub["version"] == 1
    assert sub["requested_by"] == "alice"

    with pytest.raises(AppError) as ei:
        await svc.approve(sub["id"], "alice")
    assert ei.value.code == ErrorCode.SELF_APPROVAL_FORBIDDEN
    assert ei.value.status_code == 422

    eff = await svc.approve(sub["id"], "bob")
    assert eff["status"] == "effective"
    assert eff["approved_by"] == "bob"
    assert eff["effective_at"]

    info = await adapter.inspect_assets(ctx_for(tenant))
    table = next(t for t in info["tables"].values() if t["key"] == "test_project")
    assert "priority" in table["fields"]
    assert table["fields"]["priority"]["type"] == "integer"
    assert table["fields"]["priority"]["label"] == "优先级"

    asset = db.query(PackInstalledAsset).filter_by(
        tenant_id=tenant.id, asset_type="field",
        asset_key=f"override:{sub['id']}:test_project.priority",
    ).one()
    assert asset.meta["override_id"] == sub["id"]
    assert asset.platform_ref["field_id"]
    assert asset.platform_ref["table_key"] == "test_project"

    actions = {r.action for r in db.query(RuntimeAuditLog).filter_by(tenant_id=tenant.id).all()}
    assert {"pack.override.submit", "pack.override.approve", "pack.override.apply"} <= actions

    again = await svc.apply(sub["id"], actor="bob")
    assert again["status"] == "effective"
    assert db.query(PackInstalledAsset).filter_by(
        tenant_id=tenant.id, asset_type="field",
        asset_key=f"override:{sub['id']}:test_project.priority",
    ).count() == 1

    rolled = await svc.rollback(sub["id"], "bob")
    assert rolled["status"] == "rolled_back"
    info2 = await adapter.inspect_assets(ctx_for(tenant))
    table2 = next(t for t in info2["tables"].values() if t["key"] == "test_project")
    assert "priority" not in table2["fields"]
    assert db.query(PackInstalledAsset).filter_by(
        tenant_id=tenant.id, asset_type="field",
        asset_key=f"override:{sub['id']}:test_project.priority",
    ).count() == 0
    assert "pack.override.rollback" in {
        r.action for r in db.query(RuntimeAuditLog).filter_by(tenant_id=tenant.id).all()
    }


async def test_forbidden_overrides(db, tmp_path):
    tenant, adapter, svc = await setup_tenant(db, tmp_path, "forbidden")
    cases = [
        ("delete_field", "test_project", {"field": {"key": "title"}}),
        ("rename_label", "test_project", {"label": "新项目", "delete": ["title"]}),
        ("change_states", "test_project", {"states": []}),
        ("add_field", "test_project", {"field": {"key": "title", "label": "标题", "type": "string"}}),
        ("add_field", "test_project", {"field": {"key": "status", "label": "状态", "type": "enum", "options": ["x"]}}),
        ("add_field", "test_project", {"field": {"key": "id", "label": "ID", "type": "string"}}),
        ("add_field", "test_project", {"field": {"key": "bad", "label": "Bad", "type": "blob"}}),
        ("add_field", "base_user", {"field": {"key": "x", "label": "X", "type": "string"}}),
        ("add_field", "ghost", {"field": {"key": "x", "label": "X", "type": "string"}}),
        ("add_field", "test_project", {"field": {"key": "x", "label": "X", "type": "string", "delete": True}}),
        ("add_enum_option", "test_project.status", {"options": ["archived"]}),
        ("add_enum_option", "test_project.title", {"options": ["x"]}),
        ("add_enum_option", "test_item.kind", {"options": ["a"]}),
        ("form_layout", "ghost_form", {"fields": ["test_no"]}),
        ("form_layout", "F1", {"fields": ["test_no", "status", "ghost"]}),
        ("form_layout", "F1", {"fields": ["title", "status", "owner"]}),
        ("form_layout", "F1", {"fields": ["test_no", "test_no"]}),
        ("form_default", "F1", {"defaults": {"status": "draft"}}),
        ("form_default", "F1", {"defaults": {"ghost": "x"}}),
        ("dashboard_filter", "ghost_dash", {"filters": [{"field": "status"}]}),
        ("dashboard_filter", "D1", {"filters": []}),
        ("rename_label", "ghost_target", {"label": "x"}),
        ("rename_label", "F1", {}),
        ("rename_label", "F1", {"label": "x", "replace": True}),
    ]
    for otype, tref, payload in cases:
        with pytest.raises(AppError) as ei:
            svc.validate_override("TEST", "1.0.0", otype, tref, payload)
        assert ei.value.code == ErrorCode.PACK_OVERRIDE_FORBIDDEN, (otype, tref)
        assert ei.value.status_code == 422
        assert ei.value.details.get("reason"), (otype, tref)

    for tref in ("test_no", "test_project.test_no"):
        with pytest.raises(AppError) as ei:
            svc.validate_override("TEST", "1.0.0", "rename_label", tref, {"label": "编号"})
        assert ei.value.code == ErrorCode.PACK_OVERRIDE_FORBIDDEN
    with pytest.raises(AppError) as ei:
        svc.validate_override("TEST", "1.0.0", "add_field", "test_project", "not-a-dict")
    assert ei.value.code == ErrorCode.PACK_OVERRIDE_FORBIDDEN
    with pytest.raises(AppError) as ei:
        svc.validate_override("NOPE", "1.0.0", "add_field", "test_project",
                              {"field": {"key": "x", "label": "X", "type": "string"}})
    assert ei.value.code == ErrorCode.PACK_NOT_FOUND
    assert ei.value.status_code == 404
    assert adapter is not None and tenant is not None


async def test_reject_path_and_status_guards(db, tmp_path):
    tenant, adapter, svc = await setup_tenant(db, tmp_path, "reject")
    sub = svc.submit(tenant.id, "TEST", "rename_label", "F1", {"label": "新表单"}, "alice")

    with pytest.raises(AppError) as ei:
        await svc.approve(sub["id"], "alice")
    assert ei.value.code == ErrorCode.SELF_APPROVAL_FORBIDDEN
    assert ei.value.status_code == 422

    rejected = await svc.approve(sub["id"], "bob", approve=False, comment="not needed")
    assert rejected["status"] == "rejected"
    assert rejected["approved_by"] == "bob"
    assert rejected["effective_at"] is None

    audit = db.query(RuntimeAuditLog).filter_by(
        action="pack.override.approve", object_id=str(sub["id"]),
    ).one()
    assert audit.result == "rejected"
    assert audit.reason == "not needed"

    with pytest.raises(AppError) as ei2:
        await svc.approve(sub["id"], "bob")
    assert ei2.value.status_code == 409
    with pytest.raises(AppError) as ei3:
        await svc.apply(sub["id"], actor="bob")
    assert ei3.value.status_code == 409
    with pytest.raises(AppError) as ei4:
        await svc.rollback(sub["id"], "bob")
    assert ei4.value.status_code == 409
    assert adapter is not None and tenant is not None


async def test_versioning_per_target(db, tmp_path):
    tenant, adapter, svc = await setup_tenant(db, tmp_path, "versioning")
    sub1 = svc.submit(tenant.id, "TEST", "rename_label", "test_project", {"label": "A"}, "alice")
    sub2 = svc.submit(tenant.id, "TEST", "rename_label", "test_project", {"label": "B"}, "alice")
    assert (sub1["version"], sub2["version"]) == (1, 2)

    other_target = svc.submit(tenant.id, "TEST", "rename_label", "F1", {"label": "F"}, "alice")
    assert other_target["version"] == 1
    other_type = svc.submit(tenant.id, "TEST", "form_default", "F2", {"defaults": {"kind": "a"}}, "alice")
    assert other_type["version"] == 1

    other_tenant, _, other_svc = await setup_tenant(db, tmp_path, "versioning2")
    other_sub = other_svc.submit(other_tenant.id, "TEST", "rename_label", "test_project", {"label": "A"}, "alice")
    assert other_sub["version"] == 1
    assert adapter is not None


async def test_other_override_types_apply_and_audit(db, tmp_path):
    tenant, adapter, svc = await setup_tenant(db, tmp_path, "others")

    enum_eff = await submit_and_approve(
        svc, tenant, "add_enum_option", "test_item.kind", {"options": ["c"]},
    )
    assert enum_eff["status"] == "effective"
    assert enum_eff["override_json"]["_applied"]["options_added"] == ["c"]
    kind_asset = db.query(PackInstalledAsset).filter_by(
        tenant_id=tenant.id, asset_type="field", asset_key="test_item.kind",
    ).one()
    assert kind_asset.meta["options"] == ["a", "b", "c"]
    enum_rolled = await svc.rollback(enum_eff["id"], "bob")
    assert enum_rolled["status"] == "rolled_back"
    db.refresh(kind_asset)
    assert "options" not in kind_asset.meta
    assert "override_options" not in kind_asset.meta

    layout_eff = await submit_and_approve(
        svc, tenant, "form_layout", "F1",
        {"fields": ["test_no", "status", "title", "owner"], "layout": {"cols": 2}},
    )
    f1 = db.query(PackInstalledDefinition).filter_by(tenant_id=tenant.id, def_type="form", code="F1").one()
    assert f1.body_json["fields"] == ["test_no", "status", "title", "owner"]
    assert f1.body_json["layout"] == {"cols": 2}
    assert f1.checksum == _sha(f1.body_json)
    assert layout_eff["override_json"]["_applied"]["before_body"]["fields"] == [
        "test_no", "title", "status", "owner",
    ]
    layout_rolled = await svc.rollback(layout_eff["id"], "bob")
    assert layout_rolled["status"] == "rolled_back"
    db.refresh(f1)
    assert f1.body_json["fields"] == ["test_no", "title", "status", "owner"]
    assert "layout" not in f1.body_json
    assert f1.checksum == _sha(f1.body_json)

    default_eff = await submit_and_approve(
        svc, tenant, "form_default", "F2", {"defaults": {"kind": "a"}},
    )
    assert default_eff["status"] == "effective"
    f2 = db.query(PackInstalledDefinition).filter_by(tenant_id=tenant.id, def_type="form", code="F2").one()
    assert f2.body_json["defaults"] == {"kind": "a"}
    assert f2.checksum == _sha(f2.body_json)

    filters = [{"field": "status", "op": "eq", "value": "draft"}]
    dash_eff = await submit_and_approve(svc, tenant, "dashboard_filter", "D1", {"filters": filters})
    assert dash_eff["status"] == "effective"
    d1 = db.query(PackInstalledDefinition).filter_by(
        tenant_id=tenant.id, def_type="dashboard", code="D1",
    ).one()
    assert d1.body_json["filters"] == filters
    assert d1.checksum == _sha(d1.body_json)

    rename_eff = await submit_and_approve(svc, tenant, "rename_label", "F1", {"label": "新表单"})
    assert rename_eff["override_json"]["_applied"]["target_kind"] == "form"
    db.refresh(f1)
    assert f1.body_json["name"] == "新表单"
    assert f1.body_json["label"] == "新表单"
    assert f1.checksum == _sha(f1.body_json)

    entity_eff = await submit_and_approve(svc, tenant, "rename_label", "test_project", {"name": "项目"})
    assert entity_eff["override_json"]["_applied"]["target_kind"] == "entity"
    assert entity_eff["override_json"]["_applied"]["label"] == "项目"
    assert entity_eff["override_json"]["_applied"]["before_label"] == "测试项目"
    assert entity_eff["override_json"]["_applied"]["adapter_rename_supported"] is True
    assert entity_eff["override_json"]["_applied"]["table_asset_key"] == "test_project"

    field_eff = await submit_and_approve(svc, tenant, "rename_label", "test_project.title", {"label": "项目标题"})
    assert field_eff["override_json"]["_applied"]["target_kind"] == "field"
    assert field_eff["override_json"]["_applied"]["before_label"] == "标题"

    actions = [r.action for r in db.query(RuntimeAuditLog).filter_by(tenant_id=tenant.id).all()]
    assert actions.count("pack.override.submit") == 7
    assert actions.count("pack.override.approve") == 7
    assert actions.count("pack.override.apply") == 7
    assert actions.count("pack.override.rollback") == 2
    assert adapter is not None


async def test_check_upgrade_compatibility(db, tmp_path):
    tenant, adapter, svc = await setup_tenant(db, tmp_path, "upgrade")

    add_priority = await submit_and_approve(
        svc, tenant, "add_field", "test_project",
        {"field": {"key": "priority", "label": "优先级", "type": "string"}},
    )
    add_legacy = await submit_and_approve(
        svc, tenant, "add_field", "test_project",
        {"field": {"key": "legacy", "label": "旧字段", "type": "string"}},
    )
    add_note = await submit_and_approve(
        svc, tenant, "add_field", "test_item",
        {"field": {"key": "note", "label": "备注", "type": "text"}},
    )
    add_enum = await submit_and_approve(
        svc, tenant, "add_enum_option", "test_item.kind", {"options": ["c"]},
    )
    rename_form = await submit_and_approve(svc, tenant, "rename_label", "F1", {"label": "新表单"})
    rename_dash = await submit_and_approve(svc, tenant, "rename_label", "D1", {"label": "新看板"})
    rename_entity = await submit_and_approve(svc, tenant, "rename_label", "test_project", {"name": "项目"})
    layout = await submit_and_approve(
        svc, tenant, "form_layout", "F1", {"fields": ["test_no", "status", "title", "owner"]},
    )
    default_f2 = await submit_and_approve(svc, tenant, "form_default", "F2", {"defaults": {"kind": "a"}})
    dash_filter = await submit_and_approve(
        svc, tenant, "dashboard_filter", "D1", {"filters": [{"field": "status", "op": "eq", "value": "draft"}]},
    )

    v11 = copy.deepcopy(default_docs())
    v11["entities"]["entities"][0]["fields"].append(
        {"key": "priority", "label": "优先级", "type": "string"}
    )
    v11["entities"]["entities"][1]["fields"][2]["options"] = ["a", "b", "c"]
    v11["forms"]["forms"] = [v11["forms"]["forms"][0]]
    v11["forms"]["forms"][0]["name"] = "新表单"
    v11["dashboards"]["dashboards"] = []
    publish_pack(db, tmp_path, "1.1.0", v11)

    compat = {c["override_id"]: c for c in svc.check_upgrade_compatibility(tenant.id, "TEST", "1.1.0")}
    assert set(compat) == {
        add_priority["id"], add_legacy["id"], add_note["id"], add_enum["id"],
        rename_form["id"], rename_dash["id"], rename_entity["id"], layout["id"],
        default_f2["id"], dash_filter["id"],
    }
    for entry in compat.values():
        assert set(entry) == {
            "override_id", "version", "override_type", "target_ref", "status", "reason",
        }
    assert (compat[add_priority["id"]]["status"], compat[add_priority["id"]]["reason"]) == (
        "compatible", "already_in_target",
    )
    assert (compat[add_legacy["id"]]["status"], compat[add_legacy["id"]]["reason"]) == (
        "compatible", "applicable",
    )
    assert (compat[add_note["id"]]["status"], compat[add_note["id"]]["reason"]) == (
        "compatible", "applicable",
    )
    assert (compat[add_enum["id"]]["status"], compat[add_enum["id"]]["reason"]) == (
        "compatible", "already_in_target",
    )
    assert (compat[rename_form["id"]]["status"], compat[rename_form["id"]]["reason"]) == (
        "compatible", "already_in_target",
    )
    assert compat[rename_dash["id"]]["status"] == "needs_review"
    assert (compat[rename_entity["id"]]["status"], compat[rename_entity["id"]]["reason"]) == (
        "compatible", "applicable",
    )
    assert (compat[layout["id"]]["status"], compat[layout["id"]]["reason"]) == (
        "compatible", "applicable",
    )
    assert (compat[default_f2["id"]]["status"], compat[default_f2["id"]]["reason"]) == (
        "needs_review", "target_form_missing",
    )
    assert (compat[dash_filter["id"]]["status"], compat[dash_filter["id"]]["reason"]) == (
        "needs_review", "target_dashboard_missing",
    )

    v12 = copy.deepcopy(default_docs())
    v12["entities"]["entities"] = [v12["entities"]["entities"][0]]
    v12["forms"]["forms"] = [v12["forms"]["forms"][0]]
    v12["dashboards"]["dashboards"] = []
    publish_pack(db, tmp_path, "1.2.0", v12)
    compat12 = {
        c["override_id"]: c for c in svc.check_upgrade_compatibility(tenant.id, "TEST", "1.2.0")
    }
    assert (compat12[add_note["id"]]["status"], compat12[add_note["id"]]["reason"]) == (
        "needs_review", "target_entity_missing",
    )
    assert (compat12[add_enum["id"]]["status"], compat12[add_enum["id"]]["reason"]) == (
        "needs_review", "target_field_missing",
    )
    assert compat12[add_priority["id"]]["status"] == "compatible"

    missing = svc.check_upgrade_compatibility(tenant.id, "TEST", "9.9.9")
    assert len(missing) == 10
    assert all(c["status"] == "needs_review" and c["reason"] == "target_pack_not_found" for c in missing)
    assert adapter is not None


async def test_list_overrides_and_submit_guards(db, tmp_path):
    tenant, adapter, svc = await setup_tenant(db, tmp_path, "list1")
    sub1 = svc.submit(tenant.id, "TEST", "rename_label", "F1", {"label": "A"}, "alice")
    sub2 = svc.submit(tenant.id, "TEST", "rename_label", "F2", {"label": "B"}, "alice")

    listed = svc.list_overrides(tenant.id)
    assert [row["id"] for row in listed] == [sub1["id"], sub2["id"]]
    assert set(listed[0]) == {
        "id", "tenant_id", "pack_id", "override_type", "target_ref", "override_json",
        "version", "status", "requested_by", "approved_by", "effective_at",
        "created_at", "updated_at",
    }
    assert listed[0]["override_type"] == "rename_label"
    assert listed[0]["status"] == "requested"

    tenant2, _, svc2 = await setup_tenant(db, tmp_path, "list2")
    assert svc2.list_overrides(tenant2.id) == []
    other = svc2.submit(tenant2.id, "TEST", "form_default", "F2", {"defaults": {"kind": "a"}}, "carol")
    assert [row["id"] for row in svc2.list_overrides(tenant2.id)] == [other["id"]]
    assert [row["id"] for row in svc.list_overrides(tenant.id)] == [sub1["id"], sub2["id"]]

    tenant3 = seed_tenant(db, "dingtalk", "unbound")
    with pytest.raises(AppError) as ei:
        svc.submit(tenant3.id, "TEST", "rename_label", "F1", {"label": "X"}, "alice")
    assert ei.value.status_code == 409
    with pytest.raises(AppError) as ei2:
        svc.submit(99999, "TEST", "rename_label", "F1", {"label": "X"}, "alice")
    assert ei2.value.status_code == 404
    assert db.query(TenantPackBinding).filter_by(tenant_id=tenant3.id).count() == 0
    assert adapter is not None
