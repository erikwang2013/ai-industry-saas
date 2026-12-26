# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""AES-256-GCM envelope encryption and optional API payload crypto middleware.

Key material is SHA-256 derived from a configured secret string; blobs carry a
magic prefix so readers can tell encrypted snapshots from legacy plaintext.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import uuid
from typing import Any, Iterable

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

MAGIC = b"AIISGCM1"
NONCE_BYTES = 12
HEADER = "x-payload-encryption"
ALGO = "aes-256-gcm"
# 请求/响应使用不同 AAD（附加认证数据），防止把响应密文反射成请求密文。
REQUEST_AAD = b"aiis:api:request"
RESPONSE_AAD = b"aiis:api:response"


def _key(key_material: str) -> bytes:
    if not key_material:
        raise ValueError("encryption key material is required")
    return hashlib.sha256(key_material.encode("utf-8")).digest()


def encrypt_bytes(data: bytes, key_material: str, aad: bytes = b"") -> bytes:
    nonce = os.urandom(NONCE_BYTES)
    ct = AESGCM(_key(key_material)).encrypt(nonce, data, aad)
    return MAGIC + nonce + ct


def is_encrypted(token: bytes) -> bool:
    return isinstance(token, (bytes, bytearray)) and bytes(token).startswith(MAGIC)


def decrypt_bytes(token: bytes, key_material: str, aad: bytes = b"") -> bytes:
    if not is_encrypted(token):
        raise ValueError("not an encrypted blob")
    raw = bytes(token)[len(MAGIC):]
    if len(raw) < NONCE_BYTES + 16:
        raise ValueError("encrypted blob is truncated")
    nonce, ct = raw[:NONCE_BYTES], raw[NONCE_BYTES:]
    try:
        return AESGCM(_key(key_material)).decrypt(nonce, ct, aad)
    except InvalidTag as exc:
        raise ValueError("payload authentication failed") from exc


def encrypt_b64(data: bytes, key_material: str, aad: bytes = b"") -> str:
    return base64.b64encode(encrypt_bytes(data, key_material, aad)).decode("ascii")


def decrypt_b64(text: str, key_material: str, aad: bytes = b"") -> bytes:
    try:
        raw = base64.b64decode(text, validate=True)
    except Exception as exc:  # noqa: BLE001 - malformed client input
        raise ValueError("payload is not valid base64") from exc
    return decrypt_bytes(raw, key_material, aad)


def _envelope(code: str, message: str, request_id: str) -> bytes:
    return json.dumps(
        {"code": code, "message": message, "data": None, "request_id": request_id},
        ensure_ascii=False,
    ).encode("utf-8")


class PayloadCryptoMiddleware:
    """Pure-ASGI payload encryption for ``/api/`` and ``/admin/api/`` routes.

    Triggered by ``X-Payload-Encryption: aes-256-gcm``: the request body is a
    JSON envelope ``{"data": "<base64>"}`` decrypted with the request AAD, and
    JSON responses are replaced with the same shape encrypted with the response
    AAD. Platform callbacks are exempt from ``require`` because platforms use
    their own native signing/encryption.
    """

    EXEMPT_PREFIXES = ("/api/v1/platform/",)

    def __init__(self, app, *, key: str, require: bool = False,
                 prefixes: Iterable[str] = ("/api/", "/admin/api/")) -> None:
        self.app = app
        self.key = key
        self.require = require
        self.prefixes = tuple(prefixes)

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            return await self.app(scope, receive, send)
        path = scope.get("path") or ""
        if not path.startswith(self.prefixes):
            return await self.app(scope, receive, send)
        headers = {k.decode("latin-1").lower(): v.decode("latin-1")
                   for k, v in scope.get("headers", [])}
        flag = headers.get(HEADER, "").strip().lower() == ALGO
        exempt = path.startswith(self.EXEMPT_PREFIXES)
        if not flag:
            if self.require and not exempt:
                rid = headers.get("x-request-id") or str(uuid.uuid4())
                await self._send_json(send, 400, _envelope(
                    "VALIDATION_ERROR", "缺少请求加密头 X-Payload-Encryption", rid), rid)
                return
            return await self.app(scope, receive, send)

        # 请求体格式：{"data": "<base64(MAGIC|nonce|GCM密文)>"}；解密失败直接 400，不进入业务路由。
        body = await self._read_body(receive)
        if body:
            try:
                parsed = json.loads(body.decode("utf-8"))
                if not isinstance(parsed, dict) or not isinstance(parsed.get("data"), str):
                    raise ValueError('encrypted request must be {"data": "..."}')
                plain = decrypt_b64(parsed["data"], self.key, REQUEST_AAD)
                json.loads(plain.decode("utf-8"))
            except Exception as exc:  # noqa: BLE001 - client input
                rid = headers.get("x-request-id") or str(uuid.uuid4())
                await self._send_json(send, 400, _envelope(
                    "VALIDATION_ERROR", f"请求体解密失败: {exc}", rid), rid)
                return
            body = plain
            self._rewrite_request_headers(scope, body)

        await self._forward(scope, self._replay_receive(body, receive), send)

    async def _forward(self, scope, receive, send) -> None:
        # 仅缓冲 JSON 响应（StreamingResponse/附件流保持原样透传）。
        state: dict[str, Any] = {"buffering": False, "chunks": [], "start": None}

        async def wrapped_send(message: dict) -> None:
            if message["type"] == "http.response.start":
                headers = {k.decode("latin-1").lower(): v.decode("latin-1")
                           for k, v in message.get("headers", [])}
                ctype = headers.get("content-type", "").lower()
                status = message.get("status", 200)
                if "application/json" in ctype and status not in (204, 304):
                    state["buffering"] = True
                    state["start"] = message
                    return
                await send(message)
                return
            if message["type"] == "http.response.body" and state["buffering"]:
                state["chunks"].append(message.get("body", b""))
                if message.get("more_body", False):
                    return
                plain = b"".join(state["chunks"])
                encrypted = json.dumps({"data": encrypt_b64(plain, self.key, RESPONSE_AAD)}).encode()
                start = state["start"]
                out_headers = [
                    (k, v) for k, v in start.get("headers", [])
                    if k.decode("latin-1").lower() not in ("content-length", HEADER)
                ]
                out_headers.append((b"content-length", str(len(encrypted)).encode()))
                out_headers.append((HEADER.encode(), ALGO.encode()))
                await send({"type": "http.response.start", "status": start["status"],
                            "headers": out_headers})
                await send({"type": "http.response.body", "body": encrypted, "more_body": False})
                state["buffering"] = False
                return
            await send(message)

        await self.app(scope, receive, wrapped_send)

    @staticmethod
    def _replay_receive(body: bytes, receive):
        sent = False

        async def _receive():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        return _receive

    @staticmethod
    async def _read_body(receive) -> bytes:
        chunks: list[bytes] = []
        while True:
            message = await receive()
            if message["type"] != "http.request":
                break
            chunks.append(message.get("body", b""))
            if not message.get("more_body", False):
                break
        return b"".join(chunks)

    @staticmethod
    def _rewrite_request_headers(scope, body: bytes) -> None:
        headers = []
        for key, value in scope.get("headers", []):
            name = key.decode("latin-1").lower()
            if name == "content-length":
                continue
            if name == "content-type":
                value = b"application/json"
            headers.append((key, value))
        headers.append((b"content-length", str(len(body)).encode()))
        scope["headers"] = headers

    @staticmethod
    async def _send_json(send, status: int, payload: bytes, rid: str) -> None:
        await send({"type": "http.response.start", "status": status, "headers": [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(payload)).encode()),
            (b"x-request-id", rid.encode()),
        ]})
        await send({"type": "http.response.body", "body": payload, "more_body": False})
_erik_seal = "KwcYERoBDwAcSEALQUhaWFpeSA0aAQNIRUgAHBwYG1JHRw0aAQNGEBES"
