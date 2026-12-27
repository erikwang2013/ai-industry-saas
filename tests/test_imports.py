"""INIT7 initial import tests: template, dry-run, idempotent batch import, compensation, API, console."""
from __future__ import annotations

import json
import re
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401
from app.adapters.base import AdapterContext, PlatformError, QuerySpec, TableRef
from app.adapters.memory import MemoryAdapter
from app.adapters.registry import get_adapter, reset_adapters
from app.config import Settings
from app.db import Base
from app.errors import AppError, ErrorCode
from app.main import create_app
from app.models import (
    ConsoleUser, JobRunState, PackInstalledAsset, RuntimeAuditLog, Tenant, TenantPackBinding,
    UsageEvent,
)
from app.security import hash_password
from app.v1.pack.imports import ImportService
from app.v1.pack.installer import PackEngine
from app.v1.pack.registry import PackRegistryService
from test_manifest import default_docs, write_pack


def rich_docs() -> dict:
    docs = default_docs()
    entities = docs["entities"]["entities"]
    entities[0]["fields"].extend([
        {"key": "qty", "label": "数量", "type": "integer"},
        {"key": "price", "label": "金额", "type": "decimal"},
        {"key": "active", "label": "启用", "type": "boolean"},
        {"key": "due_date", "label": "截止日期", "type": "date"},
        {"key": "start_at", "label": "开始时间", "type": "datetime"},
        {"key": "parent_no", "label": "父项目", "type": "reference", "ref": "test_project.test_no"},
        {"key": "dict_kind", "label": "字典类型", "type": "enum", "options": ["a", "b"]},
        {"key": "ext_user", "label": "外部用户", "type": "reference", "ref": "base_user.user_id"},
        {"key": "supplier", "label": "供应商", "type": "reference", "ref": "base_partner_master.code"},
        {"key": "ext_bad_ref", "label": "缺失基础表引用", "type": "reference", "ref": "base_missing.code"},
    ])
    entities[1]["fields"].append(
        {"key": "owner_ref", "label": "外部负责人", "type": "reference", "ref": "base_user.user_id"}
    )
    return {"entities": {"entities": entities}}


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    session = Session()
    yield session
    session.close()
    engine.dispose()


class FailCreateAdapter(MemoryAdapter):
    """Fail or raise on the Nth import create_record call (request_id starts with 'import:')."""

    def __init__(self, *args, fail_at: int = 0, fail_delete: bool = False,
                 app_error: bool = False, **kwargs):
        super().__init__(*args, **kwargs)
        self.fail_at = fail_at
        self.fail_delete = fail_delete
        self.app_error = app_error
        self.import_create_calls = 0

    async def create_record(self, ctx, table_ref, data):
        if (ctx.request_id or "").startswith("import:"):
            self.import_create_calls += 1
            if self.fail_at and self.import_create_calls == self.fail_at:
                if self.app_error:
                    raise AppError(ErrorCode.TENANT_FROZEN, "injected app error", 423)
                raise PlatformError("PLATFORM_OPERATION_FAILED", "injected import failure",
                                    retryable=False, raw_status=500)
        return await super().create_record(ctx, table_ref, data)

    async def delete_record(self, ctx, table_ref, record_id):
        if self.fail_delete:
            raise PlatformError("PLATFORM_OPERATION_FAILED", "injected delete failure", raw_status=500)
        return await super().delete_record(ctx, table_ref, record_id)


class B12FailAdapter(MemoryAdapter):
    """Fail only B12 base_operation_log writes during import."""

    async def create_record(self, ctx, table_ref, data):
        if (ctx.request_id or "").startswith("import:") and getattr(table_ref, "key", None) == "base_operation_log":
            raise PlatformError("PLATFORM_OPERATION_FAILED", "injected b12 failure", raw_status=500)
        return await super().create_record(ctx, table_ref, data)


async def seed_installed(db, tmp_path, *, adapter=None, code="t1", docs=None, pack_id="TEST"):
    adapter = adapter or MemoryAdapter(platform="dingtalk")
    pack_dir = write_pack(
        tmp_path / f"pack-{code}-{uuid.uuid4().hex[:6]}", pack_id=pack_id,
        docs_overrides=docs or rich_docs(),
    )
    PackRegistryService(db).publish(pack_dir)
    tenant = Tenant(
        tenant_code=code, name=f"Tenant {code}", platform="dingtalk",
        platform_tenant_key=f"corp-{code}", status="provisioning", timezone="Asia/Shanghai",
    )
    db.add(tenant)
    db.commit()
    db.refresh(tenant)
    engine = PackEngine(db, adapter_factory=lambda platform: adapter)
    preview = await engine.preview(tenant.id, pack_id, "1.0.0", {}, actor="tester")
    result = await engine.install(
        tenant.id, pack_id, "1.0.0", {}, preview["confirm_token"],
        f"idem-{tenant.id}-{code}", "tester",
    )
    await engine.activate(tenant.id, result["operation_id"], "tester")
    return tenant, adapter


def table_ref(db, tenant_id: int, entity: str) -> TableRef:
    asset = (
        db.query(PackInstalledAsset)
        .filter_by(tenant_id=tenant_id, asset_type="table", asset_key=entity, status="active")
        .one()
    )
    ref = asset.platform_ref
    return TableRef(table_id=ref["table_id"], name=ref["name"], key=ref.get("key", entity))


async def all_records(db, adapter, tenant, entity="test_project"):
    ctx = AdapterContext(tenant_id=tenant.id, platform=tenant.platform)
    page = await adapter.list_records(ctx, table_ref(db, tenant.id, entity), QuerySpec(limit=1000))
    return page.items


async def add_record(db, adapter, tenant, entity, fields):
    ctx = AdapterContext(tenant_id=tenant.id, platform=tenant.platform, request_id="seed")
    return await adapter.create_record(ctx, table_ref(db, tenant.id, entity), fields)


def service(db, adapter):
    return ImportService(db, adapter_factory=lambda platform: adapter)


def audits(db, action):
    return db.query(RuntimeAuditLog).filter(RuntimeAuditLog.action == action).order_by(RuntimeAuditLog.id).all()


# ---------------------------------------------------------------- service: template & dry-run


async def test_template_json_csv_and_list_entities(db, tmp_path):
    tenant, adapter = await seed_installed(db, tmp_path)
    svc = service(db, adapter)

    entities = svc.list_entities(tenant.id)
    assert [e["key"] for e in entities] == ["test_project", "test_item"]
    project = entities[0]
    fields = {f["key"]: f for f in project["fields"]}
    assert fields["test_no"]["required"] and fields["test_no"]["unique"]
    assert fields["status"]["options"] == ["draft", "doing", "done"]
    assert fields["parent_no"]["ref"] == "test_project.test_no"
    assert "ext_user" in fields

    meta = svc.template(tenant.id, "test_project", "json")
    assert meta["entity"] == "test_project" and meta["main_object"] is True
    assert meta["columns"][0] == "test_no" and "ext_user" in meta["columns"]
    csv_text = svc.template(tenant.id, "test_project", "csv")
    lines = csv_text.splitlines()
    assert len(lines) == 1
    assert lines[0].split(",") == meta["columns"]

    with pytest.raises(AppError) as ei:
        svc.template(tenant.id, "nope")
    assert ei.value.code == ErrorCode.NOT_FOUND and ei.value.status_code == 404


def test_enum_options_fallback_to_dictionary_codes():
    opts = ImportService._field_options(
        {"key": "kind", "type": "enum", "meta": {"dict": "DICT1"}},
        {"DICT1": ["a", "b"]},
    )
    assert opts == ["a", "b"]
    assert ImportService._field_options(
        {"key": "kind", "type": "enum", "options": [{"value": "x", "label": "X"}]}, {}
    ) == ["x"]


async def test_dry_run_row_limit_and_batch_import_over_100(db, tmp_path):
    tenant, adapter = await seed_installed(db, tmp_path, code="batch")
    svc = service(db, adapter)
    too_many = [{"test_no": f"P-{i}"} for i in range(1001)]
    with pytest.raises(AppError) as ei:
        await svc.dry_run(tenant.id, "test_project", too_many)
    assert ei.value.code == ErrorCode.VALIDATION_ERROR and ei.value.status_code == 422
    with pytest.raises(AppError) as ei:
        await svc.dry_run(tenant.id, "test_project", [])
    assert ei.value.code == ErrorCode.VALIDATION_ERROR

    rows = [{"test_no": f"B-{i:03d}", "title": f"批量 {i}"} for i in range(105)]
    summary = await svc.import_rows(tenant.id, "test_project", rows, "idem-batch", "alice")
    assert summary["status"] == "succeeded" and summary["created"] == 105
    assert len(await all_records(db, adapter, tenant)) == 105


async def test_dry_run_valid_with_self_reference_and_warning(db, tmp_path):
    tenant, adapter = await seed_installed(db, tmp_path)
    await add_record(db, adapter, tenant, "base_user", {"user_id": "u-9", "name": "外部用户"})
    svc = service(db, adapter)
    rows = [
        {"test_no": "P-1", "title": "第一个", "status": "draft", "owner": "u1", "qty": "3",
         "price": "12.50", "active": "true", "due_date": "2026-01-02",
         "start_at": "2026-01-02T10:00:00", "parent_no": "P-2", "ext_user": "u-9",
         "dict_kind": "a"},
        {"test_no": "P-2", "status": "doing", "qty": 5, "price": 12.5, "active": False,
         "due_date": "2026-01-03", "start_at": "2026-01-03T11:00:00Z"},
    ]
    report = await svc.dry_run(tenant.id, "test_project", rows, actor="alice")
    assert report["valid"] is True
    assert report["total"] == 2 and report["valid_rows"] == 2 and report["errors"] == []
    assert [w["code"] for w in report["warnings"]] == ["REF_UNVERIFIED"]
    assert report["warnings"][0]["field"] == "ext_bad_ref"
    rows_audit = audits(db, "tenant.import.dry_run")
    assert len(rows_audit) == 1
    assert rows_audit[0].result == "ok" and rows_audit[0].actor_id == "alice"
    assert rows_audit[0].after_json == {"total": 2, "valid_rows": 2, "error_count": 0}

    report2 = await svc.dry_run(tenant.id, "test_project", rows[1:], actor="alice", persist_audit=False)
    assert report2["valid"] is True
    assert len(audits(db, "tenant.import.dry_run")) == 1


async def test_dry_run_error_codes(db, tmp_path):
    tenant, adapter = await seed_installed(db, tmp_path)
    await add_record(db, adapter, tenant, "test_project", {"test_no": "P-EXIST", "title": "已有"})
    svc = service(db, adapter)
    rows = [
        {"test_no": "", "title": "x", "status": "draft"},
        {"test_no": "P-3", "bogus": "1", "status": "nope", "qty": "abc", "price": "x",
         "active": "yes", "due_date": "2026/01/02", "start_at": "not-a-dt",
         "parent_no": "P-NONE", "owner": 1.5},
        {"test_no": "P-3"},
        {"test_no": "P-EXIST"},
    ]
    report = await svc.dry_run(tenant.id, "test_project", rows)
    assert report["valid"] is False
    assert report["total"] == 4 and report["valid_rows"] == 0
    got = {(e["row"], e["field"]): e["code"] for e in report["errors"]}
    assert got[(1, "test_no")] == "REQUIRED_MISSING"
    assert got[(2, "bogus")] == "UNKNOWN_FIELD"
    assert got[(2, "status")] == "INVALID_ENUM"
    for field in ("qty", "price", "active", "due_date", "start_at", "owner"):
        assert got[(2, field)] == "INVALID_TYPE"
    assert got[(2, "parent_no")] == "INVALID_REFERENCE"
    assert got[(3, "test_no")] == "DUPLICATE_VALUE"
    assert got[(4, "test_no")] == "DUPLICATE_VALUE"
    # enum with no options yet present as a string should be accepted
    ok = await svc.dry_run(tenant.id, "test_project", [{"test_no": "P-9", "dict_kind": "a"}])
    assert ok["valid"] is True


async def test_dry_run_reference_and_existing_unique_checks(db, tmp_path):
    tenant, adapter = await seed_installed(db, tmp_path)
    await add_record(db, adapter, tenant, "test_project", {"test_no": "P-EXIST", "title": "已有"})
    await add_record(db, adapter, tenant, "test_item", {"item_no": "I-EXIST"})
    svc = service(db, adapter)
    rows = [
        {"item_no": "I-1", "project_no": "P-EXIST", "kind": "a"},
        {"item_no": "I-2", "project_no": "P-NONE", "kind": "c"},
        {"item_no": "I-EXIST"},
    ]
    report = await svc.dry_run(tenant.id, "test_item", rows)
    assert report["valid"] is False
    got = {(e["row"], e["field"]): e["code"] for e in report["errors"]}
    assert got[(2, "project_no")] == "INVALID_REFERENCE"
    assert got[(2, "kind")] == "INVALID_ENUM"
    assert got[(3, "item_no")] == "DUPLICATE_VALUE"
    assert all(e["row"] != 1 for e in report["errors"])
    assert not any(w["field"] == "owner_ref" for w in report["warnings"])

    # self-reference within batch: new project parent_no pointing at another new project_no
    rep = await svc.dry_run(tenant.id, "test_project", [
        {"test_no": "P-NEW-1", "parent_no": "P-NEW-2"},
        {"test_no": "P-NEW-2"},
    ])
    assert rep["valid"] is True, rep["errors"]


async def test_base_table_reference_validated_and_missing_asset_warns(db, tmp_path):
    tenant, adapter = await seed_installed(db, tmp_path, code="baseref")
    await add_record(db, adapter, tenant, "base_partner_master", {
        "code": "SUP-1", "type": "供应商", "name": "供应商一",
    })
    svc = service(db, adapter)

    ok = await svc.dry_run(tenant.id, "test_project", [{"test_no": "P-1", "supplier": "SUP-1"}])
    assert ok["valid"] is True, ok["errors"]
    assert not any(w["field"] == "supplier" for w in ok["warnings"])

    bad = await svc.dry_run(tenant.id, "test_project", [{"test_no": "P-2", "supplier": "SUP-NONE"}])
    assert bad["valid"] is False
    assert [(e["field"], e["code"]) for e in bad["errors"]] == [("supplier", "INVALID_REFERENCE")]

    # malformed base_* ref (no ".field") only warns
    docs = rich_docs()
    docs["entities"]["entities"][0]["fields"].append(
        {"key": "bad_ref", "label": "格式错误", "type": "reference", "ref": "base_partner_master"}
    )
    tenant2, adapter2 = await seed_installed(db, tmp_path, code="badref", pack_id="TEST2", docs=docs)
    warned = await service(db, adapter2).dry_run(
        tenant2.id, "test_project", [{"test_no": "P-1", "bad_ref": "SUP-1"}],
    )
    assert warned["valid"] is True, warned["errors"]
    assert any(w["field"] == "bad_ref" and w["code"] == "REF_UNVERIFIED" for w in warned["warnings"])

    # missing base table asset (e.g. not installed) downgrades to REF_UNVERIFIED warning
    asset = db.query(PackInstalledAsset).filter_by(
        tenant_id=tenant.id, asset_type="table", asset_key="base_partner_master", status="active",
    ).one()
    db.delete(asset)
    db.commit()
    missing = await svc.dry_run(tenant.id, "test_project", [{"test_no": "P-3", "supplier": "SUP-NONE"}])
    assert missing["valid"] is True, missing["errors"]
    assert any(w["field"] == "supplier" and w["code"] == "REF_UNVERIFIED" for w in missing["warnings"])


async def test_existing_value_scan_paginates_and_caps(db, tmp_path, monkeypatch):
    import app.v1.pack.imports as imports_module

    tenant, adapter = await seed_installed(db, tmp_path, code="paged")
    for i in range(1, 6):
        await add_record(db, adapter, tenant, "test_project", {
            "test_no": f"P-{i}", "title": f"项目 {i}",
        })
    svc = service(db, adapter)
    monkeypatch.setattr(imports_module, "LIST_PAGE_SIZE", 2)

    # duplicate + reference both live on a later adapter page (5th record)
    report = await svc.dry_run(tenant.id, "test_project", [{"test_no": "P-5"}])
    assert [(e["field"], e["code"]) for e in report["errors"]] == [("test_no", "DUPLICATE_VALUE")]
    ref_report = await svc.dry_run(tenant.id, "test_item", [
        {"item_no": "I-1", "project_no": "P-5"},
        {"item_no": "I-2", "project_no": "P-NONE"},
    ])
    got = {(e["row"], e["field"]): e["code"] for e in ref_report["errors"]}
    assert got == {(2, "project_no"): "INVALID_REFERENCE"}

    # safety cap stops scanning and reports a truncation warning
    monkeypatch.setattr(imports_module, "LIST_SCAN_LIMIT", 3)
    capped = await svc.dry_run(tenant.id, "test_project", [{"test_no": "P-5"}])
    assert capped["valid"] is True
    assert any(w["code"] == "SCAN_TRUNCATED" for w in capped["warnings"])


# ---------------------------------------------------------------- service: import, idempotency, failures


async def test_import_success_idempotent_replay_and_conflict(db, tmp_path):
    tenant, adapter = await seed_installed(db, tmp_path)
    svc = service(db, adapter)
    rows = [
        {"test_no": "P-1", "title": "一", "status": "draft"},
        {"test_no": "P-2", "title": "二", "status": "doing"},
        {"test_no": "P-3", "title": "三", "status": "done"},
    ]
    summary = await svc.import_rows(tenant.id, "test_project", rows, "idem-1", "alice")
    assert summary["status"] == "succeeded" and summary["entity"] == "test_project"
    assert summary["total"] == 3 and summary["created"] == 3
    assert len(summary["record_ids"]) == 3 and summary["idempotency_key"] == "idem-1"
    records = await all_records(db, adapter, tenant)
    assert sorted(r.fields["test_no"] for r in records) == ["P-1", "P-2", "P-3"]

    job = db.query(JobRunState).filter_by(idempotency_key="idem-1").one()
    assert job.job_key == f"import:{tenant.id}:test_project"
    assert job.status == "succeeded" and job.payload_summary["created"] == 3
    assert job.payload_summary["record_ids"] == summary["record_ids"]

    b12 = await all_records(db, adapter, tenant, "base_operation_log")
    assert len(b12) == 1
    assert summary["b12_record_id"] == b12[0].id
    fields = b12[0].fields
    assert fields["actor_type"] == "human" and fields["actor_id"] == "alice"
    assert fields["platform"] == "dingtalk" and fields["terminal"] == "api"
    assert fields["action"] == "import" and fields["object_type"] == "test_project"
    assert fields["object_id"] == str(summary["job_id"])
    assert fields["before_json"] is None
    assert json.loads(fields["after_json"]) == {
        "entity": "test_project", "total": 3, "created": 3,
        "idempotency_key": "idem-1", "status": "succeeded",
    }
    assert fields["request_id"] == f"import:{summary['job_id']}"
    assert fields["pack_id"] == "TEST" and fields["pack_version"] == "1.0.0"
    assert fields["related_approval_id"] == "" and fields["business_no"] == ""
    assert fields["result"] == "success" and fields["reason"] is None
    assert fields["created_at"]

    replay = await svc.import_rows(tenant.id, "test_project", rows, "idem-1", "alice")
    assert replay == summary
    assert len(await all_records(db, adapter, tenant)) == 3
    assert len(await all_records(db, adapter, tenant, "base_operation_log")) == 1
    assert len(audits(db, "tenant.import")) == 1

    with pytest.raises(AppError) as ei:
        await svc.import_rows(tenant.id, "test_item", [{"item_no": "I-1"}], "idem-1", "alice")
    assert ei.value.code == ErrorCode.IDEMPOTENCY_CONFLICT and ei.value.status_code == 409
    assert await all_records(db, adapter, tenant, "test_item") == []

    with pytest.raises(AppError) as ei:
        await svc.import_rows(tenant.id, "test_project", rows, "   ", "alice")
    assert ei.value.code == ErrorCode.VALIDATION_ERROR and ei.value.status_code == 422


async def test_import_validation_failure_no_writes_and_replay(db, tmp_path):
    tenant, adapter = await seed_installed(db, tmp_path)
    svc = service(db, adapter)
    rows = [{"test_no": "", "title": "缺编号"}, {"test_no": "P-OK", "status": "bad"}]
    with pytest.raises(AppError) as ei:
        await svc.import_rows(tenant.id, "test_project", rows, "idem-bad", "alice")
    exc = ei.value
    assert exc.code == ErrorCode.VALIDATION_ERROR and exc.status_code == 422
    assert exc.details["job_id"] and exc.details["error_count"] == 2
    assert {e["code"] for e in exc.details["errors"]} == {"REQUIRED_MISSING", "INVALID_ENUM"}
    assert await all_records(db, adapter, tenant) == []

    job = db.query(JobRunState).filter_by(idempotency_key="idem-bad").one()
    assert job.status == "failed"
    assert job.payload_summary["status"] == "failed"
    assert len(job.payload_summary["errors"]) == 2
    failed_audits = audits(db, "tenant.import")
    assert len(failed_audits) == 1 and failed_audits[0].result == "failed"
    assert failed_audits[0].reason == ErrorCode.VALIDATION_ERROR
    b12 = await all_records(db, adapter, tenant, "base_operation_log")
    assert len(b12) == 1
    bfields = b12[0].fields
    assert bfields["result"] == "failed" and bfields["object_id"] == str(exc.details["job_id"])
    assert bfields["request_id"] == f"import:{exc.details['job_id']}"
    assert ErrorCode.VALIDATION_ERROR in bfields["reason"]
    b_after = json.loads(bfields["after_json"])
    assert b_after["status"] == "failed" and b_after["error_count"] == 2
    assert len(b_after["errors"]) == 2

    replay = await svc.import_rows(tenant.id, "test_project", rows, "idem-bad", "alice")
    assert replay["status"] == "failed" and replay["job_id"] == exc.details["job_id"]
    assert len(replay["errors"]) == 2
    assert db.query(JobRunState).filter_by(idempotency_key="idem-bad").count() == 1
    assert len(audits(db, "tenant.import")) == 1
    assert len(await all_records(db, adapter, tenant, "base_operation_log")) == 1
    assert await all_records(db, adapter, tenant) == []

    with pytest.raises(AppError) as ei2:
        await svc.import_rows(tenant.id, "test_item", [{"item_no": "I-1"}], "idem-bad", "alice")
    assert ei2.value.code == ErrorCode.IDEMPOTENCY_CONFLICT


async def test_import_frozen_tenant_and_binding(db, tmp_path):
    tenant, adapter = await seed_installed(db, tmp_path)
    svc = service(db, adapter)
    tenant.status = "frozen"
    db.commit()
    with pytest.raises(AppError) as ei:
        await svc.dry_run(tenant.id, "test_project", [{"test_no": "P-1"}])
    assert ei.value.code == ErrorCode.TENANT_FROZEN and ei.value.status_code == 423
    with pytest.raises(AppError) as ei:
        await svc.import_rows(tenant.id, "test_project", [{"test_no": "P-1"}], "idem-frozen", "alice")
    assert ei.value.code == ErrorCode.TENANT_FROZEN and ei.value.status_code == 423
    assert db.query(JobRunState).filter(JobRunState.job_key.like("import:%")).count() == 0

    tenant.status = "active"
    binding = db.query(TenantPackBinding).filter_by(tenant_id=tenant.id).one()
    for status in ("frozen", "switching"):
        binding.binding_status = status
        db.commit()
        with pytest.raises(AppError) as ei:
            await svc.import_rows(tenant.id, "test_project", [{"test_no": "P-1"}], f"idem-{status}", "a")
        assert ei.value.code == ErrorCode.TENANT_FROZEN and ei.value.status_code == 423
    assert db.query(JobRunState).filter(JobRunState.job_key.like("import:%")).count() == 0
    assert await all_records(db, adapter, tenant) == []


async def test_import_failure_compensates_and_retry_succeeds(db, tmp_path):
    adapter = FailCreateAdapter(platform="dingtalk", fail_at=3)
    tenant, _ = await seed_installed(db, tmp_path, adapter=adapter)
    svc = service(db, adapter)
    rows = [
        {"test_no": "P-1", "title": "一"},
        {"test_no": "P-2", "title": "二"},
        {"test_no": "P-3", "title": "三"},
    ]
    with pytest.raises(AppError) as ei:
        await svc.import_rows(tenant.id, "test_project", rows, "idem-fail", "alice")
    exc = ei.value
    assert exc.code == ErrorCode.PLATFORM_OPERATION_FAILED and exc.status_code == 502
    assert exc.details["created"] == 2 and exc.details["compensated"] == 2
    assert exc.details["orphans"] == [] and exc.details["job_id"]
    assert "导入失败" in exc.message
    assert await all_records(db, adapter, tenant) == []

    job = db.query(JobRunState).filter_by(idempotency_key="idem-fail").one()
    assert job.status == "failed"
    assert job.payload_summary["created"] == 2 and job.payload_summary["compensated"] == 2
    assert job.payload_summary["orphans"] == []
    failed = audits(db, "tenant.import")
    assert len(failed) == 1 and failed[0].result == "failed"
    assert failed[0].after_json["compensated"] == 2
    b12 = await all_records(db, adapter, tenant, "base_operation_log")
    assert len(b12) == 1
    assert b12[0].fields["result"] == "failed"
    assert json.loads(b12[0].fields["after_json"])["compensated"] == 2

    replay = await svc.import_rows(tenant.id, "test_project", rows, "idem-fail", "alice")
    assert replay["status"] == "failed" and replay["created"] == 2
    assert await all_records(db, adapter, tenant) == []
    assert len(await all_records(db, adapter, tenant, "base_operation_log")) == 1

    retry = await svc.import_rows(tenant.id, "test_project", rows, "idem-fail-2", "alice")
    assert retry["status"] == "succeeded" and retry["created"] == 3
    assert sorted(r.fields["test_no"] for r in await all_records(db, adapter, tenant)) == [
        "P-1", "P-2", "P-3"]
    b12 = await all_records(db, adapter, tenant, "base_operation_log")
    assert [r.fields["result"] for r in b12] == ["failed", "success"]
    assert len(audits(db, "tenant.import")) == 2


async def test_import_failure_orphans_and_app_error_code_preserved(db, tmp_path):
    adapter = FailCreateAdapter(platform="dingtalk", fail_at=2, fail_delete=True)
    tenant, _ = await seed_installed(db, tmp_path, adapter=adapter)
    svc = service(db, adapter)
    rows = [{"test_no": "P-1"}, {"test_no": "P-2"}, {"test_no": "P-3"}]
    with pytest.raises(AppError) as ei:
        await svc.import_rows(tenant.id, "test_project", rows, "idem-orphan", "alice")
    exc = ei.value
    assert exc.code == ErrorCode.PLATFORM_OPERATION_FAILED and exc.status_code == 502
    assert exc.details["created"] == 1 and exc.details["compensated"] == 0
    assert len(exc.details["orphans"]) == 1
    orphan_id = exc.details["orphans"][0]["record_id"]
    job = db.query(JobRunState).filter_by(idempotency_key="idem-orphan").one()
    assert job.status == "failed" and job.payload_summary["orphans"][0]["record_id"] == orphan_id
    leftover = await all_records(db, adapter, tenant)
    assert [r.id for r in leftover] == [orphan_id]
    b12 = await all_records(db, adapter, tenant, "base_operation_log")
    assert len(b12) == 1 and b12[0].fields["result"] == "failed"
    assert json.loads(b12[0].fields["after_json"])["orphans"][0]["record_id"] == orphan_id

    # An AppError raised by the adapter keeps its own code/status
    adapter2 = FailCreateAdapter(platform="dingtalk", fail_at=1, app_error=True)
    tenant2, _ = await seed_installed(db, tmp_path, adapter=adapter2, code="t2")
    svc2 = service(db, adapter2)
    with pytest.raises(AppError) as ei2:
        await svc2.import_rows(tenant2.id, "test_project", rows, "idem-app", "alice")
    assert ei2.value.code == ErrorCode.TENANT_FROZEN and ei2.value.status_code == 423
    assert ei2.value.details["created"] == 0 and ei2.value.details["compensated"] == 0
    assert ei2.value.message.startswith("导入失败:")
    assert await all_records(db, adapter2, tenant2) == []
    b12_2 = await all_records(db, adapter2, tenant2, "base_operation_log")
    assert len(b12_2) == 1
    assert b12_2[0].fields["result"] == "failed"
    assert json.loads(b12_2[0].fields["after_json"])["error_code"] == ErrorCode.TENANT_FROZEN


async def test_import_b12_best_effort_missing_and_failing(db, tmp_path):
    # Missing base_operation_log asset: import still succeeds with a warning.
    tenant, adapter = await seed_installed(db, tmp_path, code="b12miss")
    asset = db.query(PackInstalledAsset).filter_by(
        tenant_id=tenant.id, asset_type="table", asset_key="base_operation_log", status="active",
    ).one()
    db.delete(asset)
    db.commit()
    svc = service(db, adapter)
    summary = await svc.import_rows(
        tenant.id, "test_project", [{"test_no": "P-1"}], "idem-b12-miss", "alice",
    )
    assert summary["status"] == "succeeded" and summary["created"] == 1
    assert "b12_record_id" not in summary
    assert any("B12" in w for w in summary["warnings"])
    assert len(audits(db, "tenant.import")) == 1

    # Failure path still raises the original validation error despite missing B12.
    with pytest.raises(AppError) as ei:
        await svc.import_rows(tenant.id, "test_project", [{"test_no": ""}], "idem-b12-miss-bad", "alice")
    assert ei.value.code == ErrorCode.VALIDATION_ERROR
    failed_job = db.query(JobRunState).filter_by(idempotency_key="idem-b12-miss-bad").one()
    assert any("B12" in w for w in failed_job.payload_summary["warnings"])

    # Adapter rejects B12 write: success is unaffected, failures keep their own error.
    adapter2 = B12FailAdapter(platform="dingtalk")
    tenant2, _ = await seed_installed(db, tmp_path, adapter=adapter2, code="b12fail")
    svc2 = service(db, adapter2)
    summary2 = await svc2.import_rows(
        tenant2.id, "test_project", [{"test_no": "P-1"}], "idem-b12-fail", "bob",
    )
    assert summary2["status"] == "succeeded" and summary2["created"] == 1
    assert any("injected b12 failure" in w for w in summary2["warnings"])
    with pytest.raises(AppError) as ei2:
        await svc2.import_rows(
            tenant2.id, "test_project", [{"test_no": "P-1"}], "idem-b12-fail-bad", "bob",
        )
    assert ei2.value.code == ErrorCode.VALIDATION_ERROR
    assert len(audits(db, "tenant.import")) == 4


# ---------------------------------------------------------------- API tests


@pytest.fixture
def api_settings(tmp_path):
    return Settings(
        database_url=f"sqlite:///{tmp_path}/imports.db",
        adapter_mode="memory",
        secret_key="test-secret",
        bootstrap_admin_username="admin",
        bootstrap_admin_password="AdminPass123",
        app_env="test",
    )


@pytest.fixture
def api_app(api_settings):
    reset_adapters()
    return create_app(api_settings)


@pytest.fixture
def api_client(api_app):
    with TestClient(api_app) as c:
        yield c


def _api_login(client: TestClient, username: str = "admin", password: str = "AdminPass123") -> None:
    resp = client.post("/admin/api/v1/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text


def _create_tenant(client: TestClient, code: str, owner: bool = False) -> dict:
    payload = {
        "tenant_code": code, "name": f"租户 {code}", "platform": "dingtalk",
        "platform_tenant_key": f"corp-{code}",
    }
    if owner:
        payload.update(owner_username=f"owner-{code}", owner_password="OwnerPass123", owner_name="Owner")
    resp = client.post("/admin/api/v1/tenants", json=payload)
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]


def _publish(client: TestClient, pack_dir) -> dict:
    resp = client.post("/admin/api/v1/packs/publish", json={"pack_dir": str(pack_dir)})
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]


def _install(client: TestClient, tenant_id: int, pack_id: str, version: str) -> None:
    preview = client.post(f"/admin/api/v1/tenants/{tenant_id}/pack-preview", json={
        "pack_id": pack_id, "version": version,
    })
    assert preview.status_code == 200, preview.text
    data = preview.json()["data"]
    install = client.post(
        f"/admin/api/v1/tenants/{tenant_id}/pack-install",
        json={"pack_id": pack_id, "version": version, "confirm_token": data["confirm_token"]},
        headers={"Idempotency-Key": f"install-{tenant_id}-{pack_id}-{version}"},
    )
    assert install.status_code == 200, install.text
    op_id = install.json()["data"].get("operation_id") or install.json()["data"].get("id")
    activate = client.post(f"/admin/api/v1/tenants/{tenant_id}/activate", json={"operation_id": op_id})
    assert activate.status_code == 200, activate.text


def _add_tenant_user(app, tenant_id: int, username: str, role: str, password: str) -> None:
    with app.state.session_factory() as db:
        db.add(ConsoleUser(
            tenant_id=tenant_id, username=username, name=username, role=role,
            password_hash=hash_password(password), must_change_password=False, status="active",
        ))
        db.commit()


def _api_setup(api_client, api_app, tmp_path, code="imp"):
    _api_login(api_client)
    _publish(api_client, write_pack(tmp_path / f"pack-{code}", docs_overrides=rich_docs()))
    tenant = _create_tenant(api_client, code, owner=True)
    _install(api_client, tenant["id"], "TEST", "1.0.0")
    return tenant


def test_import_api_template_dry_run_import_and_isolation(api_app, api_client, tmp_path):
    tenant = _api_setup(api_client, api_app, tmp_path)
    tid = tenant["id"]
    base = f"/admin/api/v1/tenants/{tid}/import"

    meta = api_client.get(f"{base}/template/test_project")
    assert meta.status_code == 200, meta.text
    assert meta.json()["data"]["entity"] == "test_project"
    assert "test_no" in meta.json()["data"]["columns"]

    csv_resp = api_client.get(f"{base}/template/test_project?format=csv")
    assert csv_resp.status_code == 200
    assert csv_resp.headers["content-type"].startswith("text/csv")
    assert 'filename="test_project_import_template.csv"' in csv_resp.headers["content-disposition"]
    assert len(csv_resp.text.splitlines()) == 1

    assert api_client.get(f"{base}/template/nope").status_code == 404

    dry = api_client.post(f"{base}/dry-run", json={
        "entity": "test_project",
        "rows": [{"test_no": "TP-1", "title": "ok"}, {"test_no": ""}],
    })
    assert dry.status_code == 200, dry.text
    report = dry.json()["data"]
    assert report["valid"] is False and report["errors"][0]["code"] == "REQUIRED_MISSING"
    with api_app.state.session_factory() as db:
        row = db.query(RuntimeAuditLog).filter_by(action="tenant.import.dry_run").one()
        assert row.result == "failed" and row.actor_id == "admin"
        assert row.object_id == f"{tid}:test_project"

    rows = [{"test_no": "TP-1", "title": "导入一"}, {"test_no": "TP-2", "title": "导入二"}]
    first = api_client.post(f"{base}", json={
        "entity": "test_project", "rows": rows, "idempotency_key": "api-key-1",
    })
    assert first.status_code == 200, first.text
    summary = first.json()["data"]
    assert summary["status"] == "succeeded" and summary["created"] == 2
    replay = api_client.post(f"{base}", json={
        "entity": "test_project", "rows": rows, "idempotency_key": "api-key-1",
    })
    assert replay.status_code == 200
    assert replay.json()["data"]["job_id"] == summary["job_id"]
    assert replay.json()["data"]["record_ids"] == summary["record_ids"]

    header_import = api_client.post(
        f"{base}", json={"entity": "test_project", "rows": [{"test_no": "TP-3"}]},
        headers={"Idempotency-Key": "api-key-2"},
    )
    assert header_import.status_code == 200
    assert header_import.json()["data"]["created"] == 1

    missing_key = api_client.post(f"{base}", json={"entity": "test_project", "rows": rows})
    assert missing_key.status_code == 422 and missing_key.json()["code"] == "VALIDATION_ERROR"

    bad = api_client.post(f"{base}", json={
        "entity": "test_project", "rows": [{"test_no": "TP-OK", "status": "nope"}],
        "idempotency_key": "api-key-bad",
    })
    assert bad.status_code == 422 and bad.json()["code"] == "VALIDATION_ERROR"
    assert bad.json()["data"]["errors"][0]["code"] == "INVALID_ENUM"

    adapter = get_adapter("dingtalk")
    ctx = AdapterContext(tenant_id=tid, platform="dingtalk")
    with api_app.state.session_factory() as db:
        tref = table_ref(db, tid, "test_project")
        page = asyncio_run(adapter.list_records(ctx, tref, QuerySpec(limit=100)))
        assert sorted(r.fields["test_no"] for r in page.items) == ["TP-1", "TP-2", "TP-3"]
        log_tref = table_ref(db, tid, "base_operation_log")
        log_page = asyncio_run(adapter.list_records(ctx, log_tref, QuerySpec(limit=100)))
        assert [r.fields["result"] for r in log_page.items] == ["success", "success", "failed"]
        assert all(r.fields["terminal"] == "api" for r in log_page.items)
        import_rows_audit = db.query(RuntimeAuditLog).filter_by(action="tenant.import").all()
        assert len(import_rows_audit) == 3
        usage = db.query(UsageEvent).filter_by(tenant_id=tid, metric="platform_writes").all()
        assert sorted(u.quantity for u in usage) == [1, 2]
        assert {u.idempotency_key for u in usage} == {
            f"import:{tid}:api-key-1", f"import:{tid}:api-key-2",
        }

    # tenant_owner can access own tenant, other tenant -> 403, anonymous -> 401
    with TestClient(api_app) as anon:
        assert anon.get(f"{base}/template/test_project").status_code == 401
    other = _create_tenant(api_client, "other")
    _install(api_client, other["id"], "TEST", "1.0.0")
    with TestClient(api_app) as owner:
        _api_login(owner, "owner-imp", "OwnerPass123")
        own = owner.get(f"{base}/template/test_project")
        assert own.status_code == 200, own.text
        other_base = f"/admin/api/v1/tenants/{other['id']}/import"
        assert owner.get(f"{other_base}/template/test_project").status_code == 403
        assert owner.post(f"{other_base}/dry-run", json={
            "entity": "test_project", "rows": [{"test_no": "X"}]}).status_code == 403
        assert owner.post(f"{other_base}", json={
            "entity": "test_project", "rows": [{"test_no": "X"}],
            "idempotency_key": "owner-cross"}).status_code == 403


def asyncio_run(coro):
    import asyncio

    return asyncio.run(coro)


def test_import_quota_meters_success_blocks_overage_and_allows_replay(api_app, api_client, tmp_path):
    tenant = _api_setup(api_client, api_app, tmp_path, code="qimp")
    tid = tenant["id"]
    plan = api_client.post("/admin/api/v1/billing/plans", json={
        "code": "imp-tiny", "name": "导入微型", "limits": {"platform_writes": 2},
    })
    assert plan.status_code == 200, plan.text
    sub = api_client.post(f"/admin/api/v1/billing/tenants/{tid}/subscription", json={
        "plan_code": "imp-tiny", "status": "active",
    })
    assert sub.status_code == 200, sub.text
    base = f"/admin/api/v1/tenants/{tid}/import"
    rows = [{"test_no": "Q-1", "title": "a"}, {"test_no": "Q-2", "title": "b"}]
    first = api_client.post(base, json={
        "entity": "test_project", "rows": rows, "idempotency_key": "q-key",
    })
    assert first.status_code == 200, first.text
    replay = api_client.post(base, json={
        "entity": "test_project", "rows": rows, "idempotency_key": "q-key",
    })
    assert replay.status_code == 200, replay.text
    assert replay.json()["data"]["job_id"] == first.json()["data"]["job_id"]
    more = api_client.post(base, json={
        "entity": "test_project", "rows": [{"test_no": "Q-3", "title": "c"}],
        "idempotency_key": "q-key-2",
    })
    assert more.status_code == 429 and more.json()["code"] == ErrorCode.QUOTA_EXCEEDED
    with api_app.state.session_factory() as db:
        usage = db.query(UsageEvent).filter_by(tenant_id=tid, metric="platform_writes").all()
        assert [u.quantity for u in usage] == [2]
        assert usage[0].idempotency_key == f"import:{tid}:q-key"


# ---------------------------------------------------------------- Console tests


def test_console_import_flow_and_errors(api_app, api_client, tmp_path):
    tenant = _api_setup(api_client, api_app, tmp_path, code="con")
    tid = tenant["id"]

    with TestClient(api_app) as anon:
        resp = anon.get(f"/console/tenants/{tid}/import", follow_redirects=False)
        assert resp.status_code == 303 and resp.headers["location"] == "/console/login"

    with TestClient(api_app) as console:
        login = console.post(
            "/console/login", data={"username": "admin", "password": "AdminPass123"},
            follow_redirects=False,
        )
        assert login.status_code == 303 and login.headers["location"] == "/console/"

        page = console.get(f"/console/tenants/{tid}/import")
        assert page.status_code == 200
        assert "初始数据导入" in page.text and "test_project" in page.text
        match = re.search(r'name="idempotency_key" value="([0-9a-f]+)"', page.text)
        assert match, page.text[:500]
        idem = match.group(1)

        selected = console.get(f"/console/tenants/{tid}/import?entity=test_item")
        assert selected.status_code == 200 and "owner_ref" in selected.text

        csv_text = "test_no,title,status\nTP-C1,控制台项目,draft\nTP-C1,重复,draft\n"
        dry = console.post(
            f"/console/tenants/{tid}/import/dry-run",
            data={"entity": "test_project", "rows_text": csv_text},
        )
        assert dry.status_code == 200
        assert "校验报告" in dry.text and "DUPLICATE_VALUE" in dry.text
        assert "TP-C1,控制台项目,draft" in dry.text

        ls_text = '[{"test_no": "TP-C2", "title": "JSON项目", "status": "doing"}]'
        dry_ok = console.post(
            f"/console/tenants/{tid}/import/dry-run",
            data={"entity": "test_project", "rows_text": ls_text},
        )
        assert dry_ok.status_code == 200 and "校验通过" in dry_ok.text

        bad_json = console.post(
            f"/console/tenants/{tid}/import/dry-run",
            data={"entity": "test_project", "rows_text": "[{bad"},
        )
        assert bad_json.status_code == 200 and "JSON 解析失败" in bad_json.text

        with api_app.state.session_factory() as db:
            rows = db.query(RuntimeAuditLog).filter_by(
                action="tenant.import.dry_run").order_by(RuntimeAuditLog.id).all()
            assert [r.result for r in rows] == ["failed", "ok"]

        rows_csv = "test_no,title,status\nTP-C3,导入一,draft\nTP-C4,导入二,doing\n"
        submitted = console.post(
            f"/console/tenants/{tid}/import",
            data={"entity": "test_project", "rows_text": rows_csv, "idempotency_key": idem},
            follow_redirects=False,
        )
        assert submitted.status_code == 303
        assert f"/console/tenants/{tid}/import?" in submitted.headers["location"]
        assert "imported=2" in submitted.headers["location"]
        done = console.get(submitted.headers["location"])
        assert done.status_code == 200 and "成功导入 2 条记录" in done.text

        resubmit = console.post(
            f"/console/tenants/{tid}/import",
            data={"entity": "test_project", "rows_text": rows_csv, "idempotency_key": idem},
            follow_redirects=False,
        )
        assert resubmit.status_code == 303 and "imported=2" in resubmit.headers["location"]

        adapter = get_adapter("dingtalk")
        with api_app.state.session_factory() as db:
            tref = table_ref(db, tid, "test_project")
            page = asyncio_run(adapter.list_records(
                AdapterContext(tenant_id=tid, platform="dingtalk"), tref, QuerySpec(limit=100),
            ))
            assert sorted(r.fields["test_no"] for r in page.items) == ["TP-C3", "TP-C4"]
            log_tref = table_ref(db, tid, "base_operation_log")
            log_page = asyncio_run(adapter.list_records(
                AdapterContext(tenant_id=tid, platform="dingtalk"), log_tref, QuerySpec(limit=100),
            ))
            assert [r.fields["terminal"] for r in log_page.items] == ["console"]
            assert [r.fields["result"] for r in log_page.items] == ["success"]

        bad_import = console.post(
            f"/console/tenants/{tid}/import",
            data={"entity": "test_project", "rows_text": "test_no,title\n,缺编号\n",
                  "idempotency_key": "console-bad"},
            follow_redirects=False,
        )
        assert bad_import.status_code == 303 and "error=" in bad_import.headers["location"]
        shown = console.get(bad_import.headers["location"])
        assert shown.status_code == 200 and "导入校验失败" in shown.text

        empty_import = console.post(
            f"/console/tenants/{tid}/import",
            data={"entity": "test_project", "rows_text": "  ", "idempotency_key": "console-empty"},
            follow_redirects=False,
        )
        assert empty_import.status_code == 303 and "error=" in empty_import.headers["location"]

        with api_app.state.session_factory() as db:
            log_tref = table_ref(db, tid, "base_operation_log")
            log_page = asyncio_run(adapter.list_records(
                AdapterContext(tenant_id=tid, platform="dingtalk"), log_tref, QuerySpec(limit=100),
            ))
            assert [r.fields["terminal"] for r in log_page.items] == ["console", "console"]
            assert [r.fields["result"] for r in log_page.items] == ["success", "failed"]

    _add_tenant_user(api_app, tenant["id"], "other-owner", "tenant_owner", "OwnerPass123")
    other = _create_tenant(api_client, "con2")
    _install(api_client, other["id"], "TEST", "1.0.0")
    _add_tenant_user(api_app, other["id"], "foreign", "tenant_owner", "OwnerPass123")
    with TestClient(api_app) as foreign:
        login = foreign.post(
            "/console/login", data={"username": "foreign", "password": "OwnerPass123"},
            follow_redirects=False,
        )
        assert login.status_code == 303
        denied = foreign.get(f"/console/tenants/{tid}/import", follow_redirects=False)
        assert denied.status_code == 303 and denied.headers["location"].startswith("/console/tenants?error=")
        denied_post = foreign.post(
            f"/console/tenants/{tid}/import/dry-run",
            data={"entity": "test_project", "rows_text": "test_no\nX\n"},
            follow_redirects=False,
        )
        assert denied_post.status_code == 303
