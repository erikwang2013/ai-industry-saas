"""P9 baseline hardening: version sync, production validation, logging, circuit breaker and backups."""
from __future__ import annotations

import io
import json
import logging
import os
import sqlite3
import time
import tomllib
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

import app as app_package
from app import cli
from app.adapters.base import PlatformError
from app.adapters.dingtalk import HttpDingTalkGateway
from app.config import Settings
from app.db_backup import backup_control_plane, verify_database_backup
from app.errors import AppError, ErrorCode
from app.main import create_app
from app.observability import JsonFormatter
from app.ratelimit import AsyncCircuitBreaker
from app.v1 import backup_runner


def _settings(tmp_path, **overrides) -> Settings:
    values = {
        "database_url": f"sqlite:///{tmp_path / 'baseline.db'}",
        "adapter_mode": "memory",
        "secret_key": "baseline-test-secret",
        "bootstrap_admin_username": "admin",
        "bootstrap_admin_password": "AdminPass123",
        "app_env": "test",
    }
    values.update(overrides)
    return Settings(**values)


def _sqlite_source(tmp_path) -> Path:
    source = tmp_path / "runtime.db"
    conn = sqlite3.connect(str(source))
    conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, name TEXT)")
    conn.execute("INSERT INTO t (name) VALUES ('alpha')")
    conn.commit()
    conn.close()
    return source


def test_package_version_matches_pyproject():
    root = Path(__file__).resolve().parents[1]
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert project["version"] == app_package.__version__


def test_production_settings_validation_fails_closed(tmp_path):
    base = {
        "database_url": f"sqlite:///{tmp_path / 'prod.db'}",
        "adapter_mode": "dingtalk",
        "app_env": "production",
        "db_auto_init": True,
        "secret_key": "prod-secret-key-0123456789",
        "bootstrap_admin_password": "AdminPass123",
        "snapshot_encryption_key": "prod-snapshot-key",
    }
    with pytest.raises(RuntimeError, match="SECRET_KEY"):
        create_app(Settings(**{**base, "secret_key": "dev-change-me-in-production"}))
    with pytest.raises(RuntimeError, match="BOOTSTRAP_ADMIN_PASSWORD"):
        create_app(Settings(**{**base, "bootstrap_admin_password": "admin123456"}))
    with pytest.raises(RuntimeError, match="SNAPSHOT_ENCRYPTION_KEY"):
        create_app(Settings(**{**base, "snapshot_encryption_key": ""}))
    with pytest.raises(RuntimeError, match="API_ENCRYPTION_KEY"):
        create_app(Settings(**{**base, "api_encryption_enabled": True, "api_encryption_key": ""}))
    valid = Settings(**base)
    with TestClient(create_app(valid)) as client:
        resp = client.get("/healthz")
        assert resp.status_code == 200
        assert resp.json()["version"] == app_package.__version__
        assert resp.json()["core_version"] == "1.0.0"


def test_health_and_metrics_expose_version_and_latency(tmp_path):
    settings = _settings(tmp_path, log_requests=False)
    with TestClient(create_app(settings)) as client:
        health = client.get("/healthz")
        assert health.status_code == 200
        assert health.json()["version"] == app_package.__version__
        metrics = client.get("/metrics")
        assert metrics.status_code == 200
        assert "aiis_http_request_duration_seconds_sum" in metrics.text
        assert "aiis_http_request_duration_seconds_count" in metrics.text


def test_json_formatter_includes_request_fields():
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter())
    logger = logging.getLogger("test.aiis.observability")
    logger.handlers = [handler]
    logger.propagate = False
    logger.setLevel(logging.INFO)
    logger.info(
        "http_request method=%s path=%s status=%s duration_ms=%.2f",
        "GET", "/healthz", 200, 1.5,
        extra={"event": "http_request", "request_id": "rid-1", "method": "GET",
               "path": "/healthz", "status": 200, "duration_ms": 1.5},
    )
    payload = json.loads(stream.getvalue().strip())
    assert payload["event"] == "http_request"
    assert payload["request_id"] == "rid-1"
    assert payload["method"] == "GET" and payload["status"] == 200
    assert payload["duration_ms"] == 1.5


async def test_circuit_breaker_half_open_lifecycle():
    clock = {"now": 100.0}
    breaker = AsyncCircuitBreaker(2, 10.0, clock=lambda: clock["now"])
    assert await breaker.allow()
    await breaker.record_failure()
    await breaker.record_failure()
    assert breaker.state == "open"
    assert not await breaker.allow()
    clock["now"] = 111.0
    assert await breaker.allow()
    assert breaker.state == "half_open"
    assert not await breaker.allow()
    await breaker.record_success()
    assert breaker.state == "closed"


async def test_gateway_circuit_breaker_opens_after_retryable_failure():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url)
        return httpx.Response(500, json={"message": "platform down"})

    settings = Settings(
        platform_circuit_breaker_threshold=1,
        platform_circuit_breaker_recovery_seconds=60.0,
    )
    gateway = HttpDingTalkGateway(
        app_key="k", app_secret="s", max_retries=0, backoff_base=0.0,
        transport=httpx.MockTransport(handler), settings=settings,
    )
    try:
        with pytest.raises(PlatformError) as first:
            await gateway.request("GET", "/v1.0/aiTable/tables")
        assert first.value.code == "PLATFORM_OPERATION_FAILED"
        with pytest.raises(PlatformError) as second:
            await gateway.request("GET", "/v1.0/aiTable/tables")
        assert second.value.code == "PLATFORM_CIRCUIT_OPEN"
        assert len(calls) == 1
    finally:
        await gateway._get_client().aclose()


def test_control_plane_backup_prunes_and_verifies(tmp_path):
    source = _sqlite_source(tmp_path)
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()
    stale = backup_dir / "runtime-20200101T000000000000Z.db"
    stale.write_bytes(b"stale")
    old = time.time() - 10 * 86400
    os.utime(stale, (old, old))

    result = backup_control_plane(f"sqlite:///{source}", backup_dir, retention_days=7)
    assert result["backend"] == "sqlite"
    assert Path(result["path"]).exists()
    assert str(stale) in result["pruned"] and not stale.exists()
    verified = verify_database_backup(result["path"])
    assert verified == {"format": "sqlite", "valid": True, "path": result["path"]}

    invalid = tmp_path / "invalid.db"
    invalid.write_bytes(b"not a backup")
    with pytest.raises(AppError) as bad:
        verify_database_backup(invalid)
    assert bad.value.code == ErrorCode.VALIDATION_ERROR
    with pytest.raises(AppError) as missing:
        verify_database_backup(tmp_path / "missing.db")
    assert missing.value.code == ErrorCode.NOT_FOUND


def test_cli_db_verify(tmp_path, monkeypatch, capsys):
    source = _sqlite_source(tmp_path)
    backup = backup_control_plane(f"sqlite:///{source}", tmp_path / "backups")["path"]
    settings = Settings(database_url=f"sqlite:///{source}")
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    assert cli.main(["db", "verify", "--input", backup]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["format"] == "sqlite" and payload["valid"] is True


async def test_maintenance_cycle_runs_control_plane_backup(tmp_path, monkeypatch):
    source = _sqlite_source(tmp_path)
    backup_dir = tmp_path / "auto-backups"

    async def fake_retention(*args, **kwargs):
        return {"sessions": 0, "audit_logs": 0, "job_runs": 0, "batches": 0, "errors": []}

    monkeypatch.setattr("app.v1.retention.run_retention_cycle", fake_retention)
    settings = Settings(
        database_url=f"sqlite:///{source}",
        backup_enabled=False, retention_enabled=False,
        control_plane_backup_enabled=True,
        control_plane_backup_dir=str(backup_dir),
        control_plane_backup_retention_days=7,
    )
    result = await backup_runner.run_maintenance_cycle(None, settings)
    assert result["control_plane_backup"]["backend"] == "sqlite"
    assert Path(result["control_plane_backup"]["path"]).exists()


async def test_control_plane_backup_offsite_hook(tmp_path, monkeypatch):
    source = _sqlite_source(tmp_path)
    backup_dir = tmp_path / "auto-backups"
    offsite_dir = tmp_path / "offsite"
    offsite_dir.mkdir()

    async def fake_retention(*args, **kwargs):
        return {"sessions": 0, "audit_logs": 0, "job_runs": 0, "batches": 0, "errors": []}

    monkeypatch.setattr("app.v1.retention.run_retention_cycle", fake_retention)
    settings = Settings(
        database_url=f"sqlite:///{source}",
        backup_enabled=False, retention_enabled=False,
        control_plane_backup_enabled=True,
        control_plane_backup_dir=str(backup_dir),
        control_plane_backup_offsite_cmd=f'cp "$AIIS_BACKUP_FILE" "{offsite_dir}/"',
    )
    result = await backup_runner.run_maintenance_cycle(None, settings)
    backup = result["control_plane_backup"]
    assert backup["offsite"]["status"] == "succeeded"
    assert (offsite_dir / Path(backup["path"]).name).exists()

    failing = Settings(
        database_url=f"sqlite:///{source}",
        backup_enabled=False, retention_enabled=False,
        control_plane_backup_enabled=True,
        control_plane_backup_dir=str(backup_dir),
        control_plane_backup_offsite_cmd="echo offsite down >&2; exit 3",
    )
    result2 = await backup_runner.run_maintenance_cycle(None, failing)
    offsite = result2["control_plane_backup"]["offsite"]
    assert offsite["status"] == "failed" and offsite["returncode"] == 3
    assert "offsite down" in offsite["error"]
