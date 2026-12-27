# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Process-level LLM usage/cost counters and persistent tenant monthly budget.

Counters are keyed by (provider, model) for lifetime totals and by
(month, provider, model) for the UTC YYYY-MM monthly bucket used by budgets.
When a tenant scope (``tenant_scope``) carries a DB session/factory, usage and
errors are also appended to ``erik_usage_event`` (metric ``llm_tokens``) and
budget checks use per-tenant DB totals plus plan/quota overrides, so limits
survive restarts and are shared across processes.

shortcut: budget check and usage insert are separate transactions, so a burst of
concurrent calls can overshoot the limit by in-flight calls; switch to a DB
row lock/conditional update if strict concurrency accounting is required.
"""
from __future__ import annotations

import logging
import threading
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from typing import Any, Iterator

logger = logging.getLogger(__name__)

_SCOPE: ContextVar[dict[str, Any] | None] = ContextVar("llm_usage_scope", default=None)

_LOCK = threading.Lock()
_TOTALS: dict[tuple[str, str], dict[str, Any]] = {}
_MONTHLY: dict[tuple[str, str, str], dict[str, Any]] = {}


def _month_key(now: datetime | None = None) -> str:
    return (now or datetime.now(timezone.utc)).strftime("%Y-%m")


def _label(value: Any, default: str = "unknown") -> str:
    text = str(value).strip() if value is not None else ""
    return text or default


def _empty() -> dict[str, Any]:
    return {
        "input_tokens": 0,
        "output_tokens": 0,
        "cost_usd": 0.0,
        "requests_ok": 0,
        "requests_error": 0,
    }


def _safe_int(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _safe_float(value: Any) -> float:
    try:
        return max(0.0, float(value or 0.0))
    except (TypeError, ValueError):
        return 0.0


@contextmanager
def tenant_scope(
    *, tenant_id: Any, db: Any = None, session_factory: Any = None,
    run_id: str | None = None, settings: Any = None, request_id: str | None = None,
) -> Iterator[dict[str, Any]]:
    """Bind the current async task/thread to one tenant for LLM accounting."""
    previous = _SCOPE.get()
    scope = {
        "tenant_id": tenant_id, "db": db, "session_factory": session_factory,
        "run_id": run_id, "settings": settings, "request_id": request_id,
    }
    if tenant_id is None and previous:
        scope = {**previous, **{k: v for k, v in scope.items() if v is not None}}
    token = _SCOPE.set(scope if scope.get("tenant_id") is not None else None)
    try:
        yield scope
    finally:
        _SCOPE.reset(token)


def current_scope() -> dict[str, Any] | None:
    return _SCOPE.get()


def _scope_db_session(scope: dict[str, Any] | None) -> tuple[Any | None, bool]:
    """Open a short-lived session outside the caller's transaction when possible."""
    if not scope:
        return None, False
    factory = scope.get("session_factory")
    if callable(factory):
        try:
            return factory(), True
        except Exception as exc:  # noqa: BLE001
            logger.warning("llm usage session factory failed: %s", type(exc).__name__)
            return None, False
    db = scope.get("db")
    if db is None:
        return None, False
    try:
        bind = db.get_bind()
        engine = getattr(bind, "engine", None) or bind
        if engine is None or not hasattr(engine, "connect"):
            return None, False
        from sqlalchemy.orm import Session as SASession
        return SASession(bind=engine, expire_on_commit=False), True
    except Exception as exc:  # noqa: BLE001
        logger.warning("llm usage session open failed: %s", type(exc).__name__)
        return None, False


def _persist_event(
    scope: dict[str, Any] | None, *, provider: str, model: str, status: str,
    input_tokens: int = 0, output_tokens: int = 0, cost_usd: float = 0.0,
) -> None:
    if not scope or scope.get("tenant_id") is None:
        return
    session, own = _scope_db_session(scope)
    if session is None:
        return
    try:
        from app.models import UsageEvent
        now = datetime.now(timezone.utc)
        inp, out = _safe_int(input_tokens), _safe_int(output_tokens)
        session.add(UsageEvent(
            tenant_id=int(scope["tenant_id"]),
            metric="llm_tokens",
            quantity=inp + out,
            cost_usd=_safe_float(cost_usd),
            idempotency_key=f"llm:{status}:{uuid.uuid4().hex}",
            occurred_at=now,
            period_month=_month_key(now),
            event_metadata={
                "provider": provider, "model": model, "status": status,
                "input_tokens": inp, "output_tokens": out,
                "run_id": scope.get("run_id"), "request_id": scope.get("request_id"),
            },
        ))
        session.commit()
    except Exception as exc:  # noqa: BLE001 - accounting must not break LLM calls
        try:
            session.rollback()
        except Exception:  # noqa: BLE001
            pass
        logger.warning("llm usage persistence failed: %s", type(exc).__name__)
    finally:
        if own:
            try:
                session.close()
            except Exception:  # noqa: BLE001
                pass


def tenant_usage_totals(db: Any, tenant_id: int, month: str | None = None) -> dict[str, Any]:
    """Aggregate persisted LLM token/cost usage for one tenant and UTC month."""
    from sqlalchemy import func
    from app.models import UsageEvent
    target = month or _month_key()
    tokens, cost, requests = db.query(
        func.coalesce(func.sum(UsageEvent.quantity), 0),
        func.coalesce(func.sum(UsageEvent.cost_usd), 0.0),
        func.count(UsageEvent.id),
    ).filter(
        UsageEvent.tenant_id == tenant_id,
        UsageEvent.period_month == target,
        UsageEvent.metric == "llm_tokens",
    ).one()
    return {
        "month": target, "tokens": int(tokens or 0),
        "cost_usd": float(cost or 0.0), "requests": int(requests or 0),
    }


def _resolve_budget_settings(settings: Any = None, scope: dict[str, Any] | None = None) -> Any:
    if settings is not None:
        return settings
    if scope and scope.get("settings") is not None:
        return scope.get("settings")
    try:
        from app.config import get_settings
        return get_settings()
    except Exception:  # noqa: BLE001 - budget guard must not break callers
        return None


def tenant_budget_status(
    db: Any, tenant_id: int, month: str | None = None, settings: Any = None,
) -> dict[str, Any]:
    """Persistent per-tenant monthly LLM usage and effective budget status."""
    from app.models import BillingPlan, TenantSubscription
    from app.v1.billing_support import INACTIVE_SUBSCRIPTION_STATUSES, parse_month
    settings = _resolve_budget_settings(settings)
    target = parse_month(month, now=datetime.now(timezone.utc))
    usage = tenant_usage_totals(db, tenant_id, target)
    subscription = db.query(TenantSubscription).filter(
        TenantSubscription.tenant_id == tenant_id
    ).first()
    plan = (
        db.query(BillingPlan).filter(BillingPlan.code == subscription.plan_code).first()
        if subscription is not None else None
    )

    token_budget: int | None = None
    token_source = "none"
    token_unlimited = False
    overrides = (subscription.quota_overrides or {}) if subscription is not None else {}
    limits = (plan.limits or {}) if plan is not None else {}
    if subscription is not None and "llm_tokens" in overrides:
        raw = overrides["llm_tokens"]
        token_source = "subscription"
        if raw is None:
            token_unlimited = True
        else:
            try:
                token_budget = max(0, int(raw))
            except (TypeError, ValueError):
                token_source = "none"
    elif plan is not None and "llm_tokens" in limits:
        raw = limits["llm_tokens"]
        token_source = "plan"
        if raw is None:
            token_unlimited = True
        else:
            try:
                token_budget = max(0, int(raw))
            except (TypeError, ValueError):
                token_source = "none"
    else:
        global_tokens = _safe_int(getattr(settings, "llm_monthly_token_budget", 0))
        if global_tokens > 0:
            token_budget, token_source = global_tokens, "global"

    cost_budget: float | None = None
    cost_source = "none"
    global_cost = _safe_float(getattr(settings, "llm_monthly_cost_budget_usd", 0.0))
    if global_cost > 0:
        cost_budget, cost_source = global_cost, "global"

    tokens, cost = usage["tokens"], usage["cost_usd"]
    reason: str | None = None
    if subscription is not None and subscription.status in INACTIVE_SUBSCRIPTION_STATUSES:
        reason = f"subscription is {subscription.status}"
    elif not token_unlimited and token_budget is not None and tokens >= token_budget:
        reason = f"monthly token budget reached ({tokens} >= {token_budget})"
    elif cost_budget is not None and cost >= cost_budget:
        reason = f"monthly cost budget reached ({cost:.6f} >= {cost_budget:.6f} USD)"

    return {
        "tenant_id": tenant_id,
        "month": target,
        "usage": {
            "tokens": tokens, "cost_usd": cost, "requests": usage["requests"],
        },
        "token_budget": token_budget,
        "token_budget_source": token_source,
        "cost_budget_usd": cost_budget,
        "cost_budget_source": cost_source,
        "remaining_tokens": (
            None if token_unlimited or token_budget is None else max(0, token_budget - tokens)
        ),
        "remaining_cost_usd": (
            None if cost_budget is None else max(0.0, cost_budget - cost)
        ),
        "subscription": (
            {"plan_code": subscription.plan_code, "status": subscription.status}
            if subscription is not None else None
        ),
        "exceeded": reason is not None,
        "reason": reason,
    }


def record_usage(
    provider: Any,
    model: Any,
    *,
    input_tokens: Any = 0,
    output_tokens: Any = 0,
    cost_usd: Any = 0.0,
) -> None:
    """Record one successful LLM completion and its usage."""
    prov, mdl = _label(provider), _label(model)
    inp, out, cost = _safe_int(input_tokens), _safe_int(output_tokens), _safe_float(cost_usd)
    month = _month_key()
    with _LOCK:
        for bucket in (_TOTALS.setdefault((prov, mdl), _empty()),
                       _MONTHLY.setdefault((month, prov, mdl), _empty())):
            bucket["input_tokens"] += inp
            bucket["output_tokens"] += out
            bucket["cost_usd"] += cost
            bucket["requests_ok"] += 1
    _persist_event(
        _SCOPE.get(), provider=prov, model=mdl, status="ok",
        input_tokens=inp, output_tokens=out, cost_usd=cost,
    )


def record_error(provider: Any, model: Any) -> None:
    """Record one failed LLM completion attempt."""
    prov, mdl = _label(provider), _label(model)
    month = _month_key()
    with _LOCK:
        _TOTALS.setdefault((prov, mdl), _empty())["requests_error"] += 1
        _MONTHLY.setdefault((month, prov, mdl), _empty())["requests_error"] += 1
    _persist_event(_SCOPE.get(), provider=prov, model=mdl, status="error")


def monthly_totals(month: str | None = None) -> dict[str, Any]:
    """Aggregate usage across all providers/models for one UTC month."""
    target = month or _month_key()
    totals = _empty()
    with _LOCK:
        for (bucket_month, _prov, _mdl), bucket in _MONTHLY.items():
            if bucket_month != target:
                continue
            for key in totals:
                totals[key] += bucket[key]
    return totals


def budget_exceeded(settings: Any = None) -> str | None:
    """Return a human-readable reason when the current month is at/over budget."""
    scope = _SCOPE.get()
    if settings is None:
        settings = _resolve_budget_settings(None, scope)
    if scope and scope.get("tenant_id") is not None:
        session, own = _scope_db_session(scope)
        if session is not None:
            try:
                status = tenant_budget_status(
                    session, int(scope["tenant_id"]), _month_key(),
                    settings if settings is not None else scope.get("settings"),
                )
                return status["reason"]
            except Exception as exc:  # noqa: BLE001 - fall back to local counters
                logger.warning("tenant llm budget check failed: %s", type(exc).__name__)
            finally:
                if own:
                    try:
                        session.close()
                    except Exception:  # noqa: BLE001
                        pass
    token_budget = _safe_int(getattr(settings, "llm_monthly_token_budget", 0))
    cost_budget = _safe_float(getattr(settings, "llm_monthly_cost_budget_usd", 0.0))
    if token_budget <= 0 and cost_budget <= 0:
        return None
    totals = monthly_totals()
    tokens = totals["input_tokens"] + totals["output_tokens"]
    cost = totals["cost_usd"]
    if token_budget > 0 and tokens >= token_budget:
        return f"monthly token budget reached ({tokens} >= {token_budget})"
    if cost_budget > 0 and cost >= cost_budget:
        return f"monthly cost budget reached ({cost:.6f} >= {cost_budget:.6f} USD)"
    return None


def snapshot() -> dict[str, Any]:
    """Copy current counters for /metrics and tests."""
    month = _month_key()
    with _LOCK:
        totals = [
            {"provider": prov, "model": mdl, **bucket}
            for (prov, mdl), bucket in sorted(_TOTALS.items())
        ]
        monthly = [
            {"month": m, "provider": prov, "model": mdl, **bucket}
            for (m, prov, mdl), bucket in sorted(
                _MONTHLY.items(), key=lambda item: (item[0][0], item[0][1], item[0][2])
            )
        ]
    return {
        "month": month,
        "totals": [dict(item) for item in totals],
        "monthly": [dict(item) for item in monthly],
    }


def reset() -> None:
    """Clear all counters (tests / explicit operator reset)."""
    with _LOCK:
        _TOTALS.clear()
        _MONTHLY.clear()
_erik_seal = "bUFeV1xHSUZaDgZNBw4cHhwYDktcR0UOAw5GWlpeXRQBAUtcR0UAVldU"
