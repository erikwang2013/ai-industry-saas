# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Hosted form API + HTML fallback routes (design 03 §6.3-6.5).

Mounted separately from app/main.py; wire with ``app.include_router(forms.router)``.
The platform callback route (/api/v1/platform/{platform}/callback) belongs to the
workflow-services module and is intentionally not implemented here.
"""
from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Body, Depends, File, Form, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, ConfigDict
from sqlalchemy.orm import Session

from app.v1.api.deps import get_db, get_settings_from_app
from app.v1.api.utils import api_ok, get_request_id
from app.audit import audit_action
from app.constants import API_PREFIX
from app.db import SessionLocal
from app.errors import AppError, ErrorCode
from app.v1.flow.records import IdempotencyGuard
from app.v1.flow.write_gate import DbIdempotencyGuard, MAX_ATTACHMENT_BYTES
from app.v1.hosted_forms import HostedFormService, verify_form_token
from app.v1.hosted_security import claim_form_nonce

router = APIRouter(tags=["hosted-forms"])
TEMPLATES_DIR = Path(__file__).resolve().parents[2] / "console_templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))


# ---------------------------------------------------------------------------
# Dependencies / auth helpers
# ---------------------------------------------------------------------------

def _service(request: Request, db: Session = Depends(get_db)) -> HostedFormService:
    settings = get_settings_from_app(request)
    state = request.app.state
    guard = getattr(state, "hosted_idempotency", None)
    if guard is None:
        guard = DbIdempotencyGuard(getattr(state, "session_factory", None))
        state.hosted_idempotency = guard
    return HostedFormService(
        db,
        adapter_factory=getattr(state, "adapter_factory", None),
        secret=settings.secret_key,
        upload_root=getattr(state, "upload_root", None),
        idempotency=guard,
        public_base_url=settings.client_api_base_url,
    )


def _idempotent_completed(service: HostedFormService, user: dict[str, Any],
                          scope: str, idem: str | None) -> bool:
    if not idem:
        return False
    guard = getattr(service, "idempotency", None)
    if guard is None or not hasattr(guard, "is_completed"):
        return False
    user_id = user.get("user_id") or "anonymous"
    scoped = f"{user.get('tenant_id')}:{user_id}:{scope}:{idem}"
    return bool(guard.is_completed(scoped))


def _api_token(request: Request, *, body_token: str | None = None,
               query_token: str | None = None) -> str:
    header = request.headers.get("X-Form-Token")
    if header and header.strip():
        return header.strip()
    auth = request.headers.get("Authorization") or ""
    if auth.lower().startswith("bearer "):
        value = auth[7:].strip()
        if value:
            return value
    if body_token and str(body_token).strip():
        return str(body_token).strip()
    if query_token and str(query_token).strip():
        return str(query_token).strip()
    raise AppError(ErrorCode.UNAUTHORIZED, "缺少表单令牌", 401, headers={"WWW-Authenticate": "Bearer"})


def _int_or_none(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _session_for_request(request: Request) -> Session:
    factory = getattr(request.app.state, "session_factory", None) or SessionLocal
    return factory()


def _hosted_audit(
    request: Request,
    *,
    action: str,
    object_type: str,
    object_id: Any,
    tenant_id: Any,
    actor_id: Any,
    reason: str,
    after: dict[str, Any] | None = None,
    db: Session | None = None,
    result: str = "denied",
) -> None:
    own = db is None
    if own:
        db = _session_for_request(request)
    try:
        payload = dict(after or {})
        payload.setdefault("path", request.url.path)
        payload.setdefault("method", request.method)
        audit_action(
            db,
            actor=str(actor_id or "unknown"),
            actor_type="hosted_user",
            action=action,
            object_type=object_type,
            object_id=None if object_id is None else str(object_id),
            tenant_id=_int_or_none(tenant_id),
            result=result,
            reason=reason,
            after=payload,
            request_id=get_request_id(request),
        )
        db.commit()
    finally:
        if own:
            db.close()


def _verify_token(request: Request, token: str, *, db: Session | None = None) -> dict[str, Any]:
    settings = get_settings_from_app(request)
    own = db is None
    if own:
        db = _session_for_request(request)
    try:
        return verify_form_token(settings.secret_key, token, db=db,
                                 request_id=get_request_id(request))
    finally:
        if own:
            db.close()


def _api_user(request: Request, *, body_token: str | None = None,
              query_token: str | None = None) -> dict[str, Any]:
    token = _api_token(request, body_token=body_token, query_token=query_token)
    return _verify_token(request, token)


def _page_token(request: Request) -> str | None:
    header = request.headers.get("X-Form-Token")
    if header and header.strip():
        return header.strip()
    auth = request.headers.get("Authorization") or ""
    if auth.lower().startswith("bearer "):
        value = auth[7:].strip()
        if value:
            return value
    query = request.query_params.get("token")
    return query.strip() if query and query.strip() else None


def _page_user(request: Request, tenant_code: str, form_code: str | None = None
               ) -> tuple[str, dict[str, Any]]:
    token = _page_token(request)
    if not token:
        raise AppError(ErrorCode.UNAUTHORIZED, "缺少表单令牌", 401)
    user = _verify_token(request, token)
    if str(user.get("tenant_code") or "") != str(tenant_code):
        _hosted_audit(
            request, action="tenant.access_denied", object_type="tenant",
            object_id=tenant_code, tenant_id=user.get("tenant_id"),
            actor_id=user.get("user_id"), reason="tenant_mismatch",
            after={"token_tenant_code": user.get("tenant_code"),
                   "requested_tenant_code": tenant_code, "form_code": form_code,
                   "user_id": user.get("user_id"), "jti": user.get("jti")},
        )
        raise AppError(ErrorCode.FORBIDDEN, "表单令牌与租户不匹配", 403)
    if form_code and user.get("form_code") and str(user["form_code"]) != form_code:
        raise AppError(ErrorCode.FORBIDDEN, "表单令牌与表单不匹配", 403)
    return token, user


def _tenant_code(user: Mapping[str, Any], provided: str | None, *,
                 request: Request | None = None) -> str:
    token_code = user.get("tenant_code")
    if provided and token_code and str(provided) != str(token_code):
        if request is not None:
            _hosted_audit(
                request, action="tenant.access_denied", object_type="tenant",
                object_id=provided, tenant_id=user.get("tenant_id"),
                actor_id=user.get("user_id"), reason="tenant_mismatch",
                after={"token_tenant_code": token_code, "requested_tenant_code": provided,
                       "user_id": user.get("user_id"), "jti": user.get("jti")},
            )
        raise AppError(ErrorCode.FORBIDDEN, "表单令牌与租户不匹配", 403)
    code = token_code or provided
    if not code:
        raise AppError(ErrorCode.VALIDATION_ERROR, "缺少租户编码 tenant_code", 422)
    return str(code)


def _idempotency_key(request: Request, body_key: str | None) -> str | None:
    # shortcut: missing key is tolerated (not deduped); require it at HTTP layer if clients must replay safely
    key = (body_key or request.headers.get("Idempotency-Key") or "").strip()
    return key or None


def _form_nonce(request: Request, body_nonce: str | None) -> str | None:
    nonce = (body_nonce or request.headers.get("X-Form-Nonce") or "").strip()
    if not nonce:
        return None
    if len(nonce) > 128:
        raise AppError(ErrorCode.VALIDATION_ERROR, "nonce 长度不能超过 128", 422,
                       {"errors": {"nonce": "max 128 chars"}})
    return nonce


class FormSubmitBody(BaseModel):
    model_config = ConfigDict(extra="allow")
    tenant_code: str | None = None
    record_id: str | None = None
    action: str | None = None
    data: dict[str, Any] | None = None
    fields: dict[str, Any] | None = None
    idempotency_key: str | None = None
    nonce: str | None = None


class FormActionBody(BaseModel):
    model_config = ConfigDict(extra="allow")
    tenant_code: str | None = None
    record_id: str | None = None
    data: dict[str, Any] | None = None
    fields: dict[str, Any] | None = None
    idempotency_key: str | None = None
    nonce: str | None = None


class FormDeleteBody(BaseModel):
    model_config = ConfigDict(extra="allow")
    tenant_code: str | None = None
    token: str | None = None
    confirm: bool = False
    mode: str = "soft"
    confirm_text: str | None = None
    status: str = "cancelled"
    reason: str | None = None
    idempotency_key: str | None = None
    nonce: str | None = None


def _body_fields(body: BaseModel) -> dict[str, Any]:
    data = getattr(body, "data", None)
    if data is not None:
        return dict(data)
    fields = getattr(body, "fields", None)
    if fields is not None:
        return dict(fields)
    return dict(getattr(body, "model_extra", None) or {})


# ---------------------------------------------------------------------------
# Hosted pages
# ---------------------------------------------------------------------------

@router.get("/f/{tenant_code}/{form_code}", response_class=HTMLResponse, include_in_schema=False)
async def hosted_form_page(
    tenant_code: str, form_code: str, request: Request,
    record_id: str | None = Query(default=None),
    service: HostedFormService = Depends(_service),
):
    token = None
    try:
        token, user = _page_user(request, tenant_code, form_code)
        schema = await service.get_schema(tenant_code, form_code, user, record_id=record_id,
                                          request_id=get_request_id(request))
    except AppError as exc:
        return templates.TemplateResponse(
            request=request, name="hosted_form.html",
            context={"request": request, "tenant_code": tenant_code, "form_code": form_code,
                     "token": token or "", "schema": None, "error": exc.message,
                     "api_base_url": get_settings_from_app(request).client_api_base_url},
            status_code=exc.status_code,
        )
    return templates.TemplateResponse(
        request=request, name="hosted_form.html",
        context={"request": request, "tenant_code": tenant_code, "form_code": form_code,
                 "token": token, "schema": schema, "error": None, "record_id": record_id,
                 "api_base_url": get_settings_from_app(request).client_api_base_url},
    )


@router.get("/dashboard/{tenant_code}/{dashboard_code}", response_class=HTMLResponse, include_in_schema=False)
async def hosted_dashboard_page(
    tenant_code: str, dashboard_code: str, request: Request,
    service: HostedFormService = Depends(_service),
):
    token = None
    try:
        token, user = _page_user(request, tenant_code)
        data = await service.get_dashboard_data(tenant_code, dashboard_code, user,
                                                request_id=get_request_id(request))
    except AppError as exc:
        return templates.TemplateResponse(
            request=request, name="hosted_dashboard.html",
            context={"request": request, "tenant_code": tenant_code, "dashboard_code": dashboard_code,
                     "data": None, "error": exc.message, "token": token or "",
                     "api_base_url": get_settings_from_app(request).client_api_base_url},
            status_code=exc.status_code,
        )
    return templates.TemplateResponse(
        request=request, name="hosted_dashboard.html",
        context={"request": request, "tenant_code": tenant_code, "dashboard_code": dashboard_code,
                 "data": data, "error": None, "token": token,
                 "api_base_url": get_settings_from_app(request).client_api_base_url},
    )


@router.get("/qa/{tenant_code}", response_class=HTMLResponse, include_in_schema=False)
async def hosted_qa_page(tenant_code: str, request: Request,
                         service: HostedFormService = Depends(_service)):
    token = _page_token(request)
    access = None
    error = None
    status_code = 200
    if token:
        try:
            _token, user = _page_user(request, tenant_code)
            access = await service.check_qa_access(tenant_code, user, request_id=get_request_id(request))
        except AppError as exc:
            error = exc.message
            status_code = exc.status_code
    message = error or "输入问题，由管理层 Agent 基于当前行业包数据回答；回答附主对象与记录依据。"
    return templates.TemplateResponse(
        request=request, name="hosted_qa.html",
        context={"request": request, "tenant_code": tenant_code, "token": token or "",
                 "access": access, "error": error, "message": message,
                 "api_base_url": get_settings_from_app(request).client_api_base_url},
        status_code=status_code,
    )


# ---------------------------------------------------------------------------
# Form APIs
# ---------------------------------------------------------------------------

@router.get(API_PREFIX + "/forms/{form_code}/schema")
async def form_schema(
    form_code: str, request: Request,
    tenant_code: str | None = Query(default=None),
    record_id: str | None = Query(default=None),
    service: HostedFormService = Depends(_service),
):
    user = _api_user(request)
    code = _tenant_code(user, tenant_code, request=request)
    schema = await service.get_schema(code, form_code, user, record_id=record_id,
                                      request_id=get_request_id(request))
    return api_ok(request, schema)


@router.post(API_PREFIX + "/forms/{form_code}/submit")
async def form_submit(
    form_code: str, request: Request, body: FormSubmitBody = Body(...),
    service: HostedFormService = Depends(_service),
):
    user = _api_user(request)
    code = _tenant_code(user, body.tenant_code, request=request)
    fields = _body_fields(body)
    idem = _idempotency_key(request, body.idempotency_key)
    nonce = _form_nonce(request, body.nonce)
    scope = f"{form_code}:{body.action}" if body.action else form_code
    if nonce and not _idempotent_completed(service, user, scope, idem):
        claim_form_nonce(
            service.db, tenant_id=user.get("tenant_id"), tenant_code=code,
            user_id=user.get("user_id"), nonce=nonce, jti=user.get("jti"),
            request_id=get_request_id(request),
        )
    if body.action:
        result = await service.perform_action(
            code, form_code, body.action, body.record_id, fields, user,
            request_id=get_request_id(request), idempotency_key=idem)
    else:
        result = await service.submit(
            code, form_code, fields, user, request_id=get_request_id(request),
            idempotency_key=idem, record_id=body.record_id)
    return api_ok(request, result)


@router.post(API_PREFIX + "/forms/{form_code}/actions/{action}")
async def form_action(
    form_code: str, action: str, request: Request, body: FormActionBody = Body(...),
    service: HostedFormService = Depends(_service),
):
    user = _api_user(request)
    code = _tenant_code(user, body.tenant_code, request=request)
    fields = _body_fields(body)
    idem = _idempotency_key(request, body.idempotency_key)
    nonce = _form_nonce(request, body.nonce)
    if nonce and not _idempotent_completed(service, user, f"{form_code}:{action}", idem):
        claim_form_nonce(
            service.db, tenant_id=user.get("tenant_id"), tenant_code=code,
            user_id=user.get("user_id"), nonce=nonce, jti=user.get("jti"),
            request_id=get_request_id(request),
        )
    result = await service.perform_action(
        code, form_code, action, body.record_id, fields, user,
        request_id=get_request_id(request),
        idempotency_key=idem)
    return api_ok(request, result)


@router.post(API_PREFIX + "/forms/{form_code}/records/{record_id}/delete")
async def form_delete_record(
    form_code: str, record_id: str, request: Request,
    body: FormDeleteBody = Body(...),
    service: HostedFormService = Depends(_service),
):
    """Delete a business record: soft delete by default; hard delete needs super role + confirm_text."""
    user = _api_user(request, body_token=body.token)
    code = _tenant_code(user, body.tenant_code, request=request)
    idem = _idempotency_key(request, body.idempotency_key)
    nonce = _form_nonce(request, body.nonce)
    if nonce and not _idempotent_completed(service, user, f"delete:{form_code}", idem):
        claim_form_nonce(
            service.db, tenant_id=user.get("tenant_id"), tenant_code=code,
            user_id=user.get("user_id"), nonce=nonce, jti=user.get("jti"),
            request_id=get_request_id(request),
        )
    result = await service.delete_record(
        code, form_code, record_id, user, confirm=body.confirm, mode=body.mode,
        confirm_text=body.confirm_text, status=body.status, reason=body.reason,
        request_id=get_request_id(request),
        idempotency_key=idem,
    )
    return api_ok(request, result)


# ---------------------------------------------------------------------------
# Attachments
# ---------------------------------------------------------------------------

@router.post(API_PREFIX + "/attachments")
async def upload_attachment(
    request: Request,
    file: UploadFile = File(...),
    tenant_code: str | None = Form(default=None),
    form_code: str | None = Form(default=None),
    business_type: str = Form(...),
    business_id: str = Form(...),
    field_code: str = Form(...),
    token: str | None = Form(default=None),
    service: HostedFormService = Depends(_service),
):
    user = _api_user(request, body_token=token)
    code = _tenant_code(user, tenant_code, request=request)
    content = await file.read(MAX_ATTACHMENT_BYTES + 1)
    if len(content) > MAX_ATTACHMENT_BYTES:
        raise AppError(ErrorCode.VALIDATION_ERROR, "附件大小超过 20MB 限制", 413,
                       {"errors": {"file": "max 20MB"}, "max_bytes": MAX_ATTACHMENT_BYTES})
    effective_form = form_code or user.get("form_code")
    meta = await service.create_attachment_meta(
        code, business_type, business_id, field_code, file.filename, content, user,
        mime=file.content_type, form_code=effective_form, request_id=get_request_id(request),
    )
    return api_ok(request, {k: v for k, v in meta.items() if k != "cloud_link"})


@router.get(API_PREFIX + "/attachments/{attachment_id}/download")
async def download_attachment(
    attachment_id: str, request: Request,
    tenant_code: str | None = Query(default=None),
    token: str | None = Query(default=None),
    service: HostedFormService = Depends(_service),
):
    user = _api_user(request, query_token=token)
    code = _tenant_code(user, tenant_code, request=request)
    info = await service.get_attachment_download(code, attachment_id, user,
                                                 request_id=get_request_id(request))
    return FileResponse(path=str(info["path"]), filename=info["filename"], media_type=info["mime"])


# ---------------------------------------------------------------------------
# Meta / lookup APIs
# ---------------------------------------------------------------------------

@router.get(API_PREFIX + "/lookup/{entity}")
async def lookup_entity(
    entity: str, request: Request,
    tenant_code: str | None = Query(default=None),
    q: str | None = Query(default=None),
    query: str | None = Query(default=None),
    field: str | None = Query(default=None),
    value: str | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=100),
    service: HostedFormService = Depends(_service),
):
    user = _api_user(request)
    code = _tenant_code(user, tenant_code, request=request)
    data = await service.lookup_entity(
        code, entity, user, field=field, value=value, query=query or q, limit=limit,
        request_id=get_request_id(request))
    return api_ok(request, data)


@router.get(API_PREFIX + "/meta/manifest")
async def manifest_meta(
    request: Request,
    tenant_code: str | None = Query(default=None),
    service: HostedFormService = Depends(_service),
):
    user = _api_user(request)
    code = _tenant_code(user, tenant_code, request=request)
    data = await service.get_manifest_meta(code, user, request_id=get_request_id(request))
    return api_ok(request, data)


@router.get(API_PREFIX + "/meta/dictionaries/{dict_code}")
async def dictionary_items(
    dict_code: str, request: Request,
    tenant_code: str | None = Query(default=None),
    service: HostedFormService = Depends(_service),
):
    user = _api_user(request)
    code = _tenant_code(user, tenant_code, request=request)
    data = await service.get_dictionary_items(code, dict_code, user, request_id=get_request_id(request))
    return api_ok(request, data)


@router.get(API_PREFIX + "/work-calendar")
async def work_calendar(
    request: Request,
    tenant_code: str | None = Query(default=None),
    start_date: str | None = Query(default=None),
    end_date: str | None = Query(default=None),
    limit: int = Query(default=200, ge=1, le=1000),
    service: HostedFormService = Depends(_service),
):
    user = _api_user(request)
    code = _tenant_code(user, tenant_code, request=request)
    data = await service.get_work_calendar(
        code, user, start_date=start_date, end_date=end_date, limit=limit,
        request_id=get_request_id(request))
    return api_ok(request, data)


@router.get(API_PREFIX + "/dashboards/{code}/data")
async def dashboard_data(
    code: str, request: Request,
    tenant_code: str | None = Query(default=None),
    service: HostedFormService = Depends(_service),
):
    user = _api_user(request)
    tenant = _tenant_code(user, tenant_code, request=request)
    data = await service.get_dashboard_data(tenant, code, user, request_id=get_request_id(request))
    return api_ok(request, data)
_erik_seal = "ZEhXXlVOQE9TBw9EDgcVFxURB0JVTkwHCgdPU1NXVB0ICEJVTkwJX15d"
