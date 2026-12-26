"""WeCom template takeover, permissions, idempotency and failure isolation tests."""
from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from app.adapters.registry import reset_adapters
from app.config import Settings
from app.db import utcnow
from app.main import create_app
from app.models import (
    JobRunState, PackInstalledAsset, PackInstalledDefinition, PackOperationRecord,
    PlatformCapability, RuntimeAuditLog, Tenant, TenantPackBinding,
)
from app.v1.pack.drift import DriftService
from app.v1.pack.installer import PackEngine, _sha
from test_wecom_template import (
    _add_user, _create_tenant, _full_mapping, _login, _minimal_mapping, _publish,
    _takeover, _template, _validate,
)
from test_manifest import write_pack


@pytest.fixture
def settings(tmp_path):
    return Settings(
        database_url=f"sqlite:///{tmp_path}/wecom_template_takeover.db",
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


# ---------------------------------------------------------------- takeover


class _FakeWeComAdapter:
    def __init__(self, caps: dict[str, str], inspect: dict):
        self.caps, self.inspect = caps, inspect

    async def capabilities(self, ctx):
        return dict(self.caps)

    async def inspect_assets(self, ctx):
        return self.inspect


def test_takeover_writes_assets_binding_audit_and_idempotency(app, client, tmp_path):
    _login(client)
    _publish(client, write_pack(tmp_path / "pack"))
    tid = _create_tenant(client, "wc-take")["id"]
    tpl = _template(client, tid)
    mapping = _full_mapping(tpl)

    status, body = _validate(client, tid, mapping)
    assert status == 200 and body["data"]["compatible"] is True
    report = body["data"]
    token = report["confirm_token"]

    resp = _takeover(
        client, tid, {"mapping": mapping, "confirm_token": token}, key="takeover-wc-1",
    )
    assert resp.status_code == 200, resp.text
    result = resp.json()["data"]
    op_id = result["operation_id"]
    assert result["replayed"] is False and result["status"] == "succeeded"
    assert result["op_type"] == "wecom_takeover" and result["managed_by"] == "service"
    assert result["pack_id"] == "TEST" and result["version"] == "1.0.0"
    assert result["mapping_hash"] == report["mapping_hash"] and result["confirm_token"] is None
    assert result["assets"] == {
        "created": 11, "updated": 0, "total": 11, "tables": 2, "fields": 7,
        "views": 1, "forms": 1, "base_tables": 0, "pack_tables": 2,
    }
    assert result["definitions"] == {"forms": 1}
    assert result["binding"]["binding_status"] == "active"
    assert result["binding"]["resource_namespace"] == f"t{tid}_test"
    snapshot = result["binding"]["config_snapshot"]
    assert snapshot["managed_by"] == "service" and snapshot["pack_checksum"] == tpl["pack"]["checksum"]
    assert snapshot["takeover"]["mode"] == "wecom_template"
    assert snapshot["takeover"]["operation_id"] == op_id
    assert snapshot["takeover"]["preview_operation_id"] == report["operation_id"]
    assert snapshot["resource_management"]["owner"] == "service"
    assert result["idempotency_key"] == "takeover-wc-1"
    assert [step["step"] for step in result["migration_log"]] == [
        "validate_mapping", "write_assets", "mark_service_managed", "consume_preview",
    ]

    with app.state.session_factory() as db:
        assets = db.query(PackInstalledAsset).filter(PackInstalledAsset.tenant_id == tid).all()
        assert len(assets) == 11
        by_key = {(a.asset_type, a.asset_key): a for a in assets}
        assert all(a.pack_id == "TEST" and a.pack_version == "1.0.0" and a.status == "active" for a in assets)
        assert all((a.meta or {}).get("managed_by") == "service" for a in assets)
        assert all((a.platform_ref or {}).get("managed_by") == "service" for a in assets)
        table = by_key[("table", "test_project")]
        assert table.platform_ref["table_id"] == "tbl_proj" and table.platform_ref["kind"] == "pack"
        assert table.platform_ref["key"] == "test_project" and table.checksum
        field = by_key[("field", "test_project.title")]
        assert field.platform_ref == {
            "table_id": "tbl_proj", "table_key": "test_project",
            "field_id": "fld_tbl_test_project_title", "key": "title", "name": "标题",
            "managed_by": "service", "takeover": True, "source": "wecom_template",
        }
        assert field.meta["type"] == "string" and field.meta["managed_by"] == "service"
        assert field.meta["required"] is False
        view = by_key[("view", "F1")]
        assert view.platform_ref["view_id"] == "vw_tbl" and view.meta["hosted"] is True
        form = by_key[("form", "F1")]
        assert form.platform_ref["form_id"] == "fm_tbl"
        assert form.platform_ref["config"]["action"] == "complete"
        assert form.platform_ref["config"]["managed_by"] == "service"

        definitions = db.query(PackInstalledDefinition).filter(PackInstalledDefinition.tenant_id == tid).all()
        assert len(definitions) == 1
        definition = definitions[0]
        assert definition.def_type == "form" and definition.code == "F1"
        assert definition.body_json["hosted"] is True and definition.body_json["managed_by"] == "service"
        assert definition.body_json["platform_ref"]["form_id"] == "fm_tbl"
        assert definition.checksum == _sha(definition.body_json)

        binding = db.query(TenantPackBinding).filter(TenantPackBinding.tenant_id == tid).one()
        assert binding.binding_status == "active" and binding.pack_id == "TEST"
        tenant = db.get(Tenant, tid)
        assert tenant.current_pack_id == "TEST" and tenant.current_pack_version == "1.0.0"
        assert tenant.status == "active"

        preview = db.get(PackOperationRecord, report["operation_id"])
        assert preview.op_type == "wecom_template" and preview.status == "approved"
        assert preview.preview_report["_consumed_by"] == "admin"
        assert preview.preview_report["_takeover_operation_id"] == op_id
        accepted = db.get(PackOperationRecord, op_id)
        assert accepted.idempotency_key == "takeover-wc-1" and accepted.op_type == "wecom_takeover"
        assert accepted.confirm_token is None and accepted.requested_by == "admin"
        assert accepted.preview_report["mapping_hash"] == report["mapping_hash"]

        audits = (
            db.query(RuntimeAuditLog)
            .filter(RuntimeAuditLog.tenant_id == tid, RuntimeAuditLog.action == "tenant.wecom_template.takeover")
            .all()
        )
        assert len(audits) == 1
        audit = audits[0]
        assert audit.result == "ok" and audit.actor_id == "admin"
        assert audit.object_id == str(op_id) and audit.pack_id == "TEST"
        assert audit.after_json["managed_by"] == "service"
        assert audit.after_json["mapping_hash"] == report["mapping_hash"]
        assert audit.after_json["assets"]["total"] == 11
        assert audit.after_json["binding_id"] == binding.id

        lock = db.query(JobRunState).filter(JobRunState.job_key == f"pack:tenant:{tid}").first()
        assert lock.lock_owner is None and lock.status == "succeeded"

        caps = {
            row.capability: row.level
            for row in db.query(PlatformCapability).filter(PlatformCapability.platform == "wecom").all()
        }
        inspect = {
            "tables": {
                "tbl_proj": {"key": "test_project", "name": "test_test_project",
                             "fields": {k: {"key": k} for k in ("test_no", "title", "status", "owner")}},
                "tbl_item": {"key": "test_item", "name": "test_test_item",
                             "fields": {k: {"key": k} for k in ("item_no", "project_no", "kind")}},
            },
            "views": {"vw_tbl": {"key": "F1", "name": "新建项目"}},
            "forms": {"fm_tbl": {"key": "F1", "name": "新建项目"}},
        }
        fake = _FakeWeComAdapter(caps, inspect)
        engine = PackEngine(db, adapter_factory=lambda platform: fake)
        health = asyncio.run(engine.health(tid))
        assert health["ok"] is True and health["issues"] == []
        assert health["assets"] == 11 and health["checked_assets"] == 11
        assert health["health"]["operation_id"] == op_id
        drift = asyncio.run(DriftService(db, adapter_factory=lambda platform: fake).inspect_drift(tid, persist=False))
        assert drift["ok"] is True and drift["issues"] == [], drift["issues"]
        assert drift["checked_assets"] == 11

    replay = _takeover(client, tid, {"confirm_token": "ignored"}, key="takeover-wc-1")
    assert replay.status_code == 200, replay.text
    assert replay.json()["data"]["replayed"] is True
    assert replay.json()["data"]["operation_id"] == op_id
    replay_same = _takeover(
        client, tid, {"mapping": mapping, "confirm_token": "ignored"}, key="takeover-wc-1",
    )
    assert replay_same.status_code == 200 and replay_same.json()["data"]["replayed"] is True
    with app.state.session_factory() as db:
        assert db.query(PackInstalledAsset).filter(PackInstalledAsset.tenant_id == tid).count() == 11
        assert db.query(RuntimeAuditLog).filter(
            RuntimeAuditLog.tenant_id == tid, RuntimeAuditLog.action == "tenant.wecom_template.takeover",
            RuntimeAuditLog.result == "ok",
        ).count() == 1

    other = _full_mapping(tpl, table_prefix="new")
    conflict = _takeover(client, tid, {"mapping": other, "confirm_token": "ignored"}, key="takeover-wc-1")
    assert conflict.status_code == 409 and conflict.json()["code"] == "IDEMPOTENCY_CONFLICT"

    reused = _takeover(client, tid, {"mapping": mapping, "confirm_token": token}, key="takeover-wc-2")
    assert reused.status_code == 409 and reused.json()["code"] == "PACK_CONFIRM_TOKEN_INVALID"

    missing_key = _takeover(client, tid, {"mapping": mapping, "confirm_token": token})
    assert missing_key.status_code == 422 and missing_key.json()["code"] == "VALIDATION_ERROR"


# ---------------------------------------------------------------- permissions


def test_takeover_permissions(app, client, tmp_path):
    _login(client)
    _publish(client, write_pack(tmp_path / "pack"))
    tid = _create_tenant(client, "wc-perm")["id"]
    other_tid = _create_tenant(client, "wc-perm-b")["id"]
    _add_user(app, "staff-wc", "tenant_admin", tid)
    tpl = _template(client, tid)
    mapping = _full_mapping(tpl)

    with TestClient(app) as staff:
        _login(staff, "staff-wc", "UserPass123")
        assert staff.get(f"/admin/api/v1/tenants/{tid}/wecom-template").status_code == 200
        status, body = _validate(staff, tid, mapping)
        assert status == 200 and body["data"]["compatible"] is True
        token = body["data"]["confirm_token"]
        denied = _takeover(staff, tid, {"mapping": mapping, "confirm_token": token}, key="staff-key")
        assert denied.status_code == 403 and denied.json()["code"] == "FORBIDDEN"
        assert staff.get(f"/admin/api/v1/tenants/{other_tid}/wecom-template").status_code == 403

    with app.state.session_factory() as db:
        assert db.query(PackInstalledAsset).filter(PackInstalledAsset.tenant_id == tid).count() == 0
        assert db.query(TenantPackBinding).filter(TenantPackBinding.tenant_id == tid).count() == 0
        preview = db.get(PackOperationRecord, body["data"]["operation_id"])
        assert preview.status == "previewed"

    with TestClient(app) as owner:
        _login(owner, "owner-wc-perm", "OwnerPass123")
        assert owner.get(f"/admin/api/v1/tenants/{other_tid}/wecom-template").status_code == 403
        denied_other = owner.post(
            f"/admin/api/v1/tenants/{other_tid}/wecom-template/validate", json={"mapping": mapping},
        )
        assert denied_other.status_code == 403
        allowed = _takeover(owner, tid, {"mapping": mapping, "confirm_token": token}, key="owner-key")
        assert allowed.status_code == 200, allowed.text
        assert allowed.json()["data"]["executed_by"] == "owner-wc-perm"
        assert allowed.json()["data"]["assets"]["total"] == 11

    with TestClient(app) as owner_b:
        _login(owner_b, "owner-wc-perm-b", "OwnerPass123")
        assert owner_b.get(f"/admin/api/v1/tenants/{tid}/wecom-template").status_code == 403
        denied = owner_b.post(
            f"/admin/api/v1/tenants/{tid}/wecom-template/takeover",
            json={"confirm_token": token, "idempotency_key": "other-key"},
        )
        assert denied.status_code == 403


# ---------------------------------------------------------------- failures


def test_takeover_failures_preserve_existing_resources(app, client, tmp_path):
    _login(client)
    _publish(client, write_pack(tmp_path / "pack"))
    tid = _create_tenant(client, "wc-fail")["id"]
    tpl = _template(client, tid)
    mapping = _full_mapping(tpl)

    with app.state.session_factory() as db:
        db.add(PackInstalledAsset(
            tenant_id=tid, pack_id="LEGACY", pack_version="0.9.0",
            asset_type="table", asset_key="test_project",
            platform_ref={"table_id": "legacy_tbl", "key": "test_project"},
            checksum="legacy-checksum", meta={"legacy": True, "managed_by": "legacy"}, status="active",
        ))
        db.add(PackInstalledDefinition(
            tenant_id=tid, pack_id="LEGACY", pack_version="0.9.0",
            def_type="form", code="F1", body_json={"key": "F1", "legacy": True}, checksum="legacy-def",
        ))
        db.commit()

    def snapshot(db):
        asset = db.query(PackInstalledAsset).filter(
            PackInstalledAsset.tenant_id == tid, PackInstalledAsset.asset_key == "test_project",
        ).first()
        definition = db.query(PackInstalledDefinition).filter(
            PackInstalledDefinition.tenant_id == tid, PackInstalledDefinition.code == "F1",
        ).first()
        tenant = db.get(Tenant, tid)
        return {
            "assets": db.query(PackInstalledAsset).filter(PackInstalledAsset.tenant_id == tid).count(),
            "definitions": db.query(PackInstalledDefinition).filter(PackInstalledDefinition.tenant_id == tid).count(),
            "bindings": db.query(TenantPackBinding).filter(TenantPackBinding.tenant_id == tid).count(),
            "asset": (asset.pack_id, asset.platform_ref, asset.checksum, asset.meta, asset.status),
            "definition": (definition.pack_id, definition.body_json, definition.checksum),
            "tenant": (tenant.status, tenant.current_pack_id, tenant.current_pack_version),
        }

    with app.state.session_factory() as db:
        baseline = snapshot(db)

    status, body = _validate(client, tid, mapping)
    assert status == 200 and body["data"]["compatible"] is True
    token = body["data"]["confirm_token"]
    preview_id = body["data"]["operation_id"]

    conflict = _takeover(client, tid, {"mapping": mapping, "confirm_token": token}, key="fail-key-1")
    assert conflict.status_code == 409 and conflict.json()["code"] == "CONFLICT"
    with app.state.session_factory() as db:
        assert snapshot(db) == baseline
        assert db.get(PackOperationRecord, preview_id).status == "previewed"
        assert db.query(PackOperationRecord).filter(
            PackOperationRecord.tenant_id == tid, PackOperationRecord.op_type == "wecom_takeover",
        ).count() == 0
        failed = db.query(RuntimeAuditLog).filter(
            RuntimeAuditLog.tenant_id == tid, RuntimeAuditLog.action == "tenant.wecom_template.takeover",
            RuntimeAuditLog.result == "failed",
        ).order_by(RuntimeAuditLog.id.desc()).first()
        assert failed.reason == "CONFLICT"
        lock = db.query(JobRunState).filter(JobRunState.job_key == f"pack:tenant:{tid}").first()
        assert lock is None or lock.lock_owner is None

    # tampered mapping cannot reuse a compatible token's confirmation
    clean_tid = _create_tenant(client, "wc-tamper")["id"]
    status, body = _validate(client, clean_tid, mapping)
    token = body["data"]["confirm_token"]
    preview_id = body["data"]["operation_id"]
    tampered = _minimal_mapping(tpl)
    del tampered["tables"]["test_item"]
    rejected = _takeover(client, clean_tid, {"mapping": tampered, "confirm_token": token}, key="tamper-key")
    assert rejected.status_code == 422 and rejected.json()["code"] == "VALIDATION_ERROR"
    with app.state.session_factory() as db:
        assert db.query(PackInstalledAsset).filter(PackInstalledAsset.tenant_id == clean_tid).count() == 0
        assert db.get(PackOperationRecord, preview_id).status == "previewed"
    # the untouched preview token still works afterwards
    ok = _takeover(client, clean_tid, {"mapping": mapping, "confirm_token": token}, key="tamper-key-ok")
    assert ok.status_code == 200, ok.text

    # mapping changed between validate and confirm -> stale preview
    stale_tid = _create_tenant(client, "wc-stale")["id"]
    status, body = _validate(client, stale_tid, mapping)
    stale_token = body["data"]["confirm_token"]
    stale_preview_id = body["data"]["operation_id"]
    changed = _full_mapping(tpl, table_prefix="other")
    stale = _takeover(client, stale_tid, {"mapping": changed, "confirm_token": stale_token}, key="stale-key")
    assert stale.status_code == 409 and stale.json()["code"] == "PACK_PREVIEW_STALE"
    with app.state.session_factory() as db:
        assert db.query(PackInstalledAsset).filter(PackInstalledAsset.tenant_id == stale_tid).count() == 0
        assert db.get(PackOperationRecord, stale_preview_id).status == "previewed"

    # expired confirm token
    expired_tid = _create_tenant(client, "wc-expired")["id"]
    status, body = _validate(client, expired_tid, mapping)
    expired_token = body["data"]["confirm_token"]
    with app.state.session_factory() as db:
        op = db.get(PackOperationRecord, body["data"]["operation_id"])
        report = dict(op.preview_report)
        report["_confirm_expires_at"] = (utcnow() - timedelta(seconds=5)).isoformat()
        op.preview_report = report
        db.commit()
    expired = _takeover(
        client, expired_tid, {"mapping": mapping, "confirm_token": expired_token}, key="expired-key",
    )
    assert expired.status_code == 409 and expired.json()["code"] == "PACK_CONFIRM_TOKEN_EXPIRED"
    with app.state.session_factory() as db:
        assert db.query(PackInstalledAsset).filter(PackInstalledAsset.tenant_id == expired_tid).count() == 0

    # pack checksum changed since preview
    checksum_tid = _create_tenant(client, "wc-checksum")["id"]
    status, body = _validate(client, checksum_tid, mapping)
    with app.state.session_factory() as db:
        op = db.get(PackOperationRecord, body["data"]["operation_id"])
        report = dict(op.preview_report)
        report["_pack_checksum"] = "0" * 64
        op.preview_report = report
        db.commit()
    checksum = _takeover(
        client, checksum_tid, {"mapping": mapping, "confirm_token": body["data"]["confirm_token"]}, key="sum-key",
    )
    assert checksum.status_code == 409 and checksum.json()["code"] == "PACK_PREVIEW_STALE"

    # active binding to another pack blocks takeover without changing the binding
    bound_tid = _create_tenant(client, "wc-bound")["id"]
    with app.state.session_factory() as db:
        tenant = db.get(Tenant, bound_tid)
        tenant.status, tenant.current_pack_id, tenant.current_pack_version = "active", "LEGACY", "0.9.0"
        db.add(TenantPackBinding(
            tenant_id=bound_tid, pack_id="LEGACY", pack_version="0.9.0",
            binding_status="active", resource_namespace=f"t{bound_tid}_legacy",
            config_snapshot={"managed_by": "legacy"}, installed_at=utcnow(), activated_at=utcnow(),
        ))
        db.commit()
    status, body = _validate(client, bound_tid, mapping, pack_id="TEST", version="1.0.0")
    assert status == 200 and body["data"]["compatible"] is True
    bound = _takeover(
        client, bound_tid, {"mapping": mapping, "confirm_token": body["data"]["confirm_token"]}, key="bound-key",
    )
    assert bound.status_code == 409 and bound.json()["code"] == "PACK_ALREADY_BOUND"
    with app.state.session_factory() as db:
        binding = db.query(TenantPackBinding).filter(TenantPackBinding.tenant_id == bound_tid).one()
        assert binding.pack_id == "LEGACY" and binding.config_snapshot == {"managed_by": "legacy"}
        assert db.query(PackInstalledAsset).filter(PackInstalledAsset.tenant_id == bound_tid).count() == 0
        tenant = db.get(Tenant, bound_tid)
        assert tenant.current_pack_id == "LEGACY" and tenant.current_pack_version == "0.9.0"

    # frozen tenant is rejected before consuming the preview
    frozen_tid = _create_tenant(client, "wc-frozen")["id"]
    status, body = _validate(client, frozen_tid, mapping)
    with app.state.session_factory() as db:
        db.get(Tenant, frozen_tid).status = "frozen"
        db.commit()
    frozen = _takeover(
        client, frozen_tid, {"mapping": mapping, "confirm_token": body["data"]["confirm_token"]}, key="frozen-key",
    )
    assert frozen.status_code == 409 and frozen.json()["code"] == "TENANT_FROZEN"
    with app.state.session_factory() as db:
        assert db.get(PackOperationRecord, body["data"]["operation_id"]).status == "previewed"
        assert db.query(PackInstalledAsset).filter(PackInstalledAsset.tenant_id == frozen_tid).count() == 0

