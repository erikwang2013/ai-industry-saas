"""Manifest loading, checksum, version constraints, validation rules and capability checks."""
from __future__ import annotations

import hashlib
import hmac
from pathlib import Path

import pytest
import yaml
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401
from app.db import Base
from app.models import PlatformCapability
from app.v1.pack.manifest import (
    check_core_version,
    compute_checksum,
    is_semver,
    load_pack_dir,
    platform_table_name,
    version_satisfies,
)
from app.v1.pack.validator import validate_pack_dir

ENTRYPOINT_KEYS = (
    "entities", "states", "roles", "forms", "automations",
    "agents", "dashboards", "dictionaries", "coding_rules", "poka_yoke",
)


def default_platforms() -> dict:
    return {
        "dingtalk": {"min_api": "v1", "capabilities_required": [
            "table.create", "form.view", "robot.card", "approval", "dashboard"]},
        "feishu": {"min_api": "v1", "capabilities_required": [
            "bitable.create", "form.view", "card.message", "approval", "dashboard"]},
        "wecom": {"min_api": "v1", "capabilities_required": [
            "smart_sheet.manage", "app_message", "approval"]},
        "fallback_allow": ["automation.native", "form.callback", "dashboard.native", "table.create"],
    }


def default_docs() -> dict:
    return {
        "entities": {"entities": [
            {
                "key": "test_project", "name": "测试项目", "label": "测试项目", "main_object": True,
                "fields": [
                    {"key": "test_no", "label": "测试编号", "type": "string", "required": True, "unique": True},
                    {"key": "title", "label": "标题", "type": "string"},
                    {"key": "status", "label": "状态", "type": "enum", "options": ["draft", "doing", "done"]},
                    {"key": "owner", "label": "负责人", "type": "user"},
                ],
            },
            {
                "key": "test_item", "name": "测试明细", "label": "测试明细",
                "fields": [
                    {"key": "item_no", "label": "明细编号", "type": "string", "required": True, "unique": True},
                    {"key": "project_no", "label": "项目", "type": "reference", "ref": "test_project.test_no"},
                    {"key": "kind", "label": "类型", "type": "enum", "options": ["a", "b"]},
                ],
            },
        ]},
        "states": {
            "entity": "test_project", "main_object": True, "initial_state": "draft",
            "states": [
                {"key": "draft", "label": "草稿"},
                {"key": "doing", "label": "进行中"},
                {"key": "done", "label": "已完成", "terminal": True},
            ],
            "guards": {"can_complete": "status == 'draft'"},
            "transitions": [
                {"from": "draft", "to": "done", "action": "complete", "roles": ["R1"], "guard": "can_complete"},
                {"from": "draft", "to": "doing", "action": "start", "roles": ["*"]},
            ],
        },
        "roles": {"roles": [
            {"key": "R1", "name": "管理员", "archetype": "manager", "entry": True,
             "permissions": ["view", "edit"], "data_scope": {"type": "all"}},
            {"key": "R2", "name": "操作员", "archetype": "worker",
             "permissions": ["view"], "data_scope": {"type": "own"}},
        ]},
        "forms": {"forms": [
            {"key": "F1", "name": "新建项目", "entity": "test_project", "action": "complete",
             "roles": ["R1"], "requires_server_validation": True,
             "fields": ["test_no", "title", "status", "owner"]},
            {"key": "F2", "name": "明细", "entity": "test_item", "roles": ["R2"],
             "fields": ["item_no", "project_no", "kind"]},
        ]},
        "automations": {"automations": [
            {"key": "A1", "name": "项目通知", "trigger": {"type": "record.created", "entity": "test_project"},
             "actions": ["notify"], "notify_roles": ["R1"], "capabilities": ["robot.card"]},
        ]},
        "agents": {"agents": [
            {"key": "G1", "name": "助手", "triggers": ["record.created"],
             "read_entities": ["test_project", "base_user"],
             "write_tools": ["update_ai_summary"], "prompt_file": "prompts/g1.md"},
        ]},
        "dashboards": {"dashboards": [
            {"key": "D1", "name": "项目看板", "widgets": [{"type": "metric", "entity": "test_project"}]},
        ]},
        "dictionaries": {"dictionaries": [
            {"code": "DICT1", "label": "类型字典", "items": [
                {"code": "a", "label": "甲"}, {"code": "b", "label": "乙"}]},
        ]},
        "coding_rules": {"coding_rules": [
            {"key": "CR1", "name": "编号规则", "entity": "test_project", "field": "test_no",
             "prefix": "TP", "seq_length": 4, "reset": "year"},
        ]},
        "poka_yoke": {"poka_yoke": [
            {"key": "PK1", "name": "必填检查", "entity": "test_project",
             "rule": "required", "action": "warn", "message": "请完善信息"},
        ]},
    }


def write_pack(
    base: Path,
    *,
    pack_id: str = "TEST",
    version: str = "1.0.0",
    manifest_overrides: dict | None = None,
    remove_manifest_keys: tuple[str, ...] = (),
    docs_overrides: dict | None = None,
    pack_checks: dict | None = None,
) -> Path:
    base.mkdir(parents=True, exist_ok=True)
    manifest = {
        "pack_id": pack_id,
        "name": "测试行业包",
        "version": version,
        "core_version": ">=1.0 <2.0",
        "main_object": {"key": "test_no", "label": "测试编号", "entity": "test_project"},
        "counts": {"tables": 2, "roles": 2, "forms": 2, "automations": 1, "agents": 1, "dashboards": 1},
        "platforms": default_platforms(),
        "entrypoints": {key: f"{key}.yaml" for key in ENTRYPOINT_KEYS},
    }
    if manifest_overrides:
        manifest.update(manifest_overrides)
    for key in remove_manifest_keys:
        manifest.pop(key, None)
    docs = default_docs()
    for key, doc in (docs_overrides or {}).items():
        docs[key] = doc

    # Keep counts in sync with list sizes unless the caller deliberately overrode/removed them.
    if "counts" in manifest and "counts" not in (manifest_overrides or {}):
        manifest["counts"] = {
            "tables": len((docs.get("entities") or {}).get("entities") or []),
            "roles": len((docs.get("roles") or {}).get("roles") or []),
            "forms": len((docs.get("forms") or {}).get("forms") or []),
            "automations": len((docs.get("automations") or {}).get("automations") or []),
            "agents": len((docs.get("agents") or {}).get("agents") or []),
            "dashboards": len((docs.get("dashboards") or {}).get("dashboards") or []),
        }

    (base / "manifest.yaml").write_text(
        yaml.safe_dump(manifest, allow_unicode=True, sort_keys=False), encoding="utf-8")
    for key, doc in docs.items():
        target = base / f"{key}.yaml"
        if doc is None:
            target.unlink(missing_ok=True)
            continue
        target.write_text(yaml.safe_dump(doc, allow_unicode=True, sort_keys=False), encoding="utf-8")
    if pack_checks is not None:
        (base / "tests").mkdir(exist_ok=True)
        (base / "tests" / "pack_checks.yaml").write_text(
            yaml.safe_dump(pack_checks, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return base


def edit_yaml(path: Path, fn) -> None:
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    doc = fn(doc) or doc
    path.write_text(yaml.safe_dump(doc, allow_unicode=True, sort_keys=False), encoding="utf-8")


def error_codes(report: dict) -> set[str]:
    return {e["code"] for e in report["errors"]}


# ---------------------------------------------------------------- manifest


def test_load_pack_dir_and_checksum(tmp_path):
    pack_dir = write_pack(tmp_path / "pack")
    loaded = load_pack_dir(pack_dir)
    assert loaded.manifest["pack_id"] == "TEST"
    assert set(loaded.files) == set(ENTRYPOINT_KEYS)
    assert loaded.counts == {"tables": 2, "roles": 2, "forms": 2, "automations": 1, "agents": 1, "dashboards": 1}
    assert loaded.resources["fields"] == 7
    assert loaded.resources["dictionaries"] == 1
    assert len(loaded.checksum) == 64
    assert loaded.checksum == load_pack_dir(pack_dir).checksum

    # changing any entrypoint content changes the checksum
    before = loaded.checksum
    edit_yaml(pack_dir / "entities.yaml", lambda d: d["entities"][0]["fields"][1].update({"label": "新标题"}))
    after_entry = load_pack_dir(pack_dir).checksum
    assert after_entry != before

    # changing manifest content changes the checksum
    edit_yaml(pack_dir / "manifest.yaml", lambda d: d.update({"name": "另一个包"}))
    assert load_pack_dir(pack_dir).checksum != after_entry

    # direct compute_checksum is content-addressed
    a = compute_checksum({"pack_id": "TEST"}, {"entities": "a: 1\n"})
    b = compute_checksum({"pack_id": "TEST"}, {"entities": "a: 2\n"})
    assert a != b
    assert compute_checksum({"pack_id": "TEST"}, {"entities": b"a: 1\n"}) == a


def test_semver_and_core_version_constraints():
    assert is_semver("1.0.0")
    assert is_semver("1.2.3-beta.1")
    assert not is_semver("1.0")
    assert not is_semver("v1.0.0")
    assert version_satisfies("1.0.0", ">=1.0 <2.0")
    assert not version_satisfies("2.0.0", ">=1.0 <2.0")
    assert version_satisfies("1.5.0", ">=1.0, <2.0")
    assert check_core_version(">=1.0 <2.0", "1.3.0")
    assert not check_core_version(">=2.0", "1.3.0")
    with pytest.raises(ValueError):
        version_satisfies("1.0.0", ">=banana")
    assert platform_table_name("MOLD", "mold_project") == "mold_mold_project"


# ---------------------------------------------------------------- validator


def test_validate_valid_pack(tmp_path):
    pack_dir = write_pack(tmp_path / "pack")
    report = validate_pack_dir(pack_dir)
    assert report["valid"] is True, report["errors"]
    assert report["errors"] == [] and report["blockers"] == []
    assert report["checksum"] == load_pack_dir(pack_dir).checksum
    assert report["manifest"]["pack_id"] == "TEST"
    assert report["counts"] == {"tables": 2, "roles": 2, "forms": 2, "automations": 1, "agents": 1, "dashboards": 1}
    assert report["resources"]["poka_yoke"] == 1
    assert {c["platform"] for c in report["capabilities"]} == {"dingtalk", "feishu", "wecom"}
    assert "definitions" in report and "entities" in report["definitions"]


def test_validate_missing_manifest_fields(tmp_path):
    pack_dir = write_pack(
        tmp_path / "pack",
        remove_manifest_keys=("pack_id", "name", "version", "core_version",
                              "main_object", "counts", "platforms", "entrypoints"),
    )
    report = validate_pack_dir(pack_dir)
    assert report["valid"] is False
    paths = {e["path"] for e in report["errors"] if e["code"] == "MANIFEST_MISSING_FIELD"}
    for field in ("pack_id", "name", "version", "core_version", "main_object", "counts", "platforms", "entrypoints"):
        assert field in paths

    # missing required entrypoint key and missing entity fields
    bad = write_pack(
        tmp_path / "pack2",
        manifest_overrides={"entrypoints": {"entities": "entities.yaml", "states": "states.yaml"}},
        docs_overrides={"entities": {"entities": [{"key": "test_project", "fields": [
            {"key": "test_no", "type": "string", "required": True, "unique": True},
        ]}]}},
    )
    report2 = validate_pack_dir(bad)
    codes = error_codes(report2)
    assert "ENTRYPOINT_MISSING" in codes
    assert "MANIFEST_MISSING_FIELD" in codes  # entity label missing


def test_validate_reference_enum_and_main_object_rules(tmp_path):
    docs = default_docs()
    docs["entities"]["entities"][0]["fields"][2] = {"key": "status", "label": "状态", "type": "enum"}  # no options
    docs["entities"]["entities"][0]["fields"].append({"key": "bad", "label": "坏", "type": "blob"})
    docs["entities"]["entities"][1]["fields"][1]["ref"] = "test_project.missing_field"
    docs["entities"]["entities"][0]["fields"][0]["unique"] = False  # main object key loses unique
    pack_dir = write_pack(tmp_path / "pack", docs_overrides=docs)
    report = validate_pack_dir(pack_dir)
    codes = error_codes(report)
    assert "ENUM_OPTIONS_REQUIRED" in codes
    assert "INVALID_FIELD_TYPE" in codes
    assert "INVALID_REFERENCE" in codes
    assert "MAIN_OBJECT_INVALID" in codes

    # duplicate entity / field keys
    dup = default_docs()
    dup["entities"]["entities"].append({"key": "test_project", "label": "重复", "fields": []})
    dup["entities"]["entities"][0]["fields"].append({"key": "title", "label": "重复", "type": "string"})
    report2 = validate_pack_dir(write_pack(tmp_path / "pack2", docs_overrides=dup))
    assert "DUPLICATE_KEY" in error_codes(report2)


def test_validate_state_transition_guard_rules(tmp_path):
    docs = default_docs()
    docs["states"]["initial_state"] = "ghost"
    docs["states"]["transitions"] = [
        {"from": "draft", "to": "nowhere", "action": "x", "guard": "undefined_guard"},
        {"from": "draft", "to": "done", "action": "x"},
        {"from": "draft", "to": "done", "action": "y", "roles": ["NOPE"]},
    ]
    docs["states"]["guards"] = {"real_guard": "status == 'draft'"}
    report = validate_pack_dir(write_pack(tmp_path / "pack", docs_overrides=docs))
    codes = error_codes(report)
    assert "INITIAL_STATE_INVALID" in codes
    assert "TRANSITION_INVALID" in codes
    assert "DUPLICATE_TRANSITION_ACTION" in codes
    assert "GUARD_INVALID" in codes

    docs2 = default_docs()
    docs2["states"]["guards"] = {"bad": ""}
    report2 = validate_pack_dir(write_pack(tmp_path / "pack2", docs_overrides=docs2))
    assert "GUARD_INVALID" in error_codes(report2)


def test_validate_forms_agents_optional_lists(tmp_path):
    docs = default_docs()
    docs["forms"]["forms"] = [
        {"key": "F1", "entity": "ghost", "action": "nope", "roles": ["R9"]},
        {"key": "F1", "entity": "test_project"},
    ]
    docs["agents"]["agents"] = [
        {"key": "G1", "read_entities": ["ghost_entity"], "write_tools": ["delete_all"]},
        {"key": "G1", "read_entities": ["base_user"], "write_tools": ["update_ai_summary"]},
    ]
    docs["dictionaries"] = {"dictionaries": [
        {"code": "D1", "items": [{"code": "a"}, {"code": "a"}]},
    ]}
    docs["poka_yoke"] = {"poka_yoke": [{"key": "PK1", "entity": "ghost"}]}
    report = validate_pack_dir(write_pack(tmp_path / "pack", docs_overrides=docs))
    codes = error_codes(report)
    assert "FORM_INVALID" in codes
    assert "DUPLICATE_KEY" in codes
    assert "WRITE_TOOL_FORBIDDEN" in codes
    assert "AGENT_INVALID" in codes
    assert "INVALID_REFERENCE" in codes


def test_validate_counts_and_pack_checks(tmp_path):
    pack = write_pack(
        tmp_path / "pack",
        manifest_overrides={"counts": {"tables": 9, "roles": 2, "forms": 2,
                                       "automations": 1, "agents": 1, "dashboards": 1}},
    )
    report = validate_pack_dir(pack)
    assert "COUNT_MISMATCH" in error_codes(report)
    assert report["valid"] is False
    # actual counts still reported
    assert report["counts"]["tables"] == 2

    checked = write_pack(tmp_path / "pack_ok", pack_checks={"expected_counts": {
        "tables": 2, "roles": 2, "forms": 2, "automations": 1,
        "agents": 1, "dashboards": 1, "fields": 7,
    }})
    assert validate_pack_dir(checked)["valid"] is True

    bad_checks = write_pack(tmp_path / "pack_bad", pack_checks={"expected_counts": {"tables": 99}})
    report2 = validate_pack_dir(bad_checks)
    assert "CHECK_COUNT_MISMATCH" in error_codes(report2)


def test_validate_core_version_incompatible(tmp_path):
    pack = write_pack(tmp_path / "pack", manifest_overrides={"core_version": ">=2.0 <3.0"})
    report = validate_pack_dir(pack)
    assert report["valid"] is False
    assert "PACK_INCOMPATIBLE" in error_codes(report)


def test_validate_capability_missing_and_fallback(tmp_path):
    platforms = default_platforms()
    platforms["dingtalk"]["capabilities_required"] = platforms["dingtalk"]["capabilities_required"] + [
        "nonexistent.cap", "magic.fallback"]
    platforms["fallback_allow"] = platforms["fallback_allow"] + ["magic.fallback"]
    report = validate_pack_dir(write_pack(tmp_path / "pack", manifest_overrides={"platforms": platforms}))
    assert report["valid"] is False
    assert any(b["code"] == "PLATFORM_CAPABILITY_MISSING" and b["capability"] == "nonexistent.cap"
               for b in report["blockers"])
    assert not any(b["capability"] == "magic.fallback" for b in report["blockers"])
    entries = {c["capability"]: c for c in report["capabilities"] if c["platform"] == "dingtalk"}
    assert entries["magic.fallback"]["fallback"] is True
    assert entries["magic.fallback"]["level"] == "service_fallback"
    assert any(w["code"] == "PLATFORM_CAPABILITY_FALLBACK" for w in report["warnings"])

    # platform filter: pack without wecom config rejects wecom check
    platforms2 = default_platforms()
    platforms2.pop("wecom")
    report2 = validate_pack_dir(write_pack(tmp_path / "pack2", manifest_overrides={"platforms": platforms2}),
                                platform="wecom")
    assert report2["valid"] is False
    assert any(e["code"] == "PACK_INCOMPATIBLE" for e in report2["errors"])


def test_validate_db_capability_matrix_override(tmp_path):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, expire_on_commit=False)
    with Session() as db:
        db.add(PlatformCapability(platform="dingtalk", capability="table.create", level="native", detail={}))
        db.commit()
        report = validate_pack_dir(write_pack(tmp_path / "pack"), db=db, platform="dingtalk")
    assert report["valid"] is False
    missing = {b["capability"] for b in report["blockers"]}
    assert "form.view" in missing and "approval" in missing
    assert "table.create" not in missing
    engine.dispose()


def test_validate_signature(tmp_path):
    pack_dir = write_pack(tmp_path / "pack")
    checksum = load_pack_dir(pack_dir).checksum
    signature = hmac.new(b"secret-key", checksum.encode("ascii"), hashlib.sha256).hexdigest()
    edit_yaml(pack_dir / "manifest.yaml", lambda d: d.update({"signature": signature}))

    ok = validate_pack_dir(pack_dir, signature_key="secret-key")
    assert ok["valid"] is True, ok["errors"]
    assert "PACK_SIGNATURE_INVALID" not in error_codes(ok)

    bad = validate_pack_dir(pack_dir, signature_key="wrong-key")
    assert bad["valid"] is False
    assert "PACK_SIGNATURE_INVALID" in error_codes(bad)


def test_validate_never_raises_for_bad_dirs_and_files(tmp_path):
    missing = validate_pack_dir(tmp_path / "does_not_exist")
    assert missing["valid"] is False
    assert error_codes(missing) == {"PACK_LOAD_ERROR"}

    broken = write_pack(tmp_path / "broken")
    (broken / "entities.yaml").write_text("entities: [unclosed", encoding="utf-8")
    report = validate_pack_dir(broken)
    assert report["valid"] is False and "PACK_LOAD_ERROR" in error_codes(report)

    escaped = write_pack(tmp_path / "escaped", manifest_overrides={
        "entrypoints": {"entities": "../outside.yaml", "states": "states.yaml"}})
    assert "PACK_LOAD_ERROR" in error_codes(validate_pack_dir(escaped))

    gone = write_pack(tmp_path / "gone")
    (gone / "agents.yaml").unlink()
    assert "PACK_LOAD_ERROR" in error_codes(validate_pack_dir(gone))


def test_validate_rejects_invalid_cron_expression(tmp_path):
    docs = default_docs()
    docs["automations"] = {"automations": [
        {"key": "A1", "name": "bad cron",
         "trigger": {"type": "schedule", "cron": "0 0 9 * * ?", "entity": "test_project"},
         "actions": ["notify"], "notify_roles": ["R1"], "capabilities": ["robot.card"]},
    ]}
    path = write_pack(tmp_path / "pack-bad-cron", docs_overrides=docs)
    report = validate_pack_dir(path)
    assert not report["valid"]
    assert "AUTOMATION_INVALID" in error_codes(report)
