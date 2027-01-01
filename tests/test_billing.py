"""SaaS billing: migration 0007, plans, subscriptions, usage metering, quota guard, exports, console."""
from __future__ import annotations

import csv
import io
import os
import sqlite3
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.errors import AppError, ErrorCode
from app.main import create_app
from app.models import (
    ConsoleUser, JobRunState, RuntimeAuditLog, TenantSubscription, UsageEvent,
)
from app.security import hash_password
from app.v1.billing import ensure_tenant_quota

ROOT = Path(__file__).resolve().parents[1]
EXPORT_COLUMNS = [
    "tenant_id", "tenant_code", "tenant_name", "month", "plan_code", "subscription_status",
    "metric", "unit", "used", "quota", "remaining", "overage", "cost_usd",
    "usage_cost_usd", "monthly_price_usd", "estimated_cost_usd", "generated_at", "digest",
]


def _settings(tmp_path, name: str = "billing.db") -> Settings:
    return Settings(
        database_url=f"sqlite:///{tmp_path / name}",
        adapter_mode="memory",
        secret_key="billing-test-secret",
        bootstrap_admin_username="admin",
        bootstrap_admin_password="AdminPass123",
        app_env="test",
    )


def _login_api(client: TestClient, username: str = "admin", password: str = "AdminPass123") -> None:
    resp = client.post(
        "/admin/api/v1/auth/login", json={"username": username, "password": password},
    )
    assert resp.status_code == 200, resp.text


def _create_tenant(client: TestClient, code: str) -> dict:
    resp = client.post("/admin/api/v1/tenants", json={
        "tenant_code": code, "name": f"租户 {code}", "platform": "dingtalk",
        "platform_tenant_key": f"corp-{code}",
        "owner_username": f"owner-{code}", "owner_password": "OwnerPass123",
        "owner_name": "Owner",
    })
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]


def _add_user(app, username: str, role: str, tenant_id: int | None = None) -> None:
    with app.state.session_factory() as db:
        db.add(ConsoleUser(
            tenant_id=tenant_id, username=username, name=username, role=role,
            password_hash=hash_password("UserPass123"), must_change_password=False,
            status="active",
        ))
        db.commit()


def test_migration_0007_upgrade_and_downgrade(tmp_path):
    db_path = tmp_path / "migration-0007.db"
    env = {**os.environ, "DATABASE_URL": f"sqlite:///{db_path}"}

    def alembic(*args: str):
        proc = subprocess.run(
            [sys.executable, "-m", "alembic", *args],
            cwd=ROOT, env=env, capture_output=True, text=True, timeout=60,
        )
        assert proc.returncode == 0, proc.stderr
        return proc

    alembic("upgrade", "head")
    con = sqlite3.connect(db_path)
    try:
        tables = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        columns = {row[1] for row in con.execute("PRAGMA table_info(erik_usage_event)")}
        sub_columns = {row[1] for row in con.execute("PRAGMA table_info(erik_tenant_subscription)")}
        plan_columns = {row[1] for row in con.execute("PRAGMA table_info(erik_billing_plan)")}
        event_sql = con.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='erik_usage_event'"
        ).fetchone()[0]
        sub_sql = con.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='erik_tenant_subscription'"
        ).fetchone()[0]
        plan_sql = con.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='erik_billing_plan'"
        ).fetchone()[0]
        indexes = {row[1] for row in con.execute("PRAGMA index_list(erik_usage_event)")}
        version = con.execute("SELECT version_num FROM alembic_version").fetchone()
    finally:
        con.close()
    assert {"erik_billing_plan", "erik_tenant_subscription", "erik_usage_event"} <= tables
    assert {
        "id", "tenant_id", "metric", "quantity", "cost_usd", "idempotency_key",
        "occurred_at", "period_month", "metadata", "created_at",
    } <= columns
    assert {"tenant_id", "plan_code", "status", "period_start", "period_end",
            "quota_overrides", "created_by", "updated_by"} <= sub_columns
    assert {"code", "name", "description", "monthly_price_usd", "limits", "status"} <= plan_columns
    assert "uq_billing_plan_code" in plan_sql
    assert "uq_subscription_tenant" in sub_sql
    assert "uq_usage_event_idempotency" in event_sql
    assert {"idx_usage_event_tenant_month", "idx_usage_event_occurred"} <= indexes
    assert version == ("0015",)

    alembic("downgrade", "0006")
    con = sqlite3.connect(db_path)
    try:
        tables = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        version = con.execute("SELECT version_num FROM alembic_version").fetchone()
    finally:
        con.close()
    assert not ({"erik_billing_plan", "erik_tenant_subscription", "erik_usage_event"} & tables)
    assert "erik_runtime_feature_switch" in tables
    assert version == ("0006",)

    alembic("upgrade", "head")
    con = sqlite3.connect(db_path)
    try:
        tables = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        version = con.execute("SELECT version_num FROM alembic_version").fetchone()
    finally:
        con.close()
    assert {"erik_billing_plan", "erik_tenant_subscription", "erik_usage_event"} <= tables
    assert version == ("0015",)


def test_default_plans_seeded_and_plan_catalog_management(tmp_path):
    app = create_app(_settings(tmp_path))
    with TestClient(app) as admin:
        _login_api(admin)
        listed = admin.get("/admin/api/v1/billing/plans")
        assert listed.status_code == 200, listed.text
        by_code = {p["code"]: p for p in listed.json()["data"]}
        assert {"trial", "starter", "pro", "enterprise"} <= set(by_code)
        assert by_code["trial"]["monthly_price_usd"] == 0.0
        assert by_code["trial"]["status"] == "active"
        assert set(by_code["pro"]["limits"]) == {
            "api_requests", "platform_writes", "snapshot_bytes", "llm_tokens", "members",
        }
        assert by_code["pro"]["limits"]["api_requests"] == 1_000_000

        created = admin.post("/admin/api/v1/billing/plans", json={
            "code": "growth", "name": "成长版", "description": "自定义方案",
            "monthly_price_usd": 199.5,
            "limits": {"api_requests": 5000, "platform_writes": 200, "llm_tokens": None},
        })
        assert created.status_code == 200, created.text
        data = created.json()["data"]
        assert data["code"] == "growth" and data["status"] == "active"
        assert data["limits"] == {"api_requests": 5000, "platform_writes": 200, "llm_tokens": None}

        dup = admin.post("/admin/api/v1/billing/plans", json={"code": "growth", "name": "重复"})
        assert dup.status_code == 409 and dup.json()["code"] == ErrorCode.CONFLICT
        for body in (
            {"code": "Bad Code", "name": "x"},
            {"code": "okcode", "name": ""},
            {"code": "okcode", "name": "x", "monthly_price_usd": -1},
            {"code": "okcode", "name": "x", "limits": {"unknown_metric": 1}},
            {"code": "okcode", "name": "x", "limits": {"api_requests": -5}},
            {"code": "okcode", "name": "x", "status": "paused"},
            {"code": "okcode", "name": "x", "extra": 1},
        ):
            resp = admin.post("/admin/api/v1/billing/plans", json=body)
            assert resp.status_code == 422, (body, resp.text)

        upd = admin.put("/admin/api/v1/billing/plans/growth", json={
            "name": "成长版 Plus", "monthly_price_usd": 299, "limits": {"api_requests": 8000},
        })
        assert upd.status_code == 200, upd.text
        upd_data = upd.json()["data"]
        assert upd_data["name"] == "成长版 Plus" and upd_data["monthly_price_usd"] == 299.0
        assert upd_data["limits"] == {"api_requests": 8000}
        assert admin.put("/admin/api/v1/billing/plans/growth", json={}).status_code == 422
        assert admin.put("/admin/api/v1/billing/plans/missing", json={"name": "x"}).status_code == 404

        assert admin.delete("/admin/api/v1/billing/plans/growth").status_code == 409
        disabled = admin.delete("/admin/api/v1/billing/plans/growth?confirm=true")
        assert disabled.status_code == 200, disabled.text
        assert disabled.json()["data"]["status"] == "disabled"
        active = admin.get("/admin/api/v1/billing/plans", params={"status": "active"}).json()["data"]
        assert "growth" not in {p["code"] for p in active}
        disabled_list = admin.get(
            "/admin/api/v1/billing/plans", params={"status": "disabled"},
        ).json()["data"]
        assert [p["code"] for p in disabled_list] == ["growth"]
        assert admin.delete("/admin/api/v1/billing/plans/nope?confirm=true").status_code == 404
        assert admin.get("/admin/api/v1/billing/plans", params={"status": "weird"}).status_code == 422

    with app.state.session_factory() as db:
        rows = (
            db.query(RuntimeAuditLog).filter(RuntimeAuditLog.object_type == "billing_plan")
            .order_by(RuntimeAuditLog.id).all()
        )
        assert [r.action for r in rows] == [
            "billing_plan.create", "billing_plan.update", "billing_plan.disable",
        ]
        assert all(r.actor_id == "admin" for r in rows)
        assert rows[0].object_id == "growth" and rows[0].after_json["code"] == "growth"
        assert rows[1].before_json["name"] == "成长版" and rows[1].after_json["name"] == "成长版 Plus"
        assert rows[2].before_json == {"status": "active"} and rows[2].after_json == {"status": "disabled"}


def test_subscription_lifecycle_tenant_isolation_and_audit(tmp_path):
    app = create_app(_settings(tmp_path))
    with TestClient(app) as admin:
        _login_api(admin)
        a = _create_tenant(admin, "suba")
        b = _create_tenant(admin, "subb")
        c = _create_tenant(admin, "subc")
        _add_user(app, "admin-suba", "tenant_admin", a["id"])
        assert admin.get(f"/admin/api/v1/billing/tenants/{a['id']}/subscription").status_code == 404

        created = admin.post(f"/admin/api/v1/billing/tenants/{a['id']}/subscription", json={
            "plan_code": "starter", "status": "trial",
            "period_start": "2026-01-01", "period_end": "2026-02-01T00:00:00Z",
            "quota_overrides": {"llm_tokens": 12345},
        })
        assert created.status_code == 200, created.text
        sub = created.json()["data"]
        assert sub["tenant_id"] == a["id"] and sub["plan_code"] == "starter"
        assert sub["status"] == "trial" and sub["plan"]["code"] == "starter"
        assert sub["period_start"].startswith("2026-01-01T00:00:00")
        assert sub["period_end"].startswith("2026-02-01T00:00:00")
        assert sub["quota_overrides"] == {"llm_tokens": 12345}
        assert sub["created_by"] == "admin" and sub["updated_by"] == "admin"

        created_b = admin.post(f"/admin/api/v1/billing/tenants/{b['id']}/subscription", json={
            "plan_code": "trial", "status": "active",
        })
        assert created_b.status_code == 200, created_b.text
        sub_b = created_b.json()["data"]
        start_b = datetime.fromisoformat(sub_b["period_start"])
        end_b = datetime.fromisoformat(sub_b["period_end"])
        assert end_b > start_b

        dup = admin.post(
            f"/admin/api/v1/billing/tenants/{a['id']}/subscription", json={"plan_code": "pro"},
        )
        assert dup.status_code == 409
        for body in (
            {"plan_code": "missing_plan"},
            {"plan_code": "starter", "status": "bogus"},
            {"plan_code": "starter", "period_start": "2026-02-01", "period_end": "2026-01-01"},
            {"plan_code": "starter", "quota_overrides": {"unknown_metric": 1}},
            {"plan_code": "starter", "extra": 1},
        ):
            resp = admin.post(f"/admin/api/v1/billing/tenants/{c['id']}/subscription", json=body)
            assert resp.status_code == 422, (body, resp.text)

        listed = admin.get("/admin/api/v1/billing/subscriptions")
        assert listed.status_code == 200, listed.text
        assert {item["tenant_id"] for item in listed.json()["data"]} == {a["id"], b["id"]}
        only_active = admin.get(
            "/admin/api/v1/billing/subscriptions", params={"status": "active"},
        ).json()["data"]
        assert [item["tenant_id"] for item in only_active] == [b["id"]]
        assert admin.get(
            "/admin/api/v1/billing/subscriptions", params={"tenant_id": 99999},
        ).status_code == 404
        assert admin.get(
            "/admin/api/v1/billing/subscriptions", params={"status": "bogus"},
        ).status_code == 422

        updated = admin.put(f"/admin/api/v1/billing/tenants/{a['id']}/subscription", json={
            "plan_code": "pro", "status": "active", "quota_overrides": {"platform_writes": 50},
        })
        assert updated.status_code == 200, updated.text
        upd = updated.json()["data"]
        assert upd["plan_code"] == "pro" and upd["status"] == "active"
        assert upd["quota_overrides"] == {"platform_writes": 50}
        assert upd["updated_by"] == "admin" and upd["period_start"] == sub["period_start"]
        assert admin.put(
            f"/admin/api/v1/billing/tenants/{c['id']}/subscription", json={"status": "active"},
        ).status_code == 404
        assert admin.put(
            f"/admin/api/v1/billing/tenants/{a['id']}/subscription", json={"status": "bogus"},
        ).status_code == 422
        assert admin.put(
            f"/admin/api/v1/billing/tenants/{a['id']}/subscription", json={},
        ).status_code == 422
        assert admin.put(
            f"/admin/api/v1/billing/tenants/{a['id']}/subscription",
            json={"period_end": "2025-12-31"},
        ).status_code == 422

    for username, password in (("owner-suba", "OwnerPass123"), ("owner-subb", "OwnerPass123"),
                               ("admin-suba", "UserPass123")):
        with TestClient(app) as client:
            _login_api(client, username, password)
            own = client.get(f"/admin/api/v1/billing/tenants/{a['id']}/subscription")
            if username == "owner-subb":
                assert own.status_code == 403
            else:
                assert own.status_code == 200 and own.json()["data"]["tenant_id"] == a["id"]
            other = b["id"]
            if username != "owner-subb":
                other = b["id"]
            assert client.get(
                f"/admin/api/v1/billing/tenants/{other}/subscription",
            ).status_code == (200 if username == "owner-subb" else 403)
            assert client.get("/admin/api/v1/billing/subscriptions").status_code == 403
            assert client.put(
                f"/admin/api/v1/billing/tenants/{a['id']}/subscription", json={"status": "active"},
            ).status_code == 403

    with app.state.session_factory() as db:
        rows = (
            db.query(RuntimeAuditLog)
            .filter(RuntimeAuditLog.object_type == "tenant_subscription")
            .order_by(RuntimeAuditLog.id).all()
        )
        assert [r.action for r in rows] == [
            "subscription.create", "subscription.create", "subscription.update",
        ]
        assert rows[0].tenant_id == a["id"] and rows[0].object_id == str(sub["id"])
        assert rows[1].tenant_id == b["id"]
        assert rows[2].tenant_id == a["id"]
        assert rows[2].before_json["status"] == "trial"
        assert rows[2].before_json["plan_code"] == "starter"
        assert rows[2].after_json["status"] == "active"
        assert rows[2].after_json["plan_code"] == "pro"
        assert rows[2].after_json["quota_overrides"] == {"platform_writes": 50}


def test_usage_metering_idempotency_aggregation_and_isolation(tmp_path):
    app = create_app(_settings(tmp_path))
    with TestClient(app) as admin:
        _login_api(admin)
        a = _create_tenant(admin, "usga")
        b = _create_tenant(admin, "usgb")
        _add_user(app, "admin-usga", "tenant_admin", a["id"])
        for tenant, plan, overrides in ((a, "starter", {"api_requests": 100}),
                                        (b, "trial", {})):
            resp = admin.post(f"/admin/api/v1/billing/tenants/{tenant['id']}/subscription", json={
                "plan_code": plan, "status": "active", "quota_overrides": overrides,
            })
            assert resp.status_code == 200, resp.text

    with TestClient(app) as owner_a:
        _login_api(owner_a, "owner-usga", "OwnerPass123")
        first = owner_a.post("/admin/api/v1/billing/usage-events", json={
            "metric": "api_requests", "quantity": 10, "cost_usd": 0.5,
            "idempotency_key": "evt-1", "occurred_at": "2026-03-15T10:00:00Z",
            "metadata": {"route": "/forms"},
        })
        assert first.status_code == 200, first.text
        evt = first.json()["data"]
        assert evt["tenant_id"] == a["id"] and evt["duplicate"] is False
        assert evt["period_month"] == "2026-03" and evt["metadata"] == {"route": "/forms"}
        assert evt["quantity"] == 10 and evt["cost_usd"] == 0.5
        replay = owner_a.post("/admin/api/v1/billing/usage-events", json={
            "metric": "api_requests", "quantity": 99, "cost_usd": 9.9,
            "idempotency_key": "evt-1", "occurred_at": "2026-03-20T10:00:00Z",
        })
        assert replay.status_code == 200, replay.text
        replay_data = replay.json()["data"]
        assert replay_data["duplicate"] is True and replay_data["id"] == evt["id"]
        assert replay_data["quantity"] == 10 and replay_data["cost_usd"] == 0.5
        second = owner_a.post("/admin/api/v1/billing/usage-events", json={
            "metric": "api_requests", "quantity": 5, "cost_usd": 0.25,
            "idempotency_key": "evt-2", "occurred_at": "2026-03-05",
        })
        assert second.status_code == 200 and second.json()["data"]["duplicate"] is False
        assert second.json()["data"]["period_month"] == "2026-03"
        for body in (
            {"metric": "unknown_metric", "quantity": 1, "idempotency_key": "bad-1"},
            {"metric": "api_requests", "quantity": 0, "idempotency_key": "bad-2"},
            {"metric": "api_requests", "quantity": -2, "idempotency_key": "bad-3"},
            {"metric": "api_requests", "quantity": 1, "idempotency_key": "bad-4",
             "occurred_at": "not-a-date"},
            {"metric": "api_requests", "quantity": 1},
            {"metric": "api_requests", "quantity": 1, "idempotency_key": "bad-5", "cost_usd": -1},
            {"metric": "api_requests", "quantity": True, "idempotency_key": "bad-6"},
        ):
            resp = owner_a.post("/admin/api/v1/billing/usage-events", json=body)
            assert resp.status_code == 422, (body, resp.text)
        assert owner_a.post("/admin/api/v1/billing/usage-events", json={
            "tenant_id": b["id"], "metric": "api_requests", "quantity": 1,
            "idempotency_key": "cross-1",
        }).status_code == 403
        assert owner_a.get(
            "/admin/api/v1/billing/usage", params={"tenant_id": b["id"]},
        ).status_code == 403
        assert owner_a.get(
            "/admin/api/v1/billing/export", params={"tenant_id": b["id"]},
        ).status_code == 403

        usage = owner_a.get("/admin/api/v1/billing/usage", params={"month": "2026-03"})
        assert usage.status_code == 200, usage.text
        data = usage.json()["data"]
        assert data["scope"] == "tenant" and data["tenant_id"] == a["id"]
        assert data["month"] == "2026-03" and data["subscription"]["plan_code"] == "starter"
        assert data["metrics"]["api_requests"] == {
            "metric": "api_requests", "unit": "requests", "used": 15, "quota": 100,
            "remaining": 85, "overage": 0, "over_quota": False, "cost_usd": 0.75, "events": 2,
        }
        assert data["metrics"]["llm_tokens"]["quota"] == 2_000_000
        assert data["usage_cost_usd"] == 0.75 and data["monthly_price_usd"] == 99.0
        assert data["estimated_cost_usd"] == 99.75 and data["generated_at"]

    with TestClient(app) as admin_a:
        _login_api(admin_a, "admin-usga", "UserPass123")
        own = admin_a.post("/admin/api/v1/billing/usage-events", json={
            "metric": "llm_tokens", "quantity": 2, "idempotency_key": "admin-evt",
            "occurred_at": "2026-02-01",
        })
        assert own.status_code == 200, own.text
        assert own.json()["data"]["tenant_id"] == a["id"]
        assert admin_a.post("/admin/api/v1/billing/usage-events", json={
            "tenant_id": b["id"], "metric": "llm_tokens", "quantity": 1,
            "idempotency_key": "admin-cross",
        }).status_code == 403

    with TestClient(app) as admin:
        _login_api(admin)
        for payload in (
            {"tenant_id": a["id"], "metric": "llm_tokens", "quantity": 7, "cost_usd": 0.1,
             "idempotency_key": "evt-a-apr", "occurred_at": "2026-04-01T00:00:00Z"},
            {"tenant_id": b["id"], "metric": "api_requests", "quantity": 3, "cost_usd": 0.2,
             "idempotency_key": "evt-b-mar", "occurred_at": "2026-03-02T08:00:00Z"},
        ):
            resp = admin.post("/admin/api/v1/billing/usage-events", json=payload)
            assert resp.status_code == 200, resp.text
        assert admin.post("/admin/api/v1/billing/usage-events", json={
            "metric": "api_requests", "quantity": 1, "idempotency_key": "no-tenant",
        }).status_code == 422
        assert admin.post("/admin/api/v1/billing/usage-events", json={
            "tenant_id": 99999, "metric": "api_requests", "quantity": 1,
            "idempotency_key": "missing",
        }).status_code == 404
        assert admin.get("/admin/api/v1/billing/usage", params={"month": "2026-13"}).status_code == 422
        assert admin.get(
            "/admin/api/v1/billing/usage", params={"month": "2026-03", "tenant_id": 99999},
        ).status_code == 404
        march = admin.get("/admin/api/v1/billing/usage", params={"month": "2026-03"})
        assert march.status_code == 200, march.text
        g = march.json()["data"]
        assert g["scope"] == "global" and g["tenant_id"] is None and g["month"] == "2026-03"
        assert g["tenant_count"] == len(g["tenants"]) and g["tenant_count"] >= 2
        by_tenant = {t["tenant_id"]: t for t in g["tenants"]}
        assert by_tenant[a["id"]]["metrics"]["api_requests"]["used"] == 15
        assert by_tenant[b["id"]]["metrics"]["api_requests"]["used"] == 3
        assert by_tenant[b["id"]]["metrics"]["api_requests"]["quota"] == 10_000
        assert by_tenant[b["id"]]["metrics"]["api_requests"]["events"] == 1
        april = admin.get(
            "/admin/api/v1/billing/usage", params={"month": "2026-04", "tenant_id": a["id"]},
        ).json()["data"]
        assert april["metrics"]["api_requests"]["used"] == 0
        assert april["metrics"]["llm_tokens"]["used"] == 7
        assert april["usage_cost_usd"] == 0.1

    with app.state.session_factory() as db:
        rows = db.query(UsageEvent).order_by(UsageEvent.id).all()
        assert len(rows) == 5
        assert len({(r.tenant_id, r.idempotency_key) for r in rows}) == 5
        first_row = db.query(UsageEvent).filter_by(tenant_id=a["id"], idempotency_key="evt-1").one()
        assert first_row.quantity == 10 and first_row.event_metadata == {"route": "/forms"}


def test_quota_exceeded_blocks_import_and_respects_status_and_overrides(tmp_path):
    app = create_app(_settings(tmp_path))
    with TestClient(app) as admin:
        _login_api(admin)
        a = _create_tenant(admin, "quoa")
        b = _create_tenant(admin, "quob")
        c = _create_tenant(admin, "quoc")
        plan = admin.post("/admin/api/v1/billing/plans", json={
            "code": "tiny", "name": "微型方案", "monthly_price_usd": 10,
            "limits": {"platform_writes": 2, "api_requests": 1},
        })
        assert plan.status_code == 200, plan.text
        for tenant in (a, b):
            resp = admin.post(f"/admin/api/v1/billing/tenants/{tenant['id']}/subscription", json={
                "plan_code": "tiny", "status": "active",
            })
            assert resp.status_code == 200, resp.text

        blocked = admin.post(f"/admin/api/v1/tenants/{b['id']}/import", json={
            "entity": "base_partner_master", "idempotency_key": "imp-b-1",
            "rows": [{"partner_code": "P1"}, {"partner_code": "P2"}, {"partner_code": "P3"}],
        })
        assert blocked.status_code == 429, blocked.text
        body = blocked.json()
        assert body["code"] == ErrorCode.QUOTA_EXCEEDED
        assert body["data"]["metric"] == "platform_writes"
        assert body["data"]["used"] == 0 and body["data"]["requested"] == 3
        assert body["data"]["quota"] == 2 and body["data"]["overage"] == 1
        assert body["data"]["reason"] == "quota_exceeded"

        consumed = admin.post("/admin/api/v1/billing/usage-events", json={
            "tenant_id": a["id"], "metric": "platform_writes", "quantity": 2,
            "idempotency_key": "seed-a",
        })
        assert consumed.status_code == 200, consumed.text
        blocked_a = admin.post(f"/admin/api/v1/tenants/{a['id']}/import", json={
            "entity": "base_partner_master", "idempotency_key": "imp-a-1",
            "rows": [{"partner_code": "P1"}],
        })
        assert blocked_a.status_code == 429, blocked_a.text
        assert blocked_a.json()["code"] == ErrorCode.QUOTA_EXCEEDED
        details = blocked_a.json()["data"]
        assert details["used"] == 2 and details["requested"] == 1 and details["quota"] == 2
        assert details["overage"] == 1 and details["reason"] == "quota_exceeded"

        with app.state.session_factory() as db:
            assert db.query(JobRunState).filter(
                JobRunState.idempotency_key.in_(["imp-b-1", "imp-a-1"]),
            ).count() == 0

        suspended = admin.put(f"/admin/api/v1/billing/tenants/{a['id']}/subscription", json={
            "status": "suspended",
        })
        assert suspended.status_code == 200, suspended.text
        blocked_suspended = admin.post(f"/admin/api/v1/tenants/{a['id']}/import", json={
            "entity": "base_partner_master", "idempotency_key": "imp-a-2",
            "rows": [{"partner_code": "P1"}],
        })
        assert blocked_suspended.status_code == 429
        assert blocked_suspended.json()["code"] == ErrorCode.QUOTA_EXCEEDED
        assert blocked_suspended.json()["data"]["reason"] == "subscription_inactive"
        assert blocked_suspended.json()["data"]["status"] == "suspended"

        assert admin.put(f"/admin/api/v1/billing/tenants/{a['id']}/subscription", json={
            "status": "active", "quota_overrides": {"platform_writes": 5},
        }).status_code == 200
        with app.state.session_factory() as db:
            allowed = ensure_tenant_quota(db, a["id"], "platform_writes", quantity=3)
            assert allowed["allowed"] is True and allowed["quota"] == 5
            assert allowed["used"] == 2 and allowed["remaining"] == 0
            result_b = ensure_tenant_quota(db, b["id"], "platform_writes", quantity=2)
            assert result_b["allowed"] is True and result_b["quota"] == 2
            assert result_b["remaining"] == 0
            no_sub = ensure_tenant_quota(db, c["id"], "platform_writes", quantity=100)
            # No subscription row: the trial plan limits apply (never unlimited).
            assert no_sub["allowed"] is True and no_sub["quota"] == 1000
            assert no_sub["remaining"] == 900
            with pytest.raises(AppError) as trial_exceeded:
                ensure_tenant_quota(db, c["id"], "platform_writes", quantity=1001)
            assert trial_exceeded.value.code == ErrorCode.QUOTA_EXCEEDED
            assert trial_exceeded.value.details["quota"] == 1000
            assert trial_exceeded.value.details["reason"] == "quota_exceeded"
            with pytest.raises(AppError) as not_found:
                ensure_tenant_quota(db, 99999, "platform_writes", 1)
            assert not_found.value.code == ErrorCode.NOT_FOUND
            with pytest.raises(AppError) as invalid:
                ensure_tenant_quota(db, a["id"], "bogus", 1)
            assert invalid.value.code == ErrorCode.VALIDATION_ERROR
            with pytest.raises(AppError) as exceeded:
                ensure_tenant_quota(db, b["id"], "api_requests", 2)
            assert exceeded.value.code == ErrorCode.QUOTA_EXCEEDED
            assert exceeded.value.status_code == 429
            assert exceeded.value.details["quota"] == 1
            assert exceeded.value.details["overage"] == 1

        assert admin.put(f"/admin/api/v1/billing/tenants/{b['id']}/subscription", json={
            "quota_overrides": {"platform_writes": None},
        }).status_code == 200
        with app.state.session_factory() as db:
            unlimited = ensure_tenant_quota(db, b["id"], "platform_writes", quantity=50)
            assert unlimited["allowed"] is True and unlimited["quota"] is None
            assert unlimited["remaining"] is None

        over = admin.post("/admin/api/v1/billing/usage-events", json={
            "tenant_id": a["id"], "metric": "api_requests", "quantity": 3,
            "idempotency_key": "over-a", "occurred_at": "2026-05-02T00:00:00Z",
        })
        assert over.status_code == 200, over.text
        summary = admin.get(
            "/admin/api/v1/billing/usage", params={"month": "2026-05", "tenant_id": a["id"]},
        ).json()["data"]["metrics"]["api_requests"]
        assert summary["used"] == 3 and summary["quota"] == 1
        assert summary["overage"] == 2 and summary["over_quota"] is True


def test_export_json_csv_digest_isolation_and_audit(tmp_path):
    app = create_app(_settings(tmp_path))
    with TestClient(app) as admin:
        _login_api(admin)
        a = _create_tenant(admin, "expa")
        b = _create_tenant(admin, "expb")
        _add_user(app, "admin-expa", "tenant_admin", a["id"])
        for tenant, plan, overrides in ((a, "pro", {"llm_tokens": 50}), (b, "trial", {})):
            resp = admin.post(f"/admin/api/v1/billing/tenants/{tenant['id']}/subscription", json={
                "plan_code": plan, "status": "active", "quota_overrides": overrides,
            })
            assert resp.status_code == 200, resp.text
        for payload in (
            {"tenant_id": a["id"], "metric": "api_requests", "quantity": 120, "cost_usd": 1.2,
             "idempotency_key": "exp-a1", "occurred_at": "2026-03-10T00:00:00Z"},
            {"tenant_id": a["id"], "metric": "llm_tokens", "quantity": 60, "cost_usd": 0.6,
             "idempotency_key": "exp-a2", "occurred_at": "2026-03-11T00:00:00Z"},
            {"tenant_id": a["id"], "metric": "api_requests", "quantity": 1, "cost_usd": 0.01,
             "idempotency_key": "exp-a3", "occurred_at": "2026-04-02T00:00:00Z"},
            {"tenant_id": b["id"], "metric": "api_requests", "quantity": 5, "cost_usd": 0.05,
             "idempotency_key": "exp-b1", "occurred_at": "2026-03-12T00:00:00Z"},
        ):
            resp = admin.post("/admin/api/v1/billing/usage-events", json=payload)
            assert resp.status_code == 200, resp.text

        json_resp = admin.get("/admin/api/v1/billing/export", params={
            "format": "json", "month": "2026-03", "tenant_id": a["id"],
        })
        assert json_resp.status_code == 200, json_resp.text
        payload = json_resp.json()["data"]
        assert payload["month"] == "2026-03" and payload["scope"] == "tenant"
        assert payload["tenant_id"] == a["id"] and payload["tenant_count"] == 1
        assert len(payload["digest"]) == 64 and payload["generated_at"]
        ta = payload["tenants"][0]
        assert ta["tenant_id"] == a["id"] and ta["tenant_code"] == "expa"
        assert ta["subscription"]["plan_code"] == "pro"
        assert ta["subscription"]["status"] == "active"
        api_m = ta["metrics"]["api_requests"]
        assert api_m["used"] == 120 and api_m["quota"] == 1_000_000
        assert api_m["remaining"] == 999_880 and api_m["overage"] == 0
        assert api_m["over_quota"] is False and api_m["cost_usd"] == 1.2 and api_m["events"] == 1
        llm_m = ta["metrics"]["llm_tokens"]
        assert llm_m["used"] == 60 and llm_m["quota"] == 50 and llm_m["remaining"] == 0
        assert llm_m["overage"] == 10 and llm_m["over_quota"] is True
        assert ta["usage_cost_usd"] == 1.8 and ta["monthly_price_usd"] == 499.0
        assert ta["estimated_cost_usd"] == 500.8

        csv_resp = admin.get("/admin/api/v1/billing/export", params={
            "format": "csv", "month": "2026-03", "tenant_id": a["id"],
        })
        assert csv_resp.status_code == 200, csv_resp.text
        assert csv_resp.headers["content-type"].startswith("text/csv")
        assert csv_resp.headers["x-export-sha256"] == payload["digest"]
        assert f"billing_usage_2026-03_{a['id']}.csv" in csv_resp.headers["content-disposition"]
        reader = list(csv.reader(io.StringIO(csv_resp.content.decode("utf-8-sig"))))
        header, rows = reader[0], reader[1:]
        assert header == EXPORT_COLUMNS and len(rows) == 5
        by_metric = {row[6]: dict(zip(header, row)) for row in rows}
        api_row = by_metric["api_requests"]
        assert api_row["tenant_id"] == str(a["id"]) and api_row["tenant_code"] == "expa"
        assert api_row["plan_code"] == "pro" and api_row["subscription_status"] == "active"
        assert api_row["unit"] == "requests" and api_row["used"] == "120"
        assert api_row["quota"] == "1000000" and api_row["remaining"] == "999880"
        assert api_row["overage"] == "0" and api_row["cost_usd"] == "1.200000"
        assert api_row["usage_cost_usd"] == "1.800000"
        assert api_row["monthly_price_usd"] == "499.000000"
        assert api_row["estimated_cost_usd"] == "500.800000"
        assert api_row["generated_at"] and api_row["digest"] == payload["digest"]
        assert by_metric["llm_tokens"]["quota"] == "50"
        assert by_metric["llm_tokens"]["overage"] == "10"

        g_json = admin.get(
            "/admin/api/v1/billing/export", params={"format": "json", "month": "2026-03"},
        ).json()["data"]
        assert g_json["scope"] == "global" and g_json["tenant_id"] is None
        assert g_json["tenant_count"] == len(g_json["tenants"]) and g_json["tenant_count"] >= 2
        assert {"expa", "expb"} <= {t["tenant_code"] for t in g_json["tenants"]}
        assert g_json["digest"] != payload["digest"]
        g_csv = admin.get(
            "/admin/api/v1/billing/export", params={"format": "csv", "month": "2026-03"},
        )
        assert g_csv.status_code == 200
        assert "billing_usage_2026-03_all.csv" in g_csv.headers["content-disposition"]
        assert g_csv.headers["x-export-sha256"] == g_json["digest"]
        g_rows = list(csv.reader(io.StringIO(g_csv.content.decode("utf-8-sig"))))[1:]
        assert {"expa", "expb"} <= {row[1] for row in g_rows}
        assert admin.get("/admin/api/v1/billing/export", params={"format": "xml"}).status_code == 422
        assert admin.get(
            "/admin/api/v1/billing/export", params={"format": "json", "month": "202603"},
        ).status_code == 422

    with TestClient(app) as owner_a:
        _login_api(owner_a, "owner-expa", "OwnerPass123")
        own = owner_a.get(
            "/admin/api/v1/billing/export", params={"format": "json", "month": "2026-03"},
        )
        assert own.status_code == 200, own.text
        own_data = own.json()["data"]
        assert own_data["scope"] == "tenant" and own_data["tenant_id"] == a["id"]
        assert [t["tenant_code"] for t in own_data["tenants"]] == ["expa"]
        assert own_data["digest"] == payload["digest"]
        own_csv = owner_a.get(
            "/admin/api/v1/billing/export", params={"format": "csv", "month": "2026-03"},
        )
        assert own_csv.status_code == 200
        assert own_csv.headers["x-export-sha256"] == payload["digest"]
        assert owner_a.get("/admin/api/v1/billing/export", params={
            "format": "json", "month": "2026-03", "tenant_id": b["id"],
        }).status_code == 403
        assert owner_a.get("/admin/api/v1/billing/usage", params={
            "month": "2026-03", "tenant_id": b["id"],
        }).status_code == 403

    with TestClient(app) as tenant_admin:
        _login_api(tenant_admin, "admin-expa", "UserPass123")
        resp = tenant_admin.get(
            "/admin/api/v1/billing/export", params={"format": "json", "month": "2026-03"},
        )
        assert resp.status_code == 200 and resp.json()["data"]["tenant_id"] == a["id"]

    with app.state.session_factory() as db:
        rows = (
            db.query(RuntimeAuditLog).filter(RuntimeAuditLog.action == "billing.export")
            .order_by(RuntimeAuditLog.id).all()
        )
        assert len(rows) == 7
        assert all(r.object_type == "billing_export" for r in rows)
        first = rows[0]
        assert first.actor_id == "admin" and first.tenant_id == a["id"]
        assert first.object_id == f"tenant:{a['id']}:2026-03"
        assert first.after_json["format"] == "json"
        assert first.after_json["scope"] == "tenant"
        assert first.after_json["digest"] == payload["digest"]
        assert first.after_json["tenant_count"] == 1
        assert first.after_json["metric_rows"] == 5
        third = rows[2]
        assert third.tenant_id is None and third.object_id == "global:all:2026-03"
        assert third.after_json["scope"] == "global"
        assert third.after_json["digest"] == g_json["digest"]
        assert third.after_json["tenant_count"] == g_json["tenant_count"]
        assert rows[4].actor_id == "owner-expa" and rows[4].tenant_id == a["id"]
        assert rows[6].actor_id == "admin-expa" and rows[6].tenant_id == a["id"]


def test_console_billing_page_exports_and_subscription_form(tmp_path):
    app = create_app(_settings(tmp_path))
    with TestClient(app) as anon:
        resp = anon.get("/console/billing", follow_redirects=False)
        assert resp.status_code == 303
        assert resp.headers["location"].startswith("/console/login")
    with TestClient(app) as admin:
        _login_api(admin)
        a = _create_tenant(admin, "cona")
        b = _create_tenant(admin, "conb")
        _add_user(app, "admin-cona", "tenant_admin", a["id"])

        page = admin.get("/console/billing")
        assert page.status_code == 200, page.text
        assert "计费中心" in page.text and "trial" in page.text and "enterprise" in page.text
        assert "cona" in page.text and "conb" in page.text
        assert "/console/billing" in admin.get("/console/").text
        assert "/admin/api/v1/billing/export?format=csv" in page.text

        tenant_page = admin.get(
            "/console/billing", params={"month": "2026-06", "tenant_id": a["id"]},
        )
        assert tenant_page.status_code == 200
        assert "cona" in tenant_page.text and "创建订阅" in tenant_page.text

        created = admin.post(
            f"/console/billing/tenants/{a['id']}/subscription?month=2026-06",
            data={"plan_code": "pro", "status": "active", "period_start": "2026-06-01",
                  "period_end": "", "quota_overrides": '{"platform_writes": 42}'},
            follow_redirects=False,
        )
        assert created.status_code == 303, created.text
        assert created.headers["location"].startswith(
            f"/console/billing?tenant_id={a['id']}&month=2026-06&message=",
        )
        page2 = admin.get(created.headers["location"])
        assert "订阅已创建" in page2.text and "42" in page2.text

        updated = admin.post(
            f"/console/billing/tenants/{a['id']}/subscription?month=2026-06",
            data={"plan_code": "pro", "status": "suspended",
                  "quota_overrides": '{"platform_writes": 7}'},
            follow_redirects=False,
        )
        assert updated.status_code == 303 and "message=" in updated.headers["location"]
        page3 = admin.get(updated.headers["location"])
        assert "订阅已更新" in page3.text and "suspended" in page3.text
        bad_json = admin.post(
            f"/console/billing/tenants/{a['id']}/subscription?month=2026-06",
            data={"plan_code": "pro", "status": "active", "quota_overrides": "{bad"},
            follow_redirects=False,
        )
        assert bad_json.status_code == 303 and "error=" in bad_json.headers["location"]
        missing = admin.post(
            "/console/billing/tenants/99999/subscription",
            data={"plan_code": "pro", "status": "active"},
            follow_redirects=False,
        )
        assert missing.status_code == 303 and "error=" in missing.headers["location"]
        with app.state.session_factory() as db:
            sub = db.query(TenantSubscription).filter_by(tenant_id=a["id"]).one()
            assert sub.plan_code == "pro" and sub.status == "suspended"
            assert sub.quota_overrides == {"platform_writes": 7}
            audit_rows = (
                db.query(RuntimeAuditLog).filter_by(object_type="tenant_subscription")
                .order_by(RuntimeAuditLog.id).all()
            )
            assert [r.action for r in audit_rows] == ["subscription.create", "subscription.update"]

    with TestClient(app) as owner_a:
        _login_api(owner_a, "owner-cona", "OwnerPass123")
        own = owner_a.get("/console/billing")
        assert own.status_code == 200
        assert "cona" in own.text and "conb" not in own.text
        assert "suspended" in own.text
        assert "全部租户" not in own.text and "订阅配置" not in own.text
        cross = owner_a.get(
            "/console/billing", params={"tenant_id": b["id"]}, follow_redirects=False,
        )
        assert cross.status_code == 303 and "error=" in cross.headers["location"]
        denied_post = owner_a.post(
            f"/console/billing/tenants/{a['id']}/subscription",
            data={"plan_code": "trial", "status": "active"}, follow_redirects=False,
        )
        assert denied_post.status_code == 303 and "error=" in denied_post.headers["location"]

    with TestClient(app) as tenant_admin:
        _login_api(tenant_admin, "admin-cona", "UserPass123")
        view = tenant_admin.get("/console/billing", params={"month": "2026-06"})
        assert view.status_code == 200
        assert "cona" in view.text and "conb" not in view.text
        assert "订阅配置" not in view.text
