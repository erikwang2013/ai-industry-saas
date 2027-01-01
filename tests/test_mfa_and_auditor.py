"""P9-SEC-02: TOTP MFA, recovery codes, auditor read-only role and migration 0009."""
from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
from datetime import timedelta
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

import pytest
from fastapi.testclient import TestClient

from app.adapters.registry import reset_adapters
from app.config import Settings
from app.console_i18n import translate
from app.db import utcnow
from app.errors import ErrorCode
from app.main import create_app
from app.models import (
    ConsoleSession, ConsoleUser, JobRunState, MfaChallenge, MfaRecoveryCode,
    RuntimeAuditLog, SchedulerTask, Tenant,
)
from app.security import (
    as_utc, build_otpauth_uri, decode_totp_secret, generate_recovery_codes,
    generate_totp_secret, hash_password, hash_recovery_code, hash_token,
    normalize_recovery_code, totp_code, totp_time_step, verify_recovery_code,
    verify_totp, verify_totp_step,
)
from app.v1.console_admin import CONSOLE_ROLE_LABELS

BASE = "/admin/api/v1"
ORIGIN = {"Origin": "http://testserver"}
ROOT = Path(__file__).resolve().parents[1]
RECOVERY_RE = re.compile(r"\b[A-Z2-9]{5}-[A-Z2-9]{5}\b")


@pytest.fixture
def settings(tmp_path):
    return Settings(
        database_url=f"sqlite:///{tmp_path}/mfa_auditor.db",
        adapter_mode="memory",
        secret_key="mfa-auditor-secret",
        bootstrap_admin_username="admin",
        bootstrap_admin_password="AdminPass123",
        app_env="test",
        rate_limit_enabled=False,
        control_plane_backup_dir=str(tmp_path / "backups"),
        snapshot_dir=str(tmp_path / "snapshots"),
    )


@pytest.fixture
def app(settings):
    reset_adapters()
    return create_app(settings)


@pytest.fixture
def client(app):
    with TestClient(app) as c:
        yield c


def _api_login(client: TestClient, username="admin", password="AdminPass123"):
    resp = client.post(f"{BASE}/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return resp


def _console_login(client: TestClient, username="admin", password="AdminPass123"):
    resp = client.post(
        "/console/login", data={"username": username, "password": password},
        follow_redirects=False,
    )
    assert resp.status_code == 303, resp.text
    return resp


def _tenant(client: TestClient, code: str) -> dict:
    resp = client.post(f"{BASE}/tenants", json={
        "tenant_code": code, "name": f"租户 {code}", "platform": "dingtalk",
        "platform_tenant_key": f"corp-{code}",
        "owner_username": f"owner-{code}", "owner_password": "OwnerPass123",
        "owner_name": "Owner",
    })
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]


def _create_user(client: TestClient, username: str, role: str, tenant_id=None):
    resp = client.post(f"{BASE}/console-users", json={
        "username": username, "password": "UserPass123", "role": role,
        "tenant_id": tenant_id, "name": username,
    })
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]


def _user_id(app, username: str) -> int:
    with app.state.session_factory() as db:
        return db.query(ConsoleUser).filter_by(username=username).one().id


def _setup_and_enable_mfa(client: TestClient, username="admin", password="AdminPass123"):
    _api_login(client, username, password)
    setup = client.post(f"{BASE}/auth/mfa/setup")
    assert setup.status_code == 200, setup.text
    secret = setup.json()["data"]["secret"]
    enabled = client.post(f"{BASE}/auth/mfa/enable", json={"code": totp_code(secret)})
    assert enabled.status_code == 200, enabled.text
    return secret, enabled.json()["data"]["recovery_codes"]


def _wrong_totp(secret: str) -> str:
    now = utcnow()
    valid = {totp_code(secret, now, step_offset=offset) for offset in (-1, 0, 1)}
    return next(f"{n:06d}" for n in range(1000000) if f"{n:06d}" not in valid)


def _mfa_audit_blob(app) -> str:
    with app.state.session_factory() as db:
        rows = (
            db.query(RuntimeAuditLog)
            .filter(RuntimeAuditLog.action.like("auth.mfa.%"))
            .order_by(RuntimeAuditLog.id.asc()).all()
        )
        return json.dumps([
            (r.action, r.result, r.reason, r.before_json, r.after_json) for r in rows
        ], ensure_ascii=False, default=str)


def _seed_task(app, tenant_id: int) -> int:
    now = utcnow()
    with app.state.session_factory() as db:
        row = SchedulerTask(
            tenant_id=tenant_id, task_type="notification", dedupe_key="aud:failed",
            status="failed", attempts=1, max_attempts=3, alert_flag=True,
            last_error="boom", payload_summary={}, available_at=now, updated_at=now,
        )
        db.add(row)
        db.commit()
        return row.id


def _seed_job(app, tenant_id: int) -> int:
    with app.state.session_factory() as db:
        row = JobRunState(
            tenant_id=tenant_id, job_key="aud:job", run_id="aud-run-1",
            status="failed", retries=1, error="job failed", alert_flag=True,
        )
        db.add(row)
        db.commit()
        return row.id


def test_totp_and_recovery_primitives():
    rfc_secret = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"  # ASCII "12345678901234567890"
    assert totp_code(rfc_secret, 59, digits=8) == "94287082"
    assert totp_code(rfc_secret, 1111111109, digits=8) == "07081804"
    assert totp_code(rfc_secret, 1234567890, digits=8) == "89005924"
    assert totp_time_step(59) == 1
    assert verify_totp_step(rfc_secret, "94287082", now=59, digits=8) == 1

    secret = generate_totp_secret()
    assert len(secret) == 32 and len(decode_totp_secret(secret)) == 20
    now = 1_700_000_040
    for offset in (-1, 0, 1):
        assert verify_totp(secret, totp_code(secret, now, step_offset=offset), now=now)
        assert verify_totp_step(secret, totp_code(secret, now, step_offset=offset), now=now) == (
            totp_time_step(now) + offset
        )
    assert not verify_totp(secret, totp_code(secret, now, step_offset=2), now=now)
    assert not verify_totp(secret, "abc123", now=now)
    with pytest.raises(ValueError):
        decode_totp_secret("not base32!")

    uri = build_otpauth_uri("ABCDEF", "alice", "Acme")
    parsed = urlparse(uri)
    query = parse_qs(parsed.query)
    assert parsed.scheme == "otpauth" and parsed.netloc == "totp"
    assert "alice" in parsed.path and query["secret"] == ["ABCDEF"]
    assert query["issuer"] == ["Acme"] and query["digits"] == ["6"]
    assert query["period"] == ["30"] and query["algorithm"] == ["SHA1"]

    codes = generate_recovery_codes()
    assert len(codes) == 8 and len(set(codes)) == 8
    assert all(re.fullmatch(r"[A-Z2-9]{5}-[A-Z2-9]{5}", code) for code in codes)
    normalized = normalize_recovery_code(codes[0].replace("-", "").lower())
    assert normalize_recovery_code(codes[0]) == normalized
    digest = hash_recovery_code(codes[0])
    assert len(digest) == 64 and codes[0] not in digest
    assert verify_recovery_code(codes[0].replace("-", "").lower(), digest)
    assert verify_recovery_code("WRONG-CODE0", digest) is False


def test_api_mfa_setup_enable_login_challenge_and_replay(app, client):
    _api_login(client)
    status = client.get(f"{BASE}/auth/mfa/status")
    assert status.status_code == 200 and status.json()["data"]["mfa_enabled"] is False
    setup = client.post(f"{BASE}/auth/mfa/setup")
    assert setup.status_code == 200, setup.text
    data = setup.json()["data"]
    secret = data["secret"]
    assert data["otpauth_uri"].startswith("otpauth://totp/")
    assert data["digits"] == 6 and data["period"] == 30
    assert data["status"]["pending"] is True and data["status"]["mfa_enabled"] is False
    assert secret not in _mfa_audit_blob(app)

    bad = client.post(f"{BASE}/auth/mfa/enable", json={"code": "abc"})
    assert bad.status_code == 400 and bad.json()["code"] == ErrorCode.VALIDATION_ERROR
    enabled = client.post(f"{BASE}/auth/mfa/enable", json={"code": totp_code(secret)})
    assert enabled.status_code == 200, enabled.text
    edata = enabled.json()["data"]
    codes = edata["recovery_codes"]
    assert edata["mfa_enabled"] is True and edata["remaining_recovery_codes"] == 8
    assert len(codes) == 8 and "仅显示一次" in edata["recovery_codes_hint"]
    assert client.post(f"{BASE}/auth/mfa/enable", json={"code": totp_code(secret)}).status_code == 409
    assert client.post(f"{BASE}/auth/mfa/setup").status_code == 409

    blob = _mfa_audit_blob(app)
    assert secret not in blob
    assert all(code not in blob for code in codes)
    assert '"recovery_codes_generated": 8' in blob

    with TestClient(app) as other:
        login = _api_login(other)
        ldata = login.json()["data"]
        assert ldata["mfa_required"] is True
        raw = ldata["challenge_token"]
        assert raw == ldata["challenge_id"] and raw
        assert 0 < ldata["expires_in"] <= 300
        assert ldata["methods"] == ["totp", "recovery_code"]
        assert other.cookies.get("aiis_session") is None
        assert other.get(f"{BASE}/auth/me").status_code == 401
        with app.state.session_factory() as db:
            row = db.query(MfaChallenge).one()
            assert row.token_hash == hash_token(raw) and row.token_hash != raw
            assert row.consumed_at is None

        failed = other.post(f"{BASE}/auth/mfa/verify", json={
            "challenge_token": raw, "code": "bad-code",
        })
        assert failed.status_code == 401 and failed.json()["data"]["attempts_remaining"] == 4
        missing = other.post(f"{BASE}/auth/mfa/verify", json={"challenge_token": raw})
        assert missing.status_code == 400 and missing.json()["data"]["attempts_remaining"] == 3

        code_time = utcnow()
        expected_step = totp_time_step(code_time)
        code = totp_code(secret, code_time)
        verified = other.post(f"{BASE}/auth/mfa/verify", json={
            "challenge_id": raw, "totp_code": code,
        })
        assert verified.status_code == 200, verified.text
        vdata = verified.json()["data"]
        assert vdata["mfa_enabled"] is True and other.cookies.get("aiis_session")
        assert "set-cookie" in verified.headers
        assert other.get(f"{BASE}/auth/me").status_code == 200
        with app.state.session_factory() as db:
            assert db.query(MfaChallenge).filter_by(token_hash=hash_token(raw)).one().consumed_at
            user = db.query(ConsoleUser).filter_by(username="admin").one()
            assert user.mfa_last_used_step == expected_step
            # Original API login session from setup + the new MFA-verified session.
            assert db.query(ConsoleSession).filter_by(user_id=user.id).count() == 2

        reused = other.post(f"{BASE}/auth/mfa/verify", json={
            "challenge_token": raw, "code": code,
        })
        assert reused.status_code == 401 and reused.json()["code"] == ErrorCode.UNAUTHORIZED
        with app.state.session_factory() as db:
            failed_row = (
                db.query(RuntimeAuditLog).filter_by(action="auth.mfa.verify", result="failed")
                .order_by(RuntimeAuditLog.id.desc()).first()
            )
            assert failed_row.reason == "challenge_consumed"

    with TestClient(app) as replay_client:
        _api_login(replay_client)
        with app.state.session_factory() as db:
            db.query(ConsoleUser).filter_by(username="admin").one().mfa_last_used_step = 10**12
            db.commit()
        replay = replay_client.post(f"{BASE}/auth/mfa/verify", json={
            "challenge_token": replay_client.post(
                f"{BASE}/auth/login", json={"username": "admin", "password": "AdminPass123"},
            ).json()["data"]["challenge_token"],
            "code": totp_code(secret),
        })
        assert replay.status_code == 401, replay.text
        assert replay_client.cookies.get("aiis_session") is None
        with app.state.session_factory() as db:
            row = (
                db.query(RuntimeAuditLog).filter_by(action="auth.mfa.verify", result="failed")
                .order_by(RuntimeAuditLog.id.desc()).first()
            )
            assert row.reason == "totp_replayed"
            assert db.query(ConsoleSession).count() == 2
    blob = _mfa_audit_blob(app)
    assert secret not in blob and code not in blob
    assert all(c not in blob for c in codes)


def test_api_recovery_codes_and_mfa_management_lifecycle(app, client):
    secret, codes = _setup_and_enable_mfa(client)
    assert client.get(f"{BASE}/auth/mfa/status").json()["data"]["remaining_recovery_codes"] == 8

    with TestClient(app) as rc_client:
        raw = _api_login(rc_client).json()["data"]["challenge_token"]
        ok = rc_client.post(f"{BASE}/auth/mfa/verify", json={
            "challenge_token": raw, "recovery_code": codes[0],
        })
        assert ok.status_code == 200, ok.text
        assert rc_client.get(f"{BASE}/auth/mfa/status").json()["data"][
            "remaining_recovery_codes"
        ] == 7
        raw = _api_login(rc_client).json()["data"]["challenge_token"]
        normalized = codes[1].replace("-", "").lower()
        ok2 = rc_client.post(f"{BASE}/auth/mfa/verify", json={
            "challenge_token": raw, "code": normalized,
        })
        assert ok2.status_code == 200, ok2.text
        raw = _api_login(rc_client).json()["data"]["challenge_token"]
        reused = rc_client.post(f"{BASE}/auth/mfa/verify", json={
            "challenge_token": raw, "recovery_code": codes[0],
        })
        assert reused.status_code == 401
        with app.state.session_factory() as db:
            assert (
                db.query(RuntimeAuditLog).filter_by(action="auth.mfa.verify", result="failed")
                .order_by(RuntimeAuditLog.id.desc()).first().reason
            ) == "invalid_recovery_code"
            row = (
                db.query(MfaRecoveryCode).filter_by(code_hash=hash_recovery_code(codes[0])).one()
            )
            assert row.used_at is not None

    bad_regen = client.post(f"{BASE}/auth/mfa/recovery-codes", json={"password": "wrong-pass"})
    assert bad_regen.status_code == 400
    regen = client.post(f"{BASE}/auth/mfa/recovery-codes", json={
        "password": "AdminPass123", "code": totp_code(secret),
    })
    assert regen.status_code == 200, regen.text
    new_codes = regen.json()["data"]["recovery_codes"]
    assert len(new_codes) == 8 and not set(new_codes) & set(codes)
    assert client.get(f"{BASE}/auth/mfa/status").json()["data"]["remaining_recovery_codes"] == 8
    with TestClient(app) as old_code_client:
        _api_login(old_code_client)
        old = old_code_client.post(f"{BASE}/auth/mfa/verify", json={
            "challenge_token": old_code_client.post(
                f"{BASE}/auth/login", json={"username": "admin", "password": "AdminPass123"},
            ).json()["data"]["challenge_token"],
            "recovery_code": codes[2],
        })
        assert old.status_code == 401
        with app.state.session_factory() as db:
            row = (
                db.query(RuntimeAuditLog).filter_by(action="auth.mfa.verify", result="failed")
                .order_by(RuntimeAuditLog.id.desc()).first()
            )
            assert row.reason == "invalid_recovery_code"

    no_reauth = client.post(f"{BASE}/auth/mfa/disable", json={})
    assert no_reauth.status_code == 400
    wrong_pass = client.post(f"{BASE}/auth/mfa/disable", json={"password": "wrong"})
    assert wrong_pass.status_code == 400
    assert client.get(f"{BASE}/auth/mfa/status").json()["data"]["mfa_enabled"] is True

    rebind = client.post(f"{BASE}/auth/mfa/rebind", json={
        "password": "AdminPass123", "recovery_code": new_codes[0],
    })
    assert rebind.status_code == 200, rebind.text
    rdata = rebind.json()["data"]
    new_secret = rdata["secret"]
    assert rdata["rebind"] is True and new_secret != secret
    assert rdata["status"]["mfa_enabled"] is False and rdata["status"]["pending"] is True
    assert client.post(f"{BASE}/auth/mfa/enable", json={"code": totp_code(secret)}).status_code == 400
    enabled = client.post(f"{BASE}/auth/mfa/enable", json={"code": totp_code(new_secret)})
    assert enabled.status_code == 200, enabled.text
    rebound_codes = enabled.json()["data"]["recovery_codes"]
    with app.state.session_factory() as db:
        user = db.query(ConsoleUser).filter_by(username="admin").one()
        assert user.mfa_enabled is True and user.mfa_secret == new_secret
        assert user.mfa_pending_secret is None

    with TestClient(app) as old_secret_client:
        _api_login(old_secret_client)
        raw = _api_login(old_secret_client).json()["data"]["challenge_token"]
        denied = old_secret_client.post(f"{BASE}/auth/mfa/verify", json={
            "challenge_token": raw, "code": _wrong_totp(new_secret),
        })
        assert denied.status_code == 401

    disabled = client.post(f"{BASE}/auth/mfa/disable", json={
        "password": "AdminPass123", "code": totp_code(new_secret),
    })
    assert disabled.status_code == 200, disabled.text
    ddata = disabled.json()["data"]
    assert ddata["disabled"] is True and ddata["was_enabled"] is True
    assert ddata["mfa_enabled"] is False and ddata["remaining_recovery_codes"] == 0
    with app.state.session_factory() as db:
        user = db.query(ConsoleUser).filter_by(username="admin").one()
        assert user.mfa_enabled is False and user.mfa_secret is None
        assert user.mfa_pending_secret is None and user.mfa_last_used_step is None
        assert db.query(MfaRecoveryCode).count() == 0 and db.query(MfaChallenge).count() == 0
        actions = [
            row.action for row in db.query(RuntimeAuditLog).filter(
                RuntimeAuditLog.action.in_([
                    "auth.mfa.disable", "auth.mfa.rebind", "auth.mfa.recovery_codes",
                ])
            ).filter_by(result="failed").all()
        ]
        assert actions.count("auth.mfa.disable") == 2
        assert "auth.mfa.recovery_codes" in actions

    with TestClient(app) as plain:
        normal = _api_login(plain)
        assert "mfa_required" not in normal.json()["data"] and normal.cookies.get("aiis_session")
    blob = _mfa_audit_blob(app)
    for needle in [secret, new_secret, *codes, *new_codes, *rebound_codes]:
        assert needle not in blob


def test_challenge_expiry_attempt_limit_and_console_mfa_login(app, client):
    secret, codes = _setup_and_enable_mfa(client)

    with TestClient(app) as console:
        page = console.post(
            "/console/login", data={"username": "admin", "password": "AdminPass123"},
            follow_redirects=False,
        )
        assert page.status_code == 200, page.text
        assert "/console/login/mfa" in page.text and 'name="challenge_token"' in page.text
        assert console.cookies.get("aiis_session") is None
        token = re.search(r'name="challenge_token" value="([^"]+)"', page.text).group(1)
        with app.state.session_factory() as db:
            row = db.query(MfaChallenge).filter_by(token_hash=hash_token(token)).one()
            assert row.token_hash != token
        wrong = _wrong_totp(secret)
        bad = console.post("/console/login/mfa", data={
            "challenge_token": token, "code": wrong,
        }, follow_redirects=False)
        assert bad.status_code == 401 and "/console/login/mfa" in bad.text
        assert f'value="{token}"' in bad.text
        missing = console.post("/console/login/mfa", data={
            "challenge_token": token, "code": "",
        }, follow_redirects=False)
        assert missing.status_code == 400 and "/console/login/mfa" in missing.text
        good = console.post("/console/login/mfa", data={
            "challenge_token": token, "code": totp_code(secret),
        }, follow_redirects=False)
        assert good.status_code == 303, good.text
        assert good.headers["location"] == "/console/"
        assert console.cookies.get("aiis_session")
        assert console.get("/console/").status_code == 200

    with TestClient(app) as rc_console:
        page = rc_console.post(
            "/console/login", data={"username": "admin", "password": "AdminPass123"},
            follow_redirects=False,
        )
        token = re.search(r'name="challenge_token" value="([^"]+)"', page.text).group(1)
        good = rc_console.post("/console/login/mfa", data={
            "challenge_token": token, "code": codes[0],
        }, follow_redirects=False)
        assert good.status_code == 303 and good.headers["location"] == "/console/"

    with TestClient(app) as api_client:
        raw_exp = _api_login(api_client).json()["data"]["challenge_token"]
        with app.state.session_factory() as db:
            row = db.query(MfaChallenge).filter_by(token_hash=hash_token(raw_exp)).one()
            row.expires_at = utcnow() - timedelta(seconds=1)
            db.commit()
        expired = api_client.post(f"{BASE}/auth/mfa/verify", json={
            "challenge_token": raw_exp, "code": wrong,
        })
        assert expired.status_code == 401 and "过期" in expired.json()["message"]
        with app.state.session_factory() as db:
            row = db.query(MfaChallenge).filter_by(token_hash=hash_token(raw_exp)).one()
            assert row.attempts == 0 and row.consumed_at is None
            audit = (
                db.query(RuntimeAuditLog).filter_by(action="auth.mfa.verify", result="failed")
                .order_by(RuntimeAuditLog.id.desc()).first()
            )
            assert audit.reason == "challenge_expired"

        raw_lim = _api_login(api_client).json()["data"]["challenge_token"]
        for attempt in range(1, 5):
            failed = api_client.post(f"{BASE}/auth/mfa/verify", json={
                "challenge_token": raw_lim, "code": wrong,
            })
            assert failed.status_code == 401
            assert failed.json()["data"]["attempts_remaining"] == 5 - attempt
        locked = api_client.post(f"{BASE}/auth/mfa/verify", json={
            "challenge_token": raw_lim, "code": wrong,
        })
        assert locked.status_code == 429 and locked.json()["code"] == ErrorCode.RATE_LIMITED
        assert locked.json()["data"]["attempts_remaining"] == 0
        assert int(locked.headers["Retry-After"]) >= 1
        with app.state.session_factory() as db:
            row = db.query(MfaChallenge).filter_by(token_hash=hash_token(raw_lim)).one()
            assert row.attempts == 5 and row.consumed_at is not None
            audits = (
                db.query(RuntimeAuditLog)
                .filter_by(action="auth.mfa.verify", result="failed").all()
            )
            assert any(
                (a.after_json or {}).get("attempts") == 5
                and (a.after_json or {}).get("max_attempts") == 5
                for a in audits
            )
        after_lock = api_client.post(f"{BASE}/auth/mfa/verify", json={
            "challenge_token": raw_lim, "code": wrong,
        })
        assert after_lock.status_code == 429
        assert after_lock.json()["code"] == ErrorCode.RATE_LIMITED
        assert api_client.cookies.get("aiis_session") is None


def test_console_account_mfa_flow_and_guards(app, client):
    with TestClient(app) as anon:
        for path in (
            "/console/account/mfa/setup", "/console/account/mfa/enable",
            "/console/account/mfa/disable", "/console/account/mfa/rebind",
            "/console/account/mfa/recovery-codes", "/console/users/1/reset-mfa",
        ):
            resp = anon.post(path, data={}, follow_redirects=False)
            assert resp.status_code == 303 and resp.headers["location"] == "/console/login"

    _console_login(client)
    page = client.get("/console/account")
    assert page.status_code == 200, page.text
    assert "两步验证（MFA）" in page.text and "未开启" in page.text
    assert "/console/account/mfa/setup" in page.text and "开始设置 MFA" in page.text
    assert "otpauth://totp/" not in page.text

    csrf = client.post("/console/account/mfa/setup", data={},
                       headers={"Origin": "https://evil.example"}, follow_redirects=False)
    assert csrf.status_code == 403 and "CSRF_FAILED" in csrf.text
    with app.state.session_factory() as db:
        assert db.query(ConsoleUser).filter_by(username="admin").one().mfa_pending_secret is None

    setup = client.post("/console/account/mfa/setup", data={}, headers=ORIGIN,
                        follow_redirects=False)
    assert setup.status_code == 303, setup.text
    assert setup.headers["location"].startswith("/console/account?mfa_setup=1")
    setup_page = client.get(setup.headers["location"])
    assert setup_page.status_code == 200
    secret = re.search(r"密钥：<code>([A-Z2-7]+)</code>", setup_page.text).group(1)
    assert "otpauth://totp/" in setup_page.text and "启用 MFA" in setup_page.text
    assert f"/console/account/mfa/enable" in setup_page.text
    with app.state.session_factory() as db:
        user = db.query(ConsoleUser).filter_by(username="admin").one()
        assert user.mfa_pending_secret == secret and user.mfa_enabled is False

    wrong = client.post("/console/account/mfa/enable", data={"code": _wrong_totp(secret)},
                        headers=ORIGIN, follow_redirects=False)
    assert wrong.status_code == 303 and "error=" in wrong.headers["location"]
    assert "验证码错误" in client.get(wrong.headers["location"]).text
    enabled = client.post("/console/account/mfa/enable", data={"code": totp_code(secret)},
                          headers=ORIGIN)
    assert enabled.status_code == 200, enabled.text
    text = enabled.text
    assert "恢复码（仅显示一次）" in text and "仅显示一次" in text
    assert "下载提示" in text and "已开启" in text
    codes = RECOVERY_RE.findall(text)
    assert len(codes) == 8 and len(set(codes)) == 8
    assert secret not in text and "token_hash" not in text
    with app.state.session_factory() as db:
        rows = db.query(MfaRecoveryCode).all()
        assert len(rows) == 8
        for code in codes:
            assert any(verify_recovery_code(code, row.code_hash) for row in rows)
            assert all(code not in row.code_hash and row.code_hash != code for row in rows)

    normal = client.get("/console/account")
    assert normal.status_code == 200 and "已开启" in normal.text
    assert "剩余恢复码：8 个" in normal.text
    for path in ("/console/account/mfa/disable", "/console/account/mfa/rebind",
                 "/console/account/mfa/recovery-codes"):
        assert path in normal.text
    assert secret not in normal.text and not RECOVERY_RE.findall(normal.text)

    bad_regen = client.post("/console/account/mfa/recovery-codes",
                            data={"password": "wrong"}, headers=ORIGIN,
                            follow_redirects=False)
    assert bad_regen.status_code == 303 and "error=" in bad_regen.headers["location"]
    regen = client.post("/console/account/mfa/recovery-codes",
                        data={"password": "AdminPass123", "code": totp_code(secret)},
                        headers=ORIGIN)
    assert regen.status_code == 200, regen.text
    new_codes = RECOVERY_RE.findall(regen.text)
    assert len(new_codes) == 8 and not set(new_codes) & set(codes)
    assert "恢复码已重新生成" in regen.text

    rebind = client.post("/console/account/mfa/rebind",
                         data={"password": "AdminPass123", "recovery_code": new_codes[0]},
                         headers=ORIGIN, follow_redirects=False)
    assert rebind.status_code == 303
    assert rebind.headers["location"].startswith("/console/account?mfa_setup=1")
    new_setup_page = client.get(rebind.headers["location"])
    new_secret = re.search(r"密钥：<code>([A-Z2-7]+)</code>", new_setup_page.text).group(1)
    assert new_secret != secret
    assert "MFA 已解绑" in new_setup_page.text
    new_enabled = client.post("/console/account/mfa/enable",
                              data={"code": totp_code(new_secret)}, headers=ORIGIN)
    assert new_enabled.status_code == 200
    third_codes = RECOVERY_RE.findall(new_enabled.text)
    assert len(third_codes) == 8

    disabled = client.post("/console/account/mfa/disable",
                           data={"password": "AdminPass123", "code": totp_code(new_secret)},
                           headers=ORIGIN, follow_redirects=False)
    assert disabled.status_code == 303, disabled.text
    assert disabled.headers["location"].startswith("/console/account?message=")
    after = client.get(disabled.headers["location"])
    assert "MFA 已关闭" in after.text and "未开启" in after.text
    with app.state.session_factory() as db:
        user = db.query(ConsoleUser).filter_by(username="admin").one()
        assert user.mfa_enabled is False and user.mfa_secret is None
        assert db.query(MfaRecoveryCode).count() == 0 and db.query(MfaChallenge).count() == 0
    blob = _mfa_audit_blob(app)
    for needle in [secret, new_secret, *codes, *new_codes, *third_codes]:
        assert needle not in blob


def test_admin_mfa_reset_api_console_and_permissions(app, client):
    _api_login(client)
    tid = _tenant(client, "rma")["id"]
    uid = _user_id(app, "owner-rma")
    with TestClient(app) as target:
        secret, codes = _setup_and_enable_mfa(target, "owner-rma", "OwnerPass123")
        assert target.get(f"{BASE}/auth/me").status_code == 200

    users_page = client.get("/console/users")
    assert users_page.status_code == 200
    assert "<th>MFA</th>" in users_page.text and "已开启" in users_page.text
    assert f"/console/users/{uid}/reset-mfa" in users_page.text and "重置 MFA" in users_page.text

    reset = client.put(f"{BASE}/console-users/{uid}", json={"reset_mfa": True})
    assert reset.status_code == 200, reset.text
    data = reset.json()["data"]
    assert data["mfa_reset"] is True and data["was_enabled"] is True
    assert data["mfa_enabled"] is False and data["revoked_sessions"] >= 1
    assert target.get(f"{BASE}/auth/me").status_code == 401
    with app.state.session_factory() as db:
        user = db.get(ConsoleUser, uid)
        assert user.mfa_enabled is False and user.mfa_secret is None
        assert db.query(MfaRecoveryCode).filter_by(user_id=uid).count() == 0
        assert db.query(MfaChallenge).filter_by(user_id=uid).count() == 0
        audit = (
            db.query(RuntimeAuditLog).filter_by(action="console_user.reset_mfa")
            .order_by(RuntimeAuditLog.id.desc()).first()
        )
        assert audit.actor_id == "admin" and audit.before_json["mfa_enabled"] is True
        assert audit.after_json["mfa_reset"] is True and audit.after_json["mfa_enabled"] is False
        assert secret not in json.dumps(audit.after_json or {}) and codes[0] not in json.dumps(
            audit.after_json or {})

    with TestClient(app) as target2:
        _setup_and_enable_mfa(target2, "owner-rma", "OwnerPass123")
    _create_user(client, "rma-admin", "tenant_admin", tenant_id=tid)
    with TestClient(app) as tenant_admin:
        _api_login(tenant_admin, "rma-admin", "UserPass123")
        assert tenant_admin.post(f"{BASE}/console-users/{uid}/reset-mfa").status_code == 403
        assert tenant_admin.put(
            f"{BASE}/console-users/{uid}", json={"reset_mfa": True},
        ).status_code == 403
        with app.state.session_factory() as db:
            assert db.get(ConsoleUser, uid).mfa_enabled is True
        denied_console = tenant_admin.post(
            f"/console/users/{uid}/reset-mfa", headers=ORIGIN, follow_redirects=False,
        )
        assert denied_console.status_code == 303
        assert denied_console.headers["location"].startswith("/console/account?error=")
    with TestClient(app) as anon:
        assert anon.post(f"{BASE}/console-users/{uid}/reset-mfa").status_code == 401
        assert anon.post(f"/console/users/{uid}/reset-mfa", follow_redirects=False).headers[
            "location"
        ] == "/console/login"

    console_reset = client.post(
        f"/console/users/{uid}/reset-mfa", headers=ORIGIN, follow_redirects=False,
    )
    assert console_reset.status_code == 303, console_reset.text
    assert console_reset.headers["location"].startswith("/console/users?message=")
    assert "用户 MFA 已重置" in unquote(console_reset.headers["location"])
    assert client.get(console_reset.headers["location"]).text.count("用户 MFA 已重置") >= 1
    with app.state.session_factory() as db:
        assert db.get(ConsoleUser, uid).mfa_enabled is False
        assert db.query(RuntimeAuditLog).filter_by(action="console_user.reset_mfa").count() == 2


def test_auditor_role_creation_validation_and_labels(app, client):
    _api_login(client)
    tid = _tenant(client, "audv")["id"]
    auditor = _create_user(client, "aud-create", "auditor")
    assert auditor["role"] == "auditor" and auditor["tenant_id"] is None
    assert auditor["mfa_enabled"] is False
    with_tenant = client.post(f"{BASE}/console-users", json={
        "username": "aud-bad", "password": "UserPass123", "role": "auditor",
        "tenant_id": tid, "name": "bad",
    })
    assert with_tenant.status_code == 422
    assert "auditors cannot be associated with a tenant" in with_tenant.text
    assert client.put(
        f"{BASE}/console-users/{auditor['id']}", json={"tenant_id": tid},
    ).status_code == 422

    owner_id = _user_id(app, "owner-audv")
    promoted = client.put(f"{BASE}/console-users/{owner_id}", json={"role": "auditor"})
    assert promoted.status_code == 200, promoted.text
    pdata = promoted.json()["data"]
    assert pdata["role"] == "auditor" and pdata["tenant_id"] is None
    with app.state.session_factory() as db:
        log = (
            db.query(RuntimeAuditLog).filter_by(action="console_user.update")
            .order_by(RuntimeAuditLog.id.desc()).first()
        )
        assert log.before_json["tenant_id"] == tid and log.after_json["tenant_id"] is None
    renamed = client.put(f"{BASE}/console-users/{auditor['id']}", json={"name": "审计员一号"})
    assert renamed.status_code == 200 and renamed.json()["data"]["name"] == "审计员一号"
    listed = client.get(f"{BASE}/console-users", params={"role": "auditor"})
    assert listed.status_code == 200
    assert {u["username"] for u in listed.json()["data"]["items"]} >= {"aud-create", "owner-audv"}
    assert CONSOLE_ROLE_LABELS["auditor"] == "审计员"
    assert translate("role.auditor", "zh") == "审计员" and translate("role.auditor", "en") == "Auditor"


def test_auditor_console_and_api_read_only(app, client):
    _api_login(client)
    tid = _tenant(client, "audr")["id"]
    auditor = _create_user(client, "aud-reader", "auditor")
    aid = auditor["id"]
    task_id = _seed_task(app, tid)
    job_id = _seed_job(app, tid)
    with app.state.session_factory() as db:
        db.add(RuntimeAuditLog(
            tenant_id=tid, actor_type="human", actor_id="seed", action="legacy.aud",
            object_type="legacy", object_id="1", result="ok",
            reason="AUD-CONSOLE-MARKER", request_id="req-aud", created_at=utcnow(),
        ))
        db.add(Tenant(
            tenant_code="keep", name="Keep", platform="dingtalk",
            platform_tenant_key="corp-keep", status="active", timezone="Asia/Shanghai",
        ))
        db.commit()
        tenant_count = db.query(Tenant).count()
        user_count = db.query(ConsoleUser).count()

    with TestClient(app) as aud:
        me = _api_login(aud, "aud-reader", "UserPass123")
        assert me.json()["data"]["role"] == "auditor"
        for path in ("/console/audit", "/console/tasks", "/console/diagnostics"):
            resp = aud.get(path)
            assert resp.status_code == 200, (path, resp.text)
        audit_text = aud.get("/console/audit").text
        assert "审计查询" in audit_text and "AUD-CONSOLE-MARKER" in audit_text
        assert 'name="tenant_id"' in audit_text
        tasks_text = aud.get("/console/tasks").text
        assert "aud:failed" in tasks_text and "任务与告警中心" in tasks_text
        assert "/console/tasks/retry-batch" not in tasks_text
        assert f"/console/tasks/{task_id}/retry" not in tasks_text
        assert 'name="task_ids"' not in tasks_text and "tasks-batch-form" not in tasks_text
        assert "/console/jobs" not in tasks_text and "/console/channels" not in tasks_text
        nav = aud.get("/console/audit").text
        assert "/console/account" not in nav and "/console/users" not in nav
        assert "/console/credentials" not in nav and "/console/audit" in nav
        assert "审计员" in nav
        en_page = aud.get("/console/audit", params={"lang": "en"})
        assert en_page.status_code == 200 and "Auditor" in en_page.text

        for path in (
            "/console/", "/console/tenants", "/console/packs", "/console/operations",
            "/console/account", "/console/users", "/console/credentials", "/console/jobs",
            "/console/switches", "/console/llm", "/console/channels", "/console/automations",
            "/console/billing",
        ):
            resp = aud.get(path, follow_redirects=False)
            assert resp.status_code == 303, (path, resp.status_code)
            assert "error=" in resp.headers.get("location", ""), (path, resp.headers.get("location"))
            assert "/console/login" not in resp.headers["location"], path

        for path, data in (
            ("/console/users", {
                "username": "evil-aud", "name": "x", "role": "platform_admin",
                "tenant_id": "", "password": "UserPass123",
            }),
            (f"/console/users/{aid}/update", {"name": "hacked", "role": "auditor", "tenant_id": ""}),
            (f"/console/users/{aid}/disable", {}),
            (f"/console/users/{aid}/reset-password", {"password": "UserPass123"}),
            (f"/console/users/{aid}/reset-mfa", {}),
            (f"/console/account/password", {
                "current_password": "UserPass123", "new_password": "NewPass456!",
                "confirm_password": "NewPass456!",
            }),
            ("/console/account/mfa/setup", {}),
            ("/console/account/mfa/enable", {"code": "123456"}),
            ("/console/account/mfa/disable", {"password": "UserPass123"}),
            ("/console/account/mfa/rebind", {"password": "UserPass123"}),
            ("/console/account/mfa/recovery-codes", {"password": "UserPass123"}),
            ("/console/tenants", {
                "tenant_code": "evil", "name": "evil", "platform": "dingtalk",
                "platform_tenant_key": "corp-evil",
            }),
            (f"/console/tasks/{task_id}/retry", {}),
            ("/console/tasks/retry-batch", {"task_ids": [str(task_id)]}),
            (f"/console/channels/{tid}/outbox/x/replay", {}),
            (f"/console/channels/{tid}/outbox/replay-failed", {}),
            (f"/console/automations/{tid}/rule1", {"enabled": "true"}),
            ("/console/jobs/1/retry", {}),
            ("/console/credentials", {
                "platform": "dingtalk", "credential_key": "evil.key",
                "secret_ref": "env:EVIL", "tenant_id": "", "scope_json": "",
                "status": "active",
            }),
        ):
            resp = aud.post(path, data=data, headers=ORIGIN, follow_redirects=False)
            assert resp.status_code == 303, (path, resp.text)
            assert "error=" in resp.headers.get("location", ""), (path, resp.headers.get("location"))

        export = aud.get(f"{BASE}/audit-logs/export")
        assert export.status_code == 200, export.text
        assert "AUD-CONSOLE-MARKER" in export.text
        filtered_export = aud.get(f"{BASE}/audit-logs/export", params={"tenant_id": tid})
        assert filtered_export.status_code == 200
        csv_export = aud.get(f"{BASE}/audit-logs/export", params={"format": "csv"})
        assert csv_export.status_code == 200 and "text/csv" in csv_export.headers["content-type"]
        assert "AUD-CONSOLE-MARKER" not in aud.get(
            f"{BASE}/audit-logs/export", params={"action": "no.such.action"},
        ).text
        assert aud.get(f"{BASE}/audit-logs").status_code == 200
        audits = aud.get(f"{BASE}/audit-logs", params={"tenant_id": tid})
        assert audits.status_code == 200
        assert all(item["tenant_id"] == tid for item in audits.json()["data"]["items"])
        report = aud.get(f"{BASE}/compliance/report")
        assert report.status_code == 200
        assert report.json()["data"]["scope"]["all_tenants"] is True
        assert tid in [t["tenant_id"] for t in report.json()["data"]["tenants"]]
        scoped_report = aud.get(f"{BASE}/compliance/report", params={"tenant_id": tid})
        assert scoped_report.status_code == 200
        assert scoped_report.json()["data"]["scope"]["tenant_id"] == tid
        jobs = aud.get(f"{BASE}/jobs")
        assert jobs.status_code == 200 and job_id in [j["id"] for j in jobs.json()["data"]["items"]]
        sched = aud.get(f"{BASE}/scheduler-tasks")
        assert sched.status_code == 200
        assert task_id in [t["id"] for t in sched.json()["data"]["items"]]
        diag = aud.get(f"{BASE}/ops/diagnostics")
        assert diag.status_code == 200 and diag.json()["data"]["database"]["ok"] is True

        for path in (
            f"{BASE}/platform-credentials", f"{BASE}/feature-switches",
            f"{BASE}/tenants/{tid}", f"{BASE}/tenants/{tid}/agent-runs",
            f"{BASE}/tenants/{tid}/data-requests",
            f"{BASE}/tenants/{tid}/notification-channels/health",
            f"{BASE}/security/impersonation-grants",
            f"{BASE}/security/hosted-tokens/revocations",
        ):
            assert aud.get(path).status_code == 403, path

        denied_requests = [
            ("post", f"{BASE}/tenants", {
                "tenant_code": "evil2", "name": "evil", "platform": "dingtalk",
                "platform_tenant_key": "corp-evil2",
            }),
            ("post", f"{BASE}/console-users", {
                "username": "evil-user", "password": "UserPass123",
                "role": "platform_admin", "name": "evil",
            }),
            ("put", f"{BASE}/console-users/{aid}", {"name": "hacked"}),
            ("post", f"{BASE}/console-users/{aid}/reset-mfa", None),
            ("delete", f"{BASE}/console-users/{aid}", None),
            ("post", f"{BASE}/platform-credentials", {
                "platform": "dingtalk", "credential_key": "evil.key",
                "secret_ref": "env:EVIL",
            }),
            ("put", f"{BASE}/platform-credentials/1", {"status": "revoked"}),
            ("delete", f"{BASE}/platform-credentials/1", None),
            ("put", f"{BASE}/feature-switches/forms", {"enabled": False}),
            ("delete", f"{BASE}/feature-switches/forms", None),
            ("post", f"{BASE}/jobs/{job_id}/retry", None),
            ("post", f"{BASE}/scheduler-tasks/{task_id}/retry", None),
            ("post", f"{BASE}/scheduler-tasks/retry-batch", {"task_ids": [task_id]}),
            ("post", f"{BASE}/tenants/{tid}/notification-outbox/replay-failed", {}),
            ("put", f"{BASE}/tenants/{tid}/automations/rule1", {"enabled": True}),
            ("post", f"{BASE}/tenants/{tid}/data-requests", {
                "request_type": "access", "subject_ref": "SUBJ",
            }),
            ("post", f"{BASE}/tenants/{tid}/backup", None),
            ("put", f"{BASE}/tenants/{tid}/pack-params", {"params": {"x": 1}}),
            ("put", f"{BASE}/platform-capability/dingtalk/contact_sync", {"level": "full"}),
            ("post", f"{BASE}/security/impersonation-grants", {"reason": "test"}),
            ("post", f"{BASE}/security/hosted-tokens/revoke", {"reason": "test"}),
        ]
        for method, path, body in denied_requests:
            kwargs = {"json": body} if body is not None else {}
            resp = getattr(aud, method)(path, **kwargs)
            assert resp.status_code == 403, (method, path, resp.status_code, resp.text)

    with app.state.session_factory() as db:
        assert db.query(Tenant).count() == tenant_count
        assert db.query(ConsoleUser).count() == user_count
        assert db.get(SchedulerTask, task_id).status == "failed"
        assert db.get(JobRunState, job_id).status == "failed"
        user = db.get(ConsoleUser, aid)
        assert user.role == "auditor" and user.name == "aud-reader"
        assert user.status == "active" and user.mfa_enabled is False
    assert client.get("/healthz").json()["features"]["forms"] is True


def test_migration_0009_upgrade_downgrade(tmp_path):
    db_path = tmp_path / "migration-0009.db"
    env = {**os.environ, "DATABASE_URL": f"sqlite:///{db_path}"}

    def alembic(*args: str):
        proc = subprocess.run(
            [sys.executable, "-m", "alembic", *args],
            cwd=ROOT, env=env, capture_output=True, text=True, timeout=120,
        )
        assert proc.returncode == 0, proc.stderr

    alembic("upgrade", "head")
    con = sqlite3.connect(db_path)
    try:
        version = con.execute("SELECT version_num FROM alembic_version").fetchone()
        tables = {row[0] for row in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )}
        user_cols = {row[1] for row in con.execute("PRAGMA table_info(erik_console_user)")}
        recovery_cols = {row[1] for row in con.execute(
            "PRAGMA table_info(erik_mfa_recovery_code)")}
        challenge_cols = {row[1] for row in con.execute(
            "PRAGMA table_info(erik_mfa_challenge)")}
        indexes = {row[0] for row in con.execute(
            "SELECT name FROM sqlite_master WHERE type='index'"
        )}
        recovery_sql = con.execute(
            "SELECT sql FROM sqlite_master WHERE name='erik_mfa_recovery_code'"
        ).fetchone()[0]
        challenge_sql = con.execute(
            "SELECT sql FROM sqlite_master WHERE name='erik_mfa_challenge'"
        ).fetchone()[0]
    finally:
        con.close()
    assert version == ("0015",)
    assert {"mfa_enabled", "mfa_secret", "mfa_pending_secret", "mfa_last_used_step"} <= user_cols
    assert {"erik_mfa_recovery_code", "erik_mfa_challenge"} <= tables
    assert {"user_id", "code_hash", "used_at", "created_at"} <= recovery_cols
    assert {"user_id", "token_hash", "expires_at", "attempts", "max_attempts",
            "consumed_at", "created_ip", "created_at"} <= challenge_cols
    assert {"idx_mfa_recovery_user", "idx_mfa_challenge_user",
            "idx_mfa_challenge_expires"} <= indexes
    assert "uq_mfa_recovery_user_code" in recovery_sql
    assert "uq_mfa_challenge_token" in challenge_sql

    alembic("downgrade", "0008")
    con = sqlite3.connect(db_path)
    try:
        version = con.execute("SELECT version_num FROM alembic_version").fetchone()
        tables = {row[0] for row in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )}
        user_cols = {row[1] for row in con.execute("PRAGMA table_info(erik_console_user)")}
    finally:
        con.close()
    assert version == ("0008",)
    assert "erik_mfa_recovery_code" not in tables and "erik_mfa_challenge" not in tables
    assert not {"mfa_enabled", "mfa_secret", "mfa_pending_secret", "mfa_last_used_step"} & user_cols

    alembic("upgrade", "head")
    con = sqlite3.connect(db_path)
    try:
        assert con.execute("SELECT version_num FROM alembic_version").fetchone() == ("0015",)
        tables = {row[0] for row in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )}
    finally:
        con.close()
    assert {"erik_mfa_recovery_code", "erik_mfa_challenge"} <= tables
