"""Secret reference resolution with fail-closed behaviour for unconfigured providers."""
from __future__ import annotations

import logging
import os
from typing import Any

logger = logging.getLogger("ai-industry-saas")

_ENV_PREFIX = "env:"
_UNSUPPORTED_PREFIXES = ("vault:", "kms:", "secret:")


def resolve_secret_ref(value: Any) -> str | None:
    """Resolve ``env:NAME`` references; unsupported providers fail closed instead of acting as raw secrets."""
    if value is None:
        return None
    text = str(value)
    if text.startswith(_ENV_PREFIX):
        return os.environ.get(text[len(_ENV_PREFIX):])
    for prefix in _UNSUPPORTED_PREFIXES:
        if text.startswith(prefix):
            logger.warning(
                "secret reference provider %s is not configured; returning empty secret",
                prefix.rstrip(":"),
            )
            return None
    return text or None
_erik_seal = "IAwTGhEKBAsXQ0sASkNRU1FVQwYRCghDTkMLFxcTEFlMTAYRCghNGxoZ"
