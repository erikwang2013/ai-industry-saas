"""Platform adapter resilience: quotas, shared breaker, cursors, pagination caps."""
from __future__ import annotations
import sys
import types
from datetime import datetime, timezone
import httpx
import pytest
from fastapi import Request
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
import app.models  # noqa: F401
from app.adapters.base import AdapterContext, PlatformError, PlatformRateLimitError, QuerySpec, TableRef
from app.adapters.dingtalk import DingTalkAdapter, HttpDingTalkGateway
from app.adapters.feishu_gateway import HttpFeishuGateway
from app.adapters.memory import MemoryAdapter
from app.adapters.wecom_gateway import HttpWeComGateway
from app.config import Settings
from app.db import Base
from app.errors import AppError
from app.main import create_app
from app.models import JobRunState, Tenant
from app.ratelimit import (
    MemoryCircuitBreakerStore, PlatformQuotaLimiter,
    build_platform_circuit_breaker, get_platform_quota_limiter, parse_quota_overrides,
)
from app.v1.pack.drift import DriftService
from app.v1.pack.inspection_cursor import (
    advance_inspection_cursor, cursor_job_key, incremental_query,
    load_inspection_cursor, save_inspection_cursor,
)
from app.v1.pack.installer import PackEngine
from app.v1.pack.registry import PackRegistryService
from test_manifest import write_pack
PLATFORMS = ("dingtalk", "feishu", "wecom")
TOKEN_PATHS = {"dingtalk": "/v1.0/oauth2/accessToken",
               "feishu": "/open-apis/auth/v3/tenant_access_token/internal",
               "wecom": "/cgi-bin/gettoken"}
TOKEN_BODIES = {"dingtalk": {"accessToken": "tok", "expireIn": 7200},
                "feishu": {"code": 0, "tenant_access_token": "tok", "expire": 7200},
                "wecom": {"errcode": 0, "access_token": "tok", "expires_in": 7200}}
_FS_BASE = "/open-apis/bitable/v1/apps/feishu_app"
TABLES_PATHS = {"dingtalk": "/v1.0/aiTable/tables", "feishu": f"{_FS_BASE}/tables",
                "wecom": "/cgi-bin/wedoc/smartsheet/sheets"}
FIELDS_PATHS = {"dingtalk": "/v1.0/aiTable/tables/t1/fields", "feishu": f"{_FS_BASE}/tables/t1/fields",
                "wecom": "/cgi-bin/wedoc/smartsheet/fields"}
RECORDS_PATHS = {"dingtalk": "/v1.0/aiTable/tables/t1/records", "feishu": f"{_FS_BASE}/tables/t1/records",
                 "wecom": "/cgi-bin/wedoc/smartsheet/records"}

def _settings(tmp_path, **overrides) -> Settings:
    values = {"database_url": f"sqlite:///{tmp_path / 'adp.db'}", "adapter_mode": "memory",
              "secret_key": "adp-test-secret", "bootstrap_admin_username": "admin",
              "bootstrap_admin_password": "AdminPass123", "app_env": "test"}
    values.update(overrides)
    return Settings(**values)


def _gateway(kind: str, handler, *, settings: Settings, **kwargs):
    transport = httpx.MockTransport(handler)
    if kind == "dingtalk":
        return HttpDingTalkGateway("k", "s", base_url="https://dt.test", transport=transport,
                                   backoff_base=0.0, max_retries=0, settings=settings, **kwargs)
    if kind == "feishu":
        return HttpFeishuGateway("a", "s", base_url="https://fs.test", transport=transport,
                                 backoff_base=0.0, max_retries=0, settings=settings, **kwargs)
    return HttpWeComGateway("c", "s", base_url="https://wc.test", transport=transport,
                            backoff_base=0.0, max_retries=0, settings=settings, **kwargs)


async def test_tenant_rate_limit_error_contract_and_isolation(tmp_path):
    calls: list[str] = []
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path == TOKEN_PATHS["dingtalk"]:
            return httpx.Response(200, json=TOKEN_BODIES["dingtalk"])
        if request.url.path.endswith("/records"):
            return httpx.Response(200, json={"records": []})
        return httpx.Response(200, json={"ok": True})
    settings = _settings(tmp_path, platform_tenant_rate_limit_rps=1.0,
                         platform_tenant_rate_limit_burst=1)
    gateway = _gateway("dingtalk", handler, settings=settings)
    try:
        await gateway.request("GET", "/v1.0/ping", tenant_id=1)
        with pytest.raises(PlatformRateLimitError) as exc_info:
            await gateway.request("GET", "/v1.0/ping", tenant_id=1)
        err = exc_info.value
        assert isinstance(err, PlatformError) and isinstance(err, AppError)
        assert err.code == "PLATFORM_RATE_LIMITED"
        assert (err.status_code, err.raw_status, err.retryable) == (429, 429, True)
        assert err.headers == {"Retry-After": "1"}
        assert err.details["retry_after"] == 1
        assert calls == [TOKEN_PATHS["dingtalk"], "/v1.0/ping"]
        await gateway.request("GET", "/v1.0/ping", tenant_id=2)
        assert get_platform_quota_limiter(settings).check("feishu", 1).allowed
        # ContextVar tenant propagation via adapter requests is limited per tenant.
        adapter = DingTalkAdapter(gateway=gateway)
        ctx = AdapterContext(tenant_id=5, platform="dingtalk")
        ref = TableRef(table_id="t1", name="t1")
        await adapter.list_records(ctx, ref, QuerySpec(limit=1))
        with pytest.raises(PlatformRateLimitError):
            await adapter.list_records(ctx, ref, QuerySpec(limit=1))
        await adapter.list_records(
            AdapterContext(tenant_id=6, platform="dingtalk"), ref, QuerySpec(limit=1))
    finally:
        await gateway.aclose()


async def test_quota_global_overrides_and_memory_fallback(tmp_path, monkeypatch):
    settings = _settings(
        tmp_path, platform_tenant_rate_limit_rps=0, platform_global_quota_per_minute=2,
        platform_quota_window_seconds=60,
        platform_quota_overrides='{"wecom": {"global_quota_per_minute": 1}, '
                                 '"dingtalk:7": {"tenant_rps": 1, "tenant_burst": 1}}')
    limiter = PlatformQuotaLimiter(settings, redis_url="")
    assert limiter.check("wecom", 1).allowed
    assert not limiter.check("wecom", 2).allowed  # global per platform, across tenants
    assert limiter.check("feishu", 1).allowed and limiter.check("feishu", 2).allowed
    assert not limiter.check("feishu", 3).allowed
    assert limiter.check("dingtalk", 7).allowed and not limiter.check("dingtalk", 7).allowed
    assert limiter.check("dingtalk", 8).allowed  # tenant override isolated
    assert parse_quota_overrides("not-json") == {}
    assert parse_quota_overrides('{"dingtalk": {"rps": 2}, "bad": 1}') == {"dingtalk": {"rps": 2}}
    class _BrokenRedis:
        @staticmethod
        def from_url(*args, **kwargs):
            raise RuntimeError("redis down")
    monkeypatch.setitem(sys.modules, "redis", types.SimpleNamespace(Redis=_BrokenRedis))
    fallback_settings = _settings(tmp_path, redis_url="redis://unavailable:6379/0",
                                  platform_global_quota_per_minute=1,
                                  platform_quota_window_seconds=60)
    fallback = PlatformQuotaLimiter(fallback_settings)
    assert fallback.check("dingtalk", 1).allowed
    assert not fallback.check("dingtalk", 2).allowed


async def test_shared_circuit_breaker_gateway_instances(tmp_path):
    calls: list[str] = []
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(500, json={"message": "platform down"})
    settings = _settings(tmp_path, platform_circuit_breaker_threshold=1,
                         platform_circuit_breaker_recovery_seconds=60.0)
    store = MemoryCircuitBreakerStore()
    first = _gateway("dingtalk", handler, settings=settings, circuit_store=store)
    second = _gateway("dingtalk", handler, settings=settings, circuit_store=store)
    try:
        with pytest.raises(PlatformError) as exc_info:
            await first.request("GET", "/v1.0/ping", tenant_id=1)
        assert exc_info.value.code != "PLATFORM_CIRCUIT_OPEN"
        assert len(calls) == 1
        with pytest.raises(PlatformError) as open_exc:
            await second.request("GET", "/v1.0/ping", tenant_id=1)
        assert open_exc.value.code == "PLATFORM_CIRCUIT_OPEN"
        assert open_exc.value.raw_status == 503
        assert len(calls) == 1  # second instance never hit transport
    finally:
        await first.aclose()
        await second.aclose()


async def test_circuit_breaker_redis_store_and_fallbacks(tmp_path, monkeypatch):
    class _FakeRedis:
        def __init__(self) -> None:
            self.data: dict[str, str] = {}
        def get(self, key: str):
            return self.data.get(key)
        def set(self, key: str, value: str):
            self.data[key] = value
        def setex(self, key: str, ttl: int, value: str):
            assert ttl >= 1
            self.data[key] = value
    fake_client = _FakeRedis()
    monkeypatch.setitem(sys.modules, "redis", types.SimpleNamespace(
        Redis=types.SimpleNamespace(from_url=lambda url, **kw: fake_client)))
    now = {"value": 1000.0}
    clock = lambda: now["value"]  # noqa: E731
    settings = _settings(tmp_path, redis_url="redis://fake:6379/0",
                         platform_circuit_breaker_threshold=1,
                         platform_circuit_breaker_recovery_seconds=30.0)
    a = build_platform_circuit_breaker(settings, "dingtalk", clock=clock)
    b = build_platform_circuit_breaker(settings, "dingtalk", clock=clock)
    assert a._store_enabled and b._store_enabled
    await a.record_failure()
    assert a.state == "open"
    assert "aiis:circuit:platform:dingtalk" in fake_client.data
    assert not await b.allow() and b.state == "open"
    now["value"] = 1031.0
    assert await a.allow() and a.state == "half_open"
    assert not await b.allow()  # shared half-open probe in flight
    await a.record_success()
    assert await b.allow() and b.state == "closed"
    class _BrokenRedis:
        def get(self, key):
            raise RuntimeError("redis down")
        def set(self, key, value):
            raise RuntimeError("redis down")
        setex = set
    broken_client = _BrokenRedis()
    monkeypatch.setitem(sys.modules, "redis", types.SimpleNamespace(
        Redis=types.SimpleNamespace(from_url=lambda url, **kw: broken_client)))
    broken = build_platform_circuit_breaker(settings, "dingtalk", clock=clock)
    await broken.record_failure()  # store error falls back to memory
    assert broken.state == "open" and broken._store_enabled is False
    assert not await broken.allow()
    class _UnavailableRedis:
        @staticmethod
        def from_url(*args, **kwargs):
            raise RuntimeError("redis unavailable")
    monkeypatch.setitem(sys.modules, "redis", types.SimpleNamespace(Redis=_UnavailableRedis))
    local = build_platform_circuit_breaker(settings, "wecom", clock=clock)
    assert local._store is None
    await local.record_failure()
    assert local.state == "open"


def test_inspection_cursor_helpers_and_persistence():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    db = Session()
    try:
        assert cursor_job_key(5, "dingtalk") == "drift:5"
        assert cursor_job_key(5, "dingtalk", scope="reconcile") == "reconcile:5"
        assert load_inspection_cursor(db, 5, "dingtalk") == {}
        assert incremental_query({}) == {"full": True, "incremental": False, "since": None,
                                        "last_modified": None, "page_token": None}
        t1 = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
        first = advance_inspection_cursor({}, finished_at=t1, platform="dingtalk")
        assert (first["since"], first["last_modified"], first["page_token"]) == (
            t1.isoformat(), t1.isoformat(), None)
        save_inspection_cursor(db, 5, "dingtalk", first)
        loaded = load_inspection_cursor(db, 5, "dingtalk")
        assert loaded == first
        query = incremental_query(loaded)
        assert query["incremental"] is True and query["full"] is False
        assert (query["since"], query["last_modified"], query["page_token"]) == (
            t1.isoformat(), t1.isoformat(), None)
        assert load_inspection_cursor(db, 5, "feishu") == {}
        t2 = datetime(2026, 1, 2, 12, 0, tzinfo=timezone.utc)
        partial = advance_inspection_cursor(loaded, finished_at=t2, page_token="page-2",
                                            complete=False, platform="dingtalk")
        assert partial["page_token"] == "page-2"
        assert partial["since"] == t1.isoformat() and partial["updated_at"] == t2.isoformat()
        save_inspection_cursor(db, 5, "dingtalk", partial)
        assert db.query(JobRunState).filter_by(job_key="drift:5").count() == 1
        resumed = incremental_query(load_inspection_cursor(db, 5, "dingtalk"))
        assert resumed["page_token"] == "page-2" and resumed["since"] == t1.isoformat()
        t3 = datetime(2026, 1, 3, 12, 0, tzinfo=timezone.utc)
        complete = advance_inspection_cursor(partial, finished_at=t3, platform="dingtalk")
        assert complete["since"] == t3.isoformat() and complete["page_token"] is None
        save_inspection_cursor(db, 5, "dingtalk", complete, scope="reconcile")
        assert db.query(JobRunState).filter_by(job_key="reconcile:5").count() == 1
    finally:
        db.close()
        engine.dispose()


def _db_session():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    return engine, Session()


class _RecordingAdapter(MemoryAdapter):
    def __init__(self, platform: str = "dingtalk") -> None:
        super().__init__(platform=platform)
        self.calls: list[dict] = []
        self.fail_next = False
        self.partial_error = False
        self.truncate_token: str | None = None
    async def inspect_assets(self, ctx: AdapterContext, include_records: bool = False, *,
                             record_table_keys=None, since=None, last_modified=None,
                             page_token=None) -> dict:
        self.calls.append({"include_records": include_records, "since": since,
                           "last_modified": last_modified, "page_token": page_token})
        if self.fail_next:
            raise PlatformError("PLATFORM_OPERATION_FAILED", "inspection failed", True, 500)
        snapshot = await super().inspect_assets(
            ctx, include_records=include_records, record_table_keys=record_table_keys)
        if self.partial_error:
            snapshot["errors"].append({"section": "views", "table_id": "t1",
                                       "code": "PLATFORM_OPERATION_FAILED", "message": "views failed"})
        if self.truncate_token:
            snapshot["errors"].append({"section": "tables", "table_id": None,
                                       "code": "PLATFORM_PAGE_LIMIT_REACHED",
                                       "message": "page limit", "next_cursor": self.truncate_token})
        return snapshot


async def _install_recording_tenant(db, tmp_path, code: str = "cur1"):
    adapter = _RecordingAdapter()
    PackRegistryService(db).publish(write_pack(tmp_path / "pack"))
    tenant = Tenant(tenant_code=code, name=f"Tenant {code}", platform="dingtalk",
                    platform_tenant_key=f"corp-{code}", status="provisioning",
                    timezone="Asia/Shanghai")
    db.add(tenant)
    db.commit()
    db.refresh(tenant)
    engine = PackEngine(db, adapter_factory=lambda p: adapter)
    preview = await engine.preview(tenant.id, "TEST", "1.0.0")
    assert preview["compatible"] is True, preview["blockers"]
    result = await engine.install(
        tenant.id, "TEST", "1.0.0", {}, preview["confirm_token"], f"idem-{code}", "tester")
    await engine.activate(tenant.id, result["operation_id"], "tester")
    db.expire_all()
    return adapter, db.get(Tenant, tenant.id)


async def test_drift_and_reconcile_cursor_incremental_and_failure_safe(tmp_path):
    engine, db = _db_session()
    try:
        adapter, tenant = await _install_recording_tenant(db, tmp_path)
        svc = DriftService(db, adapter_factory=lambda p: adapter)
        adapter.calls.clear()
        first = await svc.inspect_drift(tenant.id)
        assert first["ok"] is True, first["issues"]
        call = adapter.calls[0]
        assert (call["include_records"], call["since"], call["last_modified"],
                call["page_token"]) == (False, None, None, None)
        row = db.query(JobRunState).filter_by(job_key=f"drift:{tenant.id}").one()
        cursor1 = dict(row.cursor)
        assert cursor1["since"] == cursor1["last_modified"] == first["checked_at"]
        assert cursor1["page_token"] is None and cursor1["platform"] == "dingtalk"
        adapter.calls.clear()
        second = await svc.inspect_drift(tenant.id)
        assert second["ok"] is True, second["issues"]
        call = adapter.calls[-1]
        assert call["since"] == first["checked_at"] and call["last_modified"] == first["checked_at"]
        assert call["page_token"] is None
        prior = load_inspection_cursor(db, tenant.id, "dingtalk")
        assert prior["since"] == second["checked_at"]
        adapter.calls.clear()
        adapter.fail_next = True
        failed = await svc.inspect_drift(tenant.id)
        assert failed["ok"] is False
        assert any(i["code"] == "ADAPTER_INSPECTION_FAILED" for i in failed["issues"])
        call = adapter.calls[-1]
        assert (call["since"], call["last_modified"], call["page_token"]) == (
            prior["since"], prior["last_modified"], None)
        assert load_inspection_cursor(db, tenant.id, "dingtalk") == prior
        adapter.fail_next = False
        adapter.partial_error = True
        adapter.calls.clear()
        partial_result = await svc.inspect_drift(tenant.id)
        assert any(i["code"] == "ADAPTER_INSPECTION_PARTIAL" for i in partial_result["issues"])
        assert adapter.calls[-1]["since"] == prior["since"]
        assert load_inspection_cursor(db, tenant.id, "dingtalk") == prior
        adapter.partial_error = False
        adapter.truncate_token = "page-2"
        adapter.calls.clear()
        truncated = await svc.inspect_drift(tenant.id)
        assert adapter.calls[-1]["since"] == prior["since"]  # no watermark advance yet
        partial = load_inspection_cursor(db, tenant.id, "dingtalk")
        assert partial["page_token"] == "page-2" and partial["since"] == prior["since"]
        assert partial["updated_at"] == truncated["checked_at"]
        adapter.truncate_token = None
        adapter.calls.clear()
        resumed = await svc.inspect_drift(tenant.id)
        call = adapter.calls[-1]
        assert call["since"] == prior["since"] and call["page_token"] == "page-2"
        after = load_inspection_cursor(db, tenant.id, "dingtalk")
        assert after["page_token"] is None
        assert after["since"] == resumed["checked_at"] != prior["since"]
        # Reconcile outbox inspection uses its own cursor row and resume path.
        adapter.calls.clear()
        rec1 = await svc.reconcile(tenant.id)
        call = adapter.calls[-1]
        assert call["include_records"] is True
        assert (call["since"], call["last_modified"], call["page_token"]) == (None, None, None)
        rec_cursor = load_inspection_cursor(db, tenant.id, "dingtalk", scope="reconcile")
        assert rec_cursor["since"] == rec1["checked_at"]
        adapter.calls.clear()
        adapter.fail_next = True
        await svc.reconcile(tenant.id)
        assert load_inspection_cursor(db, tenant.id, "dingtalk", scope="reconcile") == rec_cursor
        adapter.fail_next = False
        adapter.calls.clear()
        rec2 = await svc.reconcile(tenant.id)
        assert adapter.calls[-1]["since"] == rec1["checked_at"]
        rec_cursor2 = load_inspection_cursor(db, tenant.id, "dingtalk", scope="reconcile")
        assert rec_cursor2["since"] == rec2["checked_at"] != rec1["checked_at"]
    finally:
        db.close()
        engine.dispose()


def _capped_handler(kind: str, seen: list, counts: dict):
    def handler(request: httpx.Request) -> httpx.Response:
        path, params = request.url.path, request.url.params
        if path == TOKEN_PATHS[kind]:
            return httpx.Response(200, json=TOKEN_BODIES[kind])
        counts[path] = counts.get(path, 0) + 1
        if path in (TABLES_PATHS[kind], FIELDS_PATHS[kind], RECORDS_PATHS[kind]):
            seen.append((path, dict(params)))
        if path == TABLES_PATHS[kind]:
            table = ({"table_id": "t1", "key": "orders", "name": "订单"} if kind == "feishu"
                     else {"tableId": "t1", "key": "orders", "name": "订单"})
            if kind == "feishu":
                return httpx.Response(200, json={"code": 0, "data": {
                    "items": [table], "page_token": "next", "has_more": True}})
            body = ({"sheets": [table], "next_cursor": "next"} if kind == "wecom"
                    else {"tables": [table], "nextCursor": "next"})
            return httpx.Response(200, json=body)
        if path == FIELDS_PATHS[kind]:
            if kind == "wecom" and params.get("table_id") != "t1":
                return httpx.Response(200, json={"fields": []})
            field = ({"field_id": "f1", "key": "title", "field_name": "标题"} if kind == "feishu"
                     else {"fieldId": "f1", "key": "title", "name": "标题"})
            if kind == "feishu":
                return httpx.Response(200, json={"code": 0, "data": {
                    "items": [field], "page_token": "next", "has_more": True}})
            body = ({"fields": [field], "next_cursor": "next"} if kind == "wecom"
                    else {"fields": [field], "nextCursor": "next"})
            return httpx.Response(200, json=body)
        if path == RECORDS_PATHS[kind]:
            if kind == "wecom" and params.get("table_id") != "t1":
                return httpx.Response(200, json={"records": []})
            record = ({"record_id": "rec1", "fields": {"title": "A"}} if kind == "feishu"
                      else {"id": "rec1", "fields": {"title": "A"}})
            if kind == "feishu":
                return httpx.Response(200, json={"code": 0, "data": {
                    "items": [record], "page_token": "next", "has_more": True}})
            body = ({"records": [record], "next_cursor": "next"} if kind == "wecom"
                    else {"records": [record], "nextCursor": "next"})
            return httpx.Response(200, json=body)
        if kind == "feishu":
            return httpx.Response(200, json={"code": 0, "data": {}})
        return httpx.Response(200, json={})
    return handler


@pytest.mark.parametrize("kind", PLATFORMS)
async def test_pagination_caps_and_records_opt_in(kind, tmp_path):
    seen: list[tuple[str, dict]] = []
    counts: dict[str, int] = {}
    settings = _settings(tmp_path, platform_max_page_size=2, platform_max_inspect_pages=1)
    gateway = _gateway(kind, _capped_handler(kind, seen, counts), settings=settings)
    ctx = AdapterContext(tenant_id=9, platform=kind)
    try:
        snapshot = await gateway.inspect_assets(ctx)
        assert (gateway.INSPECT_PAGE_SIZE, gateway.INSPECT_MAX_PAGES) == (2, 1)
        assert counts[TABLES_PATHS[kind]] == 1 and counts[FIELDS_PATHS[kind]] == 1
        assert counts.get(RECORDS_PATHS[kind], 0) == 0  # records stay opt-in
        table_query = next(p for path, p in seen if path == TABLES_PATHS[kind])
        assert table_query["limit"] == "2"
        if kind == "feishu":
            assert table_query["page_size"] == "2"
        assert set(snapshot["tables"]) == {"t1"}
        assert snapshot["tables"]["t1"]["fields"]["title"]["name"] == "标题"
        assert snapshot["tables"]["t1"]["records"] == []
        by_section = {(e["section"], e["table_id"]): e for e in snapshot["errors"]}
        assert set(by_section) == {("tables", None), ("fields", "t1")}
        for error in by_section.values():
            assert error["code"] == "PLATFORM_PAGE_LIMIT_REACHED"
            assert error["next_cursor"] == "next" and error["message"]
        counts.clear()
        full = await gateway.inspect_assets(ctx, include_records=True)
        assert counts[RECORDS_PATHS[kind]] == 1
        assert full["tables"]["t1"]["records"][0]["id"] == "rec1"
        record_error = next(e for e in full["errors"] if e["section"] == "records")
        assert (record_error["table_id"], record_error["code"],
                record_error["next_cursor"]) == ("t1", "PLATFORM_PAGE_LIMIT_REACHED", "next")
    finally:
        await gateway.aclose()


@pytest.mark.parametrize("kind", PLATFORMS)
async def test_inspect_assets_propagates_cursor_hints(kind, tmp_path):
    seen: list[tuple[str, dict]] = []
    counts: dict[str, int] = {}
    settings = _settings(tmp_path, platform_max_page_size=2, platform_max_inspect_pages=1)
    gateway = _gateway(kind, _capped_handler(kind, seen, counts), settings=settings)
    try:
        await gateway.inspect_assets(
            AdapterContext(tenant_id=9, platform=kind),
            since="2026-01-01T00:00:00+00:00",
            last_modified="2026-01-02T00:00:00+00:00", page_token="resume-tok")
        query = next(p for path, p in seen if path == TABLES_PATHS[kind])
        assert query["since"] == "2026-01-01T00:00:00+00:00"
        assert query["last_modified"] == "2026-01-02T00:00:00+00:00"
        assert query["cursor"] == "resume-tok"
        if kind == "feishu":
            assert query["page_token"] == "resume-tok"
    finally:
        await gateway.aclose()


def test_platform_rate_limit_error_http_mapping(tmp_path):
    app = create_app(_settings(tmp_path))
    @app.get("/_test/rate-limit")
    async def raise_rate_limit(request: Request):
        raise PlatformRateLimitError("quota exhausted", retry_after=7)
    with TestClient(app) as client:
        response = client.get("/_test/rate-limit")
    assert response.status_code == 429
    assert response.json()["code"] == "PLATFORM_RATE_LIMITED"
    assert response.headers["Retry-After"] == "7"


def test_platform_tenant_buckets_share_state_via_redis(tmp_path):
    from app.ratelimit import _RedisTokenBucket

    class _FakeBucketRedis:
        def __init__(self):
            self.buckets: dict[str, tuple[float, float]] = {}

        def eval(self, script, numkeys, key, *args):
            assert numkeys == 1
            if script == _RedisTokenBucket.CONSUME_SCRIPT:
                rate, capacity, now = float(args[0]), int(args[1]), float(args[2])
                tokens, ts = self.buckets.get(key, (float(capacity), now))
                if now < ts:
                    ts = now
                tokens = min(capacity, tokens + max(0.0, now - ts) * rate)
                if tokens >= 1:
                    tokens -= 1
                    allowed, retry = 1, 0
                else:
                    allowed, retry = 0, int(-(-(1 - tokens) // rate))
                self.buckets[key] = (tokens, now)
                return [allowed, retry]
            if script == _RedisTokenBucket.REFUND_SCRIPT:
                capacity = int(args[0])
                tokens, ts = self.buckets.get(key, (float(capacity), 0.0))
                self.buckets[key] = (min(capacity, tokens + 1), ts)
                return 1
            raise AssertionError("unexpected script")

    now = {"t": 1000.0}
    clock = lambda: now["t"]  # noqa: E731
    fake = _FakeBucketRedis()
    settings = _settings(tmp_path, platform_tenant_rate_limit_rps=1.0,
                         platform_tenant_rate_limit_burst=2,
                         platform_global_quota_per_minute=0)
    a = PlatformQuotaLimiter(settings, redis_client=fake, clock=clock)
    b = PlatformQuotaLimiter(settings, redis_client=fake, clock=clock)
    assert a.check("dingtalk", 1).allowed
    assert a.check("dingtalk", 1).allowed
    # Shared state: the second limiter instance sees the exhausted bucket.
    assert not b.check("dingtalk", 1).allowed
    assert b.check("dingtalk", 2).allowed  # other tenant has its own bucket
    now["t"] += 1.0
    assert b.check("dingtalk", 1).allowed
    assert any(k.startswith("aiis:platform_quota:dingtalk:1") for k in fake.buckets)

    # Global quota denial refunds the tenant token in Redis as well.
    refund_settings = _settings(tmp_path, platform_tenant_rate_limit_rps=1.0,
                                platform_tenant_rate_limit_burst=5,
                                platform_global_quota_per_minute=1,
                                platform_quota_window_seconds=60)
    fake2 = _FakeBucketRedis()
    limiter = PlatformQuotaLimiter(refund_settings, redis_client=fake2, clock=clock)
    assert limiter.check("feishu", 3).allowed      # tenant 4/5, global 1/1
    assert not limiter.check("feishu", 3).allowed  # global deny -> refund tenant
    tokens, _ = fake2.buckets["aiis:platform_quota:feishu:3"]
    assert abs(tokens - 4.0) < 1e-6  # 5 - 1(consumed) - 1(consumed) + 1(refunded)

    # Redis errors fall back to the in-process bucket.
    class _Broken:
        def eval(self, *args, **kwargs):
            raise RuntimeError("redis down")

    small = _settings(tmp_path, platform_tenant_rate_limit_rps=1.0,
                      platform_tenant_rate_limit_burst=1,
                      platform_global_quota_per_minute=0)
    fallback = PlatformQuotaLimiter(small, redis_client=_Broken(), clock=clock)
    assert fallback.check("wecom", 5).allowed
    assert fallback._redis is None
    assert not fallback.check("wecom", 5).allowed
