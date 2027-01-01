"""P9-ARCH-01: impersonation, hosted token revocation/replay and cross-tenant audit matrix."""
from __future__ import annotations
import base64, hashlib, hmac, json, time
from datetime import timedelta
import pytest
from fastapi.testclient import TestClient
from app.adapters.registry import reset_adapters
from app.config import Settings
from app.db import utcnow
from app.errors import ErrorCode
from app.main import create_app
from app.models import (ConsoleUser, HostedFormNonce, HostedTokenRevocation, ImpersonationGrant,
                        PackOperationRecord, RuntimeAuditLog)
from app.security import hash_password
from app.v1.agents.providers import MockProvider
from app.v1.hosted_forms import decode_form_token
from app.v1.hosted_security import purge_expired_nonces, purge_expired_revocations
from app.v1.impersonation import IMPERSONATION_COOKIE
from test_hosted_approvals import _seed_approval
from test_hosted_messages import _auth, _outbox_row, _seed, _setup, _token
BASE = "/admin/api/v1"
SEC = f"{BASE}/security"
@pytest.fixture
def settings(tmp_path):
    return Settings(
        database_url=f"sqlite:///{tmp_path}/arch_security.db", adapter_mode="memory",
        secret_key="arch-security-secret", bootstrap_admin_username="admin",
        bootstrap_admin_password="AdminPass123", app_env="test",
    )
@pytest.fixture
def app(settings, tmp_path):
    reset_adapters()
    application = create_app(settings)
    application.state.snapshot_dir = tmp_path / "snapshots"
    application.state.llm_provider = MockProvider(['{"summary": "ok", "citations": []}'])
    return application
@pytest.fixture
def client(app):
    with TestClient(app) as c:
        yield c
def _add_user(app, username, role, tenant_id=None, password="UserPass123"):
    with app.state.session_factory() as db:
        row = ConsoleUser(tenant_id=tenant_id, username=username, name=username, role=role,
                          password_hash=hash_password(password), must_change_password=False,
                          status="active")
        db.add(row); db.commit(); return row.id
def _login(c, username="admin", password=None):
    password = password or ("AdminPass123" if username == "admin" else "UserPass123")
    resp = c.post(f"{BASE}/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
def _audit(app, action=None, result=None):
    with app.state.session_factory() as db:
        q = db.query(RuntimeAuditLog)
        if action:
            q = q.filter(RuntimeAuditLog.action == action)
        if result:
            q = q.filter(RuntimeAuditLog.result == result)
        return [{"id": row.id, "tenant_id": row.tenant_id, "actor_type": row.actor_type,
                 "actor_id": row.actor_id, "action": row.action, "object_type": row.object_type,
                 "object_id": row.object_id, "result": row.result, "reason": row.reason,
                 "after": row.after_json, "request_id": row.request_id}
                for row in q.order_by(RuntimeAuditLog.id.asc()).all()]
def _blob(app):
    return json.dumps(_audit(app), default=str, ensure_ascii=False)
def _legacy_token(secret, tenant):
    now = int(time.time())
    body = {"tenant_id": tenant["id"], "tenant_code": tenant["tenant_code"],
            "user_id": "u1", "roles": ["R1"], "iat": now, "exp": now + 3600}
    enc = base64.urlsafe_b64encode(json.dumps(body, separators=(",", ":"), sort_keys=True).encode()).rstrip(b"=").decode()
    sig = base64.urlsafe_b64encode(hmac.new(secret.encode(), enc.encode("ascii"), hashlib.sha256).digest()).rstrip(b"=").decode()
    return f"{enc}.{sig}"
def test_impersonation_lifecycle_audit_and_target_identity(app, client, tmp_path):
    tenants = _setup(client, tmp_path, "acme", "beta")
    acme, beta = tenants["acme"], tenants["beta"]
    tid_a, tid_b = acme["id"], beta["id"]
    owner_id = _add_user(app, "owner-acme", "tenant_owner", tid_a)
    admin_id = client.get(f"{BASE}/auth/me").json()["data"]["id"]
    for body in ({"target_user_id": owner_id}, {"target_user_id": owner_id, "reason": "   "},
                 {"target_user_id": owner_id, "reason": "x", "ttl_seconds": 0},
                 {"target_user_id": owner_id, "reason": "x", "ttl_seconds": 3601}):
        assert client.post(f"{SEC}/impersonation-grants", json=body).status_code == 422
    for body in ({"target_user_id": admin_id, "reason": "x"},
                 {"target_username": "admin", "reason": "x"}):
        resp = client.post(f"{SEC}/impersonation-grants", json=body)
        assert resp.status_code == 403 and "forbidden" in resp.json()["message"]
    assert client.post(f"{SEC}/impersonation-grants", json={
        "target_username": "ghost", "reason": "x"}).status_code == 404
    with TestClient(app) as owner:
        _login(owner, "owner-acme")
        assert owner.post(f"{SEC}/impersonation-grants", json={
            "target_user_id": owner_id, "reason": "x"}).status_code == 403
        assert owner.get(f"{SEC}/impersonation-grants").status_code == 403
    created = client.post(f"{SEC}/impersonation-grants", json={
        "target_username": "owner-acme", "reason": "排查工单", "ttl_seconds": 600})
    assert created.status_code == 200, created.text
    grant = created.json()["data"]
    gid, token = grant["grant_id"], grant["token"]
    assert grant["status"] == "active" and grant["target_user_id"] == owner_id
    assert grant["reason"] == "排查工单" and grant["expires_at"]
    with app.state.session_factory() as db:
        row = db.query(ImpersonationGrant).filter_by(grant_id=gid).one()
        assert row.status == "active" and token not in row.token_hash and row.token_hash != token
    listed = client.get(f"{SEC}/impersonation-grants")
    assert listed.status_code == 200 and any(i["grant_id"] == gid for i in listed.json()["data"]["items"])
    assert token not in listed.text and "token_hash" not in listed.text
    assert client.post(f"{SEC}/impersonation-grants/{gid}/start",
                       json={"token": "wrong-token"}).status_code == 401
    _add_user(app, "sec-admin", "platform_admin")
    with TestClient(app) as other:
        _login(other, "sec-admin")
        assert other.post(f"{SEC}/impersonation-grants/{gid}/start",
                          json={"token": token}).status_code == 401
    started = client.post(f"{SEC}/impersonation-grants/{gid}/start", json={"token": token})
    assert started.status_code == 200 and started.json()["data"]["started"] is True
    assert client.cookies.get(IMPERSONATION_COOKIE) == token
    me = client.get(f"{BASE}/auth/me"); assert me.status_code == 200; me_data = me.json()["data"]
    assert me_data["username"] == "owner-acme" and me_data["impersonated"] is True
    expected_imp = {
        "grant_id": gid, "operator_id": admin_id, "operator_username": "admin",
        "target_user_id": owner_id, "target_username": "owner-acme"}
    assert me_data["impersonation"] == expected_imp
    assert client.get(f"{BASE}/tenants/{tid_a}").status_code == 200
    assert client.get(f"{BASE}/tenants/{tid_b}").status_code == 403
    override = client.post(f"{BASE}/tenants/{tid_a}/pack-overrides", json={
        "pack_id": "TEST", "override_type": "add_field", "target_ref": "test_project",
        "override_json": {"field": {"key": "imp_note", "label": "模拟备注", "type": "string"}}})
    assert override.status_code == 200, override.text
    audit_row = _audit(app, action="tenant.pack_override.submit")[-1]
    assert audit_row["actor_id"] == "owner-acme" and audit_row["after"]["impersonation"] == expected_imp
    assert client.post(f"{SEC}/impersonation-grants", json={
        "target_user_id": owner_id, "reason": "x"}).status_code == 403
    for action in ("impersonation.grant", "impersonation.start", "impersonation.use"):
        assert _audit(app, action=action), action
    use_row = _audit(app, action="impersonation.use")[-1]
    assert use_row["actor_id"] == "admin" and use_row["object_type"] == "console_user"
    assert use_row["object_id"] == str(owner_id) and use_row["tenant_id"] == tid_a
    assert use_row["after"]["grant_id"] == gid and use_row["after"]["operator_username"] == "admin"
    assert use_row["after"]["target_username"] == "owner-acme" and token not in _blob(app)
    stop = client.post(f"{SEC}/impersonation/stop")
    assert stop.status_code == 200 and stop.json()["data"]["stopped"] is True
    assert stop.json()["data"]["grant_id"] == gid and client.cookies.get(IMPERSONATION_COOKIE) is None
    assert client.get(f"{BASE}/auth/me").json()["data"]["username"] == "admin"; assert _audit(app, action="impersonation.stop")
    assert client.post(f"{SEC}/impersonation-grants/{gid}/start",
                       json={"token": token}).status_code == 401
    assert any(r["reason"] == "grant_stopped"
               for r in _audit(app, action="impersonation.denied", result="denied"))
    assert client.get(f"{BASE}/auth/me", cookies={IMPERSONATION_COOKIE: token}).status_code == 401
    assert client.post(f"{SEC}/impersonation/stop").status_code == 401
def test_impersonation_expiry_and_revoke_invalidate_immediately(app, client, tmp_path):
    tenants = _setup(client, tmp_path, "acme")
    tid = tenants["acme"]["id"]
    owner_id = _add_user(app, "owner-acme", "tenant_owner", tid)
    _add_user(app, "sec-admin", "platform_admin")
    def new_grant():
        resp = client.post(f"{SEC}/impersonation-grants", json={
            "target_user_id": owner_id, "reason": "排查", "ttl_seconds": 60})
        assert resp.status_code == 200, resp.text
        return resp.json()["data"]
    first = new_grant(); gid1, token1 = first["grant_id"], first["token"]
    assert client.post(f"{SEC}/impersonation-grants/{gid1}/start",
                       json={"token": token1}).status_code == 200
    assert client.get(f"{BASE}/auth/me").json()["data"]["username"] == "owner-acme"
    with app.state.session_factory() as db:
        db.query(ImpersonationGrant).filter_by(grant_id=gid1).one().expires_at = \
            utcnow() - timedelta(seconds=5)
        db.commit()
    assert client.get(f"{BASE}/auth/me").status_code == 401
    with app.state.session_factory() as db:
        assert db.query(ImpersonationGrant).filter_by(grant_id=gid1).one().status == "expired"
    assert any(r["reason"] == "ttl_expired" for r in _audit(app, action="impersonation.expire"))
    stop = client.post(f"{SEC}/impersonation/stop")
    assert stop.status_code == 200 and stop.json()["data"]["status"] == "expired"
    assert stop.json()["data"]["stopped"] is False and client.cookies.get(IMPERSONATION_COOKIE) is None
    assert client.get(f"{BASE}/auth/me").json()["data"]["username"] == "admin"
    listed = client.get(f"{SEC}/impersonation-grants", params={"status": "expired"})
    assert any(i["grant_id"] == gid1 for i in listed.json()["data"]["items"])
    second = new_grant(); gid2, token2 = second["grant_id"], second["token"]
    with app.state.session_factory() as db:
        db.query(ImpersonationGrant).filter_by(grant_id=gid2).one().expires_at = \
            utcnow() - timedelta(seconds=1)
        db.commit()
    assert client.post(f"{SEC}/impersonation-grants/{gid2}/start",
                       json={"token": token2}).status_code == 401
    with app.state.session_factory() as db:
        assert db.query(ImpersonationGrant).filter_by(grant_id=gid2).one().status == "expired"
    assert any(r["reason"] == "grant_expired"
               for r in _audit(app, action="impersonation.denied", result="denied"))
    third = new_grant(); gid3, token3 = third["grant_id"], third["token"]
    assert client.post(f"{SEC}/impersonation-grants/{gid3}/start",
                       json={"token": token3}).status_code == 200
    assert client.get(f"{BASE}/auth/me").json()["data"]["username"] == "owner-acme"
    with TestClient(app) as admin2:
        _login(admin2, "sec-admin")
        revoked = admin2.post(f"{SEC}/impersonation-grants/{gid3}/revoke", json={"reason": "立即撤销"})
        assert revoked.status_code == 200 and revoked.json()["data"]["status"] == "revoked"
        assert revoked.json()["data"]["revoked_at"]
        again = admin2.post(f"{SEC}/impersonation-grants/{gid3}/revoke", json={"reason": "再次"})
        assert again.json()["data"]["status"] == "revoked"
        assert admin2.post(f"{SEC}/impersonation-grants/nope/revoke").status_code == 404
        assert client.get(f"{BASE}/auth/me").status_code == 401
        assert any(r["reason"] == "grant_revoked"
                   for r in _audit(app, action="impersonation.denied", result="denied"))
        revoke_row = _audit(app, action="impersonation.revoke")[-1]
        assert revoke_row["actor_id"] == "sec-admin" and revoke_row["reason"] == "立即撤销"
        assert "token" not in (revoke_row["after"] or {}); client.cookies.delete(IMPERSONATION_COOKIE)
        gid4 = new_grant()["grant_id"]
        with app.state.session_factory() as db:
            db.query(ImpersonationGrant).filter_by(grant_id=gid4).one().expires_at = \
                utcnow() - timedelta(seconds=1)
            db.commit()
        expired_revoke = admin2.post(f"{SEC}/impersonation-grants/{gid4}/revoke",
                                     json={"reason": "已过期"})
        assert expired_revoke.status_code == 200
        assert expired_revoke.json()["data"]["status"] == "expired"
    blob = _blob(app)
    assert token1 not in blob and token2 not in blob and token3 not in blob
def test_hosted_token_jti_revocation_expiry_and_cleanup(app, client, settings, tmp_path):
    tenants = _setup(client, tmp_path, "acme", "beta")
    acme = tenants["acme"]
    token = _token(settings, acme, user_id="u1", roles=("R1",))
    claims = decode_form_token(settings.secret_key, token)
    assert claims["jti"] and claims["iat"] and claims["exp"]
    other = _token(settings, acme, user_id="u1", roles=("R1",))
    assert decode_form_token(settings.secret_key, other)["jti"] != claims["jti"]
    assert client.get("/api/v1/forms/F1/schema", headers=_auth(token)).status_code == 200
    _add_user(app, "owner-acme", "tenant_owner", acme["id"])
    with TestClient(app) as owner:
        _login(owner, "owner-acme")
        assert owner.post(f"{SEC}/hosted-tokens/revoke", json={
            "jti": claims["jti"], "reason": "x"}).status_code == 403
        assert owner.get(f"{SEC}/hosted-tokens/revocations").status_code == 403
    for body in ({"reason": "x"}, {"jti": "other", "token": token, "reason": "x"},
                 {"token": "not-a-token", "reason": "x"},
                 {"jti": claims["jti"], "reason": "   "}):
        assert client.post(f"{SEC}/hosted-tokens/revoke", json=body).status_code == 422
    revoked = client.post(f"{SEC}/hosted-tokens/revoke", json={
        "jti": claims["jti"], "reason": "泄露处置"})
    assert revoked.status_code == 200, revoked.text
    rev = revoked.json()["data"]
    assert rev["jti"] == claims["jti"] and rev["created"] is True
    assert rev["reason"] == "泄露处置" and rev["revoked_by"] == "admin"
    assert "token_hash" not in revoked.text and token not in revoked.text
    repeated = client.post(f"{SEC}/hosted-tokens/revoke", json={"jti": claims["jti"], "reason": "再次"})
    assert repeated.json()["data"]["created"] is False and repeated.json()["data"]["id"] == rev["id"]
    listing = client.get(f"{SEC}/hosted-tokens/revocations")
    assert any(i["jti"] == claims["jti"] for i in listing.json()["data"]["items"])
    assert "token_hash" not in listing.text and token not in listing.text
    _seed_approval(acme, "PO-REV", title="撤销审批")
    checks = [
        ("get", "/api/v1/forms/F1/schema", None),
        ("post", "/api/v1/forms/F1/submit", {"data": {"test_no": "REV-1"}}),
        ("get", "/api/v1/notifications", None),
        ("get", "/api/v1/approvals/test_project/PO-REV", None),
    ]
    for method, path, body in checks:
        kwargs = {"headers": _auth(token)}
        if body is not None:
            kwargs["json"] = body
        resp = getattr(client, method)(path, **kwargs)
        assert resp.status_code == 401, (path, resp.text)
        assert resp.json()["code"] == ErrorCode.UNAUTHORIZED and "revoked" in resp.json()["message"]
    page = client.get("/f/acme/F1", headers=_auth(token))
    assert page.status_code == 401 and "撤销" in page.text
    assert client.get("/messages/acme", headers=_auth(token)).status_code == 401
    rejects = _audit(app, action="hosted_token.rejected", result="denied")
    assert len(rejects) >= len(checks) + 2
    first = rejects[0]
    assert first["reason"] == "revoked" and first["actor_type"] == "hosted_user"
    assert first["actor_id"] == "u1" and first["tenant_id"] == acme["id"]
    assert first["object_id"] == claims["jti"] and first["after"]["revocation_id"] == rev["id"]
    assert first["after"]["revoked_by"] == "admin"
    audit_revoke = _audit(app, action="hosted_token.revoke")[-1]
    assert audit_revoke["actor_id"] == "admin" and audit_revoke["object_id"] == claims["jti"]
    assert token not in _blob(app)
    legacy = _legacy_token(settings.secret_key, acme)
    assert client.get("/api/v1/forms/F1/schema", headers=_auth(legacy)).status_code == 200
    legacy_revoke = client.post(f"{SEC}/hosted-tokens/revoke", json={"token": legacy, "reason": "旧令牌"})
    assert legacy_revoke.status_code == 200 and legacy_revoke.json()["data"]["jti"] is None
    assert legacy_revoke.json()["data"]["token_revoked"] is True
    assert _audit(app, action="hosted_token.revoke")[-1]["tenant_id"] == acme["id"]
    assert client.get("/api/v1/forms/F1/schema", headers=_auth(legacy)).status_code == 401
    assert legacy not in _blob(app)
    expired = _token(settings, acme, user_id="u1", roles=("R1",), ttl=-5)
    exp_resp = client.get("/api/v1/forms/F1/schema", headers=_auth(expired))
    assert exp_resp.status_code == 401 and "expired" in exp_resp.json()["message"]
    expired_rows = [r for r in _audit(app, action="hosted_token.rejected", result="denied")
                    if r["reason"] == "expired"]
    assert expired_rows and expired_rows[-1]["after"]["jti"] == \
        decode_form_token(settings.secret_key, expired, check_expiry=False)["jti"]
    assert expired not in _blob(app)
    with app.state.session_factory() as db:
        db.add_all([
            HostedTokenRevocation(jti="old-jti", tenant_id=acme["id"], reason="old",
                                  revoked_by="admin", expires_at=utcnow() - timedelta(seconds=10)),
            HostedTokenRevocation(jti="future-jti", tenant_id=acme["id"], reason="future",
                                  revoked_by="admin", expires_at=utcnow() + timedelta(hours=1)),
            HostedTokenRevocation(jti="keep-jti", tenant_id=acme["id"], reason="keep",
                                  revoked_by="admin", expires_at=None)])
        db.commit()
        assert purge_expired_revocations(db) == 1
        remaining = {row.jti for row in db.query(HostedTokenRevocation).all()}
    assert "old-jti" not in remaining and "future-jti" in remaining and "keep-jti" in remaining
def test_hosted_form_nonce_replay_and_idempotency(app, client, settings, tmp_path):
    acme = _setup(client, tmp_path, "acme")["acme"]
    token = _token(settings, acme, user_id="u1", roles=("R1",))
    u2 = _token(settings, acme, user_id="u2", roles=("R1",))
    submit_url = "/api/v1/forms/F1/submit"
    def lookup(tok):
        return client.get("/api/v1/lookup/test_project", headers=_auth(tok)).json()["data"]["total"]
    first = client.post(submit_url, headers=_auth(token, **{"X-Form-Nonce": "n-1"}),
                        json={"data": {"test_no": "NP-1", "title": "one"}})
    assert first.status_code == 200, first.text
    rid = first.json()["data"]["record"]["record_id"]
    replay = client.post(submit_url, headers=_auth(token, **{"X-Form-Nonce": "n-1"}),
                         json={"data": {"test_no": "NP-2", "title": "two"}})
    assert replay.status_code == 409 and replay.json()["code"] == ErrorCode.IDEMPOTENCY_CONFLICT
    replays = _audit(app, action="form.nonce_replay", result="denied")
    assert len(replays) == 1 and replays[0]["after"]["nonce"] == "n-1"
    assert replays[0]["actor_id"] == "u1" and replays[0]["actor_type"] == "hosted_user"
    assert replays[0]["tenant_id"] == acme["id"] and replays[0]["reason"] == "nonce_replayed"
    assert lookup(token) == 1
    body = {"data": {"test_no": "NP-2"}, "nonce": "body-1"}
    assert client.post(submit_url, headers=_auth(token), json=body).status_code == 200
    assert client.post(submit_url, headers=_auth(token), json=body).status_code == 409
    assert client.post(submit_url, headers=_auth(u2, **{"X-Form-Nonce": "n-1"}),
                       json={"data": {"test_no": "NP-3"}}).status_code == 200
    too_long = client.post(submit_url, headers=_auth(token, **{"X-Form-Nonce": "x" * 129}),
                           json={"data": {"test_no": "NP-BAD"}})
    assert too_long.status_code == 422 and too_long.json()["code"] == ErrorCode.VALIDATION_ERROR
    for no in ("NP-4", "NP-5"):
        assert client.post(submit_url, headers=_auth(token),
                           json={"data": {"test_no": no}}).status_code == 200
    idem_headers = _auth(token, **{"Idempotency-Key": "arch-idem-1"})
    idem = {"data": {"test_no": "NP-ID", "title": "idem"}}
    idem_first = client.post(submit_url, headers=idem_headers, json=idem)
    idem_second = client.post(submit_url, headers=idem_headers, json=idem)
    assert idem_first.status_code == 200 and idem_second.status_code == 200
    assert idem_first.json()["data"]["record"]["record_id"] == \
        idem_second.json()["data"]["record"]["record_id"]
    assert lookup(token) == 6
    action_url = "/api/v1/forms/F1/actions/complete"
    action_headers = _auth(token, **{"X-Form-Nonce": "act-1"})
    done = client.post(action_url, headers=action_headers, json={"record_id": rid})
    assert done.status_code == 200 and done.json()["data"]["record"]["status"] == "done"
    assert client.post(action_url, headers=action_headers, json={"record_id": rid}).status_code == 409
    assert len(_audit(app, action="form.nonce_replay", result="denied")) == 3
    with app.state.session_factory() as db:
        now = utcnow()
        db.add_all([
            HostedFormNonce(tenant_id=acme["id"], tenant_code="acme", user_id="u1",
                            nonce="old-nonce", expires_at=now - timedelta(seconds=1)),
            HostedFormNonce(tenant_id=acme["id"], tenant_code="acme", user_id="u1",
                            nonce="new-nonce", expires_at=now + timedelta(hours=1))])
        db.commit()
        assert purge_expired_nonces(db) == 1
        left = {row.nonce for row in db.query(HostedFormNonce).all()}
    assert "old-nonce" not in left and "new-nonce" in left and "n-1" in left
def test_console_admin_cross_tenant_matrix_with_audit(app, client, tmp_path):
    tenants = _setup(client, tmp_path, "acme", "beta")
    acme, beta = tenants["acme"], tenants["beta"]
    tid_a, tid_b = acme["id"], beta["id"]
    _add_user(app, "owner-acme", "tenant_owner", tid_a)
    _add_user(app, "admin-acme", "tenant_admin", tid_a)
    _add_user(app, "owner-beta", "tenant_owner", tid_b)
    override = client.post(f"{BASE}/tenants/{tid_b}/pack-overrides", json={
        "pack_id": "TEST", "override_type": "add_field", "target_ref": "test_project",
        "override_json": {"field": {"key": "beta_secret_field", "label": "BetaSecret", "type": "string"}},
    })
    assert override.status_code == 200, override.text
    override_id = override.json()["data"]["id"]
    backup = client.post(f"{BASE}/tenants/{tid_b}/backup")
    assert backup.status_code == 200, backup.text
    snapshot_id = backup.json()["data"]["snapshot_id"]
    with app.state.session_factory() as db:
        op_id = db.query(PackOperationRecord).filter_by(tenant_id=tid_b).order_by(
            PackOperationRecord.id.desc()).first().id
    tb = f"{BASE}/tenants/{tid_b}"
    cases = [
        ("get", tb, None), ("put", f"{tb}/pack-params", {"params": {"x": 1}}),
        ("get", f"{tb}/pack-overrides", None),
        ("get", f"{tb}/pack-overrides/upgrade-compat?pack_id=TEST&to_version=1.0.0", None),
        ("post", f"{BASE}/pack-overrides/{override_id}/approve", {"approve": True}),
        ("post", f"{BASE}/pack-overrides/{override_id}/rollback", None),
        ("get", f"{BASE}/pack-operations/{op_id}", None), ("get", f"{BASE}/pack-operations/{op_id}/health", None),
        ("get", f"{tb}/data-requests", None),
        ("post", f"{tb}/data-requests", {"request_type": "access", "subject_ref": "SUBJ-X"}),
        ("post", f"{tb}/backup", None), ("get", f"{BASE}/snapshots/{snapshot_id}/verify", None),
        ("get", f"{tb}/notification-channels/health", None), ("get", f"{tb}/notification-outbox", None),
        ("get", f"{tb}/automations", None), ("get", f"{tb}/agent-runs", None), ("get", f"{tb}/insights", None),
        ("get", f"{BASE}/audit-logs?tenant_id={tid_b}", None), ("get", f"{BASE}/jobs?tenant_id={tid_b}", None),
        ("get", f"{BASE}/audit-logs/export?tenant_id={tid_b}", None),
        ("get", f"{BASE}/compliance/report?tenant_id={tid_b}", None),
    ]
    mismatch = f"{BASE}/tenants/{tid_a}/backup/{snapshot_id}/restore-dry-run"
    for username in ("owner-acme", "admin-acme"):
        with TestClient(app) as console:
            _login(console, username)
            texts = []
            for method, path, body in cases:
                resp = getattr(console, method)(path, json=body) if body is not None \
                    else getattr(console, method)(path)
                assert resp.status_code == 403, (username, method, path, resp.status_code, resp.text)
                assert resp.json()["code"] == ErrorCode.FORBIDDEN
                texts.append(resp.text)
            resp = console.post(mismatch)
            assert resp.status_code == 403 and resp.json()["code"] == ErrorCode.FORBIDDEN
            texts.append(resp.text)
            for page_path in ("/console/channels", "/console/automations"):
                page = console.get(page_path, params={"tenant_id": tid_b}, follow_redirects=False)
                assert page.status_code == 303 and "error=" in page.headers["location"]
                texts.append(page.text)
            assert all("BetaSecret" not in text and "beta_secret_field" not in text for text in texts)
            assert console.get(f"{BASE}/tenants/{tid_a}").status_code == 200
            assert console.get(f"{BASE}/tenants/{tid_b}").status_code == 403
            denied = [r for r in _audit(app) if r["actor_id"] == username and r["result"] == "denied"]
            pairs = {(r["action"], r["reason"]) for r in denied}
            assert ("tenant.access_denied", "cross_tenant_forbidden") in pairs
            assert ("backup.snapshot_denied", "snapshot_tenant_mismatch") in pairs
            assert all(r["tenant_id"] is not None for r in denied)
            assert len(denied) >= len(cases) + 3, (username, len(denied))
            mismatch_rows = [r for r in denied if r["action"] == "backup.snapshot_denied"]
            assert mismatch_rows[-1]["object_id"] == str(snapshot_id)
            assert mismatch_rows[-1]["after"]["snapshot_tenant_id"] == tid_b
            assert mismatch_rows[-1]["after"]["requested_tenant_id"] == tid_a
            page_rows = [r for r in denied if (r["after"] or {}).get("path") in (
                "/console/channels", "/console/automations")]
            assert len(page_rows) >= 2
def test_hosted_cross_tenant_denials_are_audited(app, client, settings, tmp_path):
    tenants = _setup(client, tmp_path, "acme", "beta")
    acme, beta = tenants["acme"], tenants["beta"]
    _seed(acme, "base_notification_outbox", [_outbox_row("u1", "ACME-ONLY", dedupe="a-1")])
    _seed(beta, "base_notification_outbox", [_outbox_row("u1", "BETA-ONLY", dedupe="b-1")])
    _seed_approval(acme, "PO-A", title="Acme审批机密")
    _seed_approval(beta, "PO-B", title="Beta审批机密")
    token_a = _token(settings, acme, user_id="u003", roles=("R1", "inspector"))
    token_b = _token(settings, beta, user_id="u003", roles=("R1", "inspector"))
    outsider = _token(settings, acme, user_id="u999", roles=("R1",))
    forged = _token(settings, acme, user_id="u003", roles=("R1", "inspector"), tenant_code="beta")
    texts = []
    cross = client.get("/api/v1/notifications", headers=_auth(token_a), params={"tenant_code": "beta"})
    assert cross.status_code == 403 and "BETA-ONLY" not in cross.text; texts.append(cross.text)
    forged_resp = client.get("/api/v1/notifications", headers=_auth(forged))
    assert forged_resp.status_code == 403; texts.append(forged_resp.text)
    msg_page = client.get("/messages/beta", headers=_auth(token_a))
    assert msg_page.status_code == 403 and "BETA-ONLY" not in msg_page.text
    texts.append(msg_page.text)
    assert client.get("/f/beta/F1", headers=_auth(token_a)).status_code == 403
    submit = client.post("/api/v1/forms/F1/submit", headers=_auth(token_a), json={
        "tenant_code": "beta", "data": {"test_no": "EVIL-1", "title": "evil"}})
    assert submit.status_code == 403; texts.append(submit.text)
    assert client.get("/api/v1/lookup/test_project", headers=_auth(token_b),
                      params={"q": "EVIL-1"}).json()["data"]["total"] == 0
    approval_url = "/api/v1/approvals/test_project/PO-A"
    denied_view = client.get(approval_url, headers=_auth(outsider))
    assert denied_view.status_code == 403 and "Acme审批机密" not in denied_view.text
    texts.append(denied_view.text)
    assert client.post(f"{approval_url}/approve", headers=_auth(outsider), json={}).status_code == 403
    cross_action = client.post(f"{approval_url}/approve", headers=_auth(token_b), json={})
    assert cross_action.status_code == 404 and "Acme审批机密" not in cross_action.text
    texts.append(cross_action.text)
    assert client.post("/api/v1/qa/ask", headers=_auth(token_a),
                       json={"question": "hi", "tenant_code": "beta"}).status_code == 403
    assert all("Acme审批机密" not in text and "BETA-ONLY" not in text for text in texts)
    by_action = {}
    for row in _audit(app, result="denied"):
        by_action.setdefault(row["action"], []).append(row)
    def find(action, **fields):
        m = [r for r in by_action.get(action, []) if all(
            (r["after"] or {}).get(k) == v for k, v in fields.items())]
        assert m, (action, fields); return m[-1]
    qm = find("tenant.access_denied", requested_tenant_code="beta", path="/api/v1/notifications")
    assert qm["actor_id"] == "u003" and qm["actor_type"] == "hosted_user"
    assert qm["tenant_id"] == acme["id"] and qm["object_id"] == "beta"
    forged_rows = [r for r in by_action.get("tenant.access_denied", [])
                   if r["reason"] == "token_tenant_mismatch" and r["actor_id"] == "u003"]
    assert forged_rows and forged_rows[-1]["tenant_id"] == beta["id"]
    assert forged_rows[-1]["after"]["token_tenant_id"] == acme["id"]
    assert find("tenant.access_denied", requested_tenant_code="beta",
                path="/messages/beta")["object_id"] == "beta"
    assert find("tenant.access_denied", requested_tenant_code="beta",
                path="/f/beta/F1")["after"]["form_code"] == "F1"
    submit_row = find("tenant.access_denied", requested_tenant_code="beta",
                      path="/api/v1/forms/F1/submit")
    assert submit_row["actor_id"] == "u003" and submit_row["tenant_id"] == acme["id"]
    view_row = find("approval.access_denied", business_id="PO-A")
    assert view_row["actor_id"] == "u999" and view_row["tenant_id"] == acme["id"]
    assert view_row["reason"] == "not_participant"
    assert (view_row["after"] or {})["path"] == approval_url
    action_rows = by_action.get("approval.action_denied", [])
    assert any(r["actor_id"] == "u999" and r["reason"] == "not_allowed"
               and r["after"]["approval_action"] == "approve" for r in action_rows)
    assert any(r["actor_id"] == "u003" and r["reason"] == "not_found"
               and r["tenant_id"] == beta["id"] for r in action_rows)
    qa_row = find("tenant.access_denied", requested_tenant_code="beta", path="/api/v1/qa/ask")
    assert qa_row["actor_id"] == "u003" and qa_row["tenant_id"] == acme["id"]
    assert qa_row["after"]["token_tenant_code"] == "acme"


def test_impersonation_cannot_manage_target_mfa(app, client, tmp_path):
    tenants = _setup(client, tmp_path, "acme")
    acme = tenants["acme"]
    owner_id = _add_user(app, "owner-mfa", "tenant_owner", acme["id"])
    created = client.post(f"{SEC}/impersonation-grants", json={
        "target_user_id": owner_id, "reason": "排查工单", "ttl_seconds": 600})
    assert created.status_code == 200, created.text
    grant = created.json()["data"]
    started = client.post(f"{SEC}/impersonation-grants/{grant['grant_id']}/start",
                          json={"token": grant["token"]})
    assert started.status_code == 200, started.text
    setup = client.post(f"{BASE}/auth/mfa/setup")
    assert setup.status_code == 403
    assert setup.json()["code"] == "FORBIDDEN"
    enable = client.post(f"{BASE}/auth/mfa/enable", json={"code": "123456"})
    assert enable.status_code == 403
    with app.state.session_factory() as db:
        target = db.get(ConsoleUser, owner_id)
        assert not target.mfa_enabled and not target.mfa_pending_secret
    client.cookies.delete(IMPERSONATION_COOKIE)
    assert client.post(f"{BASE}/auth/mfa/setup").status_code == 200
