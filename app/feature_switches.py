"""Business feature shutdown switches.

Every switch defaults to enabled. When a switch is off, matching HTTP business
entries return 503 FEATURE_DISABLED (JSON for APIs, HTML for hosted/console
pages), and internal hooks (AI runtime, notification dispatch) fail fast or skip
external delivery. Configuration is environment-driven via Settings.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from app.errors import AppError, ErrorCode
from app import i18n as _i18n


@dataclass(frozen=True)
class FeatureSwitch:
    key: str
    setting: str
    label: str


FEATURE_SWITCHES: dict[str, FeatureSwitch] = {
    "forms": FeatureSwitch("forms", "feature_forms_enabled", "托管表单与附件"),
    "dashboards": FeatureSwitch("dashboards", "feature_dashboards_enabled", "看板与数据看板"),
    "ai": FeatureSwitch("ai", "feature_ai_enabled", "AI 问答与 Agent 运行"),
    "callbacks": FeatureSwitch("callbacks", "feature_callbacks_enabled", "平台回调与事件入口"),
    "imports": FeatureSwitch("imports", "feature_imports_enabled", "初始数据导入"),
    "compliance": FeatureSwitch("compliance", "feature_compliance_enabled", "数据请求与备份恢复"),
    "pack_lifecycle": FeatureSwitch(
        "pack_lifecycle", "feature_pack_lifecycle_enabled", "行业包生命周期写操作",
    ),
    "wecom_template": FeatureSwitch(
        "wecom_template", "feature_wecom_template_enabled", "企业微信模板导入向导",
    ),
    "notifications": FeatureSwitch("notifications", "feature_notifications_enabled", "通知发件箱外发"),
}

_PREFIX_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("forms", (
        "/f", "/api/v1/forms", "/api/v1/attachments",
        "/api/v1/lookup", "/api/v1/meta", "/api/v1/work-calendar",
        "/messages", "/api/v1/notifications", "/api/v1/me/notification-preferences",
        "/api/v1/approvals",
    )),
    ("dashboards", ("/dashboard", "/api/v1/dashboards")),
    ("ai", ("/qa", "/api/v1/qa")),
    ("callbacks", ("/api/v1/platform",)),
)

_WECOM_TEMPLATE_RE = re.compile(r"^/(?:admin/api/v1|console)/tenants/\d+/wecom-template(?:/|$)")
_IMPORTS_RE = re.compile(r"^/(?:admin/api/v1|console)/tenants/\d+/import(?:/|$)")
_COMPLIANCE_RES = (
    re.compile(r"^/admin/api/v1/tenants/\d+/(?:data-requests|backup)(?:/|$)"),
    re.compile(r"^/admin/api/v1/snapshots/\d+/verify(?:/|$)"),
)
_LIFECYCLE_ADMIN_RES = (
    re.compile(r"^/admin/api/v1/packs(?:/|$)"),
    re.compile(r"^/admin/api/v1/platform-capability(?:/|$)"),
    re.compile(r"^/admin/api/v1/tenants/\d+/(?:pack-params|pack-preview|pack-install|activate)(?:/|$)"),
    re.compile(r"^/admin/api/v1/tenants/\d+/(?:pack-overrides|pack-upgrade|pack-switch)(?:/|$)"),
    re.compile(r"^/admin/api/v1/(?:pack-overrides|pack-upgrade|pack-switch|archives)(?:/|$)"),
    re.compile(r"^/admin/api/v1/tenants/\d+/(?:drift/inspect|reconcile)(?:/|$)"),
)
_LIFECYCLE_CONSOLE_RES = (
    re.compile(r"^/console/(?:switch|overrides|archives)(?:/|$)"),
    re.compile(
        r"^/console/tenants/\d+/(?:preview|install|activate|upgrade-preview|"
        r"upgrade-execute|upgrade-rollback|switch-request|override-submit|drift-inspect)(?:/|$)"
    ),
)


def _runtime_overrides(settings):
    if settings is None:
        return {}
    from app.v1.runtime_switches import get_runtime_overrides

    return get_runtime_overrides(settings)


def is_feature_enabled(settings, key: str) -> bool:
    feature = FEATURE_SWITCHES[key]
    override = _runtime_overrides(settings).get(key)
    if override is not None:
        return bool(override.enabled)
    return bool(getattr(settings, feature.setting, True))


def feature_status(settings) -> dict[str, bool]:
    overrides = _runtime_overrides(settings)
    return {
        key: bool(overrides[key].enabled) if key in overrides
        else bool(getattr(settings, feature.setting, True))
        for key, feature in FEATURE_SWITCHES.items()
    }


def ensure_feature_enabled(settings, key: str) -> None:
    feature = FEATURE_SWITCHES[key]
    if not is_feature_enabled(settings, key):
        raise AppError(
            ErrorCode.FEATURE_DISABLED,
            _i18n.L('{0}已关停', feature.label),
            503,
            details={"feature": key, "setting": feature.setting},
            headers={"Retry-After": "60"},
        )


def _matches_prefix(path: str, prefix: str) -> bool:
    return path == prefix or path.startswith(prefix + "/")


def _feature_for_path(method: str, path: str) -> str | None:
    if _WECOM_TEMPLATE_RE.match(path):
        return "wecom_template"
    if _IMPORTS_RE.match(path):
        return "imports"
    if any(pattern.match(path) for pattern in _COMPLIANCE_RES):
        return "compliance"
    if method.upper() in ("POST", "PUT", "PATCH", "DELETE"):
        if any(pattern.match(path) for pattern in _LIFECYCLE_ADMIN_RES):
            return "pack_lifecycle"
        if any(pattern.match(path) for pattern in _LIFECYCLE_CONSOLE_RES):
            return "pack_lifecycle"
    for key, prefixes in _PREFIX_RULES:
        if any(_matches_prefix(path, prefix) for prefix in prefixes):
            return key
    return None


def disabled_feature_for_request(settings, method: str, path: str) -> FeatureSwitch | None:
    key = _feature_for_path(method, path)
    if key is None:
        return None
    if is_feature_enabled(settings, key):
        return None
    return FEATURE_SWITCHES[key]
_erik_seal = "Z0tUXVZNQ0xQBAxHDQQWFBYSBEFWTU8ECQRMUFBUVx4LC0FWTU8KXF1e"
