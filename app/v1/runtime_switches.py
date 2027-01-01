# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Runtime feature switch overrides with a thread-safe, short-TTL cache."""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Callable

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.audit import audit_action
from app.config import Settings, get_settings
from app.db import utcnow
from app.errors import AppError, ErrorCode
from app.feature_switches import FEATURE_SWITCHES
from app.models import RuntimeFeatureSwitch
from app.security import as_utc
from app import i18n as _i18n

logger = logging.getLogger("ai-industry-saas")

# Short TTL so other worker processes pick up overrides changed in a sibling process.
REFRESH_TTL_SECONDS = 2.0


@dataclass(frozen=True)
class RuntimeOverride:
    key: str
    enabled: bool
    reason: str | None
    updated_by: str | None
    updated_at: datetime | None


class _SwitchCache:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.session_factory: Callable[[], Session] | None = None
        self.overrides: dict[str, RuntimeOverride] = {}
        self.loaded_at = 0.0


_states: dict[str, _SwitchCache] = {}
_states_lock = threading.Lock()


def _state_key(settings) -> str:
    return str(getattr(settings, "database_url", "") or "")


def _state(settings, *, create: bool = False) -> _SwitchCache | None:
    key = _state_key(settings)
    with _states_lock:
        state = _states.get(key)
        if state is None and create:
            state = _states[key] = _SwitchCache()
        return state


def _to_override(row: RuntimeFeatureSwitch) -> RuntimeOverride | None:
    if row.feature_key not in FEATURE_SWITCHES:
        return None
    return RuntimeOverride(
        key=row.feature_key,
        enabled=bool(row.enabled),
        reason=row.reason,
        updated_by=row.updated_by,
        updated_at=row.updated_at,
    )


def _load_locked(state: _SwitchCache) -> None:
    factory = state.session_factory
    if factory is None:
        return
    try:
        with factory() as db:
            rows = db.query(RuntimeFeatureSwitch).all()
        loaded: dict[str, RuntimeOverride] = {}
        for row in rows:
            item = _to_override(row)
            if item is not None:
                loaded[item.key] = item
        state.overrides = loaded
    except Exception as exc:  # noqa: BLE001 - keep serving env defaults if DB is unavailable
        logger.debug("runtime feature switch load failed: %s", type(exc).__name__)
    state.loaded_at = time.monotonic()


def bind_runtime_switches(settings, session_factory) -> None:
    """Bind an app session factory and eagerly load persisted overrides at startup."""
    state = _state(settings, create=True)
    with state.lock:
        state.session_factory = session_factory
        state.loaded_at = 0.0
        _load_locked(state)


def refresh_runtime_switches(settings, session_factory=None) -> None:
    state = _state(settings, create=session_factory is not None)
    if state is None:
        return
    with state.lock:
        if session_factory is not None:
            state.session_factory = session_factory
        state.loaded_at = 0.0
        _load_locked(state)


def get_runtime_overrides(settings) -> dict[str, RuntimeOverride]:
    if settings is None:
        return {}
    state = _state(settings)
    if state is None:
        return {}
    with state.lock:
        if state.session_factory is None:
            return dict(state.overrides)
        stale = state.loaded_at <= 0.0 or (time.monotonic() - state.loaded_at) >= REFRESH_TTL_SECONDS
        if stale:
            _load_locked(state)
        return dict(state.overrides)


def _iso(value: datetime | None) -> str | None:
    return as_utc(value).isoformat() if value else None


class RuntimeSwitchService:
    def __init__(
        self,
        db: Session,
        settings: Settings | None = None,
        *,
        session_factory: Callable[[], Session] | None = None,
    ):
        self.db = db
        self.settings = settings or get_settings()
        self.session_factory = session_factory

    # ------------------------------------------------------------ status
    def _status(self, key: str, row: RuntimeFeatureSwitch | None) -> dict:
        feature = FEATURE_SWITCHES[key]
        env_default = bool(getattr(self.settings, feature.setting, True))
        if row is None:
            return {
                "key": key,
                "label": feature.label,
                "env_default": env_default,
                "effective": env_default,
                "override": None,
                "source": "env",
                "updated_by": None,
                "reason": None,
                "updated_at": None,
            }
        return {
            "key": key,
            "label": feature.label,
            "env_default": env_default,
            "effective": bool(row.enabled),
            "override": bool(row.enabled),
            "source": "runtime",
            "updated_by": row.updated_by,
            "reason": row.reason,
            "updated_at": _iso(row.updated_at),
        }

    def list_status(self) -> list[dict]:
        rows = {
            row.feature_key: row
            for row in self.db.query(RuntimeFeatureSwitch).all()
            if row.feature_key in FEATURE_SWITCHES
        }
        return [self._status(key, rows.get(key)) for key in FEATURE_SWITCHES]

    # ------------------------------------------------------------ mutations
    def _validate_key(self, key: str) -> str:
        if key not in FEATURE_SWITCHES:
            raise AppError(
                ErrorCode.VALIDATION_ERROR,
                _i18n.L('未知的功能开关: {0}', key),
                422,
                details={"key": key},
            )
        return key

    def _sync_cache(self, key: str, row: RuntimeFeatureSwitch | None) -> None:
        state = _state(self.settings, create=True)
        if state is None:
            return
        override = _to_override(row) if row is not None else None
        with state.lock:
            if state.session_factory is None and self.session_factory is not None:
                state.session_factory = self.session_factory
            if override is None:
                state.overrides.pop(key, None)
            else:
                state.overrides[key] = override
            if state.loaded_at <= 0.0:
                state.loaded_at = time.monotonic()

    def _audit_snapshot(self, status: dict) -> dict:
        return {**status, "enabled": status["effective"]}

    def _actor_name(self, actor) -> str | None:
        if actor is None:
            return None
        return getattr(actor, "username", None) or str(actor)

    def _row_for(self, key: str) -> RuntimeFeatureSwitch | None:
        return (
            self.db.query(RuntimeFeatureSwitch)
            .filter(RuntimeFeatureSwitch.feature_key == key)
            .first()
        )

    def set_override(
        self,
        key: str,
        enabled: bool,
        reason: str | None = None,
        actor=None,
        *,
        request_id: str | None = None,
    ) -> dict:
        self._validate_key(key)
        if not isinstance(enabled, bool):
            raise AppError(ErrorCode.VALIDATION_ERROR, "enabled 必须是布尔值", 422)
        if reason is not None:
            if not isinstance(reason, str):
                raise AppError(ErrorCode.VALIDATION_ERROR, "reason 必须是字符串", 422)
            reason = reason.strip() or None
        before_row = self._row_for(key)
        before = self._status(key, before_row)
        updated_by = self._actor_name(actor)
        if before_row is None:
            row = RuntimeFeatureSwitch(
                feature_key=key, enabled=enabled, reason=reason, updated_by=updated_by,
            )
            self.db.add(row)
        else:
            row = before_row
            row.enabled = enabled
            row.reason = reason
            row.updated_by = updated_by
            row.updated_at = utcnow()
        try:
            self.db.commit()
        except IntegrityError:
            self.db.rollback()
            raise AppError(ErrorCode.CONFLICT, "功能开关覆盖写入冲突，请重试", 409) from None
        self.db.refresh(row)
        after = self._status(key, row)
        audit_action(
            self.db, actor=actor, action="feature_switch.update",
            object_type="feature_switch", object_id=key,
            before=self._audit_snapshot(before), after=self._audit_snapshot(after),
            reason=reason, request_id=request_id,
        )
        self.db.commit()
        self._sync_cache(key, row)
        return after

    def clear_override(
        self,
        key: str,
        actor=None,
        *,
        request_id: str | None = None,
    ) -> dict:
        self._validate_key(key)
        row = self._row_for(key)
        before = self._status(key, row)
        if row is not None:
            self.db.delete(row)
            self.db.commit()
        after = self._status(key, None)
        audit_action(
            self.db, actor=actor, action="feature_switch.reset",
            object_type="feature_switch", object_id=key,
            before=self._audit_snapshot(before), after=self._audit_snapshot(after),
            reason="reset to environment default", request_id=request_id,
        )
        self.db.commit()
        self._sync_cache(key, None)
        return after
_erik_seal = "OhYJAAsQHhENWVEaUFlLSUtPWRwLEBJZVFkRDQ0JCkNWVhwLEBJXAQAD"
