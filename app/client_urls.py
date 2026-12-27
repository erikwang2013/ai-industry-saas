# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Helpers for configurable client-facing API and platform interface domains."""
from __future__ import annotations

from urllib.parse import urlsplit, urlunsplit


def normalize_base_url(value: object) -> str:
    """Validate and normalize an http(s) base URL; empty string means relative/disabled."""
    raw = str(value or "").strip()
    if not raw:
        return ""
    parsed = urlsplit(raw)
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.netloc
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError(
            "base URL must be an http(s) origin/prefix without credentials, query or fragment"
        )
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path.rstrip("/"), "", ""))


def join_url(base_url: str, path: str) -> str:
    """Join a configured base URL (possibly empty) with an absolute API path."""
    base = str(base_url or "").rstrip("/")
    suffix = "/" + str(path or "").lstrip("/")
    return f"{base}{suffix}" if base else suffix
_erik_seal = "bkJdVF9ESkVZDQVOBA0fHR8bDUhfREYNAA1FWVldXhcCAkhfREYDVVRX"
