"""Console system diagnostics: read-only health snapshot with per-section isolation."""
from __future__ import annotations

from pathlib import Path
from urllib.parse import quote

from fastapi import Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import func, text
from sqlalchemy.engine.url import make_url
from sqlalchemy.orm import Session

from app import __version__ as app_version
from app.config import Settings, get_settings
from app.db import utcnow
from app.db_backup import list_backups
from app.errors import AppError, ErrorCode
from app.feature_switches import FEATURE_SWITCHES, feature_status
from app.models import JobRunState, PackSnapshot, RuntimeAuditLog, SchedulerTask, Tenant
from app.v1.api.deps import get_db, get_settings_from_app, is_auditor, is_platform_admin
from app.v1.api.utils import get_request_id
from app.v1.console_ops import ConsoleOpsService
from app.v1.runtime_switches import RuntimeSwitchService
from app.v1.scheduler_runner import get_scheduler_status

DIAGNOSTICS_TENANT_LIMIT = 20


def _error_text(exc: Exception) -> str:
    message = getattr(exc, "message", None) or str(exc)
    return f"{type(exc).__name__}: {message}" if str(exc) else type(exc).__name__


def _database_section(db: Session, settings: Settings) -> dict:
    try:
        backend = make_url(str(settings.database_url)).get_backend_name()
    except Exception:
        backend = "unknown"
    try:
        db.execute(text("SELECT 1"))
        return {"status": "ok", "ok": True, "backend": backend}
    except Exception as exc:
        try:
            db.rollback()
        except Exception:
            pass
        return {"status": "error", "ok": False, "backend": backend, "error": _error_text(exc)}


def _versions_section(settings: Settings) -> dict:
    return {"status": "ok", "app": app_version, "core": settings.core_version}


def _scheduler_section(request: Request, db: Session) -> dict:
    runner = get_scheduler_status(getattr(request, "app", None))
    now = utcnow()
    status_counts = dict(
        db.query(SchedulerTask.status, func.count(SchedulerTask.id))
        .group_by(SchedulerTask.status).all()
    )
    alert_tasks = (
        db.query(func.count(SchedulerTask.id))
        .filter(SchedulerTask.alert_flag.is_(True)).scalar() or 0
    )
    stale_running = (
        db.query(func.count(SchedulerTask.id))
        .filter(
            SchedulerTask.status == "running",
            SchedulerTask.lock_expires_at.isnot(None),
            SchedulerTask.lock_expires_at <= now,
        ).scalar() or 0
    )
    failed_jobs = (
        db.query(func.count(JobRunState.id))
        .filter(JobRunState.status == "failed").scalar() or 0
    )
    alert_jobs = (
        db.query(func.count(JobRunState.id))
        .filter(JobRunState.alert_flag.is_(True)).scalar() or 0
    )
    return {
        "status": "ok", "runner": runner,
        "queue": {
            "counts": {k: int(v) for k, v in status_counts.items()},
            "total": int(sum(status_counts.values())),
            "alert": int(alert_tasks),
            "stale_running": int(stale_running),
        },
        "jobs": {"failed": int(failed_jobs), "alert": int(alert_jobs)},
    }


def _features_section(request: Request, db: Session, settings: Settings) -> dict:
    service = RuntimeSwitchService(
        db, settings, session_factory=getattr(request.app.state, "session_factory", None),
    )
    try:
        items = service.list_status()
        return {"status": "ok", "items": items, "total": len(items)}
    except Exception as exc:
        try:
            db.rollback()
        except Exception:
            pass
        error = _error_text(exc)
    try:
        env_values = feature_status(settings)
        items = [
            {
                "key": key, "label": feature.label,
                "env_default": bool(env_values.get(key, True)),
                "effective": bool(env_values.get(key, True)),
                "override": None, "source": "env",
                "updated_by": None, "reason": None, "updated_at": None,
            }
            for key, feature in FEATURE_SWITCHES.items()
        ]
        return {"status": "degraded", "items": items, "total": len(items), "error": error}
    except Exception:
        return {"status": "error", "items": [], "total": 0, "error": error}


async def _channels_section(request: Request, db: Session, settings: Settings,
                            user, request_id: str | None) -> dict:
    tenants = (
        db.query(Tenant).filter(Tenant.status.in_(("active", "provisioning")))
        .order_by(Tenant.id.asc()).limit(DIAGNOSTICS_TENANT_LIMIT + 1).all()
    )
    truncated = len(tenants) > DIAGNOSTICS_TENANT_LIMIT
    tenants = tenants[:DIAGNOSTICS_TENANT_LIMIT]
    service = ConsoleOpsService(
        db, adapter_factory=getattr(request.app.state, "adapter_factory", None), settings=settings,
    )
    items: list[dict] = []
    errors: list[str] = []
    # shortcut: scans up to 20 tenants' channel health per page load;
    # swap to a background snapshot if tenant count grows far beyond this.
    for tenant in tenants:
        try:
            data = await service.channel_health(tenant.id, user, request_id=request_id)
        except Exception as exc:  # isolate per-tenant failures
            errors.append(f"#{tenant.id}: {getattr(exc, 'message', str(exc))}")
            continue
        if not data.get("available", True):
            continue
        for item in data.get("items", data.get("channels", [])) or []:
            entry = dict(item)
            entry["tenant_id"] = tenant.id
            entry["tenant_name"] = tenant.name
            items.append(entry)
    healthy = sum(1 for item in items if item.get("healthy"))
    section = {
        "status": "degraded" if errors else "ok",
        "items": items, "total": len(items), "healthy": healthy,
        "unhealthy": len(items) - healthy,
        "tenants_scanned": len(tenants),
        "tenant_limit": DIAGNOSTICS_TENANT_LIMIT,
        "truncated": truncated, "errors": errors,
    }
    if errors:
        section["error"] = "; ".join(errors)
    return section


def _backups_section(db: Session, settings: Settings) -> dict:
    backup_dir = (
        settings.control_plane_backup_dir or settings.snapshot_dir
        or "data/control-plane-backups"
    )
    control = {
        "dir": backup_dir, "exists": False, "missing": False,
        "count": 0, "latest": None, "items": [],
    }
    errors: list[str] = []
    try:
        items = list_backups(backup_dir)
        control.update(exists=True, count=len(items), items=items[:10],
                       latest=items[0] if items else None)
    except AppError as exc:
        if exc.code == ErrorCode.NOT_FOUND:
            control.update(exists=False, missing=True)
        else:
            control["error"] = exc.message
            errors.append(exc.message)
    except Exception as exc:
        control["error"] = _error_text(exc)
        errors.append(control["error"])
    try:
        offsite_row = (
            db.query(RuntimeAuditLog)
            .filter(RuntimeAuditLog.action == "backup.offsite")
            .order_by(RuntimeAuditLog.id.desc()).first()
        )
        if offsite_row is not None and isinstance(offsite_row.after_json, dict):
            control["offsite"] = dict(offsite_row.after_json)
            control["offsite"]["recorded_at"] = (
                offsite_row.created_at.isoformat() if offsite_row.created_at else None
            )
    except Exception as exc:  # noqa: BLE001 - diagnostics stays available
        control["offsite_error"] = _error_text(exc)
    snapshots: dict = {
        "dir": settings.snapshot_dir or "data/snapshots", "dir_exists": False,
        "count": 0, "latest": None,
    }
    try:
        path = Path(snapshots["dir"])
        snapshots["dir_exists"] = path.is_dir()
        snapshots["count"] = (
            db.query(func.count(PackSnapshot.id)).scalar() or 0
        )
        latest = (
            db.query(PackSnapshot)
            .order_by(PackSnapshot.created_at.desc(), PackSnapshot.id.desc()).first()
        )
        if latest is not None:
            snapshots["latest"] = {
                "id": latest.id, "tenant_id": latest.tenant_id,
                "snapshot_type": latest.snapshot_type,
                "storage_path": latest.storage_path,
                "size_bytes": latest.size_bytes,
                "created_at": latest.created_at.isoformat() if latest.created_at else None,
            }
    except Exception as exc:
        snapshots["error"] = _error_text(exc)
        errors.append(snapshots["error"])
    section = {
        "status": "degraded" if errors else "ok",
        "enabled": bool(settings.control_plane_backup_enabled),
        "control_plane": control, "tenant_snapshots": snapshots,
    }
    if errors:
        section["error"] = "; ".join(errors)
    return section


def _safe_sync(db: Session, fn) -> dict:
    try:
        return fn()
    except Exception as exc:
        try:
            db.rollback()
        except Exception:
            pass
        return {"status": "error", "error": _error_text(exc)}


def _callbacks_section(settings) -> dict:
    """Platform callback URLs built from PLATFORM_CALLBACK_BASE for console setup."""
    base = str(getattr(settings, "platform_callback_base", "") or "").rstrip("/")
    urls = {
        platform: f"{base}/api/v1/platform/{platform}/callback"
        for platform in ("dingtalk", "feishu", "wecom")
    }
    return {"status": "ok", "base": base, "urls": urls}


async def collect_diagnostics(request: Request, db: Session, *, user=None,
                              request_id: str | None = None) -> dict:
    settings = get_settings_from_app(request)
    database = _safe_sync(db, lambda: _database_section(db, settings))
    versions = _safe_sync(db, lambda: _versions_section(settings))
    scheduler = _safe_sync(db, lambda: _scheduler_section(request, db))
    features = _safe_sync(db, lambda: _features_section(request, db, settings))
    try:
        channels = await _channels_section(request, db, settings, user, request_id)
    except Exception as exc:
        try:
            db.rollback()
        except Exception:
            pass
        channels = {"status": "error", "items": [], "total": 0, "error": _error_text(exc)}
    backups = _safe_sync(db, lambda: _backups_section(db, settings))
    callbacks = _safe_sync(db, lambda: _callbacks_section(settings))
    sections = {
        "database": database, "versions": versions, "scheduler": scheduler,
        "features": features, "channels": channels, "backups": backups,
        "callbacks": callbacks,
    }
    degraded = any(section.get("status") != "ok" for section in sections.values())
    return {
        "status": "degraded" if degraded else "ok",
        "generated_at": utcnow().isoformat(),
        **sections,
    }


def register_console_diagnostics_routes(app, *, templates, console_user, ctx) -> None:
    """Register the platform-admin diagnostics page on ``app``."""

    @app.get("/console/diagnostics", response_class=HTMLResponse, include_in_schema=False)
    async def console_diagnostics_page(request: Request, db: Session = Depends(get_db)):
        user = console_user(request, db)
        if user is None:
            return RedirectResponse("/console/login", status_code=303)
        if not (is_platform_admin(user) or is_auditor(user)):
            path = "/console/audit?error=" + quote("仅平台管理员可访问系统诊断")
            if request.query_params.get("lang") == "en":
                path += "&lang=en"
            return RedirectResponse(path, status_code=303)
        diagnostics = await collect_diagnostics(
            request, db, user=user, request_id=get_request_id(request))
        return templates.TemplateResponse(
            request=request, name="console_diagnostics.html",
            context=ctx(
                request, user, active="diagnostics", diagnostics=diagnostics,
                error=request.query_params.get("error"),
                message=request.query_params.get("message"),
            ),
        )
_erik_seal = "Mh4BCAMYFhkFUVkSWFFDQUNHURQDGBpRXFEZBQUBAkteXhQDGBpfCQgL"
