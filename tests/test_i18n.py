"""English-base i18n: negotiation, API message localization and catalog coverage."""
from __future__ import annotations

import ast
from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings
from app.i18n import DEFAULT_LANG, L, localize_message, normalize_lang, resolve_lang
from app.i18n_catalog import CONST_EN, TEMPLATE_EN
from app.main import create_app

ROOT = Path(__file__).resolve().parents[1]


def test_language_resolution_defaults_to_english():
    assert DEFAULT_LANG == "en"
    assert normalize_lang("zh-CN") == "zh" and normalize_lang("en_US") == "en"
    assert resolve_lang() == "en"
    assert resolve_lang(accept_language="zh-CN,zh;q=0.9,en;q=0.8") == "zh"
    assert resolve_lang(accept_language="en-US,en;q=0.9") == "en"
    assert resolve_lang(accept_language="zh;q=0.4,en;q=0.9") == "en"
    assert resolve_lang(query_lang="zh") == "zh"
    assert resolve_lang(query_lang="en", accept_language="zh") == "en"


def test_localize_message_templates_and_fallback():
    msg = L("租户 {0} 配额已超出（{1}/{2}）", 7, 3, 2)
    assert str(msg) == "租户 7 配额已超出（3/2）"
    assert localize_message(msg, "en") == "tenant 7 quota exceeded (3/2)"
    assert localize_message(msg, "zh") == "租户 7 配额已超出（3/2）"
    assert localize_message("用户名或密码错误", "en") == "invalid username or password"
    assert localize_message("用户名或密码错误", "zh") == "用户名或密码错误"
    assert localize_message("untranslated text", "en") == "untranslated text"


def test_api_errors_default_to_english_and_switch_to_chinese(tmp_path):
    app = create_app(Settings(
        database_url=f"sqlite:///{tmp_path}/i18n.db", adapter_mode="memory",
        secret_key="i18n-secret", bootstrap_admin_username="admin",
        bootstrap_admin_password="AdminPass123", app_env="test", rate_limit_enabled=False,
    ))
    with TestClient(app) as client:
        bad = client.post("/admin/api/v1/auth/login", json={"username": "admin", "password": "wrong"})
        assert bad.status_code == 401
        assert bad.json()["message"] == "invalid username or password"
        zh = client.post("/admin/api/v1/auth/login", headers={"Accept-Language": "zh-CN,zh;q=0.9"},
                         json={"username": "admin", "password": "wrong"})
        assert zh.status_code == 401 and zh.json()["message"] == "用户名或密码错误"
        q = client.post("/admin/api/v1/auth/login?lang=zh",
                        json={"username": "admin", "password": "wrong"})
        assert q.json()["message"] == "用户名或密码错误"
        login = client.post("/admin/api/v1/auth/login",
                            json={"username": "admin", "password": "AdminPass123"})
        assert login.status_code == 200
        bad_month = client.get("/admin/api/v1/billing/usage", params={"month": "2026-13"})
        assert bad_month.status_code == 422
        assert bad_month.json()["message"] == "month must use the YYYY-MM format"
        zh_month = client.get("/admin/api/v1/billing/usage", params={"month": "2026-13"},
                              headers={"Accept-Language": "zh"})
        assert zh_month.json()["message"] == "month 必须为 YYYY-MM 格式"


def _has_cn(text: str) -> bool:
    return any("一" <= ch <= "鿿" for ch in text)


def test_catalog_covers_all_chinese_error_messages():
    """Every Chinese AppError/PlatformError message must have an English translation."""
    missing_consts: set[str] = set()
    missing_templates: set[str] = set()
    for path in sorted((ROOT / "app").rglob("*.py")):
        if path.name in ("i18n.py", "i18n_catalog.py"):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            f = node.func
            name = f.id if isinstance(f, ast.Name) else (f.attr if isinstance(f, ast.Attribute) else "")
            if name == "L" and isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) \
                    and f.value.id == "_i18n" and node.args \
                    and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                tpl = node.args[0].value
                if _has_cn(tpl) and tpl not in TEMPLATE_EN:
                    missing_templates.add(tpl)
                continue
            if name not in ("AppError", "PlatformError", "PlatformRateLimitError", "error_envelope"):
                continue
            msg = None
            if name == "error_envelope" and len(node.args) >= 2:
                msg = node.args[1]
            elif name == "AppError" and len(node.args) >= 2:
                msg = node.args[1]
            else:
                for kw in node.keywords:
                    if kw.arg == "message":
                        msg = kw.value
            if isinstance(msg, ast.Constant) and isinstance(msg.value, str) \
                    and _has_cn(msg.value) and msg.value not in CONST_EN:
                missing_consts.add(msg.value)
    assert not missing_consts, sorted(missing_consts)
    assert not missing_templates, sorted(missing_templates)
