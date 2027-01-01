# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Prometheus text exposition for the FastAPI application."""
from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import func

from app import __version__ as app_version
from app import llm_usage, obs_metrics
from app.config import get_settings
from app.feature_switches import feature_status
from app.models import (
    JobRunState,
    PackOperationRecord,
    PackRegistry,
    PackSnapshot,
    RuntimeAuditLog,
    SchedulerTask,
    Tenant,
    UsageEvent,
)
from app.slo import collect_slo
from app.v1.scheduler_runner import get_scheduler_status

logger = logging.getLogger("ai-industry-saas")

PROCESS_START_TIME = time.time()
_DEFAULT_JOB_STATUSES = ("pending", "running", "succeeded", "failed")


def _escape_label(value: Any) -> str:
    return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _format_number(value: Any) -> str:
    text = f"{float(value or 0.0):.8f}".rstrip("0")
    return text + "0" if text.endswith(".") else text


def _llm_metric_lines(settings: Any, tenant_rows: list[Any] | None = None) -> list[str]:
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
        "# HELP aiis_llm_tenant_monthly_tokens Persistent monthly LLM tokens by month (tenant-aggregated)",
        "# TYPE aiis_llm_tenant_monthly_tokens gauge",
    ]
    for row in tenant_rows or []:
        labels = f'month="{_escape_label(row[0] or "")}"'
        lines.append(f"aiis_llm_tenant_monthly_tokens{{{labels}}} {int(row[1] or 0)}")
    lines += [
        "# HELP aiis_llm_tenant_monthly_cost_usd Persistent monthly LLM cost in USD by month (tenant-aggregated)",
        "# TYPE aiis_llm_tenant_monthly_cost_usd gauge",
    ]
    for row in tenant_rows or []:
        labels = f'month="{_escape_label(row[0] or "")}"'
        lines.append(
            f"aiis_llm_tenant_monthly_cost_usd{{{labels}}} {_format_number(row[2])}"
        )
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


def _platform_metric_lines() -> list[str]:
    snap = obs_metrics.snapshot()
    lines = [
        "# HELP aiis_platform_adapter_requests_total Platform adapter requests by platform and status",
        "# TYPE aiis_platform_adapter_requests_total counter",
    ]
    for item in snap["platform_requests"]:
        labels = (
            f'platform="{_escape_label(item["platform"])}",'
            f'status="{_escape_label(item["status"])}"'
        )
        lines.append(f"aiis_platform_adapter_requests_total{{{labels}}} {item['count']}")
    lines += [
        "# HELP aiis_platform_adapter_request_duration_seconds_sum Total platform adapter request duration in seconds by platform and status",
        "# TYPE aiis_platform_adapter_request_duration_seconds_sum counter",
    ]
    for item in snap["platform_duration"]:
        labels = (
            f'platform="{_escape_label(item["platform"])}",'
            f'status="{_escape_label(item["status"])}"'
        )
        lines.append(
            f"aiis_platform_adapter_request_duration_seconds_sum{{{labels}}} "
            f"{float(item['sum']):.6f}"
        )
    lines += [
        "# HELP aiis_platform_adapter_request_duration_seconds_count Timed platform adapter requests by platform and status",
        "# TYPE aiis_platform_adapter_request_duration_seconds_count counter",
    ]
    for item in snap["platform_duration"]:
        labels = (
            f'platform="{_escape_label(item["platform"])}",'
            f'status="{_escape_label(item["status"])}"'
        )
        lines.append(
            f"aiis_platform_adapter_request_duration_seconds_count{{{labels}}} {item['count']}"
        )
    counters = (
        ("aiis_platform_adapter_errors_total", "Platform adapter request errors by platform",
         snap["platform_errors"]),
        ("aiis_platform_adapter_rate_limited_total",
         "Platform adapter rate-limited responses by platform", snap["platform_rate_limited"]),
        ("aiis_platform_adapter_circuit_opened_total",
         "Platform adapter circuit breaker open transitions by platform",
         snap["platform_circuit_opened"]),
        ("aiis_platform_adapter_circuit_rejected_total",
         "Platform adapter requests rejected by an open circuit by platform",
         snap["platform_circuit_rejected"]),
    )
    for name, help_text, values in counters:
        lines += [f"# HELP {name} {help_text}", f"# TYPE {name} counter"]
        for platform in sorted(set(obs_metrics.KNOWN_PLATFORMS) | set(values)):
            lines.append(
                f'{name}{{platform="{_escape_label(platform)}"}} '
                f"{int(values.get(platform, 0))}"
            )
    states = snap["platform_circuit_state"]
    lines += [
        "# HELP aiis_platform_adapter_circuit_state Platform adapter circuit state (0=closed, 1=half_open, 2=open)",
        "# TYPE aiis_platform_adapter_circuit_state gauge",
    ]
    for platform in sorted(set(obs_metrics.KNOWN_PLATFORMS) | set(states)):
        state = states.get(platform, "closed")
        value = {"closed": 0, "half_open": 1, "open": 2}.get(state, 0)
        lines.append(
            f'aiis_platform_adapter_circuit_state{{platform="{_escape_label(platform)}"}} {value}'
        )
    return lines


def _notification_metric_lines() -> list[str]:
    snap = obs_metrics.snapshot()
    lines = [
        "# HELP aiis_notification_sent_total Notification outbox dispatch outcomes by channel and result",
        "# TYPE aiis_notification_sent_total counter",
    ]
    for item in snap["notification_sent"]:
        labels = (
            f'channel="{_escape_label(item["channel"])}",'
            f'result="{_escape_label(item["result"])}"'
        )
        lines.append(f"aiis_notification_sent_total{{{labels}}} {item['count']}")
    lines += [
        "# HELP aiis_notification_replays_total Notification outbox replay attempts by channel",
        "# TYPE aiis_notification_replays_total counter",
    ]
    for channel in snap["notification_channels"]:
        lines.append(
            f'aiis_notification_replays_total{{channel="{_escape_label(channel)}"}} '
            f"{int(snap['notification_replays'].get(channel, 0))}"
        )
    lines += [
        "# HELP aiis_notification_outbox_inflight Notification outbox records awaiting terminal delivery by channel",
        "# TYPE aiis_notification_outbox_inflight gauge",
    ]
    for channel in snap["notification_channels"]:
        lines.append(
            f'aiis_notification_outbox_inflight{{channel="{_escape_label(channel)}"}} '
            f"{int(snap['notification_inflight'].get(channel, 0))}"
        )
    lines += [
        "# HELP aiis_notification_outbox_failed Notification outbox failed/dead backlog by channel",
        "# TYPE aiis_notification_outbox_failed gauge",
    ]
    for channel in snap["notification_channels"]:
        lines.append(
            f'aiis_notification_outbox_failed{{channel="{_escape_label(channel)}"}} '
            f"{int(snap['notification_failed'].get(channel, 0))}"
        )
    return lines


def _backup_dir_info(settings: Any) -> tuple[float, int]:
    raw = str(
        getattr(settings, "control_plane_backup_dir", "")
        or getattr(settings, "snapshot_dir", "")
        or ""
    )
    if not raw:
        return 0.0, 0
    try:
        directory = Path(raw)
        if not directory.is_dir():
            return 0.0, 0
        latest: tuple[float, int] | None = None
        for item in directory.glob("runtime-*"):
            try:
                if not item.is_file():
                    continue
                stat = item.stat()
            except OSError:
                continue
            if latest is None or stat.st_mtime > latest[0]:
                latest = (stat.st_mtime, stat.st_size)
        return latest if latest is not None else (0.0, 0)
    except OSError:
        return 0.0, 0


def _backup_metric_lines(settings: Any) -> list[str]:
    snap = obs_metrics.snapshot()
    counts = snap["backup_counts"]
    last_ts = float(snap["backup_last_success_ts"] or 0.0)
    last_size = int(snap["backup_last_size"] or 0)
    if last_ts <= 0:
        last_ts, last_size = _backup_dir_info(settings)
    last_ts_sample = f"{last_ts:.3f}" if last_ts > 0 else "0"
    return [
        "# HELP aiis_backup_control_plane_total Control-plane backup attempts by result",
        "# TYPE aiis_backup_control_plane_total counter",
        f'aiis_backup_control_plane_total{{result="success"}} {int(counts.get("success", 0))}',
        f'aiis_backup_control_plane_total{{result="failure"}} {int(counts.get("failure", 0))}',
        "# HELP aiis_backup_control_plane_last_success_timestamp_seconds Last successful control-plane backup time in unix seconds",
        "# TYPE aiis_backup_control_plane_last_success_timestamp_seconds gauge",
        f"aiis_backup_control_plane_last_success_timestamp_seconds {last_ts_sample}",
        "# HELP aiis_backup_control_plane_last_duration_seconds Last successful control-plane backup duration in seconds",
        "# TYPE aiis_backup_control_plane_last_duration_seconds gauge",
        "aiis_backup_control_plane_last_duration_seconds "
        f"{_format_number(snap['backup_last_duration'])}",
        "# HELP aiis_backup_control_plane_last_size_bytes Last successful control-plane backup size in bytes",
        "# TYPE aiis_backup_control_plane_last_size_bytes gauge",
        f"aiis_backup_control_plane_last_size_bytes {last_size}",
    ]


def _error_metric_lines() -> list[str]:
    snap = obs_metrics.snapshot()
    lines = [
        "# HELP aiis_errors_total Tracked HTTP errors by type and status",
        "# TYPE aiis_errors_total counter",
    ]
    for item in snap["errors"]:
        labels = (
            f'type="{_escape_label(item["type"])}",'
            f'status="{_escape_label(item["status"])}"'
        )
        lines.append(f"aiis_errors_total{{{labels}}} {item['count']}")
    lines += [
        "# HELP aiis_unhandled_exceptions_total Unhandled HTTP exceptions by exception type",
        "# TYPE aiis_unhandled_exceptions_total counter",
    ]
    for error_type, count in snap["unhandled"].items():
        lines.append(
            f'aiis_unhandled_exceptions_total{{type="{_escape_label(error_type)}"}} {count}'
        )
    return lines


def _slo_metric_lines(settings: Any, db: Any, http_metrics: Any) -> list[str]:
    try:
        report = collect_slo(settings, db=db, http_metrics=http_metrics)
    except Exception as exc:  # noqa: BLE001 - /metrics must stay available
        logger.warning("slo evaluation failed: %s", type(exc).__name__)
        return []
    lines = [
        "# HELP aiis_slo_error_budget_enabled Whether SLO error budget reporting is enabled",
        "# TYPE aiis_slo_error_budget_enabled gauge",
        f"aiis_slo_error_budget_enabled {1 if report.get('error_budget_enabled') else 0}",
        "# HELP aiis_slo_window_seconds Configured SLO evaluation window in seconds",
        "# TYPE aiis_slo_window_seconds gauge",
        f"aiis_slo_window_seconds {int(report.get('window_seconds') or 0)}",
    ]
    fields = (
        ("aiis_slo_target", "SLO target ratio by SLO name", "target"),
        ("aiis_slo_current", "Current SLI ratio by SLO name (omitted without data)", "current"),
        ("aiis_slo_met", "Whether the SLO is currently met (1 met, 0 breaching)", "met"),
        ("aiis_slo_data_available", "Whether SLI data is available (1 yes, 0 no)", "data_available"),
        ("aiis_slo_error_budget_remaining_ratio",
         "Remaining error budget ratio by SLO name", "error_budget_remaining_ratio"),
        ("aiis_slo_burn_rate", "Error budget burn rate by SLO name", "burn_rate"),
    )
    items = report.get("items", [])
    for metric, help_text, field in fields:
        lines += [f"# HELP {metric} {help_text}", f"# TYPE {metric} gauge"]
        for item in items:
            value = item.get(field)
            if value is None:
                continue
            rendered = ("1" if value else "0") if isinstance(value, bool) else _format_number(value)
            lines.append(f'{metric}{{slo="{_escape_label(item["name"])}"}} {rendered}')
    return lines


def _alert_metric_lines() -> list[str]:
    snap = obs_metrics.snapshot()
    lines = [
        "# HELP aiis_alert_emitted_total Emitted alerts by alert name and severity",
        "# TYPE aiis_alert_emitted_total counter",
    ]
    for item in snap["alerts_emitted"]:
        labels = (
            f'alert="{_escape_label(item["alert"])}",'
            f'severity="{_escape_label(item["severity"])}"'
        )
        lines.append(f"aiis_alert_emitted_total{{{labels}}} {item['count']}")
    lines += [
        "# HELP aiis_alert_deduped_total Alerts suppressed by the dedupe window by alert name",
        "# TYPE aiis_alert_deduped_total counter",
    ]
    for name, count in snap["alerts_deduped"].items():
        lines.append(f'aiis_alert_deduped_total{{alert="{_escape_label(name)}"}} {int(count)}')
    return lines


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
        "# HELP aiis_http_server_errors_total Total HTTP responses with status >= 500",
        "# TYPE aiis_http_server_errors_total counter",
        f"aiis_http_server_errors_total {m.get('http_server_errors_total', 0)}",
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
    queue_counts = {status: 0 for status in ("pending", "running", "succeeded", "failed", "dead")}
    queue_alert = 0
    queue_oldest_pending_age = 0.0
    recent_failed_jobs = 0
    db_ok = 1
    tenant_llm_rows: list[Any] = []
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
        recent_cutoff = datetime.now(timezone.utc) - timedelta(days=1)
        recent_failed_jobs = int(
            db.query(func.count(JobRunState.id))
            .filter(JobRunState.status == "failed", JobRunState.last_run_at >= recent_cutoff)
            .scalar() or 0
        )
        snapshot_total, snapshot_bytes = db.query(
            func.count(PackSnapshot.id),
            func.coalesce(func.sum(PackSnapshot.size_bytes), 0),
        ).one()
        audit_total = int(db.query(func.count(RuntimeAuditLog.id)).scalar() or 0)
        queue_rows = (
            db.query(SchedulerTask.status, func.count(SchedulerTask.id))
            .group_by(SchedulerTask.status)
            .all()
        )
        for status, count in queue_rows:
            queue_counts[str(status or "unknown")] = int(count or 0)
        queue_alert = int(
            db.query(func.count(SchedulerTask.id))
            .filter(SchedulerTask.alert_flag.is_(True))
            .scalar() or 0
        )
        oldest_available = (
            db.query(func.min(SchedulerTask.available_at))
            .filter(SchedulerTask.status == "pending")
            .scalar()
        )
        if oldest_available is not None:
            oldest_ts = _timestamp_seconds(oldest_available)
            if oldest_ts > 0:
                queue_oldest_pending_age = max(0.0, time.time() - oldest_ts)
        tenant_llm_rows = (
            db.query(
                UsageEvent.period_month,
                func.coalesce(func.sum(UsageEvent.quantity), 0),
                func.coalesce(func.sum(UsageEvent.cost_usd), 0.0),
            )
            .filter(UsageEvent.metric == "llm_tokens")
            .group_by(UsageEvent.period_month)
            .all()
        )
    except Exception as exc:  # noqa: BLE001 - /metrics must stay available
        db_ok = 0
        logger.warning("metrics db query failed: %s", type(exc).__name__)

    lines += [
        "# HELP aiis_db_ok Database metrics render status (1 ok, 0 partial failure)",
        "# TYPE aiis_db_ok gauge",
        f"aiis_db_ok {db_ok}",
        "# HELP aiis_job_run_state_recent_failed Failed job runs whose last attempt was within 24h",
        "# TYPE aiis_job_run_state_recent_failed gauge",
        f"aiis_job_run_state_recent_failed {recent_failed_jobs}",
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
        "# HELP aiis_scheduler_queue_tasks Scheduler queue tasks by status",
        "# TYPE aiis_scheduler_queue_tasks gauge",
    ]
    for status in sorted(queue_counts):
        lines.append(
            f'aiis_scheduler_queue_tasks{{status="{_escape_label(status)}"}} '
            f"{queue_counts[status]}"
        )
    lines += [
        "# HELP aiis_scheduler_queue_dead Dead-letter scheduler queue tasks",
        "# TYPE aiis_scheduler_queue_dead gauge",
        f"aiis_scheduler_queue_dead {queue_counts.get('dead', 0)}",
        "# HELP aiis_scheduler_queue_alert Scheduler queue tasks flagged for alert",
        "# TYPE aiis_scheduler_queue_alert gauge",
        f"aiis_scheduler_queue_alert {queue_alert}",
        "# HELP aiis_scheduler_queue_oldest_pending_age_seconds Age of the oldest pending scheduler task in seconds",
        "# TYPE aiis_scheduler_queue_oldest_pending_age_seconds gauge",
        "aiis_scheduler_queue_oldest_pending_age_seconds "
        f"{_format_number(round(queue_oldest_pending_age, 3))}",
    ]
    lines += _platform_metric_lines()
    lines += _notification_metric_lines()
    lines += _backup_metric_lines(settings)
    lines += _slo_metric_lines(settings, db, m)
    lines += _alert_metric_lines()
    lines += _error_metric_lines()
    lines += _llm_metric_lines(settings, tenant_llm_rows)
    return "\n".join(lines) + "\n"
_erik_seal = "IAwTGhEKBAsXQ0sASkNRU1FVQwYRCghDTkMLFxcTEFlMTAYRCghNGxoZ"
