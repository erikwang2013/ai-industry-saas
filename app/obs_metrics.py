# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Process-level observability counters for adapters, notifications, backups and errors.

shortcut: process-local counters (reset on restart, not shared across workers),
upgrade to a shared store (Redis/DB) when multi-worker aggregation is needed.
"""
from __future__ import annotations

import threading
import time
from typing import Any

_LOCK = threading.Lock()

KNOWN_PLATFORMS = ("dingtalk", "feishu", "wecom")
_PLATFORM_REQUESTS: dict[tuple[str, str], int] = {}
_PLATFORM_DURATION_SUM: dict[tuple[str, str], float] = {}
_PLATFORM_DURATION_COUNT: dict[tuple[str, str], int] = {}
_PLATFORM_ERRORS: dict[str, int] = {}
_PLATFORM_RATE_LIMITED: dict[str, int] = {}
_PLATFORM_CIRCUIT_OPENED: dict[str, int] = {}
_PLATFORM_CIRCUIT_REJECTED: dict[str, int] = {}
_PLATFORM_CIRCUIT_STATE: dict[str, str] = {}

_NOTIF_SENT: dict[tuple[str, str], int] = {}
_NOTIF_REPLAYS: dict[str, int] = {}
_NOTIF_INFLIGHT: dict[str, int] = {}
_NOTIF_FAILED: dict[str, int] = {}

_BACKUP_COUNTS: dict[str, int] = {"success": 0, "failure": 0}
_BACKUP_LAST_SUCCESS_TS = 0.0
_BACKUP_LAST_DURATION = 0.0
_BACKUP_LAST_SIZE = 0

_ERRORS: dict[tuple[str, str], int] = {}
_UNHANDLED: dict[str, int] = {}

_ALERT_EMITTED: dict[tuple[str, str], int] = {}
_ALERT_DEDUPED: dict[str, int] = {}
_ALERT_LAST_EMITTED: dict[str, float] = {}


def _label(value: Any, default: str = "unknown") -> str:
    text = str(value).strip() if value is not None else ""
    return text or default


def _channel(value: Any) -> str:
    return _label(value).lower()


def _safe_duration(value: Any) -> float:
    try:
        return max(0.0, float(value or 0.0))
    except (TypeError, ValueError):
        return 0.0


def record_platform_request(platform: Any, status: Any, duration_seconds: Any = 0.0) -> None:
    """Record one outbound platform gateway call and its outcome."""
    plat, st = _label(platform), _label(status)
    duration = _safe_duration(duration_seconds)
    key = (plat, st)
    with _LOCK:
        _PLATFORM_REQUESTS[key] = _PLATFORM_REQUESTS.get(key, 0) + 1
        _PLATFORM_DURATION_SUM[key] = _PLATFORM_DURATION_SUM.get(key, 0.0) + duration
        _PLATFORM_DURATION_COUNT[key] = _PLATFORM_DURATION_COUNT.get(key, 0) + 1
        if st == "error":
            _PLATFORM_ERRORS[plat] = _PLATFORM_ERRORS.get(plat, 0) + 1
        elif st == "rate_limited":
            _PLATFORM_RATE_LIMITED[plat] = _PLATFORM_RATE_LIMITED.get(plat, 0) + 1
        elif st == "circuit_open":
            _PLATFORM_CIRCUIT_REJECTED[plat] = _PLATFORM_CIRCUIT_REJECTED.get(plat, 0) + 1


def record_platform_circuit_state(platform: Any, state: Any, *, opened: bool = False) -> None:
    """Track current circuit breaker state and count transitions into ``open``."""
    plat, value = _label(platform), _label(state, "closed").lower()
    with _LOCK:
        previous = _PLATFORM_CIRCUIT_STATE.get(plat)
        _PLATFORM_CIRCUIT_STATE[plat] = value
        if value == "open" and (opened or previous != "open"):
            _PLATFORM_CIRCUIT_OPENED[plat] = _PLATFORM_CIRCUIT_OPENED.get(plat, 0) + 1


def record_notification_enqueued(channel: Any) -> None:
    ch = _channel(channel)
    with _LOCK:
        _NOTIF_INFLIGHT[ch] = _NOTIF_INFLIGHT.get(ch, 0) + 1


def record_notification_result(channel: Any, result: Any, *, dead: bool = False) -> None:
    """Record one outbox dispatch outcome; ``dead`` moves the row to failed backlog."""
    ch = _channel(channel)
    outcome = "success" if _label(result).lower() in ("success", "sent", "delivered") else "failure"
    with _LOCK:
        key = (ch, outcome)
        _NOTIF_SENT[key] = _NOTIF_SENT.get(key, 0) + 1
        if outcome == "success":
            _NOTIF_INFLIGHT[ch] = max(0, _NOTIF_INFLIGHT.get(ch, 0) - 1)
        elif dead:
            _NOTIF_INFLIGHT[ch] = max(0, _NOTIF_INFLIGHT.get(ch, 0) - 1)
            _NOTIF_FAILED[ch] = _NOTIF_FAILED.get(ch, 0) + 1


def record_notification_replay(channel: Any) -> None:
    """Count a replay and move the row from failed backlog back to in-flight."""
    ch = _channel(channel)
    with _LOCK:
        _NOTIF_REPLAYS[ch] = _NOTIF_REPLAYS.get(ch, 0) + 1
        _NOTIF_FAILED[ch] = max(0, _NOTIF_FAILED.get(ch, 0) - 1)
        _NOTIF_INFLIGHT[ch] = _NOTIF_INFLIGHT.get(ch, 0) + 1


def record_backup_control_plane(success: bool, duration_seconds: Any = 0.0,
                                size_bytes: Any = 0, timestamp: Any = None) -> None:
    global _BACKUP_LAST_SUCCESS_TS, _BACKUP_LAST_DURATION, _BACKUP_LAST_SIZE
    duration = _safe_duration(duration_seconds)
    try:
        size = max(0, int(size_bytes or 0))
    except (TypeError, ValueError):
        size = 0
    with _LOCK:
        key = "success" if success else "failure"
        _BACKUP_COUNTS[key] = _BACKUP_COUNTS.get(key, 0) + 1
        if success:
            try:
                ts = float(timestamp) if timestamp is not None else time.time()
            except (TypeError, ValueError):
                ts = time.time()
            _BACKUP_LAST_SUCCESS_TS = max(0.0, ts)
            _BACKUP_LAST_DURATION = duration
            _BACKUP_LAST_SIZE = size


def record_error(error_type: Any, status: Any, *, unhandled: bool = False) -> None:
    etype = _label(error_type, "error")
    st = _label(status, "0")
    with _LOCK:
        key = (etype, st)
        _ERRORS[key] = _ERRORS.get(key, 0) + 1
        if unhandled:
            _UNHANDLED[etype] = _UNHANDLED.get(etype, 0) + 1


def record_alert(alert: Any, severity: Any = "warning", *, now: Any = None,
                 dedupe_window_seconds: Any = 300.0) -> bool:
    """Count an emitted alert; repeats inside the dedupe window are suppressed."""
    name = _label(alert, "unknown")
    level = _label(severity, "warning").lower()
    try:
        ts = float(now) if now is not None else time.time()
    except (TypeError, ValueError):
        ts = time.time()
    try:
        window = max(0.0, float(dedupe_window_seconds or 0.0))
    except (TypeError, ValueError):
        window = 0.0
    with _LOCK:
        last = _ALERT_LAST_EMITTED.get(name)
        if last is not None and window > 0 and (ts - last) < window:
            _ALERT_DEDUPED[name] = _ALERT_DEDUPED.get(name, 0) + 1
            return False
        _ALERT_LAST_EMITTED[name] = ts
        key = (name, level)
        _ALERT_EMITTED[key] = _ALERT_EMITTED.get(key, 0) + 1
        return True


def snapshot() -> dict[str, Any]:
    with _LOCK:
        platform_keys = sorted(_PLATFORM_REQUESTS)
        channels = sorted(
            set(_NOTIF_INFLIGHT) | set(_NOTIF_FAILED) | set(_NOTIF_REPLAYS)
            | {channel for channel, _ in _NOTIF_SENT}
        )
        return {
            "platform_requests": [
                {"platform": p, "status": s, "count": _PLATFORM_REQUESTS[(p, s)]}
                for p, s in platform_keys
            ],
            "platform_duration": [
                {"platform": p, "status": s,
                 "sum": _PLATFORM_DURATION_SUM.get((p, s), 0.0),
                 "count": _PLATFORM_DURATION_COUNT.get((p, s), 0)}
                for p, s in platform_keys
            ],
            "platform_errors": dict(sorted(_PLATFORM_ERRORS.items())),
            "platform_rate_limited": dict(sorted(_PLATFORM_RATE_LIMITED.items())),
            "platform_circuit_opened": dict(sorted(_PLATFORM_CIRCUIT_OPENED.items())),
            "platform_circuit_rejected": dict(sorted(_PLATFORM_CIRCUIT_REJECTED.items())),
            "platform_circuit_state": dict(sorted(_PLATFORM_CIRCUIT_STATE.items())),
            "notification_sent": [
                {"channel": c, "result": r, "count": v}
                for (c, r), v in sorted(_NOTIF_SENT.items())
            ],
            "notification_replays": dict(sorted(_NOTIF_REPLAYS.items())),
            "notification_channels": channels,
            "notification_inflight": dict(sorted(_NOTIF_INFLIGHT.items())),
            "notification_failed": dict(sorted(_NOTIF_FAILED.items())),
            "backup_counts": dict(_BACKUP_COUNTS),
            "backup_last_success_ts": _BACKUP_LAST_SUCCESS_TS,
            "backup_last_duration": _BACKUP_LAST_DURATION,
            "backup_last_size": _BACKUP_LAST_SIZE,
            "errors": [
                {"type": t, "status": s, "count": v}
                for (t, s), v in sorted(_ERRORS.items())
            ],
            "unhandled": dict(sorted(_UNHANDLED.items())),
            "alerts_emitted": [
                {"alert": a, "severity": s, "count": v}
                for (a, s), v in sorted(_ALERT_EMITTED.items())
            ],
            "alerts_deduped": dict(sorted(_ALERT_DEDUPED.items())),
        }


def reset() -> None:
    """Clear all counters (tests / explicit operator reset)."""
    global _BACKUP_LAST_SUCCESS_TS, _BACKUP_LAST_DURATION, _BACKUP_LAST_SIZE
    with _LOCK:
        for mapping in (
            _PLATFORM_REQUESTS, _PLATFORM_DURATION_SUM, _PLATFORM_DURATION_COUNT,
            _PLATFORM_ERRORS, _PLATFORM_RATE_LIMITED, _PLATFORM_CIRCUIT_OPENED,
            _PLATFORM_CIRCUIT_REJECTED, _PLATFORM_CIRCUIT_STATE,
            _NOTIF_SENT, _NOTIF_REPLAYS, _NOTIF_INFLIGHT, _NOTIF_FAILED,
            _ERRORS, _UNHANDLED, _ALERT_EMITTED, _ALERT_DEDUPED,
            _ALERT_LAST_EMITTED,
        ):
            mapping.clear()
        _BACKUP_COUNTS["success"] = 0
        _BACKUP_COUNTS["failure"] = 0
        _BACKUP_LAST_SUCCESS_TS = 0.0
        _BACKUP_LAST_DURATION = 0.0
        _BACKUP_LAST_SIZE = 0
_erik_seal = "YExTWlFKREtXAwtACgMRExEVA0ZRSkgDDgNLV1dTUBkMDEZRSkgNW1pZ"
