"""Feishu adapter contract tests (S9) mirroring tests/test_adapters_contract.py."""
from __future__ import annotations

import hashlib
import hmac
import json
from types import SimpleNamespace

import httpx
import pytest

from app.adapters.base import (
    AdapterContext, ApprovalSpec, AutomationSpec, DashboardSpec, FieldSpec,
    FormSpec, PlatformError, QuerySpec, RoleSpec, TableSpec, ViewSpec,
)
from app.adapters.capabilities import DEFAULT_CAPABILITY_MATRIX
from app.adapters.feishu import (
    FeishuAdapter, FeishuGateway, HttpFeishuGateway, InMemoryFeishuGateway,
)
from app.adapters.memory import MemoryAdapter

TENANT = 1001
OTHER_TENANT = 2002
TOKEN_PATH = "/open-apis/auth/v3/tenant_access_token/internal"


@pytest.fixture
def gateway():
    return InMemoryFeishuGateway()


@pytest.fixture
def adapter(gateway):
    return FeishuAdapter(gateway=gateway)


@pytest.fixture
def ctx():
    return AdapterContext(tenant_id=TENANT, platform="feishu")


@pytest.fixture
def other_ctx():
    return AdapterContext(tenant_id=OTHER_TENANT, platform="feishu")


async def _make_table(adapter, ctx, key="mold_project"):
    fields = [FieldSpec(key="mold_no", label="模号", type="string", required=True),
              FieldSpec(key="status", label="状态", type="enum", options=["open", "closed"])]
    return await adapter.create_table(ctx, TableSpec(key=key, name=key, label="模具项目", fields=fields))


async def _expect_error(coro, *, code=None, raw_status=None, retryable=None, message=None):
    with pytest.raises(PlatformError) as exc:
        await coro
    err = exc.value
    if code is not None:
        assert err.code == code
    if raw_status is not None:
        assert err.raw_status == raw_status
    if retryable is not None:
        assert err.retryable is retryable
    if message is not None:
        assert err.message == message
    return err


# --- tables / fields / records ---------------------------------------------
async def test_table_and_field_creation(adapter, ctx):
    ref = await _make_table(adapter, ctx)
    assert ref.table_id and ref.name == "mold_project" and ref.key == "mold_project"
    other = await _make_table(adapter, ctx, key="mold_task")
    assert other.table_id != ref.table_id

    refs = await adapter.create_fields(ctx, ref, [
        FieldSpec(key="priority", label="优先级", type="integer", required=False)])
    assert set(refs) == {"priority"}
    assert refs["priority"].field_id
    assert refs["priority"].key == "priority"
    assert refs["priority"].name == "优先级"
    # re-declaring an existing field key keeps the stable field id
    again = await adapter.create_fields(ctx, ref, [FieldSpec(key="priority", label="优先级", type="integer")])
    assert again["priority"].field_id == refs["priority"].field_id


async def test_record_crud_version_and_404(adapter, ctx):
    ref = await _make_table(adapter, ctx)
    created = await adapter.create_record(ctx, ref, {"mold_no": "M-001", "status": "open"})
    assert created.id and created.version == 1 and created.created_at and created.updated_at
    assert created.fields == {"mold_no": "M-001", "status": "open"}

    fetched = await adapter.get_record(ctx, ref, created.id)
    assert fetched.id == created.id and fetched.fields["mold_no"] == "M-001"

    updated = await adapter.update_record(ctx, ref, created.id, {"status": "closed"}, version=1)
    assert updated.version == 2 and updated.fields == {"mold_no": "M-001", "status": "closed"}
    assert updated.updated_at >= created.updated_at

    await _expect_error(adapter.update_record(ctx, ref, created.id, {"status": "open"}, version=1),
                        code="CONFLICT", raw_status=409, retryable=False)

    updated_again = await adapter.update_record(ctx, ref, created.id, {"qty": 3}, version=None)
    assert updated_again.version == 3 and updated_again.fields["qty"] == 3

    await _expect_error(adapter.get_record(ctx, ref, "rec_missing"),
                        code="NOT_FOUND", raw_status=404, retryable=False)
    await _expect_error(adapter.update_record(ctx, ref, "rec_missing", {"status": "open"}), raw_status=404)

    await adapter.delete_record(ctx, ref, created.id)
    await _expect_error(adapter.get_record(ctx, ref, created.id), raw_status=404)
    await adapter.delete_record(ctx, ref, created.id)  # idempotent
    missing_table = type(ref)(table_id="tbl_missing", name="", key="")
    await _expect_error(adapter.create_record(ctx, missing_table, {"a": 1}), raw_status=404)


async def test_list_records_filter_order_pagination(adapter, ctx):
    ref = await _make_table(adapter, ctx)
    for row in [
        {"mold_no": "M-01", "status": "open", "seq": 1},
        {"mold_no": "M-02", "status": "closed", "seq": 2},
        {"mold_no": "M-03", "status": "open", "seq": 3},
        {"mold_no": "M-04", "status": "open", "seq": 4},
        {"mold_no": "M-05", "status": "closed", "seq": 5},
    ]:
        await adapter.create_record(ctx, ref, row)

    open_page = await adapter.list_records(ctx, ref, QuerySpec(filters={"status": "open"}))
    assert open_page.total == 3
    assert {r.fields["mold_no"] for r in open_page.items} == {"M-01", "M-03", "M-04"}
    assert open_page.next_cursor is None

    ordered = await adapter.list_records(ctx, ref, QuerySpec(order_by=["-seq"], limit=10))
    assert [r.fields["seq"] for r in ordered.items] == [5, 4, 3, 2, 1]
    multi = await adapter.list_records(ctx, ref, QuerySpec(order_by=["status", "-seq"], limit=10))
    assert [r.fields["seq"] for r in multi.items] == [5, 2, 4, 3, 1]

    seen, cursor, pages = [], None, 0
    while True:
        page = await adapter.list_records(ctx, ref, QuerySpec(order_by=["seq"], limit=2, cursor=cursor))
        assert page.total == 5
        seen.extend(r.id for r in page.items)
        pages += 1
        cursor = page.next_cursor
        if cursor is None:
            break
    assert pages == 3 and len(seen) == 5 and len(set(seen)) == 5

    await _expect_error(adapter.list_records(ctx, ref, QuerySpec(cursor="not-a-cursor")),
                        code="VALIDATION_ERROR", raw_status=400)


# --- views / forms / permissions --------------------------------------------
async def test_views_forms_permissions(adapter, ctx):
    ref = await _make_table(adapter, ctx)
    view = await adapter.create_view(ctx, ref, ViewSpec(
        key="v_all", table_key="mold_project", name="全部项目", config={"filter": {"status": "open"}}))
    assert view["view_id"] and view["key"] == "v_all"
    assert view["table_id"] == ref.table_id and view["table_key"] == "mold_project"
    assert view["name"] == "全部项目" and view["config"] == {"filter": {"status": "open"}}

    form = await adapter.create_form(ctx, ref, FormSpec(
        key="F1", table_key="mold_project", name="新建项目",
        fields=["mold_no", "status"], config={"layout": "grid"}))
    assert form["form_id"] and form["key"] == "F1" and form["table_id"] == ref.table_id
    assert form["table_key"] == "mold_project" and form["name"] == "新建项目"
    assert form["fields"] == ["mold_no", "status"] and form["config"] == {"layout": "grid"}

    assert await adapter.set_permissions(ctx, {"table_id": ref.table_id}, [
        RoleSpec(key="R1", name="项目负责人", permissions=["read", "write"], data_scope={"dept": "own"}),
        RoleSpec(key="R2", name="查看者", permissions=["read"]),
    ]) is None

    missing_table = type(ref)(table_id="tbl_missing", name="", key="")
    await _expect_error(adapter.create_view(ctx, missing_table, ViewSpec(key="x", table_key="y")),
                        raw_status=404)


# --- messages / callbacks ---------------------------------------------------
async def test_messages_and_callbacks(adapter, gateway, ctx):
    card = await adapter.send_card(ctx, "u001", "approval_card", {"title": "待审批"},
                                   actions=[{"key": "approve", "label": "同意"}])
    assert card.message_id and card.delivered is True
    app_msg = await adapter.send_app_message(ctx, "u002", "notify_v1", {"text": "待处理任务"})
    assert app_msg.message_id and app_msg.delivered is True and card.message_id != app_msg.message_id

    assert await adapter.register_callback(ctx, "https://example.com/api/v1/platform/feishu/callback") is None
    snap = await gateway.memory.inspect_assets(ctx)
    assert snap["callback_url"] == "https://example.com/api/v1/platform/feishu/callback"
    assert [m["type"] for m in snap["messages"]] == ["card", "app_message"]

    body = json.dumps({"event_id": "evt-1", "event_type": "form.submit",
                       "tenant_id": TENANT, "data": {"record_id": "rec_1"}}).encode("utf-8")
    event = await adapter.verify_callback(None, {"Content-Type": "application/json"}, body)
    assert event.event_id == "evt-1" and event.event_type == "form.submit"
    assert event.tenant_id == TENANT and event.payload["data"] == {"record_id": "rec_1"}

    await _expect_error(adapter.verify_callback(ctx, {}, b"{not-json"),
                        code="VALIDATION_ERROR", raw_status=400)


async def test_callback_signature_verification(ctx):
    body = json.dumps({"event_id": "evt-2", "event_type": "card.action", "tenant_id": TENANT}).encode()
    good_sig = "sha256=" + hmac.new(b"s3cret", body, hashlib.sha256).hexdigest()

    adapter = FeishuAdapter(gateway=InMemoryFeishuGateway(), callback_secret="s3cret")
    await _expect_error(adapter.verify_callback(ctx, {}, body),
                        code="PLATFORM_AUTH_FAILED", raw_status=401)
    await _expect_error(adapter.verify_callback(ctx, {"x-signature": "sha256=deadbeef"}, body),
                        code="PLATFORM_AUTH_FAILED", raw_status=401)
    event = await adapter.verify_callback(ctx, {"X-Signature": good_sig}, body)
    assert event.event_id == "evt-2" and event.event_type == "card.action"


# --- approvals --------------------------------------------------------------
async def test_approvals(adapter, ctx):
    ref = await adapter.create_approval(ctx, ApprovalSpec(
        business_type="pack_switch", business_id="switch-1",
        title="切换行业包", approver="u001", fields={"from": "mold", "to": "textile"}))
    assert ref.approval_id and ref.business_type == "pack_switch" and ref.business_id == "switch-1"

    status = await adapter.query_approval(ctx, ref)
    assert status.status == "pending" and status.approval_id == ref.approval_id
    assert status.detail["title"] == "切换行业包"

    assert await adapter.cancel_approval(ctx, ref, reason="管理员撤回") is None
    status = await adapter.query_approval(ctx, ref)
    assert status.status == "cancelled" and status.detail["reason"] == "管理员撤回"

    missing = type(ref)(approval_id="appr_missing", business_type="x", business_id="y")
    await _expect_error(adapter.query_approval(ctx, missing), raw_status=404)
    await _expect_error(adapter.cancel_approval(ctx, missing), raw_status=404)


# --- identity ---------------------------------------------------------------
async def test_identity(adapter, ctx):
    users = await adapter.list_users(ctx)
    assert len(users) >= 3
    assert all(u["user_id"] and "roles" in u for u in users)

    filtered = await adapter.list_users(ctx, query="张")
    assert [u["user_id"] for u in filtered] == ["u002"]

    user = await adapter.get_user(ctx, "u001")
    assert user["user_id"] == "u001" and "tenant_admin" in user["roles"]

    assert await adapter.assign_roles(ctx, "u001", ["R1", "R2"]) is None
    assert (await adapter.get_user(ctx, "u001"))["roles"] == ["R1", "R2"]

    depts = await adapter.sync_departments(ctx)
    assert depts and all(d["dept_id"] and d["name"] for d in depts)

    await _expect_error(adapter.get_user(ctx, "u_missing"), raw_status=404)
    await _expect_error(adapter.assign_roles(ctx, "u_missing", ["R1"]), raw_status=404)


# --- automations / dashboards -----------------------------------------------
async def test_automations_and_dashboards(adapter, gateway, ctx):
    auto = await adapter.create_automation(ctx, AutomationSpec(
        key="A6", name="超期提醒",
        trigger={"type": "schedule", "cron": "0 9 * * *"},
        actions=[{"type": "notify", "template": "overdue"}],
        config={"owner": "service"}))
    assert auto["automation_id"] and auto["key"] == "A6" and auto["name"] == "超期提醒"
    assert auto["enabled"] is False

    assert await adapter.enable_automation(ctx, {"automation_id": auto["automation_id"]}, True) is None
    snap = await gateway.memory.inspect_assets(ctx)
    assert snap["automations"][auto["automation_id"]]["enabled"] is True
    assert await adapter.enable_automation(ctx, {"key": "A6"}, False) is None
    snap = await gateway.memory.inspect_assets(ctx)
    assert snap["automations"][auto["automation_id"]]["enabled"] is False

    await _expect_error(adapter.enable_automation(ctx, {"automation_id": "auto_missing"}, True), raw_status=404)

    dash = await adapter.create_dashboard(ctx, DashboardSpec(
        key="DB1", name="项目看板", config={"widgets": ["status", "overdue"]}))
    assert dash["dashboard_id"] and dash["key"] == "DB1" and dash["name"] == "项目看板"
    assert dash["config"] == {"widgets": ["status", "overdue"]}


# --- rollback cleanup -------------------------------------------------------
async def test_delete_asset_rollback(adapter, gateway, ctx):
    ref = await _make_table(adapter, ctx)
    field_refs = await adapter.create_fields(ctx, ref, [FieldSpec(key="priority", label="优先级")])
    rec = await adapter.create_record(ctx, ref, {"mold_no": "M-001"})
    view = await adapter.create_view(ctx, ref, ViewSpec(key="v_all", table_key="mold_project", name="全部"))
    form = await adapter.create_form(ctx, ref, FormSpec(key="F1", table_key="mold_project", name="新建"))
    await adapter.set_permissions(ctx, {"table_id": ref.table_id}, [RoleSpec(key="R1", permissions=["read"])])
    auto = await adapter.create_automation(ctx, AutomationSpec(key="A6", name="超期提醒"))
    dash = await adapter.create_dashboard(ctx, DashboardSpec(key="DB1", name="看板"))
    await adapter.register_callback(ctx, "https://example.com/cb")

    await adapter.delete_asset(ctx, "view", {"view_id": view["view_id"]})
    await adapter.delete_asset(ctx, "form", {"form_id": form["form_id"]})
    await adapter.delete_asset(ctx, "field", {"table_id": ref.table_id, "field_id": field_refs["priority"].field_id})
    await adapter.delete_asset(ctx, "automation", {"automation_id": auto["automation_id"]})
    await adapter.delete_asset(ctx, "dashboard", {"dashboard_id": dash["dashboard_id"]})
    await adapter.delete_asset(ctx, "permission", {"table_id": ref.table_id})
    await adapter.delete_asset(ctx, "role", {"table_id": ref.table_id})
    await adapter.delete_asset(ctx, "webhook", {})
    await adapter.delete_asset(ctx, "agent", {"agent_id": "agent_1"})
    await adapter.delete_asset(ctx, "dictionary", {"key": "dict_1"})
    await adapter.delete_asset(ctx, "table", {"table_id": ref.table_id})

    snap = await gateway.memory.inspect_assets(ctx)
    assert snap["tables"] == {} and snap["views"] == {} and snap["forms"] == {}
    assert snap["permissions"] == {} and snap["callback_url"] is None
    assert snap["automations"] == {} and snap["dashboards"] == {}

    # repeats are tolerated for rollback idempotency
    await adapter.delete_asset(ctx, "table", {"table_id": ref.table_id})
    await adapter.delete_table(ctx, ref)
    await adapter.delete_asset(ctx, "field", {"table_id": ref.table_id, "field_id": field_refs["priority"].field_id})

    await _expect_error(adapter.get_record(ctx, ref, rec.id), raw_status=404)
    await _expect_error(adapter.enable_automation(ctx, {"automation_id": auto["automation_id"]}, True),
                        raw_status=404)
    await _expect_error(adapter.delete_asset(ctx, "unknown_type", {}), code="VALIDATION_ERROR")
    await _expect_error(adapter.delete_asset(ctx, "field", {"table_id": ref.table_id}),
                        code="VALIDATION_ERROR", raw_status=400)


# --- tenant isolation -------------------------------------------------------
async def test_tenant_namespace_isolation(adapter, ctx, other_ctx):
    ref_a = await _make_table(adapter, ctx)
    ref_b = await _make_table(adapter, other_ctx)
    assert ref_a.table_id != ref_b.table_id

    rec_a = await adapter.create_record(ctx, ref_a, {"mold_no": "A-1"})
    page_b = await adapter.list_records(other_ctx, ref_b, QuerySpec())
    assert page_b.total == 0 and page_b.items == []

    await _expect_error(adapter.get_record(other_ctx, ref_a, rec_a.id), raw_status=404)
    assert (await adapter.get_record(ctx, ref_a, rec_a.id)).fields["mold_no"] == "A-1"

    approval = await adapter.create_approval(ctx, ApprovalSpec(business_type="switch", business_id="b1"))
    assert (await adapter.query_approval(ctx, approval)).status == "pending"
    await _expect_error(adapter.query_approval(other_ctx, approval), raw_status=404)

    await adapter.assign_roles(ctx, "u001", ["R1"])
    assert (await adapter.get_user(ctx, "u001"))["roles"] == ["R1"]
    assert (await adapter.get_user(other_ctx, "u001"))["roles"] != ["R1"]


# --- fault propagation ------------------------------------------------------
async def test_feishu_fault_propagation(ctx):
    memory = MemoryAdapter(platform="feishu", fail_on={"create_form"})
    adapter = FeishuAdapter(gateway=InMemoryFeishuGateway(memory=memory))
    ref = await _make_table(adapter, ctx)
    await _expect_error(adapter.create_form(ctx, ref, FormSpec(key="F1", table_key="mold_project")),
                        code="PLATFORM_OPERATION_FAILED", retryable=False, raw_status=500)
    assert await adapter.create_view(ctx, ref, ViewSpec(key="v1", table_key="mold_project"))


class _BrokenGateway:
    async def request(self, method: str, path: str, json: dict | None = None,
                      params: dict | None = None) -> dict:
        raise RuntimeError("transport exploded")


async def test_unexpected_gateway_exception_becomes_retryable_platform_error(ctx):
    adapter = FeishuAdapter(gateway=_BrokenGateway())
    await _expect_error(adapter.list_users(ctx),
                        code="PLATFORM_OPERATION_FAILED", retryable=True, raw_status=0)


# --- capabilities / in-memory gateway ----------------------------------------
async def test_capabilities_and_inmemory_gateway(gateway, adapter, ctx):
    caps = await adapter.capabilities(ctx)
    assert caps == DEFAULT_CAPABILITY_MATRIX["feishu"]
    assert caps["table.create"] == caps["automation.native"] == caps["dashboard"] == "native"
    assert caps["unique.field"] == "service_fallback" and adapter.platform == "feishu"
    assert isinstance(gateway, FeishuGateway) and isinstance(HttpFeishuGateway(), FeishuGateway)

    res = await gateway.request("POST", TOKEN_PATH, json={"app_id": "a", "app_secret": "b"})
    assert res == {"tenant_access_token": "inmem-feishu-token", "expire": 7200}
    assert gateway.token_requests == 1
    await _expect_error(gateway.request("GET", "/open-apis/unknown/path"),
                        code="PLATFORM_OPERATION_FAILED", raw_status=404)


# --- HTTP gateway transport -------------------------------------------------
async def test_http_gateway_token_cache_retry_and_errors(ctx):
    calls = {"token": 0, "departments": 0, "users": 0, "flows": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == TOKEN_PATH:
            calls["token"] += 1
            assert json.loads(request.content) == {"app_id": "app", "app_secret": "sec"}
            return httpx.Response(200, json={"code": 0, "tenant_access_token": "tok-1", "expire": 7200})
        assert request.headers["authorization"] == "Bearer tok-1"
        if path == "/open-apis/contact/v3/departments":
            calls["departments"] += 1
            if calls["departments"] == 1:
                return httpx.Response(503, json={"msg": "unavailable"})
            return httpx.Response(200, json={"departments": [{"dept_id": "d1"}]})
        if path == "/open-apis/contact/v3/users/u401":
            calls["users"] += 1
            return httpx.Response(401, json={"msg": "bad token"})
        if path == "/open-apis/automation/v1/flows":
            calls["flows"] += 1
            return httpx.Response(200, json={"code": 99991400, "msg": "rate limited"})
        return httpx.Response(500, json={"msg": "unexpected path"})

    gw = HttpFeishuGateway(app_id="app", app_secret="sec", base_url="https://open.feishu.test",
                           transport=httpx.MockTransport(handler), backoff_base=0.0, max_retries=2)
    adapter = FeishuAdapter(gateway=gw)
    try:
        # first call: 503 then success after one retry; token fetched once and cached
        assert await adapter.sync_departments(ctx) == [{"dept_id": "d1"}]
        assert calls == {"token": 1, "departments": 2, "users": 0, "flows": 0}
        assert await adapter.sync_departments(ctx) == [{"dept_id": "d1"}]
        assert calls["token"] == 1 and calls["departments"] == 3

        # 401 is not retried and maps to PLATFORM_AUTH_FAILED
        await _expect_error(adapter.get_user(ctx, "u401"),
                            code="PLATFORM_AUTH_FAILED", retryable=False, raw_status=401)
        assert calls["users"] == 1

        # Feishu rate-limit error code is retried then surfaced as PLATFORM_RATE_LIMITED
        await _expect_error(adapter.create_automation(ctx, AutomationSpec(key="A1", name="x")),
                            code="PLATFORM_RATE_LIMITED", retryable=True, raw_status=429)
        assert calls["flows"] == 3  # initial attempt + 2 retries
    finally:
        await gw.aclose()


async def test_http_gateway_error_normalization(ctx):
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == TOKEN_PATH:
            return httpx.Response(200, json={"code": 0, "tenant_access_token": "tok", "expire": 7200})
        if path == "/open-apis/contact/v3/users/u404": return httpx.Response(404, json={"msg": "not found"})
        if path == "/open-apis/contact/v3/users/u-biz":
            return httpx.Response(200, json={"code": 1254040, "msg": "record not found"})
        if path == "/open-apis/contact/v3/users/u-auth":
            return httpx.Response(200, json={"code": 99991663, "msg": "invalid token"})
        if path == "/open-apis/contact/v3/users/u-badjson": return httpx.Response(200, text="<html>oops</html>")
        if path == "/open-apis/contact/v3/users/u-500": return httpx.Response(500, text="boom")
        return httpx.Response(400, json={"msg": "bad request"})

    gw = HttpFeishuGateway(app_id="app", app_secret="sec", base_url="https://open.feishu.test",
                           transport=httpx.MockTransport(handler), backoff_base=0.0, max_retries=0)
    adapter = FeishuAdapter(gateway=gw)
    try:
        await _expect_error(adapter.get_user(ctx, "u404"), code="NOT_FOUND", retryable=False, raw_status=404)
        await _expect_error(adapter.get_user(ctx, "u-biz"), code="PLATFORM_OPERATION_FAILED",
                            retryable=False, raw_status=200, message="record not found")
        await _expect_error(adapter.get_user(ctx, "u-auth"), code="PLATFORM_AUTH_FAILED",
                            retryable=False, raw_status=401)
        await _expect_error(adapter.get_user(ctx, "u-badjson"), code="PLATFORM_OPERATION_FAILED",
                            retryable=False)
        await _expect_error(adapter.get_user(ctx, "u-500"), code="PLATFORM_OPERATION_FAILED",
                            retryable=True, raw_status=500)
        await _expect_error(adapter.get_user(ctx, "u400"), code="PLATFORM_OPERATION_FAILED",
                            retryable=False, raw_status=400, message="bad request")
    finally:
        await gw.aclose()


async def test_http_gateway_env_ref_credentials_and_missing(monkeypatch):
    monkeypatch.setenv("FEISHU_TEST_APP_ID", "env-app")
    monkeypatch.setenv("FEISHU_TEST_APP_SECRET", "env-secret")
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == TOKEN_PATH:
            seen.update(json.loads(request.content))
            return httpx.Response(200, json={"code": 0, "tenant_access_token": "tok-env", "expire": 7200})
        assert request.headers["authorization"] == "Bearer tok-env"
        return httpx.Response(200, json={"departments": []})

    settings = SimpleNamespace(feishu_app_id_ref="env:FEISHU_TEST_APP_ID", feishu_app_secret_ref="env:FEISHU_TEST_APP_SECRET")
    gw = HttpFeishuGateway(transport=httpx.MockTransport(handler), settings=settings, backoff_base=0.0)
    try:
        assert await gw.request("GET", "/open-apis/contact/v3/departments") == {"departments": []}
        assert seen == {"app_id": "env-app", "app_secret": "env-secret"}
    finally:
        await gw.aclose()

    missing_gw = HttpFeishuGateway(transport=httpx.MockTransport(lambda r: httpx.Response(500)),
                                   settings=SimpleNamespace(feishu_app_id_ref="", feishu_app_secret_ref=""))
    try:
        await _expect_error(missing_gw.request("GET", "/open-apis/contact/v3/departments"),
                            code="PLATFORM_AUTH_FAILED", raw_status=401)
    finally:
        await missing_gw.aclose()


async def test_http_gateway_token_failure_maps_to_auth_error(ctx):
    handler = lambda request: httpx.Response(200, json={"code": 10003, "msg": "invalid app credentials"})
    gw = HttpFeishuGateway(app_id="a", app_secret="b", transport=httpx.MockTransport(handler),
                           backoff_base=0.0)
    adapter = FeishuAdapter(gateway=gw)
    try:
        await _expect_error(adapter.sync_departments(ctx),
                            code="PLATFORM_AUTH_FAILED", retryable=False, raw_status=401)
    finally:
        await gw.aclose()
