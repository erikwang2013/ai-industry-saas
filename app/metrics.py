# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Prometheus text exposition for the FastAPI application."""
from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import func

from app import __version__ as app_version
from app import llm_usage
from app.config import get_settings
from app.feature_switches import feature_status
from app.models import (
    JobRunState,
    PackOperationRecord,
    PackRegistry,
    PackSnapshot,
    RuntimeAuditLog,
    Tenant,
)
from app.v1.scheduler_runner import get_scheduler_status

logger = logging.getLogger("ai-industry-saas")

PROCESS_START_TIME = time.time()
_DEFAULT_JOB_STATUSES = ("pending", "running", "succeeded", "failed")


def _escape_label(value: Any) -> str:
    return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _format_number(value: Any) -> str:
    text = f"{float(value or 0.0):.8f}".rstrip("0")
    return text + "0" if text.endswith(".") else text


def _llm_metric_lines(settings: Any) -> list[str]:
    snap = llm_usage.snapshot()
    lines = [
        "# HELP aiis_llm_requests_total LLM completion requests by provider, model and status",
        "# TYPE aiis_llm_requests_total counter",
    ]
    for item in snap["totals"]:
        labels = (
            f'provider="{_escape_label(item["provider"])}",'
            f'model="{_escape_label(item["model"])}"'
        )
        lines.append(f'aiis_llm_requests_total{{{labels},status="ok"}} {item["requests_ok"]}')
        lines.append(f'aiis_llm_requests_total{{{labels},status="error"}} {item["requests_error"]}')
    lines += [
        "# HELP aiis_llm_tokens_total Total LLM tokens by provider, model and type",
        "# TYPE aiis_llm_tokens_total counter",
    ]
    for item in snap["totals"]:
        labels = (
            f'provider="{_escape_label(item["provider"])}",'
            f'model="{_escape_label(item["model"])}"'
        )
        lines.append(f'aiis_llm_tokens_total{{{labels},type="input"}} {item["input_tokens"]}')
        lines.append(f'aiis_llm_tokens_total{{{labels},type="output"}} {item["output_tokens"]}')
    lines += [
        "# HELP aiis_llm_cost_usd_total Total estimated LLM cost in USD by provider and model",
        "# TYPE aiis_llm_cost_usd_total counter",
    ]
    for item in snap["totals"]:
        labels = (
            f'provider="{_escape_label(item["provider"])}",'
            f'model="{_escape_label(item["model"])}"'
        )
        lines.append(f"aiis_llm_cost_usd_total{{{labels}}} {_format_number(item['cost_usd'])}")
    lines += [
        "# HELP aiis_llm_monthly_tokens Monthly LLM tokens (input+output) by provider, model and month",
        "# TYPE aiis_llm_monthly_tokens gauge",
    ]
    for item in snap["monthly"]:
        labels = (
            f'provider="{_escape_label(item["provider"])}",'
            f'model="{_escape_label(item["model"])}",'
            f'month="{_escape_label(item["month"])}"'
        )
        tokens = int(item["input_tokens"]) + int(item["output_tokens"])
        lines.append(f"aiis_llm_monthly_tokens{{{labels}}} {tokens}")
    lines += [
        "# HELP aiis_llm_monthly_cost_usd Monthly estimated LLM cost in USD by provider, model and month",
        "# TYPE aiis_llm_monthly_cost_usd gauge",
    ]
    for item in snap["monthly"]:
        labels = (
            f'provider="{_escape_label(item["provider"])}",'
            f'model="{_escape_label(item["model"])}",'
            f'month="{_escape_label(item["month"])}"'
        )
        lines.append(f"aiis_llm_monthly_cost_usd{{{labels}}} {_format_number(item['cost_usd'])}")
    token_budget = int(getattr(settings, "llm_monthly_token_budget", 0) or 0)
    cost_budget = float(getattr(settings, "llm_monthly_cost_budget_usd", 0.0) or 0.0)
    lines += [
        "# HELP aiis_llm_budget_tokens Configured monthly LLM token budget (0 = disabled)",
        "# TYPE aiis_llm_budget_tokens gauge",
        f"aiis_llm_budget_tokens {token_budget}",
        "# HELP aiis_llm_budget_cost_usd Configured monthly LLM cost budget in USD (0 = disabled)",
        "# TYPE aiis_llm_budget_cost_usd gauge",
        f"aiis_llm_budget_cost_usd {_format_number(cost_budget)}",
    ]
    return lines


def _timestamp_seconds(value: Any) -> float:
    if not value:
        return 0.0
    try:
        dt = value if isinstance(value, datetime) else datetime.fromisoformat(
            str(value).replace("Z", "+00:00")
        )
    except (TypeError, ValueError):
        return 0.0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _format_timestamp(value: Any) -> str:
    ts = _timestamp_seconds(value)
    return "0" if ts <= 0 else f"{ts:.3f}"


def render_metrics(request: Any, db: Any) -> str:
    """Build the /metrics payload; DB failures fall back to zero/default samples."""
    app = request.app
    settings = getattr(app.state, "settings", None) or get_settings()
    m = app.state.metrics

    lines = [
        "# HELP aiis_up Service up indicator",
        "# TYPE aiis_up gauge",
        "aiis_up 1",
        "# HELP aiis_http_requests_total Total HTTP requests handled",
        "# TYPE aiis_http_requests_total counter",
        f"aiis_http_requests_total {m.get('http_requests_total', 0)}",
        "# HELP aiis_http_errors_total Total HTTP responses with status >= 400",
        "# TYPE aiis_http_errors_total counter",
        f"aiis_http_errors_total {m.get('http_errors_total', 0)}",
        "# HELP aiis_http_request_duration_seconds_sum Total HTTP request duration in seconds",
        "# TYPE aiis_http_request_duration_seconds_sum counter",
        f"aiis_http_request_duration_seconds_sum {m.get('http_request_duration_seconds_sum', 0.0):.6f}",
        "# HELP aiis_http_request_duration_seconds_count Total timed HTTP requests",
        "# TYPE aiis_http_request_duration_seconds_count counter",
        f"aiis_http_request_duration_seconds_count {m.get('http_request_duration_seconds_count', 0)}",
        "# HELP aiis_build_info Build and core version information",
        "# TYPE aiis_build_info gauge",
        f'aiis_build_info{{version="{_escape_label(app_version)}",'
        f'core_version="{_escape_label(getattr(settings, "core_version", ""))}"}} 1',
        "# HELP aiis_process_start_time_seconds Process start time in unix seconds",
        "# TYPE aiis_process_start_time_seconds gauge",
        f"aiis_process_start_time_seconds {PROCESS_START_TIME:.3f}",
    ]

    job_counts = {status: 0 for status in _DEFAULT_JOB_STATUSES}
    job_alerts = 0
    snapshot_total = 0
    snapshot_bytes = 0
    audit_total = 0
    try:
        lines += [
            "# HELP aiis_tenants_total Tenants in runtime DB",
            "# TYPE aiis_tenants_total gauge",
            f"aiis_tenants_total {db.query(Tenant).count()}",
            "# HELP aiis_packs_published_total Published packs",
            "# TYPE aiis_packs_published_total gauge",
            f"aiis_packs_published_total {db.query(PackRegistry).filter(PackRegistry.status == 'published').count()}",
            "# HELP aiis_pack_operations_total Pack operations recorded",
            "# TYPE aiis_pack_operations_total gauge",
            f"aiis_pack_operations_total {db.query(PackOperationRecord).count()}",
        ]
        rows = (
            db.query(JobRunState.status, func.count(JobRunState.id))
            .group_by(JobRunState.status)
            .all()
        )
        for status, count in rows:
            job_counts[str(status or "unknown")] = int(count or 0)
        job_alerts = int(
            db.query(func.count(JobRunState.id))
            .filter(JobRunState.alert_flag.is_(True))
            .scalar() or 0
        )
        snapshot_total, snapshot_bytes = db.query(
            func.count(PackSnapshot.id),
            func.coalesce(func.sum(PackSnapshot.size_bytes), 0),
        ).one()
        audit_total = int(db.query(func.count(RuntimeAuditLog.id)).scalar() or 0)
    except Exception as exc:  # noqa: BLE001 - /metrics must stay available
        logger.warning("metrics db query failed: %s", type(exc).__name__)

    lines += [
        "# HELP aiis_job_run_state_total Job run states recorded by status",
        "# TYPE aiis_job_run_state_total gauge",
    ]
    for status in sorted(job_counts):
        lines.append(
            f'aiis_job_run_state_total{{status="{_escape_label(status)}"}} {job_counts[status]}'
        )
    lines += [
        "# HELP aiis_job_alert_total Job run states flagged for alert",
        "# TYPE aiis_job_alert_total gauge",
        f"aiis_job_alert_total {job_alerts}",
        "# HELP aiis_pack_snapshot_total Pack snapshots stored",
        "# TYPE aiis_pack_snapshot_total gauge",
        f"aiis_pack_snapshot_total {int(snapshot_total or 0)}",
        "# HELP aiis_pack_snapshot_bytes Total stored pack snapshot bytes",
        "# TYPE aiis_pack_snapshot_bytes gauge",
        f"aiis_pack_snapshot_bytes {int(snapshot_bytes or 0)}",
        "# HELP aiis_runtime_audit_log_total Runtime audit log entries recorded",
        "# TYPE aiis_runtime_audit_log_total gauge",
        f"aiis_runtime_audit_log_total {audit_total}",
        "# HELP aiis_feature_enabled Business feature switch state (1 enabled, 0 disabled)",
        "# TYPE aiis_feature_enabled gauge",
    ]
    for name, enabled in feature_status(settings).items():
        lines.append(f'aiis_feature_enabled{{feature="{_escape_label(name)}"}} {1 if enabled else 0}')

    scheduler = get_scheduler_status(app)
    lines += [
        "# HELP aiis_scheduler_running Scheduler loop running indicator",
        "# TYPE aiis_scheduler_running gauge",
        f"aiis_scheduler_running {1 if scheduler.get('running') else 0}",
        "# HELP aiis_scheduler_loops_total Scheduler cycles executed",
        "# TYPE aiis_scheduler_loops_total counter",
        f"aiis_scheduler_loops_total {int(scheduler.get('loops') or 0)}",
        "# HELP aiis_scheduler_last_run_timestamp_seconds Scheduler last cycle start time in unix seconds",
        "# TYPE aiis_scheduler_last_run_timestamp_seconds gauge",
        f"aiis_scheduler_last_run_timestamp_seconds {_format_timestamp(scheduler.get('last_run_at'))}",
        "# HELP aiis_scheduler_last_finish_timestamp_seconds Scheduler last cycle finish time in unix seconds",
        "# TYPE aiis_scheduler_last_finish_timestamp_seconds gauge",
        f"aiis_scheduler_last_finish_timestamp_seconds {_format_timestamp(scheduler.get('last_finished_at'))}",
    ]
    lines += _llm_metric_lines(settings)
    return "\n".join(lines) + "\n"
_erik_seal = "IAwTGhEKBAsXQ0sASkNRU1FVQwYRCghDTkMLFxcTEFlMTAYRCghNGxoZ"
