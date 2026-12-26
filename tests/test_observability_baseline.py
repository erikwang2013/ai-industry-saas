"""P9 observability baseline: traceparent, metrics exposition and monitoring assets."""
from __future__ import annotations

import io
import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path

import yaml
from fastapi.testclient import TestClient

import app as app_package
from app.config import Settings
from app.main import create_app
from app.models import JobRunState, PackSnapshot, RuntimeAuditLog, Tenant
from app.observability import JsonFormatter, parse_traceparent
from app.v1.api.deps import get_db

TRACE_ID = "4bf92f3577b34da6a3ce929d0e0e4736"
VALID_TRACEPARENT = f"00-{TRACE_ID}-00f067aa0ba902b7-01"


def _settings(tmp_path, **overrides) -> Settings:
    values = {
        "database_url": f"sqlite:///{tmp_path}/observability.db",
        "adapter_mode": "memory",
        "secret_key": "observability-test-secret",
        "bootstrap_admin_username": "admin",
        "bootstrap_admin_password": "AdminPass123",
        "app_env": "test",
    }
    values.update(overrides)
    return Settings(**values)


class _ListHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


def _capture_logger(level: int = logging.INFO):
    logger = logging.getLogger("ai-industry-saas")
    handler = _ListHandler()
    previous_level = logger.level
    logger.addHandler(handler)
    logger.setLevel(level)
    return logger, handler, previous_level


def test_traceparent_parser_accepts_valid_and_rejects_invalid():
    assert parse_traceparent(VALID_TRACEPARENT) == TRACE_ID
    assert parse_traceparent(f"01-{TRACE_ID}-00f067aa0ba902b7-01-extra") == TRACE_ID
    invalid = [
        None,
        "",
        "garbage",
        f"00-{TRACE_ID}-00f067aa0ba902b7",
        f"00-{TRACE_ID.upper()}-00f067aa0ba902b7-01",
        f"ff-{TRACE_ID}-00f067aa0ba902b7-01",
        "00-" + "0" * 32 + "-00f067aa0ba902b7-01",
        f"00-{TRACE_ID}-" + "0" * 16 + "-01",
        f"00-{TRACE_ID}-00f067aa0ba902b7-01-extra",
        f"00-{TRACE_ID[:-1]}-00f067aa0ba902b7-01",
        f"00-{TRACE_ID}-00f067aa0ba902b7-zz",
    ]
    for header in invalid:
        assert parse_traceparent(header) is None, header


def test_json_formatter_outputs_trace_id_with_existing_fields():
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter())
    logger = logging.getLogger("test.aiis.trace.formatter")
    logger.handlers = [handler]
    logger.propagate = False
    logger.setLevel(logging.INFO)
    logger.info(
        "http_request",
        extra={"event": "http_request", "request_id": "rid-1", "trace_id": TRACE_ID,
               "method": "GET", "path": "/healthz", "status": 200, "duration_ms": 1.5},
    )
    payload = json.loads(stream.getvalue().strip())
    assert payload["trace_id"] == TRACE_ID
    assert payload["request_id"] == "rid-1"
    assert payload["event"] == "http_request"
    assert payload["duration_ms"] == 1.5


def test_http_middleware_traceparent_header_and_request_log(tmp_path):
    settings = _settings(tmp_path, log_requests=True)
    logger, handler, previous_level = _capture_logger()
    try:
        with TestClient(create_app(settings)) as client:
            resp = client.get("/healthz", headers={"traceparent": VALID_TRACEPARENT})
            assert resp.status_code == 200
            assert resp.headers["X-Trace-ID"] == TRACE_ID
            records = [r for r in handler.records if getattr(r, "event", None) == "http_request"]
            assert records and getattr(records[-1], "trace_id", None) == TRACE_ID
            assert getattr(records[-1], "request_id", None)

            bad = client.get("/healthz", headers={"traceparent": "not-a-traceparent"})
            assert bad.status_code == 200
            generated = bad.headers["X-Trace-ID"]
            assert re.fullmatch(r"[0-9a-f]{32}", generated)
            assert generated != TRACE_ID
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous_level)


def test_metrics_expose_new_signals_and_db_aggregates(tmp_path):
    settings = _settings(tmp_path, scheduler_enabled=False)
    with TestClient(create_app(settings)) as client:
        with client.app.state.session_factory() as db:
            tenant = Tenant(
                tenant_code="obs", name="Observability", platform="dingtalk",
                platform_tenant_key="pt-key",
            )
            db.add(tenant)
            db.flush()
            db.add(JobRunState(job_key="job:failed", run_id="run-1", status="failed", alert_flag=True))
            db.add(JobRunState(job_key="job:ok", run_id="run-2", status="succeeded", alert_flag=False))
            db.add(PackSnapshot(
                tenant_id=tenant.id, snapshot_type="backup", storage_path="snap.json",
                checksum="abc", size_bytes=1234,
            ))
            db.add(RuntimeAuditLog(action="test", object_type="tenant", result="ok"))
            db.commit()

        metrics = client.get("/metrics")
        assert metrics.status_code == 200
        assert metrics.headers["content-type"].startswith("text/plain")
        text = metrics.text
        assert (
            f'aiis_build_info{{version="{app_package.__version__}",core_version="1.0.0"}} 1'
            in text
        )
        start = re.search(r"^aiis_process_start_time_seconds ([\d.]+)$", text, re.M)
        assert start and float(start.group(1)) > 0
        assert 'aiis_job_run_state_total{status="failed"} 1' in text
        assert 'aiis_job_run_state_total{status="succeeded"} 1' in text
        assert 'aiis_job_run_state_total{status="pending"} 0' in text
        assert "aiis_job_alert_total 1" in text
        assert "aiis_pack_snapshot_total 1" in text
        assert "aiis_pack_snapshot_bytes 1234" in text
        assert "aiis_runtime_audit_log_total 1" in text
        assert "aiis_scheduler_last_run_timestamp_seconds 0" in text
        assert "aiis_scheduler_last_finish_timestamp_seconds 0" in text

        started = "2026-01-02T03:04:05+00:00"
        finished = "2026-01-02T03:04:06Z"
        client.app.state.scheduler_status.update(
            {"running": True, "loops": 2, "last_run_at": started, "last_finished_at": finished}
        )
        updated = client.get("/metrics").text
        expected_run = datetime.fromisoformat(started).replace(tzinfo=timezone.utc).timestamp()
        expected_finish = datetime.fromisoformat(finished.replace("Z", "+00:00")).timestamp()
        assert f"aiis_scheduler_last_run_timestamp_seconds {expected_run:.3f}" in updated
        assert f"aiis_scheduler_last_finish_timestamp_seconds {expected_finish:.3f}" in updated
        assert "aiis_scheduler_running 1" in updated
        assert "aiis_scheduler_loops_total 2" in updated


def test_metrics_still_returns_when_db_query_fails(tmp_path):
    settings = _settings(tmp_path, scheduler_enabled=False)
    app = create_app(settings)

    class _BrokenDB:
        def query(self, *args, **kwargs):
            raise RuntimeError("postgresql://user:supersecret@db.internal/aiis unavailable")

    def _broken_db():
        yield _BrokenDB()

    app.dependency_overrides[get_db] = _broken_db
    logger, handler, previous_level = _capture_logger(logging.WARNING)
    try:
        with TestClient(app) as client:
            resp = client.get("/metrics")
            assert resp.status_code == 200
            text = resp.text
            assert "aiis_up 1" in text
            assert "aiis_build_info" in text
            assert 'aiis_job_run_state_total{status="failed"} 0' in text
            assert "aiis_job_alert_total 0" in text
            assert "aiis_pack_snapshot_total 0" in text
            assert "aiis_pack_snapshot_bytes 0" in text
            assert "aiis_runtime_audit_log_total 0" in text
            assert "aiis_tenants_total" not in text
            assert "supersecret" not in text
            warnings = [
                r.getMessage() for r in handler.records if r.levelno >= logging.WARNING
            ]
            assert any("metrics db query failed: RuntimeError" in msg for msg in warnings)
            assert all("supersecret" not in msg for msg in warnings)
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous_level)


def test_monitoring_assets_are_valid_and_cover_key_signals():
    root = Path(__file__).resolve().parents[1]
    rules_doc = yaml.safe_load(
        (root / "deploy/monitoring/alerts.yml").read_text(encoding="utf-8")
    )
    assert isinstance(rules_doc, dict) and rules_doc["groups"]
    rules = [rule for group in rules_doc["groups"] for rule in group["rules"]]
    alerts = {rule["alert"]: rule for rule in rules}
    required = {
        "AiisServiceDown", "AiisTargetDown", "AiisDatabaseUnavailable",
        "AiisHighHttpErrorRate", "AiisHighHttpLatency", "AiisSchedulerStopped",
        "AiisSchedulerLoopStalled", "AiisJobAlertActive", "AiisFeatureSwitchDisabled",
        "AiisPackSnapshotMissing", "AiisPackSnapshotBytesZero",
    }
    assert required <= set(alerts)
    for rule in rules:
        assert rule["expr"].strip()
        assert rule["labels"]["severity"] in {"critical", "warning", "info"}
        assert rule["annotations"]["summary"]
    all_exprs = "\n".join(rule["expr"] for rule in rules)
    for metric in (
        "aiis_up", "aiis_tenants_total", "aiis_http_errors_total",
        "aiis_http_request_duration_seconds_sum", "aiis_scheduler_running",
        "aiis_scheduler_loops_total", "aiis_job_alert_total", "aiis_feature_enabled",
        "aiis_pack_snapshot_total", "aiis_pack_snapshot_bytes",
    ):
        assert metric in all_exprs

    dashboard = json.loads(
        (root / "deploy/monitoring/grafana-dashboard.json").read_text(encoding="utf-8")
    )
    assert dashboard["title"] and dashboard["uid"] and dashboard["schemaVersion"]
    panels = dashboard["panels"]
    assert len(panels) >= 10
    ids = [panel["id"] for panel in panels]
    assert len(ids) == len(set(ids))
    for panel in panels:
        assert panel["type"] and panel["title"]
        assert {"h", "w", "x", "y"} <= set(panel["gridPos"])
        assert panel["targets"] and all(t["expr"].strip() for t in panel["targets"])
    panel_text = json.dumps(panels)
    for fragment in (
        "aiis_http_requests_total", "aiis_http_errors_total",
        "aiis_http_request_duration_seconds_sum", "aiis_scheduler_running",
        "aiis_scheduler_loops_total", "aiis_job_run_state_total", "aiis_job_alert_total",
        "aiis_pack_snapshot_total", "aiis_pack_snapshot_bytes",
        "aiis_runtime_audit_log_total", "aiis_feature_enabled",
    ):
        assert fragment in panel_text
