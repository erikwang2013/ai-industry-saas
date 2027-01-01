# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""FastAPI application factory, middleware, error handlers and console pages."""
from __future__ import annotations

import asyncio
import html
import logging
import time
import uuid
from contextlib import asynccontextmanager, suppress
from datetime import datetime
from pathlib import Path
from urllib.parse import quote, urlsplit

from fastapi import Depends, FastAPI, Form, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import text
from sqlalchemy.orm import Session
from sqlalchemy.exc import OperationalError, ProgrammingError
from starlette.exceptions import HTTPException as StarletteHTTPException

from app import __version__ as app_version
from app import obs_metrics
from app.adapters.base import PlatformError
from app.adapters.capabilities import seed_default_capabilities
from app.v1.api import admin, ai_governance as ai_governance_api, auth, billing as billing_api, console_admin as console_admin_api, console_ops as console_ops_api, customer_success as customer_success_api, llm_config as llm_config_api, pack_lifecycle, security as security_api, wecom_template as wecom_template_api
from app.v1.api.admin import serialize_pack
from app.v1.api.auth import begin_login, clear_session_cookie, set_session_cookie
from app.v1.api.deps import (
    get_db, get_settings_from_app, is_auditor, is_platform_admin, resolve_session_user,
)
from app.v1.api.utils import error_envelope, get_request_id
from app.client_ip import resolve_client_ip
from app.config import Settings, get_settings
from app.crypto import PayloadCryptoMiddleware
from app.ratelimit import RateLimiter
from app.v1.hosted_forms import HostedFormService
from app.v1.impersonation import IMPERSONATION_COOKIE, resolve_impersonation, stop_grant
from app.v1.console_lifecycle import register_console_lifecycle_routes
from app.v1.console_import import register_console_import_routes
from app.v1.console_admin import register_console_admin_routes
from app.v1.console_billing import register_console_billing_routes
from app.v1.console_customer_success import register_console_customer_success_routes
from app.v1.console_ops import register_console_ops_routes
from app.v1.console_tasks import register_console_tasks_routes
from app.v1.console_diagnostics import register_console_diagnostics_routes
from app.console_i18n import (lang_query, lang_switch_url, make_translator, normalize_lang,
                              translate)
from app.v1.console_wecom import register_console_wecom_routes
from app.v1.llm_config import register_console_llm_routes
from app.v1.billing import seed_default_plans
from app.v1.runtime_switches import bind_runtime_switches
from app.db import build_engine, init_db, make_session_factory, utcnow
from app.errors import AppError, ErrorCode
from app.i18n import resolve_request_lang
from app.metrics import render_metrics
from app.observability import configure_logging, parse_traceparent
from app.feature_switches import disabled_feature_for_request, feature_status
from app.models import (
    ConsoleSession, ConsoleUser, MfaChallenge, PackOperationRecord, PackRegistry, Tenant,
)
from app.security import as_utc, ensure_bootstrap_admin, hash_token
from app.v1.mfa import verify_login_challenge
from app.v1 import tenants as tenant_service
from app import i18n as _i18n

logger = logging.getLogger("ai-industry-saas")


def _record_http_error(request: Request, error_type: str, status: int, *,
                       unhandled: bool = False) -> None:
    """Count and log a structured error without bodies, headers or exception text."""
    request.state.error_recorded = True
    obs_metrics.record_error(error_type, status, unhandled=unhandled)
    rid = getattr(request.state, "request_id", None)
    trace_id = getattr(request.state, "trace_id", None)
    path = request.url.path
    logger.log(
        logging.ERROR if status >= 500 else logging.WARNING,
        "http_error method=%s path=%s status=%s error_type=%s request_id=%s trace_id=%s",
        request.method, path, status, error_type, rid, trace_id,
        extra={
            "event": "unhandled_error" if unhandled else "http_error",
            "request_id": rid, "trace_id": trace_id, "method": request.method,
            "path": path, "status": status, "error_type": str(error_type),
        },
    )


TEMPLATES_DIR = Path(__file__).parent / "console_templates"
ROLE_LABELS = {
    "platform_admin": "平台管理员",
    "tenant_owner": "租户负责人",
    "tenant_admin": "租户管理员",
    "auditor": "审计员",
}
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Content-Security-Policy": "frame-ancestors 'none'; object-src 'none'; base-uri 'self'",
}


def _security_headers(production: bool) -> dict[str, str]:
    headers = dict(SECURITY_HEADERS)
    if production:
        headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return headers


def _with_security_headers(headers: dict[str, str] | None, *, production: bool) -> dict[str, str]:
    merged = dict(headers or {})
    for key, value in _security_headers(production).items():
        merged.setdefault(key, value)
    return merged


def _same_origin_request(request: Request) -> bool:
    origin = request.headers.get("origin")
    referer = request.headers.get("referer")
    source = origin or referer
    if not source:
        return True  # non-browser clients / older clients rely on SameSite=Lax cookie
    expected = (request.headers.get("host") or request.url.netloc or "").strip().lower()
    parsed = urlsplit(source)
    if not parsed.netloc:
        return False
    return parsed.netloc.lower() == expected


def _iso(dt: datetime | None) -> str | None:
    return as_utc(dt).isoformat() if dt else None


def _serialize_operation(op: PackOperationRecord) -> dict:
    return {
        "id": op.id,
        "tenant_id": op.tenant_id,
        "op_type": op.op_type,
        "from_pack": f"{op.from_pack_id}@{op.from_version}" if op.from_pack_id else None,
        "to_pack": f"{op.to_pack_id}@{op.to_version}",
        "status": op.status,
        "requested_by": op.requested_by,
        "executed_by": op.executed_by,
        "error_message": op.error_message,
        "created_at": _iso(op.created_at),
        "finished_at": _iso(op.finished_at),
    }


def create_app(settings: Settings | None = None, adapter_factory=None) -> FastAPI:
    settings = settings or get_settings()
    settings.validate_production()
    configure_logging(settings.log_level, str(settings.log_format).lower() == "json")
    engine = build_engine(settings.database_url, settings=settings)
    session_factory = make_session_factory(engine)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        auto_init = settings.db_auto_init
        if auto_init is True or (auto_init is None and settings.app_env != "production"):
            init_db(engine)
        with session_factory() as db:
            try:
                seed_default_capabilities(db)
                seed_default_plans(db)
                ensure_bootstrap_admin(db, settings)
            except (ProgrammingError, OperationalError) as exc:
                # Helm built-in PostgreSQL runs migrations as a post-install hook,
                # so pods can start before the schema exists; readiness stays 503
                # until migrations finish instead of crash-looping.
                db.rollback()
                logger.warning("database schema not ready at startup (waiting for migrations): %s", exc)
        bind_runtime_switches(settings, session_factory)
        backup_task = None
        backup_active = bool(settings.backup_enabled and settings.backup_interval_seconds > 0)
        if backup_active or bool(settings.retention_enabled) or bool(settings.control_plane_backup_enabled):
            from app.v1.backup_runner import auto_backup_loop
            backup_task = asyncio.create_task(auto_backup_loop(_app))
        scheduler_task = None
        if settings.scheduler_enabled:
            from app.v1.scheduler_runner import auto_scheduler_loop
            scheduler_task = asyncio.create_task(auto_scheduler_loop(_app))
        if settings.app_env == "production" and not settings.snapshot_encryption_key:
            logger.warning("SNAPSHOT_ENCRYPTION_KEY is empty; backup snapshots are stored as plaintext JSON")
        try:
            yield
        finally:
            if scheduler_task is not None:
                scheduler_task.cancel()
                with suppress(asyncio.CancelledError):
                    await scheduler_task
            if backup_task is not None:
                backup_task.cancel()
                with suppress(asyncio.CancelledError):
                    await backup_task

    api_servers = [{"url": settings.client_api_base_url}] if settings.client_api_base_url else None
    app = FastAPI(
        title=settings.app_name, version=app_version, lifespan=lifespan,
        servers=api_servers,
    )
    app.state.settings = settings
    app.state.engine = engine
    app.state.session_factory = session_factory
    app.state.adapter_factory = adapter_factory
    app.state.snapshot_dir = settings.snapshot_dir or None
    app.state.validated_pack_dirs = {}
    app.state.metrics = {
        "http_requests_total": 0, "http_errors_total": 0, "http_server_errors_total": 0,
        "http_request_duration_seconds_sum": 0.0, "http_request_duration_seconds_count": 0,
    }
    app.state.scheduler_status = {
        "running": False,
        "loops": 0,
        "last_run_at": None,
        "last_finished_at": None,
        "last_error": None,
        "last_result": None,
        "interval_seconds": None,
    }
    app.state.rate_limiter = RateLimiter(settings.redis_url)
    from app.v1.flow.callback_security import configure_replay_guard
    configure_replay_guard(settings.redis_url)
    HostedFormService.configure_dashboard_cache(
        redis_url=settings.redis_url,
        ttl_jitter=settings.cache_ttl_jitter,
    )
    templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
    templates.env.globals["tr"] = translate
    templates.env.globals["lang_switch_url"] = lang_switch_url
    templates.env.globals["lang_query"] = lang_query

    @app.middleware("http")
    async def request_context(request: Request, call_next):
        started = time.perf_counter()
        # 链路标识贯穿日志/审计/错误封包；沿用上游 X-Request-ID，缺失时生成新值。
        rid = request.headers.get("X-Request-ID") or str(uuid.uuid4())
        trace_id = parse_traceparent(request.headers.get("traceparent")) or uuid.uuid4().hex
        request.state.request_id = rid
        request.state.trace_id = trace_id
        production = settings.app_env == "production"
        path = request.url.path
        # Console / Admin API 使用 Cookie 会话：拒绝跨站 Origin/Referer 的写请求（配合 SameSite=Lax）。
        if request.method.upper() in ("POST", "PUT", "PATCH", "DELETE") and path.startswith(
            ("/console", "/admin/api")
        ) and not _same_origin_request(request):
            app.state.metrics["http_requests_total"] += 1
            app.state.metrics["http_errors_total"] += 1
            _record_http_error(request, ErrorCode.CSRF_FAILED, 403)
            headers = _with_security_headers(
                {"X-Request-ID": rid, "X-Trace-ID": trace_id}, production=production,
            )
            if path.startswith("/admin/api"):
                return JSONResponse(
                    status_code=403,
                    content=error_envelope(ErrorCode.CSRF_FAILED, "跨站请求被拒绝", rid, lang=resolve_request_lang(request)),
                    headers=headers,
                )
            if resolve_request_lang(request) == "en":
                body = (
                    "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
                    "<title>403 · Cross-site request rejected</title></head>"
                    "<body style='font-family:sans-serif;padding:2rem;background:#f5f7fb;color:#1f2937'>"
                    "<h1>403</h1><p>Cross-site request rejected (CSRF_FAILED).</p>"
                    "<p><a href='/console/'>Back to console</a></p></body></html>"
                )
            else:
                body = (
                    "<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'>"
                    "<title>403 · 跨站请求被拒绝</title></head>"
                    "<body style='font-family:sans-serif;padding:2rem;background:#f5f7fb;color:#1f2937'>"
                    "<h1>403</h1><p>跨站请求被拒绝（CSRF_FAILED）。</p>"
                    "<p><a href='/console/'>返回管理后台</a></p></body></html>"
                )
            return HTMLResponse(body, status_code=403, headers=headers)
        # 入站防刷：普通 API 与登录接口使用独立固定窗口桶；探针/指标端点不参与限流。
        if settings.rate_limit_enabled and path not in ("/healthz", "/livez", "/metrics"):
            client = resolve_client_ip(request, settings)
            if (
                path.endswith("/auth/login") or path.endswith("/auth/mfa/verify")
                or path == "/console/login" or path == "/console/login/mfa"
            ):
                result = await asyncio.to_thread(
                    app.state.rate_limiter.check,
                    f"auth:{client}", settings.rate_limit_auth_requests,
                    settings.rate_limit_auth_window_seconds,
                )
            else:
                result = await asyncio.to_thread(
                    app.state.rate_limiter.check,
                    f"api:{client}", settings.rate_limit_requests,
                    settings.rate_limit_window_seconds,
                )
            if not result.allowed:
                app.state.metrics["http_requests_total"] += 1
                app.state.metrics["http_errors_total"] += 1
                _record_http_error(request, ErrorCode.RATE_LIMITED, 429)
                headers = _with_security_headers(
                    {"Retry-After": str(result.retry_after), "X-Request-ID": rid,
                     "X-Trace-ID": trace_id, "Cache-Control": "no-store"},
                    production=production,
                )
                if path.startswith(("/api/", "/admin/api/")):
                    return JSONResponse(
                        status_code=429,
                        content=error_envelope(ErrorCode.RATE_LIMITED, "请求过于频繁，请稍后再试", rid, lang=resolve_request_lang(request)),
                        headers=headers,
                    )
                lang = resolve_request_lang(request)
                text = ("Too many requests, please try again later." if lang == "en"
                        else "请求过于频繁，请稍后再试")
                html_body = (
                    f"<!doctype html><html lang='{('en' if lang == 'en' else 'zh-CN')}'><head><meta charset='utf-8'>"
                    f"<title>429 · {text}</title></head>"
                    "<body style='font-family:sans-serif;padding:2rem;background:#f5f7fb;color:#1f2937'>"
                    f"<h1>429</h1><p>{text}（RATE_LIMITED）。</p></body></html>"
                )
                return HTMLResponse(html_body, status_code=429, headers=headers)
        feature = disabled_feature_for_request(settings, request.method, path)
        if feature is not None:
            app.state.metrics["http_requests_total"] += 1
            app.state.metrics["http_errors_total"] += 1
            app.state.metrics["http_server_errors_total"] += 1
            _record_http_error(request, ErrorCode.FEATURE_DISABLED, 503)
            headers = _with_security_headers(
                {"X-Request-ID": rid, "X-Trace-ID": trace_id, "Retry-After": "60"},
                production=production,
            )
            if path.startswith(("/api/", "/admin/api/")):
                return JSONResponse(
                    status_code=503,
                    content=error_envelope(
                        ErrorCode.FEATURE_DISABLED,
                        _i18n.L('{0}已关停', feature.label),
                        rid,
                        {"feature": feature.key, "setting": feature.setting}, lang=resolve_request_lang(request)),
                    headers=headers,
                )
            if resolve_request_lang(request) == "en":
                body = (
                    "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
                    f"<title>503 · {html.escape(feature.key)} disabled</title></head>"
                    "<body style='font-family:sans-serif;padding:2rem;background:#f5f7fb;color:#1f2937'>"
                    f"<h1>503</h1><p>{html.escape(feature.key)} is disabled (FEATURE_DISABLED).</p>"
                    "<p><a href='/console/'>Back to console</a></p></body></html>"
                )
            else:
                body = (
                    "<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'>"
                    f"<title>503 · {html.escape(feature.label)}已关停</title></head>"
                    "<body style='font-family:sans-serif;padding:2rem;background:#f5f7fb;color:#1f2937'>"
                    f"<h1>503</h1><p>{html.escape(feature.label)}已关停（FEATURE_DISABLED）。</p>"
                    "<p><a href='/console/'>返回管理后台</a></p></body></html>"
                )
            return HTMLResponse(body, status_code=503, headers=headers)
        try:
            response = await call_next(request)
        except Exception:
            app.state.metrics["http_requests_total"] += 1
            app.state.metrics["http_errors_total"] += 1
            app.state.metrics["http_server_errors_total"] += 1
            raise
        duration = time.perf_counter() - started
        app.state.metrics["http_requests_total"] += 1
        app.state.metrics["http_request_duration_seconds_sum"] += duration
        app.state.metrics["http_request_duration_seconds_count"] += 1
        if response.status_code >= 400:
            app.state.metrics["http_errors_total"] += 1
            if response.status_code >= 500:
                app.state.metrics["http_server_errors_total"] += 1
            if not getattr(request.state, "error_recorded", False):
                _record_http_error(request, "http_status", response.status_code)
        if settings.log_requests:
            logger.info(
                "http_request method=%s path=%s status=%s duration_ms=%.2f trace_id=%s",
                request.method, path, response.status_code, duration * 1000.0, trace_id,
                extra={"event": "http_request", "request_id": rid, "trace_id": trace_id,
                       "method": request.method, "path": path, "status": response.status_code,
                       "duration_ms": round(duration * 1000.0, 2)},
            )
        response.headers["X-Request-ID"] = rid
        response.headers["X-Trace-ID"] = trace_id
        for key, value in _security_headers(production).items():
            if key not in response.headers:
                response.headers[key] = value
        if path.startswith(("/console", "/admin/api/", "/api/", "/f/", "/dashboard/", "/qa/", "/messages/")):
            response.headers.setdefault("Cache-Control", "no-store")
            response.headers.setdefault("Pragma", "no-cache")
        if path.startswith("/console"):
            query_lang = normalize_lang(request.query_params.get("lang"))
            if query_lang in ("en", "zh"):
                response.set_cookie(
                    "aiis_console_lang", query_lang, max_age=365 * 86400,
                    httponly=True, samesite="lax", secure=production, path="/",
                )
        return response

    # ------------------------------------------------------------ error handlers
    @app.exception_handler(AppError)
    async def app_error_handler(request: Request, exc: AppError):
        rid = get_request_id(request)
        _record_http_error(request, exc.code, exc.status_code)
        headers = {**exc.headers, "X-Request-ID": rid or ""}
        return JSONResponse(
            status_code=exc.status_code,
            content=error_envelope(exc.code, exc.message, rid, exc.details or None, lang=resolve_request_lang(request)),
            headers=headers,
        )

    @app.exception_handler(PlatformError)
    async def platform_error_handler(request: Request, exc: PlatformError):
        rid = get_request_id(request)
        code = exc.code if exc.code.startswith("PLATFORM_") else ErrorCode.PLATFORM_OPERATION_FAILED
        status = 502
        headers = {"X-Request-ID": rid or ""}
        if exc.code == "PLATFORM_RATE_LIMITED":
            status = 429
            retry_after = getattr(exc, "retry_after", None)
            headers["Retry-After"] = str(max(1, int(retry_after))) if retry_after else "5"
        elif exc.code == "PLATFORM_AUTH_FAILED":
            status = 401
        elif exc.code == "PLATFORM_CIRCUIT_OPEN":
            status = 503
            headers["Retry-After"] = "5"
        _record_http_error(request, code, status)
        return JSONResponse(
            status_code=status,
            content=error_envelope(code, exc.message or exc.code, rid, {"raw_status": exc.raw_status}, lang=resolve_request_lang(request)),
            headers=headers,
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(request: Request, exc: RequestValidationError):
        rid = get_request_id(request)
        _record_http_error(request, "RequestValidationError", 422)
        return JSONResponse(
            status_code=422,
            content=error_envelope(
                ErrorCode.VALIDATION_ERROR, "请求参数校验失败", rid,
                {"errors": jsonable_encoder(exc.errors())}, lang=resolve_request_lang(request)),
            headers={"X-Request-ID": rid or ""},
        )

    @app.exception_handler(StarletteHTTPException)
    async def http_exception_handler(request: Request, exc: StarletteHTTPException):
        rid = get_request_id(request)
        _record_http_error(request, "HTTPException", exc.status_code)
        headers = {**(exc.headers or {}), "X-Request-ID": rid or ""}
        path = request.url.path
        if path.startswith("/admin/api") or path.startswith("/api/"):
            code = ErrorCode.NOT_FOUND if exc.status_code == 404 else f"HTTP_{exc.status_code}"
            return JSONResponse(
                status_code=exc.status_code,
                content=error_envelope(code, str(exc.detail or code), rid, lang=resolve_request_lang(request)),
                headers=headers,
            )
        if resolve_request_lang(request) == "en":
            body = (
                "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
                f"<title>{exc.status_code}</title></head>"
                "<body style='font-family:sans-serif;padding:2rem;background:#f5f7fb;color:#1f2937'>"
                f"<h1>{exc.status_code}</h1><p>{html.escape(str(exc.detail or ''))}</p>"
                "<p><a href='/console/login'>Back to console</a></p></body></html>"
            )
        else:
            body = (
                "<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'>"
                f"<title>{exc.status_code}</title></head>"
                "<body style='font-family:sans-serif;padding:2rem;background:#f5f7fb;color:#1f2937'>"
                f"<h1>{exc.status_code}</h1><p>{html.escape(str(exc.detail or ''))}</p>"
                "<p><a href='/console/login'>返回管理后台</a></p></body></html>"
            )
        return HTMLResponse(body, status_code=exc.status_code, headers=headers)

    @app.exception_handler(Exception)
    async def unhandled_exception_handler(request: Request, exc: Exception):
        rid = get_request_id(request)
        trace_id = getattr(request.state, "trace_id", None)
        _record_http_error(request, type(exc).__name__, 500, unhandled=True)
        headers = {"X-Request-ID": rid or ""}
        if trace_id:
            headers["X-Trace-ID"] = trace_id
        return JSONResponse(
            status_code=500,
            content=error_envelope(ErrorCode.INTERNAL_ERROR, "服务器内部错误", rid, lang=resolve_request_lang(request)),
            headers=headers,
        )

    from app.v1.api.approvals import router as approvals_router
    from app.v1.api.callbacks import router as callbacks_router
    from app.v1.api.compliance import router as compliance_router
    from app.v1.api.forms import router as forms_router
    from app.v1.api.imports import router as imports_router
    from app.v1.api.messages import router as messages_router
    from app.v1.api.qa import router as qa_router

    app.include_router(auth.router)
    app.include_router(admin.router)
    app.include_router(pack_lifecycle.router)
    app.include_router(console_admin_api.router)
    app.include_router(security_api.router)
    app.include_router(console_ops_api.router)
    app.include_router(llm_config_api.router)
    app.include_router(wecom_template_api.router)
    app.include_router(billing_api.router)
    app.include_router(ai_governance_api.router)
    app.include_router(compliance_router)
    app.include_router(customer_success_api.router)
    app.include_router(imports_router)
    app.include_router(forms_router)
    app.include_router(messages_router)
    app.include_router(approvals_router)
    app.include_router(callbacks_router)
    app.include_router(qa_router)

    # ------------------------------------------------------------ console helpers
    def _console_user(request: Request, db: Session) -> ConsoleUser | None:
        s = get_settings_from_app(request)
        imp_token = request.cookies.get(IMPERSONATION_COOKIE)
        if imp_token:
            try:
                user, meta = resolve_impersonation(
                    db, imp_token, request_id=get_request_id(request),
                )
            except AppError:
                return None
            request.state.user_id = user.id
            request.state.impersonation = meta
            return user
        return resolve_session_user(db, s, request.cookies.get(s.session_cookie_name))

    def _console_lang(request: Request) -> str:
        return (normalize_lang(request.query_params.get("lang"))
                or normalize_lang(request.cookies.get("aiis_console_lang")))

    def _ctx(request: Request, user: ConsoleUser, **extra) -> dict:
        lang = normalize_lang(extra.pop("lang", _console_lang(request)))
        return {
            "request": request,
            "user": user,
            "lang": lang,
            "t": make_translator(lang),
            "role_label": translate(
                f"role.{user.role}", lang, default=ROLE_LABELS.get(user.role, user.role)),
            **extra,
        }

    def _auditor_denied(
        request: Request, user: ConsoleUser, message: str = "审计员为只读角色，无权访问该页面",
    ) -> RedirectResponse | None:
        if not is_auditor(user):
            return None
        path = "/console/audit?error=" + quote(message)
        if _console_lang(request) == "en":
            path += "&lang=en"
        return RedirectResponse(path, status_code=303)

    def _render_login(
        request: Request, *, error: str | None = None, status_code: int = 200,
        mfa: dict | None = None,
    ):
        lang = _console_lang(request)
        context = {
            "request": request, "error": error, "lang": lang,
            "t": make_translator(lang),
        }
        if mfa:
            context.update({
                "mfa_required": True,
                "challenge_token": mfa.get("challenge_token"),
                "username": mfa.get("username"),
                "expires_in": mfa.get("expires_in"),
            })
        return templates.TemplateResponse(
            request=request, name="login.html", context=context, status_code=status_code,
        )

    def _active_mfa_challenge_user(db: Session, raw_token: str) -> ConsoleUser | None:
        if not raw_token:
            return None
        row = (
            db.query(MfaChallenge)
            .filter(MfaChallenge.token_hash == hash_token(raw_token))
            .first()
        )
        if row is None or row.consumed_at is not None:
            return None
        if as_utc(row.expires_at) <= utcnow():
            return None
        if int(row.attempts or 0) >= int(row.max_attempts or 0):
            return None
        user = db.get(ConsoleUser, row.user_id)
        if user is None or user.status != "active" or not user.mfa_enabled:
            return None
        return user

    def _visible_tenants(db: Session, user: ConsoleUser):
        if is_platform_admin(user):
            return tenant_service.list_tenants(db)
        if user.tenant_id:
            return [tenant_service.get_tenant(db, user.tenant_id)]
        return []

    def _visible_operations(db: Session, user: ConsoleUser, limit: int = 100):
        query = db.query(PackOperationRecord)
        if not is_platform_admin(user):
            if user.tenant_id is None:
                return []
            query = query.filter(PackOperationRecord.tenant_id == user.tenant_id)
        return query.order_by(PackOperationRecord.id.desc()).limit(limit).all()

    def _list_pack_data(db: Session, user: ConsoleUser) -> list[dict]:
        from app.v1.pack.registry import PackRegistryService

        packs = PackRegistryService(db).list_packs()
        data = [serialize_pack(p) for p in packs]
        if not is_platform_admin(user):
            data = [p for p in data if p.get("status") == "published"]
        return data

    # ------------------------------------------------------------ health / metrics
    @app.get("/livez")
    def livez(request: Request):
        return JSONResponse({"status": "ok"}, headers={"X-Request-ID": get_request_id(request) or ""})

    @app.get("/healthz")
    def healthz(request: Request, db: Session = Depends(get_db)):
        from app.v1.scheduler_runner import get_scheduler_status

        s = get_settings_from_app(request)
        db_ok = True
        try:
            db.execute(text("SELECT 1"))
        except Exception:
            db_ok = False
        rid = get_request_id(request)
        scheduler = get_scheduler_status(request.app)
        payload = {
            "status": "ok" if db_ok else "degraded",
            "db": "ok" if db_ok else "error",
            "scheduler": {
                "mode": s.scheduler_mode,
                "status": "running" if scheduler.get("running") else "stopped",
                **scheduler,
            },
            "adapters": {
                "mode": s.adapter_mode,
                "factory": request.app.state.adapter_factory is not None,
            },
            "version": app_version,
            "core_version": s.core_version,
            "features": feature_status(s),
            "request_id": rid,
        }
        return JSONResponse(
            payload, status_code=200 if db_ok else 503,
            headers={"X-Request-ID": rid or ""},
        )

    @app.get("/metrics")
    def metrics(request: Request, db: Session = Depends(get_db)):
        return PlainTextResponse(
            render_metrics(request, db),
            media_type="text/plain; version=0.0.4; charset=utf-8",
        )

    # ------------------------------------------------------------ console pages
    @app.get("/", include_in_schema=False)
    def root_redirect():
        return RedirectResponse("/console/login", status_code=302)

    @app.get("/console/login", response_class=HTMLResponse, include_in_schema=False)
    def console_login_page(request: Request, db: Session = Depends(get_db)):
        if _console_user(request, db) is not None:
            return RedirectResponse("/console/", status_code=303)
        lang = _console_lang(request)
        return templates.TemplateResponse(
            request=request, name="login.html",
            context={"request": request, "error": None, "lang": lang, "t": make_translator(lang)},
        )

    @app.post("/console/login", response_class=HTMLResponse, include_in_schema=False)
    def console_login_submit(
        request: Request, username: str = Form(...), password: str = Form(...),
        tenant_code: str = Form(""), db: Session = Depends(get_db),
    ):
        s = get_settings_from_app(request)
        ip = resolve_client_ip(request, s)
        try:
            user, token, challenge_token, expires_in = begin_login(
                db, s, username, password, ip=ip, tenant_code=tenant_code or None,
            )
        except AppError as exc:
            status = exc.status_code if exc.status_code in (401, 423) else 400
            return _render_login(request, error=exc.message, status_code=status)
        if challenge_token:
            return _render_login(
                request,
                mfa={
                    "challenge_token": challenge_token,
                    "username": user.username,
                    "expires_in": expires_in,
                },
            )
        target = "/console/?lang=en" if _console_lang(request) == "en" else "/console/"
        response = RedirectResponse(target, status_code=303)
        set_session_cookie(response, s, token)
        return response

    @app.post("/console/login/mfa", response_class=HTMLResponse, include_in_schema=False)
    def console_login_mfa_submit(
        request: Request, challenge_token: str = Form(""), code: str = Form(""),
        recovery_code: str = Form(""), db: Session = Depends(get_db),
    ):
        s = get_settings_from_app(request)
        ip = resolve_client_ip(request, s)
        token_input = (challenge_token or "").strip()
        try:
            user, token, _method = verify_login_challenge(
                db, s, token_input, code=code or None,
                recovery_code=recovery_code or None, ip=ip,
                request_id=get_request_id(request),
            )
        except AppError as exc:
            active_user = _active_mfa_challenge_user(db, token_input)
            if active_user is not None:
                status = exc.status_code if exc.status_code in (400, 401, 429) else 400
                return _render_login(
                    request, error=exc.message, status_code=status,
                    mfa={
                        "challenge_token": token_input,
                        "username": active_user.username,
                        "expires_in": None,
                    },
                )
            status = exc.status_code if exc.status_code in (401, 423, 429) else 400
            return _render_login(request, error=exc.message, status_code=status)
        if is_auditor(user):
            target = "/console/audit?lang=en" if _console_lang(request) == "en" else "/console/audit"
        else:
            target = "/console/?lang=en" if _console_lang(request) == "en" else "/console/"
        response = RedirectResponse(target, status_code=303)
        set_session_cookie(response, s, token)
        return response

    @app.post("/console/logout", include_in_schema=False)
    def console_logout(request: Request, db: Session = Depends(get_db)):
        s = get_settings_from_app(request)
        impersonation_token = request.cookies.get(IMPERSONATION_COOKIE)
        if impersonation_token:
            try:
                stop_grant(db, impersonation_token, request_id=get_request_id(request))
            except AppError:
                db.rollback()
        token = request.cookies.get(s.session_cookie_name)
        if token:
            row = db.query(ConsoleSession).filter(ConsoleSession.token_hash == hash_token(token)).first()
            if row is not None:
                db.delete(row)
                db.commit()
        response = RedirectResponse("/console/login", status_code=303)
        if impersonation_token:
            response.delete_cookie(key=IMPERSONATION_COOKIE, path="/")
        clear_session_cookie(response, s)
        return response

    @app.get("/console/", response_class=HTMLResponse, include_in_schema=False)
    def console_dashboard(request: Request, db: Session = Depends(get_db)):
        user = _console_user(request, db)
        if user is None:
            return RedirectResponse("/console/login", status_code=303)
        denied = _auditor_denied(request, user)
        if denied is not None:
            return denied
        tenants = _visible_tenants(db, user)
        ops_query = db.query(PackOperationRecord)
        if not is_platform_admin(user):
            ops_query = ops_query.filter(PackOperationRecord.tenant_id == (user.tenant_id or -1))
        published = db.query(PackRegistry).filter(PackRegistry.status == "published").count()
        recent_ops = _visible_operations(db, user, limit=10)
        return templates.TemplateResponse(
            request=request, name="dashboard.html",
            context=_ctx(
                request, user, active="dashboard",
                tenant_count=len(tenants),
                published_pack_count=published,
                operation_count=ops_query.count(),
                operations=[_serialize_operation(op) for op in recent_ops],
            ),
        )

    @app.get("/console/tenants", response_class=HTMLResponse, include_in_schema=False)
    def console_tenants_page(request: Request, db: Session = Depends(get_db)):
        user = _console_user(request, db)
        if user is None:
            return RedirectResponse("/console/login", status_code=303)
        denied = _auditor_denied(request, user)
        if denied is not None:
            return denied
        tenants = [tenant_service.serialize_tenant(t) for t in _visible_tenants(db, user)]
        return templates.TemplateResponse(
            request=request, name="tenants.html",
            context=_ctx(request, user, active="tenants", tenants=tenants, error=None),
        )

    @app.post("/console/tenants", response_class=HTMLResponse, include_in_schema=False)
    def console_create_tenant(
        request: Request,
        name: str = Form(...), tenant_code: str = Form(...),
        platform: str = Form(...), platform_tenant_key: str = Form(...),
        owner_username: str = Form(""), owner_password: str = Form(""),
        owner_name: str = Form(""),
        db: Session = Depends(get_db),
    ):
        user = _console_user(request, db)
        if user is None:
            return RedirectResponse("/console/login", status_code=303)
        denied = _auditor_denied(request, user, "审计员为只读角色，无权执行该操作")
        if denied is not None:
            return denied
        error = None
        if user.role != "platform_admin":
            error = "仅平台管理员可创建租户"
        else:
            payload = {
                "name": name, "tenant_code": tenant_code,
                "platform": platform, "platform_tenant_key": platform_tenant_key,
            }
            if owner_username.strip():
                payload.update(
                    owner_username=owner_username.strip(),
                    owner_password=owner_password,
                    owner_name=owner_name.strip() or None,
                )
            try:
                tenant_service.create_tenant(db, payload, actor=user.username)
                return RedirectResponse("/console/tenants", status_code=303)
            except AppError as exc:
                error = exc.message
        tenants = [tenant_service.serialize_tenant(t) for t in _visible_tenants(db, user)]
        return templates.TemplateResponse(
            request=request, name="tenants.html",
            context=_ctx(request, user, active="tenants", tenants=tenants, error=error),
            status_code=400 if error else 200,
        )

    @app.get("/console/packs", response_class=HTMLResponse, include_in_schema=False)
    def console_packs_page(request: Request, db: Session = Depends(get_db)):
        user = _console_user(request, db)
        if user is None:
            return RedirectResponse("/console/login", status_code=303)
        denied = _auditor_denied(request, user)
        if denied is not None:
            return denied
        packs = _list_pack_data(db, user)
        return templates.TemplateResponse(
            request=request, name="packs.html",
            context=_ctx(request, user, active="packs", packs=packs),
        )

    @app.get("/console/operations", response_class=HTMLResponse, include_in_schema=False)
    def console_operations_page(request: Request, db: Session = Depends(get_db)):
        user = _console_user(request, db)
        if user is None:
            return RedirectResponse("/console/login", status_code=303)
        denied = _auditor_denied(request, user)
        if denied is not None:
            return denied
        operations = [_serialize_operation(op) for op in _visible_operations(db, user)]
        return templates.TemplateResponse(
            request=request, name="operations.html",
            context=_ctx(request, user, active="operations", operations=operations),
        )

    register_console_lifecycle_routes(app, templates=templates, console_user=_console_user, ctx=_ctx)
    register_console_import_routes(app, templates=templates, console_user=_console_user, ctx=_ctx)
    register_console_admin_routes(app, templates=templates, console_user=_console_user, ctx=_ctx)
    register_console_ops_routes(app, templates=templates, console_user=_console_user, ctx=_ctx)
    register_console_tasks_routes(app, templates=templates, console_user=_console_user, ctx=_ctx)
    register_console_diagnostics_routes(app, templates=templates, console_user=_console_user, ctx=_ctx)
    register_console_llm_routes(app, templates=templates, console_user=_console_user, ctx=_ctx)
    register_console_wecom_routes(app, templates=templates, console_user=_console_user, ctx=_ctx)
    register_console_billing_routes(app, templates=templates, console_user=_console_user, ctx=_ctx)
    register_console_customer_success_routes(app, templates=templates, console_user=_console_user, ctx=_ctx)

    # 载荷加密中间件最后注册 => 位于最外层：既能解密请求，也能把限流/鉴权错误响应统一加密。
    if settings.api_encryption_enabled:
        app.add_middleware(
            PayloadCryptoMiddleware,
            key=settings.api_encryption_key or settings.secret_key,
            require=True,
        )
    cors_origins = [item for item in str(settings.client_cors_origins or "").split(",") if item]
    if cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=cors_origins,
            allow_credentials=True,
            allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
            allow_headers=[
                "Authorization", "Content-Type", "X-Form-Token", "X-Request-ID",
                "X-Trace-ID", "traceparent", "X-Payload-Encryption",
            ],
            expose_headers=["X-Request-ID", "X-Trace-ID"],
        )

    return app


app = create_app()
_erik_seal = "Mh4BCAMYFhkFUVkSWFFDQUNHURQDGBpRXFEZBQUBAkteXhQDGBpfCQgL"
