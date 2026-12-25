"""Platform field metadata updates: adapter ``update_field`` contract + override wiring."""
from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401
from app.adapters._stub import StubPlatformAdapter
from app.adapters.base import (
    AdapterContext, FieldSpec, PlatformError, QuerySpec, TableRef, TableSpec,
)
from app.adapters.dingtalk import DingTalkAdapter, InMemoryDingTalkGateway
from app.adapters.feishu import FeishuAdapter, InMemoryFeishuGateway
from app.adapters.memory import MemoryAdapter
from app.adapters.wecom import InMemoryWeComGateway, WeComAdapter
from app.db import Base
from app.models import (
    PackInstalledAsset, PackInstalledDefinition, PackRegistry, RuntimeAuditLog,
    Tenant, TenantPackOverride,
)
from app.v1.pack.installer import PackEngine
from app.v1.pack.override import OverrideService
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


@pytest.fixture(params=["memory", "dingtalk", "feishu", "wecom"])
def platform_adapter(request):
    if request.param == "memory":
        memory = MemoryAdapter(platform="dingtalk")
        return "dingtalk", memory, memory
    if request.param == "dingtalk":
        gateway = InMemoryDingTalkGateway()
        return "dingtalk", DingTalkAdapter(gateway=gateway), gateway.memory
    if request.param == "feishu":
        gateway = InMemoryFeishuGateway()
        return "feishu", FeishuAdapter(gateway=gateway), gateway.memory
    gateway = InMemoryWeComGateway()
    return "wecom", WeComAdapter(gateway=gateway), gateway.memory


def _gateway_adapter(platform_name: str):
    if platform_name == "dingtalk":
        gateway = InMemoryDingTalkGateway()
        return gateway, DingTalkAdapter(gateway=gateway)
    if platform_name == "feishu":
        gateway = InMemoryFeishuGateway()
        return gateway, FeishuAdapter(gateway=gateway)
    gateway = InMemoryWeComGateway()
    return gateway, WeComAdapter(gateway=gateway)


def _table_info(snap: dict, key: str) -> dict:
    return next(t for t in snap["tables"].values() if t["key"] == key)


# --- adapter update_field contract ------------------------------------------

async def test_update_field_updates_metadata_and_keeps_ids(platform_adapter):
    platform_name, adapter, memory = platform_adapter
    ctx = AdapterContext(tenant_id=1001, platform=platform_name)
    table = await adapter.create_table(ctx, TableSpec(key="mold_project", name="mold_project", label="模具项目"))
    refs = await adapter.create_fields(ctx, table, [
        FieldSpec(key="mold_no", label="模号", type="string", required=True),
        FieldSpec(key="status", label="状态", type="enum", options=["open", "closed"]),
    ])
    status_id = refs["status"].field_id
    record = await adapter.create_record(ctx, table, {"mold_no": "M-1", "status": "open"})

    updated = await adapter.update_field(ctx, table, status_id, FieldSpec(
        key="status", label="阶段", type="enum", required=True,
        options=["open", "closed", "archived"], meta={"color": "blue"}))
    assert updated.field_id == status_id
    assert updated.key == "status"
    assert updated.name == "阶段"

    mold_no_id = refs["mold_no"].field_id
    renamed = await adapter.update_field(ctx, table, mold_no_id, FieldSpec(
        key="mold_no", label="模具编号", type="string", required=False))
    assert renamed.field_id == mold_no_id
    assert renamed.key == "mold_no"
    assert renamed.name == "模具编号"

    snap = await memory.inspect_assets(ctx)
    fields = snap["tables"][table.table_id]["fields"]
    assert fields["status"]["field_id"] == status_id
    assert fields["status"]["name"] == "阶段"
    assert fields["status"]["type"] == "enum"
    assert fields["status"]["required"] is True
    assert fields["status"]["options"] == ["open", "closed", "archived"]
    assert fields["status"]["meta"] == {"color": "blue"}
    assert fields["mold_no"]["name"] == "模具编号"
    assert fields["mold_no"]["required"] is False

    fetched = await adapter.get_record(ctx, table, record.id)
    assert fetched.id == record.id
    assert fetched.fields["mold_no"] == "M-1"
    page = await adapter.list_records(ctx, table, QuerySpec())
    assert page.total == 1


async def test_update_field_missing_table_or_field_is_404(platform_adapter):
    platform_name, adapter, _ = platform_adapter
    ctx = AdapterContext(tenant_id=1001, platform=platform_name)
    table = await adapter.create_table(ctx, TableSpec(key="mold_project", name="mold_project", label="模具项目"))
    refs = await adapter.create_fields(ctx, table, [
        FieldSpec(key="status", label="状态", type="enum", options=["open"])])
    spec = FieldSpec(key="status", label="新状态", type="enum", options=["open", "closed"])

    with pytest.raises(PlatformError) as exc:
        await adapter.update_field(ctx, TableRef(table_id="tbl_missing", name="", key=""), refs["status"].field_id, spec)
    assert exc.value.code == "NOT_FOUND"
    assert exc.value.raw_status == 404

    with pytest.raises(PlatformError) as exc2:
        await adapter.update_field(ctx, table, "fld_missing", spec)
    assert exc2.value.code == "NOT_FOUND"
    assert exc2.value.raw_status == 404


async def test_base_adapter_update_field_default_is_unsupported():
    stub = StubPlatformAdapter()
    with pytest.raises(PlatformError) as exc:
        await stub.update_field(
            AdapterContext(tenant_id=1, platform="stub"), TableRef("tbl_1", ""), "fld_1", FieldSpec(key="k"))
    assert exc.value.code == "PLATFORM_OPERATION_FAILED"
    assert exc.value.retryable is False


async def test_memory_update_field_fault_propagation():
    memory = MemoryAdapter(platform="dingtalk", fail_on={"update_field"})
    ctx = AdapterContext(tenant_id=1001, platform="dingtalk")
    table = await memory.create_table(ctx, TableSpec(key="t", name="t", label="T", fields=[
        FieldSpec(key="status", label="状态", type="enum", options=["a"])]))
    field_id = _table_info(await memory.inspect_assets(ctx), "t")["fields"]["status"]["field_id"]
    with pytest.raises(PlatformError) as exc:
        await memory.update_field(ctx, table, field_id, FieldSpec(
            key="status", label="新状态", type="enum", options=["a", "b"]))
    assert exc.value.code == "PLATFORM_OPERATION_FAILED"
    assert exc.value.retryable is False
    assert exc.value.raw_status == 500


@pytest.mark.parametrize("platform_name", ["dingtalk", "feishu", "wecom"])
async def test_gateway_update_field_fault_propagates(platform_name):
    memory = MemoryAdapter(platform=platform_name, fail_on={"update_field"})
    if platform_name == "dingtalk":
        gateway, adapter = InMemoryDingTalkGateway(memory=memory), DingTalkAdapter
    elif platform_name == "feishu":
        gateway, adapter = InMemoryFeishuGateway(memory=memory), FeishuAdapter
    else:
        gateway, adapter = InMemoryWeComGateway(memory=memory), WeComAdapter
    adapter = adapter(gateway=gateway)
    ctx = AdapterContext(tenant_id=1001, platform=platform_name)
    table = await adapter.create_table(ctx, TableSpec(key="t", name="t", label="T"))
    refs = await adapter.create_fields(ctx, table, [
        FieldSpec(key="status", label="状态", type="enum", options=["a"])])
    with pytest.raises(PlatformError) as exc:
        await adapter.update_field(ctx, table, refs["status"].field_id, FieldSpec(
            key="status", label="新状态", type="enum", options=["a", "b"]))
    assert exc.value.code == "PLATFORM_OPERATION_FAILED"
    assert exc.value.retryable is False
    assert exc.value.raw_status == 500


class _BoomGateway:
    async def request(self, method, path, json=None, params=None) -> dict:
        raise RuntimeError("boom")


@pytest.mark.parametrize("adapter_cls", [DingTalkAdapter, FeishuAdapter, WeComAdapter])
async def test_update_field_unexpected_gateway_error_is_retryable(adapter_cls):
    adapter = adapter_cls(gateway=_BoomGateway())
    with pytest.raises(PlatformError) as exc:
        await adapter.update_field(
            AdapterContext(tenant_id=1, platform=adapter.platform),
            TableRef("tbl_1", ""), "fld_1", FieldSpec(key="k", label="K"))
    assert exc.value.code == "PLATFORM_OPERATION_FAILED"
    assert exc.value.retryable is True
    assert exc.value.raw_status == 0


# --- override service wiring ------------------------------------------------

def seed_tenant(db, platform: str, code: str) -> Tenant:
    tenant = Tenant(
        tenant_code=code, name=f"Tenant {code}", platform=platform,
        platform_tenant_key=f"corp-{code}", status="provisioning", timezone="Asia/Shanghai",
    )
    db.add(tenant)
    db.commit()
    db.refresh(tenant)
    return tenant


async def install_pack(db, tmp_path: Path, adapter, platform: str = "dingtalk", code: str = "t1"):
    if db.query(PackRegistry).filter_by(pack_id="TEST", version="1.0.0").first() is None:
        PackRegistryService(db).publish(write_pack(tmp_path / "pack-1.0.0", version="1.0.0"))
    tenant = seed_tenant(db, platform, code)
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


async def test_override_add_enum_option_updates_platform_and_rollback(db, tmp_path):
    adapter = MemoryAdapter(platform="dingtalk")
    tenant, adapter, svc = await install_pack(db, tmp_path, adapter, code="enum")
    ctx = AdapterContext(tenant_id=tenant.id, platform="dingtalk")

    eff = await submit_and_approve(svc, tenant, "add_enum_option", "test_item.kind", {"options": ["c"]})
    assert eff["status"] == "effective"
    applied = eff["override_json"]["_applied"]
    assert applied["before_options"] == ["a", "b"]
    assert applied["after_options"] == ["a", "b", "c"]
    assert applied["field_id"]

    fields = _table_info(await adapter.inspect_assets(ctx), "test_item")["fields"]
    assert fields["kind"]["options"] == ["a", "b", "c"]
    assert fields["kind"]["name"] == "类型"
    assert fields["kind"]["field_id"] == applied["field_id"]

    asset = db.query(PackInstalledAsset).filter_by(
        tenant_id=tenant.id, asset_type="field", asset_key="test_item.kind").one()
    assert asset.meta["options"] == ["a", "b", "c"]

    rolled = await svc.rollback(eff["id"], "bob")
    assert rolled["status"] == "rolled_back"
    fields2 = _table_info(await adapter.inspect_assets(ctx), "test_item")["fields"]
    assert fields2["kind"]["options"] == ["a", "b"]
    db.refresh(asset)
    assert "options" not in asset.meta

    actions = {r.action for r in db.query(RuntimeAuditLog).filter_by(tenant_id=tenant.id).all()}
    assert {"pack.override.submit", "pack.override.approve",
            "pack.override.apply", "pack.override.rollback"} <= actions


async def test_override_rename_field_updates_platform_and_rollback(db, tmp_path):
    adapter = MemoryAdapter(platform="dingtalk")
    tenant, adapter, svc = await install_pack(db, tmp_path, adapter, code="renamefield")
    ctx = AdapterContext(tenant_id=tenant.id, platform="dingtalk")
    original = _table_info(await adapter.inspect_assets(ctx), "test_project")["fields"]["title"]
    assert original["name"] == "标题"

    eff = await submit_and_approve(
        svc, tenant, "rename_label", "test_project.title", {"label": "项目标题"})
    assert eff["status"] == "effective"
    applied = eff["override_json"]["_applied"]
    assert applied["target_kind"] == "field"
    assert applied["adapter_rename_supported"] is True
    assert applied["before_label"] == "标题"
    assert applied["after_label"] == "项目标题"
    assert applied["field_id"] == original["field_id"]

    updated = _table_info(await adapter.inspect_assets(ctx), "test_project")["fields"]["title"]
    assert updated["name"] == "项目标题"
    assert updated["field_id"] == original["field_id"]
    assert updated["key"] == "title"
    assert updated["type"] == "string"
    assert updated["required"] is False

    asset = db.query(PackInstalledAsset).filter_by(
        tenant_id=tenant.id, asset_type="field", asset_key="test_project.title").one()
    assert asset.platform_ref["name"] == "项目标题"

    rolled = await svc.rollback(eff["id"], "bob")
    assert rolled["status"] == "rolled_back"
    restored = _table_info(await adapter.inspect_assets(ctx), "test_project")["fields"]["title"]
    assert restored["name"] == "标题"
    db.refresh(asset)
    assert asset.platform_ref["name"] == "标题"


async def test_override_add_enum_then_rename_field_preserves_options(db, tmp_path):
    adapter = MemoryAdapter(platform="dingtalk")
    tenant, adapter, svc = await install_pack(db, tmp_path, adapter, code="seq")
    ctx = AdapterContext(tenant_id=tenant.id, platform="dingtalk")

    enum_eff = await submit_and_approve(svc, tenant, "add_enum_option", "test_item.kind", {"options": ["c"]})
    rename_eff = await submit_and_approve(svc, tenant, "rename_label", "test_item.kind", {"label": "分类"})
    fields = _table_info(await adapter.inspect_assets(ctx), "test_item")["fields"]
    assert fields["kind"]["name"] == "分类"
    assert fields["kind"]["options"] == ["a", "b", "c"]

    await svc.rollback(rename_eff["id"], "bob")
    fields2 = _table_info(await adapter.inspect_assets(ctx), "test_item")["fields"]
    assert fields2["kind"]["name"] == "类型"
    assert fields2["kind"]["options"] == ["a", "b", "c"]

    await svc.rollback(enum_eff["id"], "bob")
    fields3 = _table_info(await adapter.inspect_assets(ctx), "test_item")["fields"]
    assert fields3["kind"]["name"] == "类型"
    assert fields3["kind"]["options"] == ["a", "b"]


async def test_entity_and_form_label_renames_stay_metadata_only(db, tmp_path):
    adapter = MemoryAdapter(platform="dingtalk")
    tenant, adapter, svc = await install_pack(db, tmp_path, adapter, code="entityform")
    ctx = AdapterContext(tenant_id=tenant.id, platform="dingtalk")
    before_tables = (await adapter.inspect_assets(ctx))["tables"]

    entity_eff = await submit_and_approve(svc, tenant, "rename_label", "test_project", {"name": "项目"})
    applied_entity = entity_eff["override_json"]["_applied"]
    assert applied_entity["target_kind"] == "entity"
    assert applied_entity["adapter_rename_supported"] is False
    assert applied_entity["before_label"] == "测试项目"

    form_eff = await submit_and_approve(svc, tenant, "rename_label", "F1", {"label": "新表单"})
    applied_form = form_eff["override_json"]["_applied"]
    assert applied_form["target_kind"] == "form"
    assert applied_form["label"] == "新表单"

    after_tables = (await adapter.inspect_assets(ctx))["tables"]
    assert after_tables == before_tables
    f1 = db.query(PackInstalledDefinition).filter_by(
        tenant_id=tenant.id, def_type="form", code="F1").one()
    assert f1.body_json["name"] == "新表单"
    assert f1.body_json["label"] == "新表单"


async def test_failing_update_field_leaves_override_not_effective(db, tmp_path):
    adapter = MemoryAdapter(platform="dingtalk", fail_on={"update_field"})
    tenant, adapter, svc = await install_pack(db, tmp_path, adapter, code="failfield")
    ctx = AdapterContext(tenant_id=tenant.id, platform="dingtalk")
    sub = svc.submit(tenant.id, "TEST", "add_enum_option", "test_item.kind", {"options": ["c"]}, "alice")

    with pytest.raises(PlatformError) as exc:
        await svc.approve(sub["id"], "bob")
    assert exc.value.code == "PLATFORM_OPERATION_FAILED"

    row = db.get(TenantPackOverride, sub["id"])
    assert row.status != "effective"
    fields = _table_info(await adapter.inspect_assets(ctx), "test_item")["fields"]
    assert fields["kind"]["options"] == ["a", "b"]
    asset = db.query(PackInstalledAsset).filter_by(
        tenant_id=tenant.id, asset_type="field", asset_key="test_item.kind").one()
    assert "options" not in asset.meta


@pytest.mark.parametrize("platform_name", ["dingtalk", "feishu", "wecom"])
async def test_override_updates_platform_fields_through_gateway_adapters(db, tmp_path, platform_name):
    gateway, adapter = _gateway_adapter(platform_name)
    tenant, adapter, svc = await install_pack(
        db, tmp_path, adapter, platform=platform_name, code=f"gw{platform_name}")
    ctx = AdapterContext(tenant_id=tenant.id, platform=platform_name)

    enum_eff = await submit_and_approve(svc, tenant, "add_enum_option", "test_item.kind", {"options": ["c"]})
    fields = _table_info(await gateway.memory.inspect_assets(ctx), "test_item")["fields"]
    assert fields["kind"]["options"] == ["a", "b", "c"]

    rename_eff = await submit_and_approve(
        svc, tenant, "rename_label", "test_project.title", {"label": "项目标题"})
    fields2 = _table_info(await gateway.memory.inspect_assets(ctx), "test_project")["fields"]
    assert fields2["title"]["name"] == "项目标题"

    await svc.rollback(rename_eff["id"], "bob")
    fields3 = _table_info(await gateway.memory.inspect_assets(ctx), "test_project")["fields"]
    assert fields3["title"]["name"] == "标题"

    await svc.rollback(enum_eff["id"], "bob")
    fields4 = _table_info(await gateway.memory.inspect_assets(ctx), "test_item")["fields"]
    assert fields4["kind"]["options"] == ["a", "b"]
