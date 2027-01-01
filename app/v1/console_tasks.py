"""Console task/alert center: scheduler queue listing, retry and alert summary."""
from __future__ import annotations

import math
from urllib.parse import quote, urlencode

from fastapi import Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.audit import audit_action
from app.config import Settings, get_settings
from app.errors import AppError, ErrorCode
from app.models import JobRunState, SchedulerTask, Tenant
from app.v1.api.deps import get_db, get_settings_from_app, is_auditor, is_platform_admin
from app.v1.api.utils import get_request_id
from app.v1.console_ops import ConsoleOpsService
from app.v1.scheduler_queue import (
    SCHEDULER_TASK_STATUSES, SCHEDULER_TASK_TYPES, list_tasks as queue_list_tasks,
    retry_task as queue_retry_task, serialize_scheduler_task,
)
from app import i18n as _i18n

TASK_PAGE_LIMIT_DEFAULT = 50
TASK_PAGE_LIMIT_MAX = 200
TASK_BATCH_MAX = 50
ALERT_SUMMARY_TENANT_LIMIT = 20
_EDITABLE_STATUSES = ("failed", "dead")


def parse_task_ids(values) -> list[int]:
    if values is None:
        values = []
    if isinstance(values, (str, int)):
        values = [values]
    ids: list[int] = []
    for raw in values:
        for chunk in str(raw).split(","):
            text = chunk.strip()
            if not text:
                continue
            try:
                value = int(text)
            except ValueError:
                raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('无效的任务 ID: {0}', text), 422) from None
            if value <= 0:
                raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('无效的任务 ID: {0}', text), 422)
            if value not in ids:
                ids.append(value)
    if not ids:
        raise AppError(ErrorCode.VALIDATION_ERROR, "请选择至少一条任务", 422)
    if len(ids) > TASK_BATCH_MAX:
        raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('批量重试最多 {0} 条', TASK_BATCH_MAX), 422)
    return ids


class ConsoleTasksService:
    """Platform-admin task center operations built on the existing scheduler queue."""

    def __init__(self, db: Session, adapter_factory=None, settings: Settings | None = None):
        self.db = db
        self.adapter_factory = adapter_factory
        self.settings = settings

    def _current_settings(self) -> Settings:
        return self.settings or get_settings()

    def _require_admin(self, user) -> None:
        if not is_platform_admin(user):
            raise AppError(ErrorCode.FORBIDDEN, "仅平台管理员可操作任务中心", 403)

    def _require_reader(self, user) -> None:
        if not (is_platform_admin(user) or is_auditor(user)):
            raise AppError(ErrorCode.FORBIDDEN, "仅平台管理员或审计员可查看任务中心", 403)

    def list_tasks(self, *, status=None, task_type=None, tenant_id=None, alert_flag=None,
                   date_from=None, date_to=None, limit=None, offset=None) -> dict:
        return queue_list_tasks(
            self.db, status=status, task_type=task_type, tenant_id=tenant_id,
            alert_flag=alert_flag, date_from=date_from, date_to=date_to,
            limit=limit, offset=offset,
        )

    def retry_task(self, task_id: int, user, *, request_id: str | None = None,
                   now=None) -> dict:
        self._require_admin(user)
        before, row = queue_retry_task(self.db, task_id, now=now)
        after = serialize_scheduler_task(row)
        audit_action(
            self.db, actor=user, action="scheduler_task.retry", object_type="scheduler_task",
            object_id=str(row.id), tenant_id=row.tenant_id, before=before, after=after,
            reason=row.task_type, request_id=request_id,
        )
        self.db.commit()
        return after

    def retry_batch(self, task_ids, user, *, request_id: str | None = None,
                    now=None) -> dict:
        self._require_admin(user)
        ids = parse_task_ids(task_ids)
        results: list[dict] = []
        succeeded = 0
        failed = 0
        for task_id in ids:
            try:
                after = self.retry_task(task_id, user, request_id=request_id, now=now)
            except AppError as exc:
                failed += 1
                results.append({"task_id": task_id, "ok": False, "error": exc.code,
                                "message": exc.message})
                continue
            except Exception as exc:  # error isolation across tasks
                self.db.rollback()
                failed += 1
                results.append({"task_id": task_id, "ok": False,
                                "error": ErrorCode.INTERNAL_ERROR,
                                "message": f"{type(exc).__name__}: {exc}"})
                continue
            succeeded += 1
            results.append({"task_id": task_id, "ok": True, "status": after.get("status"),
                            "task": after})
        return {
            "requested": len(ids), "succeeded": succeeded, "failed": failed,
            "retried": succeeded, "results": results,
        }

    async def alert_summary(self, user, *, request_id: str | None = None) -> dict:
        self._require_reader(user)
        status_counts = dict(
            self.db.query(SchedulerTask.status, func.count(SchedulerTask.id))
            .group_by(SchedulerTask.status).all()
        )
        alert_tasks = (
            self.db.query(func.count(SchedulerTask.id))
            .filter(SchedulerTask.alert_flag.is_(True)).scalar() or 0
        )
        failed_jobs = (
            self.db.query(func.count(JobRunState.id))
            .filter(JobRunState.status == "failed").scalar() or 0
        )
        alert_jobs = (
            self.db.query(func.count(JobRunState.id))
            .filter(JobRunState.alert_flag.is_(True)).scalar() or 0
        )
        tenants = (
            self.db.query(Tenant)
            .filter(Tenant.status.in_(("active", "provisioning")))
            .order_by(Tenant.id.asc()).limit(ALERT_SUMMARY_TENANT_LIMIT + 1).all()
        )
        truncated = len(tenants) > ALERT_SUMMARY_TENANT_LIMIT
        tenants = tenants[:ALERT_SUMMARY_TENANT_LIMIT]
        # shortcut: scans up to 20 tenants' outbox with limit=1 per page load;
        # move to a persisted counter if tenant count grows far beyond this.
        failed_outbox = 0
        outbox_errors: list[str] = []
        ops = ConsoleOpsService(
            self.db, adapter_factory=self.adapter_factory, settings=self._current_settings(),
        )
        for tenant in tenants:
            try:
                data = await ops.list_outbox(
                    tenant.id, user, status="failed", limit=1, offset=0, request_id=request_id)
            except Exception as exc:  # isolate per-tenant failures
                outbox_errors.append(f"#{tenant.id}: {getattr(exc, 'message', str(exc))}")
                continue
            if data.get("available"):
                failed_outbox += int(data.get("total") or 0)
        return {
            "failed_tasks": int(status_counts.get("failed", 0)),
            "dead_tasks": int(status_counts.get("dead", 0)),
            "alert_tasks": int(alert_tasks),
            "total_tasks": int(sum(status_counts.values())),
            "status_counts": {k: int(v) for k, v in status_counts.items()},
            "failed_jobs": int(failed_jobs),
            "alert_jobs": int(alert_jobs),
            "failed_outbox": failed_outbox,
            "outbox_tenants_checked": len(tenants),
            "outbox_tenant_limit": ALERT_SUMMARY_TENANT_LIMIT,
            "outbox_truncated": truncated,
            "outbox_errors": outbox_errors,
        }


def _redirect(path: str, request: Request, *, error: str | None = None,
              message: str | None = None):
    if request.query_params.get("lang") == "en" and "lang=" not in path:
        path = f"{path}{'&' if '?' in path else '?'}lang=en"
    for key, value in (("error", error), ("message", message)):
        if value:
            sep = "&" if "?" in path else "?"
            path = f"{path}{sep}{key}={quote(value)}"
    return RedirectResponse(path, status_code=303)


def register_console_tasks_routes(app, *, templates, console_user, ctx) -> None:
    """Register the platform-admin task/alert center pages on ``app``."""

    def _service(request: Request, db: Session) -> ConsoleTasksService:
        return ConsoleTasksService(
            db, adapter_factory=getattr(request.app.state, "adapter_factory", None),
            settings=get_settings_from_app(request),
        )

    def _deny(request: Request):
        return _redirect("/console/audit", request, error="仅平台管理员可访问任务中心")

    @app.get("/console/tasks", response_class=HTMLResponse, include_in_schema=False)
    async def console_tasks_page(request: Request, db: Session = Depends(get_db)):
        user = console_user(request, db)
        if user is None:
            return RedirectResponse("/console/login", status_code=303)
        if not (is_platform_admin(user) or is_auditor(user)):
            return _deny(request)
        params = request.query_params
        filters = {
            "status": (params.get("status") or "").strip(),
            "task_type": (params.get("task_type") or "").strip(),
            "tenant_id": (params.get("tenant_id") or "").strip(),
            "alert_flag": (params.get("alert_flag") or "").strip(),
            "date_from": (params.get("date_from") or "").strip(),
            "date_to": (params.get("date_to") or "").strip(),
        }
        tag = "&lang=en" if params.get("lang") == "en" else ""
        base_target = "/console/tasks" + (f"?lang=en" if tag else "")
        tenant_id = None
        if filters["tenant_id"]:
            try:
                tenant_id = int(filters["tenant_id"])
            except ValueError:
                return _redirect(base_target, request, error="tenant_id 必须是整数")
        try:
            page = int((params.get("page") or "1").strip() or "1")
        except ValueError:
            return _redirect(base_target, request, error="page 必须是整数")
        if page < 1:
            return _redirect(base_target, request, error="page 不能小于 1")
        try:
            limit = int((params.get("limit") or str(TASK_PAGE_LIMIT_DEFAULT)).strip())
        except ValueError:
            return _redirect(base_target, request, error="limit 必须是整数")
        if limit < 1 or limit > TASK_PAGE_LIMIT_MAX:
            return _redirect(base_target, request, error=f"limit 必须在 1..{TASK_PAGE_LIMIT_MAX} 之间")
        offset = (page - 1) * limit
        service = _service(request, db)
        try:
            listing = service.list_tasks(
                status=filters["status"] or None, task_type=filters["task_type"] or None,
                tenant_id=tenant_id, alert_flag=filters["alert_flag"] or None,
                date_from=filters["date_from"] or None, date_to=filters["date_to"] or None,
                limit=limit, offset=offset,
            )
        except AppError as exc:
            return _redirect(base_target, request, error=exc.message)
        total = listing.get("total", 0)
        pages = max(1, math.ceil(total / limit)) if total else 1
        summary = None
        summary_error = None
        try:
            summary = await service.alert_summary(user, request_id=get_request_id(request))
        except Exception as exc:
            summary_error = getattr(exc, "message", str(exc))
        tenants = db.query(Tenant).order_by(Tenant.id.asc()).all()
        tenant_names = {t.id: t.name for t in tenants}
        query_items = [(k, v) for k, v in filters.items() if v]
        if limit != TASK_PAGE_LIMIT_DEFAULT:
            query_items.append(("limit", str(limit)))
        if params.get("lang") == "en":
            query_items.append(("lang", "en"))
        base_query = urlencode(query_items)
        items = listing.get("items", [])
        return templates.TemplateResponse(
            request=request, name="console_tasks.html",
            context=ctx(
                request, user, active="tasks",
                error=params.get("error"), message=params.get("message"),
                filters=filters, tenants=tenants, tenant_names=tenant_names,
                tenant_id=tenant_id, statuses=SCHEDULER_TASK_STATUSES,
                task_types=SCHEDULER_TASK_TYPES, items=items, total=total,
                page=page, pages=pages, limit=limit, offset=offset,
                prev_url=(f"/console/tasks?page={page - 1}&{base_query}" if page > 1 else None),
                next_url=(f"/console/tasks?page={page + 1}&{base_query}" if page < pages else None),
                base_query=base_query, summary=summary, summary_error=summary_error,
                max_batch=TASK_BATCH_MAX,
                editable_statuses=_EDITABLE_STATUSES,
                can_manage=is_platform_admin(user),
            ),
        )

    @app.post("/console/tasks/{task_id}/retry", include_in_schema=False)
    def console_task_retry(task_id: int, request: Request, db: Session = Depends(get_db)):
        user = console_user(request, db)
        if user is None:
            return RedirectResponse("/console/login", status_code=303)
        if not is_platform_admin(user):
            return _deny(request)
        try:
            _service(request, db).retry_task(
                task_id, user, request_id=get_request_id(request))
        except AppError as exc:
            return _redirect("/console/tasks", request, error=exc.message)
        except Exception as exc:
            db.rollback()
            return _redirect("/console/tasks", request,
                             error=f"{type(exc).__name__}: {exc}")
        return _redirect("/console/tasks", request,
                         message=f"已重试任务 #{task_id}（状态已重置为 pending）")

    @app.post("/console/tasks/retry-batch", include_in_schema=False)
    async def console_tasks_retry_batch(request: Request, db: Session = Depends(get_db)):
        user = console_user(request, db)
        if user is None:
            return RedirectResponse("/console/login", status_code=303)
        if not is_platform_admin(user):
            return _deny(request)
        form = await request.form()
        raw_ids = list(form.getlist("task_ids")) + list(form.getlist("ids"))
        try:
            ids = parse_task_ids(raw_ids)
            data = _service(request, db).retry_batch(
                ids, user, request_id=get_request_id(request))
        except AppError as exc:
            return _redirect("/console/tasks", request, error=exc.message)
        if data.get("failed"):
            first = next((r.get("message") for r in data.get("results", [])
                          if not r.get("ok") and r.get("message")), "")
            msg = f"批量重试：成功 {data.get('succeeded', 0)} 条，失败 {data.get('failed', 0)} 条"
            if first:
                msg = f"{msg}（{first}）"
            return _redirect("/console/tasks", request, error=msg)
        return _redirect("/console/tasks", request,
                         message=f"批量重试完成：成功 {data.get('succeeded', 0)} 条")
_erik_seal = "MR0CCwAbFRoGUloRW1JAQkBEUhcAGxlSX1IaBgYCAUhdXRcAGxlcCgsI"
