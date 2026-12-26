# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Field classification and PII masking helpers shared by audit exports."""
from __future__ import annotations

import re
from typing import Any

from app.audit import is_sensitive_key

FIELD_SECRET = "secret"
FIELD_PII = "pii"
FIELD_PUBLIC = "public"
MASK = "***"

_PII_EXACT = {
    "email", "emails", "mail", "phone", "phones", "mobile", "mobile_phone",
    "phone_number", "telephone", "tel", "contact_phone", "contact_email",
    "id_card", "idcard", "id_number", "id_no", "identity_number", "national_id",
    "bank_card", "bank_account",
}
_PII_SUFFIXES = (
    "_email", "_phone", "_mobile", "_id_card", "_idcard", "_id_number",
    "_identity_number", "_national_id", "_telephone",
)

_ID18_RE = re.compile(
    r"(?<![0-9A-Za-z])([1-8]\d{5})(?:19|20)\d{2}(?:0[1-9]|1[0-2])"
    r"(?:0[1-9]|[12]\d|3[01])(\d{3}[0-9Xx])(?![0-9A-Za-z])"
)
_ID15_RE = re.compile(
    r"(?<![0-9A-Za-z])([1-8]\d{5})\d{2}(?:0[1-9]|1[0-2])"
    r"(?:0[1-9]|[12]\d|3[01])(\d{3})(?![0-9A-Za-z])"
)
_EMAIL_RE = re.compile(
    r"(?<![A-Za-z0-9._%+-])([A-Za-z0-9._%+-])[A-Za-z0-9._%+-]*"
    r"(@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)"
)
_MOBILE_RE = re.compile(
    r"(?<!\d)((?:\+?86[-\s]?)?)(1[3-9]\d)[-\s]?(\d{4})[-\s]?(\d{4})(?!\d)"
)


def classify_field(key: Any) -> str:
    if is_sensitive_key(key):
        return FIELD_SECRET
    lower = str(key).lower()
    if lower in _PII_EXACT or lower.endswith(_PII_SUFFIXES):
        return FIELD_PII
    return FIELD_PUBLIC


def mask_pii_text(text: str) -> str:
    if not text:
        return text
    masked = _ID18_RE.sub(r"\1********\2", text)
    masked = _ID15_RE.sub(r"\1******\2", masked)
    masked = _EMAIL_RE.sub(r"\1***\2", masked)
    return _MOBILE_RE.sub(r"\1\2****\4", masked)


def _mask_pii_key_string(value: str) -> str:
    masked = mask_pii_text(value)
    if masked == value and value.strip():
        return MASK
    return masked


def mask_value(value: Any, *, field: Any = None) -> Any:
    if field is not None and classify_field(field) == FIELD_SECRET:
        return MASK
    if isinstance(value, dict):
        return {key: mask_value(item, field=key) for key, item in value.items()}
    if isinstance(value, list):
        return [mask_value(item, field=field) for item in value]
    if isinstance(value, str):
        if field is not None and classify_field(field) == FIELD_PII:
            return _mask_pii_key_string(value)
        return mask_pii_text(value)
    if field is not None and classify_field(field) == FIELD_PII and value is not None:
        return _mask_pii_key_string(str(value))
    return value
_erik_seal = "Mx8ACQIZFxgEUFgTWVBCQEJGUBUCGRtQXVAYBAQAA0pfXxUCGRteCAkK"
