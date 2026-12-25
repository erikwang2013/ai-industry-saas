"""WeCom adapter contract tests (S9): WeComAdapter + in-memory/HTTP gateways."""
from __future__ import annotations

import hashlib
import hmac
import json

import httpx
import pytest

from app.adapters.base import (
    AdapterContext, ApprovalSpec, AutomationSpec, DashboardSpec, FieldSpec,
    FormSpec, PlatformError, QuerySpec, RoleSpec, TableSpec, ViewSpec,
)
from app.adapters.capabilities import DEFAULT_CAPABILITY_MATRIX
from app.adapters.memory import MemoryAdapter
from app.adapters.wecom import (
    HttpWeComGateway, InMemoryWeComGateway, WeComAdapter, WeComGateway,
)
from app.config import Settings

TENANT = 1001
OTHER_TENANT = 2002


@pytest.fixture
def adapter():
    return WeComAdapter(gateway=InMemoryWeComGateway())


@pytest.fixture
def ctx():
    return AdapterContext(tenant_id=TENANT, platform="wecom")


@pytest.fixture
def other_ctx():
    return AdapterContext(tenant_id=OTHER_TENANT, platform="wecom")


async def _make_table(adapter, ctx, key="mold_project"):
    spec = TableSpec(
        key=key, name=key, label="模具项目",
        fields=[
            FieldSpec(key="mold_no", label="模号", type="string", required=True),
            FieldSpec(key="status", label="状态", type="enum", options=["open", "closed"]),
        ],
    )
    return await adapter.create_table(ctx, spec)


# --- tables / fields / records ---------------------------------------------

async def test_table_and_field_creation(adapter, ctx):
    ref = await _make_table(adapter, ctx)
    assert ref.table_id
    assert ref.name == "mold_project"
    assert ref.key == "mold_project"

    other = await _make_table(adapter, ctx, key="mold_task")
    assert other.table_id != ref.table_id

    refs = await adapter.create_fields(ctx, ref, [
        FieldSpec(key="priority", label="优先级", type="integer", required=False),
    ])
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
    assert created.id
    assert created.version == 1
    assert created.created_at and created.updated_at
    assert created.fields == {"mold_no": "M-001", "status": "open"}

    fetched = await adapter.get_record(ctx, ref, created.id)
    assert fetched.id == created.id
    assert fetched.fields["mold_no"] == "M-001"

    updated = await adapter.update_record(ctx, ref, created.id, {"status": "closed"}, version=1)
    assert updated.version == 2
    assert updated.fields == {"mold_no": "M-001", "status": "closed"}
    assert updated.updated_at >= created.updated_at

    with pytest.raises(PlatformError) as exc:
        await adapter.update_record(ctx, ref, created.id, {"status": "open"}, version=1)
    assert exc.value.code == "CONFLICT"
    assert exc.value.raw_status == 409
    assert exc.value.retryable is False

    updated_again = await adapter.update_record(ctx, ref, created.id, {"qty": 3}, version=None)
    assert updated_again.version == 3
    assert updated_again.fields["qty"] == 3

    with pytest.raises(PlatformError) as exc:
        await adapter.get_record(ctx, ref, "rec_missing")
    assert exc.value.code == "NOT_FOUND"
    assert exc.value.retryable is False
    assert exc.value.raw_status == 404

    with pytest.raises(PlatformError) as exc:
        await adapter.update_record(ctx, ref, "rec_missing", {"status": "open"})
    assert exc.value.raw_status == 404

    await adapter.delete_record(ctx, ref, created.id)
    with pytest.raises(PlatformError) as exc:
        await adapter.get_record(ctx, ref, created.id)
    assert exc.value.raw_status == 404
    await adapter.delete_record(ctx, ref, created.id)  # idempotent

    with pytest.raises(PlatformError) as exc:
        await adapter.create_record(ctx, type(ref)(table_id="tbl_missing", name="", key=""), {"a": 1})
    assert exc.value.raw_status == 404


async def test_list_records_filter_order_pagination(adapter, ctx):
    ref = await _make_table(adapter, ctx)
    rows = [
        {"mold_no": "M-01", "status": "open", "seq": 1},
        {"mold_no": "M-02", "status": "closed", "seq": 2},
        {"mold_no": "M-03", "status": "open", "seq": 3},
        {"mold_no": "M-04", "status": "open", "seq": 4},
        {"mold_no": "M-05", "status": "closed", "seq": 5},
    ]
    for row in rows:
        await adapter.create_record(ctx, ref, row)

    open_page = await adapter.list_records(ctx, ref, QuerySpec(filters={"status": "open"}))
    assert open_page.total == 3
    assert {r.fields["mold_no"] for r in open_page.items} == {"M-01", "M-03", "M-04"}
    assert open_page.next_cursor is None

    ordered = await adapter.list_records(ctx, ref, QuerySpec(order_by=["-seq"], limit=10))
    assert [r.fields["seq"] for r in ordered.items] == [5, 4, 3, 2, 1]

    multi = await adapter.list_records(ctx, ref, QuerySpec(order_by=["status", "-seq"], limit=10))
    assert [r.fields["seq"] for r in multi.items] == [5, 2, 4, 3, 1]

    seen: list[str] = []
    cursor = None
    pages = 0
    while True:
        page = await adapter.list_records(ctx, ref, QuerySpec(order_by=["seq"], limit=2, cursor=cursor))
        assert page.total == 5
        seen.extend(r.id for r in page.items)
        pages += 1
        cursor = page.next_cursor
        if cursor is None:
            break
    assert pages == 3
    assert len(seen) == 5 and len(set(seen)) == 5

    with pytest.raises(PlatformError) as exc:
        await adapter.list_records(ctx, ref, QuerySpec(cursor="not-a-cursor"))
    assert exc.value.code == "VALIDATION_ERROR"
    assert exc.value.raw_status == 400


# --- views / forms / permissions --------------------------------------------

async def test_views_forms_permissions(adapter, ctx):
    ref = await _make_table(adapter, ctx)

    view = await adapter.create_view(ctx, ref, ViewSpec(
        key="v_all", table_key="mold_project", name="全部项目", config={"filter": {"status": "open"}}))
    assert view["view_id"]
    assert view["key"] == "v_all"
    assert view["table_id"] == ref.table_id
    assert view["table_key"] == "mold_project"
    assert view["config"] == {"filter": {"status": "open"}}

    form = await adapter.create_form(ctx, ref, FormSpec(
        key="F1", table_key="mold_project", name="新建项目",
        fields=["mold_no", "status"], config={"layout": "grid"}))
    assert form["form_id"]
    assert form["key"] == "F1"
    assert form["table_id"] == ref.table_id
    assert form["fields"] == ["mold_no", "status"]
    assert form["config"] == {"layout": "grid"}

    assert await adapter.set_permissions(ctx, {"table_id": ref.table_id}, [
        RoleSpec(key="R1", name="项目负责人", permissions=["read", "write"], data_scope={"dept": "own"}),
        RoleSpec(key="R2", name="查看者", permissions=["read"]),
    ]) is None

    with pytest.raises(PlatformError) as exc:
        await adapter.create_view(ctx, type(ref)(table_id="tbl_missing", name="", key=""), ViewSpec(key="x", table_key="y"))
    assert exc.value.raw_status == 404


# --- messages / callbacks ---------------------------------------------------

async def test_messages_and_callbacks(adapter, ctx):
    card = await adapter.send_card(ctx, "u001", "approval_card", {"title": "待审批"},
                                   actions=[{"key": "approve", "label": "同意"}])
    assert card.message_id and card.delivered is True
    app_msg = await adapter.send_app_message(ctx, "u002", "notify_v1", {"text": "待处理任务"})
    assert app_msg.message_id and app_msg.delivered is True
    assert card.message_id != app_msg.message_id

    assert await adapter.register_callback(ctx, "https://example.com/api/v1/platform/wecom/callback") is None

    body = json.dumps({
        "event_id": "evt-1", "event_type": "form.submit",
        "tenant_id": TENANT, "data": {"record_id": "rec_1"},
    }).encode("utf-8")
    event = await adapter.verify_callback(None, {"Content-Type": "application/json"}, body)
    assert event.event_id == "evt-1"
    assert event.event_type == "form.submit"
    assert event.tenant_id == TENANT
    assert event.payload["data"] == {"record_id": "rec_1"}

    with pytest.raises(PlatformError) as exc:
        await adapter.verify_callback(ctx, {}, b"{not-json")
    assert exc.value.code == "VALIDATION_ERROR"
    assert exc.value.raw_status == 400


async def test_callback_signature_verification(ctx):
    body = json.dumps({"event_id": "evt-2", "event_type": "card.action", "tenant_id": TENANT}).encode()
    good_sig = "sha256=" + hmac.new(b"s3cret", body, hashlib.sha256).hexdigest()

    for adapter in (
        MemoryAdapter(platform="wecom", callback_secret="s3cret"),
        WeComAdapter(gateway=InMemoryWeComGateway(), callback_secret="s3cret"),
    ):
        with pytest.raises(PlatformError) as exc:
            await adapter.verify_callback(ctx, {}, body)
        assert exc.value.code == "PLATFORM_AUTH_FAILED"
        assert exc.value.raw_status == 401
        with pytest.raises(PlatformError):
            await adapter.verify_callback(ctx, {"x-signature": "sha256=deadbeef"}, body)

        event = await adapter.verify_callback(ctx, {"X-Signature": good_sig}, body)
        assert event.event_id == "evt-2"
        assert event.event_type == "card.action"


# --- approvals --------------------------------------------------------------

async def test_approvals(adapter, ctx):
    ref = await adapter.create_approval(ctx, ApprovalSpec(
        business_type="pack_switch", business_id="switch-1",
        title="切换行业包", approver="u001", fields={"from": "mold", "to": "textile"}))
    assert ref.approval_id
    assert ref.business_type == "pack_switch"
    assert ref.business_id == "switch-1"

    status = await adapter.query_approval(ctx, ref)
    assert status.status == "pending"
    assert status.approval_id == ref.approval_id
    assert status.detail["title"] == "切换行业包"

    assert await adapter.cancel_approval(ctx, ref, reason="管理员撤回") is None
    status = await adapter.query_approval(ctx, ref)
    assert status.status == "cancelled"
    assert status.detail["reason"] == "管理员撤回"

    missing = type(ref)(approval_id="appr_missing", business_type="x", business_id="y")
    with pytest.raises(PlatformError) as exc:
        await adapter.query_approval(ctx, missing)
    assert exc.value.raw_status == 404
    with pytest.raises(PlatformError) as exc:
        await adapter.cancel_approval(ctx, missing)
    assert exc.value.raw_status == 404


# --- identity ---------------------------------------------------------------

async def test_identity(adapter, ctx):
    users = await adapter.list_users(ctx)
    assert len(users) >= 3
    assert all(u["user_id"] and "roles" in u for u in users)

    filtered = await adapter.list_users(ctx, query="张")
    assert [u["user_id"] for u in filtered] == ["u002"]

    user = await adapter.get_user(ctx, "u001")
    assert user["user_id"] == "u001"
    assert "tenant_admin" in user["roles"]

    assert await adapter.assign_roles(ctx, "u001", ["R1", "R2"]) is None
    assert (await adapter.get_user(ctx, "u001"))["roles"] == ["R1", "R2"]

    depts = await adapter.sync_departments(ctx)
    assert depts and all(d["dept_id"] and d["name"] for d in depts)

    with pytest.raises(PlatformError) as exc:
        await adapter.get_user(ctx, "u_missing")
    assert exc.value.raw_status == 404
    with pytest.raises(PlatformError) as exc:
        await adapter.assign_roles(ctx, "u_missing", ["R1"])
    assert exc.value.raw_status == 404


# --- automations / dashboards -----------------------------------------------

async def test_automations_and_dashboards(adapter, ctx):
    auto = await adapter.create_automation(ctx, AutomationSpec(
        key="A6", name="超期提醒",
        trigger={"type": "schedule", "cron": "0 9 * * *"},
        actions=[{"type": "notify", "template": "overdue"}],
        config={"owner": "service"}))
    assert auto["automation_id"]
    assert auto["key"] == "A6"
    assert auto["name"] == "超期提醒"
    assert auto["enabled"] is False

    assert await adapter.enable_automation(ctx, {"automation_id": auto["automation_id"]}, True) is None
    assert await adapter.enable_automation(ctx, {"key": "A6"}, False) is None

    with pytest.raises(PlatformError) as exc:
        await adapter.enable_automation(ctx, {"automation_id": "auto_missing"}, True)
    assert exc.value.raw_status == 404

    dash = await adapter.create_dashboard(ctx, DashboardSpec(
        key="DB1", name="项目看板", config={"widgets": ["status", "overdue"]}))
    assert dash["dashboard_id"]
    assert dash["key"] == "DB1"
    assert dash["name"] == "项目看板"
    assert dash["config"] == {"widgets": ["status", "overdue"]}


# --- rollback cleanup -------------------------------------------------------

async def test_delete_asset_rollback(adapter, ctx):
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
    await adapter.delete_asset(ctx, "webhook", {})
    await adapter.delete_asset(ctx, "agent", {"agent_id": "agent_1"})
    await adapter.delete_asset(ctx, "dictionary", {"key": "dict_1"})
    await adapter.delete_asset(ctx, "table", {"table_id": ref.table_id})

    # repeats are tolerated for rollback idempotency
    await adapter.delete_asset(ctx, "table", {"table_id": ref.table_id})
    await adapter.delete_table(ctx, ref)

    with pytest.raises(PlatformError) as exc:
        await adapter.get_record(ctx, ref, rec.id)
    assert exc.value.raw_status == 404
    with pytest.raises(PlatformError) as exc:
        await adapter.enable_automation(ctx, {"automation_id": auto["automation_id"]}, True)
    assert exc.value.raw_status == 404

    with pytest.raises(PlatformError) as exc:
        await adapter.delete_asset(ctx, "unknown_type", {})
    assert exc.value.code == "VALIDATION_ERROR"


# --- tenant isolation -------------------------------------------------------

async def test_tenant_namespace_isolation(adapter, ctx, other_ctx):
    ref_a = await _make_table(adapter, ctx)
    ref_b = await _make_table(adapter, other_ctx)
    assert ref_a.table_id != ref_b.table_id

    rec_a = await adapter.create_record(ctx, ref_a, {"mold_no": "A-1"})
    page_b = await adapter.list_records(other_ctx, ref_b, QuerySpec())
    assert page_b.total == 0
    assert page_b.items == []

    with pytest.raises(PlatformError) as exc:
        await adapter.get_record(other_ctx, ref_a, rec_a.id)
    assert exc.value.raw_status == 404
    assert (await adapter.get_record(ctx, ref_a, rec_a.id)).fields["mold_no"] == "A-1"

    approval = await adapter.create_approval(ctx, ApprovalSpec(business_type="switch", business_id="b1"))
    assert (await adapter.query_approval(ctx, approval)).status == "pending"
    with pytest.raises(PlatformError) as exc:
        await adapter.query_approval(other_ctx, approval)
    assert exc.value.raw_status == 404

    await adapter.assign_roles(ctx, "u001", ["R1"])
    assert (await adapter.get_user(ctx, "u001"))["roles"] == ["R1"]
    assert (await adapter.get_user(other_ctx, "u001"))["roles"] != ["R1"]


# --- fault injection --------------------------------------------------------

async def test_fault_propagation(ctx):
    memory = MemoryAdapter(platform="wecom", fail_on={"create_form"})
    adapter = WeComAdapter(gateway=InMemoryWeComGateway(memory=memory))
    ref = await _make_table(adapter, ctx)
    with pytest.raises(PlatformError) as exc:
        await adapter.create_form(ctx, ref, FormSpec(key="F1", table_key="mold_project"))
    assert exc.value.code == "PLATFORM_OPERATION_FAILED"
    assert exc.value.retryable is False
    assert exc.value.raw_status == 500


async def test_unexpected_gateway_error_wrapped(ctx):
    class BrokenGateway:
        async def request(self, method, path, json=None, params=None):
            raise RuntimeError("boom")

    adapter = WeComAdapter(gateway=BrokenGateway())
    with pytest.raises(PlatformError) as exc:
        await adapter.list_users(ctx)
    assert exc.value.code == "PLATFORM_OPERATION_FAILED"
    assert exc.value.retryable is True
    assert exc.value.raw_status == 0


# --- capabilities / in-memory gateway ---------------------------------------

async def test_capabilities_and_gateway_protocols(ctx):
    adapter = WeComAdapter(gateway=InMemoryWeComGateway())
    caps = await adapter.capabilities(ctx)
    assert caps == DEFAULT_CAPABILITY_MATRIX["wecom"]
    assert caps["table.create"] == "workaround"
    assert caps["form.callback"] == "service_fallback"
    assert caps["dashboard"] == "service_fallback"
    assert caps["automation.native"] == "service_fallback"
    assert adapter.platform == "wecom"

    assert isinstance(InMemoryWeComGateway(), WeComGateway)
    assert isinstance(HttpWeComGateway(), WeComGateway)
    assert isinstance(WeComAdapter().gateway, HttpWeComGateway)


async def test_in_memory_gateway_token():
    gateway = InMemoryWeComGateway()
    res = await gateway.request("POST", "/cgi-bin/gettoken",
                                params={"corpid": "c", "corpsecret": "s"})
    assert res["access_token"] and res["expires_in"] == 7200
    assert gateway.token_requests == 1


# --- HTTP gateway transport -------------------------------------------------

async def test_http_gateway_token_cache_retry_and_auth(ctx):
    calls = {"token": 0, "departments": 0, "users": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/cgi-bin/gettoken":
            calls["token"] += 1
            assert request.url.params["corpid"] == "corp"
            assert request.url.params["corpsecret"] == "secret"
            return httpx.Response(200, json={"errcode": 0, "errmsg": "ok",
                                             "access_token": "tok-1", "expires_in": 7200})
        assert request.url.params["access_token"] == "tok-1"
        if path == "/cgi-bin/department/list":
            calls["departments"] += 1
            if calls["departments"] == 1:
                return httpx.Response(503, json={"errmsg": "busy"})
            return httpx.Response(200, json={"errcode": 0, "errmsg": "ok",
                                             "departments": [{"dept_id": "d1", "name": "总部"}]})
        if path == "/cgi-bin/user/get":
            calls["users"] += 1
            return httpx.Response(401, json={"errmsg": "bad token"})
        return httpx.Response(500, json={"errmsg": "unexpected path"})

    gateway = HttpWeComGateway(
        corp_id="corp", secret="secret", base_url="https://qyapi.weixin.test",
        transport=httpx.MockTransport(handler), backoff_base=0.0, max_retries=2,
    )
    adapter = WeComAdapter(gateway=gateway)
    try:
        assert await adapter.sync_departments(ctx) == [{"dept_id": "d1", "name": "总部"}]
        assert calls == {"token": 1, "departments": 2, "users": 0}

        assert await adapter.sync_departments(ctx) == [{"dept_id": "d1", "name": "总部"}]
        assert calls["token"] == 1  # cached

        with pytest.raises(PlatformError) as exc:
            await adapter.get_user(ctx, "u404")
        assert exc.value.code == "PLATFORM_AUTH_FAILED"
        assert exc.value.retryable is False
        assert exc.value.raw_status == 401
        assert calls["users"] == 1  # 401 is not retried
    finally:
        await gateway.aclose()


async def test_http_gateway_rate_limited(ctx):
    calls = {"departments": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/cgi-bin/gettoken":
            return httpx.Response(200, json={"errcode": 0, "access_token": "tok",
                                             "expires_in": 7200})
        calls["departments"] += 1
        return httpx.Response(429, json={"errmsg": "slow down"})

    gateway = HttpWeComGateway(
        corp_id="corp", secret="secret", base_url="https://qyapi.weixin.test",
        transport=httpx.MockTransport(handler), backoff_base=0.0, max_retries=2,
    )
    adapter = WeComAdapter(gateway=gateway)
    try:
        with pytest.raises(PlatformError) as exc:
            await adapter.sync_departments(ctx)
        assert exc.value.code == "PLATFORM_RATE_LIMITED"
        assert exc.value.retryable is True
        assert exc.value.raw_status == 429
        assert calls["departments"] == 3  # 1 + max_retries
    finally:
        await gateway.aclose()


async def test_http_gateway_errcode_normalization(ctx):
    state = {"errcode": 40001, "errmsg": "invalid credential", "calls": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/cgi-bin/gettoken":
            return httpx.Response(200, json={"errcode": 0, "access_token": "tok",
                                             "expires_in": 7200})
        state["calls"] += 1
        return httpx.Response(200, json={"errcode": state["errcode"], "errmsg": state["errmsg"]})

    gateway = HttpWeComGateway(
        corp_id="corp", secret="secret", base_url="https://qyapi.weixin.test",
        transport=httpx.MockTransport(handler), backoff_base=0.0, max_retries=2,
    )
    adapter = WeComAdapter(gateway=gateway)
    try:
        with pytest.raises(PlatformError) as exc:
            await adapter.sync_departments(ctx)
        assert exc.value.code == "PLATFORM_AUTH_FAILED"
        assert exc.value.retryable is False
        assert "40001" in exc.value.message
        assert state["calls"] == 1  # non-retryable errcode

        state.update(errcode=45009, errmsg="api freq out of limit", calls=0)
        with pytest.raises(PlatformError) as exc:
            await adapter.sync_departments(ctx)
        assert exc.value.code == "PLATFORM_RATE_LIMITED"
        assert exc.value.retryable is True
        assert "45009" in exc.value.message
        assert state["calls"] == 3
    finally:
        await gateway.aclose()


async def test_http_gateway_missing_credentials():
    gateway = HttpWeComGateway(
        settings=Settings(wecom_corp_id_ref="env:WECOM_TEST_MISSING_CORP_ID",
                          wecom_secret_ref="env:WECOM_TEST_MISSING_SECRET"),
    )
    try:
        with pytest.raises(PlatformError) as exc:
            await gateway.request("GET", "/cgi-bin/department/list")
        assert exc.value.code == "PLATFORM_AUTH_FAILED"
        assert exc.value.retryable is False
        assert exc.value.raw_status == 401
    finally:
        await gateway.aclose()
