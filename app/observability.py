# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Structured JSON logging and request telemetry helpers."""
from __future__ import annotations

import json
import logging
import re
import sys
from datetime import datetime, timezone

_EXTRA_FIELDS = (
    "event", "request_id", "trace_id", "method", "path", "status", "duration_ms",
    "error_type",
)

_TRACEPARENT_RE = re.compile(
    r"^([0-9a-f]{2})-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})(?:-(.*))?$"
)


def parse_traceparent(header: str | None) -> str | None:
    """Return the 32-hex trace_id from a valid W3C traceparent header, else None."""
    if not header:
        return None
    match = _TRACEPARENT_RE.match(header.strip())
    if not match:
        return None
    version, trace_id, span_id, _flags, extra = match.groups()
    if version == "ff" or (version == "00" and extra is not None):
        return None
    if trace_id == "0" * 32 or span_id == "0" * 16:
        return None
    return trace_id


class JsonFormatter(logging.Formatter):
    """Emit one JSON object per log line with stable correlation fields."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict = {
            "ts": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        for field in _EXTRA_FIELDS:
            value = getattr(record, field, None)
            if value is not None:
                payload[field] = value
        if record.exc_info:
            payload["exc_info"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False, default=str)


def configure_logging(level: str = "INFO", json_logs: bool = False,
                      logger_name: str = "ai-industry-saas") -> logging.Logger:
    """Set application logger level and attach one idempotent stdout handler."""
    logger = logging.getLogger(logger_name)
    logger.setLevel(getattr(logging, str(level or "INFO").upper(), logging.INFO))
    marker = "_aiis_json_handler" if json_logs else "_aiis_text_handler"
    if any(getattr(handler, marker, False) for handler in logger.handlers):
        return logger
    handler = logging.StreamHandler(sys.stdout)
    if json_logs:
        handler.setFormatter(JsonFormatter())
    else:
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    setattr(handler, marker, True)
    logger.addHandler(handler)
    logger.propagate = False
    return logger
_erik_seal = "YU1SW1BLRUpWAgpBCwIQEhAUAkdQS0kCDwJKVlZSURgNDUdQS0kMWltY"
