"""WeCom smart-sheet template import wizard: template generation and validation tests."""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from app.adapters.registry import reset_adapters
from app.config import Settings
from app.main import create_app
from app.models import ConsoleUser, PackInstalledAsset, RuntimeAuditLog, TenantPackBinding
from app.security import hash_password
from app.v1.pack.base_tables import BASE_TABLE_SPECS
from app.v1.pack.manifest import platform_table_name
from test_manifest import default_docs, default_platforms, write_pack


@pytest.fixture
def settings(tmp_path):
    return Settings(
        database_url=f"sqlite:///{tmp_path}/wecom_template.db",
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
    resp = client.post("/admin/api/v1/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text


def _create_tenant(client: TestClient, code: str, platform: str = "wecom", owner: bool = True) -> dict:
    payload = {
        "tenant_code": code, "name": f"租户 {code}", "platform": platform,
        "platform_tenant_key": f"corp-{code}",
    }
    if owner:
        payload.update(
            owner_username=f"owner-{code}", owner_password="OwnerPass123", owner_name="Owner",
        )
    resp = client.post("/admin/api/v1/tenants", json=payload)
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]


def _publish(client: TestClient, pack_dir) -> dict:
    resp = client.post("/admin/api/v1/packs/publish", json={"pack_dir": str(pack_dir)})
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]


def _add_user(app, username: str, role: str, tenant_id: int, password: str = "UserPass123") -> None:
    with app.state.session_factory() as db:
        db.add(ConsoleUser(
            tenant_id=tenant_id, username=username, name=username, role=role,
            password_hash=hash_password(password), must_change_password=False, status="active",
        ))
        db.commit()


def _template(client: TestClient, tenant_id: int) -> dict:
    resp = client.get(f"/admin/api/v1/tenants/{tenant_id}/wecom-template")
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]


def _full_mapping(template: dict, *, table_prefix: str = "tbl", include_optional: bool = True) -> dict:
    ids = {"test_project": f"{table_prefix}_proj", "test_item": f"{table_prefix}_item"}
    mapping = {"tables": {}}
    for table in template["tables"]:
        if table["kind"] != "pack":
            continue
        tkey = table["key"]
        fields = {
            f["key"]: {
                "field_id": f"fld_{table_prefix}_{tkey}_{f['key']}",
                "label": f["label"], "type": f["type"],
            }
            for f in table["fields"]
        }
        mapping["tables"][tkey] = {
            "table_id": ids[tkey], "name": table["name"], "fields": fields,
        }
    if include_optional:
        mapping["views"] = {"F1": {"view_id": f"vw_{table_prefix}", "table_key": "test_project"}}
        mapping["forms"] = {"F1": {"form_id": f"fm_{table_prefix}", "table_key": "test_project"}}
    return mapping


def _minimal_mapping(template: dict, table_prefix: str = "tbl") -> dict:
    mapping = {"tables": {}}
    for table in template["tables"]:
        if table["kind"] != "pack":
            continue
        mapping["tables"][table["key"]] = {
            "table_id": f"{table_prefix}_{table['key']}",
            "fields": {
                f["key"]: {"field_id": f"fld_{table_prefix}_{table['key']}_{f['key']}"}
                for f in table["fields"]
            },
        }
    return mapping


def _validate(client: TestClient, tenant_id: int, mapping, **extra) -> tuple[int, dict]:
    resp = client.post(
        f"/admin/api/v1/tenants/{tenant_id}/wecom-template/validate",
        json={"mapping": mapping, **extra},
    )
    return resp.status_code, resp.json()


def _takeover(client: TestClient, tenant_id: int, payload: dict, key: str | None = None):
    headers = {"Idempotency-Key": key} if key else {}
    return client.post(
        f"/admin/api/v1/tenants/{tenant_id}/wecom-template/takeover", json=payload, headers=headers,
    )


def _codes(entries: list[dict]) -> set[str]:
    return {e["code"] for e in entries}


# ---------------------------------------------------------------- template


def test_template_generation_covers_manifest_and_export(app, client, tmp_path):
    _login(client)
    published = _publish(client, write_pack(tmp_path / "pack"))
    tid = _create_tenant(client, "wc-tpl")["id"]

    tpl = _template(client, tid)
    assert tpl["platform"] == "wecom"
    assert tpl["template_type"] == "wecom_smart_sheet_import"
    assert tpl["pack"]["pack_id"] == "TEST" and tpl["pack"]["version"] == "1.0.0"
    assert tpl["pack"]["checksum"] == published["manifest_checksum"]
    assert tpl["service_managed"]["owner"] == "service"
    assert tpl["instructions"] and tpl["mapping_format"]["example"]["tables"]

    tables = {t["key"]: t for t in tpl["tables"]}
    base_keys = {spec.key for spec in BASE_TABLE_SPECS}
    assert base_keys.issubset(tables)
    assert all(tables[k]["kind"] == "base" and tables[k]["required"] is False for k in base_keys)
    assert tables["base_user"]["name"] == "base_user" and tables["base_user"]["label"]

    project = tables["test_project"]
    assert project["kind"] == "pack" and project["required"] is True
    assert project["name"] == platform_table_name("TEST", "test_project")
    assert project["label"] == "测试项目" and project["description"]
    pfields = {f["key"]: f for f in project["fields"]}
    assert list(pfields) == ["test_no", "title", "status", "owner"]
    assert pfields["test_no"]["label"] == "测试编号" and pfields["test_no"]["required"] is True
    assert pfields["test_no"]["unique"] is True and pfields["test_no"]["wecom_type"]
    assert pfields["status"]["type"] == "enum" and pfields["status"]["options"] == ["draft", "doing", "done"]
    assert pfields["owner"]["type"] == "user" and pfields["owner"]["description"]
    item = tables["test_item"]
    ifields = {f["key"]: f for f in item["fields"]}
    assert list(ifields) == ["item_no", "project_no", "kind"]
    assert ifields["project_no"]["type"] == "reference" and ifields["project_no"]["ref"] == "test_project.test_no"

    views = {v["key"]: v for v in tpl["views"]}
    forms = {f["key"]: f for f in tpl["forms"]}
    assert set(views) == {"F1", "F2"} and set(forms) == {"F1", "F2"}
    assert views["F1"]["table_key"] == "test_project" and views["F1"]["name"] == "新建项目"
    assert views["F1"]["fields"] == ["test_no", "title", "status", "owner"]
    assert forms["F1"]["action"] == "complete" and forms["F1"]["roles"] == ["R1"]
    assert forms["F1"]["requires_server_validation"] is True and forms["F2"]["table_key"] == "test_item"
    assert tpl["summary"]["tables"] == len(tpl["tables"])
    assert tpl["summary"]["pack_tables"] == 2 and tpl["summary"]["base_tables"] == len(BASE_TABLE_SPECS)
    assert tpl["summary"]["required_fields"] == 7
    assert tpl["summary"]["views"] == 2 and tpl["summary"]["forms"] == 2

    exported = client.get(f"/admin/api/v1/tenants/{tid}/wecom-template/export")
    assert exported.status_code == 200
    assert "attachment" in exported.headers["content-disposition"]
    assert exported.headers["content-disposition"].endswith('.json"')
    body = json.loads(exported.text)
    assert body["template_type"] == "wecom_smart_sheet_import" and body["tables"] == tpl["tables"]

    text_resp = client.get(
        f"/admin/api/v1/tenants/{tid}/wecom-template/export",
        params={"format": "txt", "pack_id": "TEST", "version": "1.0.0"},
    )
    assert text_resp.status_code == 200 and ".txt" in text_resp.headers["content-disposition"]
    for token in ("企业微信智能表格", "test_project", "测试编号", "test_item", "F1", "Idempotency-Key"):
        assert token in text_resp.text

    bad_fmt = client.get(f"/admin/api/v1/tenants/{tid}/wecom-template/export", params={"format": "xml"})
    assert bad_fmt.status_code == 422 and bad_fmt.json()["code"] == "VALIDATION_ERROR"

    ding = _create_tenant(client, "ding-tpl", platform="dingtalk")["id"]
    ding_resp = client.get(f"/admin/api/v1/tenants/{ding}/wecom-template")
    assert ding_resp.status_code == 422 and ding_resp.json()["code"] == "VALIDATION_ERROR"

    no_wecom_platforms = default_platforms()
    no_wecom_platforms.pop("wecom")
    _publish(client, write_pack(
        tmp_path / "nowecom", pack_id="NOWC", manifest_overrides={"platforms": no_wecom_platforms},
    ))
    incompat = client.get(
        f"/admin/api/v1/tenants/{tid}/wecom-template",
        params={"pack_id": "NOWC", "version": "1.0.0"},
    )
    assert incompat.status_code == 422 and incompat.json()["code"] == "PACK_INCOMPATIBLE"

    with TestClient(app) as anon:
        for method, url in (
            ("get", f"/admin/api/v1/tenants/{tid}/wecom-template"),
            ("get", f"/admin/api/v1/tenants/{tid}/wecom-template/export"),
        ):
            resp = getattr(anon, method)(url)
            assert resp.status_code == 401, resp.text
        for url in ("validate", "takeover"):
            resp = anon.post(f"/admin/api/v1/tenants/{tid}/wecom-template/{url}", json={})
            assert resp.status_code == 401, resp.text


# ---------------------------------------------------------------- validation


def test_validation_reports_missing_mismatch_duplicate_extra(client, tmp_path):
    _login(client)
    _publish(client, write_pack(tmp_path / "pack"))
    tid = _create_tenant(client, "wc-val")["id"]
    tpl = _template(client, tid)

    status, body = _validate(client, tid, _minimal_mapping(tpl))
    assert status == 200, body
    report = body["data"]
    assert report["dry_run"] is True and report["compatible"] is True
    assert report["blockers"] == [] and report["warnings"] == []
    assert report["coverage"]["tables"] == {
        "required": 2, "provided": 2, "optional": len(BASE_TABLE_SPECS), "optional_provided": 0,
    }
    assert report["coverage"]["fields"]["required"] == 7 and report["coverage"]["fields"]["provided"] == 7
    assert report["confirm_token"] and report["operation_id"] == report["preview_operation_id"]
    assert report["expires_at"] and len(report["mapping_hash"]) == 64
    assert report["pack"] == {
        "pack_id": "TEST", "version": "1.0.0", "name": "测试行业包",
        "checksum": tpl["pack"]["checksum"],
    }

    missing_table = {"tables": {"test_project": _minimal_mapping(tpl)["tables"]["test_project"]}}
    status, body = _validate(client, tid, missing_table)
    assert status == 200 and body["data"]["compatible"] is False
    assert body["data"]["confirm_token"] is None
    assert "TABLE_MISSING" in _codes(body["data"]["blockers"])

    missing_field = _full_mapping(tpl)
    del missing_field["tables"]["test_item"]["fields"]["kind"]
    status, body = _validate(client, tid, missing_field)
    assert status == 200 and body["data"]["compatible"] is False
    field_blockers = [b for b in body["data"]["blockers"] if b["code"] == "FIELD_MISSING"]
    assert field_blockers and field_blockers[0]["key"] == "kind"

    mismatched = _full_mapping(tpl)
    mismatched["tables"]["test_project"]["fields"]["title"]["label"] = "错误标题"
    mismatched["tables"]["test_project"]["fields"]["status"]["type"] = "integer"
    status, body = _validate(client, tid, mismatched)
    codes = _codes(body["data"]["blockers"])
    assert body["data"]["compatible"] is False
    assert {"FIELD_LABEL_MISMATCH", "FIELD_TYPE_MISMATCH"}.issubset(codes)

    normalized_ok = _full_mapping(tpl)
    normalized_ok["tables"]["test_project"]["fields"]["test_no"]["label"] = "  测试编号 "
    status, body = _validate(client, tid, normalized_ok)
    assert status == 200 and body["data"]["compatible"] is True

    dup_ids = _full_mapping(tpl)
    dup_ids["tables"]["test_item"]["table_id"] = dup_ids["tables"]["test_project"]["table_id"]
    dup_ids["tables"]["test_item"]["fields"]["kind"]["field_id"] = (
        dup_ids["tables"]["test_project"]["fields"]["title"]["field_id"]
    )
    status, body = _validate(client, tid, dup_ids)
    codes = _codes(body["data"]["blockers"])
    assert body["data"]["compatible"] is False
    assert {"DUPLICATE_TABLE_ID", "DUPLICATE_FIELD_ID"}.issubset(codes)

    extra = _full_mapping(tpl)
    extra["tables"]["ghost_table"] = {"table_id": "tbl_ghost", "fields": {}}
    extra["tables"]["test_item"]["fields"]["ghost_field"] = {"field_id": "fld_ghost"}
    extra["unknown_section"] = {}
    status, body = _validate(client, tid, extra)
    assert body["data"]["compatible"] is True and body["data"]["blockers"] == []
    assert {"TABLE_EXTRA", "FIELD_EXTRA", "UNKNOWN_SECTION"}.issubset(_codes(body["data"]["warnings"]))

    bad_view = _full_mapping(tpl)
    bad_view["views"]["F1"]["table_key"] = "test_item"
    bad_view["forms"]["F1"] = {"table_key": "test_project"}
    status, body = _validate(client, tid, bad_view)
    codes = _codes(body["data"]["blockers"])
    assert body["data"]["compatible"] is False
    assert {"VIEW_TABLE_MISMATCH", "FORM_ID_MISSING"}.issubset(codes)

    raw_json = json.dumps(_minimal_mapping(tpl))
    dup_key_json = '{"tables": ' + raw_json.split('"tables": ', 1)[1][:-1] + ', "tables": {}}'
    status, body = _validate(client, tid, dup_key_json)
    assert status == 200 and body["data"]["compatible"] is False
    assert "DUPLICATE_MAPPING_KEY" in _codes(body["data"]["blockers"])

    list_form = _full_mapping(tpl)
    list_form["tables"] = [
        {"table_key": key, **value} for key, value in list_form["tables"].items()
    ]
    status, body = _validate(client, tid, list_form)
    assert body["data"]["compatible"] is True, body["data"]["blockers"]

    for bad in ("", "{not-json", "[]"):
        status, body = _validate(client, tid, bad)
        assert status == 422 and body["code"] == "VALIDATION_ERROR"

    with app_session(client) as db:
        assert db.query(PackInstalledAsset).filter(PackInstalledAsset.tenant_id == tid).count() == 0
        assert db.query(TenantPackBinding).filter(TenantPackBinding.tenant_id == tid).count() == 0
        failed = (
            db.query(RuntimeAuditLog)
            .filter(RuntimeAuditLog.tenant_id == tid, RuntimeAuditLog.action == "tenant.wecom_template.validate")
            .filter(RuntimeAuditLog.result == "failed").all()
        )
        assert len(failed) >= 3


def app_session(client: TestClient):
    """Session factory bound to the app under test."""
    return client.app.state.session_factory()




def test_template_pack_selection_variants(client, tmp_path):
    _login(client)
    _publish(client, write_pack(tmp_path / "pack"))
    docs = default_docs()
    docs["forms"]["forms"] = docs["forms"]["forms"][:1]
    _publish(client, write_pack(tmp_path / "pack2", version="1.0.1", docs_overrides=docs))
    tid = _create_tenant(client, "wc-select")["id"]

    latest = _template(client, tid)
    assert latest["pack"]["version"] == "1.0.1" and len(latest["forms"]) == 1
    picked = client.get(
        f"/admin/api/v1/tenants/{tid}/wecom-template", params={"pack_id": "TEST", "version": "1.0.0"},
    )
    assert picked.status_code == 200 and picked.json()["data"]["pack"]["version"] == "1.0.0"
    assert len(picked.json()["data"]["forms"]) == 2

    _publish(client, write_pack(tmp_path / "alt", pack_id="ALT"))
    multi = client.get(f"/admin/api/v1/tenants/{tid}/wecom-template")
    assert multi.status_code == 422 and multi.json()["code"] == "VALIDATION_ERROR"
    available = multi.json()["data"]["available"]
    assert {"TEST@1.0.0", "TEST@1.0.1", "ALT@1.0.0"}.issubset(set(available))
    explicit = client.get(
        f"/admin/api/v1/tenants/{tid}/wecom-template", params={"pack_id": "ALT", "version": "1.0.0"},
    )
    assert explicit.status_code == 200 and explicit.json()["data"]["pack"]["pack_id"] == "ALT"
    missing = client.get(
        f"/admin/api/v1/tenants/{tid}/wecom-template", params={"pack_id": "TEST", "version": "9.9.9"},
    )
    assert missing.status_code == 404 and missing.json()["code"] == "PACK_NOT_FOUND"
