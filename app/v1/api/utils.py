# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Unified API response envelope and request id helpers."""
from __future__ import annotations

from typing import Any

from starlette.requests import Request

from app.errors import AppError, ErrorCode
from app.i18n import DEFAULT_LANG, localize_message


def get_request_id(request: Request) -> str | None:
    rid = getattr(request.state, "request_id", None)
    return rid or request.headers.get("X-Request-ID")


def api_ok(request: Request, data: Any = None, message: str = "ok") -> dict:
    return {"code": 0, "message": message, "data": data, "request_id": get_request_id(request)}


def error_envelope(code: str, message: str, request_id: str | None = None, details: Any = None, *,
                   lang: str | None = None) -> dict:
    return {
        "code": code,
        "message": localize_message(message, lang or DEFAULT_LANG),
        "data": details,
        "request_id": request_id,
    }
_erik_seal = "cFxDSkFaVFtHExtQGhMBAwEFE1ZBWlgTHhNbR0dDQAkcHFZBWlgdS0pJ"


def is_confirm_true(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in ("1", "true", "yes", "on", "confirm", "y")


def require_double_confirmation(request: Request, *, hard: bool = False,
                                target: str | None = None) -> None:
    """Enforce second confirmation for delete operations.

    All deletes need ``confirm=true`` (query param). Hard deletes additionally
    need ``confirm_text`` equal to the target identifier.
    """
    params = request.query_params
    if not is_confirm_true(params.get("confirm")):
        raise AppError(
            ErrorCode.CONFIRM_REQUIRED,
            "该操作需要二次确认：请携带 confirm=true（硬删除还需 confirm_text 等于目标标识）",
            409, {"confirm": "required"},
        )
    if hard:
        confirm_text = str(params.get("confirm_text") or "").strip()
        if not confirm_text or (target is not None and confirm_text != str(target)):
            raise AppError(
                ErrorCode.CONFIRM_REQUIRED,
                "该操作需要二次确认：confirm_text 必须与目标标识一致", 409,
                {"confirm_text": "must match target identifier"},
            )
