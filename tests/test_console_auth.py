"""Console authentication, session cookie, lockout and security helper tests."""
from __future__ import annotations

from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.db import utcnow
from app.main import create_app
from app.models import ConsoleSession, ConsoleUser, RuntimeAuditLog, Tenant
from app.security import (
    MAX_FAILED_LOGIN_ATTEMPTS, hash_password, verify_password,
)


@pytest.fixture
def settings(tmp_path):
    return Settings(
        database_url=f"sqlite:///{tmp_path}/auth.db",
        adapter_mode="memory",
        secret_key="test-secret",
        bootstrap_admin_username="admin",
        bootstrap_admin_password="AdminPass123",
        app_env="test",
    )


@pytest.fixture
def app(settings):
    return create_app(settings)


@pytest.fixture
def client(app):
    with TestClient(app) as c:
        yield c


def _login(client: TestClient, username: str = "admin", password: str = "AdminPass123"):
    return client.post("/admin/api/v1/auth/login", json={"username": username, "password": password})


def test_password_hash_format_and_verify():
    stored = hash_password("S3cret-pass!", iterations=1000)
    parts = stored.split("$")
    assert len(parts) == 4
    assert parts[0] == "pbkdf2_sha256"
    assert parts[1] == "1000"
    assert len(parts[2]) == 32  # 16-byte salt hex
    assert len(parts[3]) == 64  # sha256 digest hex
    assert verify_password("S3cret-pass!", stored)
    assert not verify_password("wrong", stored)
    assert not verify_password("S3cret-pass!", "garbage")
    # same password yields different salted hashes
    assert hash_password("S3cret-pass!", iterations=1000) != stored


def test_login_me_logout_flow(client, app):
    resp = _login(client)
    assert resp.status_code == 200
    body = resp.json()
    assert body["code"] == 0
    assert body["data"]["username"] == "admin"
    assert body["data"]["role"] == "platform_admin"
    assert body["data"]["must_change_password"] is True
    assert body["request_id"]
    assert resp.headers.get("X-Request-ID") == body["request_id"]
    set_cookie = resp.headers.get("set-cookie", "")
    assert "aiis_session=" in set_cookie
    assert "HttpOnly" in set_cookie
    assert "samesite=lax" in set_cookie.lower()

    me = client.get("/admin/api/v1/auth/me")
    assert me.status_code == 200
    assert me.json()["data"]["username"] == "admin"

    logout = client.post("/admin/api/v1/auth/logout")
    assert logout.status_code == 200
    assert logout.json()["data"]["logged_out"] is True

    me_after = client.get("/admin/api/v1/auth/me")
    assert me_after.status_code == 401
    assert me_after.json()["code"] == "UNAUTHORIZED"


def test_login_creates_hashed_session_only(client, app):
    resp = _login(client)
    assert resp.status_code == 200
    raw_token = resp.cookies.get("aiis_session")
    assert raw_token
    with app.state.session_factory() as db:
        sessions = db.query(ConsoleSession).all()
        assert len(sessions) == 1
        assert sessions[0].token_hash != raw_token
        assert len(sessions[0].token_hash) == 64


def test_request_id_propagation(client):
    resp = client.get("/admin/api/v1/auth/me", headers={"X-Request-ID": "req-abc-123"})
    assert resp.status_code == 401
    assert resp.headers["X-Request-ID"] == "req-abc-123"
    body = resp.json()
    assert body["code"] == "UNAUTHORIZED"
    assert body["request_id"] == "req-abc-123"
    assert body["data"] is None


def test_login_wrong_password_and_lockout(client, app):
    resp = _login(client, password="wrong-password")
    assert resp.status_code == 401
    assert resp.json()["code"] == "UNAUTHORIZED"

    for _ in range(MAX_FAILED_LOGIN_ATTEMPTS - 1):
        r = _login(client, password="wrong-password")
        assert r.status_code == 401

    # 6th attempt is rejected because the account is now locked, even with the right password
    locked = _login(client)
    assert locked.status_code == 423
    assert locked.json()["code"] == "UNAUTHORIZED"
    assert int(locked.headers["Retry-After"]) > 0

    with app.state.session_factory() as db:
        user = db.query(ConsoleUser).filter(ConsoleUser.username == "admin").one()
        assert user.locked_until is not None
        # unlock by moving locked_until into the past
        user.locked_until = utcnow() - timedelta(seconds=1)
        db.commit()

    ok = _login(client)
    assert ok.status_code == 200
    with app.state.session_factory() as db:
        user = db.query(ConsoleUser).filter(ConsoleUser.username == "admin").one()
        assert user.locked_until is None
        assert user.failed_attempts == 0
        failed_audits = db.query(RuntimeAuditLog).filter(
            RuntimeAuditLog.action == "auth.login", RuntimeAuditLog.result == "failed"
        ).count()
        assert failed_audits == MAX_FAILED_LOGIN_ATTEMPTS


def test_login_unknown_user(client):
    resp = _login(client, username="nobody")
    assert resp.status_code == 401
    assert resp.json()["code"] == "UNAUTHORIZED"


def test_expired_session_rejected(client, app):
    resp = _login(client)
    assert resp.status_code == 200
    with app.state.session_factory() as db:
        session = db.query(ConsoleSession).one()
        session.expires_at = utcnow() - timedelta(seconds=5)
        db.commit()
    me = client.get("/admin/api/v1/auth/me")
    assert me.status_code == 401
    with app.state.session_factory() as db:
        assert db.query(ConsoleSession).count() == 0


def test_disabled_user_session_rejected(client, app):
    resp = _login(client)
    assert resp.status_code == 200
    with app.state.session_factory() as db:
        user = db.query(ConsoleUser).filter(ConsoleUser.username == "admin").one()
        user.status = "disabled"
        db.commit()
    assert client.get("/admin/api/v1/auth/me").status_code == 401
    assert _login(client).status_code == 401


def test_tenant_user_login_and_session(client, app):
    with app.state.session_factory() as db:
        from app.models import Tenant

        tenant = Tenant(
            tenant_code="acme", name="Acme", platform="dingtalk",
            platform_tenant_key="corp-acme", status="provisioning",
        )
        db.add(tenant)
        db.flush()
        db.add(ConsoleUser(
            tenant_id=tenant.id, username="owner1", name="Owner One",
            role="tenant_owner", password_hash=hash_password("OwnerPass123"),
            status="active", must_change_password=False,
        ))
        db.commit()
        tenant_id = tenant.id

    resp = _login(client, username="owner1", password="OwnerPass123")
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["role"] == "tenant_owner"
    assert data["tenant_id"] == tenant_id

    tenants = client.get("/admin/api/v1/tenants")
    assert tenants.status_code == 200
    assert [t["id"] for t in tenants.json()["data"]] == [tenant_id]

    # tenant user cannot create tenants or manage packs
    forbidden_create = client.post("/admin/api/v1/tenants", json={
        "tenant_code": "x2", "name": "X", "platform": "dingtalk", "platform_tenant_key": "k2",
    })
    assert forbidden_create.status_code == 403
    assert forbidden_create.json()["code"] == "FORBIDDEN"
    forbidden_validate = client.post("/admin/api/v1/packs/validate", json={"pack_dir": "/tmp/none"})
    assert forbidden_validate.status_code == 403


def test_ambiguous_username_requires_tenant_code_and_records_failures(app, client):
    with app.state.session_factory() as db:
        t1 = Tenant(tenant_code="ta", name="A", platform="dingtalk", platform_tenant_key="corp-a")
        t2 = Tenant(tenant_code="tb", name="B", platform="dingtalk", platform_tenant_key="corp-b")
        db.add_all([t1, t2])
        db.commit()
        db.add_all([
            ConsoleUser(tenant_id=t1.id, username="shared", name="A", role="tenant_owner",
                        password_hash=hash_password("SharedPass1"), status="active"),
            ConsoleUser(tenant_id=t2.id, username="shared", name="B", role="tenant_owner",
                        password_hash=hash_password("SharedPass2"), status="active"),
        ])
        db.commit()
    ambiguous = _login(client, "shared", "SharedPass1")
    assert ambiguous.status_code == 400
    assert "tenant code" in ambiguous.json()["message"]
    zh = client.post("/admin/api/v1/auth/login", headers={"Accept-Language": "zh-CN,zh;q=0.9"},
                     json={"username": "shared", "password": "SharedPass1"})
    assert zh.status_code == 400 and "租户编码" in zh.json()["message"]
    ok = client.post("/admin/api/v1/auth/login", json={
        "username": "shared", "password": "SharedPass1", "tenant_code": "ta"})
    assert ok.status_code == 200, ok.text
    wrong = client.post("/admin/api/v1/auth/login", json={
        "username": "shared", "password": "nope", "tenant_code": "ta"})
    assert wrong.status_code == 401
    with app.state.session_factory() as db:
        user = db.query(ConsoleUser).filter_by(username="shared", tenant_id=1).one()
        assert user.failed_attempts == 1
