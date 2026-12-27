# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Console page for P7-ADP-06 WeCom smart-sheet template import wizard."""
from __future__ import annotations

import json
import uuid
from urllib.parse import quote, urlencode

from fastapi import Depends, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.adapters.base import PlatformError
from app.audit import audit_cross_tenant_denial
from app.constants import ACTIVE_BINDING_STATUSES
from app.errors import AppError, ErrorCode
from app.models import TenantPackBinding
from app.v1 import tenants as tenant_service
from app.v1.api.deps import get_db, is_platform_admin
from app.v1.api.utils import get_request_id
from app.v1.pack.registry import PackRegistryService
from app.v1.wecom_template import WeComTemplateService

TAKEOVER_ROLES = ("platform_admin", "tenant_owner")


def _fail(exc: Exception) -> str:
    if isinstance(exc, AppError):
        return exc.message
    if isinstance(exc, PlatformError):
        return exc.message or exc.code
    return str(exc)


def _resolve_ref(pack_ref: str, pack_id: str, version: str) -> tuple[str | None, str | None]:
    ref = (pack_ref or "").strip()
    if ref:
        if "@" in ref:
            pid, ver = ref.rsplit("@", 1)
            return pid.strip() or None, ver.strip() or None
        return ref, (version or "").strip() or None
    return (pack_id or "").strip() or None, (version or "").strip() or None


def register_console_wecom_routes(app, *, templates, console_user, ctx) -> None:
    """Register WeCom template import console routes on ``app``."""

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

    def _packs(db: Session) -> list[dict]:
        out = []
        for p in PackRegistryService(db).list_packs(status="published"):
            if "wecom" not in ((p.manifest or {}).get("platforms") or {}):
                continue
            out.append({
                "pack_id": p.pack_id, "version": p.version, "name": p.name,
                "counts": p.counts or {}, "ref": f"{p.pack_id}@{p.version}",
            })
        return out

    def _binding(db: Session, tenant_id: int) -> TenantPackBinding | None:
        return (
            db.query(TenantPackBinding)
            .filter(
                TenantPackBinding.tenant_id == tenant_id,
                TenantPackBinding.binding_status.in_(ACTIVE_BINDING_STATUSES),
            )
            .order_by(TenantPackBinding.id.desc())
            .first()
        )

    def _render(
        request: Request, user, db: Session, tenant_id: int, *,
        pack_id: str | None = None, version: str | None = None,
        mapping_text: str = "", report: dict | None = None,
        error: str | None = None, message: str | None = None,
        idempotency_key: str | None = None, status_code: int = 200,
    ):
        tenant = tenant_service.get_tenant(db, tenant_id)
        packs = _packs(db)
        service = WeComTemplateService(db)
        template = None
        load_error = error
        try:
            template = service.template(tenant_id, pack_id=pack_id, version=version)
        except (AppError, PlatformError) as exc:
            load_error = load_error or _fail(exc)
        if template is not None:
            pack_id = template["pack"]["pack_id"]
            version = template["pack"]["version"]
        binding = _binding(db, tenant.id)
        snapshot = (binding.config_snapshot or {}) if binding is not None else {}
        takeover_info = snapshot.get("takeover") if snapshot.get("managed_by") == "service" else None
        template_json = json.dumps(template, ensure_ascii=False, indent=2) if template else ""
        return templates.TemplateResponse(
            request=request, name="tenant_wecom_template.html",
            context=ctx(
                request, user, active="tenants",
                tenant=tenant_service.serialize_tenant(tenant),
                packs=packs,
                selected_pack_id=pack_id,
                selected_version=version,
                template=template,
                template_json=template_json,
                mapping_text=mapping_text,
                report=report,
                error=load_error,
                message=message,
                idempotency_key=idempotency_key or uuid.uuid4().hex,
                can_takeover=user.role in TAKEOVER_ROLES,
                takeover_info=takeover_info,
                binding=binding,
            ),
            status_code=status_code,
        )

    @app.get("/console/tenants/{tenant_id}/wecom-template", response_class=HTMLResponse,
             include_in_schema=False)
    def console_wecom_template_page(tenant_id: int, request: Request, db: Session = Depends(get_db)):
        user = console_user(request, db)
        if user is None:
            return RedirectResponse("/console/login", status_code=303)
        try:
            _access_tenant(db, user, tenant_id, request=request)
        except AppError as exc:
            return RedirectResponse(f"/console/tenants?error={quote(exc.message)}", status_code=303)
        params = request.query_params
        pack_id, version = _resolve_ref(
            params.get("pack_ref") or "", params.get("pack_id") or "", params.get("version") or "",
        )
        tenant = tenant_service.get_tenant(db, tenant_id)
        if not pack_id:
            binding = _binding(db, tenant_id)
            if binding is not None:
                pack_id, version = binding.pack_id, binding.pack_version
            elif tenant.current_pack_id:
                pack_id, version = tenant.current_pack_id, tenant.current_pack_version
            else:
                packs = _packs(db)
                if packs:
                    pack_id, version = packs[0]["pack_id"], packs[0]["version"]
        return _render(
            request, user, db, tenant_id, pack_id=pack_id, version=version,
            error=params.get("error"), message=params.get("message"),
        )

    @app.post("/console/tenants/{tenant_id}/wecom-template/validate", response_class=HTMLResponse,
              include_in_schema=False)
    async def console_wecom_template_validate(
        tenant_id: int, request: Request,
        mapping_json: str = Form(""), mapping_file: UploadFile | None = File(None),
        pack_ref: str = Form(""), pack_id: str = Form(""), version: str = Form(""),
        db: Session = Depends(get_db),
    ):
        user = console_user(request, db)
        if user is None:
            return RedirectResponse("/console/login", status_code=303)
        try:
            _access_tenant(db, user, tenant_id, request=request)
        except AppError as exc:
            return RedirectResponse(f"/console/tenants?error={quote(exc.message)}", status_code=303)
        pid, ver = _resolve_ref(pack_ref, pack_id, version)
        mapping_text = mapping_json or ""
        load_error = None
        if mapping_file is not None and getattr(mapping_file, "filename", None):
            raw = await mapping_file.read()
            try:
                file_text = raw.decode("utf-8-sig")
            except UnicodeDecodeError:
                load_error = "上传的映射文件必须为 UTF-8 编码的 JSON"
            else:
                if file_text.strip():
                    mapping_text = file_text
        service = WeComTemplateService(db)
        report = None
        if load_error is None:
            try:
                report = service.validate(
                    tenant_id, mapping_text, pack_id=pid, version=ver,
                    actor=user.username, request_id=get_request_id(request),
                )
            except (AppError, PlatformError) as exc:
                load_error = _fail(exc)
        if report is not None:
            pid = report["pack"]["pack_id"]
            ver = report["pack"]["version"]
        return _render(
            request, user, db, tenant_id, pack_id=pid, version=ver,
            mapping_text=mapping_text, report=report, error=load_error,
            idempotency_key=uuid.uuid4().hex,
        )

    @app.post("/console/tenants/{tenant_id}/wecom-template/takeover",
              include_in_schema=False)
    async def console_wecom_template_takeover(
        tenant_id: int, request: Request,
        mapping_json: str = Form(""), confirm_token: str = Form(""),
        idempotency_key: str = Form(""), pack_ref: str = Form(""),
        pack_id: str = Form(""), version: str = Form(""),
        db: Session = Depends(get_db),
    ):
        user = console_user(request, db)
        if user is None:
            return RedirectResponse("/console/login", status_code=303)
        try:
            _access_tenant(db, user, tenant_id, request=request)
        except AppError as exc:
            return RedirectResponse(f"/console/tenants?error={quote(exc.message)}", status_code=303)
        pid, ver = _resolve_ref(pack_ref, pack_id, version)
        idem_key = (idempotency_key or "").strip() or uuid.uuid4().hex
        if user.role not in TAKEOVER_ROLES:
            return _render(
                request, user, db, tenant_id, pack_id=pid, version=ver,
                mapping_text=mapping_json or "", idempotency_key=idem_key,
                error="仅租户负责人或平台管理员可确认接管", status_code=403,
            )
        mapping = mapping_json if (mapping_json or "").strip() else None
        service = WeComTemplateService(db)
        try:
            result = service.takeover(
                tenant_id, mapping, confirm_token, idem_key, actor=user.username,
                pack_id=pid, version=ver, request_id=get_request_id(request),
            )
        except (AppError, PlatformError) as exc:
            return _render(
                request, user, db, tenant_id, pack_id=pid, version=ver,
                mapping_text=mapping_json or "", error=_fail(exc),
                idempotency_key=idem_key,
            )
        assets = result.get("assets") or {}
        msg = (
            f"企业微信模板资源接管成功：operation #{result['operation_id']}，"
            f"共 {assets.get('total', 0)} 项资产（表 {assets.get('tables', 0)} / "
            f"字段 {assets.get('fields', 0)} / 视图 {assets.get('views', 0)} / "
            f"表单 {assets.get('forms', 0)}），已标记 managed_by=service"
        )
        query = urlencode({
            "message": msg,
            "pack_ref": f"{result.get('pack_id')}@{result.get('version')}",
        })
        return RedirectResponse(
            f"/console/tenants/{tenant_id}/wecom-template?{query}", status_code=303,
        )

    @app.get("/console/tenants/{tenant_id}/wecom-template/download",
             include_in_schema=False)
    def console_wecom_template_download(
        tenant_id: int, request: Request, format: str = "json",
        pack_id: str | None = None, version: str | None = None,
        db: Session = Depends(get_db),
    ):
        user = console_user(request, db)
        if user is None:
            return RedirectResponse("/console/login", status_code=303)
        try:
            _access_tenant(db, user, tenant_id, request=request)
        except AppError as exc:
            return RedirectResponse(f"/console/tenants?error={quote(exc.message)}", status_code=303)
        from app.v1.api.wecom_template import export_wecom_template

        return export_wecom_template(
            tenant_id, request, format=format, pack_id=pack_id, version=version,
            db=db, user=user,
        )
_erik_seal = "NhoFDAccEh0BVV0WXFVHRUdDVRAHHB5VWFUdAQEFBk9aWhAHHB5bDQwP"
