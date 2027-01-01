"""Alembic migration contract: offline PostgreSQL SQL and SQLite upgrade/downgrade."""
from __future__ import annotations

import contextlib
import io
import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PG_URL = "postgresql+psycopg://user:pass@localhost:5432/db"

LEGACY_TABLES = {
    "pack_registry", "platform_capability", "tenants", "console_user",
    "job_run_state", "pack_installed_asset", "pack_installed_definition",
    "pack_operation_record", "platform_credential", "runtime_audit_log",
    "tenant_pack_binding", "tenant_pack_override", "console_session",
    "pack_snapshot", "pack_archive", "llm_config",
}
EXPECTED_TABLES = {f"erik_{name}" for name in LEGACY_TABLES}


def _run_alembic(*args: str, database_url: str) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "DATABASE_URL": database_url}
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=60,
    )


def test_alembic_single_head_is_0015():
    proc = _run_alembic("heads", database_url="sqlite:///:memory:")
    assert proc.returncode == 0, proc.stderr
    lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    assert lines == ["0015 (head)"], proc.stdout


def test_sqlite_upgrade_head_creates_schema(tmp_path):
    db_path = tmp_path / "migrations.db"
    url = f"sqlite:///{db_path}"

    up = _run_alembic("upgrade", "head", database_url=url)
    assert up.returncode == 0, up.stderr
    con = sqlite3.connect(db_path)
    try:
        tables = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        indexes = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='index'")}
        version = con.execute("SELECT version_num FROM alembic_version").fetchone()
    finally:
        con.close()
    assert EXPECTED_TABLES | {
        "alembic_version", "erik_scheduler_task", "erik_runtime_feature_switch",
        "erik_billing_plan", "erik_tenant_subscription", "erik_usage_event",
        "erik_impersonation_grant", "erik_hosted_token_revocation", "erik_hosted_form_nonce",
        "erik_tenant_retention_policy", "erik_retention_run", "erik_audit_archive",
        "erik_prompt_template", "erik_ai_eval_case", "erik_ai_eval_run", "erik_ai_feedback",
        "erik_mfa_recovery_code", "erik_mfa_challenge", "erik_record_lock",
        "erik_idempotency_record",
    } <= tables
    assert "idx_archive_tenant_status" in indexes
    assert {"idx_scheduler_task_due", "idx_scheduler_task_tenant_type"} <= indexes
    assert {
        "idx_billing_plan_status", "idx_subscription_status",
        "idx_usage_event_tenant_month", "idx_usage_event_occurred",
        "idx_impersonation_operator", "idx_impersonation_target",
        "idx_hosted_token_revocation_tenant", "idx_hosted_token_revocation_expires",
        "idx_hosted_form_nonce_expires",
        "idx_retention_run_created", "idx_audit_archive_tenant",
        "idx_audit_archive_created", "idx_runtime_audit_chain_seq",
        "uq_runtime_audit_tenant_chain_seq",
        "idx_prompt_template_agent_status", "idx_ai_eval_case_agent",
        "idx_ai_eval_run_agent_created", "idx_ai_feedback_agent_type",
        "idx_mfa_recovery_user", "idx_mfa_challenge_user", "idx_mfa_challenge_expires",
        "uq_console_user_tenant_username", "idx_record_lock_ref",
        "idx_idempotency_record_updated",
    } <= indexes
    assert version == ("0015",)


def test_postgres_offline_sql_contains_both_migrations(monkeypatch):
    # app.db builds a module-level engine at import time; import it before switching
    # DATABASE_URL to PostgreSQL so offline SQL generation needs no native PG driver.
    import app.db  # noqa: F401
    from alembic import command
    from alembic.config import Config
    from app.config import get_settings

    monkeypatch.setenv("DATABASE_URL", PG_URL)
    get_settings.cache_clear()
    try:
        cfg = Config(str(ROOT / "alembic.ini"))
        cfg.set_main_option("script_location", str(ROOT / "alembic"))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            command.upgrade(cfg, "head", sql=True)
        sql = buf.getvalue()
    finally:
        get_settings.cache_clear()

    assert "CREATE TABLE alembic_version" in sql
    for table in LEGACY_TABLES:
        assert re.search(rf"CREATE TABLE {table}\b", sql), f"missing CREATE TABLE {table}"
        assert f"ALTER TABLE {table} RENAME TO erik_{table}" in sql
    assert "CREATE INDEX idx_archive_tenant_status ON pack_archive" in sql
    assert "CREATE TABLE erik_scheduler_task" in sql
    assert "CREATE INDEX idx_scheduler_task_due ON erik_scheduler_task" in sql
    assert "CREATE TABLE erik_runtime_feature_switch" in sql
    assert "uq_runtime_feature_switch_key" in sql
    assert "CREATE TABLE erik_billing_plan" in sql
    assert "CREATE TABLE erik_tenant_subscription" in sql
    assert "CREATE TABLE erik_usage_event" in sql
    assert "uq_billing_plan_code" in sql
    assert "uq_subscription_tenant" in sql
    assert "uq_usage_event_idempotency" in sql
    assert "CREATE INDEX idx_usage_event_tenant_month ON erik_usage_event" in sql
    assert "UPDATE alembic_version SET version_num='0004'" in sql
    assert "UPDATE alembic_version SET version_num='0005'" in sql
    assert "UPDATE alembic_version SET version_num='0006'" in sql
    assert "UPDATE alembic_version SET version_num='0007'" in sql
    assert "UPDATE alembic_version SET version_num='0008'" in sql
    assert "CREATE TABLE erik_mfa_recovery_code" in sql
    assert "CREATE TABLE erik_mfa_challenge" in sql
    assert "uq_mfa_recovery_user_code" in sql
    assert "uq_mfa_challenge_token" in sql
    assert "CREATE INDEX idx_mfa_recovery_user ON erik_mfa_recovery_code" in sql
    assert "CREATE INDEX idx_mfa_challenge_user ON erik_mfa_challenge" in sql
    assert "CREATE INDEX idx_mfa_challenge_expires ON erik_mfa_challenge" in sql
    assert "UPDATE alembic_version SET version_num='0009'" in sql
    assert "UPDATE alembic_version SET version_num='0010'" in sql
    assert "CREATE TABLE erik_tenant_retention_policy" in sql
    assert "CREATE TABLE erik_retention_run" in sql
    assert "CREATE TABLE erik_audit_archive" in sql
    assert "uq_tenant_retention_policy_tenant" in sql
    assert "uq_audit_archive_id" in sql
    assert "CREATE INDEX idx_retention_run_created ON erik_retention_run" in sql
    assert "CREATE INDEX idx_audit_archive_tenant ON erik_audit_archive" in sql
    assert "CREATE INDEX idx_audit_archive_created ON erik_audit_archive" in sql
    assert "CREATE INDEX idx_runtime_audit_chain_seq ON erik_runtime_audit_log" in sql
    assert "ALTER TABLE erik_runtime_audit_log ADD COLUMN prev_hash" in sql
    assert "ALTER TABLE erik_runtime_audit_log ADD COLUMN entry_hash" in sql
    assert "ALTER TABLE erik_runtime_audit_log ADD COLUMN chain_seq" in sql
    assert "UPDATE alembic_version SET version_num='0011'" in sql
    assert "UPDATE alembic_version SET version_num='0013'" in sql
    assert "uq_runtime_audit_tenant_chain_seq" in sql
    assert "CREATE TABLE erik_impersonation_grant" in sql
    assert "CREATE TABLE erik_hosted_token_revocation" in sql
    assert "CREATE TABLE erik_hosted_form_nonce" in sql
    assert "uq_impersonation_grant_token" in sql
    assert "CREATE TABLE erik_prompt_template" in sql
    assert "CREATE TABLE erik_ai_eval_case" in sql
    assert "CREATE TABLE erik_ai_eval_run" in sql
    assert "CREATE TABLE erik_ai_feedback" in sql
    assert "uq_prompt_template_version" in sql
    assert "uq_ai_eval_case_name" in sql
    assert "uq_ai_feedback_run" in sql
    assert "BIGSERIAL" in sql
    lowered = sql.lower()
    assert "autoincrement" not in lowered
    assert "pragma" not in lowered
    assert "sqlite" not in lowered
