"""Tests for rate limiting, cache protections, callback replay/crypto, payload crypto and backup encryption."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import os
import struct
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.adapters.base import PlatformError
from app.adapters.feishu import FeishuAdapter
from app.adapters.feishu_gateway import InMemoryFeishuGateway
from app.adapters.memory import MemoryAdapter
from app.adapters.wecom import WeComAdapter
from app.adapters.wecom_gateway import InMemoryWeComGateway
from app.cache import JsonCache
from app.config import Settings
from app.crypto import (
    MAGIC, REQUEST_AAD, RESPONSE_AAD, decrypt_b64, encrypt_b64, is_encrypted,
)
from app.db import Base
from app.main import create_app
from app.models import PackSnapshot
from app.ratelimit import AsyncTokenBucket
from app.v1.compliance import BackupService
import app.v1.flow.callback_security as cbsec
import app.v1.pack.snapshot as snapshot_module
from app.v1.pack.snapshot import read_snapshot_payload, write_snapshot


# ---------------------------------------------------------------------------
# inbound rate limiting
# ---------------------------------------------------------------------------

def test_inbound_rate_limit_and_separate_login_bucket(tmp_path):
    settings = Settings(
        database_url=f"sqlite:///{tmp_path}/rl.db",
        adapter_mode="memory",
        app_env="test",
        rate_limit_enabled=True,
        rate_limit_requests=2,
        rate_limit_window_seconds=60,
        rate_limit_auth_requests=2,
        rate_limit_auth_window_seconds=60,
    )
    app = create_app(settings)
    with TestClient(app) as client:
        for _ in range(3):
            assert client.get("/healthz").status_code == 200  # exempt
        assert client.get("/admin/api/v1/auth/me").status_code == 401
        assert client.get("/admin/api/v1/auth/me").status_code == 401
        limited = client.get("/admin/api/v1/auth/me")
        assert limited.status_code == 429
        body = limited.json()
        assert body["code"] == "RATE_LIMITED"
        assert body["request_id"] and limited.headers.get("x-request-id")
        assert int(limited.headers["retry-after"]) >= 1

        # login uses its own bucket and still allows its two attempts
        bad = {"username": "admin", "password": "wrong-password"}
        assert client.post("/admin/api/v1/auth/login", json=bad).status_code == 401
        assert client.post("/admin/api/v1/auth/login", json=bad).status_code == 401
        login_limited = client.post("/admin/api/v1/auth/login", json=bad)
        assert login_limited.status_code == 429
        assert login_limited.json()["code"] == "RATE_LIMITED"


# ---------------------------------------------------------------------------
# cache protections: single-flight / negative cache / TTL jitter / eviction
# ---------------------------------------------------------------------------

async def test_json_cache_single_flight_negative_jitter_and_eviction(monkeypatch):
    cache = JsonCache("test:cache", max_entries=2, ttl_jitter=0.2)
    calls = 0

    async def loader():
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.03)
        return {"value": 42}

    results = await asyncio.gather(*[
        cache.get_or_load("k1", loader, ttl=30.0) for _ in range(5)
    ])
    assert calls == 1  # cache stampede collapsed to one loader call
    assert all(r == {"value": 42} for r in results)
    found, cached = cache.peek("k1")
    assert found and cached == {"value": 42}

    # penetration: None results are negatively cached for a short TTL
    miss_calls = 0

    async def missing_loader():
        nonlocal miss_calls
        miss_calls += 1
        return None

    assert await cache.get_or_load("missing", missing_loader, ttl=30.0, negative_ttl=5.0) is None
    assert await cache.get_or_load("missing", missing_loader, ttl=30.0, negative_ttl=5.0) is None
    assert miss_calls == 1

    # avalanche: TTL is jittered across [0.8x, 1.2x]
    monkeypatch.setattr("app.cache.random.random", lambda: 0.0)
    assert cache._jittered(10.0) == pytest.approx(8.0)
    monkeypatch.setattr("app.cache.random.random", lambda: 1.0)
    assert cache._jittered(10.0) == pytest.approx(12.0)

    # bounded entries evict oldest
    cache.set("a", {"x": 1}, 30.0)
    cache.set("b", {"x": 2}, 30.0)
    cache.set("c", {"x": 3}, 30.0)
    assert cache.stats()["entries"] == 2
    assert cache.peek("a")[0] is False

    cache.delete_prefix("b")
    assert cache.peek("b")[0] is False
    cache.clear()
    assert cache.stats()["entries"] == 0


# ---------------------------------------------------------------------------
# callback replay protection + native platform verification
# ---------------------------------------------------------------------------

def _sign_placeholder(body: bytes, secret: str) -> dict:
    return {
        "x-signature": "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest(),
        "content-type": "application/json",
    }


async def test_placeholder_callback_timestamp_nonce_replay():
    cbsec.reset_replay_guard()
    secret = "callback-secret"
    adapter = MemoryAdapter(platform="dingtalk", callback_secret=secret)
    body = json.dumps({"event_id": "evt-replay", "event_type": "form.submit"}).encode()
    now = str(int(time.time()))
    headers = {**_sign_placeholder(body, secret), "x-timestamp": now, "x-nonce": "nonce-1"}
    event = await adapter.verify_callback(None, headers, body)
    assert event.event_id == "evt-replay"

    with pytest.raises(PlatformError) as replay:
        await adapter.verify_callback(None, headers, body)
    assert replay.value.code == "PLATFORM_AUTH_FAILED"
    assert replay.value.raw_status == 401

    stale = {**_sign_placeholder(body, secret), "x-timestamp": str(int(time.time()) - 10_000),
             "x-nonce": "nonce-2"}
    with pytest.raises(PlatformError):
        await adapter.verify_callback(None, stale, body)

    no_nonce = {**_sign_placeholder(body, secret), "x-timestamp": now}
    with pytest.raises(PlatformError):
        await adapter.verify_callback(None, no_nonce, body)


def _aes_cbc_encrypt(key: bytes, iv: bytes, plaintext: bytes) -> bytes:
    from cryptography.hazmat.primitives import padding
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    padder = padding.PKCS7(128).padder()
    padded = padder.update(plaintext) + padder.finalize()
    encryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    return encryptor.update(padded) + encryptor.finalize()


async def test_feishu_native_callback_signature_and_encrypted_body():
    cbsec.reset_replay_guard()
    secret = "feishu-secret"
    adapter = FeishuAdapter(gateway=InMemoryFeishuGateway(), callback_secret=secret)
    inner = {
        "schema": "2.0",
        "header": {"event_id": "feishu-evt-1", "event_type": "card.action",
                   "tenant_key": "corp-1"},
        "event": {"operator": {"open_id": "ou_1"}},
    }
    ts = str(int(time.time()))
    nonce = "feishu-nonce-1"
    body = json.dumps(inner).encode()
    sig = hashlib.sha256((ts + nonce + secret).encode() + body).hexdigest()
    headers = {"X-Lark-Request-Timestamp": ts, "X-Lark-Request-Nonce": nonce,
               "X-Lark-Signature": sig}
    event = await adapter.verify_callback(None, headers, body)
    assert event.event_id == "feishu-evt-1"
    assert event.event_type == "card.action"
    assert event.payload["tenant_key"] == "corp-1"

    with pytest.raises(PlatformError) as replay:
        await adapter.verify_callback(None, headers, body)
    assert replay.value.code == "PLATFORM_AUTH_FAILED"

    # encrypted event body: {"encrypt": base64(iv + AES-CBC(payload))}
    key = hashlib.sha256(secret.encode()).digest()
    iv = os.urandom(16)
    encrypted = base64.b64encode(iv + _aes_cbc_encrypt(key, iv, body)).decode()
    outer = json.dumps({"encrypt": encrypted}).encode()
    ts2 = str(int(time.time()))
    nonce2 = "feishu-nonce-2"
    sig2 = hashlib.sha256((ts2 + nonce2 + secret).encode() + outer).hexdigest()
    headers2 = {"x-lark-request-timestamp": ts2, "x-lark-request-nonce": nonce2,
                "x-lark-signature": sig2}
    event2 = await adapter.verify_callback(None, headers2, outer)
    assert event2.event_id == "feishu-evt-1" and event2.event_type == "card.action"

    bad = {**headers2, "x-lark-request-nonce": "feishu-nonce-3",
           "x-lark-signature": "0" * 64}
    with pytest.raises(PlatformError) as bad_sig:
        await adapter.verify_callback(None, bad, outer)
    assert bad_sig.value.code == "PLATFORM_AUTH_FAILED"


async def test_wecom_native_callback_signature_and_aes_xml_body():
    cbsec.reset_replay_guard()
    token = "wecom-token"
    aes_key = b"0123456789abcdef0123456789abcdef"
    encoding_key = base64.b64encode(aes_key).decode().rstrip("=")
    adapter = WeComAdapter(gateway=InMemoryWeComGateway(), callback_token=token,
                           encoding_aes_key=encoding_key)
    msg = json.dumps({"event_id": "wecom-evt-1", "event_type": "form.submit",
                      "tenant_key": "corp-wecom"}).encode()
    plain = os.urandom(16) + struct.pack(">I", len(msg)) + msg + b"corp-wecom"
    ciphertext = _aes_cbc_encrypt(aes_key, aes_key[:16], plain)
    encrypt_b64_str = base64.b64encode(ciphertext).decode()
    body = f"<xml><Encrypt><![CDATA[{encrypt_b64_str}]]></Encrypt></xml>".encode()
    ts = str(int(time.time()))
    nonce = "wecom-nonce-1"
    signature = hashlib.sha1(
        "".join(sorted([token, ts, nonce, encrypt_b64_str])).encode()
    ).hexdigest()
    headers = {"msg_signature": signature, "timestamp": ts, "nonce": nonce}
    event = await adapter.verify_callback(None, headers, body)
    assert event.event_id == "wecom-evt-1"
    assert event.event_type == "form.submit"
    assert event.payload["tenant_key"] == "corp-wecom"

    with pytest.raises(PlatformError) as replay:
        await adapter.verify_callback(None, headers, body)
    assert replay.value.code == "PLATFORM_AUTH_FAILED"


# ---------------------------------------------------------------------------
# API payload encryption middleware
# ---------------------------------------------------------------------------

def test_api_payload_encryption_roundtrip_require_and_callback_exempt(tmp_path):
    key = "api-encryption-secret"
    settings = Settings(
        database_url=f"sqlite:///{tmp_path}/crypto.db",
        adapter_mode="memory",
        app_env="test",
        secret_key="test-secret",
        bootstrap_admin_username="admin",
        bootstrap_admin_password="AdminPass123",
        rate_limit_enabled=False,
        api_encryption_enabled=True,
        api_encryption_key=key,
    )
    app = create_app(settings)
    with TestClient(app) as client:
        assert client.get("/healthz").status_code == 200
        missing = client.get("/admin/api/v1/auth/me")
        assert missing.status_code == 400 and missing.json()["code"] == "VALIDATION_ERROR"

        login_body = {"username": "admin", "password": "AdminPass123"}
        envelope = {"data": encrypt_b64(json.dumps(login_body).encode(), key, REQUEST_AAD)}
        headers = {"X-Payload-Encryption": "aes-256-gcm"}
        resp = client.post("/admin/api/v1/auth/login", json=envelope, headers=headers)
        assert resp.status_code == 200, resp.text
        assert resp.headers.get("x-payload-encryption") == "aes-256-gcm"
        outer = resp.json()
        assert isinstance(outer.get("data"), str)
        plain = json.loads(decrypt_b64(outer["data"], key, RESPONSE_AAD))
        assert plain["code"] == 0 and plain["data"]["username"] == "admin"

        me = client.get("/admin/api/v1/auth/me", headers=headers)
        assert me.status_code == 200
        me_plain = json.loads(decrypt_b64(me.json()["data"], key, RESPONSE_AAD))
        assert me_plain["data"]["username"] == "admin"

        bad = client.post("/admin/api/v1/auth/login",
                          json={"data": "not-valid-ciphertext"}, headers=headers)
        assert bad.status_code == 400 and bad.json()["code"] == "VALIDATION_ERROR"

        # platform callbacks are exempt from the require flag (fail closed at signature check)
        cb = client.post("/api/v1/platform/dingtalk/callback",
                         json={"event_id": "evt-plain", "event_type": "form.submit"})
        assert cb.status_code == 401, cb.text
        assert cb.json()["code"] == "PLATFORM_AUTH_FAILED"


# ---------------------------------------------------------------------------
# snapshot encryption at rest
# ---------------------------------------------------------------------------

def test_snapshot_encryption_read_verify_tamper_and_missing_key(tmp_path, monkeypatch):
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    db = Session()
    try:
        settings = Settings(snapshot_encryption_key="snapshot-secret")
        monkeypatch.setattr(snapshot_module, "get_settings", lambda: settings)
        payload = {
            "schema_version": 1, "exported_at": "2026-01-01T00:00:00+00:00",
            "tenant": {"tenant_code": "t1"}, "bindings": [], "assets": [],
            "definitions": [], "overrides": [], "archives": [], "packs": [],
            "tables": {}, "value": "secret-data",
        }
        snap = write_snapshot(db, 1, None, payload,
                              snapshot_type="tenant_backup", storage_dir=tmp_path)
        raw = Path(snap.storage_path).read_bytes()
        assert is_encrypted(raw) and raw.startswith(MAGIC)
        assert b"secret-data" not in raw
        assert read_snapshot_payload(snap.storage_path) == payload

        backup = BackupService(db)
        verified = backup.verify_backup(snap.id)
        assert verified["ok"] is True, verified["issues"]
        assert verified["checksum_ok"] is True

        # tampered ciphertext fails checksum/decrypt
        tampered = bytearray(raw)
        tampered[-1] ^= 0x01
        Path(snap.storage_path).write_bytes(bytes(tampered))
        broken = backup.verify_backup(snap.id)
        assert broken["ok"] is False
        assert any(issue["code"] == "SNAPSHOT_DECRYPT_FAILED" for issue in broken["issues"])
        with pytest.raises(ValueError):
            read_snapshot_payload(snap.storage_path)

        # without the key an encrypted snapshot is unreadable
        monkeypatch.setattr(snapshot_module, "get_settings", lambda: Settings())
        with pytest.raises(ValueError, match="snapshot_encryption_key"):
            read_snapshot_payload(snap.storage_path)
    finally:
        db.close()
        engine.dispose()


# ---------------------------------------------------------------------------
# outbound platform token bucket
# ---------------------------------------------------------------------------

async def test_async_token_bucket_paces_requests(monkeypatch):
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr("app.ratelimit.time.monotonic", lambda: 0.0)
    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    bucket = AsyncTokenBucket(rate_per_second=10.0, burst=1)
    await bucket.acquire()  # uses the burst token
    assert sleeps == []
    await bucket.acquire()  # refill wait = 1 / 10s
    assert sleeps == [pytest.approx(0.1)]

    noop = AsyncTokenBucket(rate_per_second=0.0, burst=1)
    await noop.acquire()
    await noop.acquire()
    assert sleeps == [pytest.approx(0.1)]
