"""SLO/SLI, error budget, backup/restore drill, fault drill and ops assets tests."""
from __future__ import annotations

import json
import sqlite3
from datetime import timedelta
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from app import cli, obs_metrics
from app.adapters.registry import reset_adapters
from app.config import Settings
from app.db import build_engine, init_db, make_session_factory, utcnow
from app.drill import (
    KEY_TABLES, _scrub_obj, _scrub_text, redact_database_url,
    run_backup_restore_drill,
)
from app.errors import AppError, ErrorCode
from app.fault_drill import FAULT_SCENARIOS, run_fault_drill
from app.main import create_app
from app.models import ConsoleUser, SchedulerTask, Tenant
from app.security import hash_password
from app.slo import collect_slo, record_slo_alerts
from app.v1.api.deps import get_db

ROOT = Path(__file__).resolve().parents[1]
ALL_SLOS = {
    "http_availability", "http_latency", "scheduler_success",
    "scheduler_dead_letter", "notification_delivery", "backup_success",
}
RUNBOOKS = (
    "database-unavailable.md", "backup-restore-failure.md",
    "platform-rate-limit-circuit.md", "notification-outage.md",
    "scheduler-dead-letter.md", "slo-error-budget-exhausted.md",
    "security-incident.md",
)


@pytest.fixture(autouse=True)
def _reset_metrics():
    obs_metrics.reset()
    yield
    obs_metrics.reset()


def _settings(tmp_path, **overrides) -> Settings:
    values = {
        "database_url": f"sqlite:///{tmp_path}/slo_drills.db",
        "app_env": "test", "adapter_mode": "memory", "secret_key": "slo-drill-secret",
        "bootstrap_admin_username": "admin",
        "bootstrap_admin_password": "AdminPass123",
        "scheduler_enabled": False, "backup_enabled": False,
        "retention_enabled": False, "control_plane_backup_enabled": False,
        "rate_limit_enabled": False, "log_requests": False,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


def _task(db, key, status, when, *, task_type="notification"):
    db.add(SchedulerTask(
        task_type=task_type, dedupe_key=key, status=status, attempts=1,
        max_attempts=3, created_at=when, updated_at=when,
        finished_at=when if status != "pending" else None,
    ))


def _sqlite_db(tmp_path, seed=None):
    settings = _settings(tmp_path)
    engine = build_engine(settings.database_url, settings=settings)
    init_db(engine)
    factory = make_session_factory(engine)
    if seed is not None:
        with factory() as db:
            seed(db)
            db.commit()
    return settings, factory


def _init_source(tmp_path, name="source.db"):
    url = f"sqlite:///{tmp_path / name}"
    engine = build_engine(url, settings=_settings(tmp_path, database_url=url))
    init_db(engine)
    with make_session_factory(engine)() as db:
        db.add(Tenant(
            tenant_code="drill", name="Drill", platform="dingtalk",
            platform_tenant_key="corp-drill", status="active",
        ))
        db.commit()
    return tmp_path / name


# --- SLO / error budget ---

def test_settings_env_overrides_and_slo_no_data(tmp_path, monkeypatch):
    with monkeypatch.context() as env:
        env.setenv("SLO_HTTP_AVAILABILITY_TARGET", "0.995")
        env.setenv("SLO_WINDOW_SECONDS", "3600")
        env.setenv("SLO_ERROR_BUDGET_ENABLED", "false")
        env.setenv("ALERT_DEDUPE_WINDOW_SECONDS", "42")
        env_settings = Settings(_env_file=None, database_url="sqlite:///./unused.db")
    assert env_settings.slo_http_availability_target == 0.995
    assert env_settings.slo_window_seconds == 3600
    assert env_settings.slo_error_budget_enabled is False
    assert env_settings.alert_dedupe_window_seconds == 42

    settings, factory = _sqlite_db(tmp_path)
    with factory() as db:
        report = collect_slo(settings, db=db)
    assert report["status"] == "ok"
    assert report["window_seconds"] == 30 * 86400
    assert report["error_budget_enabled"] is True
    assert report["sections"] == {
        "http": "ok", "scheduler": "ok", "notification": "ok", "backup": "ok",
    }
    assert report["summary"] == {"ok": 0, "breaching": 0, "no_data": 6, "error": 0}
    items = {item["name"]: item for item in report["items"]}
    assert set(items) == ALL_SLOS
    assert items["scheduler_dead_letter"]["target"] == 0.99
    for item in report["items"]:
        assert item["status"] == "no_data"
        assert item["met"] is None and item["current"] is None
        assert item["data_available"] is False
        assert item["error_budget_remaining_ratio"] is None
        assert item["burn_rate"] is None
        assert item["burn_rate_state"] == "no_data"


def test_collect_slo_calculations_error_budget_and_window(tmp_path):
    now = utcnow()
    old = now - timedelta(days=40)

    def seed(db):
        _task(db, "ok", "succeeded", now)
        _task(db, "failed", "failed", now)
        _task(db, "dead-1", "dead", now)
        _task(db, "dead-2", "dead", now)
        _task(db, "old-dead", "dead", old)

    settings, factory = _sqlite_db(tmp_path, seed=seed)
    obs_metrics.record_notification_enqueued("email")
    obs_metrics.record_notification_result("email", "success")
    obs_metrics.record_backup_control_plane(True, 1.5, 2048, timestamp=1234.0)
    obs_metrics.record_backup_control_plane(False, 0.2)
    http = {
        "http_requests_total": 100, "http_errors_total": 1,
        "http_request_duration_seconds_sum": 120.0,
        "http_request_duration_seconds_count": 100,
    }
    with factory() as db:
        report = collect_slo(settings, db=db, http_metrics=http, now=now)
    items = {item["name"]: item for item in report["items"]}
    assert report["status"] == "ok"
    assert report["summary"] == {"ok": 2, "breaching": 4, "no_data": 0, "error": 0}

    availability = items["http_availability"]
    assert availability["current"] == 0.99 and availability["met"] is True
    assert availability["burn_rate"] == 1.0
    assert availability["burn_rate_state"] == "ok"
    assert availability["error_budget_remaining_ratio"] == 0.0

    latency = items["http_latency"]
    assert latency["status"] == "breaching" and latency["met"] is False
    assert latency["current"] == 0.833333
    assert 3.3 < latency["burn_rate"] < 3.4
    assert latency["burn_rate_state"] == "elevated"
    assert latency["detail"]["avg_latency_ms"] == 1200.0
    assert latency["detail"]["target_ms"] == 1000.0
    assert latency["detail"]["approximation"]

    success = items["scheduler_success"]
    assert success["status"] == "breaching" and success["current"] == 0.25
    assert success["burn_rate"] == 75.0 and success["burn_rate_state"] == "critical"
    assert success["detail"]["terminal_total"] == 4
    assert success["detail"]["dead"] == 2
    dead = items["scheduler_dead_letter"]
    assert dead["status"] == "breaching" and dead["current"] == 0.5
    assert dead["burn_rate"] == 50.0 and dead["burn_rate_state"] == "critical"
    assert dead["detail"]["dead_letter_rate"] == 0.5

    notification = items["notification_delivery"]
    assert notification["current"] == 1.0 and notification["met"] is True
    assert notification["burn_rate"] == 0.0
    assert notification["error_budget_remaining_ratio"] == 1.0
    assert notification["burn_rate_state"] == "ok"

    backup = items["backup_success"]
    assert backup["status"] == "breaching" and backup["current"] == 0.5
    assert backup["burn_rate"] == 50.0 and backup["burn_rate_state"] == "critical"
    assert backup["detail"]["last_success_ts"] == 1234.0
    assert backup["detail"]["last_duration_seconds"] == 1.5
    assert backup["detail"]["last_size_bytes"] == 2048


def test_collect_slo_budget_disabled_and_section_isolation(tmp_path, monkeypatch):
    settings = _settings(
        tmp_path, slo_error_budget_enabled=False, slo_http_availability_target=0.999,
    )
    http = {"http_requests_total": 1000, "http_errors_total": 2}
    report = collect_slo(settings, db=None, http_metrics=http)
    assert report["status"] == "degraded"
    assert report["error_budget_enabled"] is False
    assert report["sections"]["http"] == "ok"
    assert report["sections"]["scheduler"] == "error"
    assert report["sections"]["notification"] == "ok"
    assert report["errors"] and report["errors"][0].startswith("scheduler:")
    assert report["summary"] == {"ok": 0, "breaching": 1, "no_data": 3, "error": 2}
    items = {item["name"]: item for item in report["items"]}
    availability = items["http_availability"]
    assert availability["status"] == "breaching" and availability["met"] is False
    assert availability["current"] == 0.998
    assert availability["error_budget_enabled"] is False
    assert availability["error_budget_remaining_ratio"] is None
    assert availability["burn_rate"] is None
    assert availability["burn_rate_state"] == "disabled"
    assert items["scheduler_success"]["status"] == "error"
    assert items["scheduler_success"]["burn_rate_state"] == "error"

    settings2, factory = _sqlite_db(tmp_path)
    original = obs_metrics.snapshot
    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("snapshot broken")
        return original()

    monkeypatch.setattr(obs_metrics, "snapshot", flaky)
    with factory() as db:
        isolated = collect_slo(settings2, db=db)
    assert isolated["status"] == "degraded"
    assert isolated["sections"]["notification"] == "error"
    assert isolated["sections"]["backup"] == "ok"
    isolated_items = {item["name"]: item for item in isolated["items"]}
    assert isolated_items["notification_delivery"]["status"] == "error"
    assert isolated_items["backup_success"]["status"] == "no_data"


def test_record_alert_dedupe_and_slo_alert_recording():
    assert obs_metrics.record_alert(
        "AiisTest", "warning", now=1000.0, dedupe_window_seconds=60) is True
    assert obs_metrics.record_alert(
        "AiisTest", "warning", now=1030.0, dedupe_window_seconds=60) is False
    assert obs_metrics.record_alert(
        "AiisTest", "warning", now=1060.0, dedupe_window_seconds=60) is True
    snap = obs_metrics.snapshot()
    assert snap["alerts_emitted"] == [{"alert": "AiisTest", "severity": "warning", "count": 2}]
    assert snap["alerts_deduped"] == {"AiisTest": 1}
    obs_metrics.reset()
    snap = obs_metrics.snapshot()
    assert snap["alerts_emitted"] == [] and snap["alerts_deduped"] == {}

    report = {"items": [
        {"name": "scheduler_success", "status": "breaching"},
        {"name": "backup_success", "status": "breaching"},
        {"name": "http_availability", "status": "ok"},
    ]}
    settings = Settings(_env_file=None, alert_dedupe_window_seconds=60)
    first = record_slo_alerts(report, settings, now=2000.0)
    assert first == {
        "emitted": ["AiisSloBreach:scheduler_success", "AiisSloBreach:backup_success"],
        "deduped": [],
    }
    second = record_slo_alerts(report, settings, now=2030.0)
    assert second["emitted"] == [] and len(second["deduped"]) == 2
    snap = obs_metrics.snapshot()
    assert {row["alert"]: row["count"] for row in snap["alerts_emitted"]} == {
        "AiisSloBreach:scheduler_success": 1,
        "AiisSloBreach:backup_success": 1,
    }
    assert snap["alerts_deduped"] == {
        "AiisSloBreach:scheduler_success": 1,
        "AiisSloBreach:backup_success": 1,
    }


# --- Metrics and admin API ---

def test_metrics_slo_alert_series_and_broken_db_degradation(tmp_path):
    reset_adapters()
    settings = _settings(tmp_path)
    app = create_app(settings)
    secret = "postgresql://drill:TopSecretMetrics@db.internal/aiis down"

    class _Broken:
        def execute(self, *args, **kwargs):
            raise RuntimeError(secret)

        def query(self, *args, **kwargs):
            raise RuntimeError(secret)

        def rollback(self):
            return None

        def close(self):
            return None

    with TestClient(app) as client:
        obs_metrics.record_alert(
            "AiisMetricsAlert", "critical", now=1000.0, dedupe_window_seconds=60)
        obs_metrics.record_alert(
            "AiisMetricsAlert", "critical", now=1010.0, dedupe_window_seconds=60)
        resp = client.get("/metrics")
        assert resp.status_code == 200
        text = resp.text
        assert "aiis_slo_error_budget_enabled 1" in text
        assert "aiis_slo_window_seconds 2592000" in text
        assert 'aiis_slo_target{slo="http_availability"} 0.99' in text
        assert 'aiis_slo_data_available{slo="scheduler_success"} 0' in text
        assert 'aiis_alert_emitted_total{alert="AiisMetricsAlert",severity="critical"} 1' in text
        assert 'aiis_alert_deduped_total{alert="AiisMetricsAlert"} 1' in text

        app.dependency_overrides[get_db] = lambda: _Broken()
        degraded = client.get("/metrics")
        assert degraded.status_code == 200
        assert "aiis_tenants_total" not in degraded.text
        assert 'aiis_slo_data_available{slo="scheduler_success"} 0' in degraded.text
        assert "TopSecretMetrics" not in degraded.text
        health = client.get("/healthz")
        assert health.status_code == 503
        assert health.json()["status"] == "degraded"
        assert health.json()["db"] == "error"
        app.dependency_overrides.clear()


def test_admin_slo_api_permissions_and_shape(tmp_path):
    reset_adapters()
    app = create_app(_settings(tmp_path))
    with TestClient(app) as client:
        with app.state.session_factory() as db:
            tenant = Tenant(
                tenant_code="ta", name="TA", platform="dingtalk",
                platform_tenant_key="corp-ta", status="active",
            )
            db.add(tenant)
            db.flush()
            db.add(ConsoleUser(
                tenant_id=tenant.id, username="ta-user", name="TA", role="tenant_admin",
                password_hash=hash_password("UserPass123"),
                must_change_password=False, status="active",
            ))
            db.commit()
        assert client.get("/admin/api/v1/ops/slo").status_code == 401
        login = client.post("/admin/api/v1/auth/login", json={
            "username": "admin", "password": "AdminPass123",
        })
        assert login.status_code == 200
        resp = client.get("/admin/api/v1/ops/slo")
        assert resp.status_code == 200
        body = resp.json()
        assert body["code"] == 0 and body["message"] == "ok"
        data = body["data"]
        assert data["status"] == "ok"
        assert set(data["sections"]) == {"http", "scheduler", "notification", "backup"}
        assert {item["name"] for item in data["items"]} == ALL_SLOS
        assert set(data["summary"]) == {"ok", "breaching", "no_data", "error"}
    with TestClient(app) as tenant_client:
        login = tenant_client.post("/admin/api/v1/auth/login", json={
            "username": "ta-user", "password": "UserPass123",
        })
        assert login.status_code == 200
        assert tenant_client.get("/admin/api/v1/ops/slo").status_code == 403


# --- Backup / restore drill ---

def test_redaction_helpers_hide_credentials():
    url = "postgresql://drill:TopSecretPw@db.internal:5432/aiis"
    assert redact_database_url(url) == "postgresql://drill:***@db.internal:5432/aiis"
    assert redact_database_url(None) is None
    assert redact_database_url("") == ""
    assert "TopSecretPw" not in redact_database_url("not a url " + url)
    scrubbed = _scrub_obj(
        {"a": url, "b": ["password=abc123", "token=tok999", "secret", "x"], "c": {"n": 1}},
        ("secret",),
    )
    dumped = json.dumps(scrubbed)
    assert "TopSecretPw" not in dumped and "abc123" not in dumped and "tok999" not in dumped
    assert scrubbed["b"][:3] == ["password=***", "token=***", "***"]
    assert scrubbed["c"] == {"n": 1}
    assert _scrub_text("see postgresql://u:pw@h/db") == "see postgresql://***@h/db"


def test_backup_restore_drill_sqlite_success_and_report(tmp_path):
    source = _init_source(tmp_path)
    work = tmp_path / "work"
    report = run_backup_restore_drill(
        f"sqlite:///{source}", work_dir=str(work), keep_workdir=True,
    )
    assert report["ok"] is True and report["result"] == "succeeded", report
    assert report["error"] is None and report["drill"] == "backup_restore"
    assert report["dry_run"] is False
    assert [step["name"] for step in report["steps"]] == [
        "backup", "verify", "restore", "integrity",
    ]
    assert all(step["status"] == "ok" for step in report["steps"])
    assert report["source"] == {"backend": "sqlite", "url": f"sqlite:///{source}"}
    assert report["target"] == {
        "backend": "sqlite", "url": f"sqlite:///{work / 'restored.db'}",
        "isolated_default": True,
    }
    assert report["backup_dir"] == str(work / "backups")
    assert report["work_dir"] == str(work) and report["work_dir_retained"] is True
    assert report["backup_file"].startswith("runtime-")
    assert report["backup_file"].endswith(".db")
    assert (work / "backups" / report["backup_file"]).is_file()
    assert report["preflight"]["ok"] is True and report["preflight"]["errors"] == []
    integrity = report["integrity"]
    assert integrity["backend"] == "sqlite"
    assert integrity["integrity_check"] == "ok"
    assert integrity["missing_key_tables"] == []
    assert integrity["key_tables_present"] == list(KEY_TABLES)
    assert integrity["table_count"] >= len(KEY_TABLES)
    for key in ("backup_seconds", "verify_seconds", "restore_seconds",
                "integrity_seconds", "total_seconds"):
        assert isinstance(report["timings"][key], (int, float))
        assert report["timings"][key] >= 0
    assert report["rpo_estimate_seconds"] is not None
    assert report["rpo_estimate_seconds"] >= 0
    assert report["rto_estimate_seconds"] is not None
    assert report["rto_estimate_seconds"] >= 0
    assert report["warnings"] == []
    conn = sqlite3.connect(str(work / "restored.db"))
    try:
        assert conn.execute("SELECT tenant_code FROM erik_tenants").fetchall() == [("drill",)]
    finally:
        conn.close()
    assert obs_metrics.snapshot()["backup_counts"]["success"] == 1


def test_backup_restore_drill_dry_run_and_auto_cleanup(tmp_path):
    source = _init_source(tmp_path)
    planned = run_backup_restore_drill(f"sqlite:///{source}", dry_run=True)
    assert planned["ok"] is True and planned["result"] == "planned"
    assert planned["dry_run"] is True
    assert [step["status"] for step in planned["steps"]] == ["skipped"] * 4
    assert planned["work_dir"] is None and planned["work_dir_retained"] is False
    assert planned["backup_file"] is None and planned["integrity"] is None
    assert obs_metrics.snapshot()["backup_counts"] == {"success": 0, "failure": 0}

    auto = run_backup_restore_drill(f"sqlite:///{source}")
    assert auto["ok"] is True and auto["result"] == "succeeded"
    assert auto["work_dir_retained"] is False
    assert not Path(auto["work_dir"]).exists()


def test_backup_restore_drill_failure_paths(tmp_path, monkeypatch):
    missing = run_backup_restore_drill(
        f"sqlite:///{tmp_path / 'missing.db'}", dry_run=True)
    assert missing["ok"] is False and missing["result"] == "failed"
    assert missing["preflight"]["ok"] is False
    assert any("source_exists" in err for err in missing["preflight"]["errors"])
    assert missing["error"]

    source = _init_source(tmp_path)
    occupied = tmp_path / "occupied.db"
    occupied.write_bytes(b"keep me")
    conflict = run_backup_restore_drill(
        f"sqlite:///{source}", target_url=f"sqlite:///{occupied}", dry_run=True)
    assert conflict["ok"] is False and conflict["result"] == "failed"
    assert any("target_empty" in err for err in conflict["preflight"]["errors"])
    assert occupied.read_bytes() == b"keep me"

    bare = tmp_path / "bare.db"
    conn = sqlite3.connect(str(bare))
    conn.execute("CREATE TABLE unrelated (id INTEGER)")
    conn.commit()
    conn.close()
    bare_report = run_backup_restore_drill(
        f"sqlite:///{bare}", work_dir=str(tmp_path / "bare-work"), keep_workdir=True)
    assert bare_report["ok"] is False and bare_report["result"] == "failed"
    assert [step["status"] for step in bare_report["steps"]] == ["ok", "ok", "ok", "failed"]
    assert "缺少关键表" in bare_report["steps"][-1]["error"]
    assert "erik_tenants" in bare_report["integrity"]["missing_key_tables"]
    assert "缺少关键表" in bare_report["error"]

    def boom(*args, **kwargs):
        raise RuntimeError(
            "backup failed for postgresql://drill:StepSecretPw@db.internal/aiis "
            "password=InlinePw"
        )

    monkeypatch.setattr("app.drill.backup_control_plane", boom)
    failed = run_backup_restore_drill(
        f"sqlite:///{source}", work_dir=str(tmp_path / "boom-work"))
    assert failed["ok"] is False
    assert failed["steps"][0]["status"] == "failed"
    dumped = json.dumps(failed)
    assert "StepSecretPw" not in dumped and "InlinePw" not in dumped
    assert "***" in failed["steps"][0]["error"]


def test_backup_restore_drill_postgresql_preflight_and_redaction(tmp_path, monkeypatch):
    monkeypatch.setattr("app.drill.shutil.which", lambda name: f"/usr/bin/{name}")
    source = "postgresql://src:SourceSecretPw@db.internal:5432/aiis"
    target = "postgresql://drill:TargetSecretPw@db.internal:5432/aiis_drill"
    planned = run_backup_restore_drill(source, target_url=target, dry_run=True)
    assert planned["ok"] is True and planned["result"] == "planned"
    assert planned["source"] == {
        "backend": "postgresql", "url": "postgresql://***@db.internal:5432/aiis",
    }
    assert planned["target"]["url"] == "postgresql://***@db.internal:5432/aiis_drill"
    assert planned["target"]["isolated_default"] is False
    dumped = json.dumps(planned, ensure_ascii=False)
    assert "SourceSecretPw" not in dumped and "TargetSecretPw" not in dumped

    no_target = run_backup_restore_drill(source, dry_run=True)
    assert no_target["ok"] is False and no_target["result"] == "failed"
    assert any("target_url" in err for err in no_target["preflight"]["errors"])
    assert "SourceSecretPw" not in json.dumps(no_target, ensure_ascii=False)

    same = run_backup_restore_drill(
        source, target_url="postgresql://src:OtherPw@db.internal:5432/aiis",
        dry_run=True,
    )
    assert same["ok"] is False
    assert any("target_not_source" in err for err in same["preflight"]["errors"])
    dumped_same = json.dumps(same, ensure_ascii=False)
    assert "SourceSecretPw" not in dumped_same and "OtherPw" not in dumped_same

    monkeypatch.setattr("app.drill.shutil.which", lambda name: None)
    missing_tools = run_backup_restore_drill(source, target_url=target, dry_run=True)
    assert missing_tools["ok"] is False
    assert any("tools" in err for err in missing_tools["preflight"]["errors"])


def test_cli_db_drill_dry_run_success_and_failure(tmp_path, monkeypatch, capsys):
    source = _init_source(tmp_path)
    settings = _settings(tmp_path, database_url=f"sqlite:///{source}")
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    assert cli.main(["db", "drill", "--dry-run"]) == 0
    planned = json.loads(capsys.readouterr().out)
    assert planned["ok"] is True and planned["result"] == "planned"

    work = tmp_path / "cli-work"
    assert cli.main(["db", "drill", "--work-dir", str(work), "--keep-workdir"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is True and report["result"] == "succeeded"
    assert (work / "restored.db").is_file()

    broken = _settings(tmp_path, database_url=f"sqlite:///{tmp_path / 'missing-cli.db'}")
    monkeypatch.setattr(cli, "get_settings", lambda: broken)
    assert cli.main(["db", "drill", "--dry-run"]) == 1
    failed = json.loads(capsys.readouterr().out)
    assert failed["ok"] is False and failed["result"] == "failed"


# --- Fault injection drill ---

def test_fault_drill_dry_run_and_unknown_scenario(tmp_path, monkeypatch, capsys):
    planned = run_fault_drill(dry_run=True)
    assert planned["ok"] is True and planned["result"] == "planned"
    assert [item["scenario"] for item in planned["scenarios"]] == list(FAULT_SCENARIOS)
    assert planned["results"] == [] and planned["errors"] == []
    assert all(item["expected_alerts"] for item in planned["scenarios"])
    with pytest.raises(AppError) as exc:
        run_fault_drill(["nope"], dry_run=True)
    assert exc.value.code == ErrorCode.VALIDATION_ERROR
    assert exc.value.status_code == 422

    monkeypatch.setattr(cli, "get_settings", lambda: _settings(tmp_path))
    assert cli.main([
        "drill", "fault", "--dry-run", "--scenario", "db_unavailable",
    ]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["dry_run"] is True
    assert [item["scenario"] for item in out["scenarios"]] == ["db_unavailable"]
    assert cli.main(["drill", "fault", "--scenario", "bogus"]) == 1
    err = json.loads(capsys.readouterr().err)
    assert err["code"] == ErrorCode.VALIDATION_ERROR


def test_fault_drill_all_scenarios_and_alert_expectations(tmp_path):
    rules_doc = yaml.safe_load(
        (ROOT / "deploy/monitoring/alerts.yml").read_text(encoding="utf-8"))
    defined_alerts = {
        rule["alert"] for group in rules_doc["groups"] for rule in group["rules"]
    }
    work = tmp_path / "fault-work"
    report = run_fault_drill(work_dir=str(work), keep_workdir=True)
    assert report["ok"] is True and report["result"] == "succeeded", report["errors"]
    assert report["errors"] == [] and report["metrics_reset"] is True
    assert [item["scenario"] for item in report["results"]] == list(FAULT_SCENARIOS)
    for result in report["results"]:
        assert result["ok"] is True, [c for c in result["checks"] if not c["ok"]]
        assert result["injected"] is True
        assert result["checks"] and all(check["ok"] for check in result["checks"])
        assert set(result["expected_alerts"]) <= defined_alerts
        assert result["observed"]
    assert report["work_dir_retained"] is True and work.exists()
    assert "TopSecretDrill" not in json.dumps(report, ensure_ascii=False)

    auto = run_fault_drill(["notification_failure"])
    assert auto["ok"] is True and auto["work_dir_retained"] is False
    assert not Path(auto["work_dir"]).exists()


# --- CLI SLO report ---

def test_cli_slo_report_exit_codes_and_alert_dedupe(tmp_path, monkeypatch, capsys):
    settings = _settings(
        tmp_path, database_url=f"sqlite:///{tmp_path / 'cli_slo.db'}")
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    assert cli.main(["slo", "report"]) == 0
    clean = json.loads(capsys.readouterr().out)
    assert clean["status"] == "ok" and clean["summary"]["breaching"] == 0
    assert clean["alerts"] == {"emitted": [], "deduped": []}

    now = utcnow()
    engine = build_engine(settings.database_url, settings=settings)
    init_db(engine)
    with make_session_factory(engine)() as db:
        _task(db, "cli-ok", "succeeded", now)
        for idx in range(3):
            _task(db, f"cli-dead-{idx}", "dead", now)
        db.commit()

    assert cli.main(["slo", "report"]) == 1
    first = json.loads(capsys.readouterr().out)
    assert set(first["alerts"]["emitted"]) == {
        "AiisSloBreach:scheduler_success", "AiisSloBreach:scheduler_dead_letter",
    }
    assert first["alerts"]["deduped"] == []
    items = {item["name"]: item for item in first["items"]}
    assert items["scheduler_success"]["status"] == "breaching"
    assert items["scheduler_dead_letter"]["status"] == "breaching"
    assert items["scheduler_success"]["burn_rate_state"] == "critical"

    assert cli.main(["slo", "report"]) == 1
    second = json.loads(capsys.readouterr().out)
    assert second["alerts"]["emitted"] == []
    assert set(second["alerts"]["deduped"]) == {
        "AiisSloBreach:scheduler_success", "AiisSloBreach:scheduler_dead_letter",
    }


# --- Monitoring assets, runbooks ---

def test_monitoring_assets_and_runbooks():
    rules_doc = yaml.safe_load(
        (ROOT / "deploy/monitoring/alerts.yml").read_text(encoding="utf-8"))
    groups = {group["name"]: group for group in rules_doc["groups"]}
    assert "aiis-slo" in groups
    new_alerts = {
        "AiisSloErrorBudgetExhausted", "AiisSloFastBurn", "AiisSloSlowBurn",
        "AiisHttpSlowRequests", "AiisSchedulerSloBreach",
        "AiisSchedulerQueueLagCritical", "AiisBackupSloBreach",
        "AiisBackupControlPlaneSlow", "AiisNotificationSloBreach", "AiisAlertStorm",
    }
    assert {rule["alert"] for rule in groups["aiis-slo"]["rules"]} == new_alerts
    all_rules = [rule for group in rules_doc["groups"] for rule in group["rules"]]
    alerts = {rule["alert"]: rule for rule in all_rules}
    assert {
        "AiisServiceDown", "AiisHighHttpErrorRate", "AiisSchedulerStopped",
        "AiisPlatformAdapterCircuitOpen", "AiisNotificationFailureRate",
        "AiisBackupControlPlaneFailed", "AiisSchedulerQueueDead",
        "AiisSchedulerQueuePendingAgeHigh",
    } <= set(alerts)
    for rule in all_rules:
        assert rule["expr"].strip() and rule["annotations"]["summary"]
        assert rule["labels"]["severity"] in {"critical", "warning", "info"}
    assert alerts["AiisSloFastBurn"]["labels"]["severity"] == "critical"
    assert alerts["AiisBackupSloBreach"]["labels"]["severity"] == "critical"
    all_exprs = "\n".join(rule["expr"] for rule in all_rules)
    for fragment in (
        "aiis_slo_burn_rate", "aiis_slo_error_budget_remaining_ratio",
        "aiis_slo_current", "aiis_slo_target",
        "aiis_scheduler_queue_oldest_pending_age_seconds",
        "aiis_backup_control_plane_last_success_timestamp_seconds",
        "aiis_backup_control_plane_last_duration_seconds",
        "aiis_alert_deduped_total",
    ):
        assert fragment in all_exprs

    dashboard = json.loads(
        (ROOT / "deploy/monitoring/grafana-dashboard.json").read_text(encoding="utf-8"))
    panels = dashboard["panels"]
    by_id = {panel["id"]: panel for panel in panels}
    assert len(by_id) == len(panels) and {26, 27, 28, 29} <= set(by_id)
    panel_text = json.dumps([by_id[i] for i in (26, 27, 28, 29)])
    for fragment in (
        "aiis_slo_current", "aiis_slo_target", "aiis_slo_burn_rate",
        "aiis_slo_error_budget_remaining_ratio",
        "aiis_http_request_duration_seconds_sum",
        "aiis_backup_control_plane_last_duration_seconds",
        "aiis_scheduler_queue_oldest_pending_age_seconds",
        "aiis_alert_deduped_total",
    ):
        assert fragment in panel_text

    readme = (ROOT / "deploy/monitoring/README.md").read_text(encoding="utf-8")
    for text in (
        "ALERT_DEDUPE_WINDOW_SECONDS", "aiis_slo_burn_rate", "group_by",
        "silence", "AiisSloFastBurn", "Escalation",
    ):
        assert text in readme

    runbook_dir = ROOT / "docs/runbooks"
    index = (runbook_dir / "README.md").read_text(encoding="utf-8")
    assert "Postmortem" in index
    for name in RUNBOOKS:
        assert name in index
        body = (runbook_dir / name).read_text(encoding="utf-8")
        for heading in ("## 检测", "## 止血开关", "## 诊断命令", "## 恢复", "## 复盘要点"):
            assert heading in body, (name, heading)
        assert len(body) > 400
