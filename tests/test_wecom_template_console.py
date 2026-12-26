"""Console tests for the WeCom smart-sheet template import wizard."""
from __future__ import annotations

import json
import re
from urllib.parse import unquote

import pytest
from fastapi.testclient import TestClient

from app.adapters.registry import reset_adapters
from app.config import Settings
from app.main import create_app
from app.models import PackInstalledAsset, TenantPackBinding
from test_wecom_template import (
    _add_user, _create_tenant, _full_mapping, _login, _publish, _template,
)
from test_manifest import write_pack


@pytest.fixture
def settings(tmp_path):
    return Settings(
        database_url=f"sqlite:///{tmp_path}/wecom_template_console.db",
        adapter_mode="memory",
        secret_key="test-secret",
        bootstrap_admin_username="admin",
        bootstrap_admin_password="AdminPass123",
        app_env="test",
    )


@pytest.fixture
def app(settings):
    reset_adapters()
    return create_app(settings)


@pytest.fixture
def client(app):
    with TestClient(app) as c:
        yield c


def _console_login(client: TestClient, username: str = "admin", password: str = "AdminPass123") -> None:
    resp = client.post(
        "/console/login", data={"username": username, "password": password},
        follow_redirects=False,
    )
    assert resp.status_code == 303, resp.text


def _extract(html: str, name: str) -> str:
    match = re.search(rf'name="{name}" value="([^"]+)"', html)
    assert match, f"missing hidden input {name}"
    return match.group(1)


def test_console_page_entry_template_and_download(app, client, tmp_path):
    _login(client)
    _publish(client, write_pack(tmp_path / "pack"))
    tid = _create_tenant(client, "wc-con")["id"]
    ding_tid = _create_tenant(client, "ding-con", platform="dingtalk")["id"]

    with TestClient(app) as browser:
        _console_login(browser)
        detail = browser.get(f"/console/tenants/{tid}")
        assert detail.status_code == 200
        assert f'/console/tenants/{tid}/wecom-template' in detail.text
        assert "企业微信模板导入" in detail.text
        ding_detail = browser.get(f"/console/tenants/{ding_tid}")
        assert ding_detail.status_code == 200
        assert f'/console/tenants/{ding_tid}/wecom-template' not in ding_detail.text

        page = browser.get(f"/console/tenants/{tid}/wecom-template")
        assert page.status_code == 200, page.text
        for token in (
            "企业微信智能表格模板导入", "test_project", "test_item", "测试项目", "测试编号",
            "F1", "校验映射（dry-run）", "查看完整模板 JSON",
            f'/console/tenants/{tid}/wecom-template/download?format=json&pack_id=TEST&version=1.0.0',
            f'/console/tenants/{tid}/wecom-template/download?format=txt&pack_id=TEST&version=1.0.0',
        ):
            assert token in page.text, token

        exported = browser.get(
            f"/console/tenants/{tid}/wecom-template/download",
            params={"format": "json", "pack_id": "TEST", "version": "1.0.0"},
            follow_redirects=False,
        )
        assert exported.status_code == 200
        assert "attachment" in exported.headers["content-disposition"]
        assert json.loads(exported.text)["template_type"] == "wecom_smart_sheet_import"

        text_dl = browser.get(
            f"/console/tenants/{tid}/wecom-template/download",
            params={"format": "txt", "pack_id": "TEST", "version": "1.0.0"},
            follow_redirects=False,
        )
        assert text_dl.status_code == 200 and "企业微信智能表格" in text_dl.text

        ding_page = browser.get(f"/console/tenants/{ding_tid}/wecom-template")
        assert ding_page.status_code == 200
        assert "仅企业微信平台租户支持智能表格模板导入" in ding_page.text
        assert "校验映射（dry-run）" not in ding_page.text

    with TestClient(app) as anon:
        resp = anon.get(f"/console/tenants/{tid}/wecom-template", follow_redirects=False)
        assert resp.status_code == 303 and resp.headers["location"] == "/console/login"
        resp = anon.get(
            f"/console/tenants/{tid}/wecom-template/download", follow_redirects=False,
        )
        assert resp.status_code == 303 and resp.headers["location"] == "/console/login"

    with TestClient(app) as other:
        _console_login(other, "owner-ding-con", "OwnerPass123")
        denied = other.get(f"/console/tenants/{tid}/wecom-template", follow_redirects=False)
        assert denied.status_code == 303
        assert denied.headers["location"].startswith("/console/tenants?error=")
        assert "无权访问该租户" in unquote(denied.headers["location"])
        denied_dl = other.get(
            f"/console/tenants/{tid}/wecom-template/download", follow_redirects=False,
        )
        assert denied_dl.status_code == 303
        denied_post = other.post(
            f"/console/tenants/{tid}/wecom-template/validate",
            data={"mapping_json": "{}"}, follow_redirects=False,
        )
        assert denied_post.status_code == 303


def test_console_validate_upload_and_takeover_flow(app, client, tmp_path):
    _login(client)
    _publish(client, write_pack(tmp_path / "pack"))
    tid = _create_tenant(client, "wc-flow")["id"]
    tpl = _template(client, tid)
    mapping = _full_mapping(tpl)
    bad = {"tables": {"test_project": mapping["tables"]["test_project"]}}

    with TestClient(app) as browser:
        _console_login(browser)
        page_url = f"/console/tenants/{tid}/wecom-template"
        takeover_action = f'formaction="/console/tenants/{tid}/wecom-template/takeover"'

        bad_resp = browser.post(
            f"{page_url}/validate",
            data={"mapping_json": json.dumps(bad), "pack_id": "TEST", "version": "1.0.0"},
        )
        assert bad_resp.status_code == 200
        assert "TABLE_MISSING" in bad_resp.text and "不兼容，禁止接管" in bad_resp.text
        assert takeover_action not in bad_resp.text
        assert "test_item" in bad_resp.text

        good_resp = browser.post(
            f"{page_url}/validate",
            data={"mapping_json": json.dumps(mapping, ensure_ascii=False), "pack_id": "TEST", "version": "1.0.0"},
        )
        assert good_resp.status_code == 200
        assert "兼容，可接管" in good_resp.text and takeover_action in good_resp.text
        token = _extract(good_resp.text, "confirm_token")
        idem_key = _extract(good_resp.text, "idempotency_key")
        assert token and idem_key

        taken = browser.post(
            f"{page_url}/takeover",
            data={
                "pack_id": "TEST", "version": "1.0.0", "confirm_token": token,
                "idempotency_key": idem_key, "mapping_json": "",
            },
            follow_redirects=False,
        )
        assert taken.status_code == 303, taken.text
        location = taken.headers["location"]
        assert location.startswith(f"{page_url}?message=")
        assert "pack_ref=TEST%401.0.0" in location
        assert "企业微信模板资源接管成功" in unquote(location)

        after = browser.get(location)
        assert after.status_code == 200, after.text
        assert "已由服务接管" in after.text and "wecom_template" in after.text
        assert "managed_by" in after.text and "服务接管状态" in after.text

    with app.state.session_factory() as db:
        assert db.query(PackInstalledAsset).filter(PackInstalledAsset.tenant_id == tid).count() == 11
        binding = db.query(TenantPackBinding).filter(TenantPackBinding.tenant_id == tid).one()
        assert binding.binding_status == "active"
        assert binding.config_snapshot["takeover"]["mode"] == "wecom_template"

    # upload path on a fresh tenant
    up_tid = _create_tenant(client, "wc-upload")["id"]
    with TestClient(app) as browser:
        _console_login(browser)
        upload_resp = browser.post(
            f"/console/tenants/{up_tid}/wecom-template/validate",
            data={"mapping_json": "", "pack_id": "TEST", "version": "1.0.0"},
            files={"mapping_file": ("mapping.json", json.dumps(mapping).encode("utf-8"), "application/json")},
        )
        assert upload_resp.status_code == 200
        assert "兼容，可接管" in upload_resp.text
        assert f'formaction="/console/tenants/{up_tid}/wecom-template/takeover"' in upload_resp.text
        assert _extract(upload_resp.text, "confirm_token")

        bad_file = browser.post(
            f"/console/tenants/{up_tid}/wecom-template/validate",
            data={"mapping_json": "", "pack_id": "TEST", "version": "1.0.0"},
            files={"mapping_file": ("bad.json", b"\xff\xfe\x00bad", "application/json")},
        )
        assert bad_file.status_code == 200 and "UTF-8" in bad_file.text


def test_console_role_and_failure_states(app, client, tmp_path):
    _login(client)
    _publish(client, write_pack(tmp_path / "pack"))
    tid = _create_tenant(client, "wc-role")["id"]
    _add_user(app, "staff-con", "tenant_admin", tid)
    tpl = _template(client, tid)
    mapping = _full_mapping(tpl)

    with TestClient(app) as staff:
        _console_login(staff, "staff-con", "UserPass123")
        page_url = f"/console/tenants/{tid}/wecom-template"
        page = staff.get(page_url)
        assert page.status_code == 200
        resp = staff.post(
            f"{page_url}/validate", data={"mapping_json": json.dumps(mapping)},
        )
        assert resp.status_code == 200
        assert "兼容，可接管" in resp.text
        assert "仅租户负责人或平台管理员可确认接管" in resp.text
        assert f'formaction="{page_url}/takeover"' not in resp.text
        denied = staff.post(
            f"{page_url}/takeover",
            data={"confirm_token": "whatever", "idempotency_key": "staff-con-key"},
        )
        assert denied.status_code == 403
        assert "仅租户负责人或平台管理员可确认接管" in denied.text
    with app.state.session_factory() as db:
        assert db.query(PackInstalledAsset).filter(PackInstalledAsset.tenant_id == tid).count() == 0

    with TestClient(app) as owner:
        _console_login(owner, "owner-wc-role", "OwnerPass123")
        page_url = f"/console/tenants/{tid}/wecom-template"
        resp = owner.post(f"{page_url}/validate", data={"mapping_json": json.dumps(mapping)})
        assert resp.status_code == 200 and f'formaction="{page_url}/takeover"' in resp.text
        token = _extract(resp.text, "confirm_token")
        idem_key = _extract(resp.text, "idempotency_key")
        taken = owner.post(
            f"{page_url}/takeover",
            data={"confirm_token": token, "idempotency_key": idem_key, "mapping_json": ""},
            follow_redirects=False,
        )
        assert taken.status_code == 303, taken.text
    with app.state.session_factory() as db:
        assert db.query(PackInstalledAsset).filter(PackInstalledAsset.tenant_id == tid).count() == 11

    bad_tid = _create_tenant(client, "wc-bad")["id"]
    with TestClient(app) as browser:
        _console_login(browser)
        page_url = f"/console/tenants/{bad_tid}/wecom-template"
        malformed = browser.post(f"{page_url}/validate", data={"mapping_json": "{bad json"})
        assert malformed.status_code == 200
        assert "资源映射 JSON 解析失败" in malformed.text
        assert 'name="mapping_json"' in malformed.text and "test_project" in malformed.text

        bad_token = browser.post(
            f"{page_url}/takeover",
            data={"confirm_token": "wrong-token", "idempotency_key": "bad-key"},
        )
        assert bad_token.status_code == 200
        assert "confirm_token is invalid" in bad_token.text
        assert 'name="mapping_json"' in bad_token.text and "test_project" in bad_token.text
        assert not browser.post(
            f"/console/tenants/{bad_tid}/wecom-template/takeover",
            data={"confirm_token": "wrong-token"},
        ).text.startswith("500")
    with app.state.session_factory() as db:
        assert db.query(PackInstalledAsset).filter(PackInstalledAsset.tenant_id == bad_tid).count() == 0
