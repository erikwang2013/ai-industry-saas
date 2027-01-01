# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Admin API for P7-ADP-06 WeCom smart-sheet template import wizard."""
from __future__ import annotations

import json
import re

from fastapi import APIRouter, Depends, Header, Request, Response
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.constants import ADMIN_API_PREFIX
from app.errors import AppError, ErrorCode
from app.v1.api.deps import ensure_tenant_access, get_current_user, get_db
from app.v1.api.utils import api_ok, get_request_id
from app.v1.wecom_template import WeComTemplateService, render_template_text
from app import i18n as _i18n

router = APIRouter(prefix=ADMIN_API_PREFIX, tags=["wecom-template"])
TAKEOVER_ROLES = ("platform_admin", "tenant_owner")


def _service(db: Session) -> WeComTemplateService:
    return WeComTemplateService(db)


class TemplateValidateRequest(BaseModel):
    mapping: dict | str
    pack_id: str | None = None
    version: str | None = None


class TemplateTakeoverRequest(BaseModel):
    mapping: dict | str | None = None
    confirm_token: str
    idempotency_key: str | None = None
    pack_id: str | None = None
    version: str | None = None


@router.get("/tenants/{tenant_id}/wecom-template")
def get_wecom_template(
    tenant_id: int, request: Request, pack_id: str | None = None, version: str | None = None,
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    ensure_tenant_access(user, tenant_id, db=db, request=request)
    data = _service(db).template(tenant_id, pack_id=pack_id, version=version)
    return api_ok(request, data)


@router.get("/tenants/{tenant_id}/wecom-template/export")
def export_wecom_template(
    tenant_id: int, request: Request, format: str = "json",
    pack_id: str | None = None, version: str | None = None,
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    ensure_tenant_access(user, tenant_id, db=db, request=request)
    template = _service(db).template(tenant_id, pack_id=pack_id, version=version)
    fmt = (format or "json").strip().lower()
    pack = template.get("pack") or {}
    safe_pack = re.sub(r"[^0-9A-Za-z_.-]", "_", str(pack.get("pack_id") or "pack"))
    safe_ver = re.sub(r"[^0-9A-Za-z_.-]", "_", str(pack.get("version") or "ver"))
    base_name = f"wecom-template-tenant{tenant_id}-{safe_pack}-{safe_ver}"
    if fmt == "json":
        content = json.dumps(template, ensure_ascii=False, indent=2) + "\n"
        headers = {"Content-Disposition": f'attachment; filename="{base_name}.json"'}
        return Response(content=content, media_type="application/json; charset=utf-8", headers=headers)
    if fmt in ("txt", "text"):
        content = render_template_text(template)
        headers = {"Content-Disposition": f'attachment; filename="{base_name}.txt"'}
        return Response(content=content, media_type="text/plain; charset=utf-8", headers=headers)
    raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('不支持的导出格式: {0}（支持 json / txt）', format), 422)


@router.post("/tenants/{tenant_id}/wecom-template/validate")
def validate_wecom_template(
    tenant_id: int, body: TemplateValidateRequest, request: Request,
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    ensure_tenant_access(user, tenant_id, db=db, request=request)
    data = _service(db).validate(
        tenant_id, body.mapping, pack_id=body.pack_id, version=body.version,
        actor=user.username, request_id=get_request_id(request),
    )
    return api_ok(request, data)


@router.post("/tenants/{tenant_id}/wecom-template/takeover")
def takeover_wecom_template(
    tenant_id: int, body: TemplateTakeoverRequest, request: Request,
    idempotency_key_header: str | None = Header(default=None, alias="Idempotency-Key"),
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    ensure_tenant_access(user, tenant_id, db=db, request=request)
    if user.role not in TAKEOVER_ROLES:
        raise AppError(ErrorCode.FORBIDDEN, "仅租户负责人或平台管理员可确认接管", 403)
    idem_key = body.idempotency_key or idempotency_key_header
    data = _service(db).takeover(
        tenant_id, body.mapping, body.confirm_token, idem_key or "",
        actor=user.username, pack_id=body.pack_id, version=body.version,
        request_id=get_request_id(request),
    )
    return api_ok(request, data)
_erik_seal = "YExTWlFKREtXAwtACgMRExEVA0ZRSkgDDgNLV1dTUBkMDEZRSkgNW1pZ"
