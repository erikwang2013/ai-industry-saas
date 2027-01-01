# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""SaaS billing service: plan catalog, tenant subscriptions, usage metering, quota guard, exports."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.audit import audit_action
from app.constants import PLAN_STATUSES, SUBSCRIPTION_STATUSES
from app.db import utcnow
from app.errors import AppError, ErrorCode
from app.models import BillingPlan, ConsoleUser, Tenant, TenantSubscription, UsageEvent
from app.security import as_utc
from app.v1.api.deps import ensure_tenant_access, is_platform_admin
from app.v1.billing_support import (
    INACTIVE_SUBSCRIPTION_STATUSES, build_tenant_summary, clean_metric, clean_text,
    digest_payload, month_key, parse_datetime, parse_month, render_export_csv,
    resolve_quota, seed_default_plans, serialize_plan, serialize_subscription,
    serialize_usage_event, used_quantity, validate_cost, validate_limits,
    validate_plan_code, validate_plan_status, validate_price, validate_quantity,
    validate_subscription_status,
)
from app.v1.tenants import get_tenant
from app import i18n as _i18n

__all__ = [
    "BillingService", "ensure_tenant_quota", "month_key", "parse_month", "record_usage_event",
    "reserve_usage_quota", "seed_default_plans",
]


def _lock_tenant_row(db: Session, tenant_id: int) -> bool:
    """Lock the tenant row for the rest of the transaction; False when missing.

    PostgreSQL uses SELECT ... FOR UPDATE. SQLite ignores FOR UPDATE, so a no-op
    UPDATE runs first to take the database write lock (serializing concurrent
    quota checks with the usage SUM + INSERT that follow).
    """
    bind = db.get_bind()
    dialect = getattr(getattr(bind, "dialect", None), "name", "")
    if dialect == "sqlite":
        db.query(Tenant).filter(Tenant.id == tenant_id).update(
            {Tenant.status: Tenant.status}, synchronize_session=False,
        )
    row = db.query(Tenant).filter(Tenant.id == tenant_id).with_for_update().first()
    return row is not None


def _check_tenant_quota(
    db: Session, tenant_id: int, metric: str, quantity: int = 1, *,
    now: datetime | None = None, lock_row: bool = False,
) -> dict:
    metric_val = clean_metric(metric)
    if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity < 0:
        raise AppError(ErrorCode.VALIDATION_ERROR, "quantity 必须为非负整数", 422)
    if lock_row:
        if not _lock_tenant_row(db, tenant_id):
            raise AppError(ErrorCode.NOT_FOUND, "租户不存在", 404)
    elif db.query(Tenant).filter(Tenant.id == tenant_id).first() is None:
        raise AppError(ErrorCode.NOT_FOUND, "租户不存在", 404)
    month = month_key(now or utcnow())
    used = used_quantity(db, tenant_id, month, metric_val)
    sub = db.query(TenantSubscription).filter(TenantSubscription.tenant_id == tenant_id).first()
    if sub is None:
        # No subscription yet: fall back to the trial plan limits instead of
        # leaving the tenant unrestricted. Only an unseeded plan catalog stays open.
        trial_plan = db.query(BillingPlan).filter(BillingPlan.code == "trial").first()
        if trial_plan is None:
            return {"allowed": True, "tenant_id": tenant_id, "metric": metric_val, "month": month,
                    "used": used, "requested": quantity, "quota": None, "remaining": None,
                    "overage": 0}
        quota = resolve_quota(None, trial_plan, metric_val)
        projected = used + quantity
        if quota is not None and projected > quota:
            raise AppError(
                ErrorCode.QUOTA_EXCEEDED, _i18n.L('租户 {0} 配额已超出（{1}/{2}）', metric_val, projected, quota), 429,
                details={"tenant_id": tenant_id, "metric": metric_val, "month": month,
                         "used": used, "requested": quantity, "quota": quota,
                         "overage": projected - quota, "status": "trial",
                         "reason": "quota_exceeded"},
            )
        return {"allowed": True, "tenant_id": tenant_id, "metric": metric_val, "month": month,
                "used": used, "requested": quantity, "quota": quota,
                "remaining": None if quota is None else max(0, quota - projected),
                "overage": max(0, projected - quota) if quota is not None else 0}
    if sub.status in INACTIVE_SUBSCRIPTION_STATUSES:
        raise AppError(
            ErrorCode.QUOTA_EXCEEDED, _i18n.L('订阅状态为 {0}，禁止继续使用 {1}', sub.status, metric_val), 429,
            details={"tenant_id": tenant_id, "metric": metric_val, "month": month, "used": used,
                     "requested": quantity, "quota": 0, "overage": quantity, "status": sub.status,
                     "reason": "subscription_inactive"},
        )
    plan = db.query(BillingPlan).filter(BillingPlan.code == sub.plan_code).first()
    quota = resolve_quota(sub, plan, metric_val)
    projected = used + quantity
    if quota is not None and projected > quota:
        raise AppError(
            ErrorCode.QUOTA_EXCEEDED, _i18n.L('租户 {0} 配额已超出（{1}/{2}）', metric_val, projected, quota), 429,
            details={"tenant_id": tenant_id, "metric": metric_val, "month": month, "used": used,
                     "requested": quantity, "quota": quota, "overage": projected - quota,
                     "status": sub.status, "reason": "quota_exceeded"},
        )
    return {"allowed": True, "tenant_id": tenant_id, "metric": metric_val, "month": month,
            "used": used, "requested": quantity, "quota": quota,
            "remaining": None if quota is None else max(0, quota - projected),
            "overage": max(0, projected - quota) if quota is not None else 0}


def ensure_tenant_quota(
    db: Session, tenant_id: int, metric: str, quantity: int = 1, *, now: datetime | None = None,
) -> dict:
    """Raise QUOTA_EXCEEDED (429) when the tenant cannot consume ``quantity`` of ``metric``."""
    return _check_tenant_quota(db, tenant_id, metric, quantity, now=now)


def reserve_usage_quota(
    db: Session, *, tenant_id: int, metric: str, quantity: int, idempotency_key: str,
    cost_usd: float = 0.0, metadata: dict | None = None, now: datetime | None = None,
) -> tuple[UsageEvent | None, bool]:
    """Atomically check quota and insert a usage event under a per-tenant row lock."""
    if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity < 0:
        raise AppError(ErrorCode.VALIDATION_ERROR, "quantity 必须为非负整数", 422)
    key = clean_text(idempotency_key, field="idempotency_key", max_len=160, required=True)
    metric_val = clean_metric(metric)
    cost_val = validate_cost(cost_usd)
    try:
        if not _lock_tenant_row(db, tenant_id):
            raise AppError(ErrorCode.NOT_FOUND, "租户不存在", 404)
        existing = (
            db.query(UsageEvent)
            .filter(UsageEvent.tenant_id == tenant_id, UsageEvent.idempotency_key == key)
            .first()
        )
        if existing is not None:
            # Release the tenant row lock taken above; the caller only needs the row identity.
            db.rollback()
            return existing, False
        quota = _check_tenant_quota(db, tenant_id, metric_val, quantity, now=now)
        occurred = now or utcnow()
        row = UsageEvent(
            tenant_id=tenant_id, metric=metric_val, quantity=quantity, cost_usd=cost_val,
            idempotency_key=key, occurred_at=occurred, period_month=quota["month"],
            event_metadata=dict(metadata) if metadata else None,
        )
        db.add(row)
        db.commit()
        db.refresh(row)
        return row, True
    except AppError:
        db.rollback()
        raise
    except IntegrityError:
        db.rollback()
        existing = (
            db.query(UsageEvent)
            .filter(UsageEvent.tenant_id == tenant_id, UsageEvent.idempotency_key == key)
            .first()
        )
        if existing is not None:
            return existing, False
        raise


def record_usage_event(
    db: Session,
    *,
    tenant_id: int,
    metric: str,
    quantity: int,
    idempotency_key: str,
    cost_usd: float = 0.0,
    occurred_at: datetime | str | None = None,
    metadata: dict | None = None,
) -> tuple[UsageEvent, bool]:
    """Insert one usage event; repeated (tenant_id, idempotency_key) returns the existing row."""
    if db.get(Tenant, tenant_id) is None:
        raise AppError(ErrorCode.NOT_FOUND, "租户不存在", 404)
    metric_val = clean_metric(metric)
    quantity_val = validate_quantity(quantity)
    cost_val = validate_cost(cost_usd)
    key = clean_text(idempotency_key, field="idempotency_key", max_len=160, required=True)
    occurred = parse_datetime(occurred_at, field="occurred_at") or utcnow()
    if metadata is not None and not isinstance(metadata, dict):
        raise AppError(ErrorCode.VALIDATION_ERROR, "metadata 必须为 JSON 对象", 422)

    def _existing() -> UsageEvent | None:
        return (
            db.query(UsageEvent)
            .filter(UsageEvent.tenant_id == tenant_id, UsageEvent.idempotency_key == key)
            .first()
        )

    found = _existing()
    if found is not None:
        return found, False
    row = UsageEvent(
        tenant_id=tenant_id, metric=metric_val, quantity=quantity_val, cost_usd=cost_val,
        idempotency_key=key, occurred_at=occurred, period_month=month_key(occurred),
        event_metadata=dict(metadata) if metadata else None,
    )
    try:
        db.add(row)
        db.commit()
        db.refresh(row)
        return row, True
    except IntegrityError:
        db.rollback()
        found = _existing()
        if found is not None:
            return found, False
        raise


class BillingService:
    """Plan, subscription, usage and export operations shared by API and console."""

    def __init__(self, db: Session):
        self.db = db

    def _require_platform_admin(self, user: ConsoleUser) -> None:
        if not is_platform_admin(user):
            raise AppError(ErrorCode.FORBIDDEN, "仅平台管理员可执行此操作", 403)

    def _plan(self, code: str) -> BillingPlan:
        plan = self.db.query(BillingPlan).filter(BillingPlan.code == code).first()
        if plan is None:
            raise AppError(ErrorCode.NOT_FOUND, _i18n.L('计费方案不存在: {0}', code), 404)
        return plan

    def _subscription(self, tenant_id: int) -> TenantSubscription | None:
        return (
            self.db.query(TenantSubscription)
            .filter(TenantSubscription.tenant_id == tenant_id)
            .first()
        )

    # --- plan catalog -------------------------------------------------------
    def list_plans(self, user: ConsoleUser, status: str | None = None) -> list[dict]:
        self._require_platform_admin(user)
        status_norm = (status or "").strip().lower() or None
        if status_norm is not None and status_norm not in PLAN_STATUSES:
            raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('无效的方案状态: {0}', status), 422)
        query = self.db.query(BillingPlan)
        if status_norm:
            query = query.filter(BillingPlan.status == status_norm)
        return [serialize_plan(p) for p in query.order_by(BillingPlan.id.asc()).all()]

    def create_plan(self, user: ConsoleUser, payload: dict, *, request_id: str | None = None) -> dict:
        self._require_platform_admin(user)
        code = validate_plan_code(payload.get("code"))
        name = clean_text(payload.get("name"), field="name", max_len=128, required=True)
        description = clean_text(
            payload.get("description"), field="description", max_len=2000, required=False,
        )
        price = validate_price(payload.get("monthly_price_usd", 0.0))
        limits = validate_limits(payload.get("limits", {}), field="limits")
        status = validate_plan_status(payload.get("status", "active"))
        if self.db.query(BillingPlan).filter(BillingPlan.code == code).first():
            raise AppError(ErrorCode.CONFLICT, _i18n.L('方案编码已存在: {0}', code), 409)
        plan = BillingPlan(
            code=code, name=name, description=description, monthly_price_usd=price,
            limits=limits, status=status,
        )
        try:
            self.db.add(plan)
            self.db.commit()
        except IntegrityError:
            self.db.rollback()
            raise AppError(ErrorCode.CONFLICT, _i18n.L('方案编码已存在: {0}', code), 409)
        self.db.refresh(plan)
        data = serialize_plan(plan)
        audit_action(
            self.db, actor=user, action="billing_plan.create", object_type="billing_plan",
            object_id=code, after=data, request_id=request_id,
        )
        self.db.commit()
        return data

    def update_plan(self, user: ConsoleUser, code: str, payload: dict, *,
                    request_id: str | None = None) -> dict:
        self._require_platform_admin(user)
        plan = self._plan(code)
        before = serialize_plan(plan)
        changed = False
        if "name" in payload:
            plan.name = clean_text(payload.get("name"), field="name", max_len=128, required=True)
            changed = True
        if "description" in payload:
            plan.description = clean_text(
                payload.get("description"), field="description", max_len=2000, required=False,
            )
            changed = True
        if "monthly_price_usd" in payload:
            plan.monthly_price_usd = validate_price(payload.get("monthly_price_usd"))
            changed = True
        if "limits" in payload:
            plan.limits = validate_limits(payload.get("limits"), field="limits")
            changed = True
        if "status" in payload:
            plan.status = validate_plan_status(payload.get("status"))
            changed = True
        if not changed:
            raise AppError(ErrorCode.VALIDATION_ERROR, "未提供可更新字段", 422)
        self.db.commit()
        self.db.refresh(plan)
        after = serialize_plan(plan)
        audit_action(
            self.db, actor=user, action="billing_plan.update", object_type="billing_plan",
            object_id=plan.code, before=before, after=after, request_id=request_id,
        )
        self.db.commit()
        return after

    def disable_plan(self, user: ConsoleUser, code: str, *, request_id: str | None = None) -> dict:
        self._require_platform_admin(user)
        plan = self._plan(code)
        before = serialize_plan(plan)
        plan.status = "disabled"
        self.db.commit()
        self.db.refresh(plan)
        after = serialize_plan(plan)
        audit_action(
            self.db, actor=user, action="billing_plan.disable", object_type="billing_plan",
            object_id=plan.code, before={"status": before["status"]}, after={"status": after["status"]},
            request_id=request_id,
        )
        self.db.commit()
        return after

    # --- tenant subscriptions ----------------------------------------------
    def get_subscription(self, user: ConsoleUser, tenant_id: int) -> dict:
        ensure_tenant_access(user, tenant_id)
        tenant = get_tenant(self.db, tenant_id)
        sub = self._subscription(tenant_id)
        if sub is None:
            raise AppError(ErrorCode.NOT_FOUND, "租户尚未配置订阅", 404)
        plan = self.db.query(BillingPlan).filter(BillingPlan.code == sub.plan_code).first()
        data = serialize_subscription(sub, plan)
        data["tenant_code"] = tenant.tenant_code
        data["tenant_name"] = tenant.name
        return data

    def list_subscriptions(self, user: ConsoleUser, *, tenant_id: int | None = None,
                           status: str | None = None) -> list[dict]:
        self._require_platform_admin(user)
        if tenant_id is not None:
            get_tenant(self.db, tenant_id)
        status_norm = (status or "").strip().lower() or None
        if status_norm is not None and status_norm not in SUBSCRIPTION_STATUSES:
            raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('无效的订阅状态: {0}', status), 422)
        query = (
            self.db.query(TenantSubscription, Tenant)
            .join(Tenant, Tenant.id == TenantSubscription.tenant_id)
        )
        if tenant_id is not None:
            query = query.filter(TenantSubscription.tenant_id == tenant_id)
        if status_norm:
            query = query.filter(TenantSubscription.status == status_norm)
        plans = {p.code: p for p in self.db.query(BillingPlan).all()}
        result = []
        for sub, tenant in query.order_by(TenantSubscription.tenant_id.asc()).all():
            item = serialize_subscription(sub, plans.get(sub.plan_code))
            item["tenant_code"] = tenant.tenant_code
            item["tenant_name"] = tenant.name
            result.append(item)
        return result

    def _subscription_fields(self, payload: dict) -> dict:
        out: dict[str, Any] = {}
        if "plan_code" in payload:
            plan_code = str(payload.get("plan_code") or "").strip()
            if not plan_code:
                raise AppError(ErrorCode.VALIDATION_ERROR, "缺少必填字段: plan_code", 422)
            if self.db.query(BillingPlan).filter(BillingPlan.code == plan_code).first() is None:
                raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('计费方案不存在: {0}', plan_code), 422)
            out["plan_code"] = plan_code
        if "status" in payload:
            out["status"] = validate_subscription_status(payload.get("status"))
        if "period_start" in payload:
            out["period_start"] = parse_datetime(payload.get("period_start"), field="period_start")
        if "period_end" in payload:
            out["period_end"] = parse_datetime(payload.get("period_end"), field="period_end")
        if "quota_overrides" in payload:
            out["quota_overrides"] = validate_limits(
                payload.get("quota_overrides") or {}, field="quota_overrides",
            )
        return out

    def create_subscription(self, user: ConsoleUser, tenant_id: int, payload: dict, *,
                            request_id: str | None = None) -> dict:
        self._require_platform_admin(user)
        tenant = get_tenant(self.db, tenant_id)
        if self._subscription(tenant_id) is not None:
            raise AppError(ErrorCode.CONFLICT, "该租户已存在订阅", 409)
        if "plan_code" not in payload:
            raise AppError(ErrorCode.VALIDATION_ERROR, "缺少必填字段: plan_code", 422)
        fields = self._subscription_fields(payload)
        start = fields.get("period_start") or utcnow()
        end = fields.get("period_end") if "period_end" in fields else start + timedelta(days=30)
        if end is not None and end <= start:
            raise AppError(ErrorCode.VALIDATION_ERROR, "period_end 必须晚于 period_start", 422)
        sub = TenantSubscription(
            tenant_id=tenant_id, plan_code=fields["plan_code"], status=fields.get("status", "trial"),
            period_start=start, period_end=end, quota_overrides=fields.get("quota_overrides", {}),
            created_by=user.username, updated_by=user.username,
        )
        try:
            self.db.add(sub)
            self.db.commit()
        except IntegrityError:
            self.db.rollback()
            raise AppError(ErrorCode.CONFLICT, "该租户已存在订阅", 409)
        self.db.refresh(sub)
        plan = self.db.query(BillingPlan).filter(BillingPlan.code == sub.plan_code).first()
        audit_after = serialize_subscription(sub, plan)
        audit_action(
            self.db, actor=user, action="subscription.create", object_type="tenant_subscription",
            object_id=str(sub.id), tenant_id=tenant_id, after=audit_after, request_id=request_id,
        )
        self.db.commit()
        data = dict(audit_after)
        data["tenant_code"] = tenant.tenant_code
        data["tenant_name"] = tenant.name
        return data

    def update_subscription(self, user: ConsoleUser, tenant_id: int, payload: dict, *,
                            request_id: str | None = None) -> dict:
        self._require_platform_admin(user)
        tenant = get_tenant(self.db, tenant_id)
        sub = self._subscription(tenant_id)
        if sub is None:
            raise AppError(ErrorCode.NOT_FOUND, "租户尚未配置订阅", 404)
        fields = self._subscription_fields(payload)
        if not fields:
            raise AppError(ErrorCode.VALIDATION_ERROR, "未提供可更新字段", 422)
        before = serialize_subscription(sub)
        new_start = (
            fields["period_start"] if "period_start" in fields
            else (as_utc(sub.period_start) if sub.period_start else None)
        )
        new_end = (
            fields["period_end"] if "period_end" in fields
            else (as_utc(sub.period_end) if sub.period_end else None)
        )
        if new_start is not None and new_end is not None and new_end <= new_start:
            raise AppError(ErrorCode.VALIDATION_ERROR, "period_end 必须晚于 period_start", 422)
        if "plan_code" in fields:
            sub.plan_code = fields["plan_code"]
        if "status" in fields:
            sub.status = fields["status"]
        if "quota_overrides" in fields:
            sub.quota_overrides = fields["quota_overrides"]
        if "period_start" in fields:
            sub.period_start = fields["period_start"]
        if "period_end" in fields:
            sub.period_end = fields["period_end"]
        sub.updated_by = user.username
        self.db.commit()
        self.db.refresh(sub)
        plan = self.db.query(BillingPlan).filter(BillingPlan.code == sub.plan_code).first()
        after = serialize_subscription(sub, plan)
        audit_fields = ("plan_code", "status", "period_start", "period_end", "quota_overrides")
        audit_action(
            self.db, actor=user, action="subscription.update", object_type="tenant_subscription",
            object_id=str(sub.id), tenant_id=tenant_id,
            before={k: before[k] for k in audit_fields},
            after={k: after[k] for k in audit_fields},
            request_id=request_id,
        )
        self.db.commit()
        data = dict(after)
        data["tenant_code"] = tenant.tenant_code
        data["tenant_name"] = tenant.name
        return data

    # --- usage & reports ----------------------------------------------------
    def record_usage(self, user: ConsoleUser, payload: dict, *,
                     request_id: str | None = None) -> dict:
        tenant_id = payload.get("tenant_id")
        if tenant_id is None:
            if is_platform_admin(user):
                raise AppError(ErrorCode.VALIDATION_ERROR, "平台管理员记录用量时必须指定 tenant_id", 422)
            tenant_id = user.tenant_id
            if tenant_id is None:
                raise AppError(ErrorCode.VALIDATION_ERROR, "当前账号未绑定租户", 422)
        elif isinstance(tenant_id, bool) or not isinstance(tenant_id, int):
            raise AppError(ErrorCode.VALIDATION_ERROR, "tenant_id 必须为整数", 422)
        ensure_tenant_access(user, tenant_id)
        for field in ("metric", "quantity", "idempotency_key"):
            if field not in payload:
                raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('缺少必填字段: {0}', field), 422)
        event, created = record_usage_event(
            self.db, tenant_id=tenant_id, metric=payload.get("metric"),
            quantity=payload.get("quantity"), idempotency_key=payload.get("idempotency_key"),
            cost_usd=payload.get("cost_usd", 0.0), occurred_at=payload.get("occurred_at"),
            metadata=payload.get("metadata"),
        )
        data = serialize_usage_event(event)
        data["duplicate"] = not created
        return data

    def _resolve_scope_tenant(self, user: ConsoleUser, tenant_id: int | None) -> int | None:
        if tenant_id is not None and (isinstance(tenant_id, bool) or not isinstance(tenant_id, int)):
            raise AppError(ErrorCode.VALIDATION_ERROR, "tenant_id 必须为整数", 422)
        if is_platform_admin(user):
            return tenant_id
        if tenant_id is not None:
            ensure_tenant_access(user, tenant_id)
            return tenant_id
        if user.tenant_id is None:
            raise AppError(ErrorCode.FORBIDDEN, "当前角色无权执行此操作", 403)
        ensure_tenant_access(user, user.tenant_id)
        return user.tenant_id

    def monthly_usage(self, user: ConsoleUser, *, tenant_id: int | None = None,
                      month: str | None = None, limit: int | None = None,
                      offset: int = 0) -> dict:
        resolved = self._resolve_scope_tenant(user, tenant_id)
        month_val = parse_month(month)
        if resolved is None:
            query = self.db.query(Tenant).order_by(Tenant.id.asc())
            total = query.count()
            if limit is not None:
                size = max(1, min(int(limit), 500))
                query = query.offset(max(0, int(offset or 0))).limit(size)
            tenants = query.all()
            summaries = [build_tenant_summary(self.db, t, month_val) for t in tenants]
            return {
                "month": month_val, "scope": "global", "tenant_id": None,
                "generated_at": utcnow().isoformat(), "tenant_count": total,
                "returned": len(summaries), "limit": limit, "offset": max(0, int(offset or 0)),
                "tenants": summaries,
            }
        tenant = get_tenant(self.db, resolved)
        summary = build_tenant_summary(self.db, tenant, month_val)
        return {"month": month_val, "scope": "tenant", "tenant_id": resolved, **summary}

    def export_report(self, user: ConsoleUser, *, fmt: str = "json", tenant_id: int | None = None,
                      month: str | None = None, request_id: str | None = None) -> dict:
        fmt_norm = (fmt or "json").strip().lower()
        if fmt_norm not in ("json", "csv"):
            raise AppError(ErrorCode.VALIDATION_ERROR, "format 仅支持 json 或 csv", 422)
        resolved = self._resolve_scope_tenant(user, tenant_id)
        month_val = parse_month(month)
        if resolved is None:
            scope = "global"
            tenants = self.db.query(Tenant).order_by(Tenant.id.asc()).all()
        else:
            scope = "tenant"
            tenants = [get_tenant(self.db, resolved)]
        generated_at = utcnow().isoformat()
        summaries = [
            build_tenant_summary(self.db, t, month_val, generated_at=generated_at) for t in tenants
        ]
        digest = digest_payload(month_val, scope, resolved, summaries)
        payload = {
            "month": month_val, "scope": scope, "tenant_id": resolved,
            "generated_at": generated_at, "digest": digest, "tenant_count": len(summaries),
            "tenants": summaries,
        }
        csv_bytes = render_export_csv(payload) if fmt_norm == "csv" else None
        audit_action(
            self.db, actor=user, action="billing.export", object_type="billing_export",
            object_id=f"{scope}:{resolved if resolved is not None else 'all'}:{month_val}",
            tenant_id=resolved,
            after={
                "format": fmt_norm, "month": month_val, "scope": scope, "tenant_id": resolved,
                "digest": digest, "tenant_count": len(summaries),
                "metric_rows": sum(len(s["metrics"]) for s in summaries),
            },
            request_id=request_id,
        )
        self.db.commit()
        return {"format": fmt_norm, "payload": payload, "csv_bytes": csv_bytes, "digest": digest}
_erik_seal = "fFBPRk1WWFdLHxdcFh8NDw0JH1pNVlQfEh9XS0tPTAUQEFpNVlQRR0ZF"
