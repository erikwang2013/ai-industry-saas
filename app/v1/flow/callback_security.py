# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Callback replay protection and platform-native signature/AES helpers (SEC2).

- Generic timestamp/nonce guard for shared placeholder callbacks.
- Feishu: X-Lark-Request-Timestamp + X-Lark-Request-Nonce + X-Lark-Signature
  (sha256 of timestamp + nonce + encrypt_key + body), optional AES-256-CBC
  ``{"encrypt": ...}`` body decryption.
- WeCom: msg_signature (sha1 of sorted token/timestamp/nonce/encrypt) with
  AES-256-CBC XML body decryption.

shortcut: nonce replay store is process-local; back it with Redis when deployed
multi-instance.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import struct
import threading
import time
import xml.etree.ElementTree as ET
from typing import Any, Optional

from app.adapters.base import AdapterContext, CallbackEvent, PlatformError

TRUSTED_SKEW_DEFAULT = 300


def _auth_failed(message: str) -> PlatformError:
    return PlatformError(code="PLATFORM_AUTH_FAILED", message=message,
                         retryable=False, raw_status=401)


def _validation(message: str) -> PlatformError:
    return PlatformError(code="VALIDATION_ERROR", message=message,
                         retryable=False, raw_status=400)


def header(headers: Any, *names: str) -> Optional[str]:
    lookup = {str(k).lower(): v for k, v in (headers or {}).items()}
    for name in names:
        value = lookup.get(name.lower())
        if value is not None and str(value).strip() != "":
            return str(value).strip()
    return None


def max_skew_seconds() -> int:
    try:
        from app.config import get_settings
        return max(1, int(get_settings().callback_max_skew_seconds))
    except Exception:  # noqa: BLE001 - config unavailable in isolated tests
        return TRUSTED_SKEW_DEFAULT


class NonceReplayGuard:
    def __init__(self, max_entries: int = 50_000) -> None:
        self._seen: dict[str, float] = {}
        self._lock = threading.Lock()
        self._max_entries = max_entries
        self._redis = None
        self._redis_url = ""

    def configure(self, redis_url: str = "") -> None:
        self._redis_url = str(redis_url or "")
        self._redis = None
        if not self._redis_url:
            return
        try:
            import redis  # type: ignore[import-not-found]
            self._redis = redis.Redis.from_url(
                self._redis_url, socket_timeout=0.5, socket_connect_timeout=0.5,
            )
        except Exception:  # noqa: BLE001 - optional dependency / bad URL
            self._redis = None

    def check(self, nonce: str, ttl_seconds: float, now: Optional[float] = None) -> None:
        now = time.time() if now is None else now
        key = str(nonce)
        ttl = max(1, int(ttl_seconds))
        if self._redis is not None:
            try:
                added = self._redis.set(f"aiis:callback:nonce:{key}", "1", nx=True, ex=ttl)
            except Exception:  # noqa: BLE001 - fallback to memory on outage
                self._redis = None
            else:
                if not added:
                    raise _auth_failed("callback replay detected")
                return
        with self._lock:
            if len(self._seen) > self._max_entries:
                self._seen = {k: v for k, v in self._seen.items() if v > now}
            expires = self._seen.get(key)
            if expires is not None and expires > now:
                raise _auth_failed("callback replay detected")
            self._seen[key] = now + max(1.0, float(ttl_seconds))

    def reset(self) -> None:
        with self._lock:
            self._seen.clear()


_replay_guard = NonceReplayGuard()


def replay_guard() -> NonceReplayGuard:
    return _replay_guard


def configure_replay_guard(redis_url: str = "") -> None:
    _replay_guard.configure(redis_url)


def reset_replay_guard() -> None:
    _replay_guard.reset()


def check_timestamp(value: Optional[str], *, max_skew: Optional[int] = None,
                    now: Optional[float] = None) -> float:
    if value is None:
        raise _auth_failed("missing callback timestamp")
    try:
        ts = float(value)
    except (TypeError, ValueError) as exc:
        raise _auth_failed("invalid callback timestamp") from exc
    now = time.time() if now is None else now
    skew = max_skew_seconds() if max_skew is None else max_skew
    if abs(now - ts) > skew:
        raise _auth_failed("callback timestamp outside allowed window")
    return ts


def verify_replay_headers(headers: Any, *, required: bool = False) -> None:
    """Enforce timestamp+nonce replay protection when present (or required)."""
    ts = header(headers, "x-timestamp", "timestamp")
    nonce = header(headers, "x-nonce", "nonce", "x-request-nonce")
    if ts is None and not required:
        return
    check_timestamp(ts)
    if not nonce:
        raise _auth_failed("missing callback nonce")
    replay_guard().check(nonce, max_skew_seconds() * 2)


def decrypt_aes_cbc(key: bytes, iv: bytes, ciphertext: bytes) -> bytes:
    try:
        from cryptography.hazmat.primitives import padding
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
        padded = decryptor.update(ciphertext) + decryptor.finalize()
        unpadder = padding.PKCS7(128).unpadder()
        return unpadder.update(padded) + unpadder.finalize()
    except Exception as exc:  # noqa: BLE001 - malformed/forged ciphertext
        raise _auth_failed("callback payload decrypt failed") from exc


def _parse_json_object(raw: bytes, message: str = "invalid callback body") -> dict[str, Any]:
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise _validation(f"{message}: {exc}") from exc
    if not isinstance(payload, dict):
        raise _validation("callback body must be a JSON object")
    return payload


def _build_event(payload: dict[str, Any], raw_body: bytes, ctx: Optional[AdapterContext],
                 *, event_id: Any = None, event_type: Any = None,
                 tenant_id: Any = None) -> CallbackEvent:
    event_id = str(
        event_id or payload.get("event_id") or payload.get("id")
        or hashlib.sha256(raw_body or b"").hexdigest()[:32]
    )
    event_type = str(
        event_type or payload.get("event_type") or payload.get("type") or "unknown"
    )
    tid = tenant_id if tenant_id is not None else payload.get(
        "tenant_id", ctx.tenant_id if ctx else None)
    return CallbackEvent(event_id=event_id, event_type=event_type,
                         payload=payload, tenant_id=tid)


# ---------------------------------------------------------------------------
# Feishu
# ---------------------------------------------------------------------------

def verify_feishu_callback(secret: str, headers: Any, body: bytes,
                           ctx: Optional[AdapterContext] = None) -> CallbackEvent:
    if not secret:
        raise _auth_failed("callback secret is not configured")
    timestamp = header(headers, "x-lark-request-timestamp")
    nonce = header(headers, "x-lark-request-nonce")
    signature = header(headers, "x-lark-signature")
    if not timestamp or not nonce or not signature:
        raise _auth_failed("missing Feishu callback signature headers")
    # 先校验时间窗与签名，再登记 nonce；顺序保证伪造请求不会污染重放缓存。
    check_timestamp(timestamp)
    expected = hashlib.sha256(
        (timestamp + nonce + secret).encode("utf-8") + (body or b"")
    ).hexdigest()
    if not hmac.compare_digest(expected, signature):
        raise _auth_failed("invalid Feishu callback signature")
    replay_guard().check(nonce, max_skew_seconds() * 2)

    payload = _parse_json_object(body)
    # 飞书加密事件：key = sha256(encrypt_key)，IV 为密文前 16 字节，PKCS7 填充。
    if len(payload) == 1 and isinstance(payload.get("encrypt"), str):
        try:
            raw = base64.b64decode(payload["encrypt"])
        except Exception as exc:  # noqa: BLE001
            raise _auth_failed("invalid Feishu encrypted payload") from exc
        if len(raw) < 32:
            raise _auth_failed("invalid Feishu encrypted payload")
        key = hashlib.sha256(secret.encode("utf-8")).digest()
        plain = decrypt_aes_cbc(key, raw[:16], raw[16:])
        payload = _parse_json_object(plain, "invalid Feishu decrypted callback")

    header_obj = payload.get("header") if isinstance(payload.get("header"), dict) else {}
    if payload.get("tenant_id") is None and header_obj.get("tenant_key") is not None:
        payload = {**payload, "tenant_key": header_obj.get("tenant_key")}
    return _build_event(
        payload, body, ctx,
        event_id=header_obj.get("event_id") or payload.get("event_id") or payload.get("id"),
        event_type=header_obj.get("event_type") or payload.get("event_type") or payload.get("type"),
    )


# ---------------------------------------------------------------------------
# WeCom
# ---------------------------------------------------------------------------

def _extract_wecom_encrypt(body: bytes) -> str:
    try:
        root = ET.fromstring(body.decode("utf-8"))
    except (UnicodeDecodeError, ET.ParseError):
        try:
            parsed = _parse_json_object(body)
        except PlatformError as exc:
            raise exc
        value = parsed.get("encrypt") or parsed.get("Encrypt")
        if not isinstance(value, str) or not value:
            raise _validation("WeCom callback body missing Encrypt")
        return value
    node = root.find("Encrypt")
    if node is None or not (node.text or "").strip():
        raise _validation("WeCom callback body missing Encrypt")
    return node.text.strip()


def _xml_to_dict(elem: ET.Element) -> Any:
    children = list(elem)
    if not children:
        return (elem.text or "").strip()
    out: dict[str, Any] = {}
    for child in children:
        value = _xml_to_dict(child)
        if child.tag in out:
            if not isinstance(out[child.tag], list):
                out[child.tag] = [out[child.tag]]
            out[child.tag].append(value)
        else:
            out[child.tag] = value
    return out


def verify_wecom_callback(token: str, encoding_aes_key: str, headers: Any, body: bytes,
                          ctx: Optional[AdapterContext] = None) -> CallbackEvent:
    if not token:
        raise _auth_failed("WeCom callback token is not configured")
    if not encoding_aes_key:
        raise _auth_failed("WeCom encoding aes key is not configured")
    timestamp = header(headers, "timestamp")
    nonce = header(headers, "nonce")
    signature = header(headers, "msg_signature")
    if not timestamp or not nonce or not signature:
        raise _auth_failed("missing WeCom callback signature params")
    # 企业微信签名覆盖 Encrypt 节点文本；需先解析 XML 提取密文再计算 sha1。
    encrypt = _extract_wecom_encrypt(body)
    check_timestamp(timestamp)
    expected = hashlib.sha1(
        "".join(sorted([token, timestamp, nonce, encrypt])).encode("utf-8")
    ).hexdigest()
    if not hmac.compare_digest(expected, signature):
        raise _auth_failed("invalid WeCom callback signature")
    replay_guard().check(nonce, max_skew_seconds() * 2)

    try:
        key = base64.b64decode(encoding_aes_key + "=")
        raw_ct = base64.b64decode(encrypt)
    except Exception as exc:  # noqa: BLE001
        raise _auth_failed("invalid WeCom callback crypto material") from exc
    if len(key) != 32:
        raise _auth_failed("invalid WeCom encoding aes key length")
    # 解密结构：random(16) | msg_len(4, 大端) | msg | receive_id。
    plain = decrypt_aes_cbc(key, key[:16], raw_ct)
    if len(plain) < 20:
        raise _auth_failed("invalid WeCom decrypted payload")
    msg_len = struct.unpack(">I", plain[16:20])[0]
    if msg_len > len(plain) - 20:
        raise _auth_failed("invalid WeCom decrypted payload length")
    msg = plain[20:20 + msg_len]
    try:
        payload = json.loads(msg.decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("not an object")
    except (UnicodeDecodeError, ValueError):
        try:
            root = ET.fromstring(msg.decode("utf-8"))
            parsed = _xml_to_dict(root)
            payload = parsed if isinstance(parsed, dict) else {"raw": parsed}
        except (UnicodeDecodeError, ET.ParseError) as exc:
            raise _validation(f"invalid WeCom decrypted callback: {exc}") from exc
    event_type = payload.get("event_type") or payload.get("Event") or payload.get("MsgType")
    event_id = payload.get("event_id") or payload.get("MsgId") or payload.get("id")
    return _build_event(payload, msg, ctx, event_id=event_id, event_type=event_type)
_erik_seal = "elZJQEtQXlFNGRFaEBkLCQsPGVxLUFIZFBlRTU1JSgMWFlxLUFIXQUBD"
