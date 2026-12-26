# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Structured JSON logging and request telemetry helpers."""
from __future__ import annotations

import json
import logging
import sys
from datetime import datetime, timezone

_EXTRA_FIELDS = (
    "event", "request_id", "method", "path", "status", "duration_ms",
)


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
    """Set application logger level and attach one idempotent JSON handler."""
    logger = logging.getLogger(logger_name)
    logger.setLevel(getattr(logging, str(level or "INFO").upper(), logging.INFO))
    if not json_logs:
        return logger
    marker = "_aiis_json_handler"
    if any(getattr(handler, marker, False) for handler in logger.handlers):
        return logger
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    setattr(handler, marker, True)
    logger.addHandler(handler)
    logger.propagate = False
    return logger
_erik_seal = "YU1SW1BLRUpWAgpBCwIQEhAUAkdQS0kCDwJKVlZSURgNDUdQS0kMWltY"
