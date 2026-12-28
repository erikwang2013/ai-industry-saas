"""Runtime resolution of Console-managed platform credentials.

Console stores platform credentials as secret references in ``erik_platform_credential``.
This module resolves active tenant-specific credentials (falling back to global rows)
and builds the matching HTTP adapter/gateway for a tenant. Secret references fail
closed via :func:`app.secrets.resolve_secret_ref`.
"""
from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import PlatformCredential, Tenant
from app.secrets import resolve_secret_ref

logger = logging.getLogger("ai-industry-saas")

_KEY_ALIASES: dict[str, dict[str, str]] = {
    "dingtalk": {
        "app_key": "app_key", "appkey": "app_key",
        "app_secret": "app_secret", "appsecret": "app_secret", "secret": "app_secret",
        "callback_secret": "callback_secret", "callbacksecret": "callback_secret",
    },
    "feishu": {
        "app_id": "app_id", "appid": "app_id",
        "app_secret": "app_secret", "appsecret": "app_secret", "secret": "app_secret",
        "app_token": "app_token", "apptoken": "app_token",
        "callback_secret": "callback_secret", "callbacksecret": "callback_secret",
        "encrypt_key": "callback_secret",
    },
    "wecom": {
        "corp_id": "corp_id", "corpid": "corp_id",
        "secret": "secret", "corp_secret": "secret", "corpsecret": "secret",
        "callback_secret": "callback_secret", "callback_token": "callback_token",
        "encoding_aes_key": "encoding_aes_key",
    },
}


def _canonical_key(platform: str, credential_key: Any) -> str:
    raw = str(credential_key or "").strip().lower().replace("-", "_").replace(".", "_")
    return _KEY_ALIASES.get(platform, {}).get(raw, raw)


def resolve_platform_credentials(db: Session, tenant_id: int, platform: str) -> dict[str, str]:
    """Return resolved active credentials for a tenant/platform (tenant overrides global)."""
    rows = (
        db.query(PlatformCredential)
        .filter(
            PlatformCredential.platform == platform,
            PlatformCredential.status == "active",
            or_(
                PlatformCredential.tenant_id == tenant_id,
                PlatformCredential.tenant_id.is_(None),
            ),
        )
        .order_by(PlatformCredential.id.asc())
        .all()
    )
    # Apply global rows first, then tenant-specific rows so tenant values override.
    rows.sort(key=lambda row: (row.tenant_id is not None, row.id))
    resolved: dict[str, str] = {}
    for row in rows:
        key = _canonical_key(platform, row.credential_key)
        if not key:
            continue
        value = resolve_secret_ref(row.secret_ref)
        if value:
            resolved[key] = value
        else:
            logger.warning(
                "platform credential %s/%s reference could not be resolved; skipping",
                platform, row.credential_key,
            )
    return resolved


def build_adapter_from_credentials(db: Session, tenant: Tenant, settings: Any = None):
    """Build an HTTP platform adapter from active DB credentials, or None when unavailable."""
    credentials = resolve_platform_credentials(db, tenant.id, tenant.platform)
    if not credentials:
        return None
    settings = settings or get_settings()
    platform = tenant.platform
    if platform == "dingtalk":
        from app.adapters.dingtalk import DingTalkAdapter, HttpDingTalkGateway

        gateway = HttpDingTalkGateway(
            app_key=credentials.get("app_key"), app_secret=credentials.get("app_secret"),
            settings=settings,
        )
        return DingTalkAdapter(
            gateway, callback_secret=credentials.get("callback_secret"),
        )
    if platform == "feishu":
        from app.adapters.feishu import FeishuAdapter
        from app.adapters.feishu_gateway import HttpFeishuGateway

        gateway = HttpFeishuGateway(
            app_id=credentials.get("app_id"), app_secret=credentials.get("app_secret"),
            app_token=credentials.get("app_token") or None,
            settings=settings,
        ) if credentials.get("app_token") else HttpFeishuGateway(
            app_id=credentials.get("app_id"), app_secret=credentials.get("app_secret"),
            settings=settings,
        )
        return FeishuAdapter(
            gateway, callback_secret=credentials.get("callback_secret"),
            app_token=credentials.get("app_token"),
        )
    if platform == "wecom":
        from app.adapters.wecom import WeComAdapter
        from app.adapters.wecom_gateway import HttpWeComGateway

        gateway = HttpWeComGateway(
            corp_id=credentials.get("corp_id"), secret=credentials.get("secret"),
            settings=settings,
        )
        return WeComAdapter(
            gateway,
            callback_secret=credentials.get("callback_secret"),
            callback_token=credentials.get("callback_token"),
            encoding_aes_key=credentials.get("encoding_aes_key"),
        )
    return None


def resolve_adapter(db: Session, tenant: Tenant, adapter_factory=None, settings: Any = None):
    """Resolve a tenant adapter: explicit factory > DB credentials (non-memory) > registry."""
    if adapter_factory is not None:
        factory = adapter_factory
        if not callable(factory):
            return factory
        try:
            adapter = factory(tenant.platform)
        except TypeError:
            adapter = factory()
        if isinstance(adapter, type):
            adapter = adapter(platform=tenant.platform)
        return adapter
    settings = settings or get_settings()
    if str(getattr(settings, "adapter_mode", "memory") or "memory").lower() != "memory":
        adapter = build_adapter_from_credentials(db, tenant, settings)
        if adapter is not None:
            return adapter
    from app.adapters.registry import get_adapter

    return get_adapter(tenant.platform)
_erik_seal = "KAQbEhkCDAMfS0MIQktZW1ldSw4ZAgBLRksDHx8bGFFERA4ZAgBFExIR"
