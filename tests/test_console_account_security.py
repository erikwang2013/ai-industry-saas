"""Console account security: self password change, sessions and platform admin user management."""
from __future__ import annotations

import json
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.db import utcnow
from app.main import create_app
from app.models import ConsoleSession, ConsoleUser, RuntimeAuditLog
from app.security import hash_password, hash_token, verify_password


@pytest.fixture
def settings(tmp_path):
    return Settings(
        database_url=f"sqlite:///{tmp_path}/account_security.db",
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


def _login(client: TestClient, username: str = "admin", password: str = "AdminPass123",
           expect: int = 200):
    resp = client.post(
        "/admin/api/v1/auth/login", json={"username": username, "password": password},
    )
    assert resp.status_code == expect, resp.text
    return resp


def _tenant(client: TestClient, code: str) -> dict:
    resp = client.post("/admin/api/v1/tenants", json={
        "tenant_code": code, "name": f"租户 {code}", "platform": "dingtalk",
        "platform_tenant_key": f"corp-{code}",
    })
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]


def _create_user(client: TestClient, **payload) -> dict:
    resp = client.post("/admin/api/v1/console-users", json=payload)
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]


def _all_keys(value):
    if isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from _all_keys(item)
    elif isinstance(value, list):
        for item in value:
            yield from _all_keys(item)


def _assert_no_password_leak(text: str, *raw_secrets: str) -> None:
    assert "password_hash" not in text
    for secret in raw_secrets:
        assert secret not in text


def _audit_dump(app) -> str:
    with app.state.session_factory() as db:
        rows = db.query(RuntimeAuditLog).all()
        return json.dumps([
            {
                "action": r.action, "actor": r.actor_id, "object_id": r.object_id,
                "before": r.before_json, "after": r.after_json, "reason": r.reason,
            }
            for r in rows
        ], ensure_ascii=False, default=str)


# ---------------------------------------------------------------- password change


def test_change_password_success_keeps_current_revokes_others_and_audits(app, client):
    first = _login(client)
    assert first.json()["data"]["must_change_password"] is True
    uid = first.json()["data"]["id"]
    with TestClient(app) as other:
        _login(other)
        assert other.get("/admin/api/v1/auth/me").status_code == 200
        with app.state.session_factory() as db:
            assert db.query(ConsoleSession).count() == 2
            user = db.get(ConsoleUser, uid)
            user.failed_attempts = 3
            user.locked_until = utcnow() + timedelta(minutes=5)
            old_hash = user.password_hash
            db.commit()

        changed = client.post("/admin/api/v1/auth/change-password", json={
            "current_password": "AdminPass123", "new_password": "NewPass456!",
        })
        assert changed.status_code == 200, changed.text
        data = changed.json()["data"]
        assert data["id"] == uid and data["username"] == "admin"
        assert data["must_change_password"] is False
        _assert_no_password_leak(changed.text, "AdminPass123", "NewPass456!", old_hash)

        with app.state.session_factory() as db:
            user = db.get(ConsoleUser, uid)
            assert verify_password("NewPass456!", user.password_hash)
            assert not verify_password("AdminPass123", user.password_hash)
            assert user.must_change_password is False
            assert user.failed_attempts == 0 and user.locked_until is None
            sessions = db.query(ConsoleSession).filter_by(user_id=uid).all()
            assert len(sessions) == 1
            assert sessions[0].token_hash == hash_token(client.cookies.get("aiis_session"))
            rows = db.query(RuntimeAuditLog).filter_by(action="auth.change_password").all()
            assert len(rows) == 1
            row = rows[0]
            assert row.result == "ok" and row.actor_id == "admin"
            assert row.object_id == str(uid)
            assert row.after_json["password_changed"] is True
            assert row.after_json["revoked_sessions"] == 1

        # current session survives; other sessions are revoked
        assert client.get("/admin/api/v1/auth/me").status_code == 200
        assert other.get("/admin/api/v1/auth/me").status_code == 401

        # old password rejected, new password accepted and flag cleared
        _login(client, password="AdminPass123", expect=401)
        with TestClient(app) as fresh:
            relog = _login(fresh, password="NewPass456!")
            assert relog.json()["data"]["must_change_password"] is False
            assert fresh.get("/admin/api/v1/auth/me").status_code == 200

    dumped = _audit_dump(app)
    for raw in ("AdminPass123", "NewPass456!", old_hash):
        assert raw not in dumped


def test_change_password_rejects_wrong_current_and_weak_new(app, client):
    _login(client)
    uid = client.get("/admin/api/v1/auth/me").json()["data"]["id"]

    wrong = client.post("/admin/api/v1/auth/change-password", json={
        "current_password": "WrongPass123", "new_password": "AnotherPass123",
    })
    assert wrong.status_code == 400
    assert wrong.json()["code"] == "VALIDATION_ERROR"
    with app.state.session_factory() as db:
        user = db.get(ConsoleUser, uid)
        assert verify_password("AdminPass123", user.password_hash)
        rows = db.query(RuntimeAuditLog).filter_by(
            action="auth.change_password", result="failed",
        ).all()
        assert len(rows) == 1 and rows[0].reason == "invalid_current_password"

    for weak in ("short1", "12345678", "        ", "AdminPass123", "A" * 129):
        resp = client.post("/admin/api/v1/auth/change-password", json={
            "current_password": "AdminPass123", "new_password": weak,
        })
        assert resp.status_code == 422, (weak, resp.text)
        assert resp.json()["code"] == "VALIDATION_ERROR"
    equal = client.post("/admin/api/v1/auth/change-password", json={
        "current_password": "AdminPass123", "new_password": "AdminPass123",
    })
    assert "differ" in equal.json()["message"]

    # unchanged and session still valid
    with app.state.session_factory() as db:
        assert verify_password("AdminPass123", db.get(ConsoleUser, uid).password_hash)
        assert db.query(RuntimeAuditLog).filter_by(
            action="auth.change_password", result="ok",
        ).count() == 0
    assert client.get("/admin/api/v1/auth/me").status_code == 200
    _login(client, password="AdminPass123")


# ---------------------------------------------------------------- sessions


def test_sessions_list_and_revoke_other_sessions(app, client):
    _login(client)
    with TestClient(app) as other:
        _login(other)

        listed = client.get("/admin/api/v1/auth/sessions")
        assert listed.status_code == 200, listed.text
        data = listed.json()["data"]
        assert data["total"] == 2 and len(data["items"]) == 2
        for item in data["items"]:
            assert set(item) == {"id", "ip", "created_at", "expires_at", "current"}
        assert sum(1 for item in data["items"] if item["current"]) == 1
        token = client.cookies.get("aiis_session")
        assert token not in listed.text and "token_hash" not in listed.text

        revoked = client.post("/admin/api/v1/auth/revoke-sessions")
        assert revoked.status_code == 200, revoked.text
        assert revoked.json()["data"] == {"revoked": 1, "kept_current": True}
        assert client.get("/admin/api/v1/auth/me").status_code == 200
        assert other.get("/admin/api/v1/auth/me").status_code == 401

        after = client.get("/admin/api/v1/auth/sessions").json()["data"]
        assert after["total"] == 1 and after["items"][0]["current"] is True
        again = client.post("/admin/api/v1/auth/revoke-sessions").json()["data"]
        assert again == {"revoked": 0, "kept_current": True}

    with app.state.session_factory() as db:
        rows = db.query(RuntimeAuditLog).filter_by(action="auth.revoke_sessions").all()
        assert len(rows) == 2 and rows[0].actor_id == "admin"


# ---------------------------------------------------------------- permissions


def test_new_endpoints_require_auth_and_user_management_requires_platform_admin(app, client):
    with TestClient(app) as anon:
        for method, path, kwargs in (
            ("post", "/admin/api/v1/auth/change-password", {
                "json": {"current_password": "x", "new_password": "y"}}),
            ("get", "/admin/api/v1/auth/sessions", {}),
            ("post", "/admin/api/v1/auth/revoke-sessions", {}),
            ("get", "/admin/api/v1/console-users", {}),
            ("post", "/admin/api/v1/console-users", {"json": {
                "username": "u1", "password": "UserPass123", "role": "platform_admin"}}),
            ("put", "/admin/api/v1/console-users/1", {"json": {"name": "x"}}),
            ("delete", "/admin/api/v1/console-users/1", {}),
        ):
            resp = getattr(anon, method)(path, **kwargs)
            assert resp.status_code == 401, (method, path, resp.text)
            assert resp.json()["code"] == "UNAUTHORIZED"

    _login(client)
    tenant = _tenant(client, "perm")
    ta = _create_user(
        client, username="perm-admin", password="UserPass123", role="tenant_admin",
        tenant_id=tenant["id"],
    )
    for username, password in (("perm-admin", "UserPass123"),):
        with TestClient(app) as c:
            _login(c, username, password)
            for method, path, kwargs in (
                ("get", "/admin/api/v1/console-users", {}),
                ("post", "/admin/api/v1/console-users", {"json": {
                    "username": "nope", "password": "UserPass123", "role": "platform_admin"}}),
                ("put", f"/admin/api/v1/console-users/{ta['id']}", {"json": {"name": "x"}}),
                ("delete", f"/admin/api/v1/console-users/{ta['id']}", {}),
            ):
                resp = getattr(c, method)(path, **kwargs)
                assert resp.status_code == 403, (method, path, resp.text)
                assert resp.json()["code"] == "FORBIDDEN"


# ---------------------------------------------------------------- create & list


def test_platform_admin_create_and_list_console_users(app, client):
    _login(client)
    tid_a = _tenant(client, "cua")["id"]
    tid_b = _tenant(client, "cub")["id"]

    created = _create_user(
        client, username="ta1", password="UserPass123", role="tenant_admin",
        tenant_id=tid_a, name="TA One",
    )
    assert created["username"] == "ta1" and created["name"] == "TA One"
    assert created["role"] == "tenant_admin" and created["tenant_id"] == tid_a
    assert created["status"] == "active" and created["must_change_password"] is True
    assert not {"password", "password_hash"} & set(_all_keys(created))
    _assert_no_password_leak(
        json.dumps(created), "UserPass123",
    )
    with app.state.session_factory() as db:
        row = db.get(ConsoleUser, created["id"])
        assert verify_password("UserPass123", row.password_hash)

    with TestClient(app) as ta:
        login = _login(ta, "ta1", "UserPass123")
        assert login.json()["data"]["must_change_password"] is True

    owner = _create_user(
        client, username="to1", password="OwnerPass123", role="tenant_owner",
        tenant_id=tid_b,
    )
    assert owner["name"] == "to1"
    admin2 = _create_user(
        client, username="admin2", password="Admin2Pass123", role="platform_admin",
    )
    assert admin2["tenant_id"] is None and admin2["role"] == "platform_admin"
    same_name_other_tenant = _create_user(
        client, username="ta1", password="UserPass123", role="tenant_admin",
        tenant_id=tid_b,
    )
    assert same_name_other_tenant["tenant_id"] == tid_b

    bad_cases = [
        ({"username": "bad1", "password": "UserPass123", "role": "owner"}, 422),
        ({"username": "bad2", "password": "UserPass123", "role": "tenant_admin"}, 422),
        ({"username": "bad3", "password": "UserPass123", "role": "tenant_admin",
          "tenant_id": 99999}, 404),
        ({"username": "bad4", "password": "UserPass123", "role": "platform_admin",
          "tenant_id": tid_a}, 422),
        ({"username": "bad5", "password": "12345678", "role": "platform_admin"}, 422),
        ({"username": "bad6", "password": "short", "role": "platform_admin"}, 422),
        ({"username": "x", "password": "UserPass123", "role": "platform_admin"}, 422),
        ({"username": "bad name", "password": "UserPass123", "role": "platform_admin"}, 422),
        ({"username": "ta1", "password": "UserPass123", "role": "tenant_admin",
          "tenant_id": tid_a}, 409),
        ({"username": "admin", "password": "UserPass123", "role": "platform_admin"}, 409),
    ]
    for payload, status in bad_cases:
        resp = client.post("/admin/api/v1/console-users", json=payload)
        assert resp.status_code == status, (payload, resp.text)
        if status == 409:
            assert resp.json()["code"] == "CONFLICT"

    listed = client.get("/admin/api/v1/console-users")
    assert listed.status_code == 200, listed.text
    body = listed.json()["data"]
    assert set(body) == {"items", "total", "limit", "offset"}
    assert body["limit"] == 100 and body["offset"] == 0
    assert body["total"] >= 5
    for item in body["items"]:
        assert not {"password", "password_hash"} & set(_all_keys(item))
    _assert_no_password_leak(listed.text, "UserPass123", "OwnerPass123", "Admin2Pass123")

    by_role = client.get("/admin/api/v1/console-users", params={"role": "tenant_admin"}).json()["data"]
    assert by_role["items"] and all(i["role"] == "tenant_admin" for i in by_role["items"])
    by_tenant = client.get(
        "/admin/api/v1/console-users", params={"tenant_id": tid_a},
    ).json()["data"]
    assert {i["username"] for i in by_tenant["items"]} == {"ta1"}
    by_status = client.get(
        "/admin/api/v1/console-users", params={"status": "disabled"},
    ).json()["data"]
    assert by_status["items"] == [] and by_status["total"] == 0
    page = client.get(
        "/admin/api/v1/console-users", params={"limit": 2, "offset": 1},
    ).json()["data"]
    assert len(page["items"]) == 2 and page["total"] == body["total"]
    assert client.get(
        "/admin/api/v1/console-users", params={"role": "platform_admin"},
    ).json()["data"]["total"] == 2

    for params in ({"limit": 0}, {"limit": 501}, {"offset": -1},
                   {"role": "bogus"}, {"status": "bogus"}):
        resp = client.get("/admin/api/v1/console-users", params=params)
        assert resp.status_code == 422, (params, resp.text)
        assert resp.json()["code"] == "VALIDATION_ERROR"

    with app.state.session_factory() as db:
        rows = db.query(RuntimeAuditLog).filter_by(action="console_user.create").all()
        assert len(rows) == 4
        assert {r.object_id for r in rows} == {
            str(created["id"]), str(owner["id"]), str(admin2["id"]),
            str(same_name_other_tenant["id"]),
        }
    dumped = _audit_dump(app)
    for raw in ("UserPass123", "OwnerPass123", "Admin2Pass123"):
        assert raw not in dumped


# ---------------------------------------------------------------- update


def test_platform_admin_update_user_reset_disable_and_constraints(app, client):
    _login(client)
    admin_id = client.get("/admin/api/v1/auth/me").json()["data"]["id"]
    tid_a = _tenant(client, "upa")["id"]
    tid_b = _tenant(client, "upb")["id"]
    target = _create_user(
        client, username="u1", password="UserPass123", role="tenant_admin",
        tenant_id=tid_a,
    )
    uid = target["id"]

    with TestClient(app) as user_client:
        _login(user_client, "u1", "UserPass123")
        assert user_client.get("/admin/api/v1/auth/me").status_code == 200

        renamed = client.put(f"/admin/api/v1/console-users/{uid}", json={"name": "Updated"})
        assert renamed.status_code == 200, renamed.text
        assert renamed.json()["data"]["name"] == "Updated"
        _assert_no_password_leak(renamed.text)

        # disable via PUT revokes sessions
        disabled = client.put(f"/admin/api/v1/console-users/{uid}", json={"status": "disabled"})
        assert disabled.status_code == 200 and disabled.json()["data"]["status"] == "disabled"
        assert user_client.get("/admin/api/v1/auth/me").status_code == 401
        _login(user_client, "u1", "UserPass123", expect=401)
        with app.state.session_factory() as db:
            assert db.query(ConsoleSession).filter_by(user_id=uid).count() == 0
            assert db.get(ConsoleUser, uid).status == "disabled"

        enabled = client.put(f"/admin/api/v1/console-users/{uid}", json={"status": "active"})
        assert enabled.status_code == 200 and enabled.json()["data"]["status"] == "active"
        _login(user_client, "u1", "UserPass123")

        # password reset: clears lock, revokes sessions, requires change
        with app.state.session_factory() as db:
            row = db.get(ConsoleUser, uid)
            old_hash = row.password_hash
            row.failed_attempts = 5
            row.locked_until = utcnow() + timedelta(minutes=10)
            db.commit()
        reset = client.put(f"/admin/api/v1/console-users/{uid}", json={
            "password": "ResetPass123!",
        })
        assert reset.status_code == 200, reset.text
        data = reset.json()["data"]
        assert data["must_change_password"] is True
        _assert_no_password_leak(reset.text, "ResetPass123!", old_hash)
        assert user_client.get("/admin/api/v1/auth/me").status_code == 401
        with app.state.session_factory() as db:
            row = db.get(ConsoleUser, uid)
            assert verify_password("ResetPass123!", row.password_hash)
            assert not verify_password("UserPass123", row.password_hash)
            assert row.failed_attempts == 0 and row.locked_until is None
        _login(user_client, "u1", "UserPass123", expect=401)
        relog = _login(user_client, "u1", "ResetPass123!")
        assert relog.json()["data"]["must_change_password"] is True

        # role / tenant constraints
        as_owner = client.put(f"/admin/api/v1/console-users/{uid}", json={"role": "tenant_owner"})
        assert as_owner.status_code == 200
        assert as_owner.json()["data"]["role"] == "tenant_owner"
        moved = client.put(f"/admin/api/v1/console-users/{uid}", json={
            "role": "tenant_admin", "tenant_id": tid_b,
        })
        assert moved.status_code == 200 and moved.json()["data"]["tenant_id"] == tid_b
        assert client.put(
            f"/admin/api/v1/console-users/{uid}", json={"tenant_id": None},
        ).status_code == 422
        assert client.put(
            f"/admin/api/v1/console-users/{uid}", json={"tenant_id": 99999},
        ).status_code == 404
        assert client.put(
            f"/admin/api/v1/console-users/{uid}", json={"role": "boss"},
        ).status_code == 422
        assert client.put(
            f"/admin/api/v1/console-users/{uid}", json={"status": "bogus"},
        ).status_code == 422
        for weak in ("short", "12345678"):
            assert client.put(
                f"/admin/api/v1/console-users/{uid}", json={"password": weak},
            ).status_code == 422
        assert client.put(
            f"/admin/api/v1/console-users/{uid}", json={"role": "platform_admin",
                                                        "tenant_id": tid_a},
        ).status_code == 422
        promoted = client.put(
            f"/admin/api/v1/console-users/{uid}", json={"role": "platform_admin"},
        )
        assert promoted.status_code == 200
        assert promoted.json()["data"]["tenant_id"] is None
        demoted = client.put(f"/admin/api/v1/console-users/{uid}", json={
            "role": "tenant_admin", "tenant_id": tid_a,
        })
        assert demoted.status_code == 200 and demoted.json()["data"]["tenant_id"] == tid_a

        # duplicate username when moving into a tenant scope
        client.post("/admin/api/v1/console-users", json={
            "username": "dup", "password": "UserPass123", "role": "tenant_admin",
            "tenant_id": tid_a,
        })
        dup_b = _create_user(
            client, username="dup", password="UserPass123", role="tenant_admin",
            tenant_id=tid_b,
        )
        conflict = client.put(f"/admin/api/v1/console-users/{dup_b['id']}", json={
            "role": "tenant_admin", "tenant_id": tid_a,
        })
        assert conflict.status_code == 409 and conflict.json()["code"] == "CONFLICT"

        # self protection + validation errors
        for body in (
            {"role": "tenant_admin", "tenant_id": tid_a},
            {"status": "disabled"},
            {},
        ):
            resp = client.put(f"/admin/api/v1/console-users/{admin_id}", json=body)
            assert resp.status_code == 422, (body, resp.text)
        assert client.put(
            "/admin/api/v1/console-users/99999", json={"name": "x"},
        ).status_code == 404
        with app.state.session_factory() as db:
            admin = db.get(ConsoleUser, admin_id)
            assert admin.role == "platform_admin" and admin.status == "active"

    with app.state.session_factory() as db:
        updates = db.query(RuntimeAuditLog).filter_by(action="console_user.update").all()
        assert updates
        reset_rows = [
            r for r in updates if r.after_json.get("password_reset") is True
        ]
        assert len(reset_rows) == 1
        for row in updates:
            assert not {"password", "password_hash"} & set(_all_keys(row.before_json or {}))
            assert not {"password", "password_hash"} & set(_all_keys(row.after_json or {}))
    dumped = _audit_dump(app)
    for raw in ("UserPass123", "ResetPass123!", "AdminPass123"):
        assert raw not in dumped


# ---------------------------------------------------------------- disable / delete


def test_soft_delete_and_last_platform_admin_protection(app, client):
    _login(client)
    admin_id = client.get("/admin/api/v1/auth/me").json()["data"]["id"]
    tid = _tenant(client, "del")["id"]
    admin2 = _create_user(
        client, username="admin2", password="Admin2Pass123", role="platform_admin",
    )
    target = _create_user(
        client, username="target1", password="UserPass123", role="tenant_admin",
        tenant_id=tid,
    )

    with TestClient(app) as admin2_client:
        _login(admin2_client, "admin2", "Admin2Pass123")

        # target has an active session, DELETE soft-disables and revokes it
        with TestClient(app) as target_client:
            _login(target_client, "target1", "UserPass123")
            with app.state.session_factory() as db:
                assert db.query(ConsoleSession).filter_by(user_id=target["id"]).count() == 1
            deleted = admin2_client.delete(f"/admin/api/v1/console-users/{target['id']}?confirm=true")
            assert deleted.status_code == 200, deleted.text
            data = deleted.json()["data"]
            assert data == {
                "id": target["id"], "status": "disabled",
                "disabled": True, "revoked_sessions": 1,
            }
            assert target_client.get("/admin/api/v1/auth/me").status_code == 401
            _login(target_client, "target1", "UserPass123", expect=401)
        again = admin2_client.delete(f"/admin/api/v1/console-users/{target['id']}?confirm=true")
        assert again.status_code == 200
        assert again.json()["data"]["revoked_sessions"] == 0
        with app.state.session_factory() as db:
            row = db.get(ConsoleUser, target["id"])
            assert row is not None and row.status == "disabled"
        assert admin2_client.delete("/admin/api/v1/console-users/99999?confirm=true").status_code == 404
        assert admin2_client.delete("/admin/api/v1/console-users/99999").status_code == 409

        # admin2 disables the other admin (allowed, admin2 remains active)
        other_admin = admin2_client.delete(f"/admin/api/v1/console-users/{admin_id}?confirm=true")
        assert other_admin.status_code == 200
        assert client.get("/admin/api/v1/auth/me").status_code == 401
        assert admin2_client.get("/admin/api/v1/auth/me").status_code == 200

        # last platform admin cannot be disabled/deleted/demoted (self)
        assert admin2_client.delete(
            f"/admin/api/v1/console-users/{admin2['id']}?confirm=true",
        ).status_code == 422
        assert admin2_client.put(
            f"/admin/api/v1/console-users/{admin2['id']}", json={"status": "disabled"},
        ).status_code == 422
        assert admin2_client.put(
            f"/admin/api/v1/console-users/{admin2['id']}",
            json={"role": "tenant_admin", "tenant_id": tid},
        ).status_code == 422
        with app.state.session_factory() as db:
            active_admins = db.query(ConsoleUser).filter_by(
                role="platform_admin", status="active",
            ).all()
            assert [u.id for u in active_admins] == [admin2["id"]]

    with app.state.session_factory() as db:
        rows = db.query(RuntimeAuditLog).filter_by(action="console_user.disable").all()
        assert len(rows) == 3  # target twice + admin once
        assert all(r.actor_id == "admin2" for r in rows)
        assert all(
            not {"password", "password_hash"} & set(_all_keys(r.after_json or {}))
            for r in rows
        )
    dumped = _audit_dump(app)
    for raw in ("AdminPass123", "UserPass123", "Admin2Pass123"):
        assert raw not in dumped
