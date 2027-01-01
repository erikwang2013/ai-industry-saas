# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Application configuration (environment-driven)."""
from __future__ import annotations

from functools import lru_cache

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.client_urls import normalize_base_url, parse_cors_origins


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_name: str = "ai-industry-saas"
    app_env: str = "development"
    core_version: str = "1.0.0"

    database_url: str = "sqlite:///./data/runtime.db"
    # Explicit schema bootstrap switch. None = auto-create in dev/test, never in production.
    db_auto_init: bool | None = None
    # PostgreSQL connection pool (ignored for SQLite URLs).
    db_pool_size: int = 5
    db_max_overflow: int = 10
    db_pool_timeout: int = 30
    db_pool_recycle: int = 1800
    db_pool_pre_ping: bool = True
    secret_key: str = "dev-change-me-in-production"
    session_cookie_name: str = "aiis_session"
    session_ttl_seconds: int = 12 * 3600
    confirm_token_ttl_seconds: int = 30 * 60
    lock_timeout_seconds: int = 30
    # TOTP MFA login challenge policy (short-lived, single-use).
    mfa_challenge_ttl_seconds: int = 300
    mfa_challenge_max_attempts: int = 5
    mfa_issuer: str = ""

    platform_callback_base: str = "https://localhost"
    # Client-facing interface domain (hosted H5/Web pages, generated links, OpenAPI servers).
    # Empty = call APIs relative to the current origin.
    client_api_base_url: str = ""
    # Comma-separated origins allowed to call the API cross-origin (e.g. https://app.example.com).
    client_cors_origins: str = ""
    # Outbound platform API domains (can point to sandbox/proxy/custom endpoints).
    dingtalk_api_base_url: str = "https://api.dingtalk.com"
    feishu_api_base_url: str = "https://open.feishu.cn"
    wecom_api_base_url: str = "https://qyapi.weixin.qq.com"
    request_timeout_seconds: int = 10
    scheduler_mode: str = "apscheduler"
    scheduler_scan_interval_minutes: int = 10
    scheduler_enabled: bool = True
    # Explicit loop interval in seconds; <= 0 derives from scheduler_scan_interval_minutes.
    scheduler_interval_seconds: float = 0.0
    scheduler_lock_ttl_seconds: int = 1800
    # Persistent scheduler task queue: tenant concurrency, retry/backoff, timeout and leases.
    scheduler_tenant_concurrency: int = 1
    scheduler_max_attempts: int = 3
    scheduler_retry_base_seconds: float = 30.0
    scheduler_task_timeout_seconds: float = 60.0
    scheduler_task_lease_ttl_seconds: float = 300.0
    scheduler_dedupe_bucket_seconds: int = 60
    llm_provider: str = "anthropic"
    llm_base_url: str = ""
    llm_api_key: str = ""
    llm_model: str = ""
    llm_timeout_seconds: float = 30.0
    llm_max_retries: int = 2
    llm_retry_base_delay: float = 0.2
    llm_api_version: str = "2024-10-21"
    llm_config_key: str = ""
    llm_price_input_per_mtok: float | None = None
    llm_price_output_per_mtok: float | None = None
    # Monthly LLM budget protection (process-local counters; 0 disables).
    llm_monthly_token_budget: int = 0
    llm_monthly_cost_budget_usd: float = 0.0
    # AI content safety / prompt-injection protection.
    ai_safety_enabled: bool = True
    ai_safety_strictness: str = "standard"
    ai_safety_max_input_chars: int = 16000
    ai_safety_max_output_chars: int = 8000

    # Platform app credentials are stored as secret references, never plaintext in logs.
    dingtalk_app_key_ref: str = "env:DINGTALK_APP_KEY"
    dingtalk_app_secret_ref: str = "env:DINGTALK_APP_SECRET"
    feishu_app_id_ref: str = "env:FEISHU_APP_ID"
    feishu_app_secret_ref: str = "env:FEISHU_APP_SECRET"
    wecom_corp_id_ref: str = "env:WECOM_CORP_ID"
    wecom_secret_ref: str = "env:WECOM_SECRET"

    # Notification channels (empty = simulated adapter path; secrets are env refs).
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_username: str = ""
    smtp_password_ref: str = ""
    smtp_from: str = ""
    smtp_starttls: bool = True
    smtp_use_ssl: bool = False
    smtp_timeout_seconds: float = 10.0
    sms_api_url: str = ""
    sms_api_key_ref: str = ""
    sms_sender: str = ""

    # "memory" keeps the service runnable without platform accounts (tests/dev/demo).
    adapter_mode: str = "memory"
    allow_memory_adapter_in_production: bool = False

    # Bootstrap admin for first local run (change on first login).
    bootstrap_admin_username: str = "admin"
    bootstrap_admin_password: str = "admin123456"

    pack_signature_required: bool = False
    pack_signature_key: str = ""

    # Inbound API rate limiting (per client IP, fixed window; SEC2).
    rate_limit_enabled: bool = True
    rate_limit_requests: int = 600
    rate_limit_window_seconds: int = 60
    rate_limit_auth_requests: int = 60
    rate_limit_auth_window_seconds: int = 60
    rate_limit_trust_forwarded_for: bool = False
    # Number of trusted proxies that append to X-Forwarded-For (1 = ingress-nginx).
    rate_limit_trusted_proxy_hops: int = 1

    # Shared cache / rate-limit backend. Empty = in-process memory backend.
    redis_url: str = ""
    cache_ttl_jitter: float = 0.2

    # Callback replay protection window (SEC2).
    callback_max_skew_seconds: int = 300
    dingtalk_callback_secret_ref: str = "env:DINGTALK_CALLBACK_SECRET"
    feishu_callback_secret_ref: str = "env:FEISHU_CALLBACK_SECRET"
    wecom_callback_secret_ref: str = ""
    wecom_callback_token_ref: str = "env:WECOM_CALLBACK_TOKEN"
    wecom_encoding_aes_key_ref: str = "env:WECOM_ENCODING_AES_KEY"

    # API payload envelope encryption (AES-256-GCM). Opt-in via
    # X-Payload-Encryption: aes-256-gcm; require it on protected API routes
    # when api_encryption_enabled is true.
    api_encryption_enabled: bool = False
    api_encryption_key: str = ""

    # Snapshot JSON encryption at rest (SEC13). Empty = plaintext JSON.
    snapshot_encryption_key: str = ""

    # Outbound platform API token bucket and circuit breaker (per gateway instance).
    platform_rate_limit_rps: float = 0.0
    platform_rate_limit_burst: int = 10
    platform_circuit_breaker_threshold: int = 5
    platform_circuit_breaker_recovery_seconds: float = 30.0

    # Per-tenant/platform API quotas (0 disables). With REDIS_URL set, tenant
    # token buckets and the global window quota are shared through Redis
    # (in-process fallback on outage).
    platform_tenant_rate_limit_rps: float = 0.0
    platform_tenant_rate_limit_burst: int = 10
    platform_global_quota_per_minute: int = 0
    platform_quota_window_seconds: int = 60
    # Optional JSON override map: {"dingtalk": {...}, "dingtalk:12": {...}, "*": {...}}
    platform_quota_overrides: str = ""

    # Bounded platform inspection pagination / records fetching caps.
    platform_max_page_size: int = 100
    platform_max_inspect_pages: int = 20

    # Automatic tenant backups (background loop; interval <= 0 disables).
    backup_enabled: bool = True
    backup_interval_seconds: float = 86400.0
    backup_retention_days: int = 30
    snapshot_dir: str = ""

    # Automatic control-plane DB backups, executed inside the maintenance lock.
    control_plane_backup_enabled: bool = False
    control_plane_backup_dir: str = ""
    control_plane_backup_retention_days: int = 30
    # Optional shell command run after each successful control-plane backup (offsite copy).
    # Env: AIIS_BACKUP_FILE, AIIS_BACKUP_BACKEND. Non-zero exit is reported as offsite failure.
    control_plane_backup_offsite_cmd: str = ""

    # Structured logging / request telemetry.
    log_level: str = "INFO"
    log_format: str = "text"
    log_requests: bool = True

    # SLO targets / error budget evaluation (process-local + runtime DB approximations).
    slo_error_budget_enabled: bool = True
    slo_window_seconds: int = 30 * 86400
    slo_http_availability_target: float = 0.99
    slo_latency_target_ms: float = 1000.0
    slo_latency_ratio_target: float = 0.95
    slo_scheduler_success_target: float = 0.99
    slo_scheduler_dead_letter_target: float = 0.01
    slo_notification_delivery_target: float = 0.95
    slo_backup_success_target: float = 0.99
    # Alert grouping/silence dedupe window used by `slo report` and alert tooling.
    alert_dedupe_window_seconds: int = 300

    # Business feature shutdown switches (false returns 503 FEATURE_DISABLED).
    feature_forms_enabled: bool = True
    feature_dashboards_enabled: bool = True
    feature_ai_enabled: bool = True
    feature_callbacks_enabled: bool = True
    feature_imports_enabled: bool = True
    feature_compliance_enabled: bool = True
    feature_pack_lifecycle_enabled: bool = True
    feature_wecom_template_enabled: bool = True
    feature_notifications_enabled: bool = True

    # Control-plane runtime retention cleanup (audit/job/session tables).
    retention_enabled: bool = True
    audit_log_retention_days: int = 180
    job_run_retention_days: int = 90
    session_retention_days: int = 0
    snapshot_retention_days: int = 0
    retention_batch_size: int = 5000

    # External audit archive directory and rotation (P9-SEC-04).
    audit_archive_dir: str = ""
    audit_archive_retention_days: int = 0

    @field_validator(
        "client_api_base_url", "dingtalk_api_base_url",
        "feishu_api_base_url", "wecom_api_base_url", mode="before",
    )
    @classmethod
    def _normalize_api_base_urls(cls, value):
        return normalize_base_url(value)

    @field_validator("client_cors_origins", mode="before")
    @classmethod
    def _normalize_cors_origins(cls, value):
        return ",".join(parse_cors_origins(value))

    @staticmethod
    def _is_placeholder(value: str) -> bool:
        upper = str(value or "").upper()
        return any(marker in upper for marker in ("REPLACE_ME", "CHANGE_ME", "CHANGEME"))

    def validate_production(self) -> None:
        """Fail fast when production starts with dev defaults, placeholders or unsafe modes."""
        if str(self.app_env or "").lower() != "production":
            return
        secret = str(self.secret_key or "")
        if (
            secret in {"", "dev-change-me-in-production", "change-me-in-production", "changeme"}
            or len(secret) < 16 or self._is_placeholder(secret)
        ):
            raise RuntimeError("production requires a strong non-placeholder SECRET_KEY (>=16 chars)")
        password = str(self.bootstrap_admin_password or "")
        if (
            password == "admin123456" or len(password) < 8 or not password.strip()
            or password.isdigit() or self._is_placeholder(password)
        ):
            raise RuntimeError("production requires a non-default, non-placeholder BOOTSTRAP_ADMIN_PASSWORD")
        if self.backup_enabled and float(self.backup_interval_seconds or 0) > 0:
            if not self.snapshot_encryption_key or self._is_placeholder(self.snapshot_encryption_key):
                raise RuntimeError("production with automatic backups requires a real SNAPSHOT_ENCRYPTION_KEY")
        if self.api_encryption_enabled and (
            not self.api_encryption_key or self._is_placeholder(self.api_encryption_key)
        ):
            raise RuntimeError("production with API_ENCRYPTION_ENABLED requires a real API_ENCRYPTION_KEY")
        if str(self.adapter_mode or "").lower() == "memory" and not self.allow_memory_adapter_in_production:
            raise RuntimeError(
                "production requires a real ADAPTER_MODE (dingtalk/feishu/wecom); "
                "set ALLOW_MEMORY_ADAPTER_IN_PRODUCTION=true only for controlled demos"
            )
        if self._is_placeholder(self.database_url):
            raise RuntimeError("production requires a real DATABASE_URL (placeholder detected)")
        if self._is_placeholder(self.redis_url):
            raise RuntimeError(
                "production requires a real REDIS_URL or leave it empty (placeholder detected)"
            )


@lru_cache
def get_settings() -> Settings:
    return Settings()
_erik_seal = "a0dYUVpBT0BcCABLAQgaGBoeCE1aQUMIBQhAXFxYWxIHB01aQUMGUFFS"
