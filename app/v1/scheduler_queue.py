# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Persistent scheduler task queue: dedupe enqueue, lease claim, retry/backoff and dead-letter."""
from __future__ import annotations

import asyncio
import logging
import threading
import uuid
from collections.abc import Mapping
from contextlib import suppress
from datetime import date, datetime, timedelta, timezone
from typing import Any

from sqlalchemy import and_, or_
from sqlalchemy.exc import IntegrityError

from app.db import utcnow
from app.errors import AppError, ErrorCode
from app.models import SchedulerTask
from app.security import as_utc
from app import i18n as _i18n

logger = logging.getLogger("ai-industry-saas")

SCHEDULER_TASK_TYPES = ("notification", "automation", "approval_timeout", "drift")
SCHEDULER_TASK_STATUSES = ("pending", "running", "succeeded", "failed", "dead")
TASK_ERROR_LABELS = {
    "notification": "notifications",
    "automation": "automation",
    "approval_timeout": "approvals",
    "drift": "drift",
}
_MAX_ERROR_LENGTH = 2000
# Serialize claims within the process so the per-tenant running-count check and
# the claim UPDATE cannot interleave between threads.
_CLAIM_LOCK = threading.Lock()


class SchedulerTaskError(Exception):
    """Task failure carrying the scheduler stats label and retry policy."""

    def __init__(self, message: str, *, task_label: str | None = None, retryable: bool = True):
        super().__init__(message)
        self.task_label = task_label
        self.retryable = retryable


def _now(now: Any) -> datetime:
    return as_utc(now) if isinstance(now, datetime) else utcnow()


def _setting_int(settings: Any, name: str, default: int) -> int:
    try:
        return int(getattr(settings, name, default) or default)
    except (TypeError, ValueError):
        return default


def _setting_float(settings: Any, name: str, default: float) -> float:
    try:
        value = getattr(settings, name, default)
        return default if value is None else float(value)
    except (TypeError, ValueError):
        return default


def _error_text(exc: BaseException) -> str:
    message = str(exc)
    return f"{type(exc).__name__}: {message}" if message else type(exc).__name__


def serialize_scheduler_task(row: SchedulerTask, now: datetime | None = None) -> dict[str, Any]:
    current = _now(now)
    expires = row.lock_expires_at
    stale = bool(row.status == "running" and expires is not None and as_utc(expires) <= current)
    return {
        "id": row.id,
        "tenant_id": row.tenant_id,
        "task_type": row.task_type,
        "dedupe_key": row.dedupe_key,
        "status": row.status,
        "attempts": row.attempts,
        "max_attempts": row.max_attempts,
        "available_at": row.available_at.isoformat() if row.available_at else None,
        "lock_owner": row.lock_owner,
        "lock_expires_at": expires.isoformat() if expires else None,
        "started_at": row.started_at.isoformat() if row.started_at else None,
        "finished_at": row.finished_at.isoformat() if row.finished_at else None,
        "last_error": row.last_error,
        "payload_summary": row.payload_summary,
        "alert_flag": bool(row.alert_flag),
        "stale": stale,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


def _empty_enqueue_result(tenant_id: int | None, task_type: str) -> dict[str, Any]:
    return {
        "enqueued": False, "id": None, "dedupe_key": None,
        "tenant_id": tenant_id, "task_type": task_type,
    }


def enqueue_task(session_factory, tenant_id: int | None, task_type: str, *, settings=None,
                 now: datetime | None = None, max_attempts: int | None = None,
                 payload_summary: dict | None = None) -> dict[str, Any]:
    """Insert a task once per tenant/type/time-bucket using the unique dedupe key."""
    if task_type not in SCHEDULER_TASK_TYPES:
        raise ValueError(f"invalid scheduler task_type: {task_type}")
    if session_factory is None:
        return _empty_enqueue_result(tenant_id, task_type)
    session = session_factory()
    if session is None:
        return _empty_enqueue_result(tenant_id, task_type)
    enq_now = _now(now)
    bucket_seconds = max(1, _setting_int(settings, "scheduler_dedupe_bucket_seconds", 60))
    bucket = int(enq_now.timestamp() // bucket_seconds)
    dedupe_key = f"{tenant_id}:{task_type}:{bucket}"[:160]
    attempts_cap = max(1, int(max_attempts or _setting_int(settings, "scheduler_max_attempts", 3)))
    summary = payload_summary if payload_summary is not None else {"cycle_bucket": bucket}
    with session as db:
        existing = db.query(SchedulerTask).filter(SchedulerTask.dedupe_key == dedupe_key).first()
        if existing is not None:
            return {"enqueued": False, "id": existing.id, "dedupe_key": dedupe_key,
                    "tenant_id": tenant_id, "task_type": task_type}
        row = SchedulerTask(
            tenant_id=tenant_id, task_type=task_type, dedupe_key=dedupe_key,
            status="pending", attempts=0, max_attempts=attempts_cap,
            available_at=enq_now, payload_summary=summary, alert_flag=False,
        )
        db.add(row)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            existing = db.query(SchedulerTask).filter(SchedulerTask.dedupe_key == dedupe_key).first()
            return {"enqueued": False, "id": existing.id if existing else None,
                    "dedupe_key": dedupe_key, "tenant_id": tenant_id, "task_type": task_type}
        db.refresh(row)
        return {"enqueued": True, "id": row.id, "dedupe_key": dedupe_key,
                "tenant_id": tenant_id, "task_type": task_type, "max_attempts": row.max_attempts}


def enqueue_cycle_tasks(session_factory, tenant_ids, settings, *, now: datetime | None = None) -> dict[str, int]:
    result = {"enqueued": 0, "deduped": 0}
    for tenant_id in tenant_ids:
        for task_type in SCHEDULER_TASK_TYPES:
            item = enqueue_task(session_factory, tenant_id, task_type, settings=settings, now=now)
            result["enqueued" if item.get("enqueued") else "deduped"] += 1
    return result


def _reap_stale_dead(db, now_value: datetime) -> None:
    rows = (
        db.query(SchedulerTask)
        .filter(
            SchedulerTask.status == "running",
            SchedulerTask.lock_expires_at.isnot(None),
            SchedulerTask.lock_expires_at <= now_value,
            SchedulerTask.attempts >= SchedulerTask.max_attempts,
        )
        .all()
    )
    for row in rows:
        row.status = "dead"
        row.alert_flag = True
        row.finished_at = now_value
        row.lock_owner = None
        row.lock_expires_at = None
        row.last_error = row.last_error or "lease expired"
    if rows:
        db.commit()


def claim_next_task(session_factory, owner: str, *, now: datetime | None = None,
                    lease_ttl_seconds: float = 300.0, tenant_concurrency: int = 1,
                    task_types: tuple[str, ...] | list[str] | None = None) -> dict[str, Any] | None:
    """Atomically lease the next due task, honoring per-tenant running concurrency."""
    if session_factory is None:
        return None
    session = session_factory()
    if session is None:
        return None
    claim_now = _now(now)
    ttl = max(0.01, float(lease_ttl_seconds or 300.0))
    expires = claim_now + timedelta(seconds=ttl)
    concurrency = max(1, int(tenant_concurrency or 1))
    with _CLAIM_LOCK, session as db:
        _reap_stale_dead(db, claim_now)
        due = or_(
            and_(SchedulerTask.status == "pending", SchedulerTask.available_at <= claim_now),
            and_(
                SchedulerTask.status == "running",
                SchedulerTask.lock_expires_at.isnot(None),
                SchedulerTask.lock_expires_at <= claim_now,
            ),
        )
        query = db.query(SchedulerTask).filter(
            due, SchedulerTask.attempts < SchedulerTask.max_attempts,
        )
        if task_types:
            query = query.filter(SchedulerTask.task_type.in_(tuple(task_types)))
        cursor = None
        for _page in range(50):
            page_query = query
            if cursor is not None:
                cursor_at, cursor_id = cursor
                page_query = page_query.filter(or_(
                    SchedulerTask.available_at > cursor_at,
                    and_(SchedulerTask.available_at == cursor_at,
                         SchedulerTask.id > cursor_id),
                ))
            candidates = (
                page_query.order_by(SchedulerTask.available_at.asc(), SchedulerTask.id.asc())
                .limit(100).all()
            )
            if not candidates:
                break
            cursor = (candidates[-1].available_at, candidates[-1].id)
            for task in candidates:
                if task.tenant_id is not None:
                    # Serialize count+claim per tenant across processes using a row lock.
                    from app.v1.billing import _lock_tenant_row

                    _lock_tenant_row(db, task.tenant_id)
                    running = (
                        db.query(SchedulerTask.id)
                        .filter(
                            SchedulerTask.tenant_id == task.tenant_id,
                            SchedulerTask.status == "running",
                            SchedulerTask.lock_expires_at.isnot(None),
                            SchedulerTask.lock_expires_at > claim_now,
                        )
                        .count()
                    )
                    if running >= concurrency:
                        db.rollback()
                        continue
                free = or_(
                    SchedulerTask.lock_owner.is_(None),
                    SchedulerTask.lock_expires_at.is_(None),
                    SchedulerTask.lock_expires_at <= claim_now,
                )
                claimed = (
                    db.query(SchedulerTask)
                    .filter(
                        SchedulerTask.id == task.id,
                        SchedulerTask.status.in_(("pending", "running")),
                        SchedulerTask.attempts < SchedulerTask.max_attempts,
                        free,
                    )
                    .update({
                        SchedulerTask.status: "running",
                        SchedulerTask.lock_owner: owner,
                        SchedulerTask.lock_expires_at: expires,
                        SchedulerTask.started_at: claim_now,
                        SchedulerTask.attempts: SchedulerTask.attempts + 1,
                        SchedulerTask.finished_at: None,
                    }, synchronize_session=False)
                )
                if not claimed:
                    db.rollback()
                    continue
                db.commit()
                row = (
                    db.query(SchedulerTask)
                    .filter(SchedulerTask.id == task.id)
                    .populate_existing()
                    .first()
                )
                return serialize_scheduler_task(row, now=claim_now) if row is not None else None
        db.rollback()
    return None


def heartbeat_task(session_factory, task_id: int | None, owner: str | None, *,
                   lease_ttl_seconds: float = 300.0, now: datetime | None = None) -> bool:
    """Extend an owned task lease; returns False when the lease is missing or owned elsewhere."""
    if session_factory is None or task_id is None or not owner:
        return False
    session = session_factory()
    if session is None:
        return False
    hb_now = _now(now)
    expires = hb_now + timedelta(seconds=max(0.01, float(lease_ttl_seconds or 300.0)))
    try:
        with session as db:
            renewed = (
                db.query(SchedulerTask)
                .filter(
                    SchedulerTask.id == task_id,
                    SchedulerTask.lock_owner == owner,
                    SchedulerTask.status == "running",
                )
                .update({SchedulerTask.lock_expires_at: expires}, synchronize_session=False)
            )
            if not renewed:
                db.rollback()
                return False
            db.commit()
            return True
    except Exception:  # noqa: BLE001 - heartbeat must not mask task outcome
        logger.warning("failed to renew scheduler task lease %s", task_id, exc_info=True)
        return False


def mark_success(session_factory, task_id: int | None, owner: str | None, *,
                 now: datetime | None = None) -> bool:
    if session_factory is None or task_id is None or not owner:
        return False
    done_now = _now(now)
    session = session_factory()
    if session is None:
        return False
    with session as db:
        updated = (
            db.query(SchedulerTask)
            .filter(
                SchedulerTask.id == task_id,
                SchedulerTask.lock_owner == owner,
                SchedulerTask.status == "running",
            )
            .update({
                SchedulerTask.status: "succeeded",
                SchedulerTask.finished_at: done_now,
                SchedulerTask.last_error: None,
                SchedulerTask.lock_owner: None,
                SchedulerTask.lock_expires_at: None,
                SchedulerTask.alert_flag: False,
            }, synchronize_session=False)
        )
        if not updated:
            db.rollback()
            return False
        db.commit()
        return True


def mark_failure(session_factory, task_id: int | None, owner: str | None, error: str, *,
                 retryable: bool = True, settings=None, now: datetime | None = None) -> dict[str, Any]:
    """Requeue with exponential backoff, or dead-letter with alert after max attempts."""
    fail_now = _now(now)
    session = session_factory() if session_factory is not None else None
    if session is None:
        return {"status": "lease_lost", "attempts": 0, "alert_flag": False, "retry_in": 0.0}
    with session as db:
        row = db.get(SchedulerTask, task_id)
        if row is None or row.lock_owner != owner or row.status != "running":
            return {"status": "lease_lost", "attempts": getattr(row, "attempts", 0),
                    "alert_flag": bool(getattr(row, "alert_flag", False)), "retry_in": 0.0}
        row.last_error = str(error or "")[:_MAX_ERROR_LENGTH] or None
        row.finished_at = fail_now
        row.lock_owner = None
        row.lock_expires_at = None
        attempts_cap = max(1, int(row.max_attempts or 1))
        if retryable and row.attempts < attempts_cap:
            base = max(0.0, _setting_float(settings, "scheduler_retry_base_seconds", 30.0))
            delay = base * (2 ** max(0, row.attempts - 1))
            row.status = "pending"
            row.available_at = fail_now + timedelta(seconds=delay)
            row.alert_flag = False
            result = {"status": "pending", "attempts": row.attempts,
                      "alert_flag": False, "retry_in": delay}
        else:
            row.status = "dead"
            row.alert_flag = True
            row.available_at = fail_now
            result = {"status": "dead", "attempts": row.attempts,
                      "alert_flag": True, "retry_in": 0.0}
        db.commit()
        return result


async def _heartbeat_loop(session_factory, task_id: int | None, owner: str | None,
                          lease_ttl_seconds: float, *, now: datetime | None = None,
                          interval_seconds: float | None = None) -> None:
    interval = float(interval_seconds if interval_seconds is not None
                     else max(0.05, lease_ttl_seconds / 3.0))
    tick = 0
    base_now = _now(now) if now is not None else None
    while True:
        await asyncio.sleep(interval)
        tick += 1
        hb_now = None if base_now is None else base_now + timedelta(seconds=interval * tick)
        if not heartbeat_task(session_factory, task_id, owner,
                              lease_ttl_seconds=lease_ttl_seconds, now=hb_now):
            logger.warning("scheduler task lease heartbeat lost task=%s owner=%s", task_id, owner)
            return


async def _stop_heartbeat(task: asyncio.Task | None) -> None:
    if task is None:
        return
    task.cancel()
    with suppress(asyncio.CancelledError, Exception):
        await task


async def execute_claimed_task(session_factory, task: Mapping[str, Any], handler, settings=None,
                               *, now: datetime | None = None,
                               stats: dict[str, Any] | None = None) -> dict[str, Any]:
    """Run a claimed task under timeout + lease heartbeat; isolate and record its failure."""
    task_id = task.get("id")
    owner = task.get("lock_owner")
    task_type = task.get("task_type")
    tenant_id = task.get("tenant_id")
    timeout = max(0.0, _setting_float(settings, "scheduler_task_timeout_seconds", 60.0))
    lease_ttl = max(0.05, _setting_float(settings, "scheduler_task_lease_ttl_seconds", 300.0))
    heartbeat = asyncio.create_task(
        _heartbeat_loop(session_factory, task_id, owner, lease_ttl, now=now)
    )
    try:
        coro = handler(task, stats)
        if timeout > 0:
            await asyncio.wait_for(coro, timeout=timeout)
        else:
            await coro
    except asyncio.CancelledError:
        await _stop_heartbeat(heartbeat)
        try:
            mark_failure(session_factory, task_id, owner, "cancelled",
                         retryable=True, settings=settings, now=now)
        except Exception:  # noqa: BLE001 - cancellation must propagate
            logger.warning("failed to requeue cancelled scheduler task %s", task_id, exc_info=True)
        raise
    except Exception as exc:  # noqa: BLE001 - task failure isolated to its own row/stats
        await _stop_heartbeat(heartbeat)
        timed_out = isinstance(exc, TimeoutError) and timeout > 0
        error_text = f"TimeoutError: task timed out after {timeout:g}s" if timed_out else _error_text(exc)
        label = getattr(exc, "task_label", None) or TASK_ERROR_LABELS.get(task_type, task_type)
        retryable = bool(getattr(exc, "retryable", True))
        outcome = mark_failure(
            session_factory, task_id, owner, error_text,
            retryable=retryable, settings=settings, now=now,
        )
        return {
            "task_id": task_id, "tenant_id": tenant_id, "task_type": task_type,
            "status": outcome["status"], "attempts": outcome["attempts"],
            "error": error_text, "error_label": label,
            "retry_in": outcome.get("retry_in", 0.0),
        }
    await _stop_heartbeat(heartbeat)
    marked = mark_success(session_factory, task_id, owner, now=now)
    if not marked:
        logger.warning("scheduler task %s finished but lease was lost (owner=%s)", task_id, owner)
    return {
        "task_id": task_id, "tenant_id": tenant_id, "task_type": task_type,
        "status": "succeeded" if marked else "lease_lost", "attempts": task.get("attempts"),
        "error": None, "error_label": None, "retry_in": 0.0,
    }


async def drain_due_tasks(session_factory, settings, handler, stats: dict[str, Any] | None = None,
                          *, actor: str = "system:scheduler", now: datetime | None = None,
                          owner: str | None = None,
                          task_types: tuple[str, ...] | list[str] | None = None) -> dict[str, int]:
    """Claim and execute due tasks until none remain; failures are isolated per task."""
    summary = {"claimed": 0, "succeeded": 0, "failed": 0, "retried": 0, "dead": 0}
    if session_factory is None:
        return summary
    lease_ttl = max(0.05, _setting_float(settings, "scheduler_task_lease_ttl_seconds", 300.0))
    concurrency = max(1, _setting_int(settings, "scheduler_tenant_concurrency", 1))
    resolved_owner = (owner or f"{actor}:{uuid.uuid4().hex[:12]}")[:64]
    queue_stats = stats.get("queue") if isinstance(stats, dict) else None
    while True:
        task = claim_next_task(
            session_factory, resolved_owner, now=now, lease_ttl_seconds=lease_ttl,
            tenant_concurrency=concurrency, task_types=task_types,
        )
        if task is None:
            break
        summary["claimed"] += 1
        if isinstance(queue_stats, dict):
            queue_stats["claimed"] = queue_stats.get("claimed", 0) + 1
        result = await execute_claimed_task(
            session_factory, task, handler, settings, now=now, stats=stats,
        )
        status = result.get("status")
        if status == "succeeded":
            summary["succeeded"] += 1
            if isinstance(queue_stats, dict):
                queue_stats["succeeded"] = queue_stats.get("succeeded", 0) + 1
            continue
        error = result.get("error")
        if error:
            summary["failed"] += 1
            if isinstance(queue_stats, dict):
                queue_stats["failed"] = queue_stats.get("failed", 0) + 1
            if isinstance(stats, dict):
                label = result.get("error_label") or TASK_ERROR_LABELS.get(
                    result.get("task_type"), result.get("task_type"))
                stats.setdefault("errors", []).append({
                    "tenant_id": result.get("tenant_id"), "task": label, "error": error,
                })
        if status == "pending":
            summary["retried"] += 1
            if isinstance(queue_stats, dict):
                queue_stats["retried"] = queue_stats.get("retried", 0) + 1
        elif status == "dead":
            summary["dead"] += 1
            if isinstance(queue_stats, dict):
                queue_stats["dead"] = queue_stats.get("dead", 0) + 1
    return summary


def retry_task(db, task_id: int, *, now: datetime | None = None) -> tuple[dict[str, Any], SchedulerTask]:
    """Reset a failed/dead task to pending for manual rerun."""
    row = db.get(SchedulerTask, task_id)
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, "调度任务不存在", 404)
    if row.status not in ("failed", "dead"):
        raise AppError(
            ErrorCode.CONFLICT,
            _i18n.L('仅 failed/dead 状态的调度任务可重试，当前状态: {0}', row.status), 409,
        )
    before = {"status": row.status, "attempts": row.attempts, "alert_flag": bool(row.alert_flag)}
    row.status = "pending"
    row.attempts = 0
    row.available_at = _now(now)
    row.lock_owner = None
    row.lock_expires_at = None
    row.started_at = None
    row.finished_at = None
    row.last_error = None
    row.alert_flag = False
    db.commit()
    db.refresh(row)
    return before, row


def _parse_bool(value: Any) -> bool | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in ("true", "1", "yes"):
        return True
    if text in ("false", "0", "no"):
        return False
    raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('无效的布尔值: {0}', value), 422)


def _parse_time_bound(value: Any, *, is_end: bool) -> tuple[datetime | None, bool]:
    """Parse ISO date/datetime to aware UTC; date-only end is exclusive next midnight."""
    if value is None:
        return None, False
    text = str(value).strip()
    if not text:
        return None, False
    if isinstance(value, datetime):
        dt = value
    elif len(text) == 10:
        try:
            day = date.fromisoformat(text)
        except ValueError:
            raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('无效的日期格式: {0}', value), 422) from None
        dt = datetime(day.year, day.month, day.day, tzinfo=timezone.utc)
        if is_end:
            return dt + timedelta(days=1), True
        return dt, False
    else:
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('无效的时间格式: {0}', value), 422) from None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc), False


def list_tasks(db, *, status: str | None = None, tenant_id: int | None = None,
               task_type: str | None = None, alert_flag: Any = None,
               date_from: Any = None, date_to: Any = None,
               limit: Any = None, offset: Any = None) -> dict[str, Any]:
    if status in ("", None):
        status = None
    elif status not in SCHEDULER_TASK_STATUSES:
        raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('无效的任务状态: {0}', status), 422)
    if task_type in ("", None):
        task_type = None
    elif task_type not in SCHEDULER_TASK_TYPES:
        raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('无效的任务类型: {0}', task_type), 422)
    if limit in (None, ""):
        limit = 100
    else:
        try:
            limit = int(limit)
        except (TypeError, ValueError):
            raise AppError(ErrorCode.VALIDATION_ERROR, "limit 必须是整数", 422) from None
    if limit < 1 or limit > 500:
        raise AppError(ErrorCode.VALIDATION_ERROR, "limit 必须在 1..500 之间", 422)
    if offset in (None, ""):
        offset = 0
    else:
        try:
            offset = int(offset)
        except (TypeError, ValueError):
            raise AppError(ErrorCode.VALIDATION_ERROR, "offset 必须是整数", 422) from None
    if offset < 0:
        raise AppError(ErrorCode.VALIDATION_ERROR, "offset 不能小于 0", 422)
    alert = _parse_bool(alert_flag)
    gte, _ = _parse_time_bound(date_from, is_end=False)
    lte, lte_exclusive = _parse_time_bound(date_to, is_end=True)
    query = db.query(SchedulerTask)
    if status:
        query = query.filter(SchedulerTask.status == status)
    if task_type:
        query = query.filter(SchedulerTask.task_type == task_type)
    if tenant_id is not None:
        query = query.filter(SchedulerTask.tenant_id == tenant_id)
    if alert is not None:
        query = query.filter(SchedulerTask.alert_flag.is_(alert))
    if gte is not None:
        query = query.filter(SchedulerTask.created_at >= gte)
    if lte is not None:
        query = query.filter(
            SchedulerTask.created_at < lte if lte_exclusive
            else SchedulerTask.created_at <= lte
        )
    total = query.count()
    rows = (
        query.order_by(SchedulerTask.updated_at.desc(), SchedulerTask.id.desc())
        .offset(offset).limit(limit).all()
    )
    current = utcnow()
    return {
        "items": [serialize_scheduler_task(row, now=current) for row in rows],
        "total": total, "limit": limit, "offset": offset,
    }
_erik_seal = "dlpFTEdcUl1BFR1WHBUHBQcDFVBHXF4VGBVdQUFFRg8aGlBHXF4bTUxP"
