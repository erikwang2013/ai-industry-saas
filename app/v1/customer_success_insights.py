# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""P9-CS-01 customer health score and support diagnostics (per-source degradation)."""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.constants import ACTIVE_BINDING_STATUSES, ADMIN_API_PREFIX
from app.db import utcnow
from app.models import (
    ConsoleUser, JobRunState, RuntimeAuditLog, SchedulerTask, Tenant, TenantPackBinding,
)
from app.security import as_utc
from app.v1.billing_support import build_tenant_summary, month_key
from app.v1.customer_success import _error_text, _iso, build_lifecycle_state
from app.v1.pack.drift import DriftService
from app.v1.pack.installer import PackEngine
from app.v1.tenants import get_tenant, serialize_tenant

HEALTH_WEIGHTS = {
    "lifecycle": 25, "pack": 20, "scheduler": 15,
    "notifications": 10, "activity": 15, "quota": 15,
}
HEALTH_GRADES = ((80, "healthy"), (60, "watch"), (40, "at_risk"), (0, "critical"))
GRADE_LABELS = {"healthy": "健康", "watch": "关注", "at_risk": "风险", "critical": "严重"}


def _factor(key: str, label: str, score: float, detail: dict) -> dict:
    score = int(max(0, min(100, round(score))))
    weight = HEALTH_WEIGHTS[key]
    status = "ok" if score >= 80 else ("warn" if score >= 50 else "bad")
    return {"key": key, "label": label, "weight": weight, "score": score,
            "weighted": round(weight * score / 100.0, 2), "status": status, "detail": detail}


def _degraded_factor(key: str, label: str, exc: Exception) -> dict:
    return {"key": key, "label": label, "weight": HEALTH_WEIGHTS[key], "score": 50,
            "weighted": round(HEALTH_WEIGHTS[key] * 50 / 100.0, 2), "status": "degraded",
            "detail": {"error": _error_text(exc)}}


def _factor_lifecycle(state: dict) -> dict:
    status = state["lifecycle_status"]
    score = {"active": 100, "trial": 60 if state["expiring_soon"] else 85,
             "grace": 45, "suspended": 15, "terminated": 0}[status]
    return _factor("lifecycle", "租户生命周期", score, {
        "lifecycle_status": status, "tenant_status": state["tenant_status"],
        "subscription_status": state["subscription_status"],
        "expires_at": state["expires_at"], "days_remaining": state["days_remaining"],
    })


async def _factor_pack(db: Session, tenant: Tenant, adapter_factory) -> dict:
    binding = (
        db.query(TenantPackBinding)
        .filter(TenantPackBinding.tenant_id == tenant.id,
                TenantPackBinding.binding_status.in_(ACTIVE_BINDING_STATUSES))
        .order_by(TenantPackBinding.id.desc()).first()
    )
    if binding is None:
        return _factor("pack", "行业包绑定与配置健康", 20, {
            "binding_status": None, "pack_id": None, "pack_version": None,
            "note": "未找到行业包绑定",
        })
    engine = PackEngine(db, adapter_factory=adapter_factory)
    report = await engine.health(tenant.id)
    issues = report.get("issues") or []
    if report.get("ok"):
        score = 100
    else:
        score = max(25, 100 - 20 * len(issues))
    if report.get("partial") or report.get("inspection_errors"):
        score = min(score, 85)
    if binding.binding_status != "active":
        score = min(score, 60)
    return _factor("pack", "行业包绑定与配置健康", score, {
        "binding_status": binding.binding_status, "pack_id": binding.pack_id,
        "pack_version": binding.pack_version, "health_ok": bool(report.get("ok")),
        "partial": bool(report.get("partial")), "checked_assets": report.get("checked_assets"),
        "issues_count": len(issues),
        "issues": [{"code": i.get("code"), "message": i.get("message")} for i in issues[:5]],
    })


def _factor_scheduler(db: Session, tenant_id: int, now: datetime) -> dict:
    def _task_count(since: datetime, status: str) -> int:
        return db.query(func.count(SchedulerTask.id)).filter(
            SchedulerTask.tenant_id == tenant_id, SchedulerTask.status == status,
            SchedulerTask.updated_at >= since,
        ).scalar() or 0

    def _task_alerts(since: datetime) -> int:
        return db.query(func.count(SchedulerTask.id)).filter(
            SchedulerTask.tenant_id == tenant_id, SchedulerTask.alert_flag.is_(True),
            SchedulerTask.updated_at >= since,
        ).scalar() or 0

    def _job_count(since: datetime, alerted: bool | None = None) -> int:
        query = db.query(func.count(JobRunState.id)).filter(
            JobRunState.tenant_id == tenant_id, JobRunState.updated_at >= since)
        if alerted is True:
            query = query.filter(JobRunState.alert_flag.is_(True))
        else:
            query = query.filter(JobRunState.status == "failed")
        return query.scalar() or 0

    since7 = now - timedelta(days=7)
    since30 = now - timedelta(days=30)
    failed7 = _task_count(since7, "failed") + _job_count(since7)
    failed30 = _task_count(since30, "failed") + _job_count(since30)
    dead = _task_count(since30, "dead") + _job_count(since30, alerted=True)
    alerts = _task_alerts(since30) + _job_count(since30, alerted=True)
    score = 100 - min(40, dead * 25) - min(25, failed7 * 5) \
        - min(10, max(0, failed30 - failed7)) - min(10, alerts * 5)
    return _factor("scheduler", "近 7/30 天调度失败与死信", score, {
        "failed_7d": failed7, "failed_30d": failed30,
        "dead_letters_30d": dead, "alerts_30d": alerts,
    })


def _factor_notifications(db: Session, tenant_id: int, now: datetime) -> dict:
    def _count(since: datetime, status: str | None = None, alerted: bool = False) -> int:
        query = db.query(func.count(SchedulerTask.id)).filter(
            SchedulerTask.tenant_id == tenant_id, SchedulerTask.task_type == "notification",
            SchedulerTask.updated_at >= since)
        if alerted:
            query = query.filter(SchedulerTask.alert_flag.is_(True))
        else:
            query = query.filter(SchedulerTask.status == status)
        return query.scalar() or 0

    since7 = now - timedelta(days=7)
    since30 = now - timedelta(days=30)
    failed7 = _count(since7, "failed")
    failed30 = _count(since30, "failed")
    dead = _count(since30, "dead")
    alerts = _count(since30, alerted=True)
    score = 100 - min(45, dead * 25) - min(25, failed7 * 5) \
        - min(10, max(0, failed30 - failed7)) - min(10, alerts * 5)
    return _factor("notifications", "通知发送失败", score, {
        "failed_7d": failed7, "failed_30d": failed30,
        "dead_letters_30d": dead, "alerts_30d": alerts,
    })


def _factor_activity(db: Session, tenant_id: int, now: datetime) -> dict:
    last_login = db.query(func.max(ConsoleUser.last_login_at)).filter(
        ConsoleUser.tenant_id == tenant_id, ConsoleUser.status == "active").scalar()
    last_audit = db.query(func.max(RuntimeAuditLog.created_at)).filter(
        RuntimeAuditLog.tenant_id == tenant_id).scalar()
    active_users = db.query(func.count(ConsoleUser.id)).filter(
        ConsoleUser.tenant_id == tenant_id, ConsoleUser.status == "active").scalar() or 0
    stamps = [as_utc(v) for v in (last_login, last_audit) if v is not None]
    last_activity = max(stamps) if stamps else None
    days = int((now - last_activity).total_seconds() // 86400) if last_activity else None
    if days is None:
        score = 35
    elif days <= 7:
        score = 100
    elif days <= 30:
        score = 85
    elif days <= 90:
        score = 65
    else:
        score = 45
    return _factor("activity", "最近登录与活跃度", score, {
        "last_login_at": _iso(last_login), "last_activity_at": _iso(last_activity),
        "days_since_activity": days, "active_users": int(active_users),
    })


def _factor_quota(db: Session, tenant: Tenant, now: datetime) -> dict:
    month = month_key(now)
    summary = build_tenant_summary(db, tenant, month, generated_at=now.isoformat())
    ratios = []
    for metric, row in summary["metrics"].items():
        quota = row.get("quota")
        if quota and quota > 0:
            ratios.append({
                "metric": metric, "used": row["used"], "quota": quota,
                "utilization": round(row["used"] / quota, 4), "over_quota": row["over_quota"],
            })
    if not ratios:
        return _factor("quota", "用量与配额使用率", 80 if summary["subscription"] is None else 100, {
            "month": month, "max_utilization": None, "metrics": [],
            "note": "未配置订阅或配额上限",
        })
    worst = max(ratios, key=lambda r: r["utilization"])
    ratio = worst["utilization"]
    score = 20 if ratio > 1.0 else (45 if ratio >= 0.9 else (75 if ratio >= 0.7 else 100))
    return _factor("quota", "用量与配额使用率", score, {
        "month": month, "max_utilization": ratio,
        "over_quota": any(r["over_quota"] for r in ratios), "metrics": ratios,
    })


async def compute_health_score(
    db: Session, tenant_id: int, *, now: datetime | None = None, adapter_factory=None,
) -> dict:
    now = as_utc(now or utcnow())
    tenant = get_tenant(db, tenant_id)
    state = build_lifecycle_state(db, tenant, now=now, apply_expiry=False)
    factors: list[dict] = []
    warnings: list[dict] = []

    def _sync(key: str, label: str, fn) -> dict:
        try:
            return fn()
        except Exception as exc:  # degrade a single data source
            try:
                db.rollback()
            except Exception:
                pass
            warnings.append({"factor": key, "error": _error_text(exc)})
            return _degraded_factor(key, label, exc)

    factors.append(_sync("lifecycle", "租户生命周期", lambda: _factor_lifecycle(state)))
    try:
        factors.append(await _factor_pack(db, tenant, adapter_factory))
    except Exception as exc:
        try:
            db.rollback()
        except Exception:
            pass
        warnings.append({"factor": "pack", "error": _error_text(exc)})
        factors.append(_degraded_factor("pack", "行业包绑定与配置健康", exc))
    factors.append(_sync("scheduler", "近 7/30 天调度失败与死信",
                         lambda: _factor_scheduler(db, tenant.id, now)))
    factors.append(_sync("notifications", "通知发送失败",
                         lambda: _factor_notifications(db, tenant.id, now)))
    factors.append(_sync("activity", "最近登录与活跃度",
                         lambda: _factor_activity(db, tenant.id, now)))
    factors.append(_sync("quota", "用量与配额使用率", lambda: _factor_quota(db, tenant, now)))
    score = int(round(sum(f["weight"] * f["score"] / 100.0 for f in factors)))
    grade = next(name for threshold, name in HEALTH_GRADES if score >= threshold)
    return {
        "tenant_id": tenant.id, "tenant_code": tenant.tenant_code, "tenant_name": tenant.name,
        "lifecycle_status": state["lifecycle_status"], "score": score, "grade": grade,
        "grade_label": GRADE_LABELS[grade], "degraded": bool(warnings),
        "factors": factors, "warnings": warnings, "model_version": "v1",
        "generated_at": _iso(now),
    }


# ------------------------------------------------------------------ support diagnostics


async def build_support_diagnostics(
    db: Session, tenant_id: int, *, now: datetime | None = None, adapter_factory=None,
) -> dict:
    now = as_utc(now or utcnow())
    tenant = get_tenant(db, tenant_id)
    state = build_lifecycle_state(db, tenant, now=now, apply_expiry=False)
    sections = {
        "tenant": {"status": "ok", "data": serialize_tenant(tenant)},
        "lifecycle": {"status": "ok", "data": state},
    }
    warnings: list[dict] = []

    def _degrade(name: str, exc: Exception) -> None:
        try:
            db.rollback()
        except Exception:
            pass
        error = _error_text(exc)
        warnings.append({"section": name, "error": error})
        sections[name] = {"status": "degraded", "error": error, "data": None}

    try:
        summary = build_tenant_summary(db, tenant, month_key(now), generated_at=now.isoformat())
        sections["billing"] = {"status": "ok", "data": {
            "month": summary["month"], "subscription": summary["subscription"],
            "plan": summary["plan"], "metrics": summary["metrics"],
            "usage_cost_usd": summary["usage_cost_usd"],
            "estimated_cost_usd": summary["estimated_cost_usd"],
        }}
    except Exception as exc:
        _degrade("billing", exc)

    try:
        report = await PackEngine(db, adapter_factory=adapter_factory).health(tenant.id)
        sections["pack_health"] = {"status": "ok", "data": {
            "ok": report.get("ok"), "partial": report.get("partial"),
            "binding": report.get("binding"), "pack_id": report.get("pack_id"),
            "version": report.get("version"), "assets": report.get("assets"),
            "checked_assets": report.get("checked_assets"),
            "issues": report.get("issues") or [],
            "issues_count": len(report.get("issues") or []),
            "inspection_errors": report.get("inspection_errors") or [],
        }}
    except Exception as exc:
        _degrade("pack_health", exc)

    try:
        drift = await DriftService(db, adapter_factory=adapter_factory).inspect_drift(
            tenant.id, persist=False)
        issues = drift.get("issues") or []
        sections["drift"] = {"status": "ok", "data": {
            "ok": drift.get("ok"), "pack_id": drift.get("pack_id"),
            "version": drift.get("version"), "checked_assets": drift.get("checked_assets"),
            "issues": issues, "issues_count": len(issues), "checked_at": drift.get("checked_at"),
        }}
    except Exception as exc:
        _degrade("drift", exc)

    try:
        anomalies = (
            db.query(RuntimeAuditLog)
            .filter(RuntimeAuditLog.tenant_id == tenant.id, RuntimeAuditLog.result != "ok")
            .order_by(RuntimeAuditLog.id.desc()).limit(10).all()
        )
        sections["audit_anomalies"] = {"status": "ok", "data": {
            "items": [{
                "id": row.id, "action": row.action, "object_type": row.object_type,
                "object_id": row.object_id, "actor_type": row.actor_type,
                "actor_id": row.actor_id, "result": row.result, "reason": row.reason,
                "created_at": _iso(row.created_at),
            } for row in anomalies],
            "count": len(anomalies),
        }}
    except Exception as exc:
        _degrade("audit_anomalies", exc)

    sections["impersonation"] = {"status": "ok", "data": {
        "available": True,
        "grant_endpoint": f"{ADMIN_API_PREFIX}/security/impersonation-grants",
        "console_path": "/console/users",
        "note": "平台管理员可创建限时、全程审计的 impersonation 授权后模拟租户用户排障",
    }}
    return {
        "tenant_id": tenant.id, "tenant_code": tenant.tenant_code, "tenant_name": tenant.name,
        "status": "degraded" if warnings else "ok", "generated_at": _iso(now),
        **sections, "warnings": warnings,
    }


# ------------------------------------------------------------------ destruction flow
_erik_seal = "MBwDCgEaFBsHU1sQWlNBQ0FFUxYBGhhTXlMbBwcDAElcXBYBGhhdCwoJ"
