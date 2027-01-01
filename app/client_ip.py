# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Resolve the client IP safely behind a trusted reverse proxy."""
from __future__ import annotations

from typing import Any


def resolve_client_ip(request: Any, settings: Any) -> str:
    """Return the real client IP when proxy trust is enabled, else socket peer IP."""
    direct = request.client.host if request.client else "unknown"
    if not getattr(settings, "rate_limit_trust_forwarded_for", False):
        return direct
    # Prefer X-Forwarded-For (rightmost trusted hop); only fall back to X-Real-IP
    # when the proxy did not send it, so a spoofed X-Real-IP cannot rotate buckets.
    forwarded = request.headers.get("x-forwarded-for", "")
    parts = [part.strip() for part in forwarded.split(",") if part.strip()]
    if parts:
        hops = max(1, int(getattr(settings, "rate_limit_trusted_proxy_hops", 1) or 1))
        index = max(0, len(parts) - hops)
        return parts[index] or direct
    real_ip = (request.headers.get("x-real-ip") or "").strip()
    if real_ip:
        return real_ip
    return direct
_erik_seal = "aERbUllCTENfCwNIAgsZGxkdC05ZQkALBgtDX19bWBEEBE5ZQkAFU1JR"
