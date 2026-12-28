"""Platform adapter contract tests (S9): MemoryAdapter + DingTalkAdapter (in-memory gateway)."""
from __future__ import annotations

import hashlib
import hmac
import json

import httpx
import pytest

from app.adapters import registry
from app.adapters.base import (
    AdapterContext, ApprovalSpec, AutomationSpec, DashboardSpec, FieldSpec,
    FormSpec, PlatformError, QuerySpec, RoleSpec, TableSpec, ViewSpec,
)
from app.adapters.capabilities import DEFAULT_CAPABILITY_MATRIX
from app.adapters.dingtalk import DingTalkAdapter, HttpDingTalkGateway, InMemoryDingTalkGateway
from app.adapters.feishu import FeishuAdapter, InMemoryFeishuGateway
from app.adapters.memory import MemoryAdapter
from app.adapters.wecom import WeComAdapter, InMemoryWeComGateway
from app.config import Settings

TENANT = 1001
OTHER_TENANT = 2002


@pytest.fixture(autouse=True)
def _reset_registry():
    registry.reset_adapters()
    yield
    registry.reset_adapters()


@pytest.fixture(params=["memory", "dingtalk", "feishu", "wecom"])
def adapter(request):
    if request.param == "memory":
        return MemoryAdapter(platform="dingtalk")
    if request.param == "dingtalk":
        return DingTalkAdapter(gateway=InMemoryDingTalkGateway())
    if request.param == "feishu":
        return FeishuAdapter(gateway=InMemoryFeishuGateway())
    return WeComAdapter(gateway=InMemoryWeComGateway())


@pytest.fixture
def ctx():
    return AdapterContext(tenant_id=TENANT, platform="dingtalk")


@pytest.fixture
def other_ctx():
    return AdapterContext(tenant_id=OTHER_TENANT, platform="dingtalk")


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

    assert await adapter.register_callback(ctx, "https://example.com/api/v1/platform/dingtalk/callback") is None

    body = json.dumps({
        "event_id": "evt-1", "event_type": "form.submit",
        "tenant_id": TENANT, "data": {"record_id": "rec_1"},
    }).encode("utf-8")
    with pytest.raises(PlatformError) as unsigned:
        await adapter.verify_callback(None, {"Content-Type": "application/json"}, body)
    assert unsigned.value.code == "PLATFORM_AUTH_FAILED"
    assert unsigned.value.raw_status == 401


async def test_callback_signature_verification(ctx):
    body = json.dumps({"event_id": "evt-2", "event_type": "card.action", "tenant_id": TENANT}).encode()
    good_sig = "sha256=" + hmac.new(b"s3cret", body, hashlib.sha256).hexdigest()

    for adapter in (
        MemoryAdapter(platform="dingtalk", callback_secret="s3cret"),
        DingTalkAdapter(gateway=InMemoryDingTalkGateway(), callback_secret="s3cret"),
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
        with pytest.raises(PlatformError) as bad_json:
            await adapter.verify_callback(
                ctx, {"X-Signature": "sha256=" + hmac.new(
                    b"s3cret", b"{not-json", hashlib.sha256).hexdigest()}, b"{not-json")
        assert bad_json.value.code == "VALIDATION_ERROR"

    # Native adapters no longer fall back to the unsigned placeholder parser.
    for adapter in (
        FeishuAdapter(gateway=InMemoryFeishuGateway(), callback_secret="s3cret"),
        WeComAdapter(gateway=InMemoryWeComGateway(), callback_secret="s3cret"),
    ):
        with pytest.raises(PlatformError) as exc:
            await adapter.verify_callback(ctx, {"X-Signature": good_sig}, body)
        assert exc.value.code == "PLATFORM_AUTH_FAILED"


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


async def test_memory_inspect_assets_reflects_state(ctx):
    memory = MemoryAdapter(platform="dingtalk")
    ref = await _make_table(memory, ctx)
    rec = await memory.create_record(ctx, ref, {"mold_no": "M-1"})
    await memory.set_permissions(ctx, {"table_id": ref.table_id}, [RoleSpec(key="R1", permissions=["read"])])
    auto = await memory.create_automation(ctx, AutomationSpec(key="A6", name="超期提醒"))
    await memory.enable_automation(ctx, {"automation_id": auto["automation_id"]}, True)
    await memory.register_callback(ctx, "https://example.com/cb")
    await memory.send_card(ctx, "u001", "tpl", {"a": 1})

    snap = await memory.inspect_assets(ctx)
    assert snap["errors"] == []
    assert snap["tables"][ref.table_id]["records"] == []
    snap = await memory.inspect_assets(ctx, include_records=True)
    assert snap["tables"][ref.table_id]["records"][0].id == rec.id
    scoped = await memory.inspect_assets(ctx, record_table_keys=("other",))
    assert scoped["tables"][ref.table_id]["records"] == []
    scoped = await memory.inspect_assets(ctx, record_table_keys=(ref.key,))
    assert scoped["tables"][ref.table_id]["records"][0].id == rec.id
    assert snap["callback_url"] == "https://example.com/cb"
    assert snap["permissions"][ref.table_id]["R1"]["permissions"] == ["read"]
    assert snap["automations"][auto["automation_id"]]["enabled"] is True
    assert len(snap["messages"]) == 1


# --- capabilities -----------------------------------------------------------

async def test_capabilities_dingtalk_reference(adapter, ctx):
    caps = await adapter.capabilities(ctx)
    platform = getattr(adapter, "platform", "dingtalk")
    assert caps == DEFAULT_CAPABILITY_MATRIX[platform]
    assert caps["unique.field"] == "service_fallback"
    if platform == "dingtalk":
        assert caps["table.create"] == "native"


async def test_feishu_wecom_adapter_capabilities(ctx):
    feishu = FeishuAdapter()
    wecom = WeComAdapter()
    assert FeishuAdapter.platform == "feishu"
    assert WeComAdapter.platform == "wecom"

    feishu_caps = await feishu.capabilities(ctx)
    assert feishu_caps == DEFAULT_CAPABILITY_MATRIX["feishu"]
    assert feishu_caps["table.create"] == "native"
    assert feishu_caps["automation.native"] == "native"
    assert feishu_caps["dashboard"] == "native"
    assert feishu_caps["unique.field"] == "service_fallback"

    wecom_caps = await wecom.capabilities(ctx)
    assert wecom_caps == DEFAULT_CAPABILITY_MATRIX["wecom"]
    assert wecom_caps["table.create"] == "workaround"
    assert wecom_caps["automation.native"] == "service_fallback"
    assert wecom_caps["dashboard"] == "service_fallback"
    assert wecom_caps["dashboard.native"] == "service_fallback"
    assert wecom_caps["form.callback"] == "service_fallback"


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

async def test_fault_injection_memory(ctx):
    always = MemoryAdapter(platform="dingtalk", fail_on={"create_form"})
    ref = await _make_table(always, ctx)
    with pytest.raises(PlatformError) as exc:
        await always.create_form(ctx, ref, FormSpec(key="F1", table_key="mold_project"))
    assert exc.value.code == "PLATFORM_OPERATION_FAILED"
    assert exc.value.retryable is False
    assert exc.value.raw_status == 500
    # non-failing methods still work
    assert await always.create_view(ctx, ref, ViewSpec(key="v1", table_key="mold_project"))

    nth = MemoryAdapter(platform="dingtalk", fail_on={"create_table:2"})
    await _make_table(nth, ctx)
    with pytest.raises(PlatformError) as exc:
        await _make_table(nth, ctx, key="second")
    assert exc.value.code == "PLATFORM_OPERATION_FAILED"
    await _make_table(nth, ctx, key="third")  # only the 2nd call failed

    once = MemoryAdapter(platform="dingtalk", fail_once={"send_card"})
    with pytest.raises(PlatformError) as exc:
        await once.send_card(ctx, "u001", "tpl", {})
    assert exc.value.code == "PLATFORM_OPERATION_FAILED"
    assert (await once.send_card(ctx, "u001", "tpl", {})).delivered is True

    alias = MemoryAdapter(platform="dingtalk", fail_operations=("create_record",))
    ref2 = await _make_table(alias, ctx)
    with pytest.raises(PlatformError) as exc:
        await alias.create_record(ctx, ref2, {"a": 1})
    assert exc.value.code == "PLATFORM_OPERATION_FAILED"


async def test_dingtalk_fault_propagation(ctx):
    memory = MemoryAdapter(platform="dingtalk", fail_on={"create_form"})
    adapter = DingTalkAdapter(gateway=InMemoryDingTalkGateway(memory=memory))
    ref = await _make_table(adapter, ctx)
    with pytest.raises(PlatformError) as exc:
        await adapter.create_form(ctx, ref, FormSpec(key="F1", table_key="mold_project"))
    assert exc.value.code == "PLATFORM_OPERATION_FAILED"
    assert exc.value.retryable is False
    assert exc.value.raw_status == 500


# --- HTTP gateway transport -------------------------------------------------

async def test_http_gateway_token_cache_retry_and_auth(ctx):
    calls = {"token": 0, "departments": 0, "users": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/v1.0/oauth2/accessToken":
            calls["token"] += 1
            assert json.loads(request.content) == {"appKey": "key", "appSecret": "secret"}
            return httpx.Response(200, json={"accessToken": "tok-1", "expireIn": 7200})
        assert request.headers["authorization"] == "Bearer tok-1"
        if path == "/v1.0/contact/departments":
            calls["departments"] += 1
            if calls["departments"] == 1:
                return httpx.Response(429, json={"message": "slow down"})
            return httpx.Response(200, json={"departments": [{"dept_id": "d1"}]})
        if path == "/v1.0/contact/users/u404":
            calls["users"] += 1
            return httpx.Response(401, json={"message": "bad token"})
        return httpx.Response(500, json={"message": "unexpected path"})

    gateway = HttpDingTalkGateway(
        app_key="key", app_secret="secret", base_url="https://api.dingtalk.test",
        transport=httpx.MockTransport(handler), backoff_base=0.0, max_retries=2,
    )
    adapter = DingTalkAdapter(gateway=gateway)
    try:
        assert await adapter.sync_departments(ctx) == [{"dept_id": "d1"}]
        assert calls == {"token": 1, "departments": 2, "users": 0}

        assert await adapter.sync_departments(ctx) == [{"dept_id": "d1"}]
        assert calls["token"] == 1  # cached

        with pytest.raises(PlatformError) as exc:
            await adapter.get_user(ctx, "u404")
        assert exc.value.code == "PLATFORM_AUTH_FAILED"
        assert exc.value.retryable is False
        assert exc.value.raw_status == 401
        assert calls["users"] == 1  # 401 is not retried
    finally:
        await gateway.aclose()


# --- registry ---------------------------------------------------------------

def test_registry_memory_mode_and_overrides(monkeypatch):
    monkeypatch.setattr(registry, "get_settings", lambda: Settings(adapter_mode="memory"))

    first = registry.get_adapter("dingtalk")
    assert isinstance(first, MemoryAdapter)
    assert first.platform == "dingtalk"
    assert registry.get_adapter("dingtalk") is first

    other = registry.get_adapter("wecom")
    assert isinstance(other, MemoryAdapter)
    assert other.platform == "wecom"
    assert other is not first

    custom = MemoryAdapter(platform="custom")
    registry.register_adapter("dingtalk", custom)
    assert registry.get_adapter("dingtalk") is custom

    registry.reset_adapters()
    monkeypatch.setattr(registry, "get_settings", lambda: Settings(adapter_mode="memory"))
    assert registry.get_adapter("dingtalk") is not first

    built: list[str] = []

    def factory(platform: str):
        built.append(platform)
        return MemoryAdapter(platform=f"factory-{platform}")

    registry.set_adapter_factory(factory)
    built_first = registry.get_adapter("feishu")
    assert isinstance(built_first, MemoryAdapter)
    assert built_first.platform == "factory-feishu"
    assert registry.get_adapter("feishu") is built_first
    assert built == ["feishu"]
    registry.reset_adapters()
    assert registry.get_adapter("feishu") is not built_first


@pytest.mark.parametrize("mode,cls", [
    ("dingtalk", DingTalkAdapter),
    ("feishu", FeishuAdapter),
    ("wecom", WeComAdapter),
])
def test_registry_platform_modes(monkeypatch, mode, cls):
    monkeypatch.setattr(registry, "get_settings", lambda: Settings(adapter_mode=mode))
    adapter = registry.get_adapter(mode)
    assert isinstance(adapter, cls)
    assert registry.get_adapter(mode) is adapter
