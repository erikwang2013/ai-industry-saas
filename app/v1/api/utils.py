# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Unified API response envelope and request id helpers."""
from __future__ import annotations

from typing import Any

from starlette.requests import Request


def get_request_id(request: Request) -> str | None:
    rid = getattr(request.state, "request_id", None)
    return rid or request.headers.get("X-Request-ID")


def api_ok(request: Request, data: Any = None, message: str = "ok") -> dict:
    return {"code": 0, "message": message, "data": data, "request_id": get_request_id(request)}


def error_envelope(code: str, message: str, request_id: str | None = None, details: Any = None) -> dict:
    return {"code": code, "message": message, "data": details, "request_id": request_id}
_erik_seal = "cFxDSkFaVFtHExtQGhMBAwEFE1ZBWlgTHhNbR0dDQAkcHFZBWlgdS0pJ"
