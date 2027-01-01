"""Real-pack end-to-end verification across platforms and the P4 lifecycle.

Exercises the seven shipped industry packs (packs/*) rather than synthetic test
packs: Feishu-profile install for all seven, real MOLD->TEXT controlled switch
(plus rollback), real DSGN same-pack upgrade/rollback, and static consistency of
tests/pack_checks.yaml plus Agent prompt files.
"""
from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
import yaml
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.models as models
from app.adapters.base import AdapterContext, QuerySpec, TableRef
from app.adapters.capabilities import seed_default_capabilities
from app.adapters.memory import MemoryAdapter
from app.db import Base
from app.v1.pack.base_tables import BASE_TABLE_KEYS
from app.v1.pack.installer import PackEngine
from app.v1.pack.registry import PackRegistryService
from app.v1.pack.switch import SwitchService
from app.v1.pack.upgrade import UpgradeService
from app.v1.pack.validator import WRITE_TOOL_WHITELIST

PACKS_DIR = Path(__file__).resolve().parents[1] / "packs"
PACK_DIRS = ("mold", "text", "cons", "chgr", "light", "furn", "dsgn", "hw", "comp", "craft", "toy", "pkg", "med", "garm")
BASE_TABLE_KEY_SET = set(BASE_TABLE_KEYS)
_YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    session = Session()
    yield session
    session.close()
    engine.dispose()


def load_yaml(path: Path):
    return yaml.load(path.read_text(encoding="utf-8"), Loader=_YAML_LOADER)


def dump_yaml(path: Path, doc) -> None:
    path.write_text(yaml.safe_dump(doc, allow_unicode=True, sort_keys=False), encoding="utf-8")


def manifest_of(pack_sub: str) -> dict: return load_yaml(PACKS_DIR / pack_sub / "manifest.yaml")


def seed_tenant(db, platform: str, code: str) -> models.Tenant:
    tenant = models.Tenant(tenant_code=code, name=f"E2E {code}", platform=platform,
                           platform_tenant_key=f"corp-{code}", status="provisioning", timezone="Asia/Shanghai")
    db.add(tenant); db.commit(); db.refresh(tenant)
    return tenant


def ctx_for(tenant: models.Tenant) -> AdapterContext:
    return AdapterContext(tenant_id=tenant.id, platform=tenant.platform)


def ref_of(asset: models.PackInstalledAsset) -> TableRef:
    ref = asset.platform_ref or {}
    return TableRef(table_id=ref["table_id"], name=ref["name"], key=ref.get("key") or asset.asset_key)


def asset_by_key(db, tenant_id: int, pack_id: str, asset_type: str, asset_key: str):
    return db.query(models.PackInstalledAsset).filter_by(
        tenant_id=tenant_id, pack_id=pack_id, asset_type=asset_type, asset_key=asset_key).one()


async def count_rows(adapter: MemoryAdapter, tenant: models.Tenant, asset) -> int:
    tref, total, cursor = ref_of(asset), 0, None
    while True:
        page = await adapter.list_records(ctx_for(tenant), tref, QuerySpec(limit=100, cursor=cursor))
        total += len(page.items)
        if not page.next_cursor:
            return total
        cursor = page.next_cursor


async def install_and_activate(engine: PackEngine, tenant: models.Tenant, pack_id: str,
                               version: str, key: str) -> int:
    preview = await engine.preview(tenant.id, pack_id, version, actor="e2e")
    assert preview["compatible"] is True, preview["blockers"]
    op = await engine.install(tenant.id, pack_id, version, {}, preview["confirm_token"], key, "e2e")
    assert op["status"] == "running"
    await engine.activate(tenant.id, op["operation_id"], "e2e")
    return op["operation_id"]


def publish_real(repo: PackRegistryService, *pack_dirs: str) -> dict[str, models.PackRegistry]:
    published = {}
    for sub in pack_dirs:
        validation = repo.validate_dir(str(PACKS_DIR / sub))
        assert validation["valid"] is True, validation["errors"]
        pack = repo.publish(str(PACKS_DIR / sub))
        published[pack.pack_id] = pack
    return published


# ---------------------------------------------------------------- 1. Feishu all 7


async def test_all_seven_packs_validate_and_install_feishu(db):
    seed_default_capabilities(db)
    repo = PackRegistryService(db)
    adapter = MemoryAdapter(platform="feishu")
    engine = PackEngine(db, adapter_factory=lambda _platform: adapter)

    published: dict[str, models.PackRegistry] = {}
    for sub in PACK_DIRS:
        pack_dir, manifest = PACKS_DIR / sub, manifest_of(sub)
        assert {"dingtalk", "feishu", "wecom"}.issubset(set(manifest["platforms"]))
        validation = repo.validate_dir(str(pack_dir))
        assert validation["valid"] is True, validation["errors"]
        assert not validation["errors"] and not validation["blockers"] and validation["counts"] == manifest["counts"]
        pack = repo.publish(str(pack_dir))
        assert pack.status == "published" and pack.pack_id == manifest["pack_id"]
        published[pack.pack_id] = pack
    assert len(published) == len(PACK_DIRS)

    for sub in PACK_DIRS:
        manifest = manifest_of(sub)
        pack_id, counts = manifest["pack_id"], manifest["counts"]
        defs = repo.get_definitions(published[pack_id])
        for section, count_key in (("entities", "tables"), ("roles", "roles"), ("forms", "forms"),
                                   ("automations", "automations"), ("agents", "agents"),
                                   ("dashboards", "dashboards")):
            assert len(defs[section][section]) == counts[count_key], (pack_id, section)

        tenant = seed_tenant(db, "feishu", f"feishu-{sub}")
        preview = await engine.preview(tenant.id, pack_id, "1.0.0", actor="feishu-e2e")
        assert preview["compatible"] is True and preview["blockers"] == [], preview["blockers"]
        assert all(w.get("code") == "FORM_SERVER_VALIDATION_HOSTED" for w in preview["warnings"])
        op = await engine.install(
            tenant.id, pack_id, "1.0.0", {}, preview["confirm_token"], f"idem-feishu-{sub}", "feishu-e2e")
        assert op["status"] == "running"
        health = await engine.operation_health(op["operation_id"])
        assert health["ok"] is True, health["issues"]
        assert (await engine.activate(tenant.id, op["operation_id"], "feishu-e2e"))["status"] == "succeeded"
        db.expire_all()

        tenant = db.get(models.Tenant, tenant.id)
        assert (tenant.status, tenant.current_pack_id, tenant.current_pack_version) == ("active", pack_id, "1.0.0")
        binding = db.query(models.TenantPackBinding).filter_by(tenant_id=tenant.id, binding_status="active").one()
        assert binding.pack_id == pack_id

        entities = {e["key"] for e in defs["entities"]["entities"]}
        expected_tables = len(BASE_TABLE_KEYS) + len(entities - BASE_TABLE_KEY_SET)
        table_assets = db.query(models.PackInstalledAsset).filter_by(
            tenant_id=tenant.id, asset_type="table").all()
        by_key = {a.asset_key: a for a in table_assets}
        assert entities.issubset(set(by_key))
        assert len(table_assets) == len(by_key) == expected_tables
        assert all(a.status == "active" and a.platform_ref.get("table_id") for a in table_assets)

        info = await adapter.inspect_assets(ctx_for(tenant))
        assert len(info["tables"]) == expected_tables
        assert entities.issubset({t["key"] for t in info["tables"].values()})
        for section in ("forms", "automations", "dashboards"):
            assert {v["key"] for v in info[section].values()} == {d["key"] for d in defs[section][section]}
        health = await engine.health(tenant.id)
        assert health["ok"] is True, health["issues"]


# ---------------------------------------------------------------- 2. real switch MOLD -> TEXT


async def test_cross_pack_switch_real_mold_to_text(db, tmp_path):
    seed_default_capabilities(db)
    repo = PackRegistryService(db)
    publish_real(repo, "mold", "text")
    adapter = MemoryAdapter(platform="dingtalk")
    engine = PackEngine(db, adapter_factory=lambda _platform: adapter)
    tenant = seed_tenant(db, "dingtalk", "switch-mt")
    ctx = ctx_for(tenant)

    await install_and_activate(engine, tenant, "MOLD", "1.0.0", "idem-mold-e2e")
    db.expire_all()
    tenant = db.get(models.Tenant, tenant.id)
    assert tenant.current_pack_id == "MOLD"
    mold_assets = db.query(models.PackInstalledAsset).filter_by(tenant_id=tenant.id, pack_id="MOLD").all()
    assert len([a for a in mold_assets if a.asset_type == "table"]) == 30  # 14 base + 16 MOLD-local
    old_asset_count = len(mold_assets)
    old_def_count = db.query(models.PackInstalledDefinition).filter_by(
        tenant_id=tenant.id, pack_id="MOLD").count()

    mold_project_asset = asset_by_key(db, tenant.id, "MOLD", "table", "mold_project")
    await adapter.create_record(ctx, ref_of(mold_project_asset), {
        "mold_no": "M-2026-0001", "customer": "CUST-001", "status": "设计中", "notes": "switch e2e"})
    partner_asset = asset_by_key(db, tenant.id, "MOLD", "table", "base_partner_master")
    await adapter.create_record(ctx, ref_of(partner_asset), {"code": "P-001", "name": "Partner One"})
    # Simulate live (enabled) platform automations so archive disabling is observable.
    platform_autos = [a for a in mold_assets
                      if a.asset_type == "automation" and a.meta.get("trigger_owner") == "platform"]
    assert len(platform_autos) == 22
    for auto in platform_autos:
        await adapter.enable_automation(ctx, auto.platform_ref, True)

    svc = SwitchService(db, adapter_factory=lambda _platform: adapter, snapshot_dir=tmp_path, retention_days=0)
    req = await svc.request_switch(tenant.id, "TEXT", "1.0.0", "real pack switch", "requester")
    op_id = req["operation_id"]
    assert (req["from_pack_id"], req["from_version"], req["to_pack_id"], req["to_version"]) == \
        ("MOLD", "1.0.0", "TEXT", "1.0.0")
    assert req["status"] == "pending"

    rep = (await svc.impact_report(op_id, "analyst"))["impact"]
    assert rep["table_row_counts"]["mold_project"] == 1
    assert rep["table_row_counts"]["base_partner_master"] == 1 and rep["total_rows"] >= 2
    assert rep["capability_blockers"] == []
    assert rep["target_resources"]["tables"] and rep["archive_policy"]["retention_days"] == 0

    await svc.approve(op_id, "owner1", "tenant_owner", True, "ok")
    approved = await svc.approve(op_id, "approver2", "platform_admin", True, "ok")
    assert approved["status"] == "approved"
    await svc.freeze(op_id, "operator1")
    db.refresh(tenant)
    assert tenant.status == "frozen"

    snap = await svc.snapshot(op_id, "operator1")
    snap_path = Path(db.get(models.PackSnapshot, snap["snapshot"]["id"]).storage_path)
    assert snap_path.is_file() and snap_path.parent == tmp_path
    snap_doc = json.loads(snap_path.read_text(encoding="utf-8"))
    assert len(snap_doc["tables"]["mold_project"]) == 1
    assert len(snap_doc["tables"]["base_partner_master"]) == 1
    assert len(snap_doc["assets"]) == old_asset_count

    arc = await svc.archive(op_id, "operator1")
    archive_id = arc["archive_id"]
    assert arc["archive"]["status"] == "archived"
    db.expire_all()
    prefix = f"a{op_id}:"
    old_binding = db.get(models.TenantPackBinding, req["binding"]["id"])
    assert old_binding.binding_status == "archived" and old_binding.archived_at is not None
    old_assets = db.query(models.PackInstalledAsset).filter_by(tenant_id=tenant.id, pack_id="MOLD").all()
    assert len(old_assets) == old_asset_count
    assert all(a.asset_key.startswith(prefix) and a.status == "archived" for a in old_assets)
    old_defs = db.query(models.PackInstalledDefinition).filter_by(tenant_id=tenant.id, pack_id="MOLD").all()
    assert len(old_defs) == old_def_count and all(d.code.startswith(prefix) for d in old_defs)
    info = await adapter.inspect_assets(ctx)
    assert all(info["automations"][a.platform_ref["automation_id"]]["enabled"] is False for a in platform_autos)

    installed = await svc.install_target(op_id, "operator1")
    target_op_id, target_binding_id = installed["target_install_operation_id"], installed["target_binding_id"]
    target_health = await engine.operation_health(target_op_id)
    assert target_health["ok"] is True, target_health["issues"]
    db.expire_all()
    target_binding = db.get(models.TenantPackBinding, target_binding_id)
    assert target_binding.pack_id == "TEXT" and target_binding.binding_status == "installing"
    assert db.get(models.Tenant, tenant.id).status == "frozen"

    mp = (await svc.mapping_preview(op_id, "operator1"))["mapping_preview"]
    assert len(mp["role_mapping"]) == 14
    assert {r["old_role"] for r in mp["role_mapping"]} == {f"R{i}" for i in range(1, 15)}
    assert all(r["matched"] for r in mp["role_mapping"])
    assert mp["base_master_data"]["base_partner_master"] == 1
    assert mp["dictionaries"]["old_codes"] and mp["dictionaries"]["new_codes"]

    mig = (await svc.migrate(op_id, "operator1"))["migration"]
    assert mig["errors"] == []
    assert mig["migrated"] == 1 and mig["tables"]["base_partner_master"]["migrated"] == 1
    assert mig["tables"]["base_dictionary_item"]["existing"] > 0  # TEXT seeded its own dictionary items
    new_partner = asset_by_key(db, tenant.id, "TEXT", "table", "base_partner_master")
    assert await count_rows(adapter, tenant, new_partner) == 1
    assert (await svc.migrate(op_id, "operator1"))["migration"]["migrated"] == 0

    assert (await svc.activate(op_id, "operator1"))["status"] == "succeeded"
    db.expire_all()
    tenant = db.get(models.Tenant, tenant.id)
    assert (tenant.status, tenant.current_pack_id, tenant.current_pack_version) == ("active", "TEXT", "1.0.0")
    old_binding = db.get(models.TenantPackBinding, old_binding.id)
    assert old_binding.binding_status == "archived" and old_binding.archived_at is not None
    new_binding = db.get(models.TenantPackBinding, target_binding_id)
    assert new_binding.binding_status == "active" and new_binding.activated_at is not None
    archive_row = db.get(models.PackArchive, archive_id)
    assert archive_row.status == "archived" and archive_row.operation_id == op_id
    assert archive_row.binding_id == old_binding.id and archive_row.snapshot_id is not None
    assert (await engine.operation_health(target_op_id))["ok"] is True
    assert (await engine.health(tenant.id))["ok"] is True

    text_defs = db.query(models.PackInstalledDefinition).filter_by(tenant_id=tenant.id, pack_id="TEXT").all()
    assert ("state", "fabric_master") in {(d.def_type, d.code) for d in text_defs}
    assert {d.code for d in text_defs if d.def_type == "form"} == {f"F{i}" for i in range(1, 33)}
    assert all(not d.code.startswith(prefix) for d in text_defs)
    text_assets = db.query(models.PackInstalledAsset).filter_by(tenant_id=tenant.id, pack_id="TEXT").all()
    text_table_keys = {a.asset_key for a in text_assets if a.asset_type == "table"}
    assert "fabric_master" in text_table_keys and len(text_table_keys) == 36  # 14 base + 22 TEXT-local
    assert all(not a.asset_key.startswith(prefix) and a.status == "active" for a in text_assets)

    # Old MOLD data is untouched in platform storage (via unchanged platform_ref table ids).
    old_tables = {a.asset_key: a for a in old_assets if a.asset_type == "table"}
    for key in ("mold_project", "base_partner_master"):
        assert await count_rows(adapter, tenant, old_tables[f"{prefix}{key}"]) == 1

    actions = {r.action for r in db.query(models.RuntimeAuditLog).filter_by(tenant_id=tenant.id).all()}
    assert actions >= {"pack.switch.request", "pack.switch.impact", "pack.switch.approve",
                       "pack.switch.freeze", "pack.switch.snapshot", "pack.switch.archive",
                       "pack.switch.install", "pack.switch.mapping", "pack.switch.migrate",
                       "pack.switch.activate"}


async def test_cross_pack_switch_rollback_real_mold_to_text(db, tmp_path):
    seed_default_capabilities(db)
    repo = PackRegistryService(db)
    publish_real(repo, "mold", "text")
    adapter = MemoryAdapter(platform="dingtalk")
    engine = PackEngine(db, adapter_factory=lambda _platform: adapter)
    tenant = seed_tenant(db, "dingtalk", "switch-mt-rb")
    ctx = ctx_for(tenant)

    await install_and_activate(engine, tenant, "MOLD", "1.0.0", "idem-mold-rb")
    db.expire_all()
    old_asset_count = db.query(models.PackInstalledAsset).filter_by(
        tenant_id=tenant.id, pack_id="MOLD").count()
    mold_project = asset_by_key(db, tenant.id, "MOLD", "table", "mold_project")
    await adapter.create_record(ctx, ref_of(mold_project), {"mold_no": "M-RB-1", "status": "设计中"})
    old_auto = db.query(models.PackInstalledAsset).filter_by(
        tenant_id=tenant.id, pack_id="MOLD", asset_type="automation").first()
    assert old_auto.meta["trigger_owner"] == "platform"
    await adapter.enable_automation(ctx, old_auto.platform_ref, True)

    svc = SwitchService(db, adapter_factory=lambda _platform: adapter, snapshot_dir=tmp_path, retention_days=0)
    req = await svc.request_switch(tenant.id, "TEXT", "1.0.0", "rollback drill", "requester")
    op_id = req["operation_id"]
    await svc.impact_report(op_id, "analyst")
    await svc.approve(op_id, "owner1", "tenant_owner", True, "ok")
    await svc.approve(op_id, "approver2", "platform_admin", True, "ok")
    await svc.freeze(op_id, "operator1")
    await svc.snapshot(op_id, "operator1")
    await svc.archive(op_id, "operator1")
    db.expire_all()
    assert db.get(models.Tenant, tenant.id).status == "frozen"

    rolled = await svc.rollback(op_id, "operator1")
    assert rolled["status"] == "rolled_back" and rolled["finished_at"] is not None
    db.expire_all()
    tenant = db.get(models.Tenant, tenant.id)
    assert (tenant.status, tenant.current_pack_id, tenant.current_pack_version) == ("active", "MOLD", "1.0.0")
    old_binding = db.get(models.TenantPackBinding, req["binding"]["id"])
    assert old_binding.binding_status == "active" and old_binding.archived_at is None
    archive_row = db.query(models.PackArchive).filter_by(operation_id=op_id).one()
    assert archive_row.status == "rolled_back"
    prefix = f"a{op_id}:"
    assets = db.query(models.PackInstalledAsset).filter_by(tenant_id=tenant.id, pack_id="MOLD").all()
    assert len(assets) == old_asset_count
    assert all(not a.asset_key.startswith(prefix) and a.status == "active" for a in assets)
    defs = db.query(models.PackInstalledDefinition).filter_by(tenant_id=tenant.id, pack_id="MOLD").all()
    assert all(not d.code.startswith(prefix) for d in defs)
    restored = asset_by_key(db, tenant.id, "MOLD", "table", "mold_project")
    assert await count_rows(adapter, tenant, restored) == 1
    info = await adapter.inspect_assets(ctx)
    assert info["automations"][old_auto.platform_ref["automation_id"]]["enabled"] is True
    assert not any(t["key"] == "fabric_master" for t in info["tables"].values())
    actions = {r.action for r in db.query(models.RuntimeAuditLog).filter_by(tenant_id=tenant.id).all()}
    assert "pack.switch.rollback" in actions
    assert (await engine.health(tenant.id))["ok"] is True


# ---------------------------------------------------------------- 3. real same-pack upgrade


async def test_same_pack_upgrade_real_dsgn(db, tmp_path):
    seed_default_capabilities(db)
    repo = PackRegistryService(db)
    v100, v110 = tmp_path / "pack_v100", tmp_path / "pack_v110"
    shutil.copytree(PACKS_DIR / "dsgn", v100)
    shutil.copytree(PACKS_DIR / "dsgn", v110)

    manifest = load_yaml(v110 / "manifest.yaml")
    manifest["version"] = "1.1.0"
    dump_yaml(v110 / "manifest.yaml", manifest)
    entities = load_yaml(v110 / "entities.yaml")
    project = next(e for e in entities["entities"] if e["key"] == "design_project")
    assert all(f["key"] != "priority_note" for f in project["fields"])
    project["fields"].append({
        "key": "priority_note", "label": "优先级备注", "type": "text", "required": False, "unique": False})
    dump_yaml(v110 / "entities.yaml", entities)
    dictionaries = load_yaml(v110 / "dictionaries.yaml")
    project_status = next(d for d in dictionaries["dictionaries"] if d["code"] == "project_status")
    assert all(i["code"] != "已归档" for i in project_status["items"])
    project_status["items"].append({"code": "已归档", "label": "已归档"})
    dump_yaml(v110 / "dictionaries.yaml", dictionaries)

    for pack_dir, version in ((v100, "1.0.0"), (v110, "1.1.0")):
        validation = repo.validate_dir(str(pack_dir))
        assert validation["valid"] is True and validation["blockers"] == [], validation["errors"]
        pack = repo.publish(str(pack_dir))
        assert (pack.pack_id, pack.version) == ("DSGN", version)

    adapter = MemoryAdapter(platform="dingtalk")
    engine = PackEngine(db, adapter_factory=lambda _platform: adapter)
    tenant = seed_tenant(db, "dingtalk", "upgrade-dsgn")
    ctx = ctx_for(tenant)
    await install_and_activate(engine, tenant, "DSGN", "1.0.0", "idem-dsgn-100")
    db.expire_all()
    assert db.get(models.Tenant, tenant.id).current_pack_version == "1.0.0"
    project_asset = asset_by_key(db, tenant.id, "DSGN", "table", "design_project")
    await adapter.create_record(ctx, ref_of(project_asset), {
        "project_no": "DP-2026-001", "customer": "CUST-001", "status": "需求确认中", "notes": "seed"})

    svc = UpgradeService(db, adapter_factory=lambda _platform: adapter, snapshot_dir=tmp_path / "snapshots")
    preview = await svc.preview(tenant.id, "1.1.0", "tester")
    assert preview["compatible"] is True and preview["blockers"] == [], preview["blockers"]
    diff = preview["diff"]
    assert diff["fields_added"] == ["design_project.priority_note"]
    assert len(diff["dictionaries_added"]) == 1
    added_dict = diff["dictionaries_added"][0]
    assert added_dict["dictionary"] == "project_status" and added_dict["code"] == "已归档"
    impact = preview["impact"]
    assert (impact["fields_added"], impact["dictionary_items_added"]) == (1, 1)

    result = await svc.execute(
        tenant.id, preview["operation_id"], preview["confirm_token"], "idem-dsgn-upgrade", "tester")
    assert result["status"] == "succeeded", result.get("error_message")
    assert result["binding"]["pack_version"] == "1.1.0"
    assert result["binding"]["binding_status"] == "active"
    db.expire_all()
    tenant_row = db.get(models.Tenant, tenant.id)
    assert (tenant_row.status, tenant_row.current_pack_id, tenant_row.current_pack_version) == \
        ("active", "DSGN", "1.1.0")
    op_health = await engine.operation_health(result["operation_id"])
    assert op_health["ok"] is True, op_health["issues"]
    assert (await engine.health(tenant.id))["ok"] is True
    assert db.query(models.PackInstalledAsset).filter_by(
        tenant_id=tenant.id, asset_type="field", asset_key="design_project.priority_note").count() == 1

    info = await adapter.inspect_assets(ctx, include_records=True)
    project_table = next(t for t in info["tables"].values() if t["key"] == "design_project")
    assert project_table["fields"]["priority_note"]["type"] == "text"
    assert [r.fields["project_no"] for r in project_table["records"]] == ["DP-2026-001"]
    dict_table = next(t for t in info["tables"].values() if t["key"] == "base_dictionary_item")
    dict_items = {(r.fields.get("dict_code"), r.fields.get("item_code")) for r in dict_table["records"]}
    assert ("project_status", "已归档") in dict_items and ("project_status", "需求确认中") in dict_items

    rolled = await svc.rollback(tenant.id, result["operation_id"], "tester")
    assert rolled["status"] == "rolled_back" and rolled["binding"]["pack_version"] == "1.0.0"
    db.expire_all()
    tenant_row = db.get(models.Tenant, tenant.id)
    assert (tenant_row.status, tenant_row.current_pack_id, tenant_row.current_pack_version) == \
        ("active", "DSGN", "1.0.0")
    info = await adapter.inspect_assets(ctx, include_records=True)
    project_table = next(t for t in info["tables"].values() if t["key"] == "design_project")
    assert "priority_note" not in project_table["fields"]
    assert [r.fields["project_no"] for r in project_table["records"]] == ["DP-2026-001"]
    dict_table = next(t for t in info["tables"].values() if t["key"] == "base_dictionary_item")
    dict_items = {(r.fields.get("dict_code"), r.fields.get("item_code")) for r in dict_table["records"]}
    assert ("project_status", "已归档") not in dict_items and ("project_status", "需求确认中") in dict_items
    assert db.query(models.PackInstalledAsset).filter_by(
        tenant_id=tenant.id, asset_type="field", asset_key="design_project.priority_note").count() == 0
    assert (await engine.health(tenant.id))["ok"] is True


# ---------------------------------------------------------------- 4. pack metadata consistency


def test_real_pack_checks_lists_and_prompts_match():
    for sub in PACK_DIRS:
        pack_dir = PACKS_DIR / sub
        manifest = manifest_of(sub)
        checks = load_yaml(pack_dir / "tests" / "pack_checks.yaml")
        docs = {name: load_yaml(pack_dir / filename) for name, filename in manifest["entrypoints"].items()}
        entities, roles = docs["entities"]["entities"], docs["roles"]["roles"]
        forms, automations = docs["forms"]["forms"], docs["automations"]["automations"]
        agents, dashboards = docs["agents"]["agents"], docs["dashboards"]["dashboards"]
        poka, dictionaries = docs["poka_yoke"]["poka_yoke"], docs["dictionaries"]["dictionaries"]

        actual_counts = {
            "tables": len(entities), "roles": len(roles), "forms": len(forms),
            "automations": len(automations), "agents": len(agents), "dashboards": len(dashboards),
            "poka_yoke": len(poka), "dictionaries": len(dictionaries),
            "coding_rules": len(docs["coding_rules"]["coding_rules"]),
            "fields": sum(len(e.get("fields") or []) for e in entities),
        }
        assert checks["expected_counts"] == {k: actual_counts[k] for k in checks["expected_counts"]}
        for key, value in manifest["counts"].items():
            assert actual_counts[key] == value, (sub, key)

        key_lists = {"entities": entities, "roles": roles, "forms": forms, "automations": automations,
                     "agents": agents, "dashboards": dashboards, "poka_yoke": poka}
        for name, items in key_lists.items():
            keys = [item["key"] for item in items]
            expected = checks[f"required_{name}"]
            assert set(expected) == set(keys) and len(expected) == len(keys), (sub, name)

        for agent in agents:
            p = (pack_dir / agent["prompt_file"]).resolve()
            assert p.is_relative_to(pack_dir.resolve()) and p.is_file() and p.stat().st_size > 0, p
            assert set(agent.get("write_tools") or []) <= WRITE_TOOL_WHITELIST, (sub, agent["key"])
