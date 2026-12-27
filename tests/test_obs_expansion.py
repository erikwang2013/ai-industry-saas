"""Observability expansion: adapter, outbox, backup, scheduler queue and error metrics."""
from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient

from app import obs_metrics
from app.adapters.base import AdapterContext, AutomationSpec, PlatformError
from app.adapters.feishu import FeishuAdapter, HttpFeishuGateway
from app.adapters.memory import MemoryAdapter
from app.config import Settings
from app.db_backup import backup_control_plane
from app.errors import AppError
from app.main import create_app
from app.models import SchedulerTask
from app.observability import JsonFormatter
from app.v1.api.deps import get_db
from app.v1.flow.notifications import NotificationService
from app.v1.pack.base_tables import BASE_TABLE_SPECS

ROOT = Path(__file__).resolve().parents[1]
TOKEN_PATH = "/open-apis/auth/v3/tenant_access_token/internal"
VALID_TRACEPARENT = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
TRACE_ID = "4bf92f3577b34da6a3ce929d0e0e4736"


@pytest.fixture(autouse=True)
def _reset_obs_metrics():
    obs_metrics.reset()
    yield
    obs_metrics.reset()


def _settings(tmp_path, **overrides) -> Settings:
    values = {
        "database_url": f"sqlite:///{tmp_path}/obs_expansion.db",
        "adapter_mode": "memory",
        "secret_key": "obs-expansion-secret",
        "bootstrap_admin_username": "admin",
        "bootstrap_admin_password": "AdminPass123",
        "app_env": "test",
        "scheduler_enabled": False,
    }
    values.update(overrides)
    return Settings(**values)


class _ListHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


async def _notification_setup(**adapter_kwargs):
    adapter = MemoryAdapter(platform="test", **adapter_kwargs)
    ctx = AdapterContext(tenant_id=1, platform="test", request_id="req-obs")
    refs = {}
    for spec in BASE_TABLE_SPECS:
        refs[spec.key] = await adapter.create_table(ctx, spec)
    return adapter, ctx, refs, NotificationService(adapter, ctx, refs)


def test_circuit_opened_counts_reopen_after_half_open():
    obs_metrics.record_platform_circuit_state("feishu", "open")
    obs_metrics.record_platform_circuit_state("feishu", "open")
    assert obs_metrics.snapshot()["platform_circuit_opened"]["feishu"] == 1
    obs_metrics.record_platform_circuit_state("feishu", "open", opened=True)
    assert obs_metrics.snapshot()["platform_circuit_opened"]["feishu"] == 2


def test_metrics_render_new_families_and_escape_labels(tmp_path):
    obs_metrics.record_platform_request("dingtalk", "ok", 0.25)
    obs_metrics.record_platform_request("wecom", "error", 0.5)
    obs_metrics.record_platform_circuit_state("wecom", "open")
    obs_metrics.record_platform_circuit_state("wecom", "open")
    obs_metrics.record_platform_request("wecom", "circuit_open", 0.0)

    obs_metrics.record_notification_enqueued("card")
    obs_metrics.record_notification_result("card", "success")
    obs_metrics.record_notification_enqueued("email")
    obs_metrics.record_notification_result("email", "failure", dead=True)
    obs_metrics.record_notification_replay("email")
    obs_metrics.record_notification_result("email", "failure", dead=True)
    bad_channel = 'weird"ch\nline\\end'
    obs_metrics.record_notification_enqueued(bad_channel)

    obs_metrics.record_backup_control_plane(True, 1.5, 2048, timestamp=1700000000.0)
    obs_metrics.record_backup_control_plane(False, 0.2)
    obs_metrics.record_error("AppError", 409)
    obs_metrics.record_error("RuntimeError", 500, unhandled=True)

    with TestClient(create_app(_settings(tmp_path))) as client:
        resp = client.get("/metrics")
    assert resp.status_code == 200
    text = resp.text

    assert 'aiis_platform_adapter_requests_total{platform="dingtalk",status="ok"} 1' in text
    assert (
        'aiis_platform_adapter_request_duration_seconds_sum'
        '{platform="dingtalk",status="ok"} 0.250000' in text
    )
    assert (
        'aiis_platform_adapter_request_duration_seconds_count'
        '{platform="dingtalk",status="ok"} 1' in text
    )
    assert 'aiis_platform_adapter_errors_total{platform="wecom"} 1' in text
    assert 'aiis_platform_adapter_errors_total{platform="feishu"} 0' in text
    assert 'aiis_platform_adapter_rate_limited_total{platform="feishu"} 0' in text
    assert 'aiis_platform_adapter_circuit_opened_total{platform="wecom"} 1' in text
    assert 'aiis_platform_adapter_circuit_rejected_total{platform="wecom"} 1' in text
    assert 'aiis_platform_adapter_circuit_state{platform="wecom"} 2' in text
    assert 'aiis_platform_adapter_circuit_state{platform="dingtalk"} 0' in text

    assert 'aiis_notification_sent_total{channel="card",result="success"} 1' in text
    assert 'aiis_notification_sent_total{channel="email",result="failure"} 2' in text
    assert 'aiis_notification_replays_total{channel="email"} 1' in text
    assert 'aiis_notification_outbox_failed{channel="email"} 1' in text
    assert 'aiis_notification_outbox_inflight{channel="email"} 0' in text
    assert 'aiis_notification_outbox_inflight{channel="weird\\"ch\\nline\\\\end"} 1' in text
    assert 'weird"ch' not in text

    assert 'aiis_backup_control_plane_total{result="success"} 1' in text
    assert 'aiis_backup_control_plane_total{result="failure"} 1' in text
    assert "aiis_backup_control_plane_last_success_timestamp_seconds 1700000000.000" in text
    assert "aiis_backup_control_plane_last_duration_seconds 1.5" in text
    assert "aiis_backup_control_plane_last_size_bytes 2048" in text

    assert 'aiis_errors_total{type="AppError",status="409"} 1' in text
    assert 'aiis_errors_total{type="RuntimeError",status="500"} 1' in text
    assert 'aiis_unhandled_exceptions_total{type="RuntimeError"} 1' in text

    assert 'aiis_scheduler_queue_tasks{status="pending"} 0' in text
    assert "aiis_scheduler_queue_dead 0" in text
    assert "aiis_scheduler_queue_alert 0" in text
    assert "aiis_scheduler_queue_oldest_pending_age_seconds 0" in text
    assert "aiis_llm_budget_tokens" in text


async def test_platform_adapter_metrics_track_success_rate_limit_circuit_and_error():
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == TOKEN_PATH:
            return httpx.Response(
                200, json={"code": 0, "tenant_access_token": "tok", "expire": 7200},
            )
        if path == "/open-apis/contact/v3/departments":
            return httpx.Response(200, json={"departments": []})
        if path.endswith("/users/u404"):
            return httpx.Response(404, json={"msg": "not found"})
        if path == "/open-apis/automation/v1/flows":
            return httpx.Response(429, json={"msg": "rate limited"})
        return httpx.Response(500, json={"msg": "unexpected"})

    gateway_settings = SimpleNamespace(
        platform_rate_limit_rps=0.0,
        platform_rate_limit_burst=10,
        platform_circuit_breaker_threshold=2,
        platform_circuit_breaker_recovery_seconds=60.0,
        feishu_app_id_ref=None,
        feishu_app_secret_ref=None,
    )
    gw = HttpFeishuGateway(
        app_id="app", app_secret="sec", base_url="https://open.feishu.test",
        transport=httpx.MockTransport(handler), max_retries=0, backoff_base=0.0,
        settings=gateway_settings,
    )
    adapter = FeishuAdapter(gateway=gw)
    ctx = AdapterContext(tenant_id=1, platform="feishu")
    try:
        assert await adapter.sync_departments(ctx) == []
        with pytest.raises(PlatformError) as not_found:
            await adapter.get_user(ctx, "u404")
        assert not_found.value.code == "NOT_FOUND"
        spec = AutomationSpec(key="A1", name="x")
        for _ in range(2):
            with pytest.raises(PlatformError) as limited:
                await adapter.create_automation(ctx, spec)
            assert limited.value.code == "PLATFORM_RATE_LIMITED"
        with pytest.raises(PlatformError) as opened:
            await adapter.create_automation(ctx, spec)
        assert opened.value.code == "PLATFORM_CIRCUIT_OPEN"
    finally:
        await gw.aclose()

    snap = obs_metrics.snapshot()
    requests = {(item["platform"], item["status"]): item["count"]
                for item in snap["platform_requests"]}
    assert requests[("feishu", "ok")] >= 2  # token fetch + departments
    assert requests[("feishu", "error")] == 1
    assert requests[("feishu", "rate_limited")] == 2
    assert requests[("feishu", "circuit_open")] == 1
    assert snap["platform_errors"]["feishu"] == 1
    assert snap["platform_rate_limited"]["feishu"] == 2
    assert snap["platform_circuit_opened"]["feishu"] == 1
    assert snap["platform_circuit_rejected"]["feishu"] == 1
    assert snap["platform_circuit_state"]["feishu"] == "open"
    duration = {(item["platform"], item["status"]): item for item in snap["platform_duration"]}
    assert duration[("feishu", "ok")]["count"] == requests[("feishu", "ok")]


async def test_notification_metrics_enqueue_failure_dead_replay_and_success():
    adapter, ctx, refs, svc = await _notification_setup(fail_on=["send_card"])
    now = datetime(2026, 3, 10, 10, 0, tzinfo=timezone.utc)
    res = await svc.resolve_recipients(
        "rule1", ["u001"], title="Hi", body="Body", object_ref="O1", channel="card", now=now,
    )
    assert obs_metrics.snapshot()["notification_inflight"]["card"] == 1
    retried = await svc.dispatch_due(now=now, max_retries=1)
    assert retried["retried"] == 1 and retried["dead"] == 0
    snap = obs_metrics.snapshot()
    assert snap["notification_sent"] == [{"channel": "card", "result": "failure", "count": 1}]
    assert snap["notification_inflight"]["card"] == 1
    assert snap["notification_failed"].get("card", 0) == 0

    dead = await svc.dispatch_due(now=now + timedelta(seconds=61), max_retries=1)
    assert dead["dead"] == 1
    snap = obs_metrics.snapshot()
    assert snap["notification_sent"][0]["count"] == 2
    assert snap["notification_inflight"]["card"] == 0
    assert snap["notification_failed"]["card"] == 1

    replayed = await svc.replay_outbox_record(
        res["records"][0]["record_id"], now=now + timedelta(seconds=120), max_retries=1,
    )
    assert replayed["record_id"]
    snap = obs_metrics.snapshot()
    assert snap["notification_replays"]["card"] == 1
    assert snap["notification_sent"][0]["count"] == 3
    assert snap["notification_failed"].get("card", 0) == 0
    assert snap["notification_inflight"]["card"] == 1

    # A healthy dispatch decrements inflight and records the success outcome.
    adapter2, ctx2, refs2, svc2 = await _notification_setup()
    await svc2.resolve_recipients(
        "rule2", ["u001"], title="Hi", body="Body", object_ref="O2", channel="email", now=now,
    )
    assert obs_metrics.snapshot()["notification_inflight"]["email"] == 1
    ok = await svc2.dispatch_due(now=now)
    assert ok["delivered"] == 1
    snap = obs_metrics.snapshot()
    assert {"channel": "email", "result": "success", "count": 1} in snap["notification_sent"]
    assert snap["notification_inflight"]["email"] == 0


def test_backup_metrics_record_success_failure_and_directory_fallback(tmp_path):
    source = tmp_path / "source.db"
    conn = sqlite3.connect(str(source))
    conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY)")
    conn.execute("INSERT INTO t (id) VALUES (1)")
    conn.commit()
    conn.close()
    backup_dir = tmp_path / "backups"
    result = backup_control_plane(f"sqlite:///{source}", backup_dir)
    snap = obs_metrics.snapshot()
    assert snap["backup_counts"] == {"success": 1, "failure": 0}
    assert snap["backup_last_success_ts"] > 0
    assert snap["backup_last_size"] == Path(result["path"]).stat().st_size
    last_ts = snap["backup_last_success_ts"]

    with pytest.raises(AppError):
        backup_control_plane(f"sqlite:///{tmp_path}/missing.db", backup_dir)
    snap = obs_metrics.snapshot()
    assert snap["backup_counts"] == {"success": 1, "failure": 1}
    assert snap["backup_last_success_ts"] == last_ts

    settings = _settings(tmp_path, control_plane_backup_dir=str(backup_dir))
    with TestClient(create_app(settings)) as client:
        text = client.get("/metrics").text
    assert 'aiis_backup_control_plane_total{result="success"} 1' in text
    assert 'aiis_backup_control_plane_total{result="failure"} 1' in text
    assert f"aiis_backup_control_plane_last_success_timestamp_seconds {last_ts:.3f}" in text
    assert f"aiis_backup_control_plane_last_size_bytes {snap['backup_last_size']}" in text

    # Without an in-process record, the metric falls back to the newest backup file.
    obs_metrics.reset()
    with TestClient(create_app(settings)) as client:
        text = client.get("/metrics").text
    assert 'aiis_backup_control_plane_total{result="success"} 0' in text
    timestamp_line = next(
        line for line in text.splitlines()
        if line.startswith("aiis_backup_control_plane_last_success_timestamp_seconds ")
    )
    assert float(timestamp_line.split()[-1]) > 0
    size_line = next(
        line for line in text.splitlines()
        if line.startswith("aiis_backup_control_plane_last_size_bytes ")
    )
    assert int(size_line.split()[-1]) > 0


def test_scheduler_queue_metrics_and_db_failure_degrade(tmp_path):
    settings = _settings(tmp_path)
    now = datetime.now(timezone.utc)
    with TestClient(create_app(settings)) as client:
        with client.app.state.session_factory() as db:
            db.add(SchedulerTask(
                task_type="notification", dedupe_key="q-pending-old", status="pending",
                attempts=0, max_attempts=3, available_at=now - timedelta(minutes=20),
                alert_flag=False,
            ))
            db.add(SchedulerTask(
                task_type="notification", dedupe_key="q-pending-new", status="pending",
                attempts=0, max_attempts=3, available_at=now + timedelta(minutes=5),
                alert_flag=False,
            ))
            db.add(SchedulerTask(
                task_type="automation", dedupe_key="q-running", status="running",
                attempts=1, max_attempts=3, available_at=now, alert_flag=True,
            ))
            db.add(SchedulerTask(
                task_type="drift", dedupe_key="q-dead", status="dead",
                attempts=3, max_attempts=3, available_at=now, alert_flag=False,
            ))
            db.commit()
        text = client.get("/metrics").text
    assert 'aiis_scheduler_queue_tasks{status="pending"} 2' in text
    assert 'aiis_scheduler_queue_tasks{status="running"} 1' in text
    assert 'aiis_scheduler_queue_tasks{status="dead"} 1' in text
    assert 'aiis_scheduler_queue_tasks{status="succeeded"} 0' in text
    assert "aiis_scheduler_queue_dead 1" in text
    assert "aiis_scheduler_queue_alert 1" in text
    age_line = next(
        line for line in text.splitlines()
        if line.startswith("aiis_scheduler_queue_oldest_pending_age_seconds ")
    )
    assert float(age_line.split()[-1]) >= 900

    # DB failure keeps queue gauges at zero and never leaks DB details.
    obs_metrics.record_platform_request("dingtalk", "ok", 0.1)
    app = create_app(_settings(tmp_path, database_url=f"sqlite:///{tmp_path}/broken.db"))

    class _BrokenDB:
        def query(self, *args, **kwargs):
            raise RuntimeError("postgresql://user:topsecret@db.internal/aiis down")

    def _broken_db():
        yield _BrokenDB()

    app.dependency_overrides[get_db] = _broken_db
    with TestClient(app) as client:
        resp = client.get("/metrics")
    assert resp.status_code == 200
    assert 'aiis_scheduler_queue_tasks{status="pending"} 0' in resp.text
    assert "aiis_scheduler_queue_dead 0" in resp.text
    assert "aiis_scheduler_queue_alert 0" in resp.text
    assert "aiis_scheduler_queue_oldest_pending_age_seconds 0" in resp.text
    assert 'aiis_platform_adapter_requests_total{platform="dingtalk",status="ok"} 1' in resp.text
    assert "topsecret" not in resp.text


def test_http_error_metrics_and_redacted_error_logs(tmp_path):
    settings = _settings(tmp_path)
    app = create_app(settings)

    @app.get("/api/v1/_obs_boom")
    async def _obs_boom():
        raise RuntimeError("boom /srv/private path password=Hunter2")

    logger = logging.getLogger("ai-industry-saas")
    handler = _ListHandler()
    previous_level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            boom = client.get(
                "/api/v1/_obs_boom",
                headers={
                    "traceparent": VALID_TRACEPARENT,
                    "Authorization": "Bearer super-secret-token",
                },
            )
            assert boom.status_code == 500
            assert "Hunter2" not in boom.text and "/srv/private" not in boom.text
            missing = client.get("/api/v1/obs-does-not-exist")
            assert missing.status_code == 404
            text = client.get("/metrics").text
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous_level)

    assert 'aiis_unhandled_exceptions_total{type="RuntimeError"} 1' in text
    assert 'aiis_errors_total{type="RuntimeError",status="500"} 1' in text
    assert 'aiis_errors_total{type="HTTPException",status="404"} 1' in text
    assert 'aiis_errors_total{type="http_status",status="500"}' not in text
    assert 'aiis_errors_total{type="http_status",status="404"}' not in text

    unhandled_records = [
        r for r in handler.records if getattr(r, "event", None) == "unhandled_error"
    ]
    assert len(unhandled_records) == 1
    record = unhandled_records[0]
    assert record.levelno == logging.ERROR
    assert getattr(record, "error_type") == "RuntimeError"
    assert getattr(record, "status") == 500
    assert getattr(record, "path") == "/api/v1/_obs_boom"
    assert getattr(record, "trace_id") == TRACE_ID
    assert getattr(record, "request_id") == boom.headers.get("X-Request-ID")
    rendered = record.getMessage() + " " + JsonFormatter().format(record)
    for secret in ("Hunter2", "/srv/private", "super-secret-token", "Bearer", "Traceback"):
        assert secret not in rendered
    assert not record.exc_info

    http_error_records = [
        r for r in handler.records
        if getattr(r, "event", None) == "http_error" and getattr(r, "status", None) == 404
    ]
    assert len(http_error_records) == 1
    assert getattr(http_error_records[0], "error_type") == "HTTPException"


def test_monitoring_assets_cover_expansion_rules_and_panels():
    rules_doc = yaml.safe_load((ROOT / "deploy/monitoring/alerts.yml").read_text(encoding="utf-8"))
    assert isinstance(rules_doc, dict) and rules_doc["groups"]
    rules = [rule for group in rules_doc["groups"] for rule in group["rules"]]
    alerts = {rule["alert"]: rule for rule in rules}
    assert {
        "AiisServiceDown", "AiisHighHttpErrorRate", "AiisHighHttpLatency",
        "AiisSchedulerStopped", "AiisJobAlertActive", "AiisFeatureSwitchDisabled",
        "AiisLlmHighErrorRate", "AiisLlmTokenBudgetExceeded",
    } <= set(alerts)
    assert {
        "AiisPlatformAdapterErrorRate", "AiisPlatformAdapterRateLimited",
        "AiisPlatformAdapterCircuitOpen", "AiisPlatformAdapterCircuitRejected",
        "AiisNotificationFailureRate", "AiisNotificationFailedBacklog",
        "AiisBackupControlPlaneFailed", "AiisBackupControlPlaneStale",
        "AiisSchedulerQueueDead", "AiisSchedulerQueueAlert",
        "AiisSchedulerQueuePendingAgeHigh", "AiisUnhandledExceptions",
    } <= set(alerts)
    for rule in rules:
        assert rule["expr"].strip()
        assert rule["labels"]["severity"] in {"critical", "warning", "info"}
        assert rule["annotations"]["summary"]
    all_exprs = "\n".join(rule["expr"] for rule in rules)
    for metric in (
        "aiis_platform_adapter_errors_total", "aiis_platform_adapter_rate_limited_total",
        "aiis_platform_adapter_circuit_state", "aiis_notification_outbox_failed",
        "aiis_notification_sent_total", "aiis_backup_control_plane_total",
        "aiis_backup_control_plane_last_success_timestamp_seconds",
        "aiis_scheduler_queue_dead", "aiis_scheduler_queue_oldest_pending_age_seconds",
        "aiis_errors_total", "aiis_unhandled_exceptions_total",
    ):
        assert metric in all_exprs

    dashboard = json.loads(
        (ROOT / "deploy/monitoring/grafana-dashboard.json").read_text(encoding="utf-8")
    )
    panels = dashboard["panels"]
    assert len(panels) >= 25
    ids = [panel["id"] for panel in panels]
    assert len(ids) == len(set(ids))
    for panel in panels:
        assert panel["type"] and panel["title"]
        grid = panel["gridPos"]
        assert {"h", "w", "x", "y"} <= set(grid)
        assert grid["x"] >= 0 and grid["y"] >= 0 and grid["x"] + grid["w"] <= 24
        assert panel["targets"] and all(t["expr"].strip() for t in panel["targets"])
    panel_text = json.dumps(panels)
    for fragment in (
        "aiis_platform_adapter_requests_total",
        "aiis_platform_adapter_errors_total", "aiis_platform_adapter_circuit_state",
        "aiis_notification_outbox_failed", "aiis_notification_sent_total",
        "aiis_notification_replays_total", "aiis_backup_control_plane_total",
        "aiis_scheduler_queue_tasks", "aiis_scheduler_queue_oldest_pending_age_seconds",
        "aiis_errors_total", "aiis_unhandled_exceptions_total",
    ):
        assert fragment in panel_text

    readme = (ROOT / "deploy/monitoring/README.md").read_text(encoding="utf-8")
    for metric in (
        "aiis_platform_adapter_requests_total", "aiis_notification_sent_total",
        "aiis_backup_control_plane_total", "aiis_scheduler_queue_tasks",
        "aiis_errors_total",
    ):
        assert metric in readme
