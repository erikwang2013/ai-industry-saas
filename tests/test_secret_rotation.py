"""Tests for scripts/rotate_secrets.py validation and rotation planning."""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ROTATE_SCRIPT = ROOT / "scripts" / "rotate_secrets.py"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _load_rotation_module():
    spec = importlib.util.spec_from_file_location("rotate_secrets_testmod", ROTATE_SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _env_file(tmp_path: Path, **overrides: str) -> Path:
    base = {
        "SECRET_KEY": "k" * 32,
        "BOOTSTRAP_ADMIN_PASSWORD": "Strong-Passw0rd!",
        "DATABASE_URL": "postgresql+psycopg://aiis:db-secret-value@db:5432/aiis",
        "SNAPSHOT_ENCRYPTION_KEY": "s" * 32,
        "API_ENCRYPTION_ENABLED": "false",
        "REDIS_URL": "redis://:redis-secret-value@redis:6379/0",
    }
    base.update(overrides)
    path = tmp_path / "test.env"
    path.write_text("".join(f"{key}={value}\n" for key, value in base.items()), encoding="utf-8")
    return path


def test_rotate_secrets_script_executable_header_and_help():
    assert ROTATE_SCRIPT.is_file()
    assert os.access(ROTATE_SCRIPT, os.X_OK)
    text = _read(ROTATE_SCRIPT)
    assert text.startswith("#!/usr/bin/env python3\n")
    assert "SPDX-License-Identifier: Apache-2.0" in "\n".join(text.splitlines()[:5])
    proc = subprocess.run(
        [sys.executable, str(ROTATE_SCRIPT), "--help"], capture_output=True, text=True, cwd=ROOT,
    )
    assert proc.returncode == 0, proc.stderr
    assert "validate" in proc.stdout and "plan" in proc.stdout


def test_rotate_secrets_validate_strong_env_without_printing_values(tmp_path):
    env_file = _env_file(tmp_path)
    proc = subprocess.run(
        [sys.executable, str(ROTATE_SCRIPT), "validate", "--env-file", str(env_file), "--json"],
        capture_output=True, text=True, cwd=ROOT,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    data = json.loads(proc.stdout)
    assert data["ok"] is True and data["errors"] == 0
    checks = {item["key"]: item["status"] for item in data["checks"]}
    assert checks["SECRET_KEY"] == "ok"
    assert checks["BOOTSTRAP_ADMIN_PASSWORD"] == "ok"
    assert checks["DATABASE_URL"] == "ok"
    assert checks["SNAPSHOT_ENCRYPTION_KEY"] == "ok"
    assert checks["API_ENCRYPTION_KEY"] == "skipped"
    combined = proc.stdout + proc.stderr
    for secret_value in ("db-secret-value", "redis-secret-value", "Strong-Passw0rd!", "k" * 32, "s" * 32):
        assert secret_value not in combined

    human = subprocess.run(
        [sys.executable, str(ROTATE_SCRIPT), "validate", "--env-file", str(env_file)],
        capture_output=True, text=True, cwd=ROOT,
    )
    assert human.returncode == 0
    assert "[ok] SECRET_KEY" in human.stdout
    assert "db-secret-value" not in human.stdout


def test_rotate_secrets_validate_rejects_weak_placeholders_and_missing_keys(tmp_path):
    env_file = _env_file(
        tmp_path,
        SECRET_KEY="dev-change-me-in-production",
        BOOTSTRAP_ADMIN_PASSWORD="12345678",
        DATABASE_URL="postgresql+psycopg://aiis:REPLACE_ME_DB_PASSWORD@db:5432/aiis",
        SNAPSHOT_ENCRYPTION_KEY="REPLACE_ME_SNAPSHOT_ENCRYPTION_KEY",
        API_ENCRYPTION_ENABLED="true",
        REDIS_URL="redis://:REPLACE_ME_REDIS_PASSWORD@redis:6379/0",
    )
    proc = subprocess.run(
        [sys.executable, str(ROTATE_SCRIPT), "validate", "--env-file", str(env_file), "--json"],
        capture_output=True, text=True, cwd=ROOT,
    )
    assert proc.returncode == 1
    data = json.loads(proc.stdout)
    assert data["ok"] is False
    statuses = {item["key"]: item["status"] for item in data["checks"]}
    for key in (
        "SECRET_KEY", "BOOTSTRAP_ADMIN_PASSWORD", "DATABASE_URL",
        "SNAPSHOT_ENCRYPTION_KEY", "API_ENCRYPTION_KEY", "REDIS_URL",
    ):
        assert statuses[key] == "error", key
    combined = proc.stdout + proc.stderr
    for value in ("dev-change-me-in-production", "12345678", "REPLACE_ME_DB_PASSWORD",
                  "REPLACE_ME_REDIS_PASSWORD"):
        assert value not in combined


def test_rotate_secrets_validate_skips_snapshot_when_backups_disabled(tmp_path):
    env_file = _env_file(
        tmp_path,
        SECRET_KEY="short",
        SNAPSHOT_ENCRYPTION_KEY="",
        BACKUP_ENABLED="false",
        BACKUP_INTERVAL_SECONDS="0",
    )
    proc = subprocess.run(
        [sys.executable, str(ROTATE_SCRIPT), "validate", "--env-file", str(env_file), "--json"],
        capture_output=True, text=True, cwd=ROOT,
    )
    assert proc.returncode == 1
    data = json.loads(proc.stdout)
    statuses = {item["key"]: item["status"] for item in data["checks"]}
    assert statuses["SECRET_KEY"] == "error"
    assert statuses["SNAPSHOT_ENCRYPTION_KEY"] == "skipped"


def test_rotate_secrets_plan_is_redacted_and_includes_compatibility_notes():
    proc = subprocess.run(
        [sys.executable, str(ROTATE_SCRIPT), "plan", "--namespace", "test-ns",
         "--secret", "my-secret", "--key", "SECRET_KEY", "--key", "SNAPSHOT_ENCRYPTION_KEY",
         "--json"],
        capture_output=True, text=True, cwd=ROOT,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    plan = json.loads(proc.stdout)
    assert plan["namespace"] == "test-ns" and plan["secret"] == "my-secret"
    assert plan["keys"] == ["SECRET_KEY", "SNAPSHOT_ENCRYPTION_KEY"]
    for item in plan["generated"]:
        assert item["value"] == "<REDACTED-NEW-VALUE>"
        assert item["length"] >= 32
    patch_cmd = plan["patch_dry_run"]
    assert patch_cmd[:5] == ["kubectl", "-n", "test-ns", "patch", "secret"]
    assert "my-secret" in patch_cmd and "--dry-run=server" in patch_cmd
    payload = json.loads(patch_cmd[patch_cmd.index("-p") + 1])
    assert set(payload["stringData"]) == {"SECRET_KEY", "SNAPSHOT_ENCRYPTION_KEY"}
    assert all(value == "<REDACTED-NEW-VALUE>" for value in payload["stringData"].values())
    assert plan["safety"]["mutates_cluster"] is False
    assert plan["safety"]["prints_secret_values"] is False
    steps = {item["step"]: item for item in plan["steps"]}
    assert "backup_old_keys" in steps and "server_dry_run" in steps
    assert any("rollout restart deployment/ai-industry-saas" in cmd
               for cmd in steps["apply_in_window"]["commands"])
    assert any("rollout status deployment/ai-industry-saas" in cmd
               for cmd in steps["apply_in_window"]["commands"])
    assert plan["compatibility_notes"]["SECRET_KEY"]
    assert plan["compatibility_notes"]["SNAPSHOT_ENCRYPTION_KEY"]
    assert any("old key" in note for note in plan["compatibility_notes"]["SNAPSHOT_ENCRYPTION_KEY"])
    assert plan["deployment"] == "ai-industry-saas"


def test_rotate_secrets_plan_never_prints_generated_values(monkeypatch, capsys):
    module = _load_rotation_module()
    sentinel = "SENTINEL_GENERATED_SECRET_VALUE_DO_NOT_PRINT_1234567890"
    monkeypatch.setattr(module.secrets, "token_urlsafe", lambda _n: sentinel)
    rc = module.main(["plan", "--json", "--key", "SECRET_KEY"])
    out = capsys.readouterr()
    assert rc == 0
    assert sentinel not in out.out and sentinel not in out.err
    data = json.loads(out.out)
    assert data["generated"][0]["length"] == len(sentinel)
    assert data["generated"][0]["value"] == "<REDACTED-NEW-VALUE>"

    rc = module.main(["plan", "--key", "SNAPSHOT_ENCRYPTION_KEY"])
    out = capsys.readouterr()
    assert rc == 0
    assert sentinel not in out.out and sentinel not in out.err
    assert "<REDACTED-NEW-VALUE>" in out.out
    assert "compatibility[SNAPSHOT_ENCRYPTION_KEY]" in out.out


def test_rotate_secrets_plan_validates_names_and_env_file_errors(tmp_path):
    bad_name = subprocess.run(
        [sys.executable, str(ROTATE_SCRIPT), "plan", "--namespace", "Bad_NS"],
        capture_output=True, text=True, cwd=ROOT,
    )
    assert bad_name.returncode == 2
    assert "namespace" in bad_name.stderr

    missing = subprocess.run(
        [sys.executable, str(ROTATE_SCRIPT), "validate", "--env-file", str(tmp_path / "missing.env")],
        capture_output=True, text=True, cwd=ROOT,
    )
    assert missing.returncode == 2
    assert "not found" in missing.stderr
