"""Hosted approval query and action API integration tests."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.adapters.base import AdapterContext, QuerySpec, TableRef
from app.adapters.registry import get_adapter, reset_adapters
from app.config import Settings
from app.errors import ErrorCode
from app.main import create_app
from app.v1.hosted_forms import issue_form_token
from test_manifest import default_docs, write_pack

PACK_ID = "TEST"
PACK_VERSION = "1.0.0"


@pytest.fixture
def settings(tmp_path):
    return Settings(
        database_url=f"sqlite:///{tmp_path}/approvals.db",
        adapter_mode="memory",
        secret_key="hosted-approvals-secret",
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


def _extract(data, *keys):
    if not isinstance(data, dict):
        return None
    for key in keys:
        if data.get(key) is not None:
            return data[key]
    for nested_key in ("operation", "preview", "preview_report"):
        nested = data.get(nested_key)
        if isinstance(nested, dict):
            for key in keys:
                if nested.get(key) is not None:
                    return nested[key]
    return None


def _login(client: TestClient) -> None:
    resp = client.post("/admin/api/v1/auth/login", json={
        "username": "admin", "password": "AdminPass123"})
    assert resp.status_code == 200, resp.text


def _publish_test_pack(client: TestClient, tmp_path: Path) -> None:
    pack_dir = write_pack(tmp_path / "pack", docs_overrides=default_docs())
    resp = client.post("/admin/api/v1/packs/publish", json={"pack_dir": str(pack_dir)})
    assert resp.status_code == 200, resp.text


def _onboard(client: TestClient, tenant_code: str) -> dict:
    resp = client.post("/admin/api/v1/tenants", json={
        "tenant_code": tenant_code, "name": f"租户 {tenant_code}",
        "platform": "dingtalk", "platform_tenant_key": f"corp-{tenant_code}",
    })
    assert resp.status_code == 200, resp.text
    tenant = resp.json()["data"]
    tid = tenant["id"]
    preview = client.post(f"/admin/api/v1/tenants/{tid}/pack-preview", json={
        "pack_id": PACK_ID, "version": PACK_VERSION})
    assert preview.status_code == 200, preview.text
    confirm = _extract(preview.json()["data"], "confirm_token")
    install = client.post(f"/admin/api/v1/tenants/{tid}/pack-install", json={
        "pack_id": PACK_ID, "version": PACK_VERSION, "confirm_token": confirm},
        headers={"Idempotency-Key": f"install-{tenant_code}"})
    assert install.status_code == 200, install.text
    op_id = _extract(install.json()["data"], "operation_id", "op_id", "id")
    activate = client.post(f"/admin/api/v1/tenants/{tid}/activate", json={"operation_id": op_id})
    assert activate.status_code == 200, activate.text
    return tenant


def _token(settings: Settings, tenant: dict, *, user_id="u003", roles=("inspector",),
           ttl: int = 3600, tenant_id=None, tenant_code=None) -> str:
    payload = {
        "tenant_id": tenant["id"] if tenant_id is None else tenant_id,
        "tenant_code": tenant["tenant_code"] if tenant_code is None else tenant_code,
        "user_id": user_id,
        "roles": list(roles),
    }
    return issue_form_token(settings.secret_key, payload, ttl_seconds=ttl)


def _auth(token: str, **extra_headers) -> dict:
    return {"X-Form-Token": token, **extra_headers}


def _table_for(assets: dict, key: str) -> TableRef:
    for table_id, info in assets["tables"].items():
        name = str(info.get("name") or "")
        if info.get("key") == key or name == key or name.endswith(f"_{key}"):
            return TableRef(table_id=str(table_id), name=name or key, key=key)
    raise AssertionError(f"table not found: {key}")


def _seed_approval(tenant: dict, business_id: str, *, submitter="u002", approver="u003",
                   title: str | None = None) -> dict:
    adapter = get_adapter(tenant["platform"])
    ctx = AdapterContext(tenant_id=tenant["id"], platform=tenant["platform"])

    async def run():
        assets = await adapter.inspect_assets(ctx, include_records=True)
        b11 = _table_for(assets, "base_approval_record")
        record = await adapter.create_record(ctx, b11, {
            "business_type": "test_project", "business_id": business_id, "step_no": 1,
            "approver_id": approver, "original_approver_id": None, "action": "submit",
            "comment": "", "request_id": "req-seed", "related_ids": None,
            "acted_at": "2026-01-01T00:00:00+00:00", "submitter_id": submitter,
            "title": title or f"审批 {business_id}", "approval_id": None, "status": "pending",
        })
        biz_ref = None
        for table_id, info in assets["tables"].items():
            name = str(info.get("name") or "")
            if info.get("key") == "test_project" or name == "test_project" \
                    or name.endswith("_test_project"):
                biz_ref = TableRef(table_id=str(table_id), name=name, key="test_project")
                break
        biz = None
        if biz_ref is not None:
            biz = await adapter.create_record(ctx, biz_ref, {
                "code": business_id, "test_no": business_id, "title": title or business_id,
            })
        return {"approval_record_id": record.id,
                "business_record_id": biz.id if biz is not None else None}

    return asyncio.run(run())


def _list_rows(tenant: dict, table_key: str) -> list[dict]:
    adapter = get_adapter(tenant["platform"])
    ctx = AdapterContext(tenant_id=tenant["id"], platform=tenant["platform"])

    async def run():
        assets = await adapter.inspect_assets(ctx, include_records=True)
        ref = _table_for(assets, table_key)
        page = await adapter.list_records(ctx, ref, QuerySpec(limit=1000))
        return [dict(record.fields or {}) for record in page.items]

    return asyncio.run(run())


def _get_business(tenant: dict, record_id: str) -> dict:
    adapter = get_adapter(tenant["platform"])
    ctx = AdapterContext(tenant_id=tenant["id"], platform=tenant["platform"])

    async def run():
        assets = await adapter.inspect_assets(ctx, include_records=True)
        ref = _table_for(assets, "test_project")
        record = await adapter.get_record(ctx, ref, record_id)
        return dict(record.fields or {})

    return asyncio.run(run())


def _setup(client: TestClient, tmp_path: Path, *tenant_codes: str) -> dict[str, dict]:
    _login(client)
    _publish_test_pack(client, tmp_path)
    return {code: _onboard(client, code) for code in (tenant_codes or ("acme",))}


def test_approval_query_auth_tenant_isolation_and_history(client, settings, tmp_path):
    tenants = _setup(client, tmp_path, "acme", "beta")
    acme, beta = tenants["acme"], tenants["beta"]
    _seed_approval(acme, "PO-1", title="Acme审批")
    _seed_approval(beta, "PO-1", title="Beta审批")
    submitter = _token(settings, acme, user_id="u002", roles=("operator",))
    approver = _token(settings, acme, user_id="u003", roles=("inspector",))
    outsider = _token(settings, acme, user_id="u999", roles=("R1",))
    admin = _token(settings, acme, user_id="u001", roles=("tenant_admin",))
    beta_token = _token(settings, beta, user_id="u003", roles=("inspector",))
    url = "/api/v1/approvals/test_project/PO-1"

    anon = client.get(url)
    assert anon.status_code == 401
    assert anon.json()["code"] == ErrorCode.UNAUTHORIZED
    assert "bearer" in anon.headers.get("www-authenticate", "").lower()

    detail = client.get(url, headers=_auth(submitter))
    assert detail.status_code == 200, detail.text
    data = detail.json()["data"]
    assert data["business_type"] == "test_project" and data["business_id"] == "PO-1"
    assert data["status"] == "pending" and data["terminal"] is False
    assert data["submitter_id"] == "u002" and data["approver_id"] == "u003"
    assert data["title"] == "Acme审批"
    assert isinstance(data["submitted_at"], str) and data["submitted_at"]
    assert "records" not in data
    assert len(data["history"]) == 1 and data["history"][0]["action"] == "submit"
    assert client.get(url, headers=_auth(approver)).status_code == 200
    assert client.get(url, headers=_auth(admin)).status_code == 200
    denied = client.get(url, headers=_auth(outsider))
    assert denied.status_code == 403 and denied.json()["code"] == ErrorCode.FORBIDDEN
    assert client.get(url, headers={"Authorization": f"Bearer {submitter}"}).status_code == 200
    assert client.get(url, params={"token": submitter}).status_code == 200
    missing = client.get("/api/v1/approvals/test_project/NOPE", headers=_auth(submitter))
    assert missing.status_code == 404 and missing.json()["code"] == ErrorCode.NOT_FOUND

    cross = client.get(url, headers=_auth(submitter), params={"tenant_code": "beta"})
    assert cross.status_code == 403 and cross.json()["code"] == ErrorCode.FORBIDDEN
    forged = _token(settings, acme, user_id="u003", roles=("inspector",),
                    tenant_id=acme["id"], tenant_code="beta")
    forged_resp = client.get(url, headers=_auth(forged))
    assert forged_resp.status_code == 403
    beta_detail = client.get(url, headers=_auth(beta_token))
    assert beta_detail.status_code == 200
    assert beta_detail.json()["data"]["title"] == "Beta审批"

    bad_action = client.post(f"{url}/timeout_remind", headers=_auth(approver), json={})
    assert bad_action.status_code == 422
    assert bad_action.json()["code"] == ErrorCode.VALIDATION_ERROR


def test_approval_actions_privilege_transfer_withdraw_and_validation(client, settings, tmp_path):
    tenants = _setup(client, tmp_path, "acme", "beta")
    acme, beta = tenants["acme"], tenants["beta"]
    approver = _token(settings, acme, user_id="u003", roles=("inspector",))
    submitter = _token(settings, acme, user_id="u002", roles=("operator",))
    outsider = _token(settings, acme, user_id="u999", roles=("R1",))
    admin = _token(settings, acme, user_id="u001", roles=("tenant_admin",))
    beta_approver = _token(settings, beta, user_id="u003", roles=("inspector",))
    base = "/api/v1/approvals/test_project"

    # approve: unauthorized actor, admin privilege escalation, success + idempotent replay
    seeded = _seed_approval(acme, "PO-A")
    assert client.post(f"{base}/PO-A/approve", headers=_auth(outsider),
                       json={"comment": "x"}).status_code == 403
    assert client.post(f"{base}/PO-A/approve", headers=_auth(admin),
                       json={"comment": "x"}).status_code == 403
    approved = client.post(
        f"{base}/PO-A/approve", headers=_auth(approver, **{"Idempotency-Key": "approve-PO-A"}),
        json={"comment": " ok "})
    assert approved.status_code == 200, approved.text
    result = approved.json()["data"]
    assert result["status"] == "approved" and result["action"] == "approve"
    assert result["approver_id"] == "u003" and result["decided_by"] == "u003"
    assert result["comment"] == "ok" and result["terminal"] is True
    assert result["record_id"]
    rows = [row for row in _list_rows(acme, "base_approval_record")
            if row.get("business_id") == "PO-A"]
    assert len(rows) == 2
    replay = client.post(
        f"{base}/PO-A/approve", headers=_auth(approver, **{"Idempotency-Key": "approve-PO-A"}),
        json={"comment": "ok again"})
    assert replay.status_code == 200
    assert replay.json()["data"]["record_id"] == result["record_id"]
    assert len([row for row in _list_rows(acme, "base_approval_record")
                if row.get("business_id") == "PO-A"]) == 2
    conflict = client.post(f"{base}/PO-A/reject", headers=_auth(approver),
                           json={"comment": "too late"})
    assert conflict.status_code == 409 and conflict.json()["code"] == ErrorCode.CONFLICT
    if seeded["business_record_id"]:
        biz = _get_business(acme, seeded["business_record_id"])
        assert biz["approval_status"] == "approved"

    # self-approval forbidden
    _seed_approval(acme, "PO-S", submitter="u002", approver="u002")
    self_approve = client.post(f"{base}/PO-S/approve", headers=_auth(submitter), json={})
    assert self_approve.status_code == 422
    assert self_approve.json()["code"] == ErrorCode.SELF_APPROVAL_FORBIDDEN

    # reject requires comment
    _seed_approval(acme, "PO-R")
    no_comment = client.post(f"{base}/PO-R/reject", headers=_auth(approver), json={})
    assert no_comment.status_code == 422 and no_comment.json()["code"] == ErrorCode.VALIDATION_ERROR
    rejected = client.post(f"{base}/PO-R/reject", headers=_auth(approver),
                           json={"comment": "预算不足"})
    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["data"]["status"] == "rejected"
    assert rejected.json()["data"]["action"] == "reject"

    # transfer: param validation, target checks, handoff to new approver
    _seed_approval(acme, "PO-T")
    no_body = client.post(f"{base}/PO-T/transfer", headers=_auth(approver))
    assert no_body.status_code == 422
    no_target = client.post(f"{base}/PO-T/transfer", headers=_auth(approver),
                            json={"comment": "转交"})
    assert no_target.status_code == 422
    conflicting = client.post(f"{base}/PO-T/transfer", headers=_auth(approver),
                              json={"transfer_to": "u001", "new_approver": "u003"})
    assert conflicting.status_code == 422
    to_self = client.post(f"{base}/PO-T/transfer", headers=_auth(approver),
                          json={"transfer_to": "u003"})
    assert to_self.status_code == 422
    to_submitter = client.post(f"{base}/PO-T/transfer", headers=_auth(approver),
                               json={"transfer_to": "u002"})
    assert to_submitter.status_code == 422
    assert to_submitter.json()["code"] == ErrorCode.SELF_APPROVAL_FORBIDDEN
    bad_target_on_approve = client.post(f"{base}/PO-T/approve", headers=_auth(approver),
                                        json={"transfer_to": "u001"})
    assert bad_target_on_approve.status_code == 422
    transferred = client.post(f"{base}/PO-T/transfer", headers=_auth(approver),
                              json={"transfer_to": "u001", "comment": "请管理员处理"})
    assert transferred.status_code == 200, transferred.text
    tdata = transferred.json()["data"]
    assert tdata["status"] == "pending" and tdata["action"] == "transfer"
    assert tdata["approver_id"] == "u001" and tdata["previous_approver"] == "u003"
    old_approver = client.post(f"{base}/PO-T/approve", headers=_auth(approver), json={})
    assert old_approver.status_code == 403
    new_approver = client.post(f"{base}/PO-T/approve", headers=_auth(admin), json={})
    assert new_approver.status_code == 200
    assert new_approver.json()["data"]["status"] == "approved"

    # withdraw only by submitter, idempotent afterwards
    _seed_approval(acme, "PO-W", submitter="u002", approver="u003")
    wrong_withdraw = client.post(f"{base}/PO-W/withdraw", headers=_auth(approver), json={})
    assert wrong_withdraw.status_code == 403
    withdrawn = client.post(f"{base}/PO-W/withdraw", headers=_auth(submitter),
                            json={"comment": "撤回"})
    assert withdrawn.status_code == 200, withdrawn.text
    assert withdrawn.json()["data"]["status"] == "withdrawn"
    again = client.post(f"{base}/PO-W/withdraw", headers=_auth(submitter), json={})
    assert again.status_code == 200 and again.json()["data"]["idempotent"] is True
    late_approve = client.post(f"{base}/PO-W/approve", headers=_auth(approver), json={})
    assert late_approve.status_code == 409

    # request validation and spoofing attempts
    spoof = client.post(f"{base}/PO-R/approve", headers=_auth(approver),
                        json={"approver": "u001"})
    assert spoof.status_code == 422
    too_long = client.post(f"{base}/PO-R/approve", headers=_auth(approver),
                           json={"comment": "x" * 2001})
    assert too_long.status_code == 422
    mismatch = client.post(f"{base}/PO-R/approve", headers=_auth(approver),
                           params={"tenant_code": "acme"},
                           json={"tenant_code": "beta"})
    assert mismatch.status_code == 422

    # cross-tenant action rejection
    _seed_approval(beta, "PO-B")
    cross_action = client.post(f"{base}/PO-B/approve?tenant_code=beta",
                               headers=_auth(approver), json={})
    assert cross_action.status_code == 403
    cross_not_found = client.post(f"{base}/PO-B/approve", headers=_auth(approver), json={})
    assert cross_not_found.status_code == 404
    beta_ok = client.post(f"{base}/PO-B/approve", headers=_auth(beta_approver), json={})
    assert beta_ok.status_code == 200 and beta_ok.json()["data"]["status"] == "approved"
