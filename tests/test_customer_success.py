"""P9-CS-01 customer success: lifecycle, health score, support diagnostics, destruction, console."""
from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401
from app.adapters.base import QuerySpec, TableRef
from app.adapters.memory import MemoryAdapter
from app.adapters.registry import reset_adapters
from app.audit import audit_action
from app.config import Settings
from app.db import Base, utcnow
from app.errors import AppError, ErrorCode
from app.main import create_app
from app.models import ConsoleUser, RuntimeAuditLog, SchedulerTask, TenantSubscription, UsageEvent
from app.security import hash_password
from app.v1.billing_support import month_key, seed_default_plans
from app.v1.customer_success import get_lifecycle, list_customer_success, terminate_tenant, transition_lifecycle
from app.v1.customer_success_destruction import (
    DestructionService, get_latest_destruction_summary, verify_destruction_digest)
from app.v1.customer_success_insights import build_support_diagnostics, compute_health_score
from app.v1.pack.installer import PackEngine
from test_pack_switch import asset_of, ctx_for, install_pack, publish_pack, seed_rows, seed_tenant


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    session = Session()
    yield session
    session.close()
    engine.dispose()


@pytest.fixture
def settings(tmp_path):
    return Settings(
        database_url=f"sqlite:///{tmp_path}/customer_success.db", adapter_mode="memory",
        secret_key="cs-test-secret", bootstrap_admin_username="admin",
        bootstrap_admin_password="AdminPass123", app_env="test")


@pytest.fixture
def adapter():
    return MemoryAdapter(platform="dingtalk")


@pytest.fixture
def app(settings, adapter, tmp_path):
    reset_adapters()
    application = create_app(settings, adapter_factory=lambda platform: adapter)
    application.state.snapshot_dir = tmp_path / "snapshots"
    return application


@pytest.fixture
def client(app):
    with TestClient(app) as c:
        yield c


def _add_user(app, tenant_id, username, role, password="Passw0rd!"):
    with app.state.session_factory() as db:
        db.add(ConsoleUser(
            tenant_id=tenant_id, username=username, name=username, role=role,
            password_hash=hash_password(password), must_change_password=False, status="active"))
        db.commit()


def _login(client, username, password):
    resp = client.post("/admin/api/v1/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text


def _console_login(client, username, password):
    resp = client.post("/console/login", data={"username": username, "password": password},
                       follow_redirects=False)
    assert resp.status_code == 303, resp.text


def _create_tenant(client, code):
    resp = client.post("/admin/api/v1/tenants", json={
        "tenant_code": code, "name": f"租户 {code}", "platform": "dingtalk",
        "platform_tenant_key": f"corp-{code}"})
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]


def _trial_sub(tenant_id, now, end_days, start_days=0):
    return TenantSubscription(
        tenant_id=tenant_id, plan_code="trial", status="trial",
        period_start=now + timedelta(days=start_days), period_end=now + timedelta(days=end_days))


def test_lifecycle_transitions_idempotency_audit(db):
    tenant = seed_tenant(db, "dingtalk", "lc1")
    now = utcnow()
    state = get_lifecycle(db, tenant.id, now=now)
    assert state["lifecycle_status"] == "trial"
    assert state["allowed_transitions"] == ["active", "grace", "suspended", "terminated"]

    moved = transition_lifecycle(db, tenant.id, "active", actor="admin", reason="go live", now=now)
    assert moved["changed"] is True and moved["idempotent"] is False
    assert moved["lifecycle_status"] == "active" and moved["subscription_status"] == "active"
    assert "trial" not in moved["allowed_transitions"]

    count_before = db.query(RuntimeAuditLog).filter_by(action="tenant.lifecycle.transition").count()
    again = transition_lifecycle(db, tenant.id, "active", actor="admin", reason="again", now=now)
    assert again["changed"] is False and again["idempotent"] is True and again["lifecycle_status"] == "active"
    assert db.query(RuntimeAuditLog).filter_by(action="tenant.lifecycle.transition").count() == count_before

    audit = db.query(RuntimeAuditLog).filter_by(action="tenant.lifecycle.transition").order_by(
        RuntimeAuditLog.id.asc()).first()
    assert audit.actor_id == "admin" and audit.reason == "go live"
    assert audit.before_json["lifecycle_status"] == "trial"
    assert audit.after_json["lifecycle_status"] == "active"

    with pytest.raises(AppError) as exc:
        transition_lifecycle(db, tenant.id, "trial", actor="admin", reason="downgrade", now=now)
    assert exc.value.code == ErrorCode.INVALID_TRANSITION and exc.value.status_code == 409
    assert exc.value.details["from"] == "active" and "trial" not in exc.value.details["allowed"]
    for target, reason in (("bogus", "x"), ("grace", "   ")):
        with pytest.raises(AppError) as exc:
            transition_lifecycle(db, tenant.id, target, actor="admin", reason=reason, now=now)
        assert exc.value.status_code == 422

    suspended = transition_lifecycle(db, tenant.id, "suspended", actor="admin", reason="pause", now=now)
    assert suspended["lifecycle_status"] == "suspended" and suspended["tenant_status"] == "frozen"
    with pytest.raises(AppError) as exc:
        transition_lifecycle(db, tenant.id, "grace", actor="admin", reason="no grace", now=now)
    assert exc.value.code == ErrorCode.INVALID_TRANSITION
    resumed = transition_lifecycle(db, tenant.id, "active", actor="admin", reason="resume", now=now)
    assert resumed["tenant_status"] == "active"

    with pytest.raises(AppError) as exc:
        terminate_tenant(db, tenant.id, actor="admin", reason="bye", confirm=False, now=now)
    assert exc.value.status_code == 422
    ended = terminate_tenant(db, tenant.id, actor="admin", reason="bye", confirm=True, now=now)
    assert ended["lifecycle_status"] == "terminated" and ended["tenant_status"] == "terminated"
    assert ended["allowed_transitions"] == []
    for target in ("active", "grace", "trial", "suspended"):
        with pytest.raises(AppError) as exc:
            transition_lifecycle(db, tenant.id, target, actor="admin", reason="no", now=now)
        assert exc.value.code == ErrorCode.INVALID_TRANSITION


def test_lifecycle_expiry_grace_reminders_and_sorting(db):
    now = utcnow()
    seed_default_plans(db)
    trial = seed_tenant(db, "dingtalk", "exp-trial")
    far = seed_tenant(db, "dingtalk", "exp-far")
    expired = seed_tenant(db, "dingtalk", "exp-old")
    db.add_all([_trial_sub(trial.id, now, 3, -11), _trial_sub(far.id, now, 30),
                _trial_sub(expired.id, now, -1, -20)])
    db.commit()

    state = get_lifecycle(db, trial.id, now=now)
    assert state["expiring_soon"] is True and state["overdue"] is False
    assert state["reminder"] == "trial_expiring" and state["days_remaining"] == 3
    far_state = get_lifecycle(db, far.id, now=now)
    assert far_state["reminder"] is None and far_state["expiring_soon"] is False

    grace = get_lifecycle(db, expired.id, now=now)
    assert grace["lifecycle_status"] == "grace"
    assert grace["reminder"] == "grace_expiring" and grace["days_remaining"] == 6
    rows = db.query(RuntimeAuditLog).filter_by(
        tenant_id=expired.id, action="tenant.lifecycle.expire").all()
    assert len(rows) == 1 and rows[0].reason == "trial_expired" and rows[0].actor_type == "system"

    gone = get_lifecycle(db, expired.id, now=now + timedelta(days=8))
    assert gone["lifecycle_status"] == "suspended" and gone["tenant_status"] == "frozen"
    assert gone["allowed_transitions"] == ["active", "terminated"]
    assert db.query(RuntimeAuditLog).filter_by(
        tenant_id=expired.id, action="tenant.lifecycle.expire", reason="grace_expired").count() == 1

    after = seed_tenant(db, "dingtalk", "exp-after")
    db.add(_trial_sub(after.id, now, 20))
    db.commit()
    data = asyncio.run(list_customer_success(db, now=now, compute_health=False))
    expiring_ids = [i["tenant_id"] for i in data["items"] if i["expires_at"]]
    assert expiring_ids == [trial.id, after.id, far.id]
    assert [r["tenant_id"] for r in data["reminders"]] == [trial.id]
    assert data["expiring_soon_count"] == 1
    with pytest.raises(AppError) as exc:
        asyncio.run(list_customer_success(db, lifecycle_status="bogus"))
    assert exc.value.status_code == 422


def test_health_score_factors_and_degradation(db, monkeypatch):
    now = utcnow()
    seed_default_plans(db)
    tenant = seed_tenant(db, "dingtalk", "hc1")
    db.add(_trial_sub(tenant.id, now, 10, -4))
    db.add(ConsoleUser(
        tenant_id=tenant.id, username="owner-hc1", name="Owner", role="tenant_owner",
        password_hash=hash_password("Passw0rd!"), must_change_password=False, status="active",
        last_login_at=now - timedelta(days=1)))
    db.add(SchedulerTask(
        tenant_id=tenant.id, task_type="notification", dedupe_key="dead-hc1", status="dead",
        alert_flag=True, updated_at=now - timedelta(hours=2)))
    db.add(UsageEvent(
        tenant_id=tenant.id, metric="api_requests", quantity=11000, idempotency_key="usage-hc1",
        period_month=month_key(now), occurred_at=now))
    db.commit()

    score = asyncio.run(compute_health_score(db, tenant.id, now=now))
    assert [f["key"] for f in score["factors"]] == [
        "lifecycle", "pack", "scheduler", "notifications", "activity", "quota"]
    assert sum(f["weight"] for f in score["factors"]) == 100
    assert score["score"] == int(round(
        sum(f["weight"] * f["score"] / 100.0 for f in score["factors"])))
    assert score["grade"] in {"healthy", "watch", "at_risk", "critical"}
    assert score["degraded"] is False and score["model_version"] == "v1"
    by_key = {f["key"]: f for f in score["factors"]}
    assert by_key["lifecycle"]["score"] == 85
    assert by_key["pack"]["score"] == 20 and by_key["scheduler"]["score"] == 70
    assert by_key["scheduler"]["detail"]["dead_letters_30d"] == 1
    assert by_key["notifications"]["score"] == 70
    assert by_key["activity"]["detail"]["days_since_activity"] == 1
    assert by_key["quota"]["score"] == 20 and by_key["quota"]["detail"]["over_quota"] is True

    monkeypatch.setattr(
        "app.v1.customer_success_insights._factor_scheduler",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("scheduler db unavailable")))
    degraded = asyncio.run(compute_health_score(db, tenant.id, now=now))
    assert degraded["degraded"] is True
    assert degraded["score"] == int(round(
        sum(f["weight"] * f["score"] / 100.0 for f in degraded["factors"])))
    factors = {f["key"]: f for f in degraded["factors"]}
    assert factors["scheduler"]["status"] == "degraded" and factors["scheduler"]["score"] == 50
    assert any(w["factor"] == "scheduler" for w in degraded["warnings"])
    listed = asyncio.run(list_customer_success(db, compute_health=True))
    assert listed["count"] == 1 and listed["items"][0]["health"]["degraded"] is True


def test_support_diagnostics_isolation_and_degradation(db, monkeypatch):
    now = utcnow()
    adapter = MemoryAdapter(platform="dingtalk")
    a = seed_tenant(db, "dingtalk", "diag-a")
    b = seed_tenant(db, "dingtalk", "diag-b")
    audit_action(db, actor="owner-a", action="pack.install.failed", object_type="tenant",
                 object_id=str(a.id), tenant_id=a.id, result="failed", reason="a failed")
    audit_action(db, actor="owner-b", action="billing.export", object_type="tenant",
                 object_id=str(b.id), tenant_id=b.id, result="failed", reason="b failed")
    audit_action(db, actor="owner-a", action="tenant.update", object_type="tenant",
                 object_id=str(a.id), tenant_id=a.id, result="ok")

    diag = asyncio.run(build_support_diagnostics(
        db, a.id, now=now, adapter_factory=lambda platform: adapter))
    assert diag["tenant_id"] == a.id and diag["tenant"]["data"]["tenant_code"] == "diag-a"
    for section in ("tenant", "lifecycle", "billing", "pack_health", "drift",
                    "audit_anomalies", "impersonation"):
        assert section in diag
    assert diag["pack_health"]["status"] == "ok" and diag["pack_health"]["data"]["issues_count"] >= 1
    anomalies = diag["audit_anomalies"]["data"]["items"]
    assert [row["reason"] for row in anomalies] == ["a failed"]
    assert all(row["result"] != "ok" for row in anomalies)
    hint = diag["impersonation"]["data"]
    assert hint["available"] is True and hint["grant_endpoint"].endswith(
        "/security/impersonation-grants")

    async def health_boom(self, tenant_id):
        raise RuntimeError("platform unavailable")

    monkeypatch.setattr(PackEngine, "health", health_boom)
    degraded = asyncio.run(build_support_diagnostics(
        db, a.id, now=now, adapter_factory=lambda platform: adapter))
    assert degraded["status"] == "degraded"
    assert degraded["pack_health"]["status"] == "degraded" and degraded["pack_health"]["data"] is None
    assert "platform unavailable" in degraded["pack_health"]["error"]
    assert degraded["tenant"]["status"] == "ok" and degraded["lifecycle"]["status"] == "ok"
    assert degraded["audit_anomalies"]["status"] == "ok"
    assert any(w["section"] == "pack_health" for w in degraded["warnings"])


async def _biz_rows(adapter, db, tenant):
    asset = asset_of(db, tenant.id, "BIZ", "table", "biz_project")
    ref = asset.platform_ref
    tref = TableRef(table_id=ref["table_id"], name=ref["name"], key=ref["key"])
    return (await adapter.list_records(ctx_for(tenant), tref, QuerySpec(limit=100))).items


async def test_destruction_flow_dual_person_backup_and_digest(db, tmp_path):
    adapter = MemoryAdapter(platform="dingtalk")
    publish_pack(db, tmp_path, "BIZ", "biz")
    tenant = seed_tenant(db, "dingtalk", "term1")
    await install_pack(db, adapter, tenant.id, "BIZ")
    await seed_rows(db, adapter, tenant, "BIZ", "biz_project", [
        {"test_no": tenant.tenant_code, "title": "to destroy"},
        {"test_no": "KEEP-1", "title": "keep"}])
    svc = DestructionService(
        db, adapter_factory=lambda platform: adapter, snapshot_dir=tmp_path / "snaps")
    now = utcnow()

    with pytest.raises(AppError) as exc:
        await svc.request_destruction(tenant.id, reason="bye", actor="admin")
    assert exc.value.status_code == 409

    terminate_tenant(db, tenant.id, actor="admin", reason="contract ended", confirm=True, now=now)
    req = await svc.request_destruction(tenant.id, reason="contract ended", actor="admin")
    rid = req["destruction_request"]["record_id"]
    assert req["requested_by"] == "admin" and req["destruction_request"]["status"] == "pending"
    assert db.query(RuntimeAuditLog).filter_by(
        tenant_id=tenant.id, action="tenant.destruction.request").count() == 1

    with pytest.raises(AppError) as exc:
        await svc.approve_destruction(tenant.id, rid, approver="admin")
    assert exc.value.code == ErrorCode.SELF_APPROVAL_FORBIDDEN
    with pytest.raises(AppError) as exc:
        await svc.execute_destruction(
            tenant.id, rid, executor="ops", confirm_tenant_code=tenant.tenant_code)
    assert exc.value.status_code == 409

    approved = await svc.approve_destruction(tenant.id, rid, approver="reviewer", comment="checked")
    assert approved["approved"] is True and approved["destruction_request"]["status"] == "approved"
    assert db.query(RuntimeAuditLog).filter_by(
        tenant_id=tenant.id, action="tenant.destruction.decision").count() == 1

    with pytest.raises(AppError) as exc:
        await svc.execute_destruction(
            tenant.id, rid, executor="reviewer", confirm_tenant_code=tenant.tenant_code)
    assert exc.value.status_code == 422
    with pytest.raises(AppError) as exc:
        await svc.execute_destruction(tenant.id, rid, executor="ops", confirm_tenant_code="WRONG")
    assert exc.value.status_code == 422

    summary = await svc.execute_destruction(
        tenant.id, rid, executor="ops", confirm_tenant_code=tenant.tenant_code, reason="final wipe")
    assert summary["verified"] is True
    assert summary["backup"]["performed"] is True and summary["backup"]["snapshot_id"]
    assert summary["deletion"]["result"] == "deleted"
    assert summary["deletion"]["deletion_proof"]["total_deleted"] == 1
    assert (summary["requester"], summary["approver"], summary["executor"]) == (
        "admin", "reviewer", "ops")
    assert verify_destruction_digest(summary) is True
    assert verify_destruction_digest({**summary, "tenant_code": "other"}) is False
    assert db.query(RuntimeAuditLog).filter_by(
        tenant_id=tenant.id, action="tenant.destruction.execute", result="ok").count() == 1
    assert [r.fields["test_no"] for r in await _biz_rows(adapter, db, tenant)] == ["KEEP-1"]

    latest = get_latest_destruction_summary(db, tenant.id)
    assert latest["digest_valid"] is True and latest["result"] == "ok"
    assert latest["executed_by"] == "ops"

    req2 = await svc.request_destruction(tenant.id, reason="second", actor="admin")
    rid2 = req2["destruction_request"]["record_id"]
    await svc.approve_destruction(tenant.id, rid2, approver="reviewer")

    class _FailingBackup:
        async def export_tenant(self, tenant_id, actor=None, **kwargs):
            raise RuntimeError("backup unavailable")

    failing = DestructionService(db, data_requests=svc.data_requests, backup=_FailingBackup())
    with pytest.raises(AppError) as exc:
        await failing.execute_destruction(
            tenant.id, rid2, executor="ops", confirm_tenant_code=tenant.tenant_code)
    assert exc.value.status_code == 409 and "backup unavailable" in exc.value.message
    assert db.query(RuntimeAuditLog).filter_by(
        tenant_id=tenant.id, action="tenant.destruction.execute").count() == 1


def test_api_lifecycle_permissions_isolation_and_help(app, client):
    base = "/admin/api/v1"
    _login(client, "admin", "AdminPass123")
    ta = _create_tenant(client, "apita")
    tb = _create_tenant(client, "apitb")
    for tid, username, role in ((ta["id"], "owner-ta", "tenant_owner"),
                                (ta["id"], "admin-ta", "tenant_admin"),
                                (ta["id"], "staff-ta", "operator"),
                                (tb["id"], "owner-tb", "tenant_owner")):
        _add_user(app, tid, username, role)

    moved = client.post(f"{base}/tenants/{ta['id']}/lifecycle/transition",
                        json={"to_status": "active", "reason": "activate contract"})
    assert moved.status_code == 200, moved.text
    assert moved.json()["data"]["lifecycle_status"] == "active"
    illegal = client.post(f"{base}/tenants/{ta['id']}/lifecycle/transition",
                          json={"to_status": "trial", "reason": "no"})
    assert illegal.status_code == 409 and illegal.json()["code"] == "INVALID_TRANSITION"
    assert client.post(f"{base}/tenants/{ta['id']}/terminate",
                       json={"reason": "end", "confirm": False}).status_code == 422
    assert client.post(f"{base}/tenants/{ta['id']}/destruction/request",
                       json={"reason": "x"}).status_code == 409
    assert client.get(f"{base}/tenants/{ta['id']}/destruction-summary").status_code == 404

    with TestClient(app) as owner:
        _login(owner, "owner-ta", "Passw0rd!")
        own = owner.get(f"{base}/tenants/{ta['id']}/lifecycle")
        assert own.status_code == 200 and own.json()["data"]["lifecycle_status"] == "active"
        health = owner.get(f"{base}/tenants/{ta['id']}/health-score")
        assert health.status_code == 200 and 0 <= health.json()["data"]["score"] <= 100
        diag = owner.get(f"{base}/tenants/{ta['id']}/support-diagnostics")
        assert diag.status_code == 200 and diag.json()["data"]["tenant_id"] == ta["id"]
        for suffix in ("lifecycle", "health-score", "support-diagnostics", "destruction-summary"):
            assert owner.get(f"{base}/tenants/{tb['id']}/{suffix}").status_code == 403
        for path, payload in (("lifecycle/transition", {"to_status": "suspended", "reason": "x"}),
                              ("terminate", {"reason": "x", "confirm": True}),
                              ("destruction/request", {"reason": "x"})):
            assert owner.post(f"{base}/tenants/{ta['id']}/{path}", json=payload).status_code == 403
        assert owner.get(f"{base}/customer-success/tenants").status_code == 403
        help_resp = owner.get(f"{base}/customer-success/help")
        assert help_resp.status_code == 200
        help_data = help_resp.json()["data"]
        assert help_data["contact"]["support_email"] == "erik@erik.xyz"
        assert any(e.get("console_path") == "/console/customer-success" for e in help_data["self_service"])

    with TestClient(app) as admin_ta:
        _login(admin_ta, "admin-ta", "Passw0rd!")
        for suffix in ("lifecycle", "health-score"):
            assert admin_ta.get(f"{base}/tenants/{ta['id']}/{suffix}").status_code == 200
    with TestClient(app) as staff_ta:
        _login(staff_ta, "staff-ta", "Passw0rd!")
        assert staff_ta.get(f"{base}/tenants/{ta['id']}/lifecycle").status_code == 403
    with TestClient(app) as anon:
        assert anon.get(f"{base}/customer-success/help").status_code == 401

    listed = client.get(f"{base}/customer-success/tenants?include_health=false")
    assert listed.status_code == 200
    codes = [i["tenant_code"] for i in listed.json()["data"]["items"]]
    assert "apita" in codes and "apitb" in codes

    term = client.post(f"{base}/tenants/{ta['id']}/terminate",
                       json={"reason": "end", "confirm": True})
    assert term.status_code == 200 and term.json()["data"]["lifecycle_status"] == "terminated"
    again = client.post(f"{base}/tenants/{ta['id']}/terminate",
                        json={"reason": "end", "confirm": True})
    assert again.status_code == 200 and again.json()["data"]["idempotent"] is True


def test_console_customer_success_and_help_pages(app, client):
    _login(client, "admin", "AdminPass123")
    ta = _create_tenant(client, "cona")
    tb = _create_tenant(client, "conb")
    for tid, username, role in ((ta["id"], "owner-cona", "tenant_owner"),
                                (ta["id"], "staff-cona", "operator"),
                                (tb["id"], "owner-conb", "tenant_owner")):
        _add_user(app, tid, username, role)
    now = utcnow()
    with app.state.session_factory() as db:
        seed_default_plans(db)
        db.add_all([_trial_sub(ta["id"], now, 2, -12), _trial_sub(tb["id"], now, 5, -9)])
        db.commit()

    _console_login(client, "admin", "AdminPass123")
    page = client.get("/console/customer-success")
    assert page.status_code == 200, page.text
    html = page.text
    assert "客户成功中心" in html and "cona" in html and "conb" in html
    reminders = html[html.index("到期提醒（按到期日排序）"):html.index("租户生命周期与健康分")]
    assert reminders.index("租户 cona") < reminders.index("租户 conb")
    assert "试用即将到期" in reminders

    detail = client.get(f"/console/customer-success?tenant_id={ta['id']}")
    assert detail.status_code == 200, detail.text
    assert "支持诊断" in detail.text and "健康因子分解" in detail.text
    assert "impersonation-grants" in detail.text
    bad_status = client.get("/console/customer-success?status=bogus", follow_redirects=False)
    assert bad_status.status_code == 303 and "error=" in bad_status.headers["location"]

    help_page = client.get("/console/help")
    assert help_page.status_code == 200, help_page.text
    assert "erik@erik.xyz" in help_page.text and "/console/customer-success" in help_page.text
    assert "常见问题与处理" in help_page.text

    with TestClient(app) as owner_a:
        _console_login(owner_a, "owner-cona", "Passw0rd!")
        own_page = owner_a.get("/console/customer-success")
        assert own_page.status_code == 200, own_page.text
        assert "cona" in own_page.text and "conb" not in own_page.text
        assert "支持诊断" in own_page.text
        cross = owner_a.get(f"/console/customer-success?tenant_id={tb['id']}",
                            follow_redirects=False)
        assert cross.status_code == 303
        assert cross.headers["location"].startswith(f"/console/customer-success?tenant_id={ta['id']}")

    with TestClient(app) as staff:
        _console_login(staff, "staff-cona", "Passw0rd!")
        denied = staff.get("/console/customer-success", follow_redirects=False)
        assert denied.status_code == 303 and denied.headers["location"].startswith("/console/account")

    with TestClient(app) as anon:
        for path in ("/console/customer-success", "/console/help"):
            resp = anon.get(path, follow_redirects=False)
            assert resp.status_code == 303 and resp.headers["location"] == "/console/login"
