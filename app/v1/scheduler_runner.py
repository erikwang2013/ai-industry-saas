# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Background scheduler worker: notifications, automations, approvals and drift scans.

Wire into the FastAPI lifespan::

    from app.v1.scheduler_runner import auto_scheduler_loop, get_scheduler_status
    task = asyncio.create_task(auto_scheduler_loop(app))   # first cycle waits one interval
    ...
    task.cancel()
    with suppress(asyncio.CancelledError):
        await task
    # healthz: {"scheduler": get_scheduler_status(request.app)}
"""
from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Mapping
from contextlib import suppress
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError

from app.adapters.base import AdapterContext
from app.db import utcnow
from app.models import JobRunState, PackRegistry, Tenant, TenantPackBinding
from app.security import as_utc
from app.v1.flow.approval import ApprovalService
from app.v1.flow.automation import AutomationEngine
from app.v1.flow.notifications import NotificationService
from app.v1.hosted_forms import HostedFormService
from app.v1.pack.drift import DriftService
from app.v1.pack.installer import PackEngine
from app.v1.pack.registry import PackRegistryService
from app.v1.scheduler_queue import (
    SCHEDULER_TASK_TYPES, SchedulerTaskError, TASK_ERROR_LABELS,
    drain_due_tasks, enqueue_task,
)

logger = logging.getLogger("ai-industry-saas")

SCHEDULER_JOB_KEY = "scheduler:global"
_SCHEDULER_TENANT_STATUSES = ("active", "provisioning")
_DRIFT_ADAPTER_ERROR_CODES = frozenset({"ADAPTER_UNAVAILABLE", "ADAPTER_INSPECTION_FAILED"})
_NOTIFICATION_COUNTERS = ("processed", "sent", "delivered", "failed", "retried", "dead", "fallback")
_AUTOMATION_COUNTERS = ("executed", "skipped", "errors")


def _empty_stats() -> dict[str, Any]:
    return {
        "tenants_processed": 0,
        "tenants_skipped": 0,
        "notifications": {**{key: 0 for key in _NOTIFICATION_COUNTERS}, "disabled": 0},
        "automation": {key: 0 for key in _AUTOMATION_COUNTERS},
        "approvals": {"checked": 0, "reminded": 0, "escalated": 0},
        "drift": {"checked": 0, "drift": 0, "issues": 0},
        "errors": [],
        "skipped": None,
        "queue": {"enqueued": 0, "deduped": 0, "claimed": 0, "succeeded": 0,
                  "failed": 0, "retried": 0, "dead": 0},
    }


def _as_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _error_text(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"


def _merge_notification_stats(total: dict[str, int], summary: Mapping[str, Any]) -> None:
    for key in _NOTIFICATION_COUNTERS:
        total[key] += _as_int(summary.get(key))
    if summary.get("disabled"):
        total["disabled"] += 1


def _count(summary: Mapping[str, Any], count_key: str, list_key: str) -> int:
    if summary.get(count_key) is not None:
        return _as_int(summary.get(count_key))
    value = summary.get(list_key)
    if isinstance(value, (list, tuple)):
        return len(value)
    return _as_int(value)


def _lock_ttl(settings: Any) -> int:
    return max(1, _as_int(getattr(settings, "scheduler_lock_ttl_seconds", 300) or 300))


# --- Cross-process JobRunState lock ----------------------------------------

def acquire_global_lock(session_factory, job_key: str, *, owner_prefix: str,
                        ttl_seconds: int = 300, now: datetime | None = None) -> dict[str, Any]:
    """Claim *job_key* with a conditional UPDATE (SQLite/PostgreSQL compatible).

    Returns {"state": "acquired"|"locked"|"unavailable", "row_id", "owner"}.
    "unavailable" means no session factory/session (caller decides whether to run).
    """
    if session_factory is None:
        return {"state": "unavailable", "row_id": None, "owner": None}
    session = session_factory()
    if session is None:
        return {"state": "unavailable", "row_id": None, "owner": None}
    lock_now = as_utc(now) if isinstance(now, datetime) else utcnow()
    expires = lock_now + timedelta(seconds=max(1, int(ttl_seconds or 300)))
    owner = f"{owner_prefix}:{uuid.uuid4().hex[:12]}"[:64]
    lock_key = f"lock:{job_key}"[:160]
    free = or_(
        JobRunState.lock_owner.is_(None),
        JobRunState.lock_expires_at.is_(None),
        JobRunState.lock_expires_at <= lock_now,
    )
    with session as db:
        for _ in range(3):
            row = (
                db.query(JobRunState)
                .filter(JobRunState.job_key == job_key)
                .order_by(JobRunState.id.desc())
                .first()
            )
            if row is not None:
                row_id = row.id
                with db.no_autoflush:
                    claimed = (
                        db.query(JobRunState)
                        .filter(JobRunState.id == row_id, free)
                        .update({
                            JobRunState.tenant_id: None,
                            JobRunState.run_id: uuid.uuid4().hex,
                            JobRunState.lock_owner: owner,
                            JobRunState.lock_expires_at: expires,
                            JobRunState.status: "running",
                            JobRunState.last_run_at: lock_now,
                            JobRunState.error: None,
                            JobRunState.alert_flag: False,
                        }, synchronize_session=False)
                    )
                if claimed:
                    db.commit()
                    return {"state": "acquired", "row_id": row_id, "owner": owner}
                db.rollback()
                current = (
                    db.query(JobRunState)
                    .filter(JobRunState.id == row_id)
                    .populate_existing()
                    .first()
                )
                if (
                    current is not None and current.lock_owner
                    and current.lock_expires_at is not None
                    and as_utc(current.lock_expires_at) > lock_now
                ):
                    return {"state": "locked", "row_id": None, "owner": None}
                continue
            row = JobRunState(
                tenant_id=None, job_key=job_key, run_id=uuid.uuid4().hex,
                idempotency_key=lock_key, lock_owner=owner, lock_expires_at=expires,
                status="running", last_run_at=lock_now,
                payload_summary={"task": job_key},
            )
            db.add(row)
            try:
                db.commit()
            except IntegrityError:
                db.rollback()
                continue
            return {"state": "acquired", "row_id": row.id, "owner": owner}
    return {"state": "locked", "row_id": None, "owner": None}


def renew_global_lock(session_factory, job_key: str, row_id: int | None, owner: str | None,
                      ttl_seconds: int = 300, *, now: datetime | None = None) -> bool:
    """Extend an owned lock lease; returns False when the lock is missing or owned elsewhere."""
    if session_factory is None or row_id is None or not owner:
        return False
    lock_now = as_utc(now) if isinstance(now, datetime) else utcnow()
    expires = lock_now + timedelta(seconds=max(1, int(ttl_seconds or 300)))
    try:
        session = session_factory()
    except Exception:  # noqa: BLE001 - lock maintenance must not mask caller errors
        logger.warning("failed to open session to renew lock %s", job_key, exc_info=True)
        return False
    if session is None:
        return False
    try:
        with session as db:
            renewed = (
                db.query(JobRunState)
                .filter(
                    JobRunState.id == row_id,
                    JobRunState.job_key == job_key,
                    JobRunState.lock_owner == owner,
                )
                .update({
                    JobRunState.lock_expires_at: expires,
                    JobRunState.last_run_at: lock_now,
                }, synchronize_session=False)
            )
            if not renewed:
                db.rollback()
                return False
            db.commit()
            return True
    except Exception:  # noqa: BLE001
        logger.warning("failed to renew global lock %s", job_key, exc_info=True)
        return False


async def _lock_heartbeat_loop(session_factory, job_key: str, row_id: int | None,
                               owner: str | None, ttl_seconds: int,
                               interval_seconds: float | None = None) -> None:
    interval = float(interval_seconds if interval_seconds is not None else max(0.05, ttl_seconds / 3))
    while True:
        await asyncio.sleep(interval)
        if not renew_global_lock(session_factory, job_key, row_id, owner, ttl_seconds):
            logger.warning("scheduler lock heartbeat lost lock %s owner=%s", job_key, owner)
            return


def start_lock_heartbeat(session_factory, job_key: str, lock: Mapping[str, Any],
                         ttl_seconds: int, *, interval_seconds: float | None = None) -> asyncio.Task | None:
    """Start a background lease-renewal task for an acquired global lock."""
    if lock.get("state") != "acquired" or session_factory is None:
        return None
    row_id, owner = lock.get("row_id"), lock.get("owner")
    if row_id is None or not owner:
        return None
    return asyncio.create_task(
        _lock_heartbeat_loop(
            session_factory, job_key, row_id, owner, ttl_seconds,
            interval_seconds=interval_seconds,
        )
    )


async def stop_lock_heartbeat(task: asyncio.Task | None) -> None:
    if task is None:
        return
    task.cancel()
    with suppress(asyncio.CancelledError, Exception):
        await task


def release_global_lock(session_factory, job_key: str, row_id: int | None, owner: str | None,
                        *, status: str = "succeeded", error: str | None = None) -> None:
    """Release a lock owned by *owner* on a clean session; never masks caller errors."""
    if session_factory is None or row_id is None or not owner:
        return
    try:
        session = session_factory()
    except Exception:  # noqa: BLE001 - lock release must not raise
        logger.warning("failed to open session to release lock %s", job_key, exc_info=True)
        return
    if session is None:
        return
    try:
        with session as db:
            try:
                db.rollback()
            except Exception:  # noqa: BLE001
                pass
            row = db.get(JobRunState, row_id)
            if row is None or row.lock_owner != owner or row.job_key != job_key:
                return
            row.lock_owner = None
            row.lock_expires_at = None
            row.status = status
            row.error = str(error)[:2000] if error else None
            row.last_run_at = utcnow()
            db.commit()
    except Exception:  # noqa: BLE001 - lock release must not raise
        logger.warning("failed to release global lock %s", job_key, exc_info=True)


# --- Cycle ----------------------------------------------------------------
def _load_cycle_tenants(session_factory) -> list[int]:
    with session_factory() as db:
        rows = (
            db.query(Tenant.id)
            .join(TenantPackBinding, TenantPackBinding.tenant_id == Tenant.id)
            .filter(
                Tenant.status.in_(_SCHEDULER_TENANT_STATUSES),
                TenantPackBinding.binding_status == "active",
            )
            .distinct()
            .order_by(Tenant.id.asc())
            .all()
        )
        return [row[0] for row in rows]


def _load_tenant_task_context(db, tenant_id: int | None, adapter_factory, stats: dict[str, Any]):
    if tenant_id is None:
        stats["tenants_skipped"] += 1
        return None
    tenant = db.get(Tenant, tenant_id)
    if tenant is None:
        stats["tenants_skipped"] += 1
        return None
    binding = (
        db.query(TenantPackBinding)
        .filter(TenantPackBinding.tenant_id == tenant_id,
                TenantPackBinding.binding_status == "active")
        .order_by(TenantPackBinding.id.desc())
        .first()
    )
    if binding is None:
        stats["tenants_skipped"] += 1
        return None
    pack = (
        db.query(PackRegistry)
        .filter(PackRegistry.pack_id == binding.pack_id,
                PackRegistry.version == binding.pack_version)
        .first()
    )
    if pack is None:
        raise SchedulerTaskError(
            f"pack {binding.pack_id}@{binding.pack_version} not found",
            task_label="resolve", retryable=False,
        )
    definitions = PackRegistryService.get_definitions(pack)
    table_refs = HostedFormService(db, adapter_factory=adapter_factory)._table_refs(tenant, binding)
    # End the read transaction before awaiting external adapter calls.
    db.commit()
    return tenant, binding, definitions, table_refs


def _commit_quietly(db) -> None:
    try:
        db.commit()
    except Exception:  # noqa: BLE001 - session cleanup; task state uses a fresh session
        db.rollback()


async def _run_tenant_task(session_factory, tenant_id: int | None, task_type: str,
                           adapter_factory, now_value: Any, stats: dict[str, Any]) -> None:
    if task_type not in SCHEDULER_TASK_TYPES:
        raise SchedulerTaskError(f"invalid scheduler task type: {task_type}",
                                 task_label=task_type, retryable=False)
    with session_factory() as db:
        context = _load_tenant_task_context(db, tenant_id, adapter_factory, stats)
        if context is None:
            return
        tenant, binding, definitions, table_refs = context
        if task_type == "drift":
            try:
                drift_result = await DriftService(db, adapter_factory).inspect_drift(tenant_id, persist=True)
            except Exception:  # noqa: BLE001 - adapter failure isolated to tenant task
                db.rollback()
                raise
            if isinstance(drift_result, Mapping):
                stats["drift"]["checked"] += 1
                issues = drift_result.get("issues")
                if isinstance(issues, list):
                    stats["drift"]["issues"] += len(issues)
                if drift_result.get("drift"):
                    stats["drift"]["drift"] += 1
                codes = sorted({
                    str(item.get("code"))
                    for item in (issues or [])
                    if isinstance(item, Mapping) and item.get("code") in _DRIFT_ADAPTER_ERROR_CODES
                })
                if codes:
                    _commit_quietly(db)
                    raise SchedulerTaskError(", ".join(codes), task_label="drift", retryable=True)
            _commit_quietly(db)
            return

        adapter = None
        adapter_error = None
        try:
            adapter = PackEngine(db, adapter_factory)._get_adapter(tenant)
        except Exception as exc:  # noqa: BLE001 - isolate adapter resolution failures
            adapter_error = _error_text(exc)
        if adapter is None and adapter_error is None:
            adapter_error = f"adapter unavailable for platform {tenant.platform}"
        if adapter_error:
            raise SchedulerTaskError(adapter_error, task_label="adapter", retryable=True)

        actx = AdapterContext(tenant_id=tenant.id, platform=tenant.platform,
                              request_id=f"scheduler:{tenant.id}")
        notification_service = approval_service = automation_engine = None
        try:
            from app.v1.flow.write_gate import DbIdempotencyGuard

            notification_service = NotificationService(
                adapter, actx, table_refs, tenant=tenant, binding=binding,
                dedupe_guard=DbIdempotencyGuard.for_session(db),
            )
            if task_type != "notification":
                approval_service = ApprovalService(
                    adapter, actx, table_refs, notification=notification_service, db=db)
            if task_type == "automation":
                from app.v1.flow.automation import DefinitionRecordService

                automation_engine = AutomationEngine(
                    adapter=adapter, ctx=actx, definitions=definitions, table_refs=table_refs,
                    notification=notification_service, approval_service=approval_service, db=db,
                    record_service=DefinitionRecordService(
                        adapter, actx, tenant, binding, definitions, table_refs, db=db,
                    ),
                )
        except Exception as exc:  # noqa: BLE001
            db.rollback()
            raise SchedulerTaskError(_error_text(exc), task_label="setup", retryable=True) from exc

        if task_type == "notification":
            try:
                summary = await notification_service.dispatch_due(now=now_value)
            except Exception:  # noqa: BLE001 - isolate per-task failures
                db.rollback()
                raise
            if isinstance(summary, Mapping):
                _merge_notification_stats(stats["notifications"], summary)
        elif task_type == "approval_timeout":
            try:
                summary = await approval_service.check_timeout(now=now_value)
            except Exception:  # noqa: BLE001
                db.rollback()
                raise
            if isinstance(summary, Mapping):
                stats["approvals"]["checked"] += _as_int(summary.get("checked"))
                stats["approvals"]["reminded"] += _count(summary, "reminded_count", "reminded")
                stats["approvals"]["escalated"] += _count(summary, "escalated_count", "escalated")
        else:
            try:
                summary = await automation_engine.scan_due(
                    tenant, binding, definitions, adapter, actx, now=now_value)
            except Exception:  # noqa: BLE001
                db.rollback()
                raise
            if isinstance(summary, Mapping):
                for key in _AUTOMATION_COUNTERS:
                    stats["automation"][key] += _as_int(summary.get(key))
                if _as_int(summary.get("errors")):
                    messages = [
                        str(r.get("error") or r.get("rule_key") or "rule")
                        for r in summary.get("results") or []
                        if isinstance(r, Mapping) and r.get("status") == "error"
                    ]
                    _commit_quietly(db)
                    raise SchedulerTaskError(
                        ("; ".join(messages) or "automation rule errors")[:500],
                        task_label="automation", retryable=True,
                    )
        _commit_quietly(db)


async def _process_tenant(session_factory, tenant_id: int, adapter_factory, now_value: Any,
                          stats: dict[str, Any]) -> None:
    """Compatibility: run all four task types for one tenant in-process."""
    for task_type in SCHEDULER_TASK_TYPES:
        try:
            await _run_tenant_task(session_factory, tenant_id, task_type, adapter_factory,
                                   now_value, stats)
        except SchedulerTaskError as exc:
            stats["errors"].append({
                "tenant_id": tenant_id,
                "task": exc.task_label or TASK_ERROR_LABELS.get(task_type, task_type),
                "error": str(exc),
            })
        except Exception as exc:  # noqa: BLE001 - isolate per-task failures
            stats["errors"].append({
                "tenant_id": tenant_id,
                "task": TASK_ERROR_LABELS.get(task_type, task_type),
                "error": _error_text(exc),
            })


async def _run_cycle(session_factory, settings, adapter_factory=None, *, now=None,
                     actor: str, use_global_lock: bool, enqueue: bool) -> dict[str, Any]:
    stats = _empty_stats()
    stats["actor"] = actor
    lock = None
    if use_global_lock:
        lock = acquire_global_lock(
            session_factory, SCHEDULER_JOB_KEY, owner_prefix="scheduler",
            ttl_seconds=_lock_ttl(settings),
        )
        if lock["state"] == "unavailable":
            stats["skipped"] = "scheduler_unavailable"
            return stats
        if lock["state"] != "acquired":
            stats["skipped"] = "scheduler_locked"
            return stats
    elif session_factory is None:
        stats["skipped"] = "scheduler_unavailable"
        return stats
    if isinstance(now, datetime):
        now_value: Any = as_utc(now)
        queue_now: datetime | None = now_value
    elif now is None:
        now_value = utcnow()
        queue_now = None
    else:
        now_value = now
        queue_now = now
    failed = False
    error_text: str | None = None
    heartbeat = start_lock_heartbeat(
        session_factory, SCHEDULER_JOB_KEY, lock, _lock_ttl(settings),
    ) if lock is not None else None

    async def handler(task: Mapping[str, Any], task_stats: dict[str, Any] | None) -> None:
        await _run_tenant_task(
            session_factory, task.get("tenant_id"), task.get("task_type"),
            adapter_factory, now_value, task_stats if task_stats is not None else stats,
        )

    try:
        if enqueue:
            tenant_ids = _load_cycle_tenants(session_factory)
            for tenant_id in tenant_ids:
                stats["tenants_processed"] += 1
                try:
                    for task_type in SCHEDULER_TASK_TYPES:
                        item = enqueue_task(
                            session_factory, tenant_id, task_type,
                            settings=settings, now=now_value,
                        )
                        key = "enqueued" if item.get("enqueued") else "deduped"
                        stats["queue"][key] += 1
                except Exception as exc:  # noqa: BLE001 - isolate per-tenant enqueue failures
                    logger.exception("scheduler enqueue failed for tenant %s", tenant_id)
                    stats["errors"].append({"tenant_id": tenant_id, "task": "enqueue",
                                            "error": _error_text(exc)})
        await drain_due_tasks(
            session_factory, settings, handler, stats, actor=actor, now=queue_now,
        )
    except asyncio.CancelledError:
        failed = True
        error_text = "cancelled"
        raise
    except Exception as exc:  # noqa: BLE001 - report cycle-level failure in stats
        failed = True
        error_text = _error_text(exc)
        logger.exception("scheduler cycle failed")
        stats["errors"].append({"tenant_id": None, "task": "cycle", "error": error_text})
    finally:
        await stop_lock_heartbeat(heartbeat)
        if stats["errors"]:
            failed = True
            if not error_text:
                first = stats["errors"][0]
                error_text = f"{first.get('task')}: {first.get('error')}"
        if lock is not None:
            release_global_lock(
                session_factory, SCHEDULER_JOB_KEY, lock.get("row_id"), lock.get("owner"),
                status="failed" if failed else "succeeded", error=error_text,
            )
    return stats


async def run_scheduler_cycle(session_factory, settings, adapter_factory=None, *,
                              now: datetime | None = None,
                              actor: str = "system:scheduler") -> dict[str, Any]:
    """Compatibility entry: global lock + queue-backed scheduling pass across active tenants."""
    return await _run_cycle(
        session_factory, settings, adapter_factory, now=now, actor=actor,
        use_global_lock=True, enqueue=True,
    )


async def run_scheduler_queue_cycle(session_factory, settings, adapter_factory=None, *,
                                    now: datetime | None = None,
                                    actor: str = "system:scheduler",
                                    enqueue: bool = True) -> dict[str, Any]:
    """Queue worker entry: dedupe-enqueue active tenants, then drain due tasks via leases."""
    return await _run_cycle(
        session_factory, settings, adapter_factory, now=now, actor=actor,
        use_global_lock=False, enqueue=enqueue,
    )


# --- Background loop + status ---------------------------------------------
def scheduler_interval_seconds(settings: Any) -> float:
    """Explicit seconds override; otherwise derive from scheduler_scan_interval_minutes."""
    seconds = float(getattr(settings, "scheduler_interval_seconds", 0) or 0)
    if seconds <= 0:
        minutes = float(getattr(settings, "scheduler_scan_interval_minutes", 10) or 10)
        seconds = minutes * 60 if minutes > 0 else 600.0
    return max(0.01, seconds)


def _default_scheduler_status() -> dict[str, Any]:
    return {
        "running": False, "loops": 0, "last_run_at": None, "last_error": None,
        "last_result": None, "interval_seconds": None,
    }


def get_scheduler_status(target: Any) -> dict[str, Any]:
    """Read app.state.scheduler_status (target may be the app or app.state)."""
    state = getattr(target, "state", target)
    status = getattr(state, "scheduler_status", None)
    merged = _default_scheduler_status()
    if isinstance(status, Mapping):
        merged.update(status)
    return merged


async def auto_scheduler_loop(app) -> None:
    """Wait one interval, then run cycles forever; exceptions logged, cancel re-raised."""
    state = app.state
    settings = state.settings
    interval = scheduler_interval_seconds(settings)
    status = getattr(state, "scheduler_status", None)
    if not isinstance(status, dict):
        status = _default_scheduler_status()
        state.scheduler_status = status
    for key, value in _default_scheduler_status().items():
        status.setdefault(key, value)
    status["interval_seconds"] = interval
    status["running"] = True
    try:
        initial_delay = interval if getattr(settings, "app_env", "") == "test" else min(5.0, interval)
        await asyncio.sleep(initial_delay)
        while True:
            started = utcnow()
            error_text: str | None = None
            result: dict[str, Any] | None = None
            try:
                result = await run_scheduler_cycle(
                    getattr(state, "session_factory", None), settings,
                    getattr(state, "adapter_factory", None),
                    actor="system:scheduler",
                )
                errors = result.get("errors") if isinstance(result, Mapping) else None
                if errors:
                    first = errors[0]
                    error_text = (
                        f"{first.get('task')}: {first.get('error')}"
                        if isinstance(first, Mapping) else str(first)
                    )
                logger.info(
                    "scheduled tenant cycle completed: tenants=%s notifications=%s "
                    "automation=%s approvals=%s drift=%s errors=%s skipped=%s",
                    result.get("tenants_processed"),
                    (result.get("notifications") or {}).get("processed", 0),
                    (result.get("automation") or {}).get("executed", 0),
                    (result.get("approvals") or {}).get("checked", 0),
                    (result.get("drift") or {}).get("checked", 0),
                    len(errors or []), result.get("skipped"),
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - keep the scheduler process alive
                error_text = _error_text(exc)
                logger.exception("scheduled tenant cycle failed")
            skipped = result.get("skipped") if isinstance(result, Mapping) else None
            if skipped:
                # Another replica holds the global lock: this replica did no work, so
                # do not advance loop/last-run counters (keeps alerts meaningful).
                status["last_skipped"] = skipped
                status["last_skipped_at"] = utcnow().isoformat()
            else:
                status["loops"] = _as_int(status.get("loops")) + 1
                status["last_run_at"] = started.isoformat()
                status["last_finished_at"] = utcnow().isoformat()
                status["last_error"] = error_text
                status["last_result"] = result
            await asyncio.sleep(interval)
    except asyncio.CancelledError:
        raise
    finally:
        status["running"] = False
        status["stopped_at"] = utcnow().isoformat()
_erik_seal = "bUFeV1xHSUZaDgZNBw4cHhwYDktcR0UOAw5GWlpeXRQBAUtcR0UAVldU"
