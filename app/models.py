# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Control-plane runtime ORM models (B1/B4/B5/B6/B18/B20 + helpers)."""
from __future__ import annotations

from datetime import datetime
from typing import Optional

from sqlalchemy import (
    JSON, BigInteger, Boolean, DateTime, Float, ForeignKey, Index, Integer, String, Text,
    UniqueConstraint, event, func, text,
)
from sqlalchemy.orm import Mapped, mapped_column, Session, synonym

from app.audit_chain import stamp_audit_row
from app.db import Base, utcnow

PK = BigInteger().with_variant(Integer, "sqlite")


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, server_default=func.now(), nullable=False)


class Tenant(TimestampMixin, Base):
    __tablename__ = "erik_tenants"
    __table_args__ = (
        UniqueConstraint("platform", "platform_tenant_key", name="uq_tenant_platform_key"),
    )

    id: Mapped[int] = mapped_column(PK, primary_key=True, autoincrement=True)
    tenant_code: Mapped[str] = mapped_column(String(32), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="provisioning", nullable=False, index=True)
    platform: Mapped[str] = mapped_column(String(16), nullable=False)
    platform_tenant_key: Mapped[str] = mapped_column(String(128), nullable=False)
    timezone: Mapped[str] = mapped_column(String(64), default="Asia/Shanghai", nullable=False)
    locale: Mapped[str] = mapped_column(String(16), default="zh-CN", nullable=False)
    current_pack_id: Mapped[Optional[str]] = mapped_column(String(32))
    current_pack_version: Mapped[Optional[str]] = mapped_column(String(20))
    data_region: Mapped[Optional[str]] = mapped_column(String(32))
    contact_name: Mapped[Optional[str]] = mapped_column(String(64))
    contact_phone: Mapped[Optional[str]] = mapped_column(String(64))
    contact_email: Mapped[Optional[str]] = mapped_column(String(128))


class PackRegistry(TimestampMixin, Base):
    __tablename__ = "erik_pack_registry"
    __table_args__ = (
        UniqueConstraint("pack_id", "version", name="uq_pack_version"),
        Index("idx_pack_status", "status"),
    )

    id: Mapped[int] = mapped_column(PK, primary_key=True, autoincrement=True)
    pack_id: Mapped[str] = mapped_column(String(32), nullable=False)
    version: Mapped[str] = mapped_column(String(20), nullable=False)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    core_version_range: Mapped[str] = mapped_column(String(64), nullable=False)
    manifest: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    manifest_checksum: Mapped[str] = mapped_column(String(64), nullable=False)
    signature: Mapped[Optional[str]] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16), default="draft", nullable=False)
    counts: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    published_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))


class TenantPackBinding(TimestampMixin, Base):
    __tablename__ = "erik_tenant_pack_binding"
    __table_args__ = (
        Index(
            "uq_binding_active_tenant", "tenant_id", unique=True,
            sqlite_where=text("binding_status IN ('installing','active','frozen','switching')"),
            postgresql_where=text("binding_status IN ('installing','active','frozen','switching')"),
        ),
        Index("idx_binding_tenant_status", "tenant_id", "binding_status"),
    )

    id: Mapped[int] = mapped_column(PK, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("erik_tenants.id", ondelete="CASCADE"), nullable=False)
    pack_id: Mapped[str] = mapped_column(String(32), nullable=False)
    pack_version: Mapped[str] = mapped_column(String(20), nullable=False)
    binding_status: Mapped[str] = mapped_column(String(16), default="installing", nullable=False)
    resource_namespace: Mapped[str] = mapped_column(String(64), nullable=False)
    config_snapshot: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    installed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    activated_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    archived_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))


class PackOperationRecord(TimestampMixin, Base):
    __tablename__ = "erik_pack_operation_record"
    __table_args__ = (
        UniqueConstraint("idempotency_key", name="uq_operation_idempotency"),
        Index("idx_operation_tenant_status", "tenant_id", "status"),
    )

    id: Mapped[int] = mapped_column(PK, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("erik_tenants.id", ondelete="CASCADE"), nullable=False)
    op_type: Mapped[str] = mapped_column(String(16), nullable=False)
    from_pack_id: Mapped[Optional[str]] = mapped_column(String(32))
    from_version: Mapped[Optional[str]] = mapped_column(String(20))
    to_pack_id: Mapped[str] = mapped_column(String(32), nullable=False)
    to_version: Mapped[str] = mapped_column(String(20), nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="pending", nullable=False)
    preview_report: Mapped[Optional[dict]] = mapped_column(JSON)
    migration_log: Mapped[Optional[list]] = mapped_column(JSON)
    approval_id: Mapped[Optional[str]] = mapped_column(String(64))
    requested_by: Mapped[str] = mapped_column(String(128), nullable=False)
    executed_by: Mapped[Optional[str]] = mapped_column(String(128))
    rollback_point: Mapped[Optional[str]] = mapped_column(String(255))
    confirm_token: Mapped[Optional[str]] = mapped_column(String(128))
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    error_message: Mapped[Optional[str]] = mapped_column(Text)
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))


class JobRunState(TimestampMixin, Base):
    __tablename__ = "erik_job_run_state"
    __table_args__ = (
        UniqueConstraint("run_id", name="uq_job_run_id"),
        UniqueConstraint("idempotency_key", name="uq_job_idempotency_key"),
        UniqueConstraint("platform_event_id", name="uq_job_platform_event"),
        Index("idx_job_key_status", "job_key", "status", "lock_expires_at"),
        Index("idx_job_tenant_key", "tenant_id", "job_key", "last_run_at"),
    )

    id: Mapped[int] = mapped_column(PK, primary_key=True, autoincrement=True)
    tenant_id: Mapped[Optional[int]] = mapped_column(ForeignKey("erik_tenants.id", ondelete="SET NULL"))
    job_key: Mapped[str] = mapped_column(String(128), nullable=False)
    run_id: Mapped[str] = mapped_column(String(64), nullable=False)
    idempotency_key: Mapped[Optional[str]] = mapped_column(String(160))
    platform_event_id: Mapped[Optional[str]] = mapped_column(String(160))
    lock_owner: Mapped[Optional[str]] = mapped_column(String(64))
    lock_expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(16), default="pending", nullable=False)
    retries: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_run_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    cursor: Mapped[Optional[dict]] = mapped_column(JSON)
    payload_summary: Mapped[Optional[dict]] = mapped_column(JSON)
    error: Mapped[Optional[str]] = mapped_column(Text)
    alert_flag: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)


class TenantPackOverride(TimestampMixin, Base):
    __tablename__ = "erik_tenant_pack_override"
    __table_args__ = (Index("idx_override_tenant_pack_status", "tenant_id", "pack_id", "status"),)

    id: Mapped[int] = mapped_column(PK, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("erik_tenants.id", ondelete="CASCADE"), nullable=False)
    pack_id: Mapped[str] = mapped_column(String(32), nullable=False)
    override_type: Mapped[str] = mapped_column(String(16), nullable=False)
    target_ref: Mapped[str] = mapped_column(String(128), nullable=False)
    override_json: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="draft", nullable=False)
    requested_by: Mapped[Optional[str]] = mapped_column(String(128))
    approved_by: Mapped[Optional[str]] = mapped_column(String(128))
    effective_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))


class PackInstalledAsset(TimestampMixin, Base):
    __tablename__ = "erik_pack_installed_asset"
    __table_args__ = (
        UniqueConstraint("tenant_id", "asset_type", "asset_key", name="uq_asset_tenant_type_key"),
        Index("idx_asset_tenant_pack", "tenant_id", "pack_id", "pack_version"),
    )

    id: Mapped[int] = mapped_column(PK, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("erik_tenants.id", ondelete="CASCADE"), nullable=False)
    pack_id: Mapped[str] = mapped_column(String(32), nullable=False)
    pack_version: Mapped[str] = mapped_column(String(20), nullable=False)
    asset_type: Mapped[str] = mapped_column(String(20), nullable=False)
    asset_key: Mapped[str] = mapped_column(String(128), nullable=False)
    platform_ref: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    checksum: Mapped[Optional[str]] = mapped_column(String(64))
    meta: Mapped[Optional[dict]] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(16), default="active", nullable=False)


class PackSnapshot(Base):
    __tablename__ = "erik_pack_snapshot"

    id: Mapped[int] = mapped_column(PK, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("erik_tenants.id", ondelete="CASCADE"), nullable=False)
    operation_id: Mapped[Optional[int]] = mapped_column(ForeignKey("erik_pack_operation_record.id", ondelete="SET NULL"))
    snapshot_type: Mapped[str] = mapped_column(String(24), nullable=False)
    storage_path: Mapped[str] = mapped_column(String(512), nullable=False)
    checksum: Mapped[str] = mapped_column(String(64), nullable=False)
    size_bytes: Mapped[Optional[int]] = mapped_column(BigInteger)
    row_counts: Mapped[Optional[dict]] = mapped_column(JSON)
    expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, server_default=func.now(), nullable=False)


class PlatformCredential(TimestampMixin, Base):
    __tablename__ = "erik_platform_credential"
    __table_args__ = (UniqueConstraint("tenant_id", "platform", "credential_key", name="uq_credential_ref"),)

    id: Mapped[int] = mapped_column(PK, primary_key=True, autoincrement=True)
    tenant_id: Mapped[Optional[int]] = mapped_column(ForeignKey("erik_tenants.id", ondelete="CASCADE"))
    platform: Mapped[str] = mapped_column(String(16), nullable=False)
    credential_key: Mapped[str] = mapped_column(String(64), nullable=False)
    secret_ref: Mapped[str] = mapped_column(String(255), nullable=False)
    scope: Mapped[Optional[dict]] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(16), default="active", nullable=False)


class LlmConfig(TimestampMixin, Base):
    """Singleton console-managed LLM endpoint configuration (B14 system params)."""

    __tablename__ = "erik_llm_config"

    id: Mapped[int] = mapped_column(PK, primary_key=True, autoincrement=True)
    provider: Mapped[str] = mapped_column(String(32), default="anthropic", nullable=False)
    base_url: Mapped[Optional[str]] = mapped_column(String(255))
    model: Mapped[Optional[str]] = mapped_column(String(128))
    # Secret handling: either an encrypted AES-GCM blob or an env: reference — never plaintext.
    api_key_enc: Mapped[Optional[str]] = mapped_column(Text)
    api_key_ref: Mapped[Optional[str]] = mapped_column(String(255))
    timeout_seconds: Mapped[Optional[float]] = mapped_column(Float)
    max_retries: Mapped[Optional[int]] = mapped_column(Integer)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    updated_by: Mapped[Optional[str]] = mapped_column(String(64))


class PlatformCapability(TimestampMixin, Base):
    __tablename__ = "erik_platform_capability"
    __table_args__ = (UniqueConstraint("platform", "capability", name="uq_platform_capability"),)

    id: Mapped[int] = mapped_column(PK, primary_key=True, autoincrement=True)
    platform: Mapped[str] = mapped_column(String(16), nullable=False)
    capability: Mapped[str] = mapped_column(String(64), nullable=False)
    level: Mapped[str] = mapped_column(String(16), nullable=False)
    detail: Mapped[Optional[dict]] = mapped_column(JSON)
    verified_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    notes: Mapped[Optional[str]] = mapped_column(Text)


class PackInstalledDefinition(TimestampMixin, Base):
    __tablename__ = "erik_pack_installed_definition"
    __table_args__ = (UniqueConstraint("tenant_id", "def_type", "code", name="uq_installed_definition"),)

    id: Mapped[int] = mapped_column(PK, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("erik_tenants.id", ondelete="CASCADE"), nullable=False)
    pack_id: Mapped[str] = mapped_column(String(32), nullable=False)
    pack_version: Mapped[str] = mapped_column(String(20), nullable=False)
    def_type: Mapped[str] = mapped_column(String(20), nullable=False)
    code: Mapped[str] = mapped_column(String(64), nullable=False)
    body_json: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    checksum: Mapped[str] = mapped_column(String(64), nullable=False)


class ConsoleUser(TimestampMixin, Base):
    __tablename__ = "erik_console_user"
    __table_args__ = (
        Index("uq_console_user_tenant_username", text("coalesce(tenant_id, 0)"), "username", unique=True),
    )

    id: Mapped[int] = mapped_column(PK, primary_key=True, autoincrement=True)
    tenant_id: Mapped[Optional[int]] = mapped_column(ForeignKey("erik_tenants.id", ondelete="CASCADE"))
    username: Mapped[str] = mapped_column(String(64), nullable=False)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    role: Mapped[str] = mapped_column(String(20), nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    must_change_password: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    failed_attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    locked_until: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(16), default="active", nullable=False)
    last_login_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    mfa_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    mfa_secret: Mapped[Optional[str]] = mapped_column(String(64))
    mfa_pending_secret: Mapped[Optional[str]] = mapped_column(String(64))
    mfa_last_used_step: Mapped[Optional[int]] = mapped_column(BigInteger().with_variant(Integer, "sqlite"))


class MfaRecoveryCode(Base):
    __tablename__ = "erik_mfa_recovery_code"
    __table_args__ = (
        UniqueConstraint("user_id", "code_hash", name="uq_mfa_recovery_user_code"),
        Index("idx_mfa_recovery_user", "user_id"),
    )

    id: Mapped[int] = mapped_column(PK, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("erik_console_user.id", ondelete="CASCADE"), nullable=False)
    code_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    used_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, server_default=func.now(), nullable=False)


class MfaChallenge(Base):
    __tablename__ = "erik_mfa_challenge"
    __table_args__ = (
        UniqueConstraint("token_hash", name="uq_mfa_challenge_token"),
        Index("idx_mfa_challenge_user", "user_id"),
        Index("idx_mfa_challenge_expires", "expires_at"),
    )

    id: Mapped[int] = mapped_column(PK, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("erik_console_user.id", ondelete="CASCADE"), nullable=False)
    token_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"), nullable=False)
    max_attempts: Mapped[int] = mapped_column(Integer, default=5, server_default=text("5"), nullable=False)
    consumed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    created_ip: Mapped[Optional[str]] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, server_default=func.now(), nullable=False)


class ConsoleSession(Base):
    __tablename__ = "erik_console_session"

    id: Mapped[int] = mapped_column(PK, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("erik_console_user.id", ondelete="CASCADE"), nullable=False, index=True)
    token_hash: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    ip: Mapped[Optional[str]] = mapped_column(String(64))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, server_default=func.now(), nullable=False)


class RuntimeAuditLog(Base):
    """Append-only service-side audit fallback/mirror (B12 lives on platform tables)."""

    __tablename__ = "erik_runtime_audit_log"
    __table_args__ = (
        Index("idx_runtime_audit_obj", "object_type", "object_id"),
        Index("idx_runtime_audit_chain_seq", "chain_seq"),
        Index(
            "uq_runtime_audit_tenant_chain_seq",
            text("coalesce(tenant_id, 0)"), "chain_seq", unique=True,
        ),
    )

    id: Mapped[int] = mapped_column(PK, primary_key=True, autoincrement=True)
    tenant_id: Mapped[Optional[int]] = mapped_column(ForeignKey("erik_tenants.id", ondelete="SET NULL"))
    actor_type: Mapped[str] = mapped_column(String(16), default="human", nullable=False)
    actor_id: Mapped[Optional[str]] = mapped_column(String(128))
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    object_type: Mapped[str] = mapped_column(String(64), nullable=False)
    object_id: Mapped[Optional[str]] = mapped_column(String(128))
    before_json: Mapped[Optional[dict]] = mapped_column(JSON)
    after_json: Mapped[Optional[dict]] = mapped_column(JSON)
    request_id: Mapped[Optional[str]] = mapped_column(String(64))
    pack_id: Mapped[Optional[str]] = mapped_column(String(32))
    pack_version: Mapped[Optional[str]] = mapped_column(String(20))
    result: Mapped[str] = mapped_column(String(16), default="ok", nullable=False)
    reason: Mapped[Optional[str]] = mapped_column(Text)
    prev_hash: Mapped[Optional[str]] = mapped_column(String(64))
    entry_hash: Mapped[Optional[str]] = mapped_column(String(64))
    chain_seq: Mapped[Optional[int]] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, server_default=func.now(), nullable=False)


class SchedulerTask(TimestampMixin, Base):
    __tablename__ = "erik_scheduler_task"
    __table_args__ = (
        UniqueConstraint("dedupe_key", name="uq_scheduler_task_dedupe"),
        Index("idx_scheduler_task_due", "status", "available_at"),
        Index("idx_scheduler_task_tenant_type", "tenant_id", "task_type", "created_at"),
    )

    id: Mapped[int] = mapped_column(PK, primary_key=True, autoincrement=True)
    tenant_id: Mapped[Optional[int]] = mapped_column(ForeignKey("erik_tenants.id", ondelete="SET NULL"))
    task_type: Mapped[str] = mapped_column(String(32), nullable=False)
    dedupe_key: Mapped[str] = mapped_column(String(160), nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="pending", nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    max_attempts: Mapped[int] = mapped_column(Integer, default=3, nullable=False)
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    lock_owner: Mapped[Optional[str]] = mapped_column(String(64))
    lock_expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[Optional[str]] = mapped_column(Text)
    payload_summary: Mapped[Optional[dict]] = mapped_column(JSON)
    alert_flag: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)


class RuntimeFeatureSwitch(TimestampMixin, Base):
    """Persistent runtime overrides for business feature switches (P9-CON-01/02)."""

    __tablename__ = "erik_runtime_feature_switch"
    __table_args__ = (
        UniqueConstraint("feature_key", name="uq_runtime_feature_switch_key"),
    )

    id: Mapped[int] = mapped_column(PK, primary_key=True, autoincrement=True)
    feature_key: Mapped[str] = mapped_column(String(64), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    reason: Mapped[Optional[str]] = mapped_column(Text)
    updated_by: Mapped[Optional[str]] = mapped_column(String(128))
    key = synonym("feature_key")


class BillingPlan(TimestampMixin, Base):
    """SaaS plan catalog with monthly price and per-metric quota limits (P9-BILL-01)."""

    __tablename__ = "erik_billing_plan"
    __table_args__ = (
        UniqueConstraint("code", name="uq_billing_plan_code"),
        Index("idx_billing_plan_status", "status"),
    )

    id: Mapped[int] = mapped_column(PK, primary_key=True, autoincrement=True)
    code: Mapped[str] = mapped_column(String(32), nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    description: Mapped[Optional[str]] = mapped_column(Text)
    monthly_price_usd: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    limits: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    status: Mapped[str] = mapped_column(String(16), default="active", nullable=False)


class TenantSubscription(TimestampMixin, Base):
    """Current billing subscription of one tenant (unique per tenant)."""

    __tablename__ = "erik_tenant_subscription"
    __table_args__ = (
        UniqueConstraint("tenant_id", name="uq_subscription_tenant"),
        Index("idx_subscription_status", "status"),
    )

    id: Mapped[int] = mapped_column(PK, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("erik_tenants.id", ondelete="CASCADE"), nullable=False)
    plan_code: Mapped[str] = mapped_column(ForeignKey("erik_billing_plan.code"), nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="trial", nullable=False)
    period_start: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    period_end: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    quota_overrides: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    created_by: Mapped[Optional[str]] = mapped_column(String(128))
    updated_by: Mapped[Optional[str]] = mapped_column(String(128))


class UsageEvent(Base):
    """Append-only, idempotent tenant usage metering event."""

    __tablename__ = "erik_usage_event"
    __table_args__ = (
        UniqueConstraint("tenant_id", "idempotency_key", name="uq_usage_event_idempotency"),
        Index("idx_usage_event_tenant_month", "tenant_id", "period_month", "metric"),
        Index("idx_usage_event_occurred", "occurred_at"),
    )

    id: Mapped[int] = mapped_column(PK, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("erik_tenants.id", ondelete="CASCADE"), nullable=False)
    metric: Mapped[str] = mapped_column(String(32), nullable=False)
    quantity: Mapped[int] = mapped_column(BigInteger, nullable=False)
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(160), nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    period_month: Mapped[str] = mapped_column(String(7), nullable=False)
    event_metadata: Mapped[Optional[dict]] = mapped_column("metadata", JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, server_default=func.now(), nullable=False)


class PackArchive(TimestampMixin, Base):
    __tablename__ = "erik_pack_archive"
    __table_args__ = (Index("idx_archive_tenant_status", "tenant_id", "status"),)

    id: Mapped[int] = mapped_column(PK, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("erik_tenants.id", ondelete="CASCADE"), nullable=False)
    binding_id: Mapped[Optional[int]] = mapped_column(ForeignKey("erik_tenant_pack_binding.id", ondelete="SET NULL"))
    operation_id: Mapped[Optional[int]] = mapped_column(ForeignKey("erik_pack_operation_record.id", ondelete="SET NULL"))
    pack_id: Mapped[str] = mapped_column(String(32), nullable=False)
    pack_version: Mapped[str] = mapped_column(String(20), nullable=False)
    archive_namespace: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(24), default="archived", nullable=False)
    snapshot_id: Mapped[Optional[int]] = mapped_column(ForeignKey("erik_pack_snapshot.id", ondelete="SET NULL"))
    retention_until: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    requested_by: Mapped[Optional[str]] = mapped_column(String(128))
    first_approver: Mapped[Optional[str]] = mapped_column(String(128))
    second_approver: Mapped[Optional[str]] = mapped_column(String(128))
    cleaned_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    proof_json: Mapped[Optional[dict]] = mapped_column(JSON)
class ImpersonationGrant(TimestampMixin, Base):
    """Time-limited diagnostic impersonation grant; opaque token stored hashed only."""

    __tablename__ = "erik_impersonation_grant"
    __table_args__ = (
        UniqueConstraint("grant_id", name="uq_impersonation_grant_id"),
        UniqueConstraint("token_hash", name="uq_impersonation_grant_token"),
        Index("idx_impersonation_operator", "operator_id", "status"),
        Index("idx_impersonation_target", "target_user_id"),
    )

    id: Mapped[int] = mapped_column(PK, primary_key=True, autoincrement=True)
    grant_id: Mapped[str] = mapped_column(String(64), nullable=False)
    token_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    operator_id: Mapped[int] = mapped_column(ForeignKey("erik_console_user.id", ondelete="CASCADE"), nullable=False)
    operator_username: Mapped[str] = mapped_column(String(64), nullable=False)
    target_user_id: Mapped[int] = mapped_column(ForeignKey("erik_console_user.id", ondelete="CASCADE"), nullable=False)
    target_username: Mapped[str] = mapped_column(String(64), nullable=False)
    tenant_id: Mapped[Optional[int]] = mapped_column(ForeignKey("erik_tenants.id", ondelete="SET NULL"))
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="active", nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    stopped_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))


class HostedTokenRevocation(TimestampMixin, Base):
    """Revoked hosted form token jti/token-hash plus original expiry for cleanup."""

    __tablename__ = "erik_hosted_token_revocation"
    __table_args__ = (
        UniqueConstraint("jti", name="uq_hosted_token_revocation_jti"),
        UniqueConstraint("token_hash", name="uq_hosted_token_revocation_hash"),
        Index("idx_hosted_token_revocation_tenant", "tenant_id"),
        Index("idx_hosted_token_revocation_expires", "expires_at"),
    )

    id: Mapped[int] = mapped_column(PK, primary_key=True, autoincrement=True)
    jti: Mapped[Optional[str]] = mapped_column(String(64))
    token_hash: Mapped[Optional[str]] = mapped_column(String(64))
    tenant_id: Mapped[Optional[int]] = mapped_column(ForeignKey("erik_tenants.id", ondelete="SET NULL"))
    tenant_code: Mapped[Optional[str]] = mapped_column(String(64))
    user_id: Mapped[Optional[str]] = mapped_column(String(128))
    reason: Mapped[Optional[str]] = mapped_column(Text)
    revoked_by: Mapped[Optional[str]] = mapped_column(String(128))
    revoked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, server_default=func.now(), nullable=False)
    expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))


class HostedFormNonce(TimestampMixin, Base):
    """One-time submission nonce (optional replay guard) scoped to tenant+user."""

    __tablename__ = "erik_hosted_form_nonce"
    __table_args__ = (
        UniqueConstraint("tenant_id", "user_id", "nonce", name="uq_hosted_form_nonce_scope"),
        Index("idx_hosted_form_nonce_expires", "expires_at"),
    )

    id: Mapped[int] = mapped_column(PK, primary_key=True, autoincrement=True)
    tenant_id: Mapped[Optional[int]] = mapped_column(ForeignKey("erik_tenants.id", ondelete="SET NULL"))
    tenant_code: Mapped[Optional[str]] = mapped_column(String(64))
    user_id: Mapped[str] = mapped_column(String(128), nullable=False)
    nonce: Mapped[str] = mapped_column(String(128), nullable=False)
    jti: Mapped[Optional[str]] = mapped_column(String(64))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class TenantRetentionPolicy(TimestampMixin, Base):
    """Per-tenant retention overrides and legal hold (P9-SEC-04)."""

    __tablename__ = "erik_tenant_retention_policy"
    __table_args__ = (UniqueConstraint("tenant_id", name="uq_tenant_retention_policy_tenant"),)

    id: Mapped[int] = mapped_column(PK, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("erik_tenants.id", ondelete="CASCADE"), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    dry_run: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    audit_log_retention_days: Mapped[Optional[int]] = mapped_column(Integer)
    job_run_retention_days: Mapped[Optional[int]] = mapped_column(Integer)
    session_retention_days: Mapped[Optional[int]] = mapped_column(Integer)
    snapshot_retention_days: Mapped[Optional[int]] = mapped_column(Integer)
    legal_hold: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    legal_hold_reason: Mapped[Optional[str]] = mapped_column(Text)
    legal_hold_by: Mapped[Optional[str]] = mapped_column(String(128))
    legal_hold_approval_ref: Mapped[Optional[str]] = mapped_column(String(128))
    legal_hold_until: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    legal_hold_set_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    updated_by: Mapped[Optional[str]] = mapped_column(String(128))


class RetentionRun(Base):
    """Persisted retention cleanup stats for management API and compliance report."""

    __tablename__ = "erik_retention_run"
    __table_args__ = (Index("idx_retention_run_created", "created_at"),)

    id: Mapped[int] = mapped_column(PK, primary_key=True, autoincrement=True)
    actor: Mapped[Optional[str]] = mapped_column(String(128))
    trigger_source: Mapped[str] = mapped_column(String(32), default="system", nullable=False)
    dry_run: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    stats: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, server_default=func.now(), nullable=False)


class AuditArchive(Base):
    """Immutable external audit archive record (file + manifest checksums)."""

    __tablename__ = "erik_audit_archive"
    __table_args__ = (
        UniqueConstraint("archive_id", name="uq_audit_archive_id"),
        Index("idx_audit_archive_tenant", "tenant_id"),
        Index("idx_audit_archive_created", "created_at"),
    )

    id: Mapped[int] = mapped_column(PK, primary_key=True, autoincrement=True)
    archive_id: Mapped[str] = mapped_column(String(64), nullable=False)
    archive_type: Mapped[str] = mapped_column(String(32), nullable=False)
    tenant_id: Mapped[Optional[int]] = mapped_column(ForeignKey("erik_tenants.id", ondelete="SET NULL"))
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    file_path: Mapped[str] = mapped_column(String(512), nullable=False)
    manifest_path: Mapped[Optional[str]] = mapped_column(String(512))
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    size_bytes: Mapped[Optional[int]] = mapped_column(BigInteger)
    record_count: Mapped[Optional[int]] = mapped_column(Integer)
    filters: Mapped[Optional[dict]] = mapped_column(JSON)
    created_by: Mapped[Optional[str]] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, server_default=func.now(), nullable=False)


@event.listens_for(Session, "before_flush")
def _stamp_runtime_audit_chain(session, flush_context, instances) -> None:
    """Chain every new audit row per tenant chain (write_runtime_audit and direct inserts)."""
    rows = [obj for obj in session.new if isinstance(obj, RuntimeAuditLog) and not obj.entry_hash]
    if not rows:
        return
    state: dict[int | None, tuple[int, str]] = {}
    with session.no_autoflush:
        bind = session.get_bind()
        dialect_name = getattr(getattr(bind, "dialect", None), "name", "")
        tenant_ids = sorted({row.tenant_id for row in rows},
                            key=lambda value: -1 if value is None else int(value))
        if dialect_name == "postgresql":
            for tenant_id in tenant_ids:
                lock_key = 0x41495300 + (int(tenant_id) if tenant_id is not None else 0)
                session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": lock_key})
        elif dialect_name == "sqlite":
            # SQLite has no row locks: take the write lock before reading the chain
            # tail so concurrent writers (web + scheduler/CLI) cannot fork the chain.
            try:
                session.execute(text("BEGIN IMMEDIATE"))
            except Exception:  # noqa: BLE001 - already inside a transaction
                pass
        for tenant_id in tenant_ids:
            query = session.query(RuntimeAuditLog).filter(RuntimeAuditLog.entry_hash.isnot(None))
            if tenant_id is None:
                query = query.filter(RuntimeAuditLog.tenant_id.is_(None))
            else:
                query = query.filter(RuntimeAuditLog.tenant_id == tenant_id)
            last = query.order_by(
                RuntimeAuditLog.chain_seq.desc(), RuntimeAuditLog.id.desc(),
            ).first()
            state[tenant_id] = (
                int(last.chain_seq or 0), last.entry_hash,
            ) if last is not None else (0, "")
    for row in rows:
        # Column defaults apply after before_flush; materialize them so hash matches stored row.
        if row.actor_type is None:
            row.actor_type = "human"
        if row.result is None:
            row.result = "ok"
        if row.created_at is None:
            row.created_at = utcnow()
        seq, prev = state[row.tenant_id]
        seq += 1
        prev = stamp_audit_row(row, prev_hash=prev, chain_seq=seq)
        state[row.tenant_id] = (seq, prev)
class PromptTemplate(TimestampMixin, Base):
    """Versioned platform prompt template; one published version per agent."""

    __tablename__ = "erik_prompt_template"
    __table_args__ = (
        UniqueConstraint("agent_code", "version_no", name="uq_prompt_template_version"),
        Index("idx_prompt_template_agent_status", "agent_code", "status"),
    )

    id: Mapped[int] = mapped_column(PK, primary_key=True, autoincrement=True)
    agent_code: Mapped[str] = mapped_column(String(64), nullable=False)
    version_no: Mapped[int] = mapped_column(Integer, nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    checksum: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="draft", nullable=False)
    change_note: Mapped[Optional[str]] = mapped_column(String(255))
    created_by: Mapped[Optional[str]] = mapped_column(String(128))
    published_by: Mapped[Optional[str]] = mapped_column(String(128))
    published_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))


class AiEvalCase(TimestampMixin, Base):
    """Manual eval case with input context and deterministic expectation rules."""

    __tablename__ = "erik_ai_eval_case"
    __table_args__ = (
        UniqueConstraint("agent_code", "name", name="uq_ai_eval_case_name"),
        Index("idx_ai_eval_case_agent", "agent_code"),
    )

    id: Mapped[int] = mapped_column(PK, primary_key=True, autoincrement=True)
    agent_code: Mapped[str] = mapped_column(String(64), nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    input_json: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    expected_json: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_by: Mapped[Optional[str]] = mapped_column(String(128))


class AiEvalRun(TimestampMixin, Base):
    """Recorded eval run summary and per-case outcomes."""

    __tablename__ = "erik_ai_eval_run"
    __table_args__ = (
        Index("idx_ai_eval_run_agent_created", "agent_code", "created_at"),
    )

    id: Mapped[int] = mapped_column(PK, primary_key=True, autoincrement=True)
    agent_code: Mapped[str] = mapped_column(String(64), nullable=False)
    prompt_version_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("erik_prompt_template.id", ondelete="SET NULL")
    )
    prompt_version: Mapped[Optional[str]] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(16), default="completed", nullable=False)
    total: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    passed: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    failed: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    case_results: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    created_by: Mapped[Optional[str]] = mapped_column(String(128))


class AiFeedback(TimestampMixin, Base):
    """Persisted agent run feedback for aggregation."""

    __tablename__ = "erik_ai_feedback"
    __table_args__ = (
        UniqueConstraint("tenant_id", "run_id", name="uq_ai_feedback_run"),
        Index("idx_ai_feedback_agent_type", "agent_code", "feedback_type"),
    )

    id: Mapped[int] = mapped_column(PK, primary_key=True, autoincrement=True)
    tenant_id: Mapped[Optional[int]] = mapped_column(ForeignKey("erik_tenants.id", ondelete="SET NULL"))
    run_id: Mapped[str] = mapped_column(String(128), nullable=False)
    agent_code: Mapped[Optional[str]] = mapped_column(String(64))
    prompt_version: Mapped[Optional[str]] = mapped_column(String(64))
    model: Mapped[Optional[str]] = mapped_column(String(128))
    feedback_type: Mapped[str] = mapped_column(String(16), nullable=False)
    note: Mapped[Optional[str]] = mapped_column(Text)
    actor_id: Mapped[Optional[str]] = mapped_column(String(128))


class RecordLock(Base):
    """Business-record lock held while e.g. an approval is pending (prevents edits/deletes)."""

    __tablename__ = "erik_record_lock"
    __table_args__ = (
        UniqueConstraint("tenant_id", "entity_key", "record_id", name="uq_record_lock_target"),
        Index("idx_record_lock_ref", "lock_type", "lock_ref"),
    )

    id: Mapped[int] = mapped_column(PK, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("erik_tenants.id", ondelete="CASCADE"), nullable=False,
    )
    entity_key: Mapped[str] = mapped_column(String(128), nullable=False)
    record_id: Mapped[str] = mapped_column(String(255), nullable=False)
    lock_type: Mapped[str] = mapped_column(String(32), default="manual", nullable=False)
    lock_ref: Mapped[Optional[str]] = mapped_column(String(255))
    locked_by: Mapped[Optional[str]] = mapped_column(String(128))
    reason: Mapped[Optional[str]] = mapped_column(String(500))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, server_default=func.now(), nullable=False,
    )
    expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))





class IdempotencyRecord(TimestampMixin, Base):
    """Persistent hosted-form / approval idempotency claim and cached result."""

    __tablename__ = "erik_idempotency_record"
    __table_args__ = (
        UniqueConstraint("key", name="uq_idempotency_record_key"),
        Index("idx_idempotency_record_updated", "updated_at"),
    )

    id: Mapped[int] = mapped_column(PK, primary_key=True, autoincrement=True)
    key: Mapped[str] = mapped_column(String(512), nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="in_flight", nullable=False)
    result_json: Mapped[Optional[dict]] = mapped_column(JSON)

_erik_seal = "IQ0SGxALBQoWQkoBS0JQUlBUQgcQCwlCT0IKFhYSEVhNTQcQCwlMGhsY"
