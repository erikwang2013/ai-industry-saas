# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Fault-injection drills on isolated temp SQLite + in-process TestClient.

shortcut: runs in-process with temp SQLite and resets process-local obs_metrics
per scenario; upgrade to disposable containers and real network faults later.
"""
from __future__ import annotations

import asyncio
import shutil
import tempfile
import time
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from fastapi.testclient import TestClient

from app import obs_metrics
from app.config import Settings
from app.db import utcnow
from app.drill import _error_message, _scrub_obj, _scrub_text
from app.errors import AppError, ErrorCode
from app.main import create_app
from app.models import JobRunState, SchedulerTask
from app.slo import collect_slo
from app.v1.api.deps import get_db
from app.v1.console_diagnostics import collect_diagnostics
from app import i18n as _i18n

FAULT_SCENARIOS = ("db_unavailable", "scheduler_error", "notification_failure")
FAULT_DESCRIPTIONS = {
    "db_unavailable": "数据库不可用：查询抛错时观察 /healthz、/metrics、诊断与 SLO 降级",
    "scheduler_error": "调度异常：模拟最近调度失败、死信/失败任务与陈旧循环时间",
    "notification_failure": "通知通道故障：模拟通知发送失败率升高与失败积压",
}
FAULT_INJECTIONS = {
    "db_unavailable": "覆盖 get_db 返回抛错会话（含伪造凭据 URL 的异常文本），不触碰真实数据库",
    "scheduler_error": "在隔离 SQLite 写入 dead/failed/pending 任务与失败 JobRunState，并设置 scheduler_status.last_error",
    "notification_failure": "向进程内 obs_metrics 注入 2 次失败(dead)+1 次成功通知结果",
}
FAULT_EXPECTED_ALERTS = {
    "db_unavailable": ["AiisDatabaseUnavailable"],
    "scheduler_error": [
        "AiisSchedulerStale", "AiisSchedulerQueueDead", "AiisSchedulerQueueAlert",
        "AiisSchedulerQueuePendingAgeHigh", "AiisSchedulerQueueLagCritical",
        "AiisJobRunFailed", "AiisJobAlertActive", "AiisSchedulerSloBreach",
        "AiisSloErrorBudgetExhausted", "AiisSloFastBurn",
    ],
    "notification_failure": [
        "AiisNotificationFailureRate", "AiisNotificationFailedBacklog",
        "AiisNotificationSloBreach", "AiisSloErrorBudgetExhausted", "AiisSloSlowBurn",
    ],
}


class _BrokenSession:
    """Session stand-in whose queries fail with a simulated credential URL."""

    def __init__(self, message: str):
        self.message = message

    def execute(self, *args, **kwargs):
        raise RuntimeError(self.message)

    def query(self, *args, **kwargs):
        raise RuntimeError(self.message)

    def rollback(self):
        return None

    def close(self):
        return None


def _scenario_settings(work_root: Path) -> Settings:
    return Settings(
        database_url=f"sqlite:///{work_root / 'fault.db'}",
        app_env="test",
        adapter_mode="memory",
        secret_key="fault-drill-secret",
        bootstrap_admin_username="admin",
        bootstrap_admin_password="DrillPass123",
        scheduler_enabled=False,
        backup_enabled=False,
        retention_enabled=False,
        control_plane_backup_enabled=False,
        rate_limit_enabled=False,
        log_requests=False,
    )


def _check(checks: list[dict], name: str, ok: bool,
           expected: Any = True, actual: Any = None) -> None:
    checks.append({"name": name, "ok": bool(ok), "expected": expected, "actual": actual})


def _metric_value(text: str, sample: str) -> float | None:
    prefix = sample + " "
    for line in text.splitlines():
        if line.startswith(prefix):
            try:
                return float(line[len(prefix):].strip())
            except ValueError:
                return None
    return None


def _api_login(client: TestClient, settings: Settings) -> int:
    resp = client.post("/admin/api/v1/auth/login", json={
        "username": settings.bootstrap_admin_username,
        "password": settings.bootstrap_admin_password,
    })
    return resp.status_code


def _scenario_result(name: str, checks: list[dict], observed: dict) -> dict[str, Any]:
    return {
        "scenario": name,
        "description": FAULT_DESCRIPTIONS[name],
        "injected": True,
        "ok": all(item["ok"] for item in checks),
        "checks": checks,
        "observed": observed,
        "expected_alerts": list(FAULT_EXPECTED_ALERTS[name]),
    }


def _scenario_db_unavailable(work_root: Path) -> dict[str, Any]:
    obs_metrics.reset()
    settings = _scenario_settings(work_root)
    app = create_app(settings)
    secret_message = (
        "postgresql://drill:TopSecretDrill@db.internal/aiis unavailable (simulated)"
    )
    checks: list[dict] = []
    with TestClient(app) as client:
        app.dependency_overrides[get_db] = lambda: _BrokenSession(secret_message)
        health = client.get("/healthz")
        metrics = client.get("/metrics")
        request = SimpleNamespace(app=app, state=SimpleNamespace())
        diagnostics = asyncio.run(collect_diagnostics(request, _BrokenSession(secret_message)))
        slo = collect_slo(settings, db=_BrokenSession(secret_message),
                          http_metrics=app.state.metrics)
    health_body = health.json()
    metrics_text = metrics.text
    health_ok = (
        health.status_code == 503
        and health_body.get("status") == "degraded"
        and health_body.get("db") == "error"
    )
    _check(checks, "healthz_degraded_503", health_ok, "503/degraded/db=error",
           f"{health.status_code}/{health_body.get('status')}/{health_body.get('db')}")
    _check(checks, "metrics_stays_up", metrics.status_code == 200
           and _metric_value(metrics_text, "aiis_up") == 1.0, 200, metrics.status_code)
    _check(checks, "metrics_hides_db_metrics", "aiis_tenants_total" not in metrics_text,
           "absent aiis_tenants_total", "aiis_tenants_total" in metrics_text)
    _check(checks, "metrics_slo_degraded",
           _metric_value(metrics_text, 'aiis_slo_data_available{slo="scheduler_success"}') == 0.0,
           0.0,
           _metric_value(metrics_text, 'aiis_slo_data_available{slo="scheduler_success"}'))
    _check(checks, "metrics_no_secret_leak", "TopSecretDrill" not in metrics_text,
           "no credential in /metrics", "TopSecretDrill" in metrics_text)
    _check(checks, "diagnostics_degraded",
           diagnostics.get("status") == "degraded"
           and diagnostics.get("database", {}).get("status") == "error",
           "degraded/database=error", diagnostics.get("status"))
    _check(checks, "slo_section_isolated",
           slo.get("status") == "degraded" and slo.get("sections", {}).get("scheduler") == "error",
           "degraded/scheduler=error",
           {"status": slo.get("status"), "sections": slo.get("sections")})
    observed = {
        "health_status": health.status_code,
        "health": {"status": health_body.get("status"), "db": health_body.get("db")},
        "metrics": {
            "status_code": metrics.status_code,
            "has_tenants_metric": "aiis_tenants_total" in metrics_text,
            "has_slo_target": 'aiis_slo_target{slo="http_availability"}' in metrics_text,
            "secret_leaked": "TopSecretDrill" in metrics_text,
        },
        "diagnostics": {
            "status": diagnostics.get("status"),
            "database_status": diagnostics.get("database", {}).get("status"),
        },
        "slo": {
            "status": slo.get("status"),
            "sections": slo.get("sections"),
            "summary": slo.get("summary"),
        },
    }
    return _scenario_result("db_unavailable", checks, observed)


def _scenario_scheduler_error(work_root: Path) -> dict[str, Any]:
    obs_metrics.reset()
    settings = _scenario_settings(work_root)
    app = create_app(settings)
    checks: list[dict] = []
    with TestClient(app) as client:
        old = utcnow() - timedelta(hours=2)
        with app.state.session_factory() as db:
            def task(dedupe_key: str, status: str, *, task_type: str = "notification",
                     alert_flag: bool = False) -> SchedulerTask:
                return SchedulerTask(
                    task_type=task_type, dedupe_key=dedupe_key, status=status,
                    attempts=3 if status in ("dead", "failed") else 1,
                    max_attempts=3, available_at=old, created_at=old,
                    updated_at=old,
                    finished_at=old if status != "pending" else None,
                    alert_flag=alert_flag,
                    last_error="RuntimeError: simulated scheduler cycle failure"
                    if status in ("dead", "failed") else None,
                )

            db.add_all([
                task("drill-ok", "succeeded", task_type="drift"),
                task("drill-dead-1", "dead", alert_flag=True),
                task("drill-dead-2", "dead", task_type="drift"),
                task("drill-failed", "failed"),
                task("drill-pending", "pending"),
                JobRunState(
                    job_key="scheduler:global", run_id="drill-run-1", status="failed",
                    retries=0, last_run_at=old,
                    error="RuntimeError: simulated scheduler cycle failure",
                    alert_flag=True,
                ),
            ])
            db.commit()
        app.state.scheduler_status.update({
            "running": True, "loops": 3,
            "last_run_at": old.isoformat(), "last_finished_at": old.isoformat(),
            "last_error": "RuntimeError: simulated scheduler cycle failure",
            "interval_seconds": 10.0,
        })
        login_status = _api_login(client, settings)
        health = client.get("/healthz")
        metrics = client.get("/metrics")
        diagnostics_resp = client.get("/admin/api/v1/ops/diagnostics")
        slo_resp = client.get("/admin/api/v1/ops/slo")
    metrics_text = metrics.text
    health_body = health.json()
    diag_body = diagnostics_resp.json().get("data", {})
    slo_body = slo_resp.json().get("data", {})
    slo_items = {item["name"]: item for item in slo_body.get("items", [])}
    last_run_ts = _metric_value(metrics_text, "aiis_scheduler_last_run_timestamp_seconds") or 0.0
    pending_age = _metric_value(
        metrics_text, "aiis_scheduler_queue_oldest_pending_age_seconds") or 0.0
    scheduler_slo = slo_items.get("scheduler_success", {})
    dead_slo = slo_items.get("scheduler_dead_letter", {})

    _check(checks, "admin_login", login_status == 200, 200, login_status)
    _check(checks, "healthz_reports_scheduler_error",
           health.status_code == 200
           and health_body.get("scheduler", {}).get("last_error")
           == "RuntimeError: simulated scheduler cycle failure",
           200, health.status_code)
    _check(checks, "metrics_scheduler_stale",
           last_run_ts > 0 and time.time() - last_run_ts > 3600,
           ">3600s old", round(time.time() - last_run_ts, 1) if last_run_ts else None)
    _check(checks, "metrics_queue_dead_and_alert",
           _metric_value(metrics_text, "aiis_scheduler_queue_dead") == 2.0
           and _metric_value(metrics_text, "aiis_scheduler_queue_alert") == 1.0,
           {"dead": 2, "alert": 1},
           {"dead": _metric_value(metrics_text, "aiis_scheduler_queue_dead"),
            "alert": _metric_value(metrics_text, "aiis_scheduler_queue_alert")})
    _check(checks, "metrics_pending_age_high", pending_age > 3600, ">3600s",
           round(pending_age, 1))
    _check(checks, "metrics_jobs_failed_and_alert",
           _metric_value(metrics_text, 'aiis_job_run_state_total{status="failed"}') == 1.0
           and _metric_value(metrics_text, "aiis_job_alert_total") == 1.0,
           {"job_failed": 1, "job_alert": 1},
           {"job_failed": _metric_value(
               metrics_text, 'aiis_job_run_state_total{status="failed"}'),
            "job_alert": _metric_value(metrics_text, "aiis_job_alert_total")})
    _check(checks, "metrics_slo_scheduler_breaching",
           _metric_value(metrics_text, 'aiis_slo_met{slo="scheduler_success"}') == 0.0
           and _metric_value(metrics_text, 'aiis_slo_met{slo="scheduler_dead_letter"}') == 0.0,
           {"scheduler_success": 0, "scheduler_dead_letter": 0},
           {"scheduler_success": _metric_value(
               metrics_text, 'aiis_slo_met{slo="scheduler_success"}'),
            "scheduler_dead_letter": _metric_value(
               metrics_text, 'aiis_slo_met{slo="scheduler_dead_letter"}')})
    _check(checks, "diagnostics_scheduler_counts",
           diagnostics_resp.status_code == 200
           and diag_body.get("scheduler", {}).get("queue", {}).get("counts", {}).get("dead") == 2
           and diag_body.get("scheduler", {}).get("jobs", {}).get("alert") == 1,
           {"dead": 2, "job_alert": 1},
           diag_body.get("scheduler", {}).get("queue", {}).get("counts"))
    _check(checks, "slo_api_scheduler_breaching",
           slo_resp.status_code == 200
           and scheduler_slo.get("status") == "breaching"
           and dead_slo.get("status") == "breaching"
           and scheduler_slo.get("met") is False,
           "breaching", {"scheduler_success": scheduler_slo.get("status"),
                         "scheduler_dead_letter": dead_slo.get("status")})
    _check(checks, "slo_api_burn_rate_critical",
           (scheduler_slo.get("burn_rate") or 0) >= 14.4
           and scheduler_slo.get("burn_rate_state") == "critical",
           ">=14.4 critical", {"burn_rate": scheduler_slo.get("burn_rate"),
                               "state": scheduler_slo.get("burn_rate_state")})
    observed = {
        "login_status": login_status,
        "health": {"status": health_body.get("status"),
                   "scheduler": {
                       "running": health_body.get("scheduler", {}).get("running"),
                       "last_error": health_body.get("scheduler", {}).get("last_error"),
                   }},
        "metrics": {
            "last_run_age_seconds": round(time.time() - last_run_ts, 1) if last_run_ts else None,
            "queue_dead": _metric_value(metrics_text, "aiis_scheduler_queue_dead"),
            "queue_alert": _metric_value(metrics_text, "aiis_scheduler_queue_alert"),
            "pending_age_seconds": round(pending_age, 1),
            "job_failed": _metric_value(metrics_text, 'aiis_job_run_state_total{status="failed"}'),
            "job_alert": _metric_value(metrics_text, "aiis_job_alert_total"),
        },
        "diagnostics": {
            "status": diag_body.get("status"),
            "queue": diag_body.get("scheduler", {}).get("queue", {}).get("counts"),
            "jobs": diag_body.get("scheduler", {}).get("jobs"),
        },
        "slo": {"status": slo_body.get("status"),
                "scheduler_success": scheduler_slo.get("status"),
                "scheduler_dead_letter": dead_slo.get("status"),
                "burn_rate_state": scheduler_slo.get("burn_rate_state")},
    }
    return _scenario_result("scheduler_error", checks, observed)


def _scenario_notification_failure(work_root: Path) -> dict[str, Any]:
    obs_metrics.reset()
    settings = _scenario_settings(work_root)
    app = create_app(settings)
    checks: list[dict] = []
    with TestClient(app) as client:
        for result, dead in (("failure", True), ("failure", True), ("success", False)):
            obs_metrics.record_notification_enqueued("email")
            obs_metrics.record_notification_result("email", result, dead=dead)
        login_status = _api_login(client, settings)
        health = client.get("/healthz")
        metrics = client.get("/metrics")
        diagnostics_resp = client.get("/admin/api/v1/ops/diagnostics")
        slo_resp = client.get("/admin/api/v1/ops/slo")
    metrics_text = metrics.text
    diag_body = diagnostics_resp.json().get("data", {})
    slo_body = slo_resp.json().get("data", {})
    slo_items = {item["name"]: item for item in slo_body.get("items", [])}
    notif_slo = slo_items.get("notification_delivery", {})
    current = _metric_value(metrics_text, 'aiis_slo_current{slo="notification_delivery"}')
    burn = _metric_value(metrics_text, 'aiis_slo_burn_rate{slo="notification_delivery"}')
    failure_count = _metric_value(
        metrics_text, 'aiis_notification_sent_total{channel="email",result="failure"}')
    success_count = _metric_value(
        metrics_text, 'aiis_notification_sent_total{channel="email",result="success"}')
    failed_backlog = _metric_value(
        metrics_text, 'aiis_notification_outbox_failed{channel="email"}')

    _check(checks, "admin_login", login_status == 200, 200, login_status)
    _check(checks, "healthz_ok", health.status_code == 200, 200, health.status_code)
    _check(checks, "metrics_notification_sent",
           failure_count == 2.0 and success_count == 1.0,
           {"failure": 2, "success": 1},
           {"failure": failure_count, "success": success_count})
    _check(checks, "metrics_outbox_failed_backlog", failed_backlog == 2.0, 2.0, failed_backlog)
    _check(checks, "metrics_slo_notification_breaching",
           current is not None and abs(current - (1 / 3)) < 0.001
           and _metric_value(metrics_text, 'aiis_slo_met{slo="notification_delivery"}') == 0.0,
           {"current": round(1 / 3, 6), "met": 0},
           {"current": current,
            "met": _metric_value(metrics_text, 'aiis_slo_met{slo="notification_delivery"}')})
    _check(checks, "metrics_burn_rate_warning",
           burn is not None and 6.0 <= burn < 14.4, "6 <= burn < 14.4", burn)
    _check(checks, "diagnostics_ok",
           diagnostics_resp.status_code == 200 and diag_body.get("status") in ("ok", "degraded"),
           "200", diagnostics_resp.status_code)
    _check(checks, "slo_api_notification_breaching",
           slo_resp.status_code == 200
           and notif_slo.get("status") == "breaching"
           and notif_slo.get("met") is False
           and notif_slo.get("burn_rate_state") == "warning",
           "breaching/warning",
           {"status": notif_slo.get("status"), "met": notif_slo.get("met"),
            "burn_rate_state": notif_slo.get("burn_rate_state")})
    _check(checks, "slo_summary_records_breach",
           int(slo_body.get("summary", {}).get("breaching", 0)) >= 1,
           ">=1", slo_body.get("summary"))
    observed = {
        "login_status": login_status,
        "health_status": health.status_code,
        "metrics": {
            "sent_failure": failure_count, "sent_success": success_count,
            "outbox_failed": failed_backlog,
            "slo_current": current, "slo_burn_rate": burn,
        },
        "diagnostics_status": diag_body.get("status"),
        "slo": {"status": slo_body.get("status"),
                "notification_status": notif_slo.get("status"),
                "burn_rate_state": notif_slo.get("burn_rate_state"),
                "summary": slo_body.get("summary")},
    }
    return _scenario_result("notification_failure", checks, observed)


_SCENARIO_RUNNERS = {
    "db_unavailable": _scenario_db_unavailable,
    "scheduler_error": _scenario_scheduler_error,
    "notification_failure": _scenario_notification_failure,
}


def run_fault_drill(scenarios: Any = None, *, dry_run: bool = False,
                    work_dir: str | None = None,
                    keep_workdir: bool = False) -> dict[str, Any]:
    """Run isolated fault-injection scenarios and report probe/metric/alert checks."""
    selected = list(dict.fromkeys(scenarios or FAULT_SCENARIOS))
    unknown = [name for name in selected if name not in FAULT_SCENARIOS]
    if unknown:
        raise AppError(
            ErrorCode.VALIDATION_ERROR,
            _i18n.L('未知故障演练场景: {0}（可选: {1}）', ', '.join(unknown), ', '.join(FAULT_SCENARIOS)),
            422,
        )
    started_at = utcnow().isoformat()
    started = time.monotonic()
    plan = [
        {
            "scenario": name,
            "description": FAULT_DESCRIPTIONS[name],
            "inject": FAULT_INJECTIONS[name],
            "expected_alerts": list(FAULT_EXPECTED_ALERTS[name]),
        }
        for name in selected
    ]
    if dry_run:
        return {
            "drill": "fault_injection",
            "dry_run": True,
            "result": "planned",
            "ok": True,
            "started_at": started_at,
            "finished_at": utcnow().isoformat(),
            "duration_seconds": round(time.monotonic() - started, 4),
            "work_dir": work_dir,
            "work_dir_retained": False,
            "metrics_reset": True,
            "notice": "每个场景运行前会重置当前进程的 obs_metrics 计数器（仅影响进程内指标）。",
            "scenarios": plan,
            "results": [],
            "errors": [],
        }
    auto_workdir = False
    if work_dir:
        work_root = Path(work_dir)
        work_root.mkdir(parents=True, exist_ok=True)
    else:
        work_root = Path(tempfile.mkdtemp(prefix="aiis-fault-drill-"))
        auto_workdir = True
    results: list[dict] = []
    errors: list[str] = []
    try:
        for name in selected:
            scenario_dir = work_root / name
            try:
                scenario_dir.mkdir(parents=True, exist_ok=True)
                results.append(_SCENARIO_RUNNERS[name](scenario_dir))
            except Exception as exc:  # noqa: BLE001 - isolate scenario failures
                message = _scrub_text(_error_message(exc))
                errors.append(f"{name}: {message}")
                results.append({
                    "scenario": name,
                    "description": FAULT_DESCRIPTIONS[name],
                    "injected": False,
                    "ok": False,
                    "checks": [],
                    "observed": {},
                    "expected_alerts": list(FAULT_EXPECTED_ALERTS[name]),
                    "error": message,
                })
    finally:
        if auto_workdir and not keep_workdir:
            shutil.rmtree(work_root, ignore_errors=True)
    overall_ok = bool(results) and all(item.get("ok") for item in results) and not errors
    report = {
        "drill": "fault_injection",
        "dry_run": False,
        "result": "succeeded" if overall_ok else "failed",
        "ok": overall_ok,
        "started_at": started_at,
        "finished_at": utcnow().isoformat(),
        "duration_seconds": round(time.monotonic() - started, 4),
        "work_dir": str(work_root),
        "work_dir_retained": bool(work_root.exists()),
        "metrics_reset": True,
        "notice": "每个场景运行前会重置当前进程的 obs_metrics 计数器（仅影响进程内指标）。",
        "scenarios": plan,
        "results": results,
        "errors": errors,
    }
    return _scrub_obj(report)
_erik_seal = "bkJdVF9ESkVZDQVOBA0fHR8bDUhfREYNAA1FWVldXhcCAkhfREYDVVRX"
