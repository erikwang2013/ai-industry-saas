"""Console account & user management HTML pages: self-service account, sessions, platform admin users."""
from __future__ import annotations

import json
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.db import utcnow
from app.main import create_app
from app.models import ConsoleSession, ConsoleUser, RuntimeAuditLog
from app.security import hash_token, verify_password


@pytest.fixture
def settings(tmp_path):
    return Settings(
        database_url=f"sqlite:///{tmp_path}/console_account_pages.db",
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


def _api_login(client: TestClient, username: str = "admin", password: str = "AdminPass123"):
    resp = client.post(
        "/admin/api/v1/auth/login", json={"username": username, "password": password},
    )
    assert resp.status_code == 200, resp.text
    return resp


def _console_login(client: TestClient, username: str = "admin", password: str = "AdminPass123"):
    resp = client.post(
        "/console/login", data={"username": username, "password": password},
        follow_redirects=False,
    )
    assert resp.status_code == 303, resp.text
    return resp


def _tenant(client: TestClient, code: str) -> dict:
    resp = client.post("/admin/api/v1/tenants", json={
        "tenant_code": code, "name": f"租户 {code}", "platform": "dingtalk",
        "platform_tenant_key": f"corp-{code}",
        "owner_username": f"owner-{code}", "owner_password": "OwnerPass123",
        "owner_name": "Owner",
    })
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]


def _create_user(client: TestClient, **payload) -> dict:
    resp = client.post("/admin/api/v1/console-users", json=payload)
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]


# ---------------------------------------------------------------- auth


def test_account_and_user_pages_require_login(app):
    with TestClient(app) as anon:
        requests = [
            ("get", "/console/account", None),
            ("post", "/console/account/password", {
                "current_password": "AdminPass123", "new_password": "NewPass456!",
                "confirm_password": "NewPass456!",
            }),
            ("post", "/console/account/sessions/revoke", {}),
            ("get", "/console/users", None),
            ("post", "/console/users", {
                "username": "nope", "password": "UserPass123", "role": "platform_admin",
                "tenant_id": "", "name": "",
            }),
            ("post", "/console/users/1/update", {"name": "x"}),
            ("post", "/console/users/1/disable", {}),
            ("post", "/console/users/1/reset-password", {"password": "UserPass123"}),
        ]
        for method, path, data in requests:
            if method == "get":
                resp = anon.get(path, follow_redirects=False)
            else:
                resp = anon.post(path, data=data, follow_redirects=False)
            assert resp.status_code == 303, (path, resp.text)
            assert resp.headers["location"] == "/console/login", path
    with app.state.session_factory() as db:
        assert db.query(ConsoleUser).count() == 1
        admin = db.query(ConsoleUser).filter_by(username="admin").one()
        assert verify_password("AdminPass123", admin.password_hash)


def test_account_page_renders_profile_sessions_and_nav(app, client):
    _console_login(client)
    with TestClient(app) as other:
        _console_login(other)
        page = client.get("/console/account")
        assert page.status_code == 200, page.text
        text = page.text
        assert "我的账号" in text
        assert "admin" in text and "平台管理员" in text
        assert "需修改密码" in text
        assert "/console/account/password" in text
        assert "current_password" in text and "new_password" in text and "confirm_password" in text
        assert "/console/account/sessions/revoke" in text
        assert "注销其他会话" in text
        assert "/console/users" in text and "用户管理" in text
        assert '<span class="badge ok">当前会话</span>' in text
        assert '<span class="badge">其他会话</span>' in text
        token = client.cookies.get("aiis_session")
        other_token = other.cookies.get("aiis_session")
        assert token and other_token
        assert token not in text and other_token not in text
        assert "token_hash" not in text
        with app.state.session_factory() as db:
            rows = db.query(ConsoleSession).order_by(ConsoleSession.id.asc()).all()
            assert len(rows) == 2
            for row in rows:
                assert str(row.id) in text


# ---------------------------------------------------------------- account password / sessions


def test_account_change_password_success_revokes_others_and_audits(app, client):
    _console_login(client)
    uid = client.get("/admin/api/v1/auth/me").json()["data"]["id"]
    with TestClient(app) as other:
        _console_login(other)
        assert other.get("/admin/api/v1/auth/me").status_code == 200
        resp = client.post("/console/account/password", data={
            "current_password": "AdminPass123",
            "new_password": "NewPass456!",
            "confirm_password": "NewPass456!",
        }, follow_redirects=False)
        assert resp.status_code == 303, resp.text
        loc = resp.headers["location"]
        assert loc.startswith("/console/account?message="), loc
        page = client.get(loc)
        assert page.status_code == 200
        assert "密码已修改" in page.text
        assert "需修改密码" not in page.text
        assert "NewPass456!" not in page.text and "AdminPass123" not in page.text

        assert client.get("/admin/api/v1/auth/me").status_code == 200
        assert other.get("/admin/api/v1/auth/me").status_code == 401
        with app.state.session_factory() as db:
            user = db.get(ConsoleUser, uid)
            assert verify_password("NewPass456!", user.password_hash)
            assert not verify_password("AdminPass123", user.password_hash)
            assert user.must_change_password is False
            sessions = db.query(ConsoleSession).filter_by(user_id=uid).all()
            assert len(sessions) == 1
            assert sessions[0].token_hash == hash_token(client.cookies.get("aiis_session"))
            rows = db.query(RuntimeAuditLog).filter_by(action="auth.change_password").all()
            assert len(rows) == 1
            assert rows[0].result == "ok" and rows[0].actor_id == "admin"
            assert rows[0].after_json["password_changed"] is True
            assert rows[0].after_json["revoked_sessions"] == 1
            dumped = json.dumps(
                [r.after_json for r in rows], ensure_ascii=False, default=str,
            )
            assert "NewPass456!" not in dumped and "AdminPass123" not in dumped

        with TestClient(app) as fresh:
            bad = fresh.post("/admin/api/v1/auth/login", json={
                "username": "admin", "password": "AdminPass123",
            })
            assert bad.status_code == 401
            good = fresh.post("/admin/api/v1/auth/login", json={
                "username": "admin", "password": "NewPass456!",
            })
            assert good.status_code == 200
            assert good.json()["data"]["must_change_password"] is False


def test_account_change_password_failures_keep_password_and_sessions(app, client):
    _console_login(client)
    uid = client.get("/admin/api/v1/auth/me").json()["data"]["id"]

    wrong = client.post("/console/account/password", data={
        "current_password": "WrongPass123",
        "new_password": "NewPass456!",
        "confirm_password": "NewPass456!",
    }, follow_redirects=False)
    assert wrong.status_code == 303 and wrong.headers["location"].startswith("/console/account?error=")
    assert "当前密码错误" in client.get(wrong.headers["location"]).text

    mismatch = client.post("/console/account/password", data={
        "current_password": "AdminPass123",
        "new_password": "NewPass456!",
        "confirm_password": "Different456!",
    }, follow_redirects=False)
    assert mismatch.status_code == 303 and mismatch.headers["location"].startswith("/console/account?error=")
    assert "不一致" in client.get(mismatch.headers["location"]).text

    for new_password in ("short1", "12345678", "AdminPass123", "A" * 129):
        resp = client.post("/console/account/password", data={
            "current_password": "AdminPass123",
            "new_password": new_password,
            "confirm_password": new_password,
        }, follow_redirects=False)
        assert resp.status_code == 303, (new_password, resp.text)
        assert resp.headers["location"].startswith("/console/account?error="), new_password
        err_page = client.get(resp.headers["location"])
        assert "密码" in err_page.text or "新密码" in err_page.text

    with app.state.session_factory() as db:
        user = db.get(ConsoleUser, uid)
        assert verify_password("AdminPass123", user.password_hash)
        assert user.must_change_password is True
        failed_rows = db.query(RuntimeAuditLog).filter_by(
            action="auth.change_password", result="failed",
        ).all()
        assert len(failed_rows) == 1
        assert failed_rows[0].reason == "invalid_current_password"
        assert db.query(RuntimeAuditLog).filter_by(
            action="auth.change_password", result="ok",
        ).count() == 0
        assert db.query(ConsoleSession).filter_by(user_id=uid).count() == 1
    assert client.get("/admin/api/v1/auth/me").status_code == 200


def test_account_revoke_other_sessions(app, client):
    _console_login(client)
    with TestClient(app) as other:
        _console_login(other)
        resp = client.post("/console/account/sessions/revoke", follow_redirects=False)
        assert resp.status_code == 303, resp.text
        assert resp.headers["location"].startswith("/console/account?message=")
        page = client.get(resp.headers["location"])
        assert "已注销 1 个其他会话" in page.text
        assert client.get("/admin/api/v1/auth/me").status_code == 200
        assert other.get("/admin/api/v1/auth/me").status_code == 401

        account = client.get("/console/account")
        assert account.text.count("当前会话</span>") == 1
        assert '<span class="badge">其他会话</span>' not in account.text

        again = client.post("/console/account/sessions/revoke", follow_redirects=False)
        assert again.status_code == 303
        assert "已注销 0 个其他会话" in client.get(again.headers["location"]).text
    with app.state.session_factory() as db:
        rows = db.query(RuntimeAuditLog).filter_by(action="auth.revoke_sessions").all()
        assert len(rows) == 2 and rows[0].actor_id == "admin"


# ---------------------------------------------------------------- permissions


def test_tenant_admin_and_owner_cannot_access_user_management(app, client):
    _api_login(client)
    tenant = _tenant(client, "perm")
    _create_user(
        client, username="ta-page", password="UserPass123", role="tenant_admin",
        tenant_id=tenant["id"],
    )
    with TestClient(app) as owner:
        _console_login(owner, "owner-perm", "OwnerPass123")
        page = owner.get("/console/account")
        assert page.status_code == 200
        assert "租户 perm" in page.text
        assert "我的账号" in page.text and "/console/users" not in page.text
        assert "用户管理" not in page.text
        denied = owner.get("/console/users", follow_redirects=False)
        assert denied.status_code == 303
        assert denied.headers["location"].startswith("/console/account?error=")
        assert "仅平台管理员" in owner.get(denied.headers["location"]).text
        for path, data in (
            ("/console/users", {
                "username": "evil1", "name": "", "role": "platform_admin",
                "tenant_id": "", "password": "UserPass123",
            }),
            ("/console/users/1/update", {"name": "Hacked"}),
            ("/console/users/1/disable", {}),
            ("/console/users/1/reset-password", {"password": "UserPass123"}),
        ):
            resp = owner.post(path, data=data, follow_redirects=False)
            assert resp.status_code == 303, (path, resp.text)
            assert resp.headers["location"].startswith("/console/account?error="), path
    with TestClient(app) as ta:
        _console_login(ta, "ta-page", "UserPass123")
        denied = ta.get("/console/users", follow_redirects=False)
        assert denied.status_code == 303
        assert denied.headers["location"].startswith("/console/account?error=")
        account = ta.get("/console/account")
        assert "我的账号" in account.text and "/console/users" not in account.text
    with app.state.session_factory() as db:
        assert db.query(ConsoleUser).filter_by(username="evil1").count() == 0
        admin = db.query(ConsoleUser).filter_by(username="admin").one()
        assert admin.name == "平台管理员" and admin.status == "active"


# ---------------------------------------------------------------- platform admin users page


def test_platform_admin_users_page_list_filter_and_create(app, client):
    _api_login(client)
    tid_a = _tenant(client, "ua")["id"]
    tid_b = _tenant(client, "ub")["id"]
    page = client.get("/console/users")
    assert page.status_code == 200, page.text
    text = page.text
    assert "用户管理" in text and "新建用户" in text
    assert "admin" in text and "owner-ua" in text and "owner-ub" in text
    assert "/console/users" in text
    assert "password_hash" not in text
    assert "AdminPass123" not in text
    assert "用户管理" in client.get("/console/account").text

    filtered = client.get("/console/users", params={"role": "tenant_owner", "tenant_id": tid_a})
    assert filtered.status_code == 200
    ft = filtered.text
    assert "owner-ua" in ft and "owner-ub" not in ft
    by_tenant = client.get("/console/users", params={"tenant_id": tid_b})
    assert by_tenant.status_code == 200
    assert "owner-ub" in by_tenant.text and "owner-ua" not in by_tenant.text
    bad_filter = client.get("/console/users", params={"role": "bogus"}, follow_redirects=False)
    assert bad_filter.status_code == 303
    assert bad_filter.headers["location"].startswith("/console/users?error=")
    assert "无效的角色" in client.get(bad_filter.headers["location"]).text
    bad_tenant = client.get("/console/users", params={"tenant_id": "abc"}, follow_redirects=False)
    assert bad_tenant.status_code == 303
    assert bad_tenant.headers["location"].startswith("/console/users?error=")
    assert "tenant_id 必须是整数" in client.get(bad_tenant.headers["location"]).text

    created = client.post("/console/users", data={
        "username": "new-admin", "name": "新管理员", "role": "tenant_admin",
        "tenant_id": str(tid_a), "password": "UserPass123",
    }, follow_redirects=False)
    assert created.status_code == 303, created.text
    assert created.headers["location"].startswith("/console/users?message=")
    list_page = client.get(created.headers["location"])
    assert "new-admin" in list_page.text and "新管理员" in list_page.text
    assert "UserPass123" not in list_page.text and "password_hash" not in list_page.text
    with app.state.session_factory() as db:
        row = db.query(ConsoleUser).filter_by(username="new-admin").one()
        assert row.role == "tenant_admin" and row.tenant_id == tid_a
        assert row.name == "新管理员" and row.must_change_password is True
        assert verify_password("UserPass123", row.password_hash)
        audits = db.query(RuntimeAuditLog).filter_by(action="console_user.create").all()
        assert len(audits) == 1 and audits[0].object_id == str(row.id)
        assert "UserPass123" not in json.dumps(audits[0].after_json, ensure_ascii=False)

    bad_cases = [
        ({"username": "bad-role", "name": "", "role": "owner",
          "tenant_id": str(tid_a), "password": "UserPass123"}, "无效的角色"),
        ({"username": "bad-tenant", "name": "", "role": "tenant_admin",
          "tenant_id": "", "password": "UserPass123"}, "必须关联租户"),
        ({"username": "bad-missing", "name": "", "role": "tenant_admin",
          "tenant_id": "99999", "password": "UserPass123"}, "租户不存在"),
        ({"username": "bad-padmin", "name": "", "role": "platform_admin",
          "tenant_id": str(tid_a), "password": "UserPass123"}, "平台管理员不能关联租户"),
        ({"username": "bad-weak", "name": "", "role": "platform_admin",
          "tenant_id": "", "password": "12345678"}, "纯数字"),
        ({"username": "owner-ua", "name": "", "role": "tenant_owner",
          "tenant_id": str(tid_a), "password": "UserPass123"}, "已存在"),
        ({"username": "x", "name": "", "role": "platform_admin",
          "tenant_id": "", "password": "UserPass123"}, "username"),
        ({"username": "bad-int", "name": "", "role": "tenant_admin",
          "tenant_id": "abc", "password": "UserPass123"}, "tenant_id 必须是整数"),
    ]
    for payload, expected in bad_cases:
        resp = client.post("/console/users", data=payload, follow_redirects=False)
        assert resp.status_code == 303, (payload, resp.text)
        assert resp.headers["location"].startswith("/console/users?error="), payload
        assert expected in client.get(resp.headers["location"]).text, payload
    with app.state.session_factory() as db:
        assert db.query(ConsoleUser).count() == 4


def test_platform_admin_update_disable_and_reset_password(app, client):
    _api_login(client)
    tid_a = _tenant(client, "upd-a")["id"]
    tid_b = _tenant(client, "upd-b")["id"]
    target = _create_user(
        client, username="member1", password="UserPass123", role="tenant_admin",
        tenant_id=tid_a,
    )
    uid = target["id"]
    with TestClient(app) as member:
        _console_login(member, "member1", "UserPass123")
        resp = client.post(f"/console/users/{uid}/update", data={
            "name": "成员一", "role": "tenant_owner", "tenant_id": str(tid_b),
            "status": "active",
        }, follow_redirects=False)
        assert resp.status_code == 303, resp.text
        assert resp.headers["location"].startswith("/console/users?message=")
        assert "成员一" in client.get(resp.headers["location"]).text
        with app.state.session_factory() as db:
            row = db.get(ConsoleUser, uid)
            assert row.name == "成员一" and row.role == "tenant_owner"
            assert row.tenant_id == tid_b and row.status == "active"

        missing_confirm = client.post(f"/console/users/{uid}/disable", follow_redirects=False)
        assert missing_confirm.status_code == 303
        assert missing_confirm.headers["location"].startswith("/console/users?error=")
        disabled = client.post(
            f"/console/users/{uid}/disable", data={"confirm": "1"}, follow_redirects=False,
        )
        assert disabled.status_code == 303
        assert disabled.headers["location"].startswith("/console/users?message=")
        assert "已停用" in client.get(disabled.headers["location"]).text
        assert member.get("/admin/api/v1/auth/me").status_code == 401
        with app.state.session_factory() as db:
            assert db.get(ConsoleUser, uid).status == "disabled"

        enabled = client.post(
            f"/console/users/{uid}/update", data={"status": "active"},
            follow_redirects=False,
        )
        assert enabled.status_code == 303
        assert enabled.headers["location"].startswith("/console/users?message=")
        with app.state.session_factory() as db:
            assert db.get(ConsoleUser, uid).status == "active"
        _console_login(member, "member1", "UserPass123")

        with app.state.session_factory() as db:
            row = db.get(ConsoleUser, uid)
            old_hash = row.password_hash
            row.failed_attempts = 4
            row.locked_until = utcnow() + timedelta(minutes=5)
            db.commit()
        reset = client.post(
            f"/console/users/{uid}/reset-password",
            data={"password": "ResetPass123!"}, follow_redirects=False,
        )
        assert reset.status_code == 303
        assert reset.headers["location"].startswith("/console/users?message=")
        reset_page = client.get(reset.headers["location"])
        assert "密码已重置" in reset_page.text
        assert "ResetPass123!" not in reset_page.text and old_hash not in reset_page.text
        assert member.get("/admin/api/v1/auth/me").status_code == 401
        with app.state.session_factory() as db:
            row = db.get(ConsoleUser, uid)
            assert verify_password("ResetPass123!", row.password_hash)
            assert row.must_change_password is True
            assert row.failed_attempts == 0 and row.locked_until is None
            audit_rows = db.query(RuntimeAuditLog).filter_by(action="console_user.update").all()
            reset_rows = [
                r for r in audit_rows if (r.after_json or {}).get("password_reset") is True
            ]
            assert len(reset_rows) == 1
            assert "ResetPass123!" not in json.dumps(
                reset_rows[0].after_json, ensure_ascii=False,
            )
            disable_rows = db.query(RuntimeAuditLog).filter_by(action="console_user.disable").all()
            assert len(disable_rows) == 1 and disable_rows[0].object_id == str(uid)

        weak = client.post(
            f"/console/users/{uid}/reset-password", data={"password": "short"},
            follow_redirects=False,
        )
        assert weak.status_code == 303
        assert weak.headers["location"].startswith("/console/users?error=")
        assert "至少 8 位" in client.get(weak.headers["location"]).text

        missing = client.post(
            "/console/users/99999/update", data={"name": "x"}, follow_redirects=False,
        )
        assert missing.headers["location"].startswith("/console/users?error=")
        assert "用户不存在" in client.get(missing.headers["location"]).text

        bad_scope = client.post(f"/console/users/{uid}/update", data={
            "role": "tenant_admin", "tenant_id": "",
        }, follow_redirects=False)
        assert bad_scope.headers["location"].startswith("/console/users?error=")
        assert "必须关联租户" in client.get(bad_scope.headers["location"]).text

        bad_platform_tenant = client.post(f"/console/users/{uid}/update", data={
            "role": "platform_admin", "tenant_id": str(tid_a),
        }, follow_redirects=False)
        assert bad_platform_tenant.headers["location"].startswith("/console/users?error=")
        assert "平台管理员不能关联租户" in client.get(bad_platform_tenant.headers["location"]).text
        with app.state.session_factory() as db:
            row = db.get(ConsoleUser, uid)
            assert row.role == "tenant_owner" and row.tenant_id == tid_b

        _console_login(member, "member1", "ResetPass123!")


def test_platform_admin_self_and_last_admin_protection(app, client):
    admin_id = _api_login(client).json()["data"]["id"]
    tid = _tenant(client, "prot")["id"]
    admin2 = _create_user(
        client, username="admin2", password="Admin2Pass123", role="platform_admin",
    )

    for data, expected in (
        ({"name": "管理员", "role": "tenant_admin", "tenant_id": str(tid),
          "status": "active"}, "不能降级当前登录的平台管理员"),
        ({"name": "管理员", "role": "platform_admin", "tenant_id": "",
          "status": "disabled"}, "不能停用当前登录的平台管理员"),
    ):
        resp = client.post(f"/console/users/{admin_id}/update", data=data, follow_redirects=False)
        assert resp.status_code == 303
        assert resp.headers["location"].startswith("/console/users?error=")
        assert expected in client.get(resp.headers["location"]).text
    self_disable = client.post(
        f"/console/users/{admin_id}/disable", data={"confirm": "1"}, follow_redirects=False,
    )
    assert self_disable.status_code == 303
    assert self_disable.headers["location"].startswith("/console/users?error=")
    assert "不能停用当前登录的平台管理员" in client.get(self_disable.headers["location"]).text

    ok = client.post(f"/console/users/{admin_id}/update", data={
        "name": "总管理员", "role": "platform_admin", "tenant_id": "", "status": "active",
    }, follow_redirects=False)
    assert ok.status_code == 303 and ok.headers["location"].startswith("/console/users?message=")

    with TestClient(app) as second:
        _console_login(second, "admin2", "Admin2Pass123")
        disabled = second.post(
            f"/console/users/{admin_id}/disable", data={"confirm": "1"}, follow_redirects=False,
        )
        assert disabled.status_code == 303
        assert disabled.headers["location"].startswith("/console/users?message=")
        assert client.get("/admin/api/v1/auth/me").status_code == 401

        last_disable = second.post(
            f"/console/users/{admin2['id']}/disable", data={"confirm": "1"},
            follow_redirects=False,
        )
        assert last_disable.status_code == 303
        assert last_disable.headers["location"].startswith("/console/users?error=")
        assert "不能停用" in second.get(last_disable.headers["location"]).text

        demote = second.post(f"/console/users/{admin2['id']}/update", data={
            "name": "admin2", "role": "tenant_admin", "tenant_id": str(tid),
            "status": "active",
        }, follow_redirects=False)
        assert demote.status_code == 303
        assert demote.headers["location"].startswith("/console/users?error=")
        assert "不能降级当前登录的平台管理员" in second.get(demote.headers["location"]).text
        assert second.get("/admin/api/v1/auth/me").status_code == 200

    with app.state.session_factory() as db:
        active_admins = db.query(ConsoleUser).filter_by(
            role="platform_admin", status="active",
        ).all()
        assert [u.id for u in active_admins] == [admin2["id"]]


# ---------------------------------------------------------------- CSRF


def test_console_writes_reject_cross_origin_requests(app, client):
    _api_login(client)
    tid = _tenant(client, "csrf")["id"]
    target = _create_user(
        client, username="csrf-target", password="UserPass123", role="tenant_admin",
        tenant_id=tid,
    )
    cases = [
        ("/console/account/password", {
            "current_password": "AdminPass123", "new_password": "NewPass456!",
            "confirm_password": "NewPass456!",
        }),
        ("/console/account/sessions/revoke", {}),
        ("/console/users", {
            "username": "csrf-evil", "name": "", "role": "platform_admin",
            "tenant_id": "", "password": "UserPass123",
        }),
        (f"/console/users/{target['id']}/update", {"name": "Evil"}),
        (f"/console/users/{target['id']}/disable", {}),
        (f"/console/users/{target['id']}/reset-password", {"password": "NewPass456!"}),
    ]
    for path, data in cases:
        for headers in (
            {"Origin": "https://evil.example"},
            {"Referer": "https://evil.example/page"},
        ):
            resp = client.post(
                path, data=data, headers=headers, follow_redirects=False,
            )
            assert resp.status_code == 403, (path, headers, resp.text)
            assert "CSRF_FAILED" in resp.text
    with app.state.session_factory() as db:
        admin = db.query(ConsoleUser).filter_by(username="admin").one()
        assert verify_password("AdminPass123", admin.password_hash)
        assert admin.must_change_password is True
        assert db.query(ConsoleUser).filter_by(username="csrf-evil").count() == 0
        row = db.get(ConsoleUser, target["id"])
        assert row.name == "csrf-target" and row.status == "active"
        assert verify_password("UserPass123", row.password_hash)
        assert db.query(RuntimeAuditLog).filter_by(action="auth.change_password").count() == 0
        assert db.query(RuntimeAuditLog).filter_by(action="auth.revoke_sessions").count() == 0
        assert db.query(RuntimeAuditLog).filter_by(action="console_user.update").count() == 0
        assert db.query(RuntimeAuditLog).filter_by(action="console_user.disable").count() == 0
        assert db.query(RuntimeAuditLog).filter_by(action="console_user.create").count() == 1

    same_origin = client.post(
        "/console/users",
        data={
            "username": "origin-ok", "name": "", "role": "platform_admin",
            "tenant_id": "", "password": "UserPass123",
        },
        headers={"Origin": "http://testserver"},
        follow_redirects=False,
    )
    assert same_origin.status_code == 303
    assert same_origin.headers["location"].startswith("/console/users?message=")
