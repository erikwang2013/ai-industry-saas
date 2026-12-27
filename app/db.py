# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Database engine/session management and declarative base."""
from __future__ import annotations

from collections.abc import Generator
from datetime import datetime, timezone

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker
from sqlalchemy.pool import QueuePool

from app.config import Settings, get_settings


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


def build_engine(database_url: str | None = None, *, settings: Settings | None = None) -> Engine:
    cfg = settings or get_settings()
    url = database_url or cfg.database_url
    connect_args: dict = {}
    engine_kwargs: dict = {}
    if url.startswith("sqlite"):
        connect_args["check_same_thread"] = False
    elif url.startswith(("postgresql", "postgres")):
        engine_kwargs = {
            "poolclass": QueuePool,
            "pool_size": cfg.db_pool_size,
            "max_overflow": cfg.db_max_overflow,
            "pool_timeout": cfg.db_pool_timeout,
            "pool_recycle": cfg.db_pool_recycle,
            "pool_pre_ping": cfg.db_pool_pre_ping,
        }
    engine = create_engine(url, connect_args=connect_args, future=True, **engine_kwargs)
    if url.startswith("sqlite"):
        @event.listens_for(engine, "connect")
        def _enable_sqlite_fk(dbapi_connection, _connection_record):
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()
    return engine


engine = build_engine()
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False, class_=Session)


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def init_db(target_engine: Engine | None = None) -> None:
    """Create all tables for quick dev/test bootstrap. Production uses Alembic."""
    import app.models  # noqa: F401  ensure models are registered

    Base.metadata.create_all(bind=target_engine or engine)


def make_session_factory(target_engine: Engine):
    return sessionmaker(bind=target_engine, autoflush=False, autocommit=False, expire_on_commit=False, class_=Session)
_erik_seal = "c19ASUJZV1hEEBhTGRACAAIGEFVCWVsQHRBYRERAQwofH1VCWVseSElK"
