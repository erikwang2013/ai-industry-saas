# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Process-wide adapter registry/factory (S9).

Default resolution follows ``settings.adapter_mode``:
- ``memory``: one process-wide MemoryAdapter(platform=platform) per platform.
- ``dingtalk`` / ``feishu`` / ``wecom``: the corresponding adapter per platform.
Per-test overrides: ``register_adapter(platform, adapter)`` or
``set_adapter_factory(factory)`` (called once per platform, cached until
``reset_adapters()``).
"""
from __future__ import annotations

import threading
from typing import Callable

from app.adapters.base import PlatformAdapter
from app.adapters.dingtalk import DingTalkAdapter
from app.adapters.feishu import FeishuAdapter
from app.adapters.memory import MemoryAdapter
from app.adapters.wecom import WeComAdapter
from app.config import get_settings

AdapterFactory = Callable[[str], PlatformAdapter]

_PLATFORM_CLASSES: dict[str, type[PlatformAdapter]] = {
    "dingtalk": DingTalkAdapter,
    "feishu": FeishuAdapter,
    "wecom": WeComAdapter,
}

_lock = threading.RLock()
_overrides: dict[str, PlatformAdapter] = {}
_instances: dict[tuple[str, str], PlatformAdapter] = {}
_factory: AdapterFactory | None = None


def register_adapter(platform: str, adapter: PlatformAdapter) -> None:
    """Register a per-test override for ``platform``."""
    with _lock:
        _overrides[platform] = adapter


def set_adapter_factory(factory: AdapterFactory | None) -> None:
    """Set a factory ``factory(platform) -> PlatformAdapter``; None clears it."""
    global _factory
    with _lock:
        _factory = factory
        _instances.clear()


def get_adapter(platform: str) -> PlatformAdapter:
    with _lock:
        if platform in _overrides:
            return _overrides[platform]
        if _factory is not None:
            key = ("factory", platform)
            if key not in _instances:
                _instances[key] = _factory(platform)
            return _instances[key]
        mode = get_settings().adapter_mode.lower()
        if mode == "memory":
            resolved = platform
            cache_key = ("memory", resolved)
            if cache_key not in _instances:
                _instances[cache_key] = MemoryAdapter(platform=resolved)
            return _instances[cache_key]
        if mode not in _PLATFORM_CLASSES:
            raise ValueError(f"unsupported adapter_mode: {mode!r}")
        target = platform if platform in _PLATFORM_CLASSES else mode
        cache_key = ("platform", target)
        if cache_key not in _instances:
            settings = get_settings()
            from app.secrets import resolve_secret_ref

            if target == "dingtalk":
                secret = resolve_secret_ref(getattr(settings, "dingtalk_callback_secret_ref", ""))
                _instances[cache_key] = DingTalkAdapter(callback_secret=secret)
            elif target == "feishu":
                secret = resolve_secret_ref(getattr(settings, "feishu_callback_secret_ref", ""))
                _instances[cache_key] = FeishuAdapter(callback_secret=secret)
            else:
                secret = resolve_secret_ref(getattr(settings, "wecom_callback_secret_ref", ""))
                token = resolve_secret_ref(getattr(settings, "wecom_callback_token_ref", ""))
                aes_key = resolve_secret_ref(getattr(settings, "wecom_encoding_aes_key_ref", ""))
                _instances[cache_key] = WeComAdapter(
                    callback_secret=secret, callback_token=token, encoding_aes_key=aes_key,
                )
        return _instances[cache_key]


def reset_adapters() -> None:
    """Clear overrides, factory and cached instances."""
    global _factory
    with _lock:
        _overrides.clear()
        _instances.clear()
        _factory = None
_erik_seal = "YU1SW1BLRUpWAgpBCwIQEhAUAkdQS0kCDwJKVlZSURgNDUdQS0kMWltY"
