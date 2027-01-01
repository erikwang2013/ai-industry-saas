# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Console-managed LLM endpoint configuration and runtime provider resolution.

Priority: console config (DB ``llm_config`` row, enabled) > environment /
settings (``LLM_PROVIDER`` / ``LLM_BASE_URL`` / ``LLM_API_KEY`` / ``LLM_MODEL``
or provider-specific env vars) > built-in preset defaults.

API keys are never stored in plaintext: ``env:NAME`` is stored as a reference;
plaintext input is encrypted with AES-256-GCM (key derived from
``llm_config_key`` / ``api_encryption_key`` / ``secret_key``). Responses and
audit logs only expose masked/configured flags.
"""
from __future__ import annotations

import ipaddress
import logging
import os
import re
import socket
from types import SimpleNamespace
from typing import Any
from urllib.parse import quote, urlparse

from fastapi import Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.audit import audit_action
from app.config import Settings, get_settings
from app.crypto import decrypt_b64, encrypt_b64
from app.errors import AppError, ErrorCode
from app.models import LlmConfig
from app.v1.agents.provider_catalog import (
    CATEGORY_LABELS, PROVIDER_PRESETS, canonical_provider_name,
    get_provider_preset, list_provider_presets, serialize_preset,
)
from app.v1.agents.providers import LLMProvider, get_llm_provider, resolve_secret_ref
from app.v1.api.deps import get_db, is_platform_admin
from app.v1.api.utils import get_request_id
from app import i18n as _i18n

logger = logging.getLogger("ai-industry-saas")

LLM_CONFIG_AAD = b"llm-config"
ENV_REF_RE = re.compile(r"^env:[A-Za-z_][A-Za-z0-9_]*$")
MASKED_KEY = "********"
CATEGORY_ORDER = ("international", "domestic", "aggregator", "local", "custom")


def _key_material(settings: Any) -> str:
    for name in ("llm_config_key", "api_encryption_key", "secret_key"):
        value = getattr(settings, name, None)
        if value:
            return str(value)
    return ""


def _env_first(keys: tuple[str, ...] | list[str]) -> str | None:
    for key in keys:
        value = os.environ.get(key)
        if value:
            return value
    return None


def _validate_base_url(value: Any, provider: str | None = None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise AppError(ErrorCode.VALIDATION_ERROR, "base_url 必须是字符串", 422)
    text = value.strip()
    if not text:
        return None
    if len(text) > 255:
        raise AppError(ErrorCode.VALIDATION_ERROR, "base_url 长度不能超过 255", 422)
    parsed = urlparse(text)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise AppError(ErrorCode.VALIDATION_ERROR, "base_url 必须是 http(s) 地址", 422)
    if parsed.username or parsed.password:
        raise AppError(ErrorCode.VALIDATION_ERROR, "base_url 不允许包含凭据", 422)
    hostname = (parsed.hostname or "").strip().lower().rstrip(".")
    allow_local = str(provider or "").lower() in ("ollama", "custom")
    if not hostname:
        raise AppError(ErrorCode.VALIDATION_ERROR, "base_url 缺少主机名", 422)
    if hostname in {"localhost", "localhost.localdomain", "metadata.google.internal"} or \
            hostname.endswith(".localhost") or hostname.endswith(".local"):
        if not allow_local or hostname != "localhost":
            raise AppError(ErrorCode.VALIDATION_ERROR, "base_url 不允许指向本机或元数据地址", 422)
    def _check_ip(addr: ipaddress._BaseAddress) -> None:
        if addr.is_link_local or addr.is_multicast or addr.is_unspecified:
            raise AppError(ErrorCode.VALIDATION_ERROR, "base_url 不允许指向保留/链路本地地址", 422)
        if (addr.is_private or addr.is_loopback) and not (allow_local and addr.is_loopback):
            raise AppError(ErrorCode.VALIDATION_ERROR, "base_url 不允许指向内网地址", 422)

    try:
        addr = ipaddress.ip_address(hostname.strip("[]"))
    except ValueError:
        addr = None
    if addr is not None:
        _check_ip(addr)
    else:
        # Resolve hostnames too: a public-looking name may map to a private address.
        try:
            infos = socket.getaddrinfo(hostname, None)
        except OSError:
            infos = []
        for info in infos:
            raw_ip = str(info[4][0]).split("%", 1)[0]
            try:
                _check_ip(ipaddress.ip_address(raw_ip))
            except ValueError:
                continue
    return text.rstrip("/")


def _validate_model(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise AppError(ErrorCode.VALIDATION_ERROR, "model 必须是字符串", 422)
    text = value.strip()
    if not text:
        return None
    if len(text) > 128:
        raise AppError(ErrorCode.VALIDATION_ERROR, "model 长度不能超过 128", 422)
    return text


def _validate_timeout(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise AppError(ErrorCode.VALIDATION_ERROR, "timeout_seconds 必须是数字", 422) from None
    if not 1.0 <= number <= 120.0:
        raise AppError(ErrorCode.VALIDATION_ERROR, "timeout_seconds 必须在 1..120 之间", 422)
    return number


def _validate_retries(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise AppError(ErrorCode.VALIDATION_ERROR, "max_retries 必须是整数", 422) from None
    if not 0 <= number <= 2:
        raise AppError(ErrorCode.VALIDATION_ERROR, "max_retries 必须在 0..2 之间", 422)
    return number


def _validate_enabled(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off", ""):
        return False
    raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('无效的 enabled 值: {0}', value), 422)


def _configured_fallback_key(settings: Any, canonical: str) -> str:
    raw = getattr(settings, "llm_api_key", "")
    if raw and resolve_secret_ref(raw):
        return "settings"
    preset = get_provider_preset(canonical)
    env_keys = (*(preset.env_keys if preset else ()), "LLM_API_KEY")
    return "env" if _env_first(env_keys) else "none"


def _fallback_base_url(settings: Any, canonical: str) -> str:
    preset = get_provider_preset(canonical)
    settings_value = getattr(settings, "llm_base_url", "") or None
    if settings_value:
        return str(settings_value)
    env_keys = ("LLM_BASE_URL", f"{canonical.upper()}_BASE_URL",
                *(preset.base_url_env if preset else ()))
    env_value = _env_first(env_keys)
    if env_value:
        return env_value
    return preset.default_base_url if preset else ""


def _fallback_model(settings: Any, canonical: str) -> str:
    preset = get_provider_preset(canonical)
    settings_value = getattr(settings, "llm_model", "") or None
    if settings_value:
        return str(settings_value)
    env_keys = ("LLM_MODEL", f"{canonical.upper()}_MODEL",
                *(preset.model_env if preset else ()))
    env_value = _env_first(env_keys)
    if env_value:
        return env_value
    return preset.default_model if preset else ""


class LlmConfigService:
    def __init__(self, db: Session, settings: Any = None):
        self.db = db
        self.settings = settings if settings is not None else get_settings()

    def _require_admin(self, user: Any) -> None:
        if not is_platform_admin(user):
            raise AppError(ErrorCode.FORBIDDEN, "仅平台管理员可配置大模型", 403)

    def get_row(self) -> LlmConfig | None:
        return self.db.query(LlmConfig).order_by(LlmConfig.id.asc()).first()

    # -- secret handling ---------------------------------------------------
    def _encrypt_key(self, plaintext: str) -> str:
        material = _key_material(self.settings)
        if not material:
            raise AppError(ErrorCode.VALIDATION_ERROR, "未配置加密密钥，无法保存 API Key", 422)
        return encrypt_b64(plaintext.encode("utf-8"), material, LLM_CONFIG_AAD)

    def _decrypt_key(self, blob: str) -> str | None:
        try:
            return decrypt_b64(blob, _key_material(self.settings), LLM_CONFIG_AAD).decode("utf-8")
        except Exception:  # noqa: BLE001 - wrong key/corrupted blob must not crash config reads
            logger.warning("failed to decrypt stored LLM api key; re-save the key in Console")
            return None

    def resolve_row_key(self, row: LlmConfig | None) -> tuple[str | None, str]:
        if row is None or not row.enabled:
            return None, "none"
        if row.api_key_ref:
            secret = os.environ.get(row.api_key_ref[4:])
            return (secret, "config_env_ref") if secret else (None, "config_env_ref_missing")
        if row.api_key_enc:
            secret = self._decrypt_key(row.api_key_enc)
            return (secret, "config_encrypted") if secret else (None, "config_decrypt_failed")
        return None, "none"

    # -- serialization -----------------------------------------------------
    def serialize(self, row: LlmConfig | None, *, user: Any = None) -> dict[str, Any]:
        settings = self.settings
        row_enabled = bool(row is not None and row.enabled)
        raw_provider = (row.provider if row_enabled else None) or getattr(
            settings, "llm_provider", "anthropic") or "anthropic"
        canonical = canonical_provider_name(raw_provider) or str(raw_provider)
        preset = get_provider_preset(canonical)
        row_key, row_key_source = self.resolve_row_key(row) if row_enabled else (None, "none")
        has_row_key = bool(row is not None and (row.api_key_ref or row.api_key_enc))
        if row_key is not None:
            key_source = row_key_source
        elif has_row_key and row_enabled:
            key_source = row_key_source  # ref missing / decrypt failed
        elif row_enabled and row is not None and row.base_url:
            key_source = "none"  # never pair an admin-supplied URL with an env key
        else:
            key_source = _configured_fallback_key(settings, canonical)
        key_configured = row_key is not None or (
            not has_row_key and key_source in ("settings", "env")
        )
        effective_base_url = (
            (row.base_url or _fallback_base_url(settings, canonical))
            if row_enabled else _fallback_base_url(settings, canonical)
        )
        effective_model = (
            (row.model or _fallback_model(settings, canonical))
            if row_enabled else _fallback_model(settings, canonical)
        )
        effective_timeout = (
            row.timeout_seconds if row_enabled and row.timeout_seconds is not None
            else getattr(settings, "llm_timeout_seconds", 30.0)
        )
        effective_retries = (
            row.max_retries if row_enabled and row.max_retries is not None
            else getattr(settings, "llm_max_retries", 2)
        )
        return {
            "id": row.id if row is not None else None,
            "configured": row is not None,
            "source": "console" if row_enabled else "env",
            "provider": canonical,
            "provider_label": preset.label if preset else canonical,
            "base_url": row.base_url if row is not None else None,
            "model": row.model if row is not None else None,
            "api_key_ref": row.api_key_ref if row is not None else None,
            "api_key_configured": key_configured,
            "api_key_masked": MASKED_KEY if key_configured else None,
            "api_key_source": key_source,
            "timeout_seconds": row.timeout_seconds if row is not None else None,
            "max_retries": row.max_retries if row is not None else None,
            "enabled": bool(row.enabled) if row is not None else True,
            "updated_by": row.updated_by if row is not None else None,
            "updated_at": row.updated_at.isoformat() if row is not None and row.updated_at else None,
            "effective": {
                "provider": canonical,
                "provider_label": preset.label if preset else canonical,
                "base_url": effective_base_url,
                "model": effective_model,
                "timeout_seconds": effective_timeout,
                "max_retries": effective_retries,
                "api_key_configured": key_configured,
                "api_key_source": key_source,
            },
        }

    def get_config(self, user: Any) -> dict[str, Any]:
        self._require_admin(user)
        return self.serialize(self.get_row(), user=user)

    # -- update ------------------------------------------------------------
    def _audit_view(self, row: LlmConfig) -> dict[str, Any]:
        return {
            "provider": row.provider,
            "base_url": row.base_url,
            "model": row.model,
            "api_key_configured": bool(row.api_key_ref or row.api_key_enc),
            "api_key_ref": row.api_key_ref,
            "timeout_seconds": row.timeout_seconds,
            "max_retries": row.max_retries,
            "enabled": bool(row.enabled),
        }

    def update_config(self, user: Any, payload: dict[str, Any],
                      request_id: str | None = None) -> dict[str, Any]:
        self._require_admin(user)
        allowed = {
            "provider", "base_url", "model", "api_key", "clear_api_key",
            "timeout_seconds", "max_retries", "enabled",
        }
        unknown = set(payload) - allowed
        if unknown:
            raise AppError(ErrorCode.VALIDATION_ERROR,
                           _i18n.L('不支持的字段: {0}', ', '.join(sorted(unknown))), 422)
        row = self.get_row()
        creating = row is None
        if creating:
            default_provider = canonical_provider_name(
                getattr(self.settings, "llm_provider", "anthropic")
            ) or "anthropic"
            row = LlmConfig(provider=default_provider, enabled=True)

        if "provider" in payload and payload["provider"] is not None:
            canonical = canonical_provider_name(payload["provider"])
            if canonical is None:
                raise AppError(ErrorCode.VALIDATION_ERROR,
                               _i18n.L('不支持的大模型供应商: {0}', payload['provider']), 422)
            row.provider = canonical
        preset = get_provider_preset(row.provider)

        if "base_url" in payload:
            row.base_url = _validate_base_url(payload["base_url"], row.provider)
        if "model" in payload:
            row.model = _validate_model(payload["model"])
        if "timeout_seconds" in payload:
            row.timeout_seconds = _validate_timeout(payload["timeout_seconds"])
        if "max_retries" in payload:
            row.max_retries = _validate_retries(payload["max_retries"])
        if "enabled" in payload and payload["enabled"] is not None:
            row.enabled = _validate_enabled(payload["enabled"])

        if payload.get("clear_api_key"):
            row.api_key_enc = None
            row.api_key_ref = None
        elif "api_key" in payload and payload["api_key"] not in (None, ""):
            key_value = payload["api_key"]
            if not isinstance(key_value, str):
                raise AppError(ErrorCode.VALIDATION_ERROR, "api_key 必须是字符串", 422)
            key_value = key_value.strip()
            if len(key_value) > 4096:
                raise AppError(ErrorCode.VALIDATION_ERROR, "api_key 过长", 422)
            if key_value.startswith("env:"):
                if not ENV_REF_RE.fullmatch(key_value):
                    raise AppError(ErrorCode.VALIDATION_ERROR,
                                   "env 引用格式应为 env:[A-Za-z_][A-Za-z0-9_]*", 422)
                row.api_key_ref = key_value
                row.api_key_enc = None
            elif key_value:
                row.api_key_enc = self._encrypt_key(key_value)
                row.api_key_ref = None

        # Providers with no built-in endpoint/deployment must be fully specified.
        if preset is not None and preset.name == "azure_openai":
            if not row.base_url:
                raise AppError(ErrorCode.VALIDATION_ERROR,
                               "Azure OpenAI 需要填写 base_url（资源终结点）", 422)
            if not row.model:
                raise AppError(ErrorCode.VALIDATION_ERROR,
                               "Azure OpenAI 需要填写 model（部署名称 deployment）", 422)

        before = self._audit_view(row) if not creating else None
        row.updated_by = getattr(user, "username", None) or str(user)
        if creating:
            self.db.add(row)
        self.db.commit()
        self.db.refresh(row)
        audit_action(
            self.db, actor=user, action="llm_config.update",
            object_type="llm_config", object_id=str(row.id),
            before=before, after=self._audit_view(row), request_id=request_id,
        )
        self.db.commit()
        return self.serialize(row, user=user)

    # -- runtime resolution -----------------------------------------------
    def effective_settings(self) -> Any:
        row = self.get_row()
        if row is None or not row.enabled:
            return self.settings
        base: dict[str, Any] = {}
        dump = getattr(self.settings, "model_dump", None)
        if callable(dump):
            try:
                base = dict(dump())
            except Exception:  # noqa: BLE001
                base = {}
        if not base:
            base = dict(vars(self.settings)) if hasattr(self.settings, "__dict__") else {}
        row_key, _source = self.resolve_row_key(row)
        has_row_key = bool(row.api_key_ref or row.api_key_enc)
        custom_base = bool(row.base_url)
        if has_row_key:
            effective_key = row_key
        elif custom_base:
            # An admin-supplied endpoint cannot inherit a server-side environment key.
            effective_key = ""
        else:
            effective_key = base.get("llm_api_key")
        base.update({
            "llm_provider": row.provider,
            "llm_base_url": row.base_url or base.get("llm_base_url"),
            "llm_model": row.model or base.get("llm_model"),
            "llm_api_key": effective_key,
            "llm_timeout_seconds": (
                row.timeout_seconds if row.timeout_seconds is not None
                else base.get("llm_timeout_seconds")
            ),
            "llm_max_retries": (
                row.max_retries if row.max_retries is not None
                else base.get("llm_max_retries")
            ),
        })
        return SimpleNamespace(**base)


def build_llm_provider(db: Any, settings: Any = None, **kwargs: Any) -> LLMProvider:
    """Build the effective provider, preferring Console config over env/settings."""
    effective = settings
    if db is not None:
        try:
            effective = LlmConfigService(db, settings).effective_settings()
        except Exception:  # noqa: BLE001 - missing table/DB issue falls back to settings
            logger.warning("failed to load console LLM config; using settings", exc_info=True)
            effective = settings
    return get_llm_provider(effective, **kwargs)


def grouped_presets() -> list[dict[str, Any]]:
    presets = list_provider_presets()
    return [
        {
            "category": category,
            "label": CATEGORY_LABELS.get(category, category),
            "items": [p for p in presets if p["category"] == category],
        }
        for category in CATEGORY_ORDER
        if any(p["category"] == category for p in presets)
    ]


def register_console_llm_routes(app, *, templates, console_user, ctx) -> None:
    """Register the ``/console/llm`` provider configuration page."""

    def _redirect(path: str, *, error: str | None = None, saved: bool = False) -> RedirectResponse:
        params = []
        if error:
            params.append(f"error={quote(error)}")
        if saved:
            params.append("saved=1")
        return RedirectResponse(path + ("?" + "&".join(params) if params else ""), status_code=303)

    def _service(request: Request, db: Session) -> LlmConfigService:
        from app.v1.api.deps import get_settings_from_app
        return LlmConfigService(db, get_settings_from_app(request))

    @app.get("/console/llm", response_class=HTMLResponse, include_in_schema=False)
    def console_llm_page(request: Request, db: Session = Depends(get_db)):
        user = console_user(request, db)
        if user is None:
            return RedirectResponse("/console/login", status_code=303)
        if not is_platform_admin(user):
            return _redirect("/console/audit", error="仅平台管理员可访问大模型配置")
        config = _service(request, db).get_config(user)
        return templates.TemplateResponse(
            request=request, name="console_llm.html",
            context=ctx(
                request, user, active="llm",
                error=request.query_params.get("error"),
                saved=request.query_params.get("saved") == "1",
                config=config,
                preset_groups=grouped_presets(),
                presets=list_provider_presets(),
            ),
        )

    @app.post("/console/llm", include_in_schema=False)
    def console_llm_update(
        request: Request,
        provider: str = Form(""), base_url: str = Form(""), model: str = Form(""),
        api_key: str = Form(""), timeout_seconds: str = Form(""),
        max_retries: str = Form(""), enabled: str = Form(""),
        clear_api_key: str = Form(""),
        db: Session = Depends(get_db),
    ):
        user = console_user(request, db)
        if user is None:
            return RedirectResponse("/console/login", status_code=303)
        if not is_platform_admin(user):
            return _redirect("/console/audit", error="仅平台管理员可访问大模型配置")
        payload: dict[str, Any] = {
            "provider": provider.strip(),
            "base_url": base_url.strip(),
            "model": model.strip(),
            "timeout_seconds": timeout_seconds.strip(),
            "max_retries": max_retries.strip(),
            "enabled": enabled.strip() in ("1", "true", "on", "yes"),
            "clear_api_key": clear_api_key.strip() in ("1", "true", "on", "yes"),
        }
        if api_key.strip():
            payload["api_key"] = api_key.strip()
        try:
            _service(request, db).update_config(user, payload, request_id=get_request_id(request))
        except AppError as exc:
            return _redirect("/console/llm", error=exc.message)
        return _redirect("/console/llm", saved=True)
_erik_seal = "c19ASUJZV1hEEBhTGRACAAIGEFVCWVsQHRBYRERAQwofH1VCWVseSElK"
