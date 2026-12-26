"""Regression tests for WeCom takeover fixes and shared PackEngine lock/health checks."""
from __future__ import annotations

import asyncio

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.adapters.registry import reset_adapters
from app.config import Settings
from app.db import Base
from app.errors import AppError, ErrorCode
from app.main import create_app
from app.models import (
    JobRunState, PackInstalledAsset, PackInstalledDefinition, PackOperationRecord,
    RuntimeAuditLog, Tenant, TenantPackBinding,
)
from app.v1 import wecom_template as wecom_template_module
from app.v1.pack.installer import PackEngine
from app.v1.wecom_template import WeComTemplateService
from test_manifest import write_pack
from test_wecom_template import (
    _create_tenant, _full_mapping, _login, _minimal_mapping, _publish, _takeover,
    _template, _validate,
)


@pytest.fixture
def settings(tmp_path):
    return Settings(
        database_url=f"sqlite:///{tmp_path}/wecom_template_regressions.db",
        adapter_mode="memory",
        secret_key="test-secret",
        bootstrap_admin_username="admin",
        bootstrap_admin_password="AdminPass123",
        app_env="test",
    )


@pytest.fixture
def app(settings):
    reset_adapters()
    return create_app(settings)


@pytest.fixture
def client(app):
    with TestClient(app) as c:
        yield c


def _run_takeover(client: TestClient, tid: int, mapping: dict, key: str) -> dict:
    status, body = _validate(client, tid, mapping)
    assert status == 200 and body["data"]["compatible"] is True, body
    resp = _takeover(
        client, tid, {"mapping": mapping, "confirm_token": body["data"]["confirm_token"]}, key=key,
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]


class _InspectAdapter:
    def __init__(self, inspect=None, error=None):
        self.inspect, self.error = inspect, error

    async def inspect_assets(self, ctx):
        if self.error is not None:
            raise self.error
        return self.inspect

    async def list_records(self, ctx, table_ref, query):
        raise RuntimeError("list_records unavailable")


def _matching_inspect() -> dict:
    return {
        "tables": {
            "tbl_proj": {"key": "test_project", "name": "test_test_project",
                         "fields": {k: {"key": k} for k in ("test_no", "title", "status", "owner")}},
            "tbl_item": {"key": "test_item", "name": "test_test_item",
                         "fields": {k: {"key": k} for k in ("item_no", "project_no", "kind")}},
        },
        "views": {"vw_tbl": {"key": "F1", "name": "新建项目"}},
        "forms": {"fm_tbl": {"key": "F1", "name": "新建项目"}},
    }


# ---------------------------------------------------------------- 1. superseded token


def test_old_confirm_token_superseded_by_newer_takeover(app, client, tmp_path):
    _login(client)
    _publish(client, write_pack(tmp_path / "pack"))
    tid = _create_tenant(client, "wc-supersede")["id"]
    tpl = _template(client, tid)
    old_map = _full_mapping(tpl, table_prefix="old")
    new_map = _full_mapping(tpl, table_prefix="new")

    s1, b1 = _validate(client, tid, old_map)
    assert s1 == 200 and b1["data"]["compatible"] is True
    old_token, old_preview_id = b1["data"]["confirm_token"], b1["data"]["operation_id"]
    s2, b2 = _validate(client, tid, new_map)
    assert s2 == 200 and b2["data"]["compatible"] is True
    new_token, new_preview_id = b2["data"]["confirm_token"], b2["data"]["operation_id"]

    ok = _takeover(client, tid, {"mapping": new_map, "confirm_token": new_token}, key="new-key")
    assert ok.status_code == 200, ok.text
    new_op_id = ok.json()["data"]["operation_id"]

    stale = _takeover(client, tid, {"mapping": old_map, "confirm_token": old_token}, key="old-key")
    assert stale.status_code == 409 and stale.json()["code"] == "PACK_CONFIRM_TOKEN_INVALID"
    stale_no_mapping = _takeover(client, tid, {"confirm_token": old_token}, key="old-key-2")
    assert stale_no_mapping.status_code == 409
    assert stale_no_mapping.json()["code"] == "PACK_CONFIRM_TOKEN_INVALID"

    with app.state.session_factory() as db:
        old_preview = db.get(PackOperationRecord, old_preview_id)
        new_preview = db.get(PackOperationRecord, new_preview_id)
        assert old_preview.status == "superseded"
        assert old_preview.preview_report["_superseded_at"]
        assert old_preview.preview_report["_superseded_by_preview_operation_id"] == new_preview_id
        assert old_preview.preview_report["_takeover_operation_id"] == new_op_id
        assert new_preview.status == "approved"
        assets = db.query(PackInstalledAsset).filter(PackInstalledAsset.tenant_id == tid).all()
        assert len(assets) == 11
        assert all(a.platform_ref["table_id"].startswith("new_")
                   for a in assets if a.asset_type == "table")
        assert all(a.platform_ref["field_id"].startswith("fld_new_")
                   for a in assets if a.asset_type == "field")
        assert db.query(PackOperationRecord).filter(
            PackOperationRecord.tenant_id == tid, PackOperationRecord.op_type == "wecom_takeover",
        ).count() == 1
        failed = db.query(RuntimeAuditLog).filter(
            RuntimeAuditLog.tenant_id == tid, RuntimeAuditLog.action == "tenant.wecom_template.takeover",
            RuntimeAuditLog.result == "failed",
        ).first()
        assert failed is not None and failed.reason == "PACK_CONFIRM_TOKEN_INVALID"


# ---------------------------------------------------------------- 2. atomic lock


def test_acquire_lock_atomic_across_sessions(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path}/lock.db", connect_args={"check_same_thread": False}, future=True,
    )
    Base.metadata.create_all(engine)
    Factory = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    try:
        with Factory() as setup:
            tenant = Tenant(
                tenant_code="lock-t1", name="Lock T1", platform="wecom",
                platform_tenant_key="corp-lock-t1", status="provisioning", timezone="Asia/Shanghai",
            )
            setup.add(tenant)
            setup.commit()
            tid = tenant.id
            setup.add(JobRunState(
                tenant_id=tid, job_key=f"pack:tenant:{tid}", run_id="seed-run", status="pending",
            ))
            setup.commit()

        s1, s2 = Factory(), Factory()
        try:
            stale = s2.query(JobRunState).filter(JobRunState.job_key == f"pack:tenant:{tid}").one()
            assert stale.lock_owner is None
            s2.commit()
            row1, owner1 = PackEngine(s1)._acquire_lock(tid)
            assert row1.lock_owner == owner1
            with pytest.raises(AppError) as ei:
                PackEngine(s2)._acquire_lock(tid)
            assert ei.value.code == ErrorCode.PACK_LOCK_TIMEOUT
            assert ei.value.status_code == 409
            s1.expire_all()
            row = s1.query(JobRunState).filter(JobRunState.job_key == f"pack:tenant:{tid}").one()
            assert row.id == row1.id and row.lock_owner == owner1 and row.status == "running"
            PackEngine(s1)._release_lock(row.id, owner1, "succeeded")

            row2, owner2 = PackEngine(s2)._acquire_lock(tid)
            assert row2.id == row1.id and row2.lock_owner == owner2 and owner2 != owner1
            PackEngine(s2)._release_lock(row2.id, owner2, "succeeded")
        finally:
            s1.close()
            s2.close()

        with Factory() as setup:
            tenant2 = Tenant(
                tenant_code="lock-t2", name="Lock T2", platform="wecom",
                platform_tenant_key="corp-lock-t2", status="provisioning", timezone="Asia/Shanghai",
            )
            setup.add(tenant2)
            setup.commit()
            tid2 = tenant2.id
        s3, s4 = Factory(), Factory()
        try:
            row3, owner3 = PackEngine(s3)._acquire_lock(tid2)
            assert row3.idempotency_key == f"lock:pack:tenant:{tid2}"
            with pytest.raises(AppError) as ei2:
                PackEngine(s4)._acquire_lock(tid2)
            assert ei2.value.code == ErrorCode.PACK_LOCK_TIMEOUT
            PackEngine(s3)._release_lock(row3.id, owner3, "succeeded")

            # drift/reconcile upserts reuse the same job_key row; locking still reuses it.
            with Factory() as drift:
                drift_row = drift.query(JobRunState).filter(
                    JobRunState.job_key == f"pack:tenant:{tid2}",
                ).one()
                drift_row.status = "succeeded"
                drift_row.lock_owner = None
                drift_row.lock_expires_at = None
                drift.commit()
            row4, owner4 = PackEngine(s4)._acquire_lock(tid2)
            assert row4.id == row3.id and row4.idempotency_key == row3.idempotency_key
            PackEngine(s4)._release_lock(row4.id, owner4, "succeeded")
        finally:
            s3.close()
            s4.close()
    finally:
        engine.dispose()


# ---------------------------------------------------------------- 3. lock exception handling


def test_takeover_flush_conflict_rolls_back_and_releases_lock(app, client, tmp_path, monkeypatch):
    _login(client)
    _publish(client, write_pack(tmp_path / "pack"))
    tid = _create_tenant(client, "wc-flush")["id"]
    tpl = _template(client, tid)
    mapping = _full_mapping(tpl)
    status, body = _validate(client, tid, mapping)
    assert status == 200 and body["data"]["compatible"] is True
    token, preview_id = body["data"]["confirm_token"], body["data"]["operation_id"]

    orig_flush = Session.flush
    orig_acquire = PackEngine._acquire_lock
    state = {"locked": False, "raised": False}

    def tracked_acquire(self, tenant_id):
        result = orig_acquire(self, tenant_id)
        state["locked"] = True
        return result

    with app.state.session_factory() as db:
        def flaky_flush(self, *args, **kwargs):
            if self is db and state["locked"] and not state["raised"]:
                state["raised"] = True
                raise IntegrityError("INSERT INTO erik_pack_operation_record", {}, Exception("dup"))
            return orig_flush(self, *args, **kwargs)

        monkeypatch.setattr(PackEngine, "_acquire_lock", tracked_acquire)
        monkeypatch.setattr(Session, "flush", flaky_flush)
        with pytest.raises(AppError) as ei:
            WeComTemplateService(db).takeover(tid, mapping, token, "flush-key", actor="admin")
        monkeypatch.setattr(Session, "flush", orig_flush)
        monkeypatch.setattr(PackEngine, "_acquire_lock", orig_acquire)
        assert ei.value.code == ErrorCode.CONFLICT and ei.value.status_code == 409
        assert state["raised"] is True
        assert db.query(PackInstalledAsset).filter(PackInstalledAsset.tenant_id == tid).count() == 0
        assert db.query(TenantPackBinding).filter(TenantPackBinding.tenant_id == tid).count() == 0
        assert db.query(PackOperationRecord).filter(
            PackOperationRecord.tenant_id == tid, PackOperationRecord.op_type == "wecom_takeover",
        ).count() == 0
        assert db.get(PackOperationRecord, preview_id).status == "previewed"
        lock = db.query(JobRunState).filter(JobRunState.job_key == f"pack:tenant:{tid}").one()
        assert lock.lock_owner is None and lock.status == "failed"
        audit = db.query(RuntimeAuditLog).filter(
            RuntimeAuditLog.tenant_id == tid, RuntimeAuditLog.action == "tenant.wecom_template.takeover",
            RuntimeAuditLog.result == "failed",
        ).order_by(RuntimeAuditLog.id.desc()).first()
        assert audit is not None and audit.reason == "CONFLICT"

    retry = _takeover(client, tid, {"mapping": mapping, "confirm_token": token}, key="flush-key-ok")
    assert retry.status_code == 200, retry.text
    assert retry.json()["data"]["assets"]["total"] == 11


def test_takeover_unexpected_error_audits_wraps_and_releases_lock(app, client, tmp_path, monkeypatch):
    _login(client)
    _publish(client, write_pack(tmp_path / "pack"))
    tid = _create_tenant(client, "wc-boom")["id"]
    tpl = _template(client, tid)
    mapping = _full_mapping(tpl)
    status, body = _validate(client, tid, mapping)
    assert status == 200 and body["data"]["compatible"] is True
    token, preview_id = body["data"]["confirm_token"], body["data"]["operation_id"]

    orig_cleanup = wecom_template_module.cleanup_stale_service_assets

    def boom(*args, **kwargs):
        raise RuntimeError("cleanup exploded")

    monkeypatch.setattr(wecom_template_module, "cleanup_stale_service_assets", boom)
    with app.state.session_factory() as db:
        with pytest.raises(AppError) as ei:
            WeComTemplateService(db).takeover(tid, mapping, token, "boom-key", actor="admin")
        assert ei.value.code == ErrorCode.INTERNAL_ERROR and ei.value.status_code == 500
        assert db.query(PackInstalledAsset).filter(PackInstalledAsset.tenant_id == tid).count() == 0
        assert db.query(TenantPackBinding).filter(TenantPackBinding.tenant_id == tid).count() == 0
        assert db.query(PackOperationRecord).filter(
            PackOperationRecord.tenant_id == tid, PackOperationRecord.op_type == "wecom_takeover",
        ).count() == 0
        assert db.get(PackOperationRecord, preview_id).status == "previewed"
        lock = db.query(JobRunState).filter(JobRunState.job_key == f"pack:tenant:{tid}").one()
        assert lock.lock_owner is None and lock.status == "failed"
        preview = db.get(PackOperationRecord, preview_id)
        assert not preview.preview_report.get("_consumed_at")
        failed = db.query(RuntimeAuditLog).filter(
            RuntimeAuditLog.tenant_id == tid, RuntimeAuditLog.action == "tenant.wecom_template.takeover",
            RuntimeAuditLog.result == "failed",
        ).order_by(RuntimeAuditLog.id.desc()).first()
        assert failed is not None and failed.reason == "INTERNAL_ERROR"
        assert failed.after_json["cause"] == "RuntimeError"
    monkeypatch.setattr(wecom_template_module, "cleanup_stale_service_assets", orig_cleanup)
    retry = _takeover(client, tid, {"mapping": mapping, "confirm_token": token}, key="boom-key-ok")
    assert retry.status_code == 200, retry.text
    assert retry.json()["data"]["assets"]["total"] == 11


# ---------------------------------------------------------------- 4. stale cleanup


def test_repeated_takeover_archives_stale_service_assets_and_definitions(app, client, tmp_path):
    _login(client)
    _publish(client, write_pack(tmp_path / "pack"))
    tid = _create_tenant(client, "wc-shrink")["id"]
    tpl = _template(client, tid)
    full = _full_mapping(tpl)
    first = _run_takeover(client, tid, full, "shrink-full")
    assert first["assets"]["total"] == 11 and first["definitions"] == {"forms": 1}

    minimal = _minimal_mapping(tpl, table_prefix="mini")
    second = _run_takeover(client, tid, minimal, "shrink-min")
    assert second["assets"] == {
        "created": 0, "updated": 9, "total": 9, "tables": 2, "fields": 7,
        "views": 0, "forms": 0, "base_tables": 0, "pack_tables": 2,
    }
    assert second["cleanup"] == {"archived_assets": 2, "deleted_definitions": 1}
    with app.state.session_factory() as db:
        assets = db.query(PackInstalledAsset).filter(PackInstalledAsset.tenant_id == tid).all()
        active = [a for a in assets if a.status == "active"]
        assert len(active) == 9
        assert all(a.asset_type in ("table", "field") for a in active)
        stale = {(a.asset_type, a.asset_key): a for a in assets if a.status != "active"}
        assert stale[("view", "F1")].status == "archived"
        assert stale[("form", "F1")].status == "archived"
        assert db.query(PackInstalledDefinition).filter(
            PackInstalledDefinition.tenant_id == tid,
        ).count() == 0

    # Same-pack archived service rows are revived on a later expansion; the form definition is recreated.
    expanded = _run_takeover(client, tid, full, "shrink-expand")
    assert expanded["assets"] == {
        "created": 0, "updated": 11, "total": 11, "tables": 2, "fields": 7,
        "views": 1, "forms": 1, "base_tables": 0, "pack_tables": 2,
    }
    assert expanded["cleanup"] == {"archived_assets": 0, "deleted_definitions": 0}
    with app.state.session_factory() as db:
        assets = db.query(PackInstalledAsset).filter(PackInstalledAsset.tenant_id == tid).all()
        assert len(assets) == 11 and all(a.status == "active" for a in assets)
        assert db.query(PackInstalledDefinition).filter(
            PackInstalledDefinition.tenant_id == tid,
        ).count() == 1
        lock = db.query(JobRunState).filter(JobRunState.job_key == f"pack:tenant:{tid}").one()
        assert lock.lock_owner is None


def test_inactive_non_service_or_other_pack_assets_still_conflict(app, client, tmp_path):
    _login(client)
    _publish(client, write_pack(tmp_path / "pack"))
    for suffix, version_suffix, meta in (
        ("non-service", "", {}),
        ("other-pack", ".old", {"managed_by": "service"}),
    ):
        tid = _create_tenant(client, f"wc-arch-{suffix}")["id"]
        tpl = _template(client, tid)
        pack_id = tpl["pack"]["pack_id"]
        version = tpl["pack"]["version"] + version_suffix
        with app.state.session_factory() as db:
            db.add(PackInstalledAsset(
                tenant_id=tid, pack_id=pack_id, pack_version=version, asset_type="table",
                asset_key="test_project", platform_ref={}, checksum=None, meta=meta, status="archived",
            ))
            db.commit()
        mapping = _minimal_mapping(tpl)
        status, body = _validate(client, tid, mapping)
        assert status == 200 and body["data"]["compatible"] is True
        resp = _takeover(
            client, tid, {"mapping": mapping, "confirm_token": body["data"]["confirm_token"]},
            key=f"arch-{suffix}",
        )
        assert resp.status_code == 409 and resp.json()["code"] == "CONFLICT"


# ---------------------------------------------------------------- 5/6. health + field inspection


def test_health_for_takeover_only_tenant_detects_inspection_failures(app, client, tmp_path):
    _login(client)
    _publish(client, write_pack(tmp_path / "pack"))
    tid = _create_tenant(client, "wc-health")["id"]
    mapping = _full_mapping(_template(client, tid))
    data = _run_takeover(client, tid, mapping, "health-key")
    op_id = data["operation_id"]

    with app.state.session_factory() as db:
        good = PackEngine(db, adapter_factory=lambda _p: _InspectAdapter(_matching_inspect()))
        health = asyncio.run(good.health(tid))
        assert health["ok"] is True and health["issues"] == []
        assert health["health"]["operation_id"] == op_id
        assert health["checked_assets"] == 11

        missing = PackEngine(
            db, adapter_factory=lambda _p: _InspectAdapter({"tables": {}, "views": {}, "forms": {}}),
        )
        h_missing = asyncio.run(missing.health(tid))
        assert h_missing["ok"] is False
        assert any(i["code"] == "ASSET_MISSING_ON_PLATFORM" for i in h_missing["issues"])

        failing = PackEngine(
            db, adapter_factory=lambda _p: _InspectAdapter(error=RuntimeError("inspect down")),
        )
        h_fail = asyncio.run(failing.health(tid))
        assert h_fail["ok"] is False
        assert any(i["code"] == "ADAPTER_INSPECTION_FAILED" for i in h_fail["issues"])


def test_health_for_takeover_tenant_without_forms_is_healthy(app, client, tmp_path):
    _login(client)
    _publish(client, write_pack(tmp_path / "pack"))
    tid = _create_tenant(client, "wc-health-min")["id"]
    mapping = _minimal_mapping(_template(client, tid), table_prefix="mini")
    data = _run_takeover(client, tid, mapping, "health-min-key")
    assert data["definitions"] == {"forms": 0}
    with app.state.session_factory() as db:
        engine = PackEngine(db, adapter_factory=lambda _p: _InspectAdapter(_matching_inspect()))
        health = asyncio.run(engine.health(tid))
        assert health["ok"] is True and health["issues"] == [], health["issues"]
        assert health["checked_assets"] == 9


def test_health_field_inspection_matches_by_field_id_or_name_not_template_key(app, client, tmp_path):
    _login(client)
    _publish(client, write_pack(tmp_path / "pack"))
    tid = _create_tenant(client, "wc-fieldid")["id"]
    tpl = _template(client, tid)
    mapping = _full_mapping(tpl)
    _run_takeover(client, tid, mapping, "fieldid-key")
    labels = {
        t["key"]: {f["key"]: f["label"] for f in t["fields"]}
        for t in tpl["tables"] if t["kind"] == "pack"
    }
    by_field_id = {
        "tables": {
            "tbl_proj": {
                "key": "snap_project", "name": "snapshot name",
                "fields": {
                    f"snap_{k}": {"field_id": f"fld_tbl_test_project_{k}", "key": f"snap_{k}"}
                    for k in labels["test_project"]
                },
            },
            "tbl_item": {
                "key": "snap_item", "name": "snapshot name",
                "fields": {
                    f"snap_{k}": {"field_id": f"fld_tbl_test_item_{k}", "key": f"snap_{k}"}
                    for k in labels["test_item"]
                },
            },
        },
        "views": {"vw_tbl": {"key": "snap_view"}},
        "forms": {"fm_tbl": {"key": "snap_form"}},
    }
    by_name = {
        "tables": {
            "tbl_proj": {
                "key": "snap_project", "name": "snapshot name",
                "fields": {
                    f"snap_{k}": {"field_id": f"other_{k}", "key": f"snap_{k}", "name": label}
                    for k, label in labels["test_project"].items()
                },
            },
            "tbl_item": {
                "key": "snap_item", "name": "snapshot name",
                "fields": {
                    f"snap_{k}": {"field_id": f"other_{k}", "key": f"snap_{k}", "name": label}
                    for k, label in labels["test_item"].items()
                },
            },
        },
        "views": {"vw_tbl": {"key": "snap_view"}},
        "forms": {"fm_tbl": {"key": "snap_form"}},
    }
    with app.state.session_factory() as db:
        for inspect in (by_field_id, by_name):
            engine = PackEngine(db, adapter_factory=lambda _p, ins=inspect: _InspectAdapter(ins))
            health = asyncio.run(engine.health(tid))
            assert health["ok"] is True, health["issues"]
            assert health["checked_assets"] == 11
