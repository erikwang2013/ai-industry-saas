"""P9-ARCH-01: cross-tenant isolation regressions for hosted flows and console admin."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.adapters.registry import reset_adapters
from app.config import Settings
from app.errors import ErrorCode
from app.main import create_app
from app.models import ConsoleUser
from app.security import hash_password
from test_hosted_approvals import _seed_approval
from test_hosted_messages import (
    _auth, _outbox_row, _seed, _setup, _token,
)

BASE = "/admin/api/v1"
APPROVAL_BASE = "/api/v1/approvals/test_project"


@pytest.fixture
def settings(tmp_path):
    return Settings(
        database_url=f"sqlite:///{tmp_path}/tenant_isolation.db",
        adapter_mode="memory",
        secret_key="tenant-isolation-secret",
        bootstrap_admin_username="admin",
        bootstrap_admin_password="AdminPass123",
        app_env="test",
    )


@pytest.fixture
def app(settings):
    reset_adapters()
    return create_app(settings)


@pytest.fixture
def client(app):
    with TestClient(app) as c:
        yield c


def _console_login(c: TestClient, username: str, password: str = "UserPass123") -> None:
    resp = c.post(f"{BASE}/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text


def _add_console_user(app, username: str, role: str, tenant_id: int | None,
                      password: str = "UserPass123") -> None:
    with app.state.session_factory() as db:
        db.add(ConsoleUser(
            tenant_id=tenant_id, username=username, name=username, role=role,
            password_hash=hash_password(password), must_change_password=False, status="active",
        ))
        db.commit()


def _seed_notification(tenant: dict, recipient: str, title: str, dedupe: str) -> str:
    ids = _seed(tenant, "base_notification_outbox", [
        _outbox_row(recipient, title, dedupe=dedupe),
    ])
    return ids[0]


def test_hosted_messages_and_preferences_cross_tenant_isolation(client, settings, tmp_path):
    tenants = _setup(client, tmp_path, "acme", "beta")
    acme, beta = tenants["acme"], tenants["beta"]
    acme_u1 = _seed_notification(acme, "u1", "ACME-INBOX-SECRET", "a-u1")
    acme_u2 = _seed_notification(acme, "u2", "ACME-OTHER-USER-SECRET", "a-u2")
    beta_u1 = _seed_notification(beta, "u1", "BETA-INBOX-SECRET", "b-u1")
    token_a = _token(settings, acme, user_id="u1", roles=("R1",))
    token_b = _token(settings, beta, user_id="u1", roles=("R1",))
    forged = _token(settings, acme, user_id="u1", roles=("R1",), tenant_code="beta")

    assert client.get("/api/v1/notifications").status_code == 401
    assert client.get("/api/v1/me/notification-preferences").status_code == 401
    assert client.post(f"/api/v1/notifications/{beta_u1}/read").status_code == 401

    listed_a = client.get("/api/v1/notifications", headers=_auth(token_a))
    assert listed_a.status_code == 200, listed_a.text
    data_a = listed_a.json()["data"]
    assert [item["id"] for item in data_a["items"]] == [acme_u1]
    assert data_a["unread_count"] == 1
    for leaked in ("ACME-OTHER-USER-SECRET", "BETA-INBOX-SECRET"):
        assert leaked not in listed_a.text

    listed_b = client.get("/api/v1/notifications", headers=_auth(token_b))
    assert listed_b.status_code == 200, listed_b.text
    assert [item["id"] for item in listed_b.json()["data"]["items"]] == [beta_u1]
    assert "ACME-INBOX-SECRET" not in listed_b.text

    for token, params in (
        (token_a, {"tenant_code": "beta"}),
        (forged, {}),
        (token_b, {"tenant_code": "acme"}),
    ):
        cross = client.get("/api/v1/notifications", headers=_auth(token), params=params)
        assert cross.status_code == 403 and cross.json()["code"] == ErrorCode.FORBIDDEN
        for leaked in ("ACME-INBOX-SECRET", "BETA-INBOX-SECRET"):
            assert leaked not in cross.text

    # A cannot mark B notification or another user's notification read
    for target_id, token in (
        (beta_u1, token_a), (acme_u2, token_a), (acme_u1, token_b),
    ):
        blocked = client.post(f"/api/v1/notifications/{target_id}/read", headers=_auth(token))
        assert blocked.status_code == 404 and blocked.json()["code"] == ErrorCode.NOT_FOUND
        for leaked in ("ACME-INBOX-SECRET", "ACME-OTHER-USER-SECRET", "BETA-INBOX-SECRET"):
            assert leaked not in blocked.text
    cross_param = client.post(
        f"/api/v1/notifications/{beta_u1}/read", headers=_auth(token_a),
        params={"tenant_code": "beta"},
    )
    assert cross_param.status_code == 403
    assert "BETA-INBOX-SECRET" not in cross_param.text

    # B's unread state is untouched by A's attempts
    still_b = client.get("/api/v1/notifications", headers=_auth(token_b)).json()["data"]
    assert still_b["unread_count"] == 1 and still_b["items"][0]["read"] is False
    # A can read its own notification; other user's state untouched
    own_read = client.post(f"/api/v1/notifications/{acme_u1}/read", headers=_auth(token_a))
    assert own_read.status_code == 200 and own_read.json()["data"]["read"] is True
    still_a_u2 = client.get("/api/v1/notifications", headers=_auth(_token(
        settings, acme, user_id="u2", roles=("R2",),
    ))).json()["data"]
    assert still_a_u2["unread_count"] == 1

    # preferences are isolated per tenant and per user
    pref_a = client.put("/api/v1/me/notification-preferences", headers=_auth(token_a), json={
        "rule_node": "project_due", "subscribed": False, "preferred_channel": "email",
    })
    assert pref_a.status_code == 200, pref_a.text
    prefs_b = client.get("/api/v1/me/notification-preferences", headers=_auth(token_b))
    assert prefs_b.status_code == 200 and prefs_b.json()["data"]["items"] == []
    pref_b = client.put("/api/v1/me/notification-preferences", headers=_auth(token_b), json={
        "rule_node": "project_due", "subscribed": True, "preferred_channel": "sms",
    })
    assert pref_b.status_code == 200, pref_b.text
    prefs_a = client.get("/api/v1/me/notification-preferences",
                         headers=_auth(token_a)).json()["data"]["items"]
    prefs_b = client.get("/api/v1/me/notification-preferences",
                         headers=_auth(token_b)).json()["data"]["items"]
    assert [(p["rule_node"], p["subscribed"], p["preferred_channel"]) for p in prefs_a] == [
        ("project_due", False, "email"),
    ]
    assert [(p["rule_node"], p["subscribed"], p["preferred_channel"]) for p in prefs_b] == [
        ("project_due", True, "sms"),
    ]
    for token, params in (
        (token_a, {"tenant_code": "beta"}),
        (forged, {}),
    ):
        cross_prefs = client.get(
            "/api/v1/me/notification-preferences", headers=_auth(token), params=params,
        )
        assert cross_prefs.status_code == 403
        assert "sms" not in cross_prefs.text
    cross_put = client.put(
        "/api/v1/me/notification-preferences", headers=_auth(token_a),
        json={"tenant_code": "beta", "rule_node": "project_due", "subscribed": True},
    )
    assert cross_put.status_code == 403
    cross_put_b = client.put(
        "/api/v1/me/notification-preferences", headers=_auth(token_b),
        json={"tenant_code": "acme", "rule_node": "project_due", "subscribed": False},
    )
    assert cross_put_b.status_code == 403
    b_after = client.get("/api/v1/me/notification-preferences",
                         headers=_auth(token_b)).json()["data"]["items"]
    assert b_after and b_after[0]["subscribed"] is True

    # hosted pages stay tenant scoped
    cross_page = client.get("/messages/beta", headers=_auth(token_a))
    assert cross_page.status_code == 403 and "BETA-INBOX-SECRET" not in cross_page.text
    page_a = client.get("/messages/acme", headers=_auth(token_a))
    assert page_a.status_code == 200 and "ACME-INBOX-SECRET" in page_a.text
    assert "ACME-OTHER-USER-SECRET" not in page_a.text and "BETA-INBOX-SECRET" not in page_a.text
    page_b = client.get("/messages/beta", headers=_auth(token_b))
    assert page_b.status_code == 200 and "BETA-INBOX-SECRET" in page_b.text
    assert "ACME-INBOX-SECRET" not in page_b.text
    assert client.get("/messages/acme", headers=_auth(token_b)).status_code == 403


def test_hosted_approvals_cross_tenant_and_permission_boundaries(
    client, settings, tmp_path,
):
    tenants = _setup(client, tmp_path, "acme", "beta")
    acme, beta = tenants["acme"], tenants["beta"]
    _seed_approval(acme, "PO-A", title="Acme审批机密")
    _seed_approval(beta, "PO-B", title="Beta审批机密")
    _seed_approval(acme, "PO-SHARED", title="Acme共享编号")
    _seed_approval(beta, "PO-SHARED", title="Beta共享编号")
    _seed_approval(acme, "PO-T", submitter="u002", approver="u003", title="Acme转交")
    _seed_approval(acme, "PO-W", submitter="u002", approver="u003", title="Acme撤回")

    approver = _token(settings, acme, user_id="u003", roles=("inspector",))
    submitter = _token(settings, acme, user_id="u002", roles=("operator",))
    outsider = _token(settings, acme, user_id="u999", roles=("R1",))
    admin = _token(settings, acme, user_id="u001", roles=("tenant_admin",))
    beta_approver = _token(settings, beta, user_id="u003", roles=("inspector",))
    beta_submitter = _token(settings, beta, user_id="u002", roles=("operator",))
    forged = _token(settings, acme, user_id="u003", roles=("inspector",), tenant_code="beta")

    assert client.get(f"{APPROVAL_BASE}/PO-A").status_code == 401
    assert client.post(f"{APPROVAL_BASE}/PO-A/approve", json={}).status_code == 401

    a_detail = client.get(f"{APPROVAL_BASE}/PO-A", headers=_auth(approver))
    assert a_detail.status_code == 200 and a_detail.json()["data"]["title"] == "Acme审批机密"
    assert client.get(f"{APPROVAL_BASE}/PO-A", headers=_auth(submitter)).status_code == 200
    assert client.get(f"{APPROVAL_BASE}/PO-A", headers=_auth(admin)).status_code == 200

    # cross-tenant detail is not found and never echoes foreign data
    foreign_a = client.get(f"{APPROVAL_BASE}/PO-A", headers=_auth(beta_approver))
    assert foreign_a.status_code == 404 and foreign_a.json()["code"] == ErrorCode.NOT_FOUND
    assert "Acme审批机密" not in foreign_a.text
    foreign_b = client.get(f"{APPROVAL_BASE}/PO-B", headers=_auth(approver))
    assert foreign_b.status_code == 404 and "Beta审批机密" not in foreign_b.text
    b_own = client.get(f"{APPROVAL_BASE}/PO-B", headers=_auth(beta_submitter))
    assert b_own.status_code == 200 and b_own.json()["data"]["title"] == "Beta审批机密"

    shared_a = client.get(f"{APPROVAL_BASE}/PO-SHARED", headers=_auth(approver))
    shared_b = client.get(f"{APPROVAL_BASE}/PO-SHARED", headers=_auth(beta_approver))
    assert shared_a.json()["data"]["title"] == "Acme共享编号"
    assert shared_b.json()["data"]["title"] == "Beta共享编号"
    assert "Beta共享编号" not in shared_a.text and "Acme共享编号" not in shared_b.text

    for token, params, url in (
        (approver, {"tenant_code": "beta"}, f"{APPROVAL_BASE}/PO-A"),
        (forged, {}, f"{APPROVAL_BASE}/PO-A"),
        (beta_approver, {"tenant_code": "acme"}, f"{APPROVAL_BASE}/PO-B"),
    ):
        cross = client.get(url, headers=_auth(token), params=params)
        assert cross.status_code == 403 and cross.json()["code"] == ErrorCode.FORBIDDEN
        assert "Acme审批机密" not in cross.text and "Beta审批机密" not in cross.text

    # non-participant cannot view
    denied_view = client.get(f"{APPROVAL_BASE}/PO-A", headers=_auth(outsider))
    assert denied_view.status_code == 403 and denied_view.json()["code"] == ErrorCode.FORBIDDEN
    assert "Acme审批机密" not in denied_view.text

    # cross-tenant actions are rejected and do not mutate state
    cross_approve = client.post(
        f"{APPROVAL_BASE}/PO-A/approve", headers=_auth(beta_approver), json={},
    )
    assert cross_approve.status_code == 404 and "Acme审批机密" not in cross_approve.text
    cross_approve_b = client.post(
        f"{APPROVAL_BASE}/PO-B/approve", headers=_auth(approver), json={},
    )
    assert cross_approve_b.status_code == 404 and "Beta审批机密" not in cross_approve_b.text
    assert client.get(
        f"{APPROVAL_BASE}/PO-A", headers=_auth(approver),
    ).json()["data"]["status"] == "pending"
    assert client.get(
        f"{APPROVAL_BASE}/PO-B", headers=_auth(beta_submitter),
    ).json()["data"]["status"] == "pending"

    # approve boundaries: outsider/admin/self cannot approve; reject requires comment
    assert client.post(
        f"{APPROVAL_BASE}/PO-A/approve", headers=_auth(outsider), json={},
    ).status_code == 403
    assert client.post(
        f"{APPROVAL_BASE}/PO-A/approve", headers=_auth(admin), json={},
    ).status_code == 403
    self_approve = client.post(
        f"{APPROVAL_BASE}/PO-A/approve", headers=_auth(submitter), json={},
    )
    assert self_approve.status_code == 422
    assert self_approve.json()["code"] == ErrorCode.SELF_APPROVAL_FORBIDDEN
    no_comment = client.post(
        f"{APPROVAL_BASE}/PO-A/reject", headers=_auth(approver), json={},
    )
    assert no_comment.status_code == 422
    approved = client.post(
        f"{APPROVAL_BASE}/PO-A/approve", headers=_auth(approver), json={"comment": "ok"},
    )
    assert approved.status_code == 200 and approved.json()["data"]["status"] == "approved"

    # transfer boundaries: non-approver, self, submitter and cross-tenant rejected
    assert client.post(
        f"{APPROVAL_BASE}/PO-T/transfer", headers=_auth(outsider),
        json={"transfer_to": "u001"},
    ).status_code == 403
    assert client.post(
        f"{APPROVAL_BASE}/PO-T/transfer", headers=_auth(admin),
        json={"transfer_to": "u001"},
    ).status_code == 403
    assert client.post(
        f"{APPROVAL_BASE}/PO-T/transfer", headers=_auth(approver),
        json={"transfer_to": "u003"},
    ).status_code == 422
    to_submitter = client.post(
        f"{APPROVAL_BASE}/PO-T/transfer", headers=_auth(approver),
        json={"transfer_to": "u002"},
    )
    assert to_submitter.status_code == 422
    assert to_submitter.json()["code"] == ErrorCode.SELF_APPROVAL_FORBIDDEN
    assert client.post(
        f"{APPROVAL_BASE}/PO-T/transfer", headers=_auth(approver), json={},
    ).status_code == 422
    cross_transfer = client.post(
        f"{APPROVAL_BASE}/PO-T/transfer", headers=_auth(beta_approver),
        json={"transfer_to": "u001"},
    )
    assert cross_transfer.status_code == 404 and "Acme转交" not in cross_transfer.text
    transferred = client.post(
        f"{APPROVAL_BASE}/PO-T/transfer", headers=_auth(approver),
        json={"transfer_to": "u001", "comment": "请管理员处理"},
    )
    assert transferred.status_code == 200, transferred.text
    tdata = transferred.json()["data"]
    assert tdata["status"] == "pending" and tdata["approver_id"] == "u001"
    assert tdata["previous_approver"] == "u003"
    assert client.post(
        f"{APPROVAL_BASE}/PO-T/approve", headers=_auth(approver), json={},
    ).status_code == 403
    assert client.get(
        f"{APPROVAL_BASE}/PO-T", headers=_auth(approver),
    ).status_code == 200
    assert client.get(
        f"{APPROVAL_BASE}/PO-T", headers=_auth(outsider),
    ).status_code == 403
    new_approve = client.post(
        f"{APPROVAL_BASE}/PO-T/approve", headers=_auth(admin), json={},
    )
    assert new_approve.status_code == 200
    assert new_approve.json()["data"]["status"] == "approved"

    # withdraw only by submitter; cross-tenant withdraw is not found
    assert client.post(
        f"{APPROVAL_BASE}/PO-W/withdraw", headers=_auth(approver), json={},
    ).status_code == 403
    cross_withdraw = client.post(
        f"{APPROVAL_BASE}/PO-W/withdraw", headers=_auth(beta_submitter), json={},
    )
    assert cross_withdraw.status_code == 404 and "Acme撤回" not in cross_withdraw.text
    withdrawn = client.post(
        f"{APPROVAL_BASE}/PO-W/withdraw", headers=_auth(submitter), json={"comment": "撤回"},
    )
    assert withdrawn.status_code == 200 and withdrawn.json()["data"]["status"] == "withdrawn"
    late_approve = client.post(
        f"{APPROVAL_BASE}/PO-W/approve", headers=_auth(approver), json={},
    )
    assert late_approve.status_code == 409 and late_approve.json()["code"] == ErrorCode.CONFLICT


def test_console_tenant_admin_cross_tenant_routes_rejected(app, client, tmp_path):
    tenants = _setup(client, tmp_path, "con-a", "con-b")
    tid_a, tid_b = tenants["con-a"]["id"], tenants["con-b"]["id"]
    _add_console_user(app, "owner-con-a", "tenant_owner", tid_a)
    _add_console_user(app, "admin-con-a", "tenant_admin", tid_a)
    _add_console_user(app, "owner-con-b", "tenant_owner", tid_b)

    override = client.post(f"{BASE}/tenants/{tid_b}/pack-overrides", json={
        "pack_id": "TEST", "override_type": "add_field", "target_ref": "test_project",
        "override_json": {"field": {"key": "beta_note", "label": "B备注", "type": "string"}},
    })
    assert override.status_code == 200, override.text
    override_id = override.json()["data"]["id"]

    cross_cases = [
        ("get", f"{BASE}/tenants/{tid_b}", None),
        ("get", f"{BASE}/tenants/{tid_b}/pack-overrides", None),
        ("post", f"{BASE}/tenants/{tid_b}/pack-overrides", {
            "pack_id": "TEST", "override_type": "add_field", "target_ref": "test_project",
            "override_json": {},
        }),
        ("get", f"{BASE}/tenants/{tid_b}/pack-overrides/upgrade-compat?pack_id=TEST&to_version=1.0.0", None),
        ("post", f"{BASE}/pack-overrides/{override_id}/approve", {"approve": True}),
        ("post", f"{BASE}/pack-overrides/{override_id}/rollback", None),
        ("get", f"{BASE}/tenants/{tid_b}/data-requests", None),
        ("post", f"{BASE}/tenants/{tid_b}/data-requests", {
            "request_type": "access", "subject_ref": "SUBJ-X",
        }),
        ("post", f"{BASE}/tenants/{tid_b}/backup", None),
        ("get", f"{BASE}/tenants/{tid_b}/agent-runs", None),
        ("get", f"{BASE}/tenants/{tid_b}/insights", None),
        ("get", f"{BASE}/audit-logs?tenant_id={tid_b}", None),
    ]
    for username in ("owner-con-a", "admin-con-a"):
        with TestClient(app) as console:
            _console_login(console, username)
            for method, path, body in cross_cases:
                resp = getattr(console, method)(path, json=body) if body is not None \
                    else getattr(console, method)(path)
                assert resp.status_code == 403, (username, method, path, resp.status_code, resp.text)
                assert resp.json()["code"] == ErrorCode.FORBIDDEN
                assert "con-b" not in resp.text
            tenants_resp = console.get(f"{BASE}/tenants")
            assert tenants_resp.status_code == 200
            assert [t["id"] for t in tenants_resp.json()["data"]] == [tid_a]
            assert "con-b" not in tenants_resp.text
            assert console.get(f"{BASE}/tenants/{tid_a}").status_code == 200
            assert console.get(f"{BASE}/tenants/{tid_a}/pack-overrides").status_code == 200
            assert console.get(f"{BASE}/tenants/{tid_a}/data-requests").status_code == 200

    with TestClient(app) as owner_b:
        _console_login(owner_b, "owner-con-b")
        assert owner_b.get(f"{BASE}/tenants/{tid_b}").status_code == 200
        assert owner_b.get(f"{BASE}/tenants/{tid_b}/pack-overrides").status_code == 200
        assert owner_b.get(f"{BASE}/tenants/{tid_b}/data-requests").status_code == 200
        assert owner_b.get(f"{BASE}/tenants/{tid_a}").status_code == 403
        assert owner_b.get(f"{BASE}/tenants/{tid_a}/pack-overrides").status_code == 403
