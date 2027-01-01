"""Persistent DB-backed idempotency guard shared across workers."""
from __future__ import annotations

from app.db import build_engine, init_db, make_session_factory
from app.v1.flow.write_gate import DbIdempotencyGuard


def test_db_idempotency_guard_persists_across_instances(tmp_path):
    engine = build_engine(f"sqlite:///{tmp_path / 'idem.db'}")
    init_db(engine)
    factory = make_session_factory(engine)
    try:
        first = DbIdempotencyGuard(factory)
        second = DbIdempotencyGuard(factory)
        assert first.lookup("k1") == (False, None)
        assert first.claim("k1") is True
        assert second.claim("k1") is False
        assert second.lookup("k1") == (False, None)
        first.complete("k1", {"record": {"record_id": "R1"}, "n": 1})
        assert second.is_completed("k1") is True
        hit, cached = second.lookup("k1")
        assert hit is True and cached == {"record": {"record_id": "R1"}, "n": 1}
        assert second.claim("k1") is False
        assert first.claim("k2") is True
        first.release("k2")
        assert second.claim("k2") is True
    finally:
        engine.dispose()
