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
