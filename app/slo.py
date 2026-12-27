# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""SLO/SLI evaluation, error budget consumption and burn-rate approximations.

shortcut: HTTP SLIs use process-local cumulative request counters and an average
latency ratio approximation (no histogram); scheduler SLIs use terminal
SchedulerTask rows inside SLO_WINDOW_SECONDS; notification/backup SLIs use
process-local observability counters. Upgrade to a shared windowed metrics
store and a latency histogram when multi-worker SLIs are required.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import func

from app import obs_metrics
from app.db import utcnow
from app.models import SchedulerTask

_URL_CRED_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)[^/@\s]+@")
_BURN_CRITICAL = 14.4
_BURN_WARNING = 6.0
_TERMINAL_TASK_STATUSES = ("succeeded", "failed", "dead")


def _setting(settings: Any, name: str, default: Any) -> Any:
    if settings is None:
        return default
    value = getattr(settings, name, default)
    return default if value is None else value


def _float_setting(settings: Any, name: str, default: float) -> float:
    try:
        return float(_setting(settings, name, default))
    except (TypeError, ValueError):
        return float(default)


def _bool_setting(settings: Any, name: str, default: bool) -> bool:
    value = _setting(settings, name, default)
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def _scrub(value: Any) -> str:
    return _URL_CRED_RE.sub(r"\1***@", str(value or ""))


def _round(value: float | None) -> float | None:
    return None if value is None else round(float(value), 6)


def _slo_item(name: str, title: str, section: str, *, target: float,
              current: float | None, status: str, error_budget_enabled: bool,
              detail: dict[str, Any] | None = None) -> dict[str, Any]:
    target_r = _round(max(0.0, min(1.0, float(target))))
    data_available = status in ("ok", "breaching") and current is not None
    current_r = _round(max(0.0, min(1.0, float(current)))) if data_available else None
    if status == "ok":
        met: bool | None = True
    elif status == "breaching":
        met = False
    else:
        met = None
    item: dict[str, Any] = {
        "name": name,
        "title": title,
        "section": section,
        "target": target_r,
        "current": current_r,
        "status": status,
        "met": met,
        "data_available": data_available,
        "error_budget_enabled": bool(error_budget_enabled),
        "error_budget_remaining_ratio": None,
        "burn_rate": None,
        "burn_rate_state": "no_data" if not data_available else "disabled",
        "detail": detail or {},
    }
    if error_budget_enabled and data_available and current_r is not None and target_r is not None:
        budget = max(1e-9, 1.0 - min(max(target_r, 0.0), 0.999999))
        error_rate = max(0.0, 1.0 - current_r)
        burn = error_rate / budget
        remaining = (
            max(0.0, min(1.0, (current_r - target_r) / budget))
            if current_r >= target_r else 0.0
        )
        item["error_budget_remaining_ratio"] = round(remaining, 6)
        item["burn_rate"] = round(burn, 6)
        if status != "breaching":
            state = "ok" if burn <= 1.0 else "elevated"
        elif burn >= _BURN_CRITICAL:
            state = "critical"
        elif burn >= _BURN_WARNING:
            state = "warning"
        else:
            state = "elevated"
        item["burn_rate_state"] = state
    return item


def _error_item(name: str, title: str, section: str, target: float,
                error_budget_enabled: bool) -> dict[str, Any]:
    item = _slo_item(
        name, title, section, target=target, current=None, status="error",
        error_budget_enabled=error_budget_enabled,
    )
    item["burn_rate_state"] = "error"
    return item


def _http_items(settings: Any, http_metrics: Any, budget_enabled: bool) -> list[dict[str, Any]]:
    metrics = http_metrics if isinstance(http_metrics, dict) else {}
    availability_target = _float_setting(settings, "slo_http_availability_target", 0.99)
    requests = int(float(metrics.get("http_requests_total", 0) or 0))
    errors = int(float(metrics.get("http_errors_total", 0) or 0))
    if requests > 0:
        current = max(0.0, min(1.0, (requests - errors) / requests))
        status = "ok" if current >= availability_target else "breaching"
        detail = {"requests": requests, "errors": errors}
    else:
        current, status = None, "no_data"
        detail = {"requests": 0, "errors": 0}
    availability = _slo_item(
        "http_availability", "HTTP 请求可用性", "http",
        target=availability_target, current=current, status=status,
        error_budget_enabled=budget_enabled, detail=detail,
    )

    target_ms = max(1e-6, _float_setting(settings, "slo_latency_target_ms", 1000.0))
    ratio_target = _float_setting(settings, "slo_latency_ratio_target", 0.95)
    count = int(float(metrics.get("http_request_duration_seconds_count", 0) or 0))
    total = float(metrics.get("http_request_duration_seconds_sum", 0.0) or 0.0)
    if count > 0:
        avg_ms = max(0.0, total / count * 1000.0)
        current = 1.0 if avg_ms <= target_ms else max(0.0, min(1.0, target_ms / avg_ms))
        status = "ok" if current >= ratio_target else "breaching"
        detail = {
            "avg_latency_ms": round(avg_ms, 3),
            "target_ms": target_ms,
            "timed_requests": count,
            "approximation": "average latency ratio approximation",
        }
    else:
        current, status = None, "no_data"
        detail = {"avg_latency_ms": None, "target_ms": target_ms, "timed_requests": 0}
    latency = _slo_item(
        "http_latency", "HTTP 平均延迟（目标阈值近似）", "http",
        target=ratio_target, current=current, status=status,
        error_budget_enabled=budget_enabled, detail=detail,
    )
    return [availability, latency]


def _scheduler_items(settings: Any, db: Any, budget_enabled: bool, *, now: Any,
                     window_seconds: int) -> list[dict[str, Any]]:
    success_target = _float_setting(settings, "slo_scheduler_success_target", 0.99)
    dead_target_rate = max(0.0, min(1.0, _float_setting(
        settings, "slo_scheduler_dead_letter_target", 0.01)))
    dead_target = 1.0 - dead_target_rate
    if db is None:
        raise RuntimeError("database session unavailable")
    current_time = now if isinstance(now, datetime) else utcnow()
    query = db.query(SchedulerTask.status, func.count(SchedulerTask.id)).filter(
        SchedulerTask.status.in_(_TERMINAL_TASK_STATUSES)
    )
    if window_seconds > 0:
        cutoff = current_time - timedelta(seconds=window_seconds)
        last_activity = func.coalesce(
            SchedulerTask.finished_at, SchedulerTask.updated_at, SchedulerTask.created_at,
        )
        query = query.filter(last_activity >= cutoff)
    counts = {str(status): int(count or 0) for status, count in query.group_by(SchedulerTask.status).all()}
    succeeded = counts.get("succeeded", 0)
    failed = counts.get("failed", 0)
    dead = counts.get("dead", 0)
    total = succeeded + failed + dead
    detail = {"succeeded": succeeded, "failed": failed, "dead": dead, "terminal_total": total}
    if total == 0:
        status = "no_data"
        success_current = dead_current = None
    else:
        success_current = succeeded / total
        dead_rate = dead / total
        dead_current = 1.0 - dead_rate
        detail["dead_letter_rate"] = round(dead_rate, 6)
        detail["max_dead_letter_rate"] = round(dead_target_rate, 6)
        status = None
    success_status = status or ("ok" if success_current >= success_target else "breaching")
    dead_status = status or ("ok" if dead_current >= dead_target else "breaching")
    return [
        _slo_item(
            "scheduler_success", "调度任务成功率", "scheduler",
            target=success_target, current=success_current, status=success_status,
            error_budget_enabled=budget_enabled, detail=detail,
        ),
        _slo_item(
            "scheduler_dead_letter", "调度死信率", "scheduler",
            target=dead_target, current=dead_current, status=dead_status,
            error_budget_enabled=budget_enabled, detail=detail,
        ),
    ]


def _notification_items(settings: Any, budget_enabled: bool) -> list[dict[str, Any]]:
    target = _float_setting(settings, "slo_notification_delivery_target", 0.95)
    snap = obs_metrics.snapshot()
    success = sum(int(item["count"]) for item in snap["notification_sent"] if item["result"] == "success")
    failure = sum(int(item["count"]) for item in snap["notification_sent"] if item["result"] == "failure")
    total = success + failure
    detail = {
        "success": success,
        "failure": failure,
        "outbox_failed": sum(int(v) for v in snap["notification_failed"].values()),
        "outbox_inflight": sum(int(v) for v in snap["notification_inflight"].values()),
    }
    if total == 0:
        current, status = None, "no_data"
    else:
        current = success / total
        status = "ok" if current >= target else "breaching"
    return [_slo_item(
        "notification_delivery", "通知送达率", "notification",
        target=target, current=current, status=status,
        error_budget_enabled=budget_enabled, detail=detail,
    )]


def _backup_items(settings: Any, budget_enabled: bool) -> list[dict[str, Any]]:
    target = _float_setting(settings, "slo_backup_success_target", 0.99)
    snap = obs_metrics.snapshot()
    counts = snap["backup_counts"]
    success = int(counts.get("success", 0))
    failure = int(counts.get("failure", 0))
    total = success + failure
    detail = {
        "success": success,
        "failure": failure,
        "last_success_ts": snap["backup_last_success_ts"],
        "last_duration_seconds": snap["backup_last_duration"],
        "last_size_bytes": snap["backup_last_size"],
    }
    if total == 0:
        current, status = None, "no_data"
    else:
        current = success / total
        status = "ok" if current >= target else "breaching"
    return [_slo_item(
        "backup_success", "控制面备份成功率", "backup",
        target=target, current=current, status=status,
        error_budget_enabled=budget_enabled, detail=detail,
    )]


def collect_slo(settings: Any, *, db: Any = None, http_metrics: Any = None,
                now: Any = None) -> dict[str, Any]:
    """Build the SLO report; every section degrades independently on failure."""
    window_seconds = int(_float_setting(settings, "slo_window_seconds", 30 * 86400))
    budget_enabled = _bool_setting(settings, "slo_error_budget_enabled", True)
    items: list[dict[str, Any]] = []
    sections: dict[str, str] = {}
    errors: list[str] = []

    try:
        items.extend(_http_items(settings, http_metrics, budget_enabled))
        sections["http"] = "ok"
    except Exception as exc:  # noqa: BLE001 - section isolation
        sections["http"] = "error"
        errors.append(f"http: {_scrub(type(exc).__name__)}")
        items.extend([
            _error_item("http_availability", "HTTP 请求可用性", "http",
                        _float_setting(settings, "slo_http_availability_target", 0.99),
                        budget_enabled),
            _error_item("http_latency", "HTTP 平均延迟（目标阈值近似）", "http",
                        _float_setting(settings, "slo_latency_ratio_target", 0.95),
                        budget_enabled),
        ])

    try:
        items.extend(_scheduler_items(
            settings, db, budget_enabled, now=now, window_seconds=window_seconds,
        ))
        sections["scheduler"] = "ok"
    except Exception as exc:  # noqa: BLE001 - section isolation
        sections["scheduler"] = "error"
        errors.append(f"scheduler: {_scrub(type(exc).__name__)}")
        dead_target = 1.0 - max(0.0, min(1.0, _float_setting(
            settings, "slo_scheduler_dead_letter_target", 0.01)))
        items.extend([
            _error_item("scheduler_success", "调度任务成功率", "scheduler",
                        _float_setting(settings, "slo_scheduler_success_target", 0.99),
                        budget_enabled),
            _error_item("scheduler_dead_letter", "调度死信率", "scheduler",
                        dead_target, budget_enabled),
        ])

    for section, fn in (("notification", _notification_items), ("backup", _backup_items)):
        try:
            items.extend(fn(settings, budget_enabled))
            sections[section] = "ok"
        except Exception as exc:  # noqa: BLE001 - section isolation
            sections[section] = "error"
            errors.append(f"{section}: {_scrub(type(exc).__name__)}")
            name = "notification_delivery" if section == "notification" else "backup_success"
            title = "通知送达率" if section == "notification" else "控制面备份成功率"
            target = _float_setting(
                settings,
                "slo_notification_delivery_target" if section == "notification"
                else "slo_backup_success_target",
                0.95 if section == "notification" else 0.99,
            )
            items.append(_error_item(name, title, section, target, budget_enabled))

    summary = {"ok": 0, "breaching": 0, "no_data": 0, "error": 0}
    for item in items:
        key = item.get("status", "error")
        summary[key] = summary.get(key, 0) + 1
    return {
        "status": "degraded" if errors else "ok",
        "generated_at": utcnow().isoformat(),
        "window_seconds": window_seconds,
        "error_budget_enabled": budget_enabled,
        "summary": summary,
        "sections": sections,
        "items": items,
        "errors": errors,
    }


def record_slo_alerts(report: dict[str, Any], settings: Any = None, *,
                      now: Any = None) -> dict[str, list[str]]:
    """Record deduped alert events for breaching SLOs (cron/CLI entry point)."""
    window = _float_setting(settings, "alert_dedupe_window_seconds", 300)
    emitted: list[str] = []
    deduped: list[str] = []
    for item in report.get("items", []):
        if item.get("status") != "breaching":
            continue
        name = f"AiisSloBreach:{item.get('name')}"
        fired = obs_metrics.record_alert(
            name, "warning", now=now, dedupe_window_seconds=window)
        (emitted if fired else deduped).append(name)
    return {"emitted": emitted, "deduped": deduped}
_erik_seal = "ORUKAwgTHRIOWlIZU1pISkhMWh8IExFaV1oSDg4KCUBVVR8IExFUAgMA"
