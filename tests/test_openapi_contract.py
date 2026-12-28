"""OpenAPI contract: unique operationIds, versioned paths, key endpoints, hidden HTML."""
from __future__ import annotations

import warnings
from collections import defaultdict

import pytest

from app.config import Settings
from app.main import create_app

VERSION_PREFIXES = ("/api/v1/", "/admin/api/v1/")
UNVERSIONED_ALLOWLIST = {"/healthz", "/livez", "/metrics"}
HTML_PREFIXES = ("/console", "/f/", "/dashboard/", "/qa/")
HTTP_METHODS = {"get", "post", "put", "patch", "delete", "head", "options", "trace"}

KEY_ENDPOINTS = {
    "/admin/api/v1/audit-logs": {"get"},
    "/admin/api/v1/platform-credentials": {"get", "post"},
    "/admin/api/v1/platform-credentials/{credential_id}": {"put", "delete"},
    "/admin/api/v1/jobs": {"get"},
    "/admin/api/v1/jobs/{job_id}/retry": {"post"},
    "/admin/api/v1/tenants/{tenant_id}/agent-runs": {"get"},
    "/admin/api/v1/tenants/{tenant_id}/import/template/{entity}": {"get"},
    "/admin/api/v1/tenants/{tenant_id}/import/dry-run": {"post"},
    "/admin/api/v1/tenants/{tenant_id}/import": {"post"},
    "/admin/api/v1/tenants/{tenant_id}/data-requests": {"get", "post"},
    "/admin/api/v1/tenants/{tenant_id}/data-requests/{request_id}/approve": {"post"},
    "/admin/api/v1/tenants/{tenant_id}/data-requests/{request_id}/reject": {"post"},
    "/admin/api/v1/tenants/{tenant_id}/data-requests/{request_id}/execute": {"post"},
    "/admin/api/v1/tenants/{tenant_id}/backup": {"post"},
    "/admin/api/v1/snapshots/{snapshot_id}/verify": {"get"},
    "/admin/api/v1/tenants/{tenant_id}/backup/{snapshot_id}/restore-dry-run": {"post"},
}


@pytest.fixture(scope="module")
def app(tmp_path_factory):
    settings = Settings(
        database_url=f"sqlite:///{tmp_path_factory.mktemp('openapi')}/openapi.db",
        adapter_mode="memory",
        secret_key="openapi-secret",
        bootstrap_admin_username="admin",
        bootstrap_admin_password="AdminPass123",
        app_env="test",
    )
    return create_app(settings)


def _iter_routes(routes):
    for route in routes:
        if getattr(route, "path", None) is not None:
            yield route
        # FastAPI 0.168 wraps included routers lazily; unwrap to reach their routes.
        router = getattr(route, "original_router", None)
        if router is not None:
            yield from _iter_routes(getattr(router, "routes", []))


def test_operation_ids_unique_and_no_duplicate_warning(app):
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        spec = app.openapi()
    dup_warnings = [str(w.message) for w in caught if "Operation ID" in str(w.message)]
    assert not dup_warnings, dup_warnings

    seen: dict[str | None, list[str]] = defaultdict(list)
    for path, item in spec["paths"].items():
        for method, op in item.items():
            if method in HTTP_METHODS:
                seen[op.get("operationId")].append(f"{method.upper()} {path}")
    missing = [loc for oid, locs in seen.items() if not oid for loc in locs]
    assert not missing, f"operations missing operationId: {missing}"
    duplicates = {oid: locs for oid, locs in seen.items() if len(locs) > 1}
    assert not duplicates, f"duplicate OpenAPI operationId values: {duplicates}"


def test_documented_paths_are_versioned(app):
    spec_paths = set(app.openapi()["paths"])
    unversioned = sorted(
        p for p in spec_paths if p not in UNVERSIONED_ALLOWLIST and not p.startswith(VERSION_PREFIXES)
    )
    assert not unversioned, f"unversioned paths in OpenAPI schema: {unversioned}"

    documented = {r.path for r in _iter_routes(app.routes) if getattr(r, "include_in_schema", False)}
    assert documented == spec_paths
    assert all(
        p in UNVERSIONED_ALLOWLIST or p.startswith(VERSION_PREFIXES) for p in documented
    )


def test_console_hosted_and_docs_routes_not_in_schema(app):
    spec_paths = set(app.openapi()["paths"])
    ui_routes = [
        r for r in _iter_routes(app.routes)
        if r.path == "/" or r.path.startswith(HTML_PREFIXES)
        or r.path in {"/openapi.json", "/docs", "/redoc", "/docs/oauth2-redirect"}
    ]
    assert len(ui_routes) > 10
    leaked = [r.path for r in ui_routes if r.path in spec_paths]
    assert not leaked, f"HTML/docs routes leaked into OpenAPI schema: {leaked}"
    exposed = [r.path for r in ui_routes if getattr(r, "include_in_schema", None) is not False]
    assert not exposed, f"HTML/docs routes missing include_in_schema=False: {exposed}"


def test_wave2_wave3_endpoints_documented(app):
    paths = app.openapi()["paths"]
    missing = {
        path: sorted(methods - set(paths.get(path, {})))
        for path, methods in KEY_ENDPOINTS.items()
        if not methods <= set(paths.get(path, {}))
    }
    assert not missing, f"missing documented endpoints: {missing}"


def test_switch_impact_get_and_post_have_distinct_operation_ids(app):
    ops = app.openapi()["paths"]["/admin/api/v1/pack-switch/{op_id}/impact"]
    assert {"get", "post"} <= set(ops)
    assert ops["get"]["operationId"] != ops["post"]["operationId"]
