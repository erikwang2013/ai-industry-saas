"""Optional PostgreSQL/Redis integration checks (CI services or local containers)."""
from __future__ import annotations

import os
import uuid
from pathlib import Path

import pytest
from sqlalchemy import inspect, text


def _required_env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        pytest.skip(f"{name} not set")
    return value


def test_db_pool_settings_defaults_and_env(monkeypatch):
    from app.config import Settings

    keys = ("DB_POOL_SIZE", "DB_MAX_OVERFLOW", "DB_POOL_TIMEOUT", "DB_POOL_RECYCLE", "DB_POOL_PRE_PING")
    for key in keys:
        monkeypatch.delenv(key, raising=False)
    defaults = Settings(_env_file=None)
    assert (
        defaults.db_pool_size, defaults.db_max_overflow, defaults.db_pool_timeout,
        defaults.db_pool_recycle, defaults.db_pool_pre_ping,
    ) == (5, 10, 30, 1800, True)

    monkeypatch.setenv("DB_POOL_SIZE", "8")
    monkeypatch.setenv("DB_MAX_OVERFLOW", "2")
    monkeypatch.setenv("DB_POOL_TIMEOUT", "5")
    monkeypatch.setenv("DB_POOL_RECYCLE", "600")
    monkeypatch.setenv("DB_POOL_PRE_PING", "false")
    overridden = Settings(_env_file=None)
    assert (
        overridden.db_pool_size, overridden.db_max_overflow, overridden.db_pool_timeout,
        overridden.db_pool_recycle, overridden.db_pool_pre_ping,
    ) == (8, 2, 5, 600, False)


def test_build_engine_applies_postgres_pool_settings_and_leaves_sqlite_alone(monkeypatch):
    from sqlalchemy import create_engine as real_create_engine
    from sqlalchemy.pool import QueuePool

    from app import db as db_module
    from app.config import Settings

    captured: dict = {}

    def fake_create_engine(url, **kwargs):
        captured.clear()
        captured["url"] = url
        captured.update(kwargs)
        if url.startswith("sqlite"):
            return real_create_engine("sqlite://")
        return object()

    monkeypatch.setattr(db_module, "create_engine", fake_create_engine)
    postgres = Settings(
        database_url="postgresql+psycopg://user:pass@localhost:5432/aiis",
        db_pool_size=3, db_max_overflow=4, db_pool_timeout=7,
        db_pool_recycle=900, db_pool_pre_ping=False,
    )
    db_module.build_engine(settings=postgres)
    assert captured["url"] == postgres.database_url
    assert captured["poolclass"] is QueuePool
    assert captured["pool_size"] == 3 and captured["max_overflow"] == 4
    assert captured["pool_timeout"] == 7 and captured["pool_recycle"] == 900
    assert captured["pool_pre_ping"] is False and captured["future"] is True

    captured.clear()
    sqlite = Settings(database_url="sqlite:///./data/pool-unit-test.db", db_pool_size=3)
    db_module.build_engine(settings=sqlite)
    assert captured["connect_args"]["check_same_thread"] is False
    assert "poolclass" not in captured and "pool_size" not in captured
    assert "max_overflow" not in captured and "pool_pre_ping" not in captured


def test_postgres_alembic_migration_and_console_user_roundtrip(monkeypatch):
    url = _required_env("AIIS_TEST_DATABASE_URL")
    monkeypatch.setenv("DATABASE_URL", url)
    from app.config import get_settings

    get_settings.cache_clear()
    try:
        from alembic import command
        from alembic.config import Config

        root = Path(__file__).resolve().parents[1]
        cfg = Config(str(root / "alembic.ini"))
        cfg.set_main_option("script_location", str(root / "alembic"))
        command.upgrade(cfg, "head")

        from app.db import build_engine, make_session_factory
        from app.models import ConsoleUser, Tenant
        from app.security import hash_password

        engine = build_engine(url)
        try:
            with engine.connect() as conn:
                assert conn.execute(text("SELECT 1")).scalar() == 1
            tables = set(inspect(engine).get_table_names())
            assert {"erik_tenants", "erik_console_user", "erik_job_run_state"} <= tables

            suffix = uuid.uuid4().hex[:10]
            factory = make_session_factory(engine)
            with factory() as db:
                tenant = Tenant(
                    tenant_code=f"pg-{suffix}", name="PG Integration",
                    platform="dingtalk", platform_tenant_key=f"pg-{suffix}",
                )
                db.add(tenant)
                db.flush()
                user = ConsoleUser(
                    tenant_id=tenant.id, username=f"pg-{suffix}", name="PG User",
                    role="tenant_admin", password_hash=hash_password("AdminPass123"),
                    must_change_password=False, status="active",
                )
                db.add(user)
                db.commit()
                user_id, tenant_id = user.id, tenant.id
            with factory() as db:
                row = db.get(ConsoleUser, user_id)
                tenant_row = db.get(Tenant, tenant_id)
                assert row is not None and row.username == f"pg-{suffix}"
                assert tenant_row is not None and tenant_row.tenant_code == f"pg-{suffix}"
                db.delete(row)
                db.flush()
                db.delete(tenant_row)
                db.commit()
        finally:
            engine.dispose()
    finally:
        get_settings.cache_clear()


def test_redis_rate_limiter_shared_fixed_window():
    url = _required_env("AIIS_TEST_REDIS_URL")
    from app.ratelimit import RateLimiter

    limiter = RateLimiter(url)
    assert limiter._redis is not None
    key = f"aiis:itest:{uuid.uuid4().hex}"
    assert limiter.check(key, 2, 60).allowed is True
    assert limiter.check(key, 2, 60).allowed is True
    denied = limiter.check(key, 2, 60)
    assert denied.allowed is False and denied.retry_after >= 1
