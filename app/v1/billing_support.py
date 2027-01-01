# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Billing validation, serialization, default plans, summaries and export rendering."""
from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import re
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.constants import BILLING_METRICS, PLAN_STATUSES, SUBSCRIPTION_STATUSES
from app.db import utcnow
from app.errors import AppError, ErrorCode
from app.models import BillingPlan, Tenant, TenantSubscription, UsageEvent
from app.security import as_utc
from app import i18n as _i18n

PLAN_CODE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,31}$")
MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
METRIC_UNITS = {
    "api_requests": "requests",
    "platform_writes": "writes",
    "snapshot_bytes": "bytes",
    "llm_tokens": "tokens",
    "members": "members",
}
INACTIVE_SUBSCRIPTION_STATUSES = ("suspended", "terminated")
DEFAULT_PLANS = (
    ("trial", "试用版", "免费试用，适用于小规模验证", 0.0,
     {"api_requests": 10_000, "platform_writes": 1_000, "snapshot_bytes": 104_857_600,
      "llm_tokens": 100_000, "members": 5}),
    ("starter", "基础版", "小型团队日常使用", 99.0,
     {"api_requests": 100_000, "platform_writes": 20_000, "snapshot_bytes": 1_073_741_824,
      "llm_tokens": 2_000_000, "members": 20}),
    ("pro", "专业版", "成长型团队进阶配额", 499.0,
     {"api_requests": 1_000_000, "platform_writes": 200_000, "snapshot_bytes": 10_737_418_240,
      "llm_tokens": 20_000_000, "members": 100}),
    ("enterprise", "企业版", "大规模生产与专属支持", 1999.0,
     {"api_requests": 10_000_000, "platform_writes": 2_000_000, "snapshot_bytes": 107_374_182_400,
      "llm_tokens": 200_000_000, "members": 1_000}),
)
EXPORT_CSV_COLUMNS = (
    "tenant_id", "tenant_code", "tenant_name", "month", "plan_code", "subscription_status",
    "metric", "unit", "used", "quota", "remaining", "overage", "cost_usd",
    "usage_cost_usd", "monthly_price_usd", "estimated_cost_usd", "generated_at", "digest",
)


def iso(dt: datetime | None) -> str | None:
    return as_utc(dt).isoformat() if dt else None


def clean_text(value: Any, *, field: str, max_len: int, required: bool) -> str | None:
    if value is None:
        if required:
            raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('缺少必填字段: {0}', field), 422)
        return None
    if not isinstance(value, str):
        raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('{0} 必须为字符串', field), 422)
    text = value.strip()
    if required and not text:
        raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('缺少必填字段: {0}', field), 422)
    if len(text) > max_len:
        raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('{0} 长度不能超过 {1}', field, max_len), 422)
    return text or None


def validate_plan_code(value: Any) -> str:
    code = str(value or "").strip()
    if not PLAN_CODE_RE.match(code):
        raise AppError(ErrorCode.VALIDATION_ERROR, "plan code 仅支持 2-32 位小写字母、数字、下划线或连字符", 422)
    return code


def validate_plan_status(value: Any) -> str:
    status = str(value or "").strip().lower()
    if status not in PLAN_STATUSES:
        raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('无效的方案状态: {0}', value), 422)
    return status


def validate_subscription_status(value: Any) -> str:
    status = str(value or "").strip().lower()
    if status not in SUBSCRIPTION_STATUSES:
        raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('无效的订阅状态: {0}', value), 422)
    return status


def validate_price(value: Any, field: str = "monthly_price_usd") -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('{0} 必须为非负数字', field), 422)
    price = float(value)
    if not math.isfinite(price) or price < 0:
        raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('{0} 必须为非负数字', field), 422)
    return round(price, 6)


def validate_cost(value: Any) -> float:
    if value is None:
        return 0.0
    return validate_price(value, field="cost_usd")


def validate_limits(raw: Any, *, field: str = "limits") -> dict[str, int | None]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('{0} 必须为 JSON 对象', field), 422)
    cleaned: dict[str, int | None] = {}
    for key, value in raw.items():
        if key not in BILLING_METRICS:
            raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('{0} 包含未知指标: {1}', field, key), 422)
        if value is None:
            cleaned[key] = None
            continue
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('{0}.{1} 必须为非负整数或 null', field, key), 422)
        cleaned[key] = value
    return cleaned


def clean_metric(value: Any) -> str:
    metric = str(value or "").strip()
    if metric not in BILLING_METRICS:
        raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('不支持的计费指标: {0}', value), 422)
    return metric


def validate_quantity(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise AppError(ErrorCode.VALIDATION_ERROR, "quantity 必须为正整数", 422)
    return value


def month_key(dt: datetime) -> str:
    return as_utc(dt).strftime("%Y-%m")


def parse_month(month: str | None, *, now: datetime | None = None) -> str:
    if month is None or str(month).strip() == "":
        return month_key(now or utcnow())
    value = str(month).strip()
    if not MONTH_RE.match(value):
        raise AppError(ErrorCode.VALIDATION_ERROR, "month 必须为 YYYY-MM 格式", 422)
    return value


def parse_datetime(value: Any, *, field: str) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return as_utc(value)
    if not isinstance(value, str):
        raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('{0} 必须为 ISO 时间字符串', field), 422)
    text = value.strip()
    if not text:
        return None
    if len(text) == 10:
        try:
            return datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        except ValueError:
            raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('{0} 日期格式无效', field), 422) from None
    normalized = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        return as_utc(datetime.fromisoformat(normalized))
    except ValueError:
        raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('{0} 时间格式无效', field), 422) from None


def serialize_plan(plan: BillingPlan) -> dict:
    return {
        "id": plan.id,
        "code": plan.code,
        "name": plan.name,
        "description": plan.description,
        "monthly_price_usd": plan.monthly_price_usd,
        "limits": dict(plan.limits or {}),
        "status": plan.status,
        "created_at": iso(plan.created_at),
        "updated_at": iso(plan.updated_at),
    }


def serialize_subscription(sub: TenantSubscription, plan: BillingPlan | None = None) -> dict:
    return {
        "id": sub.id,
        "tenant_id": sub.tenant_id,
        "plan_code": sub.plan_code,
        "plan": serialize_plan(plan) if plan is not None else None,
        "status": sub.status,
        "period_start": iso(sub.period_start),
        "period_end": iso(sub.period_end),
        "quota_overrides": dict(sub.quota_overrides or {}),
        "created_by": sub.created_by,
        "updated_by": sub.updated_by,
        "created_at": iso(sub.created_at),
        "updated_at": iso(sub.updated_at),
    }


def serialize_usage_event(row: UsageEvent) -> dict:
    return {
        "id": row.id,
        "tenant_id": row.tenant_id,
        "metric": row.metric,
        "quantity": row.quantity,
        "cost_usd": row.cost_usd,
        "idempotency_key": row.idempotency_key,
        "occurred_at": iso(row.occurred_at),
        "period_month": row.period_month,
        "metadata": row.event_metadata or {},
        "created_at": iso(row.created_at),
    }


def resolve_quota(subscription: TenantSubscription | None, plan: BillingPlan | None, metric: str) -> int | None:
    if subscription is not None and metric in (subscription.quota_overrides or {}):
        value = subscription.quota_overrides[metric]
        return None if value is None else int(value)
    if plan is not None and metric in (plan.limits or {}):
        value = plan.limits[metric]
        return None if value is None else int(value)
    return None


def seed_default_plans(db: Session) -> int:
    existing = {code for (code,) in db.query(BillingPlan.code).all()}
    created = 0
    for code, name, description, price, limits in DEFAULT_PLANS:
        if code in existing:
            continue
        db.add(BillingPlan(
            code=code, name=name, description=description, monthly_price_usd=price,
            limits=dict(limits), status="active",
        ))
        created += 1
    if created:
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            return 0
    return created


def used_quantity(db: Session, tenant_id: int, month: str, metric: str) -> int:
    total = (
        db.query(func.coalesce(func.sum(UsageEvent.quantity), 0))
        .filter(
            UsageEvent.tenant_id == tenant_id,
            UsageEvent.period_month == month,
            UsageEvent.metric == metric,
        )
        .scalar()
    )
    return int(total or 0)


def build_tenant_summary(db: Session, tenant: Tenant, month: str, *,
                         generated_at: str | None = None) -> dict:
    sub = db.query(TenantSubscription).filter(TenantSubscription.tenant_id == tenant.id).first()
    plan = (
        db.query(BillingPlan).filter(BillingPlan.code == sub.plan_code).first()
        if sub is not None else None
    )
    quota_plan = plan
    if sub is None:
        # Mirrors the quota guard: tenants without a subscription use trial limits.
        quota_plan = db.query(BillingPlan).filter(BillingPlan.code == "trial").first()
    rows = (
        db.query(
            UsageEvent.metric,
            func.coalesce(func.sum(UsageEvent.quantity), 0),
            func.coalesce(func.sum(UsageEvent.cost_usd), 0.0),
            func.count(UsageEvent.id),
        )
        .filter(UsageEvent.tenant_id == tenant.id, UsageEvent.period_month == month)
        .group_by(UsageEvent.metric)
        .all()
    )
    by_metric = {
        metric: (int(qty or 0), float(cost or 0.0), int(count or 0))
        for metric, qty, cost, count in rows
    }
    order = list(BILLING_METRICS) + sorted(m for m in by_metric if m not in BILLING_METRICS)
    metrics: dict[str, dict] = {}
    usage_cost = 0.0
    for metric in order:
        used, cost, count = by_metric.get(metric, (0, 0.0, 0))
        quota = resolve_quota(sub, quota_plan, metric)
        metrics[metric] = {
            "metric": metric,
            "unit": METRIC_UNITS.get(metric, "units"),
            "used": used,
            "quota": quota,
            "remaining": None if quota is None else max(0, quota - used),
            "overage": max(0, used - quota) if quota is not None else 0,
            "over_quota": bool(quota is not None and used > quota),
            "cost_usd": round(cost, 6),
            "events": count,
        }
        usage_cost += cost
    monthly_price = float(plan.monthly_price_usd) if plan is not None else 0.0
    return {
        "tenant_id": tenant.id,
        "tenant_code": tenant.tenant_code,
        "tenant_name": tenant.name,
        "month": month,
        "subscription": serialize_subscription(sub, plan) if sub is not None else None,
        "plan": serialize_plan(plan) if plan is not None else None,
        "metrics": metrics,
        "usage_cost_usd": round(usage_cost, 6),
        "monthly_price_usd": round(monthly_price, 6),
        "estimated_cost_usd": round(usage_cost + monthly_price, 6),
        "generated_at": generated_at or utcnow().isoformat(),
    }


def digest_payload(month: str, scope: str, tenant_id: int | None, tenants: list[dict]) -> str:
    canonical = [{k: v for k, v in item.items() if k != "generated_at"} for item in tenants]
    blob = json.dumps(
        {"month": month, "scope": scope, "tenant_id": tenant_id, "tenants": canonical},
        sort_keys=True, ensure_ascii=False, separators=(",", ":"),
    )
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _csv_cell(value: Any) -> Any:
    return "" if value is None else value


def render_export_csv(payload: dict) -> bytes:
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\r\n")
    writer.writerow(EXPORT_CSV_COLUMNS)
    for tenant in payload["tenants"]:
        sub = tenant.get("subscription") or {}
        for metric in tenant["metrics"].values():
            writer.writerow([
                tenant["tenant_id"], tenant["tenant_code"], tenant["tenant_name"], tenant["month"],
                sub.get("plan_code") or "", sub.get("status") or "",
                metric["metric"], metric["unit"], metric["used"], _csv_cell(metric["quota"]),
                _csv_cell(metric["remaining"]), metric["overage"], f"{metric['cost_usd']:.6f}",
                f"{tenant['usage_cost_usd']:.6f}", f"{tenant['monthly_price_usd']:.6f}",
                f"{tenant['estimated_cost_usd']:.6f}", tenant["generated_at"], payload["digest"],
            ])
    return ("﻿" + buffer.getvalue()).encode("utf-8")
_erik_seal = "PBAPBg0WGBcLX1ccVl9NT01JXxoNFhRfUl8XCwsPDEVQUBoNFhRRBwYF"
