"""HTTP gateway inspect_assets tests (DingTalk/Feishu/WeCom + drift/health)."""
from __future__ import annotations

import json

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401
from app.adapters import dingtalk as dingtalk_mod
from app.adapters import feishu_gateway as feishu_mod
from app.adapters import wecom_gateway as wecom_mod
from app.adapters.base import AdapterContext, PlatformError
from app.adapters.dingtalk import DingTalkAdapter, HttpDingTalkGateway, InMemoryDingTalkGateway
from app.adapters.feishu import FeishuAdapter
from app.adapters.feishu_gateway import HttpFeishuGateway, InMemoryFeishuGateway
from app.adapters.wecom import WeComAdapter
from app.adapters.wecom_gateway import HttpWeComGateway, InMemoryWeComGateway
from app.db import Base
from app.models import Tenant
from app.v1.pack.drift import DriftService
from app.v1.pack.installer import PackEngine
from app.v1.pack.registry import PackRegistryService
from test_manifest import write_pack

SNAPSHOT_KEYS = {
    "namespace", "tables", "views", "forms", "permissions", "messages",
    "approvals", "users", "departments", "automations", "dashboards", "callback_url",
}
PLATFORMS = ("dingtalk", "feishu", "wecom")
TOKEN_PATHS = {
    "dingtalk": "/v1.0/oauth2/accessToken",
    "feishu": "/open-apis/auth/v3/tenant_access_token/internal",
    "wecom": "/cgi-bin/gettoken",
}
TOKEN_BODIES = {
    "dingtalk": {"accessToken": "tok", "expireIn": 7200},
    "feishu": {"code": 0, "tenant_access_token": "tok", "expire": 7200},
    "wecom": {"errcode": 0, "access_token": "tok", "expires_in": 7200},
}
TABLES_PATHS = {
    "dingtalk": "/v1.0/aiTable/tables",
    "feishu": "/open-apis/bitable/v1/apps/feishu_app/tables",
    "wecom": "/cgi-bin/wedoc/smartsheet/sheets",
}
TABLES_BODIES = {
    "dingtalk": {"tables": [{"tableId": "t1", "key": "orders", "name": "订单"}]},
    "feishu": {"code": 0, "data": {"items": [{"table_id": "t1", "key": "orders", "name": "订单"}]}},
    "wecom": {"sheets": [{"table_id": "t1", "key": "orders", "name": "订单"}]},
}
AUTH_RESPONSES = {
    "dingtalk": httpx.Response(401, json={"message": "bad token"}),
    "feishu": httpx.Response(200, json={"code": 99991663, "msg": "token invalid"}),
    "wecom": httpx.Response(200, json={"errcode": 40014, "errmsg": "invalid access_token"}),
}


def _json(payload: dict, status: int = 200) -> httpx.Response:
    return httpx.Response(status, json=payload)


def _gateway(kind: str, handler):
    transport = httpx.MockTransport(handler)
    if kind == "dingtalk":
        return HttpDingTalkGateway(app_key="k", app_secret="s", base_url="https://dt.test",
                                   transport=transport, backoff_base=0.0, max_retries=0)
    if kind == "feishu":
        return HttpFeishuGateway(app_id="a", app_secret="s", base_url="https://fs.test",
                                 transport=transport, backoff_base=0.0, max_retries=0)
    return HttpWeComGateway(corp_id="c", secret="s", base_url="https://wc.test",
                            transport=transport, backoff_base=0.0, max_retries=0)


async def _run_structure(kind: str, handler, seen: list, expected: dict, adapter_cls) -> None:
    gateway = _gateway(kind, handler)
    ctx = AdapterContext(tenant_id=7, platform=kind)
    try:
        snap = await gateway.inspect_assets(ctx)
        _assert_snapshot(snap, kind)
        assert all((name, token) in seen for name, token in expected.items())
        via_adapter = await adapter_cls(gateway=gateway).inspect_assets(ctx)
        assert via_adapter["namespace"] == [kind, 7]
        assert set(via_adapter["tables"]) == {"tbl_1", "tbl_2"}
    finally:
        await gateway.aclose()


def _assert_snapshot(snap: dict, platform: str, tenant_id: int = 7) -> None:
    assert set(snap) == SNAPSHOT_KEYS
    assert snap["namespace"] == [platform, tenant_id]
    assert snap["messages"] == [] and snap["callback_url"] is None
    assert set(snap["tables"]) == {"tbl_1", "tbl_2"}
    t1 = snap["tables"]["tbl_1"]
    assert (t1["key"], t1["name"], t1["label"]) == ("orders", "订单", "订单表")
    assert t1["fields"] == {"title": {
        "field_id": "fld_1", "key": "title", "name": "标题", "label": "标题",
        "type": "string", "required": True, "options": ["a"], "meta": {"min": 1}}}
    assert [r["id"] for r in t1["records"]] == ["rec_1", "rec_2"]
    assert (t1["records"][0]["fields"], t1["records"][0]["created_at"]) == ({"title": "A"}, "2026-01-01")
    assert (t1["records"][1]["fields"], t1["records"][1]["version"]) == ({"title": "B"}, 2)
    t2 = snap["tables"]["tbl_2"]
    assert (t2["key"], t2["fields"], t2["records"]) == ("items", {}, [])
    assert snap["views"]["view_1"] == {
        "view_id": "view_1", "key": "grid", "table_id": "tbl_1", "table_key": "orders",
        "name": "默认视图", "config": {"type": "grid"}}
    assert snap["forms"]["form_1"] == {
        "form_id": "form_1", "key": "intake", "table_id": "tbl_1", "table_key": "orders",
        "name": "录入", "fields": ["title"], "config": {"public": True}}
    assert snap["permissions"]["tbl_1"]["admin"] == {
        "role": "admin", "name": "管理员", "permissions": ["read", "write"], "data_scope": {"all": True}}
    assert snap["permissions"]["tbl_2"]["viewer"] == {
        "role": "viewer", "name": "只读", "permissions": ["read"], "data_scope": {"own": True}}
    assert snap["users"]["u_1"]["name"] == "张三"
    assert snap["departments"] == [{"dept_id": "d1", "name": "总部"}]
    auto, dash, appr = snap["automations"]["auto_1"], snap["dashboards"]["dash_1"], snap["approvals"]["apr_1"]
    assert (auto["automation_id"], auto["key"], auto["name"]) == ("auto_1", "flow_1", "项目通知")
    assert (dash["dashboard_id"], dash["key"], dash["name"]) == ("dash_1", "board_1", "项目看板")
    assert (appr["approval_id"], appr["key"]) == ("apr_1", "approval_flow")


async def test_dingtalk_http_inspect_assets_structure_and_pagination():
    seen: list[tuple[str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path, params = request.url.path, request.url.params
        if path == TOKEN_PATHS["dingtalk"]:
            return _json(TOKEN_BODIES["dingtalk"])
        assert request.headers["authorization"] == "Bearer tok"
        cursor = params.get("cursor")
        if path == "/v1.0/aiTable/tables":
            seen.append(("tables", cursor))
            if cursor == "t2":
                return _json({"tables": [{"tableId": "tbl_2", "key": "items", "name": "明细"}]})
            return _json({"tables": [{"tableId": "tbl_1", "key": "orders", "name": "订单",
                                      "label": "订单表"}], "nextCursor": "t2"})
        if path == "/v1.0/aiTable/tables/tbl_1/fields":
            return _json({"fields": [{"fieldId": "fld_1", "key": "title", "name": "标题",
                                      "type": "string", "required": True, "options": ["a"],
                                      "meta": {"min": 1}}]})
        if path == "/v1.0/aiTable/tables/tbl_1/records":
            seen.append(("records", cursor))
            if cursor == "r2":
                return _json({"records": [{"id": "rec_2", "fields": {"title": "B"}, "version": 2}]})
            return _json({"records": [{"id": "rec_1", "fields": {"title": "A"},
                                       "createdAt": "2026-01-01", "version": 1}], "nextCursor": "r2"})
        if path == "/v1.0/aiTable/tables/tbl_1/views":
            return _json({"views": [{"viewId": "view_1", "key": "grid", "name": "默认视图",
                                     "config": {"type": "grid"}}]})
        if path == "/v1.0/aiTable/tables/tbl_1/forms":
            return _json({"forms": [{"formId": "form_1", "key": "intake", "name": "录入",
                                     "fields": ["title"], "config": {"public": True}}]})
        if path == "/v1.0/aiTable/resources/tbl_1/permissions":
            return _json({"permissions": [{"key": "admin", "name": "管理员", "permissions": ["read", "write"],
                                           "data_scope": {"all": True}}]})
        if path == "/v1.0/aiTable/resources/tbl_2/permissions":
            return _json({"permissions": {"viewer": {"role": "viewer", "name": "只读",
                                                      "permissions": ["read"],
                                                      "data_scope": {"own": True}}}})
        if path.startswith("/v1.0/aiTable/tables/tbl_2/"):
            return _json({path.rsplit("/", 1)[-1]: []})
        extras = {
            "/v1.0/contact/users": {"users": [{"user_id": "u_1", "name": "张三"}]},
            "/v1.0/contact/departments": {"departments": [{"dept_id": "d1", "name": "总部"}]},
            "/v1.0/automation/flows": {"automations": [
                {"automationId": "auto_1", "key": "flow_1", "name": "项目通知"}]},
            "/v1.0/dashboard/dashboards": {"dashboards": [
                {"dashboardId": "dash_1", "key": "board_1", "name": "项目看板"}]},
            "/v1.0/workflow/processInstances": {"approvals": [
                {"approvalId": "apr_1", "key": "approval_flow"}]},
        }
        if path in extras:
            return _json(extras[path])
        return httpx.Response(404, json={"message": "not found"})

    await _run_structure("dingtalk", handler, seen, {"tables": "t2", "records": "r2"}, DingTalkAdapter)


async def test_feishu_http_inspect_assets_structure_data_envelope_and_pagination():
    base = "/open-apis/bitable/v1/apps/feishu_app"
    seen: list[tuple[str, str | None]] = []

    def ok(data: dict) -> httpx.Response:
        return _json({"code": 0, "msg": "ok", "data": data})

    def handler(request: httpx.Request) -> httpx.Response:
        path, params = request.url.path, request.url.params
        if path == TOKEN_PATHS["feishu"]:
            return _json(TOKEN_BODIES["feishu"])
        assert request.headers["authorization"] == "Bearer tok"
        token = params.get("page_token")
        if path == f"{base}/tables":
            seen.append(("tables", token))
            if token == "tp2":
                return ok({"items": [{"table_id": "tbl_2", "key": "items", "name": "明细"}]})
            return ok({"items": [{"table_id": "tbl_1", "key": "orders", "name": "订单",
                                  "label": "订单表"}], "page_token": "tp2", "has_more": True})
        if path == f"{base}/tables/tbl_1/fields":
            return ok({"items": [{"field_id": "fld_1", "key": "title", "field_name": "标题",
                                  "type": "string", "required": True, "options": ["a"],
                                  "meta": {"min": 1}}]})
        if path == f"{base}/tables/tbl_1/records":
            seen.append(("records", token))
            if token == "rp2":
                return ok({"items": [{"record_id": "rec_2", "fields": {"title": "B"},
                                      "version": 2}]})
            return ok({"items": [{"record_id": "rec_1", "fields": {"title": "A"},
                                  "created_at": "2026-01-01", "version": 1}],
                       "page_token": "rp2", "has_more": True})
        if path == f"{base}/tables/tbl_1/views":
            return ok({"items": [{"view_id": "view_1", "key": "grid", "name": "默认视图",
                                  "config": {"type": "grid"}}]})
        if path == f"{base}/tables/tbl_1/forms":
            return ok({"items": [{"form_id": "form_1", "key": "intake", "name": "录入",
                                  "fields": ["title"], "config": {"public": True}}]})
        if path == f"{base}/resources/tbl_1/permissions":
            return ok({"roles": [{"key": "admin", "name": "管理员",
                                  "permissions": ["read", "write"], "data_scope": {"all": True}}]})
        if path == f"{base}/resources/tbl_2/permissions":
            return ok({"permissions": {"viewer": {"role": "viewer", "name": "只读",
                                                  "permissions": ["read"],
                                                  "data_scope": {"own": True}}}})
        if path.startswith(f"{base}/tables/tbl_2/"):
            return ok({path.rsplit("/", 1)[-1]: []})
        extras = {
            "/open-apis/contact/v3/users": {"items": [{"user_id": "u_1", "name": "张三"}]},
            "/open-apis/contact/v3/departments": {"items": [{"dept_id": "d1", "name": "总部"}]},
            "/open-apis/automation/v1/flows": {"items": [
                {"automationId": "auto_1", "key": "flow_1", "name": "项目通知"}]},
            "/open-apis/dashboard/v1/dashboards": {"items": [
                {"dashboardId": "dash_1", "key": "board_1", "name": "项目看板"}]},
            "/open-apis/approval/v4/instances": {"items": [
                {"approvalId": "apr_1", "key": "approval_flow"}]},
        }
        if path in extras:
            return ok(extras[path])
        return httpx.Response(404, json={"msg": "not found"})

    await _run_structure("feishu", handler, seen, {"tables": "tp2", "records": "rp2"}, FeishuAdapter)


async def test_wecom_http_inspect_assets_structure_and_pagination():
    seen: list[tuple[str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path, params = request.url.path, request.url.params
        if path == TOKEN_PATHS["wecom"]:
            assert params["corpid"] == "c"
            return _json(TOKEN_BODIES["wecom"])
        assert params["access_token"] == "tok"
        cursor = params.get("cursor")
        if path == "/cgi-bin/wedoc/smartsheet/sheets":
            seen.append(("sheets", cursor))
            if cursor == "sc2":
                return _json({"sheets": [{"table_id": "tbl_2", "key": "items", "name": "明细"}]})
            return _json({"sheets": [{"table_id": "tbl_1", "key": "orders", "name": "订单",
                                      "label": "订单表"}], "next_cursor": "sc2"})
        if path == "/cgi-bin/wedoc/smartsheet/fields":
            if params.get("table_id") == "tbl_1":
                return _json({"fields": [{"field_id": "fld_1", "key": "title", "name": "标题",
                                          "type": "string", "required": True, "options": ["a"],
                                          "meta": {"min": 1}}]})
            return _json({"fields": []})
        if path == "/cgi-bin/wedoc/smartsheet/records":
            if params.get("table_id") != "tbl_1":
                return _json({"records": []})
            seen.append(("records", cursor))
            if cursor == "rc2":
                return _json({"records": [{"id": "rec_2", "fields": {"title": "B"}, "version": 2}]})
            return _json({"records": [{"id": "rec_1", "fields": {"title": "A"},
                                       "created_at": "2026-01-01", "version": 1}],
                          "next_cursor": "rc2"})
        if path == "/cgi-bin/wedoc/smartsheet/views":
            if params.get("table_id") == "tbl_1":
                return _json({"views": [{"view_id": "view_1", "key": "grid", "name": "默认视图",
                                         "config": {"type": "grid"}}]})
            return _json({"views": []})
        if path == "/cgi-bin/wedoc/smartsheet/forms":
            if params.get("table_id") == "tbl_1":
                return _json({"forms": [{"form_id": "form_1", "key": "intake", "name": "录入",
                                         "fields": ["title"], "config": {"public": True}}]})
            return _json({"forms": []})
        if path == "/cgi-bin/wedoc/smartsheet/resources/tbl_1/permissions":
            return _json({"permissions": [{"key": "admin", "name": "管理员",
                                           "permissions": ["read", "write"],
                                           "data_scope": {"all": True}}]})
        if path == "/cgi-bin/wedoc/smartsheet/resources/tbl_2/permissions":
            return _json({"permissions": {"viewer": {"role": "viewer", "name": "只读",
                                                      "permissions": ["read"],
                                                      "data_scope": {"own": True}}}})
        extras = {
            "/cgi-bin/user/list": {"users": [{"user_id": "u_1", "name": "张三"}]},
            "/cgi-bin/department/list": {"departments": [{"dept_id": "d1", "name": "总部"}]},
            "/cgi-bin/automation/flows": {"automations": [
                {"automation_id": "auto_1", "key": "flow_1", "name": "项目通知"}]},
            "/cgi-bin/dashboard/dashboards": {"dashboards": [
                {"dashboard_id": "dash_1", "key": "board_1", "name": "项目看板"}]},
            "/cgi-bin/oa/applyevent": {"approvals": [
                {"approval_id": "apr_1", "key": "approval_flow"}]},
        }
        if path in extras:
            return _json(extras[path])
        return httpx.Response(404, json={"errmsg": "not found"})

    await _run_structure("wecom", handler, seen, {"sheets": "sc2", "records": "rc2"}, WeComAdapter)


@pytest.mark.parametrize("kind", PLATFORMS)
async def test_http_inspect_assets_partial_failures_keep_structure(kind):
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == TOKEN_PATHS[kind]:
            return httpx.Response(200, json=TOKEN_BODIES[kind])
        if path == TABLES_PATHS[kind]:
            return httpx.Response(200, json=TABLES_BODIES[kind])
        if path.endswith("/fields"):
            return httpx.Response(500, json={"message": "boom"})
        if path.endswith("/records"):
            return httpx.Response(200, text="not-json")
        if path.endswith("/views"):
            return httpx.Response(200, json={"views": "not-a-list"})
        if path.endswith("/forms"):
            return httpx.Response(404, json={"message": "gone"})
        if path.endswith("/permissions"):
            return httpx.Response(200, json={"permissions": "bad"})
        return httpx.Response(500, json={"message": "down"})

    gateway = _gateway(kind, handler)
    try:
        snap = await gateway.inspect_assets(AdapterContext(tenant_id=5, platform=kind))
    finally:
        await gateway.aclose()
    assert set(snap) == SNAPSHOT_KEYS
    assert snap["namespace"] == [kind, 5]
    assert set(snap["tables"]) == {"t1"}
    table = snap["tables"]["t1"]
    assert (table["key"], table["name"]) == ("orders", "订单")
    assert table["fields"] == {} and table["records"] == []
    for key in ("views", "forms", "permissions", "approvals", "users",
                "automations", "dashboards"):
        assert snap[key] == {}
    assert snap["departments"] == [] and snap["messages"] == []
    assert snap["callback_url"] is None


@pytest.mark.parametrize("kind", PLATFORMS)
async def test_http_inspect_assets_tables_failure_returns_empty_snapshot(kind):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == TOKEN_PATHS[kind]:
            return httpx.Response(200, json=TOKEN_BODIES[kind])
        return httpx.Response(500, json={"message": "down"})

    gateway = _gateway(kind, handler)
    try:
        snap = await gateway.inspect_assets(AdapterContext(tenant_id=3, platform=kind))
    finally:
        await gateway.aclose()
    assert set(snap) == SNAPSHOT_KEYS
    assert snap["namespace"] == [kind, 3]
    for key in ("tables", "views", "forms", "permissions", "approvals", "users",
                "automations", "dashboards"):
        assert snap[key] == {}
    assert snap["departments"] == [] and snap["messages"] == []
    assert snap["callback_url"] is None


@pytest.mark.parametrize("kind", PLATFORMS)
async def test_http_inspect_assets_pagination_is_bounded(kind):
    calls = {"tables": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == TOKEN_PATHS[kind]:
            return httpx.Response(200, json=TOKEN_BODIES[kind])
        if path == TABLES_PATHS[kind]:
            calls["tables"] += 1
            cursor = f"c{calls['tables']}"
            if kind == "dingtalk":
                return httpx.Response(200, json={"tables": [
                    {"tableId": "t1", "key": "orders", "name": "订单"}], "nextCursor": cursor})
            if kind == "feishu":
                return httpx.Response(200, json={"code": 0, "data": {
                    "items": [{"table_id": "t1", "key": "orders", "name": "订单"}],
                    "page_token": cursor, "has_more": True}})
            return httpx.Response(200, json={"sheets": [
                {"table_id": "t1", "key": "orders", "name": "订单"}], "next_cursor": cursor})
        return httpx.Response(404, json={"message": "not found"})

    gateway = _gateway(kind, handler)
    try:
        snap = await gateway.inspect_assets(AdapterContext(tenant_id=9, platform=kind))
    finally:
        await gateway.aclose()
    assert calls["tables"] == gateway.INSPECT_MAX_PAGES
    assert set(snap["tables"]) == {"t1"}
    assert snap["tables"]["t1"]["key"] == "orders"
    assert snap["namespace"] == [kind, 9]


@pytest.mark.parametrize("kind", PLATFORMS)
async def test_http_inspect_assets_auth_failure_propagates(kind):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == TOKEN_PATHS[kind]:
            return httpx.Response(200, json=TOKEN_BODIES[kind])
        if request.url.path == TABLES_PATHS[kind]:
            return AUTH_RESPONSES[kind]
        return httpx.Response(500, json={"message": "unexpected"})

    gateway = _gateway(kind, handler)
    try:
        with pytest.raises(PlatformError) as exc:
            await gateway.inspect_assets(AdapterContext(tenant_id=1, platform=kind))
        assert exc.value.code == "PLATFORM_AUTH_FAILED"
    finally:
        await gateway.aclose()


def _in_memory(kind: str):
    gateway, adapter, module = {
        "dingtalk": (InMemoryDingTalkGateway(), DingTalkAdapter, dingtalk_mod),
        "feishu": (InMemoryFeishuGateway(), FeishuAdapter, feishu_mod),
        "wecom": (InMemoryWeComGateway(), WeComAdapter, wecom_mod),
    }[kind]
    return gateway, adapter(gateway=gateway), module


def _http_adapter(kind: str, proxy):
    transport = httpx.MockTransport(proxy)
    if kind == "dingtalk":
        gw = HttpDingTalkGateway("k", "s", base_url="https://dt.test",
                                 transport=transport, backoff_base=0.0, max_retries=0)
        return gw, DingTalkAdapter(gateway=gw)
    if kind == "feishu":
        gw = HttpFeishuGateway("a", "s", base_url="https://fs.test",
                               transport=transport, backoff_base=0.0, max_retries=0)
        return gw, FeishuAdapter(gateway=gw)
    gw = HttpWeComGateway("c", "s", base_url="https://wc.test",
                          transport=transport, backoff_base=0.0, max_retries=0)
    return gw, WeComAdapter(gateway=gw)


@pytest.mark.parametrize("kind", PLATFORMS)
async def test_http_gateway_inspect_assets_drift_and_health_integration(tmp_path, kind):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    db = Session()
    http_gateway = None
    try:
        repo = PackRegistryService(db)
        repo.publish(write_pack(tmp_path / "pack"))
        tenant = Tenant(tenant_code=f"http-{kind}", name=f"HTTP {kind}", platform=kind,
                        platform_tenant_key=f"corp-{kind}", status="provisioning",
                        timezone="Asia/Shanghai")
        db.add(tenant); db.commit(); db.refresh(tenant)
        tenant_id = tenant.id
        memory_gateway, memory_adapter, module = _in_memory(kind)
        pack_engine = PackEngine(db, adapter_factory=lambda _p: memory_adapter)
        preview = await pack_engine.preview(tenant_id, "TEST", "1.0.0")
        assert preview["compatible"] is True, preview["blockers"]
        op = await pack_engine.install(
            tenant_id, "TEST", "1.0.0", {}, preview["confirm_token"],
            f"idem-http-inspect-{kind}", "tester")
        assert op["status"] == "running"
        activated = await pack_engine.activate(tenant_id, op["operation_id"], "tester")
        assert activated["status"] == "succeeded"
        db.expire_all()

        async def proxy(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content) if request.content else None
            params = dict(request.url.params)
            token = module._CURRENT_TENANT.set(tenant_id)
            try:
                data = await memory_gateway.request(
                    request.method, request.url.path, json=body, params=params)
            except PlatformError as exc:
                return httpx.Response(404, json={"message": exc.message})
            finally:
                module._CURRENT_TENANT.reset(token)
            return httpx.Response(200, json=data)

        http_gateway, http_adapter = _http_adapter(kind, proxy)
        drift = await DriftService(db, adapter_factory=lambda _p: http_adapter).inspect_drift(tenant_id)
        assert drift["ok"] is True, drift["issues"]
        assert drift["issues"] == []
        assert drift["checked_assets"] > 0

        health_engine = PackEngine(db, adapter_factory=lambda _p: http_adapter)
        op_health = await health_engine.operation_health(op["operation_id"])
        assert op_health["ok"] is True, op_health["issues"]
        health = await health_engine.health(tenant_id)
        assert health["ok"] is True, health["issues"]
    finally:
        if http_gateway is not None:
            await http_gateway.aclose()
        db.close()
        engine.dispose()
