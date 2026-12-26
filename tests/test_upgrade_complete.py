"""Upgrade completeness: field metadata propagation, platform resource resurrection, fallbacks."""
from __future__ import annotations

import copy
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401
from app.adapters.base import AdapterContext, PlatformError, TableRef
from app.adapters.memory import MemoryAdapter
from app.db import Base
from app.errors import AppError, ErrorCode
from app.models import (
    PackInstalledAsset, PackInstalledDefinition, PackOperationRecord, Tenant, TenantPackBinding,
)
from app.v1.pack.installer import PackEngine, _sha
from app.v1.pack.registry import PackRegistryService
from app.v1.pack.upgrade import UpgradeService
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


def publish(db, pack_dir: Path):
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


def field_in(info: dict, table_key: str, field_key: str) -> dict:
    table = next(t for t in info["tables"].values() if t["key"] == table_key)
    return table["fields"][field_key]


def auto_entries(info: dict) -> list[dict]:
    return [a for a in info["automations"].values() if a["key"] == "A1"]


def dash_entries(info: dict) -> list[dict]:
    return [d for d in info["dashboards"].values() if d["key"] == "D1"]


async def install_v100(db, adapter, tmp_path: Path, code: str = "t1") -> tuple[Tenant, int]:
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
    return tenant, result["operation_id"]


def v110_docs() -> dict:
    docs = copy.deepcopy(default_docs())
    for ent in docs["entities"]["entities"]:
        if ent["key"] == "test_project":
            for f in ent["fields"]:
                if f["key"] == "title":
                    f["label"] = "标题v2"
                    f["required"] = True
                    f["unique"] = True
                    f["meta"] = {"hint": "v2"}
        if ent["key"] == "test_item":
            for f in ent["fields"]:
                if f["key"] == "kind":
                    f["options"] = ["a", "b", "c"]
    docs["automations"]["automations"][0].update({"name": "项目通知v2", "actions": ["notify", "escalate"]})
    docs["dashboards"]["dashboards"][0].update({
        "name": "项目看板v2",
        "widgets": [
            {"type": "metric", "entity": "test_project"},
            {"type": "chart", "entity": "test_item"},
        ],
    })
    return docs


def write_v110(tmp_path: Path) -> Path:
    return write_pack(tmp_path / "pack_v110", version="1.1.0", docs_overrides=v110_docs())


# ---------------------------------------------------------------- complete upgrade + rollback

async def test_upgrade_updates_field_metadata_and_rollback_resurrects_resources(db, tmp_path):
    adapter = MemoryAdapter(platform="dingtalk")
    tenant, install_op_id = await install_v100(db, adapter, tmp_path)
    ctx = ctx_for(tenant)
    info0 = await adapter.inspect_assets(ctx)
    old_title = field_in(info0, "test_project", "title")
    old_kind = field_in(info0, "test_item", "kind")
    old_auto = auto_entries(info0)
    old_dash = dash_entries(info0)
    assert len(old_auto) == 1 and len(old_dash) == 1
    old_auto, old_dash = old_auto[0], old_dash[0]
    assert old_auto["name"] == "项目通知" and old_dash["name"] == "项目看板"
    old_auto_id, old_dash_id = old_auto["automation_id"], old_dash["dashboard_id"]
    old_title_asset = asset_for(db, tenant.id, "field", "test_project.title")
    old_meta, old_ref, old_checksum = dict(old_title_asset.meta), dict(old_title_asset.platform_ref), old_title_asset.checksum
    await adapter.create_record(ctx, table_ref_for(db, tenant.id, "test_project"),
                                {"test_no": "TP-001", "title": "种子记录"})

    publish(db, write_v110(tmp_path))
    svc = make_service(db, adapter, tmp_path)
    preview = await svc.preview(tenant.id, "1.1.0", "tester")
    assert preview["compatible"] is True and preview["blockers"] == []
    diff = preview["diff"]
    changed = {f"{c['entity']}.{c['field']}": c for c in diff["fields_changed"]}
    assert set(changed) == {"test_item.kind", "test_project.title"}
    assert changed["test_item.kind"]["changes"] == ["options"]
    assert set(changed["test_project.title"]["changes"]) == {"required", "unique", "label", "meta"}
    assert changed["test_project.title"]["to"]["label"] == "标题v2"
    assert diff["automations_changed"] == ["A1"]
    assert diff["dashboards_changed"] == ["D1"]
    assert preview["impact"]["fields_changed"] == 2

    result = await svc.execute(tenant.id, preview["operation_id"], preview["confirm_token"],
                               "idem-upgrade-complete", "tester")
    assert result["status"] == "succeeded"
    assert result["binding"]["pack_version"] == "1.1.0"
    engine = PackEngine(db, adapter_factory=lambda p: adapter)
    assert (await engine.operation_health(preview["operation_id"]))["ok"] is True
    assert (await engine.health(tenant.id))["ok"] is True

    info1 = await adapter.inspect_assets(ctx, include_records=True)
    title1 = field_in(info1, "test_project", "title")
    assert title1["field_id"] == old_title["field_id"]
    assert title1["name"] == "标题v2" and title1["label"] == "标题v2"
    assert title1["required"] is True and title1["options"] == []
    assert title1["meta"] == {"hint": "v2", "unique": True}
    kind1 = field_in(info1, "test_item", "kind")
    assert kind1["field_id"] == old_kind["field_id"]
    assert kind1["options"] == ["a", "b", "c"] and kind1["label"] == "类型"
    title_asset = asset_for(db, tenant.id, "field", "test_project.title")
    assert title_asset.platform_ref["name"] == "标题v2"
    assert title_asset.meta["required"] is True and title_asset.meta["unique"] is True
    assert title_asset.meta["options"] == []
    assert title_asset.checksum != old_checksum
    records = next(t for t in info1["tables"].values() if t["key"] == "test_project")["records"]
    assert len(records) == 1 and records[0].fields["title"] == "种子记录"

    autos1 = auto_entries(info1)
    assert len(autos1) == 1
    assert autos1[0]["name"] == "项目通知v2" and autos1[0]["actions"] == ["notify", "escalate"]
    new_auto_id = autos1[0]["automation_id"]
    assert new_auto_id != old_auto_id and old_auto_id not in info1["automations"]
    dash1 = dash_entries(info1)
    assert len(dash1) == 1
    assert dash1[0]["name"] == "项目看板v2"
    assert dash1[0]["config"]["widgets"] == [
        {"type": "metric", "entity": "test_project"},
        {"type": "chart", "entity": "test_item"},
    ]
    new_dash_id = dash1[0]["dashboard_id"]
    assert new_dash_id != old_dash_id and old_dash_id not in info1["dashboards"]

    # rollback: field metadata restored, old resources resurrected, DB restored
    rolled = await svc.rollback(tenant.id, result["operation_id"], "rollback-actor")
    assert rolled["status"] == "rolled_back"
    assert rolled["binding"]["pack_version"] == "1.0.0" and rolled["binding"]["binding_status"] == "active"
    assert rolled["orphans"] == []
    assert set(rolled["field_restore"]["restored"]) == {"test_item.kind", "test_project.title"}
    assert {(r["asset_type"], r["asset_key"]) for r in rolled["resurrected"]} == {
        ("automation", "A1"), ("dashboard", "D1")}
    op = db.get(PackOperationRecord, result["operation_id"])
    assert op.migration_log[-1]["step"] == "rollback"
    assert {"restore_fields", "resurrect"} <= {e.get("step") for e in op.migration_log}

    info2 = await adapter.inspect_assets(ctx, include_records=True)
    title2 = field_in(info2, "test_project", "title")
    assert title2["field_id"] == old_title["field_id"]
    assert (title2["name"], title2["label"], title2["required"], title2["options"], title2["meta"]) == \
        (old_title["name"], old_title["label"], old_title["required"], old_title["options"], old_title["meta"])
    kind2 = field_in(info2, "test_item", "kind")
    assert kind2["options"] == ["a", "b"] and kind2["label"] == "类型"
    assert kind2["field_id"] == old_kind["field_id"]

    autos2 = auto_entries(info2)
    assert len(autos2) == 1
    assert autos2[0]["name"] == "项目通知" and autos2[0]["actions"] == old_auto["actions"]
    assert autos2[0]["automation_id"] != new_auto_id
    assert new_auto_id not in info2["automations"]
    dash2 = dash_entries(info2)
    assert len(dash2) == 1
    assert dash2[0]["name"] == "项目看板"
    assert dash2[0]["config"]["widgets"] == old_dash["config"]["widgets"]
    assert dash2[0]["dashboard_id"] != new_dash_id
    assert new_dash_id not in info2["dashboards"]

    auto_asset = asset_for(db, tenant.id, "automation", "A1")
    dash_asset = asset_for(db, tenant.id, "dashboard", "D1")
    assert auto_asset.platform_ref["automation_id"] == autos2[0]["automation_id"]
    assert auto_asset.pack_version == "1.0.0"
    assert dash_asset.platform_ref["dashboard_id"] == dash2[0]["dashboard_id"]
    defs = {(d.def_type, d.code): d for d in db.query(PackInstalledDefinition).filter_by(tenant_id=tenant.id)}
    auto_def = defs[("automation", "A1")]
    assert auto_def.body_json["name"] == "项目通知" and auto_def.body_json["trigger_owner"] == "platform"
    assert auto_def.body_json["platform_ref"]["automation_id"] == autos2[0]["automation_id"]
    assert auto_def.checksum == _sha(auto_def.body_json)
    dash_def = defs[("dashboard", "D1")]
    assert dash_def.body_json["name"] == "项目看板" and dash_def.body_json["mode"] == "native"
    assert dash_def.body_json["platform_ref"]["dashboard_id"] == dash2[0]["dashboard_id"]
    assert dash_def.checksum == _sha(dash_def.body_json)
    assert all(d.pack_version == "1.0.0" for d in defs.values())
    title_asset2 = asset_for(db, tenant.id, "field", "test_project.title")
    assert title_asset2.meta == old_meta and title_asset2.platform_ref == old_ref
    assert title_asset2.checksum == old_checksum
    records2 = next(t for t in info2["tables"].values() if t["key"] == "test_project")["records"]
    assert len(records2) == 1 and records2[0].fields["title"] == "种子记录"
    tenant_row = db.get(Tenant, tenant.id)
    assert tenant_row.current_pack_version == "1.0.0" and tenant_row.status == "active"
    assert (await engine.health(tenant.id))["ok"] is True
    assert (await engine.operation_health(install_op_id))["ok"] is True


# ---------------------------------------------------------------- execute failure compensation

async def test_field_update_failure_compensates_earlier_field_and_keeps_old_resources(db, tmp_path):
    # diff order: test_item.kind (call 1) then test_project.title (call 2 fails); compensation is call 3
    adapter = MemoryAdapter(platform="dingtalk", fail_on=["update_field:2"])
    tenant, _ = await install_v100(db, adapter, tmp_path)
    ctx = ctx_for(tenant)
    info0 = await adapter.inspect_assets(ctx)
    old_title = field_in(info0, "test_project", "title")
    old_kind = field_in(info0, "test_item", "kind")
    old_auto = auto_entries(info0)
    old_dash = dash_entries(info0)
    old_kind_asset = asset_for(db, tenant.id, "field", "test_item.kind")
    old_kind_meta, old_kind_ref, old_kind_checksum = (
        dict(old_kind_asset.meta), dict(old_kind_asset.platform_ref), old_kind_asset.checksum)

    publish(db, write_v110(tmp_path))
    svc = make_service(db, adapter, tmp_path)
    preview = await svc.preview(tenant.id, "1.1.0", "tester")
    with pytest.raises(AppError) as ei:
        await svc.execute(tenant.id, preview["operation_id"], preview["confirm_token"],
                          "idem-fail-field", "tester")
    assert ei.value.code == ErrorCode.PLATFORM_OPERATION_FAILED and ei.value.status_code == 502
    assert ei.value.details["cause"] == "PlatformError"

    db.expire_all()
    op = db.get(PackOperationRecord, preview["operation_id"])
    assert op.status == "failed"
    comp_fields = next(e for e in op.migration_log if e.get("step") == "compensate_fields")
    assert comp_fields["status"] == "done"
    assert comp_fields["restored"] == ["test_item.kind"] and comp_fields["failures"] == []

    info1 = await adapter.inspect_assets(ctx)
    assert field_in(info1, "test_project", "title") == old_title
    assert field_in(info1, "test_item", "kind") == old_kind
    assert auto_entries(info1) == old_auto
    assert dash_entries(info1) == old_dash

    binding = db.query(TenantPackBinding).filter_by(tenant_id=tenant.id).one()
    assert binding.pack_version == "1.0.0" and binding.binding_status == "active"
    tenant_row = db.get(Tenant, tenant.id)
    assert tenant_row.current_pack_version == "1.0.0" and tenant_row.status == "active"
    title_asset = asset_for(db, tenant.id, "field", "test_project.title")
    assert title_asset.platform_ref["name"] == "标题" and title_asset.meta["required"] is False
    kind_asset = asset_for(db, tenant.id, "field", "test_item.kind")
    assert (kind_asset.meta, kind_asset.platform_ref, kind_asset.checksum) == (
        old_kind_meta, old_kind_ref, old_kind_checksum)
    engine = PackEngine(db, adapter_factory=lambda p: adapter)
    assert (await engine.health(tenant.id))["ok"] is True


# ---------------------------------------------------------------- unsupported update_field fallback

class _UnsupportedUpdateAdapter:
    def __init__(self, inner: MemoryAdapter):
        self._inner = inner
        self.update_field_calls = 0

    def __getattr__(self, name):
        return getattr(self._inner, name)

    async def update_field(self, ctx, table_ref, field_id, spec):
        self.update_field_calls += 1
        raise PlatformError(code="PLATFORM_OPERATION_FAILED",
                            message="update_field not supported by this adapter", retryable=False)


class _NoUpdateFieldAdapter:
    def __init__(self, inner: MemoryAdapter):
        self._inner = inner

    def __getattr__(self, name):
        if name == "update_field":
            raise AttributeError(name)
        return getattr(self._inner, name)


@pytest.mark.parametrize("mode", ["raises", "missing"])
async def test_unsupported_update_field_falls_back_to_db_only(db, tmp_path, mode):
    inner = MemoryAdapter(platform="dingtalk")
    wrapped = _UnsupportedUpdateAdapter(inner) if mode == "raises" else _NoUpdateFieldAdapter(inner)
    tenant, _ = await install_v100(db, inner, tmp_path)
    ctx = ctx_for(tenant)
    info0 = await inner.inspect_assets(ctx)
    old_title = field_in(info0, "test_project", "title")
    old_title_asset = asset_for(db, tenant.id, "field", "test_project.title")
    old_meta, old_ref, old_checksum = dict(old_title_asset.meta), dict(old_title_asset.platform_ref), old_title_asset.checksum

    publish(db, write_v110(tmp_path))
    svc = make_service(db, wrapped, tmp_path)
    preview = await svc.preview(tenant.id, "1.1.0", "tester")
    result = await svc.execute(tenant.id, preview["operation_id"], preview["confirm_token"],
                               f"idem-unsupported-{mode}", "tester")
    assert result["status"] == "succeeded"
    fields_log = next(e for e in result["migration_log"] if e.get("step") == "fields")
    assert fields_log["status"] == "partial"
    assert {w["code"] for w in fields_log["warnings"]} == {"FIELD_UPDATE_UNSUPPORTED"}
    assert {w["field"] for w in fields_log["warnings"]} == {"test_item.kind", "test_project.title"}

    title_asset = asset_for(db, tenant.id, "field", "test_project.title")
    assert title_asset.meta["required"] is True and title_asset.meta["unique"] is True
    assert title_asset.meta["options"] == []
    assert title_asset.checksum != old_checksum
    assert title_asset.platform_ref["name"] == "标题v2"
    assert field_in(await inner.inspect_assets(ctx), "test_project", "title") == old_title
    calls_before = getattr(wrapped, "update_field_calls", 0)
    if mode == "raises":
        assert calls_before == 2

    rolled = await svc.rollback(tenant.id, result["operation_id"], "tester")
    assert rolled["status"] == "rolled_back" and rolled["orphans"] == []
    if mode == "raises":
        assert wrapped.update_field_calls == calls_before  # rollback did not call update_field
    assert rolled["field_restore"]["restored"] == []
    assert set(rolled["field_restore"]["skipped"]) == {"test_item.kind", "test_project.title"}
    title_asset2 = asset_for(db, tenant.id, "field", "test_project.title")
    assert title_asset2.meta == old_meta and title_asset2.platform_ref == old_ref
    assert title_asset2.checksum == old_checksum
    info_after = await inner.inspect_assets(ctx)
    assert field_in(info_after, "test_project", "title") == old_title
    autos = auto_entries(info_after)
    assert len(autos) == 1 and autos[0]["name"] == "项目通知"
    dash = dash_entries(info_after)
    assert len(dash) == 1 and dash[0]["name"] == "项目看板"
    binding = db.query(TenantPackBinding).filter_by(tenant_id=tenant.id).one()
    assert binding.pack_version == "1.0.0" and binding.binding_status == "active"
    engine = PackEngine(db, adapter_factory=lambda p: inner)
    assert (await engine.health(tenant.id))["ok"] is True
