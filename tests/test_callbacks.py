from __future__ import annotations

import hashlib
import hmac
import json
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.adapters.base import AdapterContext, QuerySpec, TableSpec
from app.adapters.memory import MemoryAdapter
from app.v1.api.callbacks import require_admin
from app.v1.api.callbacks import router as callbacks_router
from app.db import build_engine, init_db, make_session_factory
from app.errors import AppError, ErrorCode
from app.v1.flow.approval import ApprovalService
from app.v1.flow.callbacks import CallbackService
from app.v1.flow.notifications import NotificationService
from app.models import JobRunState, PackInstalledAsset, RuntimeAuditLog, Tenant, TenantPackBinding
from app.v1.pack.base_tables import BASE_TABLE_SPECS

SECRET = "callback-secret"


@pytest.fixture
def db_context(tmp_path):
    engine = build_engine(f"sqlite:///{tmp_path / 'callbacks.db'}")
    init_db(engine)
    factory = make_session_factory(engine)
    db = factory()
    yield db, factory, engine
    db.close()
    engine.dispose()


async def _adapter_with_refs(platform="test", tenant_id=1, *, secret=SECRET):
    adapter = MemoryAdapter(platform=platform, callback_secret=secret)
    ctx = AdapterContext(tenant_id=tenant_id, platform=platform)
    refs = {}
    for spec in BASE_TABLE_SPECS:
        refs[spec.key] = await adapter.create_table(ctx, spec)
    refs["business_purchase_order"] = await adapter.create_table(
        ctx, TableSpec(key="purchase_order", name="purchase_order", label="采购单", fields=[])
    )
    return adapter, ctx, refs


def _refs_snapshot(refs):
    return {
        key: {"table_id": ref.table_id, "name": ref.name, "key": ref.key}
        for key, ref in refs.items()
    }


def _make_tenant(db, *, code="t1", key="corp-1", status="active",
                 binding_status="active", refs=None):
    tenant = Tenant(
        tenant_code=code, name=code, status=status,
        platform="test", platform_tenant_key=key,
    )
    db.add(tenant)
    db.commit()
    db.refresh(tenant)
    binding = TenantPackBinding(
        tenant_id=tenant.id, pack_id="base", pack_version="1.0.0",
        binding_status=binding_status, resource_namespace=f"t{tenant.id}",
        config_snapshot={"table_refs": _refs_snapshot(refs)} if refs else {},
    )
    db.add(binding)
    db.commit()
    db.refresh(binding)
    return tenant, binding


def _body(**payload) -> bytes:
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def _headers(body: bytes, secret: str = SECRET) -> dict[str, str]:
    signature = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return {"x-signature": f"sha256={signature}", "content-type": "application/json"}


async def test_signature_invalid_raises_platform_auth_failed(db_context):
    db, _factory, _engine = db_context
    adapter, _ctx, _refs = await _adapter_with_refs()
    service = CallbackService(db, adapter_factory=lambda _p: adapter)
    body = _body(event_id="evt-bad", event_type="form.submit")
    with pytest.raises(AppError) as exc:
        await service.handle("test", {"x-signature": "sha256=deadbeef"}, body)
    assert exc.value.code == ErrorCode.PLATFORM_AUTH_FAILED
    assert exc.value.status_code == 401
    assert db.query(JobRunState).count() == 0


async def test_event_dedupe_replay_and_handler_context(db_context):
    db, _factory, _engine = db_context
    adapter, _ctx, refs = await _adapter_with_refs()
    tenant, _binding = _make_tenant(db, refs=refs)
    calls: list[tuple] = []

    async def on_form(event, ctx):
        calls.append((event["event_id"], ctx["tenant_id"], ctx["kind"]))
        return {"ok": True, "seen": event["payload"].get("x"), "id": ctx["event_id"]}

    service = CallbackService(db, adapter_factory=lambda _p: adapter)
    service.register_handler("form.submit", on_form)
    body = _body(event_id="evt-1", event_type="form.submit",
                 tenant_key="corp-1", x=1)
    result = await service.handle("test", _headers(body), body)
    assert result["code"] == 0
    assert result["ack"] is True
    assert result["event_id"] == "evt-1"
    assert result["status"] == "succeeded"
    assert result["duplicate"] is False
    assert result["tenant_id"] == tenant.id
    assert result["kind"] == "form_submit"
    assert result["result"] == {"ok": True, "seen": 1, "id": "evt-1"}
    assert result["handlers"][0]["handler"] == "on_form"
    assert result["handlers"][0]["status"] == "succeeded"
    assert calls == [("evt-1", tenant.id, "form_submit")]

    replay = await service.handle("test", _headers(body), body)
    assert replay["duplicate"] is True
    assert replay["status"] == "succeeded"
    assert replay["result"] == {"ok": True, "seen": 1, "id": "evt-1"}
    assert replay["handlers"] == result["handlers"]
    assert len(calls) == 1
    db.expire_all()
    jobs = db.query(JobRunState).all()
    assert len(jobs) == 1
    assert jobs[0].platform_event_id == "evt-1"
    assert jobs[0].status == "succeeded"
    assert jobs[0].tenant_id == tenant.id
    assert jobs[0].job_key == "callback:test:form_submit"


async def test_event_without_tenant_is_recorded_and_audited_not_required(db_context):
    db, _factory, _engine = db_context
    adapter, _ctx, _refs = await _adapter_with_refs()
    service = CallbackService(db, adapter_factory=lambda _p: adapter)
    received: list[str] = []

    def on_contact(event):
        received.append(event["event_type"])
        return {"ok": True}

    service.register_handler("contact.change", on_contact)
    body = _body(event_id="evt-notenant", event_type="contact.change", action="update")
    res = await service.handle("test", _headers(body), body)
    assert res["status"] == "succeeded"
    assert res["tenant_id"] is None
    assert received == ["contact.change"]
    db.expire_all()
    job = db.query(JobRunState).filter(JobRunState.platform_event_id == "evt-notenant").one()
    assert job.tenant_id is None
    assert job.status == "succeeded"
    assert job.payload_summary["kind"] == "directory_change"


async def test_frozen_tenant_and_binding_rejected_with_audit(db_context):
    db, _factory, _engine = db_context
    adapter, _ctx, refs = await _adapter_with_refs()
    tenant, _binding = _make_tenant(
        db, code="tf", key="corp-frozen", status="frozen", refs=refs
    )
    called: list[str] = []

    def handler(event):
        called.append(event["event_id"])
        return {"ok": True}

    service = CallbackService(db, adapter_factory=lambda _p: adapter)
    service.register_handler("form.submit", handler)
    body = _body(event_id="evt-frozen", event_type="form.submit",
                 tenant_key="corp-frozen")
    with pytest.raises(AppError) as frozen:
        await service.handle("test", _headers(body), body)
    assert frozen.value.code == ErrorCode.TENANT_FROZEN
    assert frozen.value.status_code == 423
    assert called == []
    db.expire_all()
    audit = db.query(RuntimeAuditLog).filter(
        RuntimeAuditLog.action == "platform.callback.rejected",
        RuntimeAuditLog.object_id == "evt-frozen",
    ).one()
    assert audit.tenant_id == tenant.id
    assert audit.result == "denied"
    assert audit.after_json["code"] == ErrorCode.TENANT_FROZEN
    job = db.query(JobRunState).filter(JobRunState.platform_event_id == "evt-frozen").one()
    assert job.status == "failed"
    assert job.alert_flag is True

    tenant2, _binding2 = _make_tenant(
        db, code="tb", key="corp-bind", status="active",
        binding_status="frozen", refs=refs,
    )
    body2 = _body(event_id="evt-bind", event_type="form.submit",
                  tenant_key="corp-bind")
    with pytest.raises(AppError) as bind_frozen:
        await service.handle("test", _headers(body2), body2)
    assert bind_frozen.value.code == ErrorCode.PACK_SWITCH_FROZEN_VIOLATION
    assert bind_frozen.value.status_code == 423
    assert called == []
    db.expire_all()
    audit2 = db.query(RuntimeAuditLog).filter(
        RuntimeAuditLog.action == "platform.callback.rejected",
        RuntimeAuditLog.object_id == "evt-bind",
    ).one()
    assert audit2.tenant_id == tenant2.id
    assert audit2.after_json["code"] == ErrorCode.PACK_SWITCH_FROZEN_VIOLATION


async def test_handler_failures_ack_failed_and_mark_job_alert(db_context):
    db, _factory, _engine = db_context
    adapter, _ctx, refs = await _adapter_with_refs()
    _make_tenant(db, refs=refs)

    def soft_fail(event):
        return {"ok": False, "error": "soft failure"}

    async def hard_fail(event, ctx):
        raise RuntimeError("kaput")

    service = CallbackService(db, adapter_factory=lambda _p: adapter)
    service.register_handler("card.action", soft_fail)
    service.register_handler("card.action", hard_fail)
    body = _body(event_id="evt-fail", event_type="card.action",
                 tenant_key="corp-1", action="approve", record_id="R1")
    res = await service.handle("test", _headers(body), body)
    assert res["code"] == 0
    assert res["ack"] is True
    assert res["status"] == "failed"
    assert res["duplicate"] is False
    assert "soft failure" in res["error"]
    assert "kaput" in res["error"]
    statuses = [h["status"] for h in res["handlers"]]
    assert statuses == ["failed", "failed"]
    db.expire_all()
    job = db.query(JobRunState).filter(JobRunState.platform_event_id == "evt-fail").one()
    assert job.status == "failed"
    assert job.alert_flag is True
    assert "soft failure" in job.error


async def test_approval_callback_updates_b11_and_self_approval_returns_422(db_context):
    db, _factory, _engine = db_context
    adapter, ctx, refs = await _adapter_with_refs()
    tenant, _binding = _make_tenant(db, refs=refs)
    route = {"approver": "u003"}
    await adapter.create_record(ctx, refs["base_sys_config"], {
        "config_key": "approval.route.purchase_order",
        "value_json": json.dumps(route), "version": 1,
    })
    approval = ApprovalService(adapter, ctx, refs)
    await approval.submit("purchase_order", "PO-1", "u001", context={"amount": 1})

    service = CallbackService(db, adapter_factory=lambda _p: adapter)
    self_body = _body(
        event_id="evt-appr-self", event_type="approval.callback",
        tenant_key="corp-1", business_type="purchase_order", business_id="PO-1",
        action="approve", approver="u001", comment="self",
    )
    with pytest.raises(AppError) as self_err:
        await service.handle("test", _headers(self_body), self_body)
    assert self_err.value.code == ErrorCode.SELF_APPROVAL_FORBIDDEN
    assert self_err.value.status_code == 422
    db.expire_all()
    failed_job = db.query(JobRunState).filter(
        JobRunState.platform_event_id == "evt-appr-self"
    ).one()
    assert failed_job.status == "failed"
    audit = db.query(RuntimeAuditLog).filter(
        RuntimeAuditLog.action == "platform.callback.failed",
        RuntimeAuditLog.object_id == "evt-appr-self",
    ).one()
    assert audit.after_json["code"] == ErrorCode.SELF_APPROVAL_FORBIDDEN

    body = _body(
        event_id="evt-appr-1", event_type="approval.callback",
        tenant_key="corp-1", business_type="purchase_order", business_id="PO-1",
        action="approve", approver="u003", comment="ok",
    )
    res = await service.handle("test", _headers(body), body)
    assert res["status"] == "succeeded"
    assert res["tenant_id"] == tenant.id
    assert res["kind"] == "approval_callback"
    assert res["result"]["status"] == "approved"
    assert res["result"]["terminal"] is True
    assert res["result"]["decided_by"] == "u003"
    history = await approval.get_history("purchase_order", "PO-1")
    assert [h["action"] for h in history] == ["submit", "approve"]


async def test_message_receipt_callback_marks_outbox_delivered(db_context):
    db, _factory, _engine = db_context
    adapter, ctx, refs = await _adapter_with_refs()
    _make_tenant(db, refs=refs)
    notification = NotificationService(adapter, ctx, refs)
    resolved = await notification.resolve_recipients(
        "order_due", ["u001"], title="T", body="B", object_ref="O1",
        channel="card",
    )
    record_id = resolved["records"][0]["record_id"]
    dedupe_key = resolved["records"][0]["dedupe_key"]

    service = CallbackService(db, adapter_factory=lambda _p: adapter)
    body = _body(
        event_id="evt-receipt-1", event_type="message.receipt",
        tenant_key="corp-1", dedupe_key=dedupe_key,
        receipt={"message_id": record_id, "status": "delivered"},
    )
    res = await service.handle("test", _headers(body), body)
    assert res["status"] == "succeeded"
    assert res["kind"] == "message_receipt"
    assert res["handlers"][0]["handler"] == "message_receipt"
    page = await adapter.list_records(
        ctx, refs["base_notification_outbox"], QuerySpec(limit=10)
    )
    row = page.items[0].fields
    assert row["status"] == "delivered"
    assert row["delivered_at"]


def test_router_callback_signature_and_webhook_test(db_context):
    db, factory, _engine = db_context
    tenant, _binding_unused = _make_tenant(db)

    async def _build():
        adapter, _ctx, refs = await _adapter_with_refs(tenant_id=tenant.id)
        return adapter, refs

    import asyncio

    adapter, refs = asyncio.run(_build())
    tenant_row = db.query(Tenant).filter(Tenant.id == tenant.id).one()
    tenant_row.platform_tenant_key = "api-corp"
    binding = db.query(TenantPackBinding).filter(
        TenantPackBinding.tenant_id == tenant.id
    ).one()
    binding.config_snapshot = {"table_refs": _refs_snapshot(refs)}
    db.commit()

    def on_form(event, ctx):
        return {"received": event["payload"].get("value"), "tenant": ctx["tenant_id"]}

    app = FastAPI()
    app.state.session_factory = factory
    app.state.adapter_factory = lambda _p: adapter
    app.state.callback_handlers = {"form.submit": on_form}
    app.include_router(callbacks_router)

    body = _body(event_id="api-evt-1", event_type="form.submit",
                 tenant_key="api-corp", value=7)
    with TestClient(app) as client:
        ok = client.post("/api/v1/platform/test/callback", content=body, headers=_headers(body))
        assert ok.status_code == 200
        data = ok.json()
        assert data["code"] == 0
        assert data["ack"] is True
        assert data["status"] == "succeeded"
        assert data["tenant_id"] == tenant.id
        assert data["result"] == {"received": 7, "tenant": tenant.id}

        bad = client.post("/api/v1/platform/test/callback", content=body,
                          headers={"x-signature": "sha256=bad"})
        assert bad.status_code == 401
        assert bad.json()["code"] == ErrorCode.PLATFORM_AUTH_FAILED

        test_body = _body(event_id="wh-evt-1", event_type="form.submit",
                          tenant_key="api-corp", value=1)
        unauth = client.post("/api/v1/platform/test/webhook/test", content=test_body,
                             headers=_headers(test_body))
        assert unauth.status_code == 401

    app.dependency_overrides[require_admin] = lambda: SimpleNamespace(role="platform_admin")
    with TestClient(app) as client:
        test_body = _body(event_id="wh-evt-2", event_type="form.submit",
                          tenant_key="api-corp", value=2)
        verified = client.post("/api/v1/platform/test/webhook/test", content=test_body,
                               headers=_headers(test_body))
        assert verified.status_code == 200
        payload = verified.json()
        assert payload["code"] == 0
        assert payload["data"]["ok"] is True
        assert payload["data"]["platform"] == "test"
        assert payload["data"]["event_id"] == "wh-evt-2"
        assert payload["data"]["tenant_id"] is None
        assert payload["data"]["payload"]["value"] == 2


async def test_callback_resolves_installed_asset_refs_without_snapshot(db_context):
    db, _factory, _engine = db_context
    adapter, ctx, refs = await _adapter_with_refs()
    tenant, binding = _make_tenant(db, refs=None)
    for key, ref in refs.items():
        db.add(PackInstalledAsset(
            tenant_id=tenant.id, pack_id=binding.pack_id, pack_version=binding.pack_version,
            asset_type="table", asset_key=key,
            platform_ref={"table_id": ref.table_id, "name": ref.name, "key": ref.key},
            status="active",
        ))
    db.commit()
    await adapter.create_record(ctx, refs["base_sys_config"], {
        "config_key": "approval.route.purchase_order",
        "value_json": json.dumps({"approver": "u003"}), "version": 1,
    })
    approval = ApprovalService(adapter, ctx, refs)
    await approval.submit("purchase_order", "PO-REF", "u001", context={"amount": 1})

    service = CallbackService(db, adapter_factory=lambda _p: adapter)
    body = _body(
        event_id="evt-ref-1", event_type="approval.callback",
        tenant_key="corp-1", business_type="purchase_order", business_id="PO-REF",
        action="approve", approver="u003", comment="ok",
    )
    res = await service.handle("test", _headers(body), body)
    assert res["status"] == "succeeded", res
    assert res["result"]["status"] == "approved"
    history = await approval.get_history("purchase_order", "PO-REF")
    assert [h["action"] for h in history] == ["submit", "approve"]
