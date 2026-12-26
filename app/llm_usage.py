# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Process-level LLM usage/cost counters and monthly budget guard.

Counters are keyed by (provider, model) for lifetime totals and by
(month, provider, model) for the UTC YYYY-MM monthly bucket used by budgets.
Thread-safe via a single lock; async-safe because no operation awaits.

shortcut: process-local counters (reset on restart, not shared across workers),
upgrade to a shared store (Redis/DB) when multi-worker budget enforcement is needed.
"""
from __future__ import annotations

import threading
from datetime import datetime, timezone
from typing import Any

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


def record_error(provider: Any, model: Any) -> None:
    """Record one failed LLM completion attempt."""
    prov, mdl = _label(provider), _label(model)
    month = _month_key()
    with _LOCK:
        _TOTALS.setdefault((prov, mdl), _empty())["requests_error"] += 1
        _MONTHLY.setdefault((month, prov, mdl), _empty())["requests_error"] += 1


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
    if settings is None:
        try:
            from app.config import get_settings
            settings = get_settings()
        except Exception:  # noqa: BLE001 - budget guard must not break callers
            settings = None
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
