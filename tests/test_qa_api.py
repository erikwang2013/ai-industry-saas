"""QA API integration: MOLD pack install -> /api/v1/qa/ask + /api/v1/qa/feedback."""
from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.v1.agents.providers import MockProvider
from app.config import Settings
from app.v1.hosted_forms import issue_form_token
from app.main import create_app

MOLD_DIR = Path(__file__).resolve().parents[1] / "packs" / "mold"


def _settings(tmp_path):
    return Settings(
        database_url=f"sqlite:///{tmp_path}/qa_api.db",
        adapter_mode="memory", secret_key="qa-api-test-secret",
        bootstrap_admin_username="admin", bootstrap_admin_password="AdminPass123",
        app_env="test",
    )


def _install_mold(client: TestClient) -> int:
    r = client.post("/admin/api/v1/auth/login", json={"username": "admin", "password": "AdminPass123"})
    assert r.status_code == 200, r.text
    r = client.post("/admin/api/v1/packs/publish", json={"pack_dir": str(MOLD_DIR)})
    assert r.status_code == 200, r.text
    r = client.post("/admin/api/v1/tenants", json={
        "tenant_code": "qa-mold", "name": "QA MOLD", "platform": "dingtalk",
        "platform_tenant_key": "corp-qa-mold",
    })
    assert r.status_code == 200, r.text
    tid = r.json()["data"]["id"]
    r = client.post(f"/admin/api/v1/tenants/{tid}/pack-preview", json={"pack_id": "MOLD", "version": "1.0.0"})
    assert r.status_code == 200, r.text
    preview = r.json()["data"]
    r = client.post(f"/admin/api/v1/tenants/{tid}/pack-install", json={
        "pack_id": "MOLD", "version": "1.0.0", "params": {},
        "confirm_token": preview["confirm_token"],
        "idempotency_key": "qa-api-install-mold",
    }, headers={"Idempotency-Key": "qa-api-install-mold"})
    assert r.status_code == 200, r.text
    op_id = r.json()["data"]["operation_id"]
    r = client.post(f"/admin/api/v1/tenants/{tid}/activate", json={"operation_id": op_id})
    assert r.status_code == 200, r.text
    return tid


def test_qa_api_ask_feedback_role_gate(tmp_path):
    settings = _settings(tmp_path)
    app = create_app(settings)
    app.state.llm_provider = MockProvider(['{"summary": "无相关记录", "citations": []}'])
    with TestClient(app) as client:
        tid = _install_mold(client)
        token = issue_form_token(settings.secret_key, {
            "tenant_id": tid, "tenant_code": "qa-mold", "user_id": "mgr1", "roles": ["R1"],
        })
        r = client.post("/api/v1/qa/ask", json={"question": "M-2026-0001 现在什么状态？"},
                        headers={"X-Form-Token": token})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["code"] == 0
        data = body["data"]
        assert data["answer"] == "无相关记录"
        assert data["citations"] == []
        assert data["agent_run_id"]
        run_id = data["agent_run_id"]

        r = client.post("/api/v1/qa/feedback", json={
            "run_id": run_id, "feedback_type": "accept", "note": "ok",
        }, headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 200, r.text
        assert r.json()["data"]["feedback_type"] == "accept"

        deny_token = issue_form_token(settings.secret_key, {
            "tenant_id": tid, "tenant_code": "qa-mold", "user_id": "worker1", "roles": ["R5"],
        })
        r = client.post("/api/v1/qa/ask", json={"question": "hi"},
                        headers={"X-Form-Token": deny_token})
        assert r.status_code == 403, r.text
        assert r.json()["code"] == "FORBIDDEN"

        r = client.post("/api/v1/qa/ask", json={"question": "hi"})
        assert r.status_code == 401
