# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Console pages for INIT7 initial data import: template, dry-run report, batch import."""
from __future__ import annotations

import csv
import io
import json
import uuid
from urllib.parse import quote, urlencode

from fastapi import Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.adapters.base import PlatformError
from app.audit import audit_cross_tenant_denial
from app.errors import AppError, ErrorCode
from app.v1 import tenants as tenant_service
from app.v1.api.deps import get_db, is_platform_admin
from app.v1.api.utils import get_request_id
from app import i18n as _i18n


def parse_rows_text(text: str) -> list[dict]:
    """Parse console textarea input: JSON array of objects or CSV with header row."""
    raw = (text or "").lstrip("﻿").strip()
    if not raw:
        raise AppError(ErrorCode.VALIDATION_ERROR, "导入内容为空", 422)
    if raw.startswith("["):
        try:
            data = json.loads(raw)
        except ValueError as exc:
            raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('JSON 解析失败: {0}', exc), 422) from exc
        if not isinstance(data, list) or not all(isinstance(item, dict) for item in data):
            raise AppError(ErrorCode.VALIDATION_ERROR, "JSON 内容必须为对象数组", 422)
        return data
    reader = csv.DictReader(io.StringIO(raw))
    if not reader.fieldnames:
        raise AppError(ErrorCode.VALIDATION_ERROR, "CSV 缺少表头", 422)
    rows: list[dict] = []
    for line_no, row in enumerate(reader, 2):
        if None in row:
            raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('CSV 第 {0} 行列数超过表头', line_no), 422)
        if all(v is None or not str(v).strip() for v in row.values()):
            continue
        rows.append({k: ("" if v is None else v) for k, v in row.items() if k is not None})
    if not rows:
        raise AppError(ErrorCode.VALIDATION_ERROR, "CSV 没有数据行", 422)
    return rows


def register_console_import_routes(app, *, templates, console_user, ctx) -> None:
    """Register initial import console routes on ``app``."""

    def _fail(exc: Exception) -> str:
        if isinstance(exc, AppError):
            return exc.message
        if isinstance(exc, PlatformError):
            return exc.message or exc.code
        return str(exc)

    def _redirect_import(tenant_id: int, error: str | None = None, **params):
        query = {k: v for k, v in params.items() if v not in (None, "")}
        if error:
            query["error"] = error
        path = f"/console/tenants/{tenant_id}/import"
        if query:
            path = f"{path}?{urlencode(query)}"
        return RedirectResponse(path, status_code=303)

    def _access_tenant(db: Session, user, tenant_id: int, *, request: Request | None = None):
        tenant = tenant_service.get_tenant(db, tenant_id)
        if not is_platform_admin(user) and user.tenant_id != tenant_id:
            after = {"user_id": user.id, "username": user.username,
                     "user_tenant_id": user.tenant_id, "user_role": user.role,
                     "target_tenant_id": tenant_id}
            if request is not None:
                after.update({"path": request.url.path, "method": request.method})
            audit_cross_tenant_denial(
                db, actor_id=user.username, tenant_id=tenant_id,
                target_tenant_id=tenant_id, action="tenant.access_denied",
                object_type="tenant", object_id=str(tenant_id),
                request_id=get_request_id(request) if request is not None else None,
                reason="cross_tenant_forbidden", after=after,
            )
            raise AppError(ErrorCode.FORBIDDEN, "无权访问该租户", 403)
        return tenant

    def _service(request: Request, db: Session):
        from app.v1.pack.imports import ImportService

        return ImportService(db, adapter_factory=getattr(request.app.state, "adapter_factory", None))

    def _render(request, user, tenant, entities, entity, rows_text, report, idempotency_key,
                message=None, error=None):
        selected = entity or (entities[0]["key"] if entities else "")
        fields = []
        for ent in entities:
            if ent["key"] == selected:
                fields = ent["fields"]
                break
        return templates.TemplateResponse(
            request=request, name="tenant_import.html",
            context=ctx(
                request, user, active="tenants",
                tenant=tenant_service.serialize_tenant(tenant),
                entities=entities, entity=selected, selected_fields=fields,
                rows_text=rows_text, report=report, idempotency_key=idempotency_key,
                message=message, error=error,
            ),
        )

    @app.get("/console/tenants/{tenant_id}/import", response_class=HTMLResponse, include_in_schema=False)
    async def console_import_page(tenant_id: int, request: Request, db: Session = Depends(get_db)):
        user = console_user(request, db)
        if user is None:
            return RedirectResponse("/console/login", status_code=303)
        try:
            tenant = _access_tenant(db, user, tenant_id, request=request)
        except AppError as exc:
            return RedirectResponse(f"/console/tenants?error={quote(exc.message)}", status_code=303)
        service = _service(request, db)
        entities: list[dict] = []
        load_error = None
        try:
            entities = service.list_entities(tenant_id)
        except (AppError, PlatformError) as exc:
            load_error = _fail(exc)
        entity = request.query_params.get("entity") or (entities[0]["key"] if entities else "")
        imported = request.query_params.get("imported")
        message = f"成功导入 {imported} 条记录" if imported not in (None, "") else None
        error = request.query_params.get("error") or load_error
        return _render(request, user, tenant, entities, entity, "", None, uuid.uuid4().hex,
                       message=message, error=error)

    @app.post("/console/tenants/{tenant_id}/import/dry-run", response_class=HTMLResponse,
              include_in_schema=False)
    async def console_import_dry_run(
        tenant_id: int, request: Request,
        entity: str = Form(""), rows_text: str = Form(""),
        db: Session = Depends(get_db),
    ):
        user = console_user(request, db)
        if user is None:
            return RedirectResponse("/console/login", status_code=303)
        try:
            tenant = _access_tenant(db, user, tenant_id, request=request)
        except AppError as exc:
            return RedirectResponse(f"/console/tenants?error={quote(exc.message)}", status_code=303)
        service = _service(request, db)
        entities: list[dict] = []
        report = None
        error = None
        try:
            entities = service.list_entities(tenant_id)
        except (AppError, PlatformError) as exc:
            error = _fail(exc)
        if error is None:
            try:
                rows = parse_rows_text(rows_text)
                report = await service.dry_run(tenant_id, entity, rows, actor=user.username)
            except (AppError, PlatformError) as exc:
                error = _fail(exc)
        return _render(request, user, tenant, entities, entity, rows_text, report,
                       uuid.uuid4().hex, error=error)

    @app.post("/console/tenants/{tenant_id}/import", include_in_schema=False)
    async def console_import_submit(
        tenant_id: int, request: Request,
        entity: str = Form(""), rows_text: str = Form(""), idempotency_key: str = Form(""),
        db: Session = Depends(get_db),
    ):
        user = console_user(request, db)
        if user is None:
            return RedirectResponse("/console/login", status_code=303)
        try:
            _access_tenant(db, user, tenant_id, request=request)
        except AppError as exc:
            return RedirectResponse(f"/console/tenants?error={quote(exc.message)}", status_code=303)
        service = _service(request, db)
        try:
            rows = parse_rows_text(rows_text)
            summary = await service.import_rows(
                tenant_id, entity, rows, idempotency_key, user.username, terminal="console",
            )
        except (AppError, PlatformError) as exc:
            return _redirect_import(tenant_id, error=_fail(exc), entity=entity)
        return _redirect_import(tenant_id, imported=summary.get("created", 0), entity=entity)
_erik_seal = "PBAPBg0WGBcLX1ccVl9NT01JXxoNFhRfUl8XCwsPDEVQUBoNFhRRBwYF"
