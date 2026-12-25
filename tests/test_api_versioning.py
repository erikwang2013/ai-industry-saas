"""HTTP API versioning: all JSON APIs live under /api/v1 or /admin/api/v1."""
from __future__ import annotations

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app


def _client(tmp_path):
    settings = Settings(
        database_url=f"sqlite:///{tmp_path}/versioning.db",
        adapter_mode="memory",
        secret_key="versioning-secret",
        bootstrap_admin_username="admin",
        bootstrap_admin_password="AdminPass123",
        app_env="test",
    )
    return TestClient(create_app(settings))


def test_versioned_api_prefixes_and_unversioned_404(tmp_path):
    with _client(tmp_path) as client:
        # ops/html endpoints stay unversioned
        assert client.get("/healthz").status_code == 200
        assert client.get("/metrics").status_code == 200
        assert client.get("/console/login").status_code == 200

        # versioned admin auth/login works; legacy unversioned path is 404
        resp = client.post("/admin/api/v1/auth/login", json={"username": "admin", "password": "AdminPass123"})
        assert resp.status_code == 200, resp.text
        legacy = client.post("/admin/api/auth/login", json={"username": "admin", "password": "AdminPass123"})
        assert legacy.status_code == 404

        resp = client.get("/admin/api/v1/packs")
        assert resp.status_code == 200, resp.text
        assert client.get("/admin/api/packs").status_code == 404

        # service APIs: versioned paths exist (401 without token), legacy 404
        tokenless = client.get("/api/v1/forms/F1/schema")
        assert tokenless.status_code == 401
        assert client.get("/api/forms/F1/schema").status_code == 404

        qa_legacy = client.post("/api/qa/ask", json={"question": "hi"})
        assert qa_legacy.status_code == 404
        qa_versioned = client.post("/api/v1/qa/ask", json={"question": "hi"})
        assert qa_versioned.status_code == 401

        cb_legacy = client.post("/api/platform/dingtalk/callback", content=b"{}")
        assert cb_legacy.status_code == 404
        cb_versioned = client.post("/api/v1/platform/dingtalk/callback", content=b"{}")
        assert cb_versioned.status_code != 404

        # OpenAPI documents only versioned API paths for business APIs
        spec = client.get("/openapi.json").json()
        paths = spec["paths"]
        assert "/admin/api/v1/auth/login" in paths
        assert "/api/v1/qa/ask" in paths
        assert "/api/v1/forms/{form_code}/submit" in paths
        assert "/admin/api/auth/login" not in paths
        assert "/api/qa/ask" not in paths
