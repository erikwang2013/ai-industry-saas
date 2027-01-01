"""Hosted form fallback tests: token, schema/submit/action, attachments, meta, dashboard."""
from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.adapters.base import AdapterContext, QuerySpec, TableRef
from app.adapters.registry import get_adapter, reset_adapters
from app.v1.api import forms as forms_router_module
from app.config import Settings
from app.errors import AppError, ErrorCode
from app.v1.hosted_forms import (
    ATTACHMENT_MAX_COUNT,
    dev_user_context,
    issue_form_token,
    verify_form_token,
)
from app.main import create_app
from app.models import Tenant, TenantPackBinding
from test_manifest import default_docs, write_pack

PACK_ID = "TEST"
PACK_VERSION = "1.0.0"
MAX_BYTES = 20 * 1024 * 1024


# ---------------------------------------------------------------------------
# fixtures + helpers
# ---------------------------------------------------------------------------

@pytest.fixture
def settings(tmp_path):
    return Settings(
        database_url=f"sqlite:///{tmp_path}/hosted.db",
        adapter_mode="memory",
        secret_key="hosted-test-secret",
        bootstrap_admin_username="admin",
        bootstrap_admin_password="AdminPass123",
        app_env="test",
    )


@pytest.fixture
def app(settings, tmp_path):
    reset_adapters()
    application = create_app(settings)
    application.include_router(forms_router_module.router)
    application.state.upload_root = tmp_path / "uploads"
    return application


@pytest.fixture
def client(app):
    with TestClient(app) as c:
        yield c


def _pack_docs() -> dict:
    docs = default_docs()
    docs["roles"] = {"roles": docs["roles"]["roles"] + [
        {"key": "R3", "name": "问答用户", "permissions": ["qa.ask"], "data_scope": {"type": "all"}},
    ]}
    # F9 lets an own-scope role (R2) work with test_project, to exercise data_scope.
    docs["forms"] = {"forms": docs["forms"]["forms"] + [
        {"key": "F9", "name": "操作员项目", "entity": "test_project", "roles": ["R2"],
         "fields": ["test_no", "title", "owner"]},
    ]}
    docs["dashboards"] = {"dashboards": [
        {
            "key": "D1", "name": "项目看板",
            "widgets": [
                {"type": "kpi", "title": "项目总数", "entity": "test_project",
                 "query": {"group_by": [], "filters": [],
                           "aggregates": [{"field": "test_no", "op": "count", "alias": "total"}]}},
                {"type": "bar", "title": "按状态", "entity": "test_project",
                 "query": {"group_by": ["status"], "filters": [],
                           "aggregates": [{"field": "test_no", "op": "count", "alias": "cnt"}]}},
                {"type": "bar", "title": "草稿与进行中", "entity": "test_project",
                 "query": {"group_by": ["status"],
                           "filters": [{"field": "status", "op": "in", "value": ["draft", "doing"]}],
                           "aggregates": [{"field": "test_no", "op": "count", "alias": "cnt"}]}},
                {"type": "kpi", "title": "非跳过项目", "entity": "test_project",
                 "query": {"group_by": [],
                           "filters": [{"field": "title", "op": "neq", "value": "skip"}],
                           "aggregates": [{"field": "test_no", "op": "count", "alias": "n"}]}},
            ],
        },
        {
            "key": "D2", "name": "操作员看板", "roles": ["R2"],
            "widgets": [{"type": "metric", "title": "明细数", "entity": "test_item"}],
        },
    ]}
    return docs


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
    resp = client.post("/admin/api/v1/auth/login", json={"username": "admin", "password": "AdminPass123"})
    assert resp.status_code == 200, resp.text


def _publish_test_pack(client: TestClient, tmp_path: Path) -> dict:
    pack_dir = write_pack(tmp_path / "pack", docs_overrides=_pack_docs())
    resp = client.post("/admin/api/v1/packs/publish", json={"pack_dir": str(pack_dir)})
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]


def _onboard(client: TestClient, tenant_code: str) -> dict:
    resp = client.post("/admin/api/v1/tenants", json={
        "tenant_code": tenant_code, "name": f"租户 {tenant_code}",
        "platform": "dingtalk", "platform_tenant_key": f"corp-{tenant_code}",
    })
    assert resp.status_code == 200, resp.text
    tenant = resp.json()["data"]
    tid = tenant["id"]
    preview = client.post(f"/admin/api/v1/tenants/{tid}/pack-preview", json={
        "pack_id": PACK_ID, "version": PACK_VERSION,
    })
    assert preview.status_code == 200, preview.text
    confirm = _extract(preview.json()["data"], "confirm_token")
    assert confirm
    install = client.post(
        f"/admin/api/v1/tenants/{tid}/pack-install",
        json={"pack_id": PACK_ID, "version": PACK_VERSION, "confirm_token": confirm},
        headers={"Idempotency-Key": f"install-{tenant_code}"},
    )
    assert install.status_code == 200, install.text
    op_id = _extract(install.json()["data"], "operation_id", "op_id", "id")
    assert op_id is not None
    activate = client.post(f"/admin/api/v1/tenants/{tid}/activate", json={"operation_id": op_id})
    assert activate.status_code == 200, activate.text
    return tenant


def _token(settings: Settings, tenant: dict, roles=("R1",), *, form_code=None,
           user_id="u1", ttl=3600) -> str:
    payload = {
        "tenant_id": tenant["id"],
        "tenant_code": tenant["tenant_code"],
        "user_id": user_id,
        "roles": list(roles),
    }
    if form_code:
        payload["form_code"] = form_code
    return issue_form_token(settings.secret_key, payload, ttl_seconds=ttl)


def _auth(token: str, **extra_headers) -> dict:
    return {"X-Form-Token": token, **extra_headers}


def _create_project(client: TestClient, token: str, data: dict, tenant_code: str = "acme") -> dict:
    resp = client.post("/api/v1/forms/F1/submit", headers=_auth(token), json={
        "tenant_code": tenant_code, "data": data,
    })
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["code"] == 0
    return body["data"]


def _setup(client: TestClient, tmp_path: Path, tenant_code: str = "acme") -> dict:
    _login(client)
    _publish_test_pack(client, tmp_path)
    return _onboard(client, tenant_code)


def _adapter_ctx(tenant: dict) -> AdapterContext:
    return AdapterContext(tenant_id=tenant["id"], platform=tenant["platform"])


async def _inspect(tenant: dict) -> dict:
    adapter = get_adapter(tenant["platform"])
    return await adapter.inspect_assets(_adapter_ctx(tenant), include_records=True)


def _table_for(assets: dict, key: str) -> TableRef:
    for table_id, info in assets["tables"].items():
        if info.get("key") == key or info.get("name") == key:
            return TableRef(table_id=str(table_id), name=info.get("name") or key, key=key)
    raise AssertionError(f"table not found: {key}")


def _fields_of(rec) -> dict:
    return rec.fields if hasattr(rec, "fields") else (rec.get("fields", rec) if isinstance(rec, dict) else {})


# ---------------------------------------------------------------------------
# token unit tests
# ---------------------------------------------------------------------------

def test_form_token_issue_verify_tamper_and_expiry():
    secret = "s3cr3t"
    token = issue_form_token(secret, {
        "tenant_id": 7, "tenant_code": "acme", "user_id": 42, "roles": ["R1", "R2"],
    }, ttl_seconds=60)
    claims = verify_form_token(secret, token)
    assert claims["tenant_id"] == 7
    assert claims["tenant_code"] == "acme"
    assert claims["user_id"] == "42"
    assert claims["roles"] == ["R1", "R2"]
    assert claims["exp"] > claims["iat"]

    with pytest.raises(AppError) as excinfo:
        verify_form_token(secret, token + "x")
    assert excinfo.value.status_code == 401
    assert excinfo.value.code == ErrorCode.UNAUTHORIZED

    with pytest.raises(AppError) as excinfo:
        verify_form_token("other-secret", token)
    assert excinfo.value.status_code == 401

    with pytest.raises(AppError):
        verify_form_token(secret, None)

    expired = issue_form_token(secret, {
        "tenant_id": 7, "tenant_code": "acme", "user_id": "u", "roles": ["R1"],
    }, ttl_seconds=-5)
    with pytest.raises(AppError) as excinfo:
        verify_form_token(secret, expired)
    assert "过期" in excinfo.value.message

    with pytest.raises(ValueError):
        issue_form_token(secret, {"tenant_code": "acme"})

    ctx = dev_user_context(7, "acme", "u1", ["R1"], form_code="F1")
    assert ctx["user_id"] == "u1" and ctx["roles"] == ["R1"] and ctx["form_code"] == "F1"


# ---------------------------------------------------------------------------
# schema / submit / action
# ---------------------------------------------------------------------------

def test_schema_submit_action_validation_and_permissions(client, settings, app, tmp_path):
    tenant = _setup(client, tmp_path)
    token = _token(settings, tenant, ["R1"])

    schema_resp = client.get("/api/v1/forms/F1/schema", headers=_auth(token))
    assert schema_resp.status_code == 200, schema_resp.text
    schema = schema_resp.json()["data"]
    assert schema["form"]["name"] == "新建项目"
    assert schema["form"]["key"] == "F1"
    assert schema["form"]["hosted"] is True
    assert [f["key"] for f in schema["fields"]] == ["test_no", "title", "status", "owner"]
    fields = {f["key"]: f for f in schema["fields"]}
    assert fields["test_no"]["label"] == "测试编号"
    assert fields["test_no"]["required"] is True
    assert fields["test_no"]["type"] == "string"
    status_opts = [opt["value"] for opt in fields["status"]["options"]]
    assert status_opts == ["draft", "doing", "done"]
    assert schema["record"] is None
    assert schema["allowed_actions"] == []
    assert schema["initial_state"] == "draft"
    assert schema["user"]["roles"] == ["R1"]

    # Bearer auth is accepted too
    bearer = client.get("/api/v1/forms/F1/schema", headers={"Authorization": f"Bearer {token}"})
    assert bearer.status_code == 200, bearer.text

    # create
    created = client.post("/api/v1/forms/F1/submit", headers=_auth(token, **{"Idempotency-Key": "k-create-1"}),
                          json={"data": {"test_no": "TP-1", "title": "首个项目"}})
    assert created.status_code == 200, created.text
    data = created.json()["data"]
    record = data["record"]
    rid = record["record_id"]
    assert record["test_no"] == "TP-1"
    assert record["title"] == "首个项目"
    assert record["status"] == "draft"
    assert any(a["action"] == "complete" for a in data["allowed_actions"])

    # replay with the same key returns the same record (no duplicate)
    replay = client.post("/api/v1/forms/F1/submit", headers=_auth(token, **{"Idempotency-Key": "k-create-1"}),
                         json={"data": {"test_no": "TP-1", "title": "首个项目"}})
    assert replay.status_code == 200, replay.text
    assert replay.json()["data"]["record"]["record_id"] == rid
    lookup = client.get("/api/v1/lookup/test_project", headers=_auth(token))
    assert lookup.json()["data"]["total"] == 1

    # schema with record_id includes record + allowed_actions
    with_record = client.get("/api/v1/forms/F1/schema", headers=_auth(token), params={"record_id": rid})
    assert with_record.status_code == 200, with_record.text
    wschema = with_record.json()["data"]
    assert wschema["record"]["test_no"] == "TP-1"
    assert [a["action"] for a in wschema["allowed_actions"]] == ["complete"]

    # update via submit
    updated = client.post("/api/v1/forms/F1/submit", headers=_auth(token),
                          json={"record_id": rid, "data": {"title": "更新后的标题"}})
    assert updated.status_code == 200, updated.text
    assert updated.json()["data"]["record"]["title"] == "更新后的标题"
    assert updated.json()["data"]["record"]["test_no"] == "TP-1"

    # unknown field -> 422
    bad_field = client.post("/api/v1/forms/F1/submit", headers=_auth(token),
                            json={"data": {"test_no": "TP-X", "bogus": 1}})
    assert bad_field.status_code == 422
    assert bad_field.json()["code"] == "VALIDATION_ERROR"
    assert "bogus" in bad_field.json()["data"]["errors"]

    # action complete -> done; repeating yields 409 INVALID_TRANSITION
    action = client.post(f"/api/v1/forms/F1/actions/complete", headers=_auth(token),
                         json={"record_id": rid})
    assert action.status_code == 200, action.text
    action_data = action.json()["data"]
    assert action_data["record"]["status"] == "done"
    assert action_data["allowed_actions"] == []

    again = client.post(f"/api/v1/forms/F1/actions/complete", headers=_auth(token),
                        json={"record_id": rid})
    assert again.status_code == 409
    assert again.json()["code"] == "INVALID_TRANSITION"
    assert again.json()["data"]["allowed_actions"] == []

    # unknown action on fresh draft -> 409
    fresh = _create_project(client, token, {"test_no": "TP-2", "title": "第二个"})
    bad_action = client.post("/api/v1/forms/F1/actions/nope", headers=_auth(token),
                             json={"record_id": fresh["record"]["record_id"]})
    assert bad_action.status_code == 409
    assert bad_action.json()["code"] == "INVALID_TRANSITION"

    # submit with action performs the transition
    fresh2 = _create_project(client, token, {"test_no": "TP-3", "title": "第三个"})
    via_submit = client.post("/api/v1/forms/F1/submit", headers=_auth(token),
                             json={"record_id": fresh2["record"]["record_id"], "action": "complete", "data": {}})
    assert via_submit.status_code == 200, via_submit.text
    assert via_submit.json()["data"]["record"]["status"] == "done"

    # role denial: R2 cannot use F1 (schema or submit); R1 cannot use F2
    r2 = _token(settings, tenant, ["R2"], user_id="u2")
    assert client.get("/api/v1/forms/F1/schema", headers=_auth(r2)).status_code == 403
    denied_submit = client.post("/api/v1/forms/F1/submit", headers=_auth(r2),
                                json={"data": {"test_no": "NOPE"}})
    assert denied_submit.status_code == 403
    assert denied_submit.json()["code"] == "FORBIDDEN"

    f2_schema = client.get("/api/v1/forms/F2/schema", headers=_auth(r2))
    assert f2_schema.status_code == 200, f2_schema.text
    f2_data = f2_schema.json()["data"]
    assert f2_data["form"]["entity"] == "test_item"
    assert f2_data["initial_state"] is None
    f2_submit = client.post("/api/v1/forms/F2/submit", headers=_auth(r2),
                            json={"data": {"item_no": "I-1", "kind": "a"}})
    assert f2_submit.status_code == 200, f2_submit.text
    assert f2_submit.json()["data"]["record"]["item_no"] == "I-1"
    assert client.post("/api/v1/forms/F2/submit", headers=_auth(token),
                       json={"data": {"item_no": "I-2"}}).status_code == 403

    # token form claim mismatch
    scoped = _token(settings, tenant, ["R1"], form_code="F2")
    mismatch = client.get("/api/v1/forms/F1/schema", headers=_auth(scoped))
    assert mismatch.status_code == 403
    assert mismatch.json()["code"] == "FORBIDDEN"

    # missing / bad token
    assert client.get("/api/v1/forms/F1/schema").status_code == 401
    assert client.get("/api/v1/forms/F1/schema", headers=_auth("not-a-token")).status_code == 401


def test_frozen_tenant_and_binding_and_cross_tenant_isolation(client, settings, app, tmp_path):
    _login(client)
    _publish_test_pack(client, tmp_path)
    acme = _onboard(client, "acme")
    beta = _onboard(client, "beta")
    acme_token = _token(settings, acme, ["R1"], user_id="u-acme")
    beta_token = _token(settings, beta, ["R1"], user_id="u-beta")

    # create a record in acme and in beta; same idempotency key must not leak across tenants
    rec_a = _create_project(client, acme_token, {"test_no": "A-1", "title": "Alpha"}, "acme")
    assert rec_a["record"]["test_no"] == "A-1"
    replay_a = client.post("/api/v1/forms/F1/submit",
                           headers=_auth(acme_token, **{"Idempotency-Key": "shared-key"}),
                           json={"tenant_code": "acme", "data": {"test_no": "A-2", "title": "Alpha2"}})
    assert replay_a.status_code == 200, replay_a.text
    assert replay_a.json()["data"]["record"]["test_no"] == "A-2"
    other = client.post("/api/v1/forms/F1/submit",
                        headers=_auth(beta_token, **{"Idempotency-Key": "shared-key"}),
                        json={"tenant_code": "beta", "data": {"test_no": "B-1", "title": "Beta"}})
    assert other.status_code == 200, other.text
    b_record = other.json()["data"]["record"]
    assert b_record["test_no"] == "B-1"
    assert b_record["record_id"] != replay_a.json()["data"]["record"]["record_id"]

    # tenant_code mismatch between token and request -> 403
    cross_body = client.post("/api/v1/forms/F1/submit", headers=_auth(acme_token),
                             json={"tenant_code": "beta", "data": {"test_no": "X-1"}})
    assert cross_body.status_code == 403
    cross_query = client.get("/api/v1/lookup/test_project", headers=_auth(acme_token),
                             params={"tenant_code": "beta"})
    assert cross_query.status_code == 403
    cross_page = client.get("/f/beta/F1", headers=_auth(acme_token))
    assert cross_page.status_code == 403

    # a token carrying acme tenant_id but beta tenant_code is rejected
    forged_claims = issue_form_token(settings.secret_key, {
        "tenant_id": acme["id"], "tenant_code": "beta", "user_id": "u-x", "roles": ["R1"],
    })
    mismatch = client.get("/api/v1/forms/F1/schema", headers=_auth(forged_claims))
    assert mismatch.status_code == 403

    # acme record not visible through beta token lookup
    beta_lookup = client.get("/api/v1/lookup/test_project", headers=_auth(beta_token), params={"q": "Alpha"})
    assert beta_lookup.status_code == 200
    assert beta_lookup.json()["data"]["total"] == 0

    # frozen tenant -> 423
    with app.state.session_factory() as db:
        row = db.get(Tenant, acme["id"])
        row.status = "frozen"
        db.commit()
    frozen = client.post("/api/v1/forms/F1/submit", headers=_auth(acme_token),
                         json={"data": {"test_no": "A-9", "title": "冻结"}})
    assert frozen.status_code == 423
    assert frozen.json()["code"] == "TENANT_FROZEN"
    with app.state.session_factory() as db:
        row = db.get(Tenant, acme["id"])
        row.status = "active"
        db.commit()

    # frozen binding -> 423
    with app.state.session_factory() as db:
        binding = (db.query(TenantPackBinding)
                   .filter(TenantPackBinding.tenant_id == acme["id"])
                   .order_by(TenantPackBinding.id.desc()).first())
        binding.binding_status = "frozen"
        db.commit()
    frozen_binding = client.post("/api/v1/forms/F1/submit", headers=_auth(acme_token),
                                 json={"data": {"test_no": "A-10", "title": "冻结绑定"}})
    assert frozen_binding.status_code == 423
    assert frozen_binding.json()["code"] == "PACK_SWITCH_FROZEN_VIOLATION"
    with app.state.session_factory() as db:
        binding = (db.query(TenantPackBinding)
                   .filter(TenantPackBinding.tenant_id == acme["id"])
                   .order_by(TenantPackBinding.id.desc()).first())
        binding.binding_status = "active"
        db.commit()

    # reads still work after unfreeze; tenant-scoped lookup only sees own records
    own = client.get("/api/v1/lookup/test_project", headers=_auth(acme_token), params={"q": "Alpha"})
    assert own.status_code == 200
    assert own.json()["data"]["total"] == 2


# ---------------------------------------------------------------------------
# attachments
# ---------------------------------------------------------------------------

def test_attachment_upload_download_audit_and_limits(client, settings, app, tmp_path):
    tenant = _setup(client, tmp_path)
    token = _token(settings, tenant, ["R1"], user_id="u1")
    created = _create_project(client, token, {"test_no": "TP-ATT", "title": "附件项目"})
    rid = created["record"]["record_id"]
    upload_root: Path = app.state.upload_root

    content = b"%PDF-1.4 attachment payload"
    digest = hashlib.sha256(content).hexdigest()
    resp = client.post(
        "/api/v1/attachments", headers=_auth(token, **{"X-Request-ID": "req-upload-1"}),
        data={"tenant_code": "acme", "form_code": "F1", "business_type": "test_project",
              "business_id": rid, "field_code": "files"},
        files={"file": ("report.pdf", content, "application/pdf")},
    )
    assert resp.status_code == 200, resp.text
    meta = resp.json()["data"]
    att_id = meta["id"]
    assert meta["filename"] == "report.pdf"
    assert meta["sha256"] == digest
    assert meta["size_bytes"] == len(content)
    assert meta["mime"] == "application/pdf"
    assert meta["download_url"] == f"/api/v1/attachments/{att_id}/download"
    assert "cloud_link" not in meta  # API must not leak server storage paths

    assets = asyncio.run(_inspect(tenant))
    att_table = _table_for(assets, "base_attachment")
    att_rec = next(r for r in assets["tables"][att_table.table_id]["records"] if r.id == att_id)
    stored = Path(_fields_of(att_rec)["cloud_link"])
    assert stored.is_file()
    assert stored.read_bytes() == content
    assert stored.resolve().is_relative_to(upload_root.resolve())
    assert stored.parent == (upload_root / "acme").resolve()

    # path traversal filename is sanitized and stays inside the tenant dir
    trav = client.post(
        "/api/v1/attachments", headers=_auth(token),
        data={"tenant_code": "acme", "form_code": "F1", "business_type": "test_project",
              "business_id": rid, "field_code": "files"},
        files={"file": ("../../evil.txt", b"safe", "text/plain")},
    )
    assert trav.status_code == 200, trav.text
    trav_meta = trav.json()["data"]
    assert trav_meta["filename"] == "evil.txt"
    assert "cloud_link" not in trav_meta
    trav_rec = next(r for r in asyncio.run(_inspect(tenant))["tables"][att_table.table_id]["records"]
                    if r.id == trav_meta["id"])
    trav_path = Path(_fields_of(trav_rec)["cloud_link"]).resolve()
    assert trav_path.parent == (upload_root / "acme").resolve()
    assert not (upload_root.parent / "evil.txt").exists()
    assert not (tmp_path / "evil.txt").exists()

    # extension whitelist
    bad_ext = client.post(
        "/api/v1/attachments", headers=_auth(token),
        data={"tenant_code": "acme", "form_code": "F1", "business_type": "test_project",
              "business_id": rid, "field_code": "files"},
        files={"file": ("payload.exe", b"MZ", "application/octet-stream")},
    )
    assert bad_ext.status_code == 422
    assert bad_ext.json()["code"] == "VALIDATION_ERROR"
    assert not list((upload_root / "acme").glob("*payload.exe"))

    # oversized file (>20MB)
    huge = b"a" * (MAX_BYTES + 1)
    too_big = client.post(
        "/api/v1/attachments", headers=_auth(token),
        data={"tenant_code": "acme", "form_code": "F1", "business_type": "test_project",
              "business_id": rid, "field_code": "files"},
        files={"file": ("big.txt", huge, "text/plain")},
    )
    assert too_big.status_code == 413
    assert too_big.json()["code"] == "VALIDATION_ERROR"

    # count limit per (business, field)
    for i in range(ATTACHMENT_MAX_COUNT):
        item = client.post(
            "/api/v1/attachments", headers=_auth(token),
            data={"tenant_code": "acme", "form_code": "F1", "business_type": "test_project",
                  "business_id": rid, "field_code": "bulk"},
            files={"file": (f"f{i}.txt", b"x", "text/plain")},
        )
        assert item.status_code == 200, item.text
    over = client.post(
        "/api/v1/attachments", headers=_auth(token),
        data={"tenant_code": "acme", "form_code": "F1", "business_type": "test_project",
              "business_id": rid, "field_code": "bulk"},
        files={"file": ("f-over.txt", b"x", "text/plain")},
    )
    assert over.status_code == 422
    assert over.json()["code"] == "VALIDATION_ERROR"

    # download with header token: bytes + filename + audit record
    dl = client.get(f"/api/v1/attachments/{att_id}/download",
                    headers=_auth(token, **{"X-Request-ID": "req-dl-1"}))
    assert dl.status_code == 200, dl.text
    assert dl.content == content
    assert dl.headers["content-type"].startswith("application/pdf")
    assert "report.pdf" in dl.headers.get("content-disposition", "")

    # download with query token also works (links opened in browser)
    dl_q = client.get(f"/api/v1/attachments/{att_id}/download", params={"token": token})
    assert dl_q.status_code == 200
    assert dl_q.content == content

    assets = asyncio.run(_inspect(tenant))
    audit_table = _table_for(assets, "base_operation_log")
    audit_records = [_fields_of(r) for r in assets["tables"][audit_table.table_id]["records"]]
    downloads = [r for r in audit_records if r.get("action") == "attachment.download"
                 and str(r.get("object_id")) == str(att_id)]
    assert len(downloads) >= 2
    first = downloads[0]
    assert first["actor_id"] == "u1"
    assert first["actor_type"] == "user"
    assert first["result"] == "success"
    assert first["object_type"] == "base_attachment"
    assert any(r.get("action") == "attachment.upload" and str(r.get("object_id")) == str(att_id)
               for r in audit_records)

    # role denial: R2 cannot upload via F1
    r2 = _token(settings, tenant, ["R2"], user_id="u2")
    denied_upload = client.post(
        "/api/v1/attachments", headers=_auth(r2),
        data={"tenant_code": "acme", "form_code": "F1", "business_type": "test_project",
              "business_id": rid, "field_code": "files"},
        files={"file": ("r2.txt", b"x", "text/plain")},
    )
    assert denied_upload.status_code == 403

    # R2 cannot download a test_project attachment uploaded by R1
    denied_dl = client.get(f"/api/v1/attachments/{att_id}/download", headers=_auth(r2))
    assert denied_dl.status_code == 403

    # cross-tenant download -> 404 (own namespace only)
    beta = _onboard(client, "beta")
    beta_token = _token(settings, beta, ["R1"], user_id="u-beta")
    cross_dl = client.get(f"/api/v1/attachments/{att_id}/download", headers=_auth(beta_token))
    assert cross_dl.status_code == 404

    # missing/malformed ids
    assert client.get("/api/v1/attachments/rec_missing/download", headers=_auth(token)).status_code == 404
    assert client.get("/api/v1/attachments/x/download").status_code == 401


# ---------------------------------------------------------------------------
# meta / lookup / calendar / dashboard / pages
# ---------------------------------------------------------------------------

def test_meta_lookup_calendar_dashboard_and_pages(client, settings, app, tmp_path):
    tenant = _setup(client, tmp_path)
    token = _token(settings, tenant, ["R1"], user_id="u1")
    r2 = _token(settings, tenant, ["R2"], user_id="u2")

    projects = {}
    for no, title, status in [
        ("TP-1", "Alpha", None), ("TP-2", "Beta", "draft"),
        ("TP-3", "Gamma", "doing"), ("TP-4", "skip", "done"),
    ]:
        payload = {"test_no": no, "title": title}
        if status:
            payload["status"] = status
        created = _create_project(client, token, payload)
        projects[no] = created["record"]

    # manifest meta filtered by roles
    meta_r1 = client.get("/api/v1/meta/manifest", headers=_auth(token))
    assert meta_r1.status_code == 200, meta_r1.text
    meta = meta_r1.json()["data"]
    assert meta["tenant"]["tenant_code"] == "acme"
    assert meta["pack"]["pack_id"] == PACK_ID
    assert [f["key"] for f in meta["forms"]] == ["F1"]
    assert meta["forms"][0]["hosted"] is True
    assert [e["key"] for e in meta["entities"]] == ["test_project"]
    assert [d["code"] for d in meta["dictionaries"]] == ["DICT1"]
    assert [r["key"] for r in meta["roles"]] == ["R1"]

    meta_r2 = client.get("/api/v1/meta/manifest", headers=_auth(r2))
    assert meta_r2.status_code == 200, meta_r2.text
    m2 = meta_r2.json()["data"]
    assert [f["key"] for f in m2["forms"]] == ["F2", "F9"]
    assert [e["key"] for e in m2["entities"]] == ["test_project", "test_item"]
    assert [r["key"] for r in m2["roles"]] == ["R2"]

    # dictionaries
    dict_resp = client.get("/api/v1/meta/dictionaries/DICT1", headers=_auth(token))
    assert dict_resp.status_code == 200, dict_resp.text
    ddata = dict_resp.json()["data"]
    assert ddata["dict_code"] == "DICT1"
    assert ddata["label"] == "类型字典"
    assert [(i["code"], i["label"]) for i in ddata["items"]] == [("a", "甲"), ("b", "乙")]
    assert ddata["source"] == "base_dictionary_item"
    assert client.get("/api/v1/meta/dictionaries/NOPE", headers=_auth(token)).status_code == 404

    # work calendar from base_work_calendar records
    async def _seed_calendar():
        adapter = get_adapter(tenant["platform"])
        ctx = _adapter_ctx(tenant)
        assets = await adapter.inspect_assets(ctx)
        table = _table_for(assets, "base_work_calendar")
        await adapter.create_record(ctx, table, {"date": "2026-12-25", "is_workday": True,
                                                 "shift_code": "D", "available_hours": 8})
        await adapter.create_record(ctx, table, {"date": "2026-12-27", "is_workday": False,
                                                 "shift_code": "OFF", "available_hours": 0})
        return table

    asyncio.run(_seed_calendar())
    cal = client.get("/api/v1/work-calendar", headers=_auth(token))
    assert cal.status_code == 200, cal.text
    cal_data = cal.json()["data"]
    assert cal_data["count"] == 2
    assert [i["date"] for i in cal_data["items"]] == ["2026-12-25", "2026-12-27"]
    assert cal_data["items"][0]["is_workday"] is True
    assert cal_data["items"][0]["available_hours"] == 8
    cal_filtered = client.get("/api/v1/work-calendar", headers=_auth(token),
                              params={"start_date": "2026-12-26"})
    assert [i["date"] for i in cal_filtered.json()["data"]["items"]] == ["2026-12-27"]

    # lookup with query/field filters + role denial
    look = client.get("/api/v1/lookup/test_project", headers=_auth(token), params={"q": "alp"})
    assert look.status_code == 200, look.text
    assert look.json()["data"]["total"] == 1
    assert look.json()["data"]["items"][0]["test_no"] == "TP-1"
    by_status = client.get("/api/v1/lookup/test_project", headers=_auth(token),
                           params={"field": "status", "value": "doing"})
    assert [r["test_no"] for r in by_status.json()["data"]["items"]] == ["TP-3"]
    limited = client.get("/api/v1/lookup/test_project", headers=_auth(token), params={"limit": 2})
    assert limited.json()["data"]["total"] == 4
    assert len(limited.json()["data"]["items"]) == 2
    r2_look = client.get("/api/v1/lookup/test_project", headers=_auth(r2))
    assert r2_look.status_code == 200
    # own-scope R2 sees none of R1's records
    assert r2_look.json()["data"]["total"] == 0
    item_look = client.get("/api/v1/lookup/test_item", headers=_auth(r2))
    assert item_look.status_code == 200
    assert client.get("/api/v1/lookup/nope", headers=_auth(token)).status_code == 403

    # dashboard aggregation
    dash = client.get("/api/v1/dashboards/D1/data", headers=_auth(token))
    assert dash.status_code == 200, dash.text
    ddata = dash.json()["data"]
    assert ddata["dashboard"]["name"] == "项目看板"
    assert ddata["generated_at"]
    widgets = {w["title"]: w for w in ddata["widgets"]}
    assert widgets["项目总数"]["data"] == {"total": 4}
    by_state = {row["status"]: row["cnt"] for row in widgets["按状态"]["data"]}
    assert by_state == {"draft": 2, "doing": 1, "done": 1}
    filtered = {row["status"]: row["cnt"] for row in widgets["草稿与进行中"]["data"]}
    assert filtered == {"draft": 2, "doing": 1}
    assert widgets["非跳过项目"]["data"] == {"n": 3}

    # dashboard roles check
    assert client.get("/api/v1/dashboards/D2/data", headers=_auth(token)).status_code == 403
    d2 = client.get("/api/v1/dashboards/D2/data", headers=_auth(r2))
    assert d2.status_code == 200, d2.text
    assert d2.json()["data"]["widgets"][0]["data"] == {"count": 0}
    assert client.get("/api/v1/dashboards/NOPE/data", headers=_auth(token)).status_code == 404

    # hosted form page renders schema + record
    rid = projects["TP-1"]["record_id"]
    page = client.get("/f/acme/F1", params={"token": token, "record_id": rid})
    assert page.status_code == 200, page.text
    html = page.text
    assert "新建项目" in html
    assert "测试编号" in html
    assert "TP-1" in html
    assert "Alpha" in html
    assert "提交" in html
    assert "cdn" not in html.lower() and "https://" not in html

    # hosted form page errors: invalid token, cross-tenant, wrong form claim
    assert client.get("/f/acme/F1").status_code == 401
    assert client.get("/f/acme/F1", params={"token": token + "bad"}).status_code == 401
    assert client.get("/f/beta/F1", params={"token": token}).status_code == 403
    scoped_f2 = _token(settings, tenant, ["R1"], form_code="F2")
    assert client.get("/f/acme/F1", params={"token": scoped_f2}).status_code == 403

    # hosted dashboard page
    dash_page = client.get("/dashboard/acme/D1", params={"token": token})
    assert dash_page.status_code == 200, dash_page.text
    assert "项目看板" in dash_page.text
    assert "项目总数" in dash_page.text
    assert "按状态" in dash_page.text
    assert client.get("/dashboard/acme/D2", params={"token": token}).status_code == 403
    assert client.get("/dashboard/acme/NOPE", params={"token": token}).status_code == 404
    assert client.get("/dashboard/acme/D1").status_code == 401

    # QA placeholder page: no token -> placeholder, permission checked when token present
    qa_placeholder = client.get("/qa/acme")
    assert qa_placeholder.status_code == 200
    assert "AI 问答" in qa_placeholder.text
    qa_denied = client.get("/qa/acme", params={"token": token})
    assert qa_denied.status_code == 403
    qa_token = _token(settings, tenant, ["R3"], user_id="u-qa")
    qa_ok = client.get("/qa/acme", params={"token": qa_token})
    assert qa_ok.status_code == 200, qa_ok.text
    assert "u-qa" in qa_ok.text


def test_hosted_write_and_attachment_paths_enforce_data_scope(client, settings, tmp_path):
    tenant = _setup(client, tmp_path)
    r1 = _token(settings, tenant, ["R1"], user_id="u1")
    r2 = _token(settings, tenant, ["R2"], user_id="u2")
    created = _create_project(client, r1, {"test_no": "TP-DS1", "title": "A 的项目", "owner": "u1"})
    rid = created["record"]["record_id"]
    own = _create_project(client, r1, {"test_no": "TP-DS2", "title": "B 的项目", "owner": "u2"})
    own_rid = own["record"]["record_id"]

    # R2 (own scope) cannot edit/transition u1's record through the write path.
    denied_edit = client.post("/api/v1/forms/F9/submit", headers=_auth(r2),
                              json={"tenant_code": "acme", "record_id": rid,
                                    "data": {"title": "hacked"}})
    assert denied_edit.status_code == 403, denied_edit.text
    assert denied_edit.json()["code"] == "FORBIDDEN"
    denied_action = client.post("/api/v1/forms/F9/actions/start", headers=_auth(r2),
                                json={"tenant_code": "acme", "record_id": rid})
    assert denied_action.status_code == 403, denied_action.text

    # Its own record still works.
    ok_edit = client.post("/api/v1/forms/F9/submit", headers=_auth(r2),
                          json={"tenant_code": "acme", "record_id": own_rid,
                                "data": {"title": "B 更新"}})
    assert ok_edit.status_code == 200, ok_edit.text
    assert ok_edit.json()["data"]["record"]["title"] == "B 更新"

    # Attachment on u1's record: R2 is allowed by F3's role list but out of data scope.
    up = client.post("/api/v1/attachments", headers=_auth(r1),
                     data={"tenant_code": "acme", "form_code": "F1", "business_type": "test_project",
                           "business_id": rid, "field_code": "files"},
                     files={"file": ("plan.txt", b"secret plan", "text/plain")})
    assert up.status_code == 200, up.text
    att_id = up.json()["data"]["id"]
    denied_dl = client.get(f"/api/v1/attachments/{att_id}/download", headers=_auth(r2))
    assert denied_dl.status_code == 403, denied_dl.text
    assert client.get(f"/api/v1/attachments/{att_id}/download", headers=_auth(r1)).status_code == 200

    # Attachments whose business_type has no form are readable only by the uploader.
    up2 = client.post("/api/v1/attachments", headers=_auth(r1),
                      data={"tenant_code": "acme", "form_code": "F1",
                            "business_type": "no_form_entity", "business_id": "x1",
                            "field_code": "files"},
                      files={"file": ("loose.txt", b"loose", "text/plain")})
    assert up2.status_code == 200, up2.text
    att2 = up2.json()["data"]["id"]
    assert client.get(f"/api/v1/attachments/{att2}/download", headers=_auth(r2)).status_code == 403
    assert client.get(f"/api/v1/attachments/{att2}/download", headers=_auth(r1)).status_code == 200
