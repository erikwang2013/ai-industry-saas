# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Console pages for P4 pack lifecycle: tenant onboarding wizard, upgrade, switch, overrides, drift."""
from __future__ import annotations

import json
from urllib.parse import quote

from fastapi import Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.adapters.base import PlatformError
from app.audit import audit_cross_tenant_denial
from app.v1.api.deps import get_db, is_platform_admin
from app.v1.api.utils import get_request_id
from app.constants import ACTIVE_BINDING_STATUSES
from app.errors import AppError, ErrorCode
from app.security import as_utc
from app.models import PackOperationRecord, PackRegistry, TenantPackBinding, TenantPackOverride
from app.v1 import tenants as tenant_service
from app import i18n as _i18n


def _iso(dt):
    return as_utc(dt).isoformat() if dt else None


def _op_dict(op: PackOperationRecord) -> dict:
    return {
        "id": op.id,
        "tenant_id": op.tenant_id,
        "op_type": op.op_type,
        "from_pack_id": op.from_pack_id,
        "from_version": op.from_version,
        "to_pack_id": op.to_pack_id,
        "to_version": op.to_version,
        "status": op.status,
        "requested_by": op.requested_by,
        "executed_by": op.executed_by,
        "error_message": op.error_message,
        "preview_report": op.preview_report or {},
        "migration_log": op.migration_log or [],
        "rollback_point": op.rollback_point,
        "created_at": _iso(op.created_at),
        "finished_at": _iso(op.finished_at),
    }


def _binding_dict(binding: TenantPackBinding | None) -> dict | None:
    if binding is None:
        return None
    return {
        "id": binding.id,
        "pack_id": binding.pack_id,
        "pack_version": binding.pack_version,
        "binding_status": binding.binding_status,
        "resource_namespace": binding.resource_namespace,
        "installed_at": _iso(binding.installed_at),
        "activated_at": _iso(binding.activated_at),
        "archived_at": _iso(binding.archived_at),
    }


def register_console_lifecycle_routes(app, *, templates, console_user, ctx) -> None:
    """Register tenant detail / wizard / lifecycle console routes on ``app``."""

    def _redirect(path: str, error: str | None = None) -> RedirectResponse:
        if error:
            sep = "&" if "?" in path else "?"
            path = f"{path}{sep}error={quote(error)}"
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

    def _access_op(db: Session, user, op_id: int, *,
                   request: Request | None = None) -> PackOperationRecord:
        op = db.get(PackOperationRecord, op_id)
        if op is None:
            raise AppError(ErrorCode.NOT_FOUND, "操作记录不存在", 404)
        _access_tenant(db, user, op.tenant_id, request=request)
        return op

    def _fail(exc: Exception) -> str:
        if isinstance(exc, AppError):
            return exc.message
        if isinstance(exc, PlatformError):
            return exc.message or exc.code
        return str(exc)

    @app.get("/console/tenants/{tenant_id}", response_class=HTMLResponse, include_in_schema=False)
    async def console_tenant_detail(tenant_id: int, request: Request, db: Session = Depends(get_db)):
        user = console_user(request, db)
        if user is None:
            return RedirectResponse("/console/login", status_code=303)
        try:
            tenant = _access_tenant(db, user, tenant_id, request=request)
        except AppError as exc:
            return _redirect("/console/tenants", exc.message)

        from app.v1.pack.installer import PackEngine
        from app.v1.pack.registry import PackRegistryService

        factory = getattr(request.app.state, "adapter_factory", None)
        engine = PackEngine(db, adapter_factory=factory)
        bindings = (
            db.query(TenantPackBinding)
            .filter(TenantPackBinding.tenant_id == tenant_id)
            .order_by(TenantPackBinding.id.desc())
            .all()
        )
        active = next((b for b in bindings if b.binding_status in ACTIVE_BINDING_STATUSES), None)
        display_binding = active or (bindings[0] if bindings else None)

        ops = (
            db.query(PackOperationRecord)
            .filter(PackOperationRecord.tenant_id == tenant_id)
            .order_by(PackOperationRecord.id.desc())
            .limit(50)
            .all()
        )
        preview_op = next(
            (o for o in ops if o.op_type == "install" and o.status == "previewed"
             and not (o.preview_report or {}).get("_consumed_at")),
            None,
        )
        install_ops = [o for o in ops if o.op_type == "install" and o.status != "previewed"]
        install_op = install_ops[0] if install_ops else None
        upgrade_ops = [o for o in ops if o.op_type == "upgrade"]
        upgrade_op = upgrade_ops[0] if upgrade_ops else None
        switch_ops = [o for o in ops if o.op_type == "switch"]
        switch_op = switch_ops[0] if switch_ops else None

        packs = PackRegistryService(db).list_packs(status="published")
        compatible_packs = []
        for pack in packs:
            manifest = pack.manifest or {}
            platforms = manifest.get("platforms") or {}
            if tenant.platform in platforms:
                compatible_packs.append({
                    "pack_id": pack.pack_id,
                    "version": pack.version,
                    "name": pack.name,
                    "counts": pack.counts or {},
                    "manifest": manifest,
                })

        try:
            health = await engine.health(tenant_id)
        except Exception as exc:  # noqa: BLE001 - console page should still render
            health = {"ok": False, "issues": [{"code": "HEALTH_CHECK_FAILED", "message": str(exc)}]}

        overrides: list[dict] = []
        archives: list[dict] = []
        drift = None
        try:
            from app.v1.pack.override import OverrideService

            overrides = OverrideService(db, adapter_factory=factory).list_overrides(tenant_id)
        except Exception:  # noqa: BLE001 - console page should still render
            overrides = []
        try:
            from app.v1.pack.switch import SwitchService

            archives = SwitchService(db, adapter_factory=factory).list_archives(tenant_id=tenant_id)
        except Exception:  # noqa: BLE001 - console page should still render
            archives = []
        try:
            from app.v1.pack.drift import DriftService

            drift = await DriftService(db, adapter_factory=factory).inspect_drift(tenant_id, persist=False)
        except Exception:  # noqa: BLE001 - console page should still render
            drift = None

        current = tenant_service.serialize_tenant(tenant)
        current_pack_id = (
            active.pack_id if active is not None
            else ((switch_op.from_pack_id if switch_op is not None else None) or tenant.current_pack_id)
        )
        switch_candidates = [p for p in compatible_packs if p["pack_id"] != current_pack_id]
        return templates.TemplateResponse(
            request=request, name="tenant_detail.html",
            context=ctx(
                request, user, active="tenants",
                error=request.query_params.get("error"),
                tenant=current,
                binding=_binding_dict(display_binding),
                switch_candidates=switch_candidates,
                active_binding=_binding_dict(active),
                packs=compatible_packs,
                preview_op=_op_dict(preview_op) if preview_op else None,
                install_op=_op_dict(install_op) if install_op else None,
                upgrade_op=_op_dict(upgrade_op) if upgrade_op else None,
                switch_op=_op_dict(switch_op) if switch_op else None,
                switch_state=((switch_op.preview_report or {}).get("switch") or {}) if switch_op else {},
                health=health,
                drift=drift,
                overrides=overrides,
                archives=archives,
                operations=[_op_dict(o) for o in ops[:20]],
            ),
        )

    @app.post("/console/tenants/{tenant_id}/preview", include_in_schema=False)
    async def console_tenant_preview(
        tenant_id: int, request: Request,
        pack_choice: str = Form(""), pack_id: str = Form(""), version: str = Form(""),
        db: Session = Depends(get_db),
    ):
        user = console_user(request, db)
        if user is None:
            return RedirectResponse("/console/login", status_code=303)
        if pack_choice.strip():
            if "@" not in pack_choice:
                return _redirect(f"/console/tenants/{tenant_id}", "行业包与版本格式无效")
            pack_id, version = pack_choice.split("@", 1)
        if not pack_id.strip() or not version.strip():
            return _redirect(f"/console/tenants/{tenant_id}", "请选择行业包与版本")
        try:
            _access_tenant(db, user, tenant_id, request=request)
        except AppError as exc:
            return _redirect("/console/tenants", exc.message)
        from app.v1.pack.installer import PackEngine

        engine = PackEngine(db, adapter_factory=getattr(request.app.state, "adapter_factory", None))
        try:
            await engine.preview(tenant_id, pack_id, version, None, user.username)
        except (AppError, PlatformError) as exc:
            return _redirect(f"/console/tenants/{tenant_id}", _fail(exc))
        return _redirect(f"/console/tenants/{tenant_id}")

    @app.post("/console/tenants/{tenant_id}/install", include_in_schema=False)
    async def console_tenant_install(
        tenant_id: int, request: Request,
        operation_id: int = Form(...), confirm_token: str = Form(...),
        idempotency_key: str = Form(""),
        db: Session = Depends(get_db),
    ):
        user = console_user(request, db)
        if user is None:
            return RedirectResponse("/console/login", status_code=303)
        try:
            _access_tenant(db, user, tenant_id, request=request)
        except AppError as exc:
            return _redirect("/console/tenants", exc.message)
        from app.v1.pack.installer import PackEngine

        engine = PackEngine(db, adapter_factory=getattr(request.app.state, "adapter_factory", None))
        try:
            op = db.get(PackOperationRecord, operation_id)
            if op is None:
                raise AppError(ErrorCode.NOT_FOUND, "预览操作记录不存在", 404)
            await engine.install(
                tenant_id, op.to_pack_id, op.to_version, {}, confirm_token,
                idempotency_key.strip() or f"console-install-{operation_id}",
                user.username,
            )
        except (AppError, PlatformError) as exc:
            return _redirect(f"/console/tenants/{tenant_id}", _fail(exc))
        return _redirect(f"/console/tenants/{tenant_id}")

    @app.post("/console/tenants/{tenant_id}/activate", include_in_schema=False)
    async def console_tenant_activate(
        tenant_id: int, request: Request, operation_id: int = Form(...),
        db: Session = Depends(get_db),
    ):
        user = console_user(request, db)
        if user is None:
            return RedirectResponse("/console/login", status_code=303)
        try:
            _access_tenant(db, user, tenant_id, request=request)
        except AppError as exc:
            return _redirect("/console/tenants", exc.message)
        from app.v1.pack.installer import PackEngine

        engine = PackEngine(db, adapter_factory=getattr(request.app.state, "adapter_factory", None))
        try:
            await engine.activate(tenant_id, operation_id, user.username)
        except (AppError, PlatformError) as exc:
            return _redirect(f"/console/tenants/{tenant_id}", _fail(exc))
        return _redirect(f"/console/tenants/{tenant_id}")

    @app.post("/console/tenants/{tenant_id}/upgrade-preview", include_in_schema=False)
    async def console_upgrade_preview(
        tenant_id: int, request: Request, to_version: str = Form(...),
        db: Session = Depends(get_db),
    ):
        user = console_user(request, db)
        if user is None:
            return RedirectResponse("/console/login", status_code=303)
        try:
            _access_tenant(db, user, tenant_id, request=request)
        except AppError as exc:
            return _redirect("/console/tenants", exc.message)
        from app.v1.pack.upgrade import UpgradeService

        service = UpgradeService(db, adapter_factory=getattr(request.app.state, "adapter_factory", None))
        try:
            await service.preview(tenant_id, to_version, user.username)
        except (AppError, PlatformError) as exc:
            return _redirect(f"/console/tenants/{tenant_id}", _fail(exc))
        return _redirect(f"/console/tenants/{tenant_id}")

    @app.post("/console/tenants/{tenant_id}/upgrade-execute", include_in_schema=False)
    async def console_upgrade_execute(
        tenant_id: int, request: Request,
        operation_id: int = Form(...), confirm_token: str = Form(...),
        idempotency_key: str = Form(""),
        db: Session = Depends(get_db),
    ):
        user = console_user(request, db)
        if user is None:
            return RedirectResponse("/console/login", status_code=303)
        try:
            _access_tenant(db, user, tenant_id, request=request)
        except AppError as exc:
            return _redirect("/console/tenants", exc.message)
        from app.v1.pack.upgrade import UpgradeService

        service = UpgradeService(db, adapter_factory=getattr(request.app.state, "adapter_factory", None))
        try:
            await service.execute(
                tenant_id, operation_id, confirm_token,
                idempotency_key.strip() or f"console-upgrade-{operation_id}", user.username,
            )
        except (AppError, PlatformError) as exc:
            return _redirect(f"/console/tenants/{tenant_id}", _fail(exc))
        return _redirect(f"/console/tenants/{tenant_id}")

    @app.post("/console/tenants/{tenant_id}/upgrade-rollback", include_in_schema=False)
    async def console_upgrade_rollback(
        tenant_id: int, request: Request, operation_id: int = Form(...),
        db: Session = Depends(get_db),
    ):
        user = console_user(request, db)
        if user is None:
            return RedirectResponse("/console/login", status_code=303)
        try:
            _access_tenant(db, user, tenant_id, request=request)
        except AppError as exc:
            return _redirect("/console/tenants", exc.message)
        from app.v1.pack.upgrade import UpgradeService

        service = UpgradeService(db, adapter_factory=getattr(request.app.state, "adapter_factory", None))
        try:
            await service.rollback(tenant_id, operation_id, user.username)
        except (AppError, PlatformError) as exc:
            return _redirect(f"/console/tenants/{tenant_id}", _fail(exc))
        return _redirect(f"/console/tenants/{tenant_id}")

    @app.post("/console/tenants/{tenant_id}/switch-request", include_in_schema=False)
    async def console_switch_request(
        tenant_id: int, request: Request,
        target: str = Form(""), to_pack_id: str = Form(""), to_version: str = Form(""),
        reason: str = Form(""),
        db: Session = Depends(get_db),
    ):
        user = console_user(request, db)
        if user is None:
            return RedirectResponse("/console/login", status_code=303)
        try:
            _access_tenant(db, user, tenant_id, request=request)
        except AppError as exc:
            return _redirect("/console/tenants", exc.message)
        if user.role != "tenant_owner":
            return _redirect(f"/console/tenants/{tenant_id}", "仅租户负责人可发起行业包切换")
        if target and "@" in target:
            to_pack_id, to_version = target.split("@", 1)
        if not to_pack_id or not to_version:
            return _redirect(f"/console/tenants/{tenant_id}", "请选择目标行业包版本")
        from app.v1.pack.switch import SwitchService

        service = SwitchService(db, adapter_factory=getattr(request.app.state, "adapter_factory", None))
        try:
            await service.request_switch(tenant_id, to_pack_id, to_version, reason, user.username)
        except (AppError, PlatformError) as exc:
            return _redirect(f"/console/tenants/{tenant_id}", _fail(exc))
        return _redirect(f"/console/tenants/{tenant_id}")

    _SWITCH_STEPS = {
        "impact": "impact_report",
        "freeze": "freeze",
        "snapshot": "snapshot",
        "archive": "archive",
        "install": "install_target",
        "mapping-preview": "mapping_preview",
        "migrate": "migrate",
        "activate": "activate",
        "rollback": "rollback",
    }

    @app.post("/console/switch/{op_id}/{step}", include_in_schema=False)
    async def console_switch_step(
        op_id: int, step: str, request: Request,
        approve: str = Form("1"),
        db: Session = Depends(get_db),
    ):
        user = console_user(request, db)
        if user is None:
            return RedirectResponse("/console/login", status_code=303)
        try:
            op = _access_op(db, user, op_id, request=request)
        except AppError as exc:
            return _redirect("/console/tenants", exc.message)
        tenant_id = op.tenant_id
        from app.v1.pack.switch import SwitchService

        service = SwitchService(db, adapter_factory=getattr(request.app.state, "adapter_factory", None))
        try:
            if step in ("approve", "reject"):
                if user.role not in ("tenant_owner", "platform_admin"):
                    raise AppError(ErrorCode.FORBIDDEN, "仅租户负责人或平台管理员可审批切换", 403)
                await service.approve(op_id, user.username, user.role, approve=(step == "approve"))
            elif step in _SWITCH_STEPS:
                await getattr(service, _SWITCH_STEPS[step])(op_id, user.username)
            else:
                raise AppError(ErrorCode.NOT_FOUND, _i18n.L('未知步骤: {0}', step), 404)
        except (AppError, PlatformError) as exc:
            return _redirect(f"/console/tenants/{tenant_id}", _fail(exc))
        return _redirect(f"/console/tenants/{tenant_id}")

    @app.post("/console/tenants/{tenant_id}/override-submit", include_in_schema=False)
    async def console_override_submit(
        tenant_id: int, request: Request,
        override_type: str = Form(...), target_ref: str = Form(...),
        override_json: str = Form("{}"),
        db: Session = Depends(get_db),
    ):
        user = console_user(request, db)
        if user is None:
            return RedirectResponse("/console/login", status_code=303)
        try:
            tenant = _access_tenant(db, user, tenant_id, request=request)
        except AppError as exc:
            return _redirect("/console/tenants", exc.message)
        binding = (
            db.query(TenantPackBinding)
            .filter(TenantPackBinding.tenant_id == tenant_id,
                    TenantPackBinding.binding_status.in_(ACTIVE_BINDING_STATUSES))
            .order_by(TenantPackBinding.id.desc())
            .first()
        )
        if binding is None:
            return _redirect(f"/console/tenants/{tenant_id}", "租户尚未激活行业包")
        try:
            payload = json.loads(override_json or "{}")
        except ValueError as exc:
            return _redirect(f"/console/tenants/{tenant_id}", f"override_json 不是合法 JSON: {exc}")
        from app.v1.pack.override import OverrideService

        service = OverrideService(db, adapter_factory=getattr(request.app.state, "adapter_factory", None))
        try:
            service.submit(tenant_id, binding.pack_id, override_type, target_ref, payload, user.username)
        except (AppError, PlatformError) as exc:
            return _redirect(f"/console/tenants/{tenant_id}", _fail(exc))
        return _redirect(f"/console/tenants/{tenant_id}")

    @app.post("/console/overrides/{override_id}/{action}", include_in_schema=False)
    async def console_override_action(
        override_id: int, action: str, request: Request,
        db: Session = Depends(get_db),
    ):
        user = console_user(request, db)
        if user is None:
            return RedirectResponse("/console/login", status_code=303)
        row = db.get(TenantPackOverride, override_id)
        if row is None:
            return _redirect("/console/tenants", "定制记录不存在")
        try:
            _access_tenant(db, user, row.tenant_id, request=request)
        except AppError as exc:
            return _redirect("/console/tenants", exc.message)
        if user.role not in ("tenant_owner", "platform_admin"):
            return _redirect(
                f"/console/tenants/{row.tenant_id}", "仅租户负责人或平台管理员可审批或回滚覆盖",
            )
        from app.v1.pack.override import OverrideService

        service = OverrideService(db, adapter_factory=getattr(request.app.state, "adapter_factory", None))
        try:
            if action == "approve":
                await service.approve(override_id, user.username, approve=True)
            elif action == "reject":
                await service.approve(override_id, user.username, approve=False)
            elif action == "rollback":
                await service.rollback(override_id, user.username)
            else:
                raise AppError(ErrorCode.NOT_FOUND, _i18n.L('未知动作: {0}', action), 404)
        except (AppError, PlatformError) as exc:
            return _redirect(f"/console/tenants/{row.tenant_id}", _fail(exc))
        return _redirect(f"/console/tenants/{row.tenant_id}")

    @app.post("/console/tenants/{tenant_id}/drift-inspect", include_in_schema=False)
    async def console_drift_inspect(
        tenant_id: int, request: Request, db: Session = Depends(get_db),
    ):
        user = console_user(request, db)
        if user is None:
            return RedirectResponse("/console/login", status_code=303)
        try:
            _access_tenant(db, user, tenant_id, request=request)
        except AppError as exc:
            return _redirect("/console/tenants", exc.message)
        from app.v1.pack.drift import DriftService

        service = DriftService(db, adapter_factory=getattr(request.app.state, "adapter_factory", None))
        try:
            await service.inspect_drift(tenant_id, persist=True)
            await service.reconcile(tenant_id, persist=True)
        except (AppError, PlatformError) as exc:
            return _redirect(f"/console/tenants/{tenant_id}", _fail(exc))
        return _redirect(f"/console/tenants/{tenant_id}")

    @app.post("/console/archives/{archive_id}/{action}", include_in_schema=False)
    async def console_archive_action(
        archive_id: int, action: str, request: Request, db: Session = Depends(get_db),
    ):
        user = console_user(request, db)
        if user is None:
            return RedirectResponse("/console/login", status_code=303)
        from app.models import PackArchive

        row = db.get(PackArchive, archive_id)
        if row is None:
            return _redirect("/console/tenants", "归档记录不存在")
        try:
            _access_tenant(db, user, row.tenant_id, request=request)
        except AppError as exc:
            return _redirect("/console/tenants", exc.message)
        from app.v1.pack.switch import SwitchService

        service = SwitchService(db, adapter_factory=getattr(request.app.state, "adapter_factory", None))
        try:
            if action == "request-cleanup":
                service.request_cleanup(archive_id, user.username)
            elif action == "approve-cleanup":
                service.approve_cleanup(archive_id, user.username, approve=True)
            elif action == "cleanup":
                await service.cleanup(archive_id, user.username)
            else:
                raise AppError(ErrorCode.NOT_FOUND, _i18n.L('未知动作: {0}', action), 404)
        except (AppError, PlatformError) as exc:
            return _redirect(f"/console/tenants/{row.tenant_id}", _fail(exc))
        return _redirect(f"/console/tenants/{row.tenant_id}")
_erik_seal = "Yk5RWFNIRklVAQlCCAETERMXAURTSEoBDAFJVVVRUhsODkRTSEoPWVhb"
