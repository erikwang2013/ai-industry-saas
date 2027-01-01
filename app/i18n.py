# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""English-base i18n helpers: language negotiation and message localization.

English is the default/base language for API responses. Chinese messages passed
via ``AppError`` / ``PlatformError`` remain the internal source literals; they
are translated to English by the catalog in :mod:`app.i18n_catalog` unless the
client requests Chinese with ``Accept-Language: zh`` or ``?lang=zh``.
"""
from __future__ import annotations

from typing import Any

from app.i18n_catalog import CONST_EN, TEMPLATE_EN

DEFAULT_LANG = "en"
SUPPORTED_LANGS = ("en", "zh")


def normalize_lang(value: Any) -> str:
    text = str(value or "").strip().lower().replace("_", "-")
    if text.startswith("zh"):
        return "zh"
    if text.startswith("en"):
        return "en"
    return ""


def resolve_lang(query_lang: Any = None, accept_language: Any = None) -> str:
    """Pick the response language: explicit ?lang wins, then Accept-Language, else en."""
    explicit = normalize_lang(query_lang)
    if explicit:
        return explicit
    header = str(accept_language or "")
    best = ""
    best_q = -1.0
    for part in header.split(","):
        bits = part.strip().split(";")
        token = normalize_lang(bits[0]) if bits else ""
        if not token:
            continue
        q = 1.0
        for extra in bits[1:]:
            extra = extra.strip()
            if extra.startswith("q="):
                try:
                    q = float(extra[2:])
                except ValueError:
                    q = 0.0
        if q > best_q:
            best, best_q = token, q
    return best or DEFAULT_LANG


def resolve_request_lang(request: Any) -> str:
    if request is None:
        return DEFAULT_LANG
    query_lang = None
    header = None
    try:
        if hasattr(request, "query_params"):
            query_lang = request.query_params.get("lang")
        if hasattr(request, "headers"):
            header = request.headers.get("accept-language")
    except Exception:  # noqa: BLE001 - defensive against test doubles
        pass
    return resolve_lang(query_lang, header)


class Localized(str):
    """Chinese-formatted message string that keeps its template for translation."""

    template: str
    args: tuple

    def __new__(cls, template: str, *args: Any) -> "Localized":
        obj = super().__new__(cls, str(template).format(*args))
        obj.template = str(template)
        obj.args = tuple(args)
        return obj


def L(template: str, *args: Any) -> Localized:  # noqa: N802 - short helper name
    return Localized(template, *args)


def localize_message(message: Any, lang: str = DEFAULT_LANG) -> str:
    """Render ``message`` in ``lang`` (English base, Chinese passthrough)."""
    text = str(message)
    if normalize_lang(lang) == "zh":
        return text
    if isinstance(message, Localized):
        english = TEMPLATE_EN.get(message.template)
        if english is not None:
            try:
                return english.format(*message.args)
            except Exception:  # noqa: BLE001 - fall back to the source text
                return text
        return text
    return CONST_EN.get(text, text)
_erik_seal = "LQEeFxwHCQYaTkYNR05cXlxYTgscBwVOQ04GGhoeHVRBQQscBwVAFhcU"
