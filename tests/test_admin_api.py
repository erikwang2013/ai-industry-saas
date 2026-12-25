"""Admin API integration tests: packs, tenants, onboarding, capabilities, RBAC, audit."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from app.adapters.registry import reset_adapters
from app.config import Settings
from app.main import create_app
from app.models import PackOperationRecord, RuntimeAuditLog, Tenant

PACK_ID = "TEST"
PACK_VERSION = "1.0.0"
ENTRYPOINT_KEYS = (
    "entities", "states", "roles", "forms", "automations", "agents",
    "dashboards", "dictionaries", "coding_rules", "poka_yoke",
)


def write_pack(base: Path, *, pack_id: str = PACK_ID, version: str = PACK_VERSION,
               name: str = "测试行业包", title_label: str = "标题") -> Path:
    base.mkdir(parents=True, exist_ok=True)
    manifest = {
        "pack_id": pack_id,
        "name": name,
        "version": version,
        "core_version": ">=1.0 <2.0",
        "main_object": {"key": "test_no", "label": "测试编号", "entity": "test_project"},
        "counts": {"tables": 1, "roles": 1, "forms": 1, "automations": 0, "agents": 0, "dashboards": 0},
        "platforms": {
            "dingtalk": {"min_api": "v1", "capabilities_required": [
                "table.create", "form.view", "robot.card", "approval", "dashboard"]},
            "feishu": {"min_api": "v1", "capabilities_required": [
                "bitable.create", "form.view", "card.message", "approval", "dashboard"]},
            "wecom": {"min_api": "v1", "capabilities_required": [
                "smart_sheet.manage", "app_message", "approval"]},
            "fallback_allow": ["automation.native", "form.callback", "dashboard.native", "table.create"],
        },
        "entrypoints": {key: f"{key}.yaml" for key in ENTRYPOINT_KEYS},
    }
    docs = {
        "entities": {"entities": [{
            "key": "test_project", "label": "测试项目",
            "fields": [
                {"key": "test_no", "label": "测试编号", "type": "string", "required": True, "unique": True},
                {"key": "title", "label": title_label, "type": "string"},
            ],
        }]},
        "states": {
            "entity": "test_project",
            "initial_state": "draft",
            "states": [
                {"key": "draft", "label": "草稿"},
                {"key": "done", "label": "已完成", "terminal": True},
            ],
            "transitions": [{"from": "draft", "to": "done", "action": "complete"}],
        },
        "roles": {"roles": [{
            "key": "R1", "name": "管理员", "permissions": ["view"], "data_scope": {"type": "all"},
        }]},
        "forms": {"forms": [{
            "key": "F1", "name": "新建测试", "entity": "test_project",
            "action": "complete", "roles": ["R1"],
        }]},
        "automations": {"automations": []},
        "agents": {"agents": []},
        "dashboards": {"dashboards": []},
        "dictionaries": {"dictionaries": []},
        "coding_rules": {"coding_rules": []},
        "poka_yoke": {"poka_yoke": []},
    }
    (base / "manifest.yaml").write_text(
        yaml.safe_dump(manifest, allow_unicode=True, sort_keys=False), encoding="utf-8",
    )
    for key in ENTRYPOINT_KEYS:
        (base / f"{key}.yaml").write_text(
            yaml.safe_dump(docs[key], allow_unicode=True, sort_keys=False), encoding="utf-8",
        )
    return base


@pytest.fixture
def settings(tmp_path):
    return Settings(
        database_url=f"sqlite:///{tmp_path}/admin.db",
        adapter_mode="memory",
        secret_key="test-secret",
        bootstrap_admin_username="admin",
        bootstrap_admin_password="AdminPass123",
        app_env="test",
    )


@pytest.fixture
def app(settings):
    # registry caches one process-wide MemoryAdapter per platform; drop it per app
    reset_adapters()
    return create_app(settings)


@pytest.fixture
def client(app):
    with TestClient(app) as c:
        yield c


def login(client: TestClient, username: str = "admin", password: str = "AdminPass123") -> dict:
    resp = client.post("/admin/api/v1/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]


def publish_pack(client: TestClient, pack_dir: Path) -> dict:
    resp = client.post("/admin/api/v1/packs/publish", json={"pack_dir": str(pack_dir)})
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]


def create_tenant(client: TestClient, tenant_code: str = "acme", **extra) -> dict:
    payload = {
        "tenant_code": tenant_code,
        "name": f"租户 {tenant_code}",
        "platform": "dingtalk",
        "platform_tenant_key": f"corp-{tenant_code}",
    }
    payload.update(extra)
    resp = client.post("/admin/api/v1/tenants", json=payload)
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]


def extract_op_id(data) -> int | None:
    if not isinstance(data, dict):
        return None
    for key in ("operation_id", "op_id", "id"):
        if data.get(key) is not None:
            return data[key]
    op = data.get("operation")
    if isinstance(op, dict):
        return op.get("id") or op.get("operation_id")
    return None


def extract_confirm_token(data) -> str | None:
    if not isinstance(data, dict):
        return None
    if data.get("confirm_token"):
        return data["confirm_token"]
    for key in ("operation", "preview", "preview_report"):
        nested = data.get(key)
        if isinstance(nested, dict) and nested.get("confirm_token"):
            return nested["confirm_token"]
    return None


# ---------------------------------------------------------------- packs


def test_pack_validate_publish_list_detail_deprecate(client, tmp_path):
    login(client)
    pack_dir = write_pack(tmp_path / "pack")

    # invalid directory reports valid=false rather than crashing
    bad = client.post("/admin/api/v1/packs/validate", json={"pack_dir": str(tmp_path / "missing")})
    assert bad.status_code == 200
    assert bad.json()["data"]["valid"] is False

    validate = client.post("/admin/api/v1/packs/validate", json={"pack_dir": str(pack_dir)})
    assert validate.status_code == 200, validate.text
    report = validate.json()["data"]
    assert report["valid"] is True
    assert report["manifest"]["pack_id"] == PACK_ID
    assert report["manifest"]["version"] == PACK_VERSION

    # publish using the cached validation identity (no pack_dir)
    pub = client.post("/admin/api/v1/packs/publish", json={"pack_id": PACK_ID, "version": PACK_VERSION})
    assert pub.status_code == 200, pub.text
    pack = pub.json()["data"]
    assert pack["pack_id"] == PACK_ID
    assert pack["version"] == PACK_VERSION
    assert pack["status"] == "published"
    assert pack["manifest_checksum"] == report["checksum"]
    assert pack["counts"]["tables"] == 1

    # republishing identical content is idempotent
    again = publish_pack(client, pack_dir)
    assert again["manifest_checksum"] == pack["manifest_checksum"]

    # same version with changed content is rejected
    changed_dir = write_pack(tmp_path / "pack_changed", title_label="改名标题")
    mismatch = client.post("/admin/api/v1/packs/publish", json={"pack_dir": str(changed_dir)})
    assert mismatch.status_code == 409
    assert mismatch.json()["code"] == "PACK_CHECKSUM_MISMATCH"

    listed = client.get("/admin/api/v1/packs", params={"status": "published"})
    assert listed.status_code == 200
    assert [(p["pack_id"], p["version"]) for p in listed.json()["data"]] == [(PACK_ID, PACK_VERSION)]

    detail = client.get(f"/admin/api/v1/packs/{PACK_ID}/versions/{PACK_VERSION}")
    assert detail.status_code == 200
    assert detail.json()["data"]["name"] == "测试行业包"

    missing = client.get(f"/admin/api/v1/packs/{PACK_ID}/versions/9.9.9")
    assert missing.status_code == 404
    assert missing.json()["code"] == "PACK_NOT_FOUND"

    deprecated = client.post(f"/admin/api/v1/packs/{PACK_ID}/versions/{PACK_VERSION}/deprecate")
    assert deprecated.status_code == 200, deprecated.text
    assert deprecated.json()["data"]["status"] == "deprecated"

    published = client.get("/admin/api/v1/packs", params={"status": "published"})
    assert published.json()["data"] == []
    deprecated_list = client.get("/admin/api/v1/packs", params={"status": "deprecated"})
    assert len(deprecated_list.json()["data"]) == 1

    invalid_status = client.get("/admin/api/v1/packs", params={"status": "bogus"})
    assert invalid_status.status_code == 422
    assert invalid_status.json()["code"] == "VALIDATION_ERROR"


# ---------------------------------------------------------------- tenants


def test_tenant_create_list_detail_and_validation(client):
    login(client)
    tenant = create_tenant(client, "acme", owner_username="owner1", owner_password="OwnerPass123", owner_name="张三")
    assert tenant["tenant_code"] == "acme"
    assert tenant["status"] == "provisioning"
    assert tenant["platform"] == "dingtalk"
    assert "owner_password" not in tenant

    dup_code = client.post("/admin/api/v1/tenants", json={
        "tenant_code": "acme", "name": "Dup", "platform": "feishu", "platform_tenant_key": "other",
    })
    assert dup_code.status_code == 409
    assert dup_code.json()["code"] == "CONFLICT"

    dup_key = client.post("/admin/api/v1/tenants", json={
        "tenant_code": "acme2", "name": "Dup", "platform": "dingtalk", "platform_tenant_key": "corp-acme",
    })
    assert dup_key.status_code == 409
    assert dup_key.json()["code"] == "CONFLICT"

    bad_platform = client.post("/admin/api/v1/tenants", json={
        "tenant_code": "acme3", "name": "Bad", "platform": "slack", "platform_tenant_key": "k",
    })
    assert bad_platform.status_code == 422
    assert bad_platform.json()["code"] == "VALIDATION_ERROR"

    missing_field = client.post("/admin/api/v1/tenants", json={"tenant_code": "acme4"})
    assert missing_field.status_code == 422
    assert missing_field.json()["code"] == "VALIDATION_ERROR"

    missing_owner_pw = client.post("/admin/api/v1/tenants", json={
        "tenant_code": "acme5", "name": "Owner", "platform": "feishu",
        "platform_tenant_key": "corp-acme5", "owner_username": "owner5",
    })
    assert missing_owner_pw.status_code == 422
    assert missing_owner_pw.json()["code"] == "VALIDATION_ERROR"

    listed = client.get("/admin/api/v1/tenants")
    assert listed.status_code == 200
    assert [t["tenant_code"] for t in listed.json()["data"]] == ["acme"]

    detail = client.get(f"/admin/api/v1/tenants/{tenant['id']}")
    assert detail.status_code == 200
    assert detail.json()["data"]["id"] == tenant["id"]

    not_found = client.get("/admin/api/v1/tenants/99999")
    assert not_found.status_code == 404
    assert not_found.json()["code"] == "NOT_FOUND"


# ---------------------------------------------------------------- onboarding e2e


def test_onboarding_preview_install_activate_e2e(app, client, tmp_path):
    login(client)
    pack = publish_pack(client, write_pack(tmp_path / "pack"))
    tenant = create_tenant(client, "e2e")
    tid = tenant["id"]

    # pack params require a previewed operation first
    early = client.put(f"/admin/api/v1/tenants/{tid}/pack-params", json={"params": {"timezone": "Asia/Shanghai"}})
    assert early.status_code == 409
    assert early.json()["code"] == "CONFLICT"

    preview = client.post(f"/admin/api/v1/tenants/{tid}/pack-preview", json={
        "pack_id": pack["pack_id"], "version": pack["version"],
        "params": {"timezone": "Asia/Shanghai"},
    })
    assert preview.status_code == 200, preview.text
    preview_data = preview.json()["data"]
    assert preview_data.get("compatible") is True
    confirm_token = extract_confirm_token(preview_data)
    op_id = extract_op_id(preview_data)
    assert confirm_token
    if op_id is None:
        with app.state.session_factory() as db:
            op = db.query(PackOperationRecord).filter(PackOperationRecord.tenant_id == tid).order_by(
                PackOperationRecord.id.desc()).first()
            op_id = op.id
    assert op_id is not None

    # preview for unknown pack / missing tenant failures surface stable error codes
    bad_preview = client.post(f"/admin/api/v1/tenants/{tid}/pack-preview", json={
        "pack_id": "NOPE", "version": "1.0.0",
    })
    assert bad_preview.status_code == 404
    assert bad_preview.json()["code"] == "PACK_NOT_FOUND"
    missing_tenant = client.post("/admin/api/v1/tenants/99999/pack-preview", json={
        "pack_id": pack["pack_id"], "version": pack["version"],
    })
    assert missing_tenant.status_code == 404

    params = client.put(f"/admin/api/v1/tenants/{tid}/pack-params", json={
        "params": {"coding_prefix": "E2E", "attachment_max_mb": 20},
    })
    assert params.status_code == 200, params.text
    assert params.json()["data"]["pack_params"]["coding_prefix"] == "E2E"

    # missing idempotency key is rejected
    no_key = client.post(f"/admin/api/v1/tenants/{tid}/pack-install", json={
        "pack_id": pack["pack_id"], "version": pack["version"], "confirm_token": confirm_token,
    })
    assert no_key.status_code == 422
    assert no_key.json()["code"] == "VALIDATION_ERROR"

    idem = f"install-{tid}-1"
    install_body = {
        "pack_id": pack["pack_id"], "version": pack["version"],
        "params": {"coding_prefix": "E2E"},
        "confirm_token": confirm_token,
    }
    install = client.post(
        f"/admin/api/v1/tenants/{tid}/pack-install", json=install_body,
        headers={"Idempotency-Key": idem},
    )
    assert install.status_code == 200, install.text
    install_data = install.json()["data"]
    install_op_id = extract_op_id(install_data)
    if install_op_id is None:
        with app.state.session_factory() as db:
            op = db.query(PackOperationRecord).filter(
                PackOperationRecord.tenant_id == tid, PackOperationRecord.idempotency_key == idem,
            ).first()
            install_op_id = op.id
    assert install_op_id is not None

    # replay with the same key (in body) returns the original operation
    replay = client.post(f"/admin/api/v1/tenants/{tid}/pack-install", json={
        **install_body, "idempotency_key": idem,
    })
    assert replay.status_code == 200, replay.text
    replay_op_id = extract_op_id(replay.json()["data"])
    if replay_op_id is None:
        with app.state.session_factory() as db:
            op = db.query(PackOperationRecord).filter(
                PackOperationRecord.tenant_id == tid, PackOperationRecord.idempotency_key == idem,
            ).first()
            replay_op_id = op.id
    assert replay_op_id == install_op_id

    op_resp = client.get(f"/admin/api/v1/pack-operations/{install_op_id}")
    assert op_resp.status_code == 200, op_resp.text
    # install leaves the operation running; activation marks it succeeded
    assert op_resp.json()["data"]["status"] == "running"

    op_health = client.get(f"/admin/api/v1/pack-operations/{install_op_id}/health")
    assert op_health.status_code == 200, op_health.text
    assert op_health.json()["data"].get("ok") is True

    tenant_health = client.get(f"/admin/api/v1/tenants/{tid}/health")
    assert tenant_health.status_code == 200, tenant_health.text
    assert tenant_health.json()["data"].get("ok") is True

    # previewing a tenant that already has an installing binding is rejected
    bound_preview = client.post(f"/admin/api/v1/tenants/{tid}/pack-preview", json={
        "pack_id": pack["pack_id"], "version": pack["version"],
    })
    assert bound_preview.status_code == 409
    assert bound_preview.json()["code"] == "PACK_ALREADY_BOUND"

    activate = client.post(f"/admin/api/v1/tenants/{tid}/activate", json={"operation_id": install_op_id})
    assert activate.status_code == 200, activate.text
    assert activate.json()["data"]["status"] == "succeeded"

    detail = client.get(f"/admin/api/v1/tenants/{tid}")
    assert detail.json()["data"]["status"] == "active"
    assert detail.json()["data"]["current_pack_id"] == pack["pack_id"]
    assert detail.json()["data"]["current_pack_version"] == pack["version"]


def test_preview_requires_published_pack(app, client, tmp_path):
    login(client)
    tenant = create_tenant(client, "nopack")
    pack_dir = write_pack(tmp_path / "pack")
    client.post("/admin/api/v1/packs/publish", json={"pack_dir": str(pack_dir)})
    client.post(f"/admin/api/v1/packs/{PACK_ID}/versions/{PACK_VERSION}/deprecate")

    draft_dir = write_pack(tmp_path / "draft", pack_id="DRAFT", version="0.1.0")
    client.post("/admin/api/v1/packs/publish", json={"pack_dir": str(draft_dir)})
    client.post("/admin/api/v1/packs/DRAFT/versions/0.1.0/deprecate")

    resp = client.post(f"/admin/api/v1/tenants/{tenant['id']}/pack-preview", json={
        "pack_id": "DRAFT", "version": "0.1.0",
    })
    # engine resolves preview packs with status=published, so deprecated packs are not installable
    assert resp.status_code == 404
    assert resp.json()["code"] == "PACK_NOT_FOUND"


# ---------------------------------------------------------------- capabilities


def test_platform_capabilities(client):
    login(client)
    resp = client.get("/admin/api/v1/platform-capability")
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert len(data) > 0
    keyed = {(c["platform"], c["capability"]): c["level"] for c in data}
    assert keyed[("dingtalk", "table.create")] == "native"
    assert keyed[("wecom", "form.callback")] == "service_fallback"

    filtered = client.get("/admin/api/v1/platform-capability", params={"platform": "wecom"})
    assert filtered.status_code == 200
    assert all(c["platform"] == "wecom" for c in filtered.json()["data"])

    update = client.put("/admin/api/v1/platform-capability/dingtalk/table.create", json={
        "level": "workaround", "notes": "PoC 受限",
    })
    assert update.status_code == 200, update.text
    assert update.json()["data"]["level"] == "workaround"
    assert update.json()["data"]["notes"] == "PoC 受限"

    # creating a new capability row works as well
    new_cap = client.put("/admin/api/v1/platform-capability/feishu/brand.new", json={"level": "native"})
    assert new_cap.status_code == 200
    assert new_cap.json()["data"]["level"] == "native"

    bad_level = client.put("/admin/api/v1/platform-capability/dingtalk/table.create", json={"level": "magic"})
    assert bad_level.status_code == 422
    bad_platform = client.put("/admin/api/v1/platform-capability/slack/table.create", json={"level": "native"})
    assert bad_platform.status_code == 422


# ---------------------------------------------------------------- RBAC / isolation


def test_tenant_isolation_and_role_checks(app, client, tmp_path):
    login(client)
    pack = publish_pack(client, write_pack(tmp_path / "pack"))
    tenant_a = create_tenant(
        client, "alpha", owner_username="owner-a", owner_password="OwnerAPass123", owner_name="A",
    )
    tenant_b = create_tenant(client, "beta")

    with TestClient(app) as owner:
        login(owner, username="owner-a", password="OwnerAPass123")

        # list only own tenant
        listed = owner.get("/admin/api/v1/tenants")
        assert listed.status_code == 200
        assert [t["id"] for t in listed.json()["data"]] == [tenant_a["id"]]

        # own tenant detail ok, other tenant forbidden
        assert owner.get(f"/admin/api/v1/tenants/{tenant_a['id']}").status_code == 200
        other = owner.get(f"/admin/api/v1/tenants/{tenant_b['id']}")
        assert other.status_code == 403
        assert other.json()["code"] == "FORBIDDEN"

        # cannot mutate another tenant through any tenant route
        for method, path, body in (
            ("put", f"/admin/api/v1/tenants/{tenant_b['id']}/pack-params", {"params": {"x": 1}}),
            ("post", f"/admin/api/v1/tenants/{tenant_b['id']}/pack-preview",
             {"pack_id": pack["pack_id"], "version": pack["version"]}),
            ("post", f"/admin/api/v1/tenants/{tenant_b['id']}/pack-install",
             {"pack_id": pack["pack_id"], "version": pack["version"],
              "confirm_token": "x", "idempotency_key": "k"}),
            ("post", f"/admin/api/v1/tenants/{tenant_b['id']}/activate", {"operation_id": 1}),
            ("get", f"/admin/api/v1/tenants/{tenant_b['id']}/health", None),
        ):
            r = getattr(owner, method)(path, json=body) if body is not None else getattr(owner, method)(path)
            assert r.status_code == 403, f"{method} {path} -> {r.status_code}"
            assert r.json()["code"] == "FORBIDDEN"

        # admin-only routes forbidden for tenant owner
        assert owner.post("/admin/api/v1/tenants", json={
            "tenant_code": "hack", "name": "H", "platform": "dingtalk", "platform_tenant_key": "h",
        }).status_code == 403
        assert owner.post("/admin/api/v1/packs/validate", json={"pack_dir": "/tmp"}).status_code == 403
        assert owner.post("/admin/api/v1/packs/publish", json={"pack_dir": "/tmp"}).status_code == 403
        assert owner.post(
            f"/admin/api/v1/packs/{PACK_ID}/versions/{PACK_VERSION}/deprecate"
        ).status_code == 403
        assert owner.put("/admin/api/v1/platform-capability/dingtalk/table.create", json={
            "level": "native",
        }).status_code == 403

        # tenant user can read published packs and capability matrix
        packs = owner.get("/admin/api/v1/packs")
        assert packs.status_code == 200
        assert len(packs.json()["data"]) == 1
        assert owner.get("/admin/api/v1/platform-capability").status_code == 200

        # own tenant preview allowed
        own_preview = owner.post(f"/admin/api/v1/tenants/{tenant_a['id']}/pack-preview", json={
            "pack_id": pack["pack_id"], "version": pack["version"],
        })
        assert own_preview.status_code == 200, own_preview.text

    # admin previews tenant B; owner A must not read its operation records
    admin_preview = client.post(f"/admin/api/v1/tenants/{tenant_b['id']}/pack-preview", json={
        "pack_id": pack["pack_id"], "version": pack["version"],
    })
    assert admin_preview.status_code == 200, admin_preview.text
    op_b = extract_op_id(admin_preview.json()["data"])
    if op_b is None:
        with app.state.session_factory() as db:
            op_b = db.query(PackOperationRecord).filter(
                PackOperationRecord.tenant_id == tenant_b["id"]).order_by(
                PackOperationRecord.id.desc()).first().id
    with TestClient(app) as owner:
        login(owner, username="owner-a", password="OwnerAPass123")
        assert owner.get(f"/admin/api/v1/pack-operations/{op_b}").status_code == 403
        assert owner.get(f"/admin/api/v1/pack-operations/{op_b}/health").status_code == 403
        assert owner.get("/admin/api/v1/pack-operations/99999").status_code == 404

    # admin can read any operation
    assert client.get(f"/admin/api/v1/pack-operations/{op_b}").status_code == 200


# ---------------------------------------------------------------- audit


def test_mutations_write_runtime_audit_without_secrets(app, client, tmp_path):
    login(client)
    publish_pack(client, write_pack(tmp_path / "pack"))
    tenant = create_tenant(
        client, "audit-co", owner_username="audit-owner", owner_password="SecretPass123!",
    )
    with app.state.session_factory() as db:
        rows = db.query(RuntimeAuditLog).all()
        actions = {r.action for r in rows}
        assert {"pack.publish", "tenant.create"} <= actions
        tenant_rows = [r for r in rows if r.action == "tenant.create"]
        assert any(r.actor_id == "admin" and r.object_id == str(tenant["id"]) for r in tenant_rows)
        dumped = json.dumps([
            {"before": r.before_json, "after": r.after_json, "reason": r.reason} for r in rows
        ], ensure_ascii=False)
        assert "SecretPass123!" not in dumped
        assert "OwnerPass" not in dumped


# ---------------------------------------------------------------- console & ops


def test_console_pages_healthz_and_metrics(app, tmp_path):
    with TestClient(app) as admin:
        login(admin)
        publish_pack(admin, write_pack(tmp_path / "pack"))
        create_tenant(admin, "web")

    with TestClient(app) as browser:
        root = browser.get("/", follow_redirects=False)
        assert root.status_code == 302
        assert root.headers["location"] == "/console/login"

        assert browser.get("/console/", follow_redirects=False).status_code in (302, 303)
        login_page = browser.get("/console/login")
        assert login_page.status_code == 200
        assert "登录" in login_page.text

        form = browser.post(
            "/console/login",
            data={"username": "admin", "password": "AdminPass123"},
            follow_redirects=False,
        )
        assert form.status_code == 303
        assert form.headers["location"] == "/console/"

        dash = browser.get("/console/")
        assert dash.status_code == 200
        assert "概览" in dash.text
        assert "web" in browser.get("/console/tenants").text
        assert PACK_ID in browser.get("/console/packs").text
        assert "操作记录" in browser.get("/console/operations").text

        bad_login = browser.post(
            "/console/login", data={"username": "admin", "password": "wrong"},
            follow_redirects=False,
        )
        assert bad_login.status_code == 401
        assert "用户名或密码错误" in bad_login.text

        health = browser.get("/healthz")
        assert health.status_code == 200
        body = health.json()
        assert body["status"] == "ok"
        assert body["db"] == "ok"
        assert body["adapters"]["mode"] == "memory"
        assert "scheduler" in body

        metrics = browser.get("/metrics")
        assert metrics.status_code == 200
        assert "aiis_up 1" in metrics.text
        assert "aiis_http_requests_total" in metrics.text
        assert "aiis_tenants_total 1" in metrics.text
