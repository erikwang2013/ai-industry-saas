"""P8-QA-04 performance/quota tests: dashboard cache, callback dedupe, scan cursor, lookups."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401
from app.adapters.base import AdapterContext, TableRef, TableSpec
from app.adapters.capabilities import seed_default_capabilities
from app.adapters.memory import MemoryAdapter
from app.db import Base, build_engine, init_db, make_session_factory
from app.errors import AppError, ErrorCode
from app.models import JobRunState, PackInstalledAsset, Tenant, TenantPackBinding
from app.v1.api import forms as forms_router_module
from app.v1.flow.automation import AutomationEngine
from app.v1.flow.callbacks import CallbackService
from app.v1.flow.write_gate import IdempotencyGuard
from app.v1.hosted_forms import HostedFormService, dev_user_context, issue_form_token
from app.v1.pack.base_tables import BASE_TABLE_SPECS
from app.v1.pack.installer import PackEngine
from app.v1.pack.registry import PackRegistryService
from test_manifest import default_docs, write_pack

SECRET = "callback-secret"


# ---------------------------------------------------------------------------
# fixtures + helpers
# ---------------------------------------------------------------------------

@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    session = Session()
    yield session
    session.close()
    engine.dispose()


@pytest.fixture(autouse=True)
def _reset_dashboard_cache():
    HostedFormService.clear_dashboard_cache()
    yield
    HostedFormService.clear_dashboard_cache()


def _pack_docs() -> dict:
    docs = default_docs()
    docs["forms"] = {"forms": docs["forms"]["forms"] + [
        {"key": "F3", "name": "项目查询", "entity": "test_project", "roles": ["R2"],
         "fields": ["test_no", "title", "status", "owner"]},
    ]}
    docs["dashboards"] = {"dashboards": [
        {"key": "D1", "name": "项目看板", "widgets": [
            {"type": "kpi", "title": "项目总数", "entity": "test_project",
             "query": {"group_by": [], "filters": [],
                       "aggregates": [{"field": "test_no", "op": "count", "alias": "total"}]}},
            {"type": "bar", "title": "按状态", "entity": "test_project",
             "query": {"group_by": ["status"], "filters": [],
                       "aggregates": [{"field": "test_no", "op": "count", "alias": "cnt"}]}},
        ]},
        {"key": "D2", "name": "个人看板", "roles": ["R2"], "widgets": [
            {"type": "kpi", "title": "我的项目", "entity": "test_project",
             "query": {"group_by": [], "filters": [],
                       "aggregates": [{"field": "test_no", "op": "count", "alias": "total"}]}},
        ]},
    ]}
    return docs


def _publish_pack(db, tmp_path) -> None:
    pack_dir = write_pack(tmp_path / "pack", docs_overrides=_pack_docs())
    PackRegistryService(db).publish(str(pack_dir))


def _seed_tenant(db, code: str) -> Tenant:
    tenant = Tenant(
        tenant_code=code, name=f"租户 {code}", platform="dingtalk",
        platform_tenant_key=f"corp-{code}", status="provisioning", timezone="Asia/Shanghai",
    )
    db.add(tenant)
    db.commit()
    db.refresh(tenant)
    return tenant


async def _install(db, adapter: MemoryAdapter, tenant: Tenant) -> TenantPackBinding:
    engine = PackEngine(db, adapter_factory=lambda _p: adapter)
    preview = await engine.preview(tenant.id, "TEST", "1.0.0", actor="perf")
    assert preview["compatible"] is True, preview["blockers"]
    op = await engine.install(tenant.id, "TEST", "1.0.0", {}, preview["confirm_token"],
                              f"idem-{tenant.tenant_code}", "perf")
    await engine.activate(tenant.id, op["operation_id"], "perf")
    db.refresh(tenant)
    binding = (db.query(TenantPackBinding)
               .filter(TenantPackBinding.tenant_id == tenant.id,
                       TenantPackBinding.binding_status == "active")
               .order_by(TenantPackBinding.id.desc()).first())
    assert binding is not None
    return binding


def _project_table(db, tenant: Tenant) -> TableRef:
    rows = db.query(PackInstalledAsset).filter_by(tenant_id=tenant.id, asset_type="table").all()
    for row in rows:
        ref = row.platform_ref or {}
        if ref.get("key") == "test_project":
            return TableRef(table_id=str(ref["table_id"]), name=str(ref.get("name") or "test_project"),
                            key="test_project")
    raise AssertionError("test_project table not found")


def _wrap_list_records(adapter: MemoryAdapter) -> dict[str, int]:
    counter = {"count": 0}
    original = adapter.list_records

    async def counted(ctx, table_ref, query):
        counter["count"] += 1
        return await original(ctx, table_ref, query)

    adapter.list_records = counted
    return counter


# ---------------------------------------------------------------------------
# dashboard cache
# ---------------------------------------------------------------------------

async def test_dashboard_cache_hit_isolation_invalidation_and_ttl(db, tmp_path, monkeypatch):
    seed_default_capabilities(db)
    _publish_pack(db, tmp_path)
    adapter = MemoryAdapter(platform="dingtalk")
    t1 = _seed_tenant(db, "t1")
    await _install(db, adapter, t1)
    t2 = _seed_tenant(db, "t2")
    await _install(db, adapter, t2)

    table1, table2 = _project_table(db, t1), _project_table(db, t2)
    ctx1 = AdapterContext(tenant_id=t1.id, platform="dingtalk")
    ctx2 = AdapterContext(tenant_id=t2.id, platform="dingtalk")
    for i in range(1500):
        await adapter.create_record(ctx1, table1, {
            "test_no": f"TP-{i:05d}", "title": f"项目{i}",
            "status": ("draft", "doing", "done")[i % 3],
            "owner": "u1" if i % 2 == 0 else "u2",
        })
    for i in range(3):
        await adapter.create_record(ctx2, table2, {
            "test_no": f"B-{i}", "title": f"B{i}", "status": "draft", "owner": "u1",
        })
    calls = _wrap_list_records(adapter)

    service = HostedFormService(db, adapter_factory=lambda _p: adapter, idempotency=IdempotencyGuard())
    u1_r1 = dev_user_context(t1.id, "t1", "u1", ["R1"])
    u_other_r1 = dev_user_context(t1.id, "t1", "u9", ["R1"])
    u2_r2 = dev_user_context(t1.id, "t1", "u2", ["R2"])
    u1_t2 = dev_user_context(t2.id, "t2", "u1", ["R1"])

    stats0 = HostedFormService.dashboard_cache_stats()
    first = await service.get_dashboard_data("t1", "D1", u1_r1)
    assert calls["count"] == 2  # two widgets each scan the table
    assert first["widgets"][0]["data"] == {"total": 1500}
    by_status = {row["status"]: row["cnt"] for row in first["widgets"][1]["data"]}
    assert by_status == {"draft": 500, "doing": 500, "done": 500}
    assert first["generated_at"]

    # second identical call is served from the cache without touching the adapter
    second = await service.get_dashboard_data("t1", "D1", u1_r1)
    assert calls["count"] == 2
    assert second == first
    stats1 = HostedFormService.dashboard_cache_stats()
    assert stats1["hits"] - stats0["hits"] == 1
    assert stats1["misses"] - stats0["misses"] == 1
    assert stats1["entries"] == 1

    # mutating the returned payload must not poison the cached copy
    second["widgets"][0]["data"]["total"] = -1
    third = await service.get_dashboard_data("t1", "D1", u1_r1)
    assert third["widgets"][0]["data"] == {"total": 1500}
    assert calls["count"] == 2

    # different user_id, role (own scope) and tenant must not share cache entries
    other_user = await service.get_dashboard_data("t1", "D1", u_other_r1)
    assert calls["count"] == 4
    assert other_user["widgets"][0]["data"] == {"total": 1500}
    own = await service.get_dashboard_data("t1", "D1", u2_r2)
    assert calls["count"] == 6
    assert own["widgets"][0]["data"] == {"total": 750}
    other_tenant = await service.get_dashboard_data("t2", "D1", u1_t2)
    assert calls["count"] == 8
    assert other_tenant["widgets"][0]["data"] == {"total": 3}

    # authorization runs before cache lookup: role restriction / unknown dashboard unchanged
    r2_d2 = await service.get_dashboard_data("t1", "D2", u2_r2)
    assert r2_d2["widgets"][0]["data"] == {"total": 750}
    with pytest.raises(AppError) as forbidden:
        await service.get_dashboard_data("t1", "D2", u1_r1)
    assert forbidden.value.status_code == 403
    with pytest.raises(AppError) as missing:
        await service.get_dashboard_data("t1", "NOPE", u1_r1)
    assert missing.value.status_code == 404

    # writes invalidate the cache: submit -> new total visible immediately
    created = await service.submit("t1", "F1", {
        "test_no": "NEW-1", "title": "新增", "owner": "u1",
    }, u1_r1, idempotency_key="k-new-1")
    after_submit = calls["count"]
    fresh = await service.get_dashboard_data("t1", "D1", u1_r1)
    assert calls["count"] == after_submit + 2
    assert fresh["widgets"][0]["data"] == {"total": 1501}

    # actions also invalidate the cache: complete moves draft -> done
    rid = created["record"]["record_id"]
    acted = await service.perform_action("t1", "F1", "complete", rid, {}, u1_r1,
                                         idempotency_key="k-complete-1")
    assert acted["record"]["status"] == "done"
    after_action = calls["count"]
    refreshed = await service.get_dashboard_data("t1", "D1", u1_r1)
    assert calls["count"] == after_action + 2
    assert refreshed["widgets"][0]["data"] == {"total": 1501}
    refreshed_status = {row["status"]: row["cnt"] for row in refreshed["widgets"][1]["data"]}
    assert refreshed_status == {"draft": 500, "doing": 500, "done": 501}

    # TTL expiry refetches
    HostedFormService.clear_dashboard_cache()
    service.dashboard_cache_ttl = 0.001
    await service.get_dashboard_data("t1", "D1", u1_r1)
    await asyncio.sleep(0.02)
    before_expiry = calls["count"]
    await service.get_dashboard_data("t1", "D1", u1_r1)
    assert calls["count"] == before_expiry + 2

    # ttl <= 0 disables caching entirely
    service.dashboard_cache_ttl = 0.0
    before_disabled = calls["count"]
    await service.get_dashboard_data("t1", "D1", u1_r1)
    await service.get_dashboard_data("t1", "D1", u1_r1)
    assert calls["count"] == before_disabled + 4

    # use_cache=False bypasses a warm cache
    service.dashboard_cache_ttl = 60.0
    cached = await service.get_dashboard_data("t1", "D1", u1_r1)
    warm = calls["count"]
    await service.get_dashboard_data("t1", "D1", u1_r1)
    assert calls["count"] == warm
    bypass = await service.get_dashboard_data("t1", "D1", u1_r1, use_cache=False)
    assert calls["count"] == warm + 2
    assert bypass["widgets"] == cached["widgets"]

    # bounded entry count evicts oldest entries
    HostedFormService.clear_dashboard_cache()
    monkeypatch.setattr(HostedFormService, "_dashboard_cache_max_entries", 2)
    for uid in ("a", "b", "c"):
        await service.get_dashboard_data("t2", "D1", dev_user_context(t2.id, "t2", uid, ["R1"]))
    assert HostedFormService.dashboard_cache_stats()["entries"] == 2


# ---------------------------------------------------------------------------
# dashboard aggregation perf + data scope + lookup limits
# ---------------------------------------------------------------------------

async def test_dashboard_aggregation_perf_scope_and_lookup_limits(db, tmp_path):
    seed_default_capabilities(db)
    _publish_pack(db, tmp_path)
    adapter = MemoryAdapter(platform="dingtalk")
    tenant = _seed_tenant(db, "t1")
    await _install(db, adapter, tenant)
    table = _project_table(db, tenant)
    actx = AdapterContext(tenant_id=tenant.id, platform="dingtalk")
    for i in range(2000):
        await adapter.create_record(actx, table, {
            "test_no": f"P-{i:05d}", "title": f"项目{i}",
            "status": ("draft", "doing", "done", "skip")[i % 4],
            "owner": "u1" if i % 2 == 0 else "u2",
        })

    session_factory = sessionmaker(bind=db.get_bind(), autoflush=False, autocommit=False,
                                   expire_on_commit=False)
    service = HostedFormService(db, adapter_factory=lambda _p: adapter)
    r1 = dev_user_context(tenant.id, "t1", "u1", ["R1"])
    r2 = dev_user_context(tenant.id, "t1", "u2", ["R2"])

    started = time.perf_counter()
    data = await service.get_dashboard_data("t1", "D1", r1, use_cache=False)
    elapsed = time.perf_counter() - started
    assert elapsed < 2.0, f"dashboard aggregation took {elapsed:.3f}s"
    assert data["widgets"][0]["data"] == {"total": 2000}
    by_status = {row["status"]: row["cnt"] for row in data["widgets"][1]["data"]}
    assert by_status == {"draft": 500, "doing": 500, "done": 500, "skip": 500}
    assert sum(by_status.values()) == 2000

    # data scope preserved: own-scope role sees only records owned by itself
    own = await service.get_dashboard_data("t1", "D1", r2, use_cache=False)
    assert own["widgets"][0]["data"] == {"total": 1000}
    own_status = {row["status"]: row["cnt"] for row in own["widgets"][1]["data"]}
    assert sum(own_status.values()) == 1000

    # lookup data scope + size clamp: service paginates all records then caps page size at 50
    all_lookup = await service.lookup_entity("t1", "test_project", r1, limit=1000)
    assert all_lookup["limit"] == 50 and len(all_lookup["items"]) == 50
    assert all_lookup["total"] == 2000
    own_lookup = await service.lookup_entity("t1", "test_project", r2, limit=1000)
    assert own_lookup["limit"] == 50 and len(own_lookup["items"]) == 50
    assert own_lookup["total"] == 1000
    default_lookup = await service.lookup_entity("t1", "test_project", r1, limit=0)
    assert default_lookup["limit"] == 20 and len(default_lookup["items"]) == 20
    tiny_lookup = await service.lookup_entity("t1", "test_project", r1, limit=-5)
    assert tiny_lookup["limit"] == 1 and len(tiny_lookup["items"]) == 1

    # HTTP boundary: route enforces 1..100, service clamps at 50; per-request services share cache
    app = FastAPI()
    app.state.settings = SimpleNamespace(secret_key="perf-secret")
    app.state.session_factory = session_factory

    def _override_service():
        return HostedFormService(session_factory(), adapter_factory=lambda _p: adapter)

    app.dependency_overrides[forms_router_module._service] = _override_service
    app.include_router(forms_router_module.router)
    token = issue_form_token("perf-secret", {
        "tenant_id": tenant.id, "tenant_code": "t1", "user_id": "u1", "roles": ["R1"],
    })
    headers = {"X-Form-Token": token}
    with TestClient(app) as client:
        assert client.get("/api/v1/lookup/test_project", headers=headers,
                          params={"limit": 101}).status_code == 422
        assert client.get("/api/v1/lookup/test_project", headers=headers,
                          params={"limit": 0}).status_code == 422
        ok = client.get("/api/v1/lookup/test_project", headers=headers, params={"limit": 100})
        assert ok.status_code == 200, ok.text
        assert ok.json()["data"]["limit"] == 50

        HostedFormService.clear_dashboard_cache()
        calls = _wrap_list_records(adapter)
        d1 = client.get("/api/v1/dashboards/D1/data", headers=headers)
        assert d1.status_code == 200, d1.text
        scans = calls["count"]
        d2 = client.get("/api/v1/dashboards/D1/data", headers=headers)
        assert d2.status_code == 200, d2.text
        assert calls["count"] == scans
        assert d2.json()["data"]["generated_at"] == d1.json()["data"]["generated_at"]


# ---------------------------------------------------------------------------
# callback dedupe, concurrency, throughput
# ---------------------------------------------------------------------------

@pytest.fixture
def callback_env(tmp_path):
    engine = build_engine(f"sqlite:///{tmp_path / 'callbacks.db'}")

    @event.listens_for(engine, "connect")
    def _fast_test_sqlite(dbapi_connection, _record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA synchronous=OFF")
        cursor.execute("PRAGMA journal_mode=MEMORY")
        cursor.close()

    init_db(engine)
    factory = make_session_factory(engine)
    db = factory()
    yield db, factory, engine
    db.close()
    engine.dispose()


async def _callback_adapter():
    adapter = MemoryAdapter(platform="test", callback_secret=SECRET)
    ctx = AdapterContext(tenant_id=1, platform="test")
    refs = {}
    for spec in BASE_TABLE_SPECS:
        refs[spec.key] = await adapter.create_table(ctx, spec)
    refs["business_purchase_order"] = await adapter.create_table(
        ctx, TableSpec(key="purchase_order", name="purchase_order", label="采购单", fields=[])
    )
    return adapter, ctx, refs


def _callback_headers(body: bytes) -> dict[str, str]:
    signature = hmac.new(SECRET.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return {"x-signature": f"sha256={signature}", "content-type": "application/json"}


def _callback_body(**payload) -> bytes:
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def _make_callback_tenant(db, refs, code="t1", key="corp-1") -> Tenant:
    tenant = Tenant(tenant_code=code, name=code, status="active", platform="test",
                    platform_tenant_key=key)
    db.add(tenant)
    db.commit()
    db.refresh(tenant)
    binding = TenantPackBinding(
        tenant_id=tenant.id, pack_id="base", pack_version="1.0.0",
        binding_status="active", resource_namespace=f"t{tenant.id}",
        config_snapshot={"table_refs": {
            k: {"table_id": r.table_id, "name": r.name, "key": r.key} for k, r in refs.items()
        }},
    )
    db.add(binding)
    db.commit()
    return tenant


async def test_callback_duplicate_sequential_concurrent_and_throughput(callback_env):
    db, factory, _engine = callback_env
    adapter, _ctx, refs = await _callback_adapter()
    tenant = _make_callback_tenant(db, refs)
    calls: list[str] = []

    def on_form(event, ctx):
        calls.append(event["event_id"])
        return {"ok": True, "event_id": ctx["event_id"]}

    service = CallbackService(db, adapter_factory=lambda _p: adapter)
    service.register_handler("form.submit", on_form)

    # sequential replay: handler fires once, dedupe recorded in job_run_state
    body = _callback_body(event_id="evt-perf-1", event_type="form.submit", tenant_key="corp-1")
    first = await service.handle("test", _callback_headers(body), body)
    second = await service.handle("test", _callback_headers(body), body)
    assert first["status"] == "succeeded" and first["duplicate"] is False
    assert first["tenant_id"] == tenant.id
    assert second["duplicate"] is True and second["result"] == first["result"]
    assert calls == ["evt-perf-1"]
    assert db.query(JobRunState).filter(JobRunState.platform_event_id == "evt-perf-1").count() == 1

    # asyncio.gather duplicate: still one handler invocation
    conc_body = _callback_body(event_id="evt-perf-conc", event_type="form.submit", tenant_key="corp-1")
    res_a, res_b = await asyncio.gather(
        service.handle("test", _callback_headers(conc_body), conc_body),
        service.handle("test", _callback_headers(conc_body), conc_body),
    )
    assert sorted([res_a["duplicate"], res_b["duplicate"]]) == [False, True]
    assert calls.count("evt-perf-conc") == 1

    # multi-thread race: separate sessions all submit the same event id; only one handler runs
    race_body = _callback_body(event_id="evt-perf-race", event_type="form.submit", tenant_key="corp-1")
    race_calls: list[str] = []
    lock = threading.Lock()
    barrier = threading.Barrier(6)

    def _race_worker():
        session = factory()
        svc = CallbackService(session, adapter_factory=lambda _p: adapter)

        def handler(event, ctx):
            with lock:
                race_calls.append(event["event_id"])
            return {"ok": True, "event_id": ctx["event_id"]}

        svc.register_handler("form.submit", handler)
        barrier.wait(timeout=10)
        try:
            return asyncio.run(svc.handle("test", _callback_headers(race_body), race_body))
        finally:
            session.close()

    with ThreadPoolExecutor(max_workers=6) as pool:
        race_results = [f.result(timeout=30) for f in [pool.submit(_race_worker) for _ in range(6)]]
    assert race_calls == ["evt-perf-race"]
    assert sum(1 for r in race_results if r["duplicate"] is False) == 1
    assert all(r["event_id"] == "evt-perf-race" for r in race_results)
    db.expire_all()
    jobs = db.query(JobRunState).filter(JobRunState.platform_event_id == "evt-perf-race").all()
    assert len(jobs) == 1 and jobs[0].status == "succeeded"

    # throughput: 100 distinct events processed under a lenient budget
    started = time.perf_counter()
    for i in range(100):
        batch_body = _callback_body(event_id=f"evt-batch-{i}", event_type="form.submit",
                                    tenant_key="corp-1", seq=i)
        res = await service.handle("test", _callback_headers(batch_body), batch_body)
        assert res["status"] == "succeeded" and res["duplicate"] is False
    elapsed = time.perf_counter() - started
    assert elapsed < 10.0, f"100 callbacks took {elapsed:.3f}s"
    assert len([c for c in calls if c.startswith("evt-batch-")]) == 100
    db.expire_all()
    assert db.query(JobRunState).filter(JobRunState.platform_event_id.like("evt-batch-%")).count() == 100


# ---------------------------------------------------------------------------
# automation scan cursor batching
# ---------------------------------------------------------------------------

async def test_automation_scan_cursor_batches_all_records_without_duplicates():
    adapter = MemoryAdapter(platform="test")
    ctx = AdapterContext(tenant_id=1, platform="test", request_id="req-scan")
    refs = {}
    for spec in BASE_TABLE_SPECS:
        refs[spec.key] = await adapter.create_table(ctx, spec)
    refs["order"] = await adapter.create_table(
        ctx, TableSpec(key="order", name="order", label="订单", fields=[])
    )
    for i in range(250):
        await adapter.create_record(ctx, refs["order"], {
            "order_no": f"D-{i:04d}", "expected_date": "2026-03-12", "status": "open",
        })
    for i in range(30):
        await adapter.create_record(ctx, refs["order"], {
            "order_no": f"F-{i:04d}", "expected_date": "2026-04-30", "status": "open",
        })
    pages = _wrap_list_records(adapter)

    executed_ids: list[str] = []

    async def executor(action, context):
        executed_ids.append(context["object_id"])
        return {"ok": True}

    defs = [{"key": "SCAN-P", "trigger_owner": "service",
             "trigger": {"type": "schedule", "scan_type": "purchase_due",
                         "entity": "order", "cron": "* * * * *"},
             "actions": [{"type": "notify"}]}]
    now = datetime(2026, 3, 10, 8, 0, tzinfo=timezone.utc)
    engine = AutomationEngine(action_executor=executor, table_refs=refs)

    first = await engine.scan_due(tenant={"id": 1}, definitions=defs, adapter=adapter, ctx=ctx, now=now)
    assert first["executed"] == 250
    assert first["errors"] == 0
    assert pages["count"] == 3  # 280 records / 100 per page via cursor
    assert len(executed_ids) == 250 and len(set(executed_ids)) == 250
    assert "SCAN-P" in first["cursor"]

    # a second run at a later run time pages through everything again but dedupes old objects
    for i in range(20):
        await adapter.create_record(ctx, refs["order"], {
            "order_no": f"N-{i:04d}", "expected_date": "2026-03-12", "status": "open",
        })
    started = time.perf_counter()
    second = await engine.scan_due(tenant={"id": 1}, definitions=defs, adapter=adapter, ctx=ctx,
                                   now=now + timedelta(minutes=10), cursor=first["cursor"])
    elapsed = time.perf_counter() - started
    assert elapsed < 2.0, f"second scan took {elapsed:.3f}s"
    duplicates = [r for r in second["results"] if r.get("reason") == "duplicate"]
    assert len(duplicates) == 250
    assert second["executed"] == 20
    assert second["errors"] == 0
    assert pages["count"] == 6
    assert len(executed_ids) == 270 and len(set(executed_ids)) == 270


# ---------------------------------------------------------------------------
# hosted form idempotency
# ---------------------------------------------------------------------------

async def test_hosted_submit_idempotency_replay_and_concurrent(db, tmp_path):
    seed_default_capabilities(db)
    _publish_pack(db, tmp_path)
    adapter = MemoryAdapter(platform="dingtalk")
    tenant = _seed_tenant(db, "t1")
    await _install(db, adapter, tenant)
    service = HostedFormService(db, adapter_factory=lambda _p: adapter, idempotency=IdempotencyGuard())
    user = dev_user_context(tenant.id, "t1", "u1", ["R1"])

    payload = {"test_no": "IDEM-1", "title": "幂等", "owner": "u1"}
    first = await service.submit("t1", "F1", payload, user, idempotency_key="k-idem-1")
    replay = await service.submit("t1", "F1", payload, user, idempotency_key="k-idem-1")
    rid = first["record"]["record_id"]
    assert replay["record"]["record_id"] == rid
    assert (await service.lookup_entity("t1", "test_project", user))["total"] == 1

    # concurrent duplicate submit never creates a second record
    payload2 = {"test_no": "IDEM-2", "title": "并发幂等", "owner": "u1"}
    results = await asyncio.gather(
        service.submit("t1", "F1", payload2, user, idempotency_key="k-idem-2"),
        service.submit("t1", "F1", payload2, user, idempotency_key="k-idem-2"),
        return_exceptions=True,
    )
    ok = []
    for result in results:
        if isinstance(result, dict):
            ok.append(result)
        else:
            assert isinstance(result, AppError) and result.status_code == 409
            assert result.code == ErrorCode.IDEMPOTENCY_CONFLICT
    assert len(ok) >= 1
    if len(ok) == 2:
        assert ok[0]["record"]["record_id"] == ok[1]["record"]["record_id"]
    assert (await service.lookup_entity("t1", "test_project", user))["total"] == 2

    # action replay with the same idempotency key returns the same result
    acted = await service.perform_action("t1", "F1", "complete", rid, {}, user,
                                         idempotency_key="k-act-1")
    again = await service.perform_action("t1", "F1", "complete", rid, {}, user,
                                         idempotency_key="k-act-1")
    assert acted["record"]["status"] == "done"
    assert again["record"]["record_id"] == rid and again["record"]["status"] == "done"
