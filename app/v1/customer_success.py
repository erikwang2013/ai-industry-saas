# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""P9-CS-01 customer success: tenant lifecycle states, expiry and success list."""
from __future__ import annotations

import math
from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from app.audit import audit_action
from app.db import utcnow
from app.errors import AppError, ErrorCode
from app.models import BillingPlan, Tenant, TenantSubscription
from app.security import as_utc
from app.v1.billing_support import parse_datetime, seed_default_plans
from app.v1.tenants import get_tenant
from app import i18n as _i18n

LIFECYCLE_STATUSES = ("trial", "active", "grace", "suspended", "terminated")
LIFECYCLE_TRANSITIONS: dict[str, tuple[str, ...]] = {
    "trial": ("active", "grace", "suspended", "terminated"),
    "active": ("grace", "suspended", "terminated"),
    "grace": ("active", "suspended", "terminated"),
    "suspended": ("active", "terminated"),
    "terminated": (),
}
DEFAULT_TRIAL_DAYS = 14
DEFAULT_GRACE_DAYS = 7
DEFAULT_ACTIVE_DAYS = 30
EXPIRY_REMINDER_DAYS = 7


def _iso(value: datetime | None) -> str | None:
    return as_utc(value).isoformat() if value else None


def _error_text(exc: Exception) -> str:
    message = getattr(exc, "message", None) or str(exc)
    return f"{type(exc).__name__}: {message}" if message else type(exc).__name__


def _subscription(db: Session, tenant_id: int) -> TenantSubscription | None:
    return db.query(TenantSubscription).filter(TenantSubscription.tenant_id == tenant_id).first()


def _derive_status(tenant: Tenant, sub: TenantSubscription | None) -> str:
    if tenant.status == "terminated":
        return "terminated"
    if sub is not None and sub.status in LIFECYCLE_STATUSES:
        return sub.status
    return {"frozen": "suspended", "active": "active"}.get(tenant.status, "trial")


def _snapshot(tenant: Tenant, sub: TenantSubscription | None) -> dict:
    return {
        "lifecycle_status": _derive_status(tenant, sub),
        "tenant_status": tenant.status,
        "subscription_status": sub.status if sub else None,
        "plan_code": sub.plan_code if sub else None,
        "period_start": _iso(sub.period_start) if sub else None,
        "period_end": _iso(sub.period_end) if sub else None,
    }


def _sync_tenant_status(tenant: Tenant, target: str) -> None:
    if target == "terminated":
        tenant.status = "terminated"
    elif target == "suspended":
        tenant.status = "frozen"
    elif target in ("trial", "active", "grace") and tenant.status == "frozen":
        tenant.status = "active"
    # Keep "provisioning" on trial/grace so pack install/activate flow still works.


def apply_lifecycle_expiry(
    db: Session, tenant: Tenant, *, now: datetime | None = None,
    request_id: str | None = None, grace_days: int = DEFAULT_GRACE_DAYS,
) -> str:
    """Lazy TTL sweep: trial expired -> grace -> suspended; commits audit rows."""
    now = as_utc(now or utcnow())
    from app.v1.billing import _lock_tenant_row

    _lock_tenant_row(db, tenant.id)
    sub = _subscription(db, tenant.id)
    if sub is None or tenant.status == "terminated":
        return _derive_status(tenant, sub)
    for _ in range(2):
        if sub.status == "trial" and sub.period_end and as_utc(sub.period_end) <= now:
            trial_end = as_utc(sub.period_end)
            before = _snapshot(tenant, sub)
            sub.status = "grace"
            sub.period_end = trial_end + timedelta(days=grace_days)
            sub.updated_by = "system"
            _sync_tenant_status(tenant, "grace")
            db.commit()
            audit_action(db, actor="system", actor_type="system",
                         action="tenant.lifecycle.expire", object_type="tenant",
                         object_id=str(tenant.id), tenant_id=tenant.id, before=before,
                         after=_snapshot(tenant, sub), reason="trial_expired",
                         request_id=request_id)
            db.commit()
            continue
        if sub.status == "grace" and sub.period_end and as_utc(sub.period_end) <= now:
            before = _snapshot(tenant, sub)
            sub.status = "suspended"
            sub.updated_by = "system"
            _sync_tenant_status(tenant, "suspended")
            db.commit()
            audit_action(db, actor="system", actor_type="system",
                         action="tenant.lifecycle.expire", object_type="tenant",
                         object_id=str(tenant.id), tenant_id=tenant.id, before=before,
                         after=_snapshot(tenant, sub), reason="grace_expired",
                         request_id=request_id)
            db.commit()
            continue
        break
    return _derive_status(tenant, sub)


def build_lifecycle_state(
    db: Session, tenant: Tenant, *, now: datetime | None = None,
    request_id: str | None = None, apply_expiry: bool = True,
) -> dict:
    now = as_utc(now or utcnow())
    if apply_expiry:
        apply_lifecycle_expiry(db, tenant, now=now, request_id=request_id)
    sub = _subscription(db, tenant.id)
    status = _derive_status(tenant, sub)
    expires = as_utc(sub.period_end) if sub and sub.period_end and status in ("trial", "grace") else None
    days_remaining = math.ceil((expires - now).total_seconds() / 86400) if expires else None
    seconds_left = (expires - now).total_seconds() if expires else None
    reminder = None
    if status in ("trial", "grace"):
        if seconds_left is not None and seconds_left < 0:
            reminder = f"{status}_overdue"
        elif seconds_left is not None and seconds_left <= EXPIRY_REMINDER_DAYS * 86400:
            reminder = f"{status}_expiring"
    return {
        "tenant_id": tenant.id, "tenant_code": tenant.tenant_code, "tenant_name": tenant.name,
        "lifecycle_status": status, "tenant_status": tenant.status,
        "subscription_status": sub.status if sub else None,
        "has_subscription": sub is not None, "plan_code": sub.plan_code if sub else None,
        "period_start": _iso(sub.period_start) if sub else None,
        "period_end": _iso(sub.period_end) if sub else None,
        "expires_at": _iso(expires),
        "days_remaining": days_remaining,
        "expiring_soon": bool(seconds_left is not None and 0 <= seconds_left <= EXPIRY_REMINDER_DAYS * 86400),
        "overdue": bool(seconds_left is not None and seconds_left < 0),
        "reminder": reminder,
        "allowed_transitions": list(LIFECYCLE_TRANSITIONS.get(status, ())),
        "generated_at": _iso(now),
    }


def get_lifecycle(db: Session, tenant_id: int, *, now: datetime | None = None,
                  request_id: str | None = None) -> dict:
    tenant = get_tenant(db, tenant_id)
    return build_lifecycle_state(db, tenant, now=now, request_id=request_id)


def _ensure_subscription(db: Session, tenant: Tenant, *, status: str, actor,
                         now: datetime) -> TenantSubscription:
    sub = _subscription(db, tenant.id)
    if sub is not None:
        return sub
    seed_default_plans(db)
    preferred = "trial" if status in ("trial", "grace") else "starter"
    plan = db.query(BillingPlan).filter(BillingPlan.code == preferred).first()
    if plan is None:
        plan = db.query(BillingPlan).order_by(BillingPlan.id.asc()).first()
    if plan is None:
        raise AppError(ErrorCode.CONFLICT, "未找到可用的计费套餐", 409)
    days = DEFAULT_TRIAL_DAYS if status == "trial" else (
        DEFAULT_GRACE_DAYS if status == "grace" else DEFAULT_ACTIVE_DAYS)
    sub = TenantSubscription(
        tenant_id=tenant.id, plan_code=plan.code, status=status,
        period_start=now, period_end=now + timedelta(days=days), quota_overrides={},
        created_by=str(getattr(actor, "username", actor) or "system"), updated_by=None,
    )
    db.add(sub)
    db.flush()
    return sub


def transition_lifecycle(
    db: Session, tenant_id: int, to_status: str, *, actor, reason: str,
    expires_at: str | datetime | None = None, request_id: str | None = None,
    now: datetime | None = None,
) -> dict:
    """Move tenant lifecycle along the legal matrix; same-state call is an idempotent no-op."""
    target = str(to_status or "").strip().lower()
    if target not in LIFECYCLE_STATUSES:
        raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('无效的生命周期状态: {0}', to_status), 422,
                       details={"allowed": list(LIFECYCLE_STATUSES)})
    clean_reason = str(reason or "").strip()
    if not clean_reason:
        raise AppError(ErrorCode.VALIDATION_ERROR, "reason 不能为空", 422)
    if len(clean_reason) > 500:
        raise AppError(ErrorCode.VALIDATION_ERROR, "reason 长度不能超过 500", 422)
    wanted_expiry = parse_datetime(expires_at, field="expires_at") if expires_at is not None else None
    now = as_utc(now or utcnow())
    tenant = get_tenant(db, tenant_id)
    from app.v1.billing import _lock_tenant_row

    _lock_tenant_row(db, tenant.id)
    current = apply_lifecycle_expiry(db, tenant, now=now, request_id=request_id)
    if current == target:
        return {"changed": False, "idempotent": True,
                **build_lifecycle_state(db, tenant, now=now, apply_expiry=False)}
    allowed = LIFECYCLE_TRANSITIONS.get(current, ())
    if target not in allowed:
        raise AppError(
            ErrorCode.INVALID_TRANSITION, _i18n.L('不允许从 {0} 迁移到 {1}', current, target), 409,
            details={"from": current, "to": target, "allowed": list(allowed)},
        )
    before = _snapshot(tenant, _subscription(db, tenant.id))
    sub = _ensure_subscription(db, tenant, status=target, actor=actor, now=now)
    if target in ("trial", "grace", "active"):
        if wanted_expiry is not None and wanted_expiry <= now:
            raise AppError(ErrorCode.VALIDATION_ERROR, "expires_at 必须晚于当前时间", 422)
        days = {"trial": DEFAULT_TRIAL_DAYS, "grace": DEFAULT_GRACE_DAYS,
                "active": DEFAULT_ACTIVE_DAYS}[target]
        sub.period_start = now
        sub.period_end = wanted_expiry or (now + timedelta(days=days))
    sub.status = target
    sub.updated_by = str(getattr(actor, "username", actor) or "system")
    _sync_tenant_status(tenant, target)
    db.commit()
    audit_action(
        db, actor=actor, action="tenant.lifecycle.transition", object_type="tenant",
        object_id=str(tenant.id), tenant_id=tenant.id, before=before, after=_snapshot(tenant, sub),
        reason=clean_reason, request_id=request_id,
    )
    db.commit()
    return {"changed": True, "idempotent": False,
            **build_lifecycle_state(db, tenant, now=now, apply_expiry=False)}


def terminate_tenant(
    db: Session, tenant_id: int, *, actor, reason: str, confirm: bool,
    request_id: str | None = None, now: datetime | None = None,
) -> dict:
    if confirm is not True:
        raise AppError(ErrorCode.VALIDATION_ERROR, "终止租户需要显式确认（confirm=true）", 422)
    return transition_lifecycle(
        db, tenant_id, "terminated", actor=actor, reason=reason, request_id=request_id, now=now,
    )


async def list_customer_success(
    db: Session, *, lifecycle_status: str | None = None, now: datetime | None = None,
    adapter_factory=None, request_id: str | None = None, compute_health: bool = True,
    tenant_id: int | None = None,
) -> dict:
    if lifecycle_status is not None and lifecycle_status not in LIFECYCLE_STATUSES:
        raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('无效的生命周期状态: {0}', lifecycle_status), 422)
    from app.v1.customer_success_insights import compute_health_score

    now = as_utc(now or utcnow())
    query = db.query(Tenant).order_by(Tenant.id.asc())
    if tenant_id is not None:
        query = query.filter(Tenant.id == tenant_id)
    rows: list[tuple[tuple, dict]] = []
    for tenant in query.all():
        state = build_lifecycle_state(db, tenant, now=now, request_id=request_id, apply_expiry=False)
        if lifecycle_status and state["lifecycle_status"] != lifecycle_status:
            continue
        health = None
        if compute_health:
            try:
                summary = await compute_health_score(
                    db, tenant.id, now=now, adapter_factory=adapter_factory)
                health = {"score": summary["score"], "grade": summary["grade"],
                          "grade_label": summary["grade_label"], "degraded": summary["degraded"]}
            except Exception as exc:  # isolate per-tenant failures
                health = {"score": None, "grade": "unknown", "grade_label": "未知",
                          "degraded": True, "error": _error_text(exc)}
        item = {
            "tenant_id": state["tenant_id"], "tenant_code": state["tenant_code"],
            "tenant_name": state["tenant_name"], "lifecycle_status": state["lifecycle_status"],
            "tenant_status": state["tenant_status"],
            "subscription_status": state["subscription_status"], "plan_code": state["plan_code"],
            "expires_at": state["expires_at"], "days_remaining": state["days_remaining"],
            "expiring_soon": state["expiring_soon"], "overdue": state["overdue"],
            "reminder": state["reminder"], "health": health,
        }
        rows.append(((state["expires_at"] is None, state["expires_at"] or "", tenant.id), item))
    rows.sort(key=lambda pair: pair[0])
    items = [item for _, item in rows]
    return {
        "generated_at": _iso(now), "count": len(items), "items": items,
        "reminders": [item for item in items if item["reminder"]],
        "expiring_soon_count": sum(1 for item in items if item["expiring_soon"]),
    }


# ------------------------------------------------------------------ health score



# ------------------------------------------------------------------ help center

def help_summary() -> dict:
    return {
        "title": "客户成功帮助中心",
        "summary": "自助排障入口、租户生命周期说明与联系方式。",
        "lifecycle": [
            {"status": "trial", "label": "试用", "description": "带到期日的试用期，到期后自动进入宽限期。"},
            {"status": "active", "label": "正常", "description": "服务正常可用。"},
            {"status": "grace", "label": "宽限", "description": "到期后的宽限期，请尽快续费或转正式。"},
            {"status": "suspended", "label": "暂停", "description": "暂停服务，配额与写入受限，可由平台管理员恢复。"},
            {"status": "terminated", "label": "终止", "description": "服务终止，可申请双人审批的数据销毁。"},
        ],
        "self_service": [
            {"key": "customer_success", "title": "客户成功概览",
             "description": "查看生命周期、健康分与试用/宽限到期提醒。",
             "console_path": "/console/customer-success"},
            {"key": "diagnostics", "title": "支持诊断",
             "description": "聚合绑定健康、漂移、订阅配额与近期审计异常。",
             "api_path": "/admin/api/v1/tenants/{tenant_id}/support-diagnostics"},
            {"key": "health", "title": "健康分",
             "description": "查看可解释的健康因子明细。",
             "api_path": "/admin/api/v1/tenants/{tenant_id}/health-score"},
            {"key": "billing", "title": "计费与用量",
             "description": "查看订阅状态、配额与用量明细。",
             "console_path": "/console/billing"},
            {"key": "tasks", "title": "任务中心",
             "description": "查看调度失败任务、死信与告警。",
             "console_path": "/console/tasks"},
            {"key": "audit", "title": "审计日志",
             "description": "查看操作记录与异常审计。",
             "console_path": "/console/audit"},
        ],
        "troubleshooting": [
            {"problem": "健康检查失败或存在漂移",
             "action": "在租户详情或支持诊断中查看 issues，确认绑定与平台资源后执行漂移巡检或重建映射。"},
            {"problem": "订阅暂停或配额受限",
             "action": "在计费页检查订阅状态与配额使用率，由平台管理员调整套餐或解除暂停。"},
            {"problem": "调度任务失败或死信",
             "action": "在任务中心查看 last_error 与告警标记，必要时重试。"},
            {"problem": "需要平台协助排障",
             "action": "由平台管理员创建限时、全程审计的 impersonation 授权，或通过支持邮箱联系。"},
        ],
        "contact": {
            "support_email": "erik@erik.xyz",
            "support_hours": "工作日 9:00-18:00 (Asia/Shanghai)",
            "commercial_note": "商业授权、企业定制与 SLA 支持请联系 erik@erik.xyz",
        },
    }
_erik_seal = "Ig4RGBMIBgkVQUkCSEFTUVNXQQQTCApBTEEJFRUREltOTgQTCApPGRgb"
