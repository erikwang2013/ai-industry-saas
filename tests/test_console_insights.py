"""Console tenant insights tests: dashboards / QA agents admin page + API."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.adapters.registry import reset_adapters
from app.config import Settings
from app.main import create_app
from test_manifest import write_pack


@pytest.fixture
def settings(tmp_path):
    return Settings(
        database_url=f"sqlite:///{tmp_path}/console_insights.db",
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


def _login(client: TestClient, username: str = "admin", password: str = "AdminPass123") -> None:
    resp = client.post(
        "/admin/api/v1/auth/login", json={"username": username, "password": password},
    )
    assert resp.status_code == 200, resp.text


def _console_login(client: TestClient, username: str = "admin", password: str = "AdminPass123") -> None:
    resp = client.post(
        "/console/login", data={"username": username, "password": password},
        follow_redirects=False,
    )
    assert resp.status_code == 303, resp.text


def _create_tenant(client: TestClient, code: str) -> dict:
    resp = client.post("/admin/api/v1/tenants", json={
        "tenant_code": code, "name": f"租户 {code}", "platform": "dingtalk",
        "platform_tenant_key": f"corp-{code}",
        "owner_username": f"owner-{code}", "owner_password": "OwnerPass123", "owner_name": "Owner",
    })
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]


def _publish(client: TestClient, pack_dir) -> dict:
    resp = client.post("/admin/api/v1/packs/publish", json={"pack_dir": str(pack_dir)})
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]


def _install(client: TestClient, tenant_id: int, pack_id: str = "TEST",
             version: str = "1.0.0") -> None:
    preview = client.post(
        f"/admin/api/v1/tenants/{tenant_id}/pack-preview",
        json={"pack_id": pack_id, "version": version},
    )
    assert preview.status_code == 200, preview.text
    data = preview.json()["data"]
    assert data["compatible"] is True, data.get("blockers")
    install = client.post(
        f"/admin/api/v1/tenants/{tenant_id}/pack-install",
        json={"pack_id": pack_id, "version": version, "confirm_token": data["confirm_token"]},
        headers={"Idempotency-Key": f"install-{tenant_id}-{pack_id}-{version}"},
    )
    assert install.status_code == 200, install.text
    body = install.json()["data"]
    op_id = body.get("operation_id") or body.get("id")
    activate = client.post(
        f"/admin/api/v1/tenants/{tenant_id}/activate",
        json={"operation_id": int(op_id)},
    )
    assert activate.status_code == 200, activate.text


def insights_docs() -> dict:
    return {
        "agents": {"agents": [
            {
                "key": "G1", "name": "助手", "triggers": ["record.created", "qa"],
                "qa_roles": ["R1", "R2"], "read_entities": ["test_project", "base_user"],
                "write_tools": ["update_ai_summary"], "prompt_file": "prompts/g1.md",
            },
        ]},
    }


def test_insights_api_and_console_page(app, client, tmp_path):
    _login(client)
    _publish(client, write_pack(tmp_path / "pack", docs_overrides=insights_docs()))
    tenant = _create_tenant(client, "ins")
    tid = tenant["id"]
    _install(client, tid)

    resp = client.get(f"/admin/api/v1/tenants/{tid}/insights")
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data == {
        "dashboards": [
            {"key": "D1", "name": "项目看板", "mode": "native", "widget_count": 1},
        ],
        "agents": [
            {
                "key": "G1", "name": "助手",
                "triggers": ["record.created", "qa"],
                "qa_roles": ["R1", "R2"],
                "write_tools": ["update_ai_summary"],
            },
        ],
    }

    with TestClient(app) as browser:
        _console_login(browser, "owner-ins", "OwnerPass123")
        page = browser.get(f"/console/tenants/{tid}/insights")
        assert page.status_code == 200
        for text in (
            "看板与问答", "D1", "项目看板", "native", "G1", "助手",
            "record.created, qa", "R1, R2", "update_ai_summary",
        ):
            assert text in page.text
        detail = browser.get(f"/console/tenants/{tid}")
        assert detail.status_code == 200
        assert f"/console/tenants/{tid}/insights" in detail.text


def test_insights_auth_isolation_and_empty(app, client, tmp_path):
    _login(client)
    _publish(client, write_pack(tmp_path / "pack", docs_overrides=insights_docs()))
    tid_a = _create_tenant(client, "ins-a")["id"]
    tid_b = _create_tenant(client, "ins-b")["id"]
    tid_c = _create_tenant(client, "ins-empty")["id"]
    _install(client, tid_a)

    with TestClient(app) as anon:
        assert anon.get(f"/admin/api/v1/tenants/{tid_a}/insights").status_code == 401
        resp = anon.get(f"/console/tenants/{tid_a}/insights", follow_redirects=False)
        assert resp.status_code == 303 and resp.headers["location"] == "/console/login"

    with TestClient(app) as owner_a:
        _login(owner_a, "owner-ins-a", "OwnerPass123")
        own = owner_a.get(f"/admin/api/v1/tenants/{tid_a}/insights")
        assert own.status_code == 200 and own.json()["data"]["dashboards"][0]["key"] == "D1"
        cross = owner_a.get(f"/admin/api/v1/tenants/{tid_b}/insights")
        assert cross.status_code == 403 and cross.json()["code"] == "FORBIDDEN"

    with TestClient(app) as owner_b:
        _login(owner_b, "owner-ins-b", "OwnerPass123")
        assert owner_b.get(f"/admin/api/v1/tenants/{tid_a}/insights").status_code == 403
        empty = owner_b.get(f"/admin/api/v1/tenants/{tid_b}/insights")
        assert empty.status_code == 200
        assert empty.json()["data"] == {"dashboards": [], "agents": []}

    with TestClient(app) as browser:
        _console_login(browser, "owner-ins-b", "OwnerPass123")
        denied = browser.get(f"/console/tenants/{tid_a}/insights", follow_redirects=False)
        assert denied.status_code == 303
        assert denied.headers["location"].startswith("/console/tenants?error=")
        empty_page = browser.get(f"/console/tenants/{tid_b}/insights")
        assert empty_page.status_code == 200
        assert "暂无已安装看板" in empty_page.text and "暂无已安装 Agent" in empty_page.text

    # platform admin: uninstalled tenant returns empty; unknown tenant 404
    empty_admin = client.get(f"/admin/api/v1/tenants/{tid_c}/insights")
    assert empty_admin.status_code == 200
    assert empty_admin.json()["data"] == {"dashboards": [], "agents": []}
    assert client.get("/admin/api/v1/tenants/99999/insights").status_code == 404
    with TestClient(app) as admin_browser:
        _console_login(admin_browser)
        missing = admin_browser.get(
            "/console/tenants/99999/insights", follow_redirects=False,
        )
        assert missing.status_code == 303
        assert missing.headers["location"].startswith("/console/tenants?error=")
