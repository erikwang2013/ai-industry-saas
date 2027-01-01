# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Console admin API: audit query, platform credentials, jobs, tenant agent runs."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, StrictBool
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.audit import audit_action
from app.constants import ADMIN_API_PREFIX, CONSOLE_ROLES
from app.errors import AppError, ErrorCode
from app.models import ConsoleUser, Tenant
from app.security import (
    hash_password, reset_failed_login, revoke_sessions, validate_password_strength,
)
from app.v1.api.auth import serialize_user
from app.v1.api.deps import get_current_user, get_db, get_settings_from_app, require_roles
from app.v1.api.utils import api_ok, get_request_id, require_double_confirmation
from app.v1.console_admin import ConsoleAdminService
from app.v1.console_tasks import ConsoleTasksService
from app.v1.mfa import reset_user_mfa
from app.v1.runtime_switches import RuntimeSwitchService
from app.v1.tenants import USERNAME_RE
from app import i18n as _i18n

router = APIRouter(prefix=ADMIN_API_PREFIX, tags=["console-admin"])


def _service(request: Request, db: Session) -> ConsoleAdminService:
    return ConsoleAdminService(db, adapter_factory=getattr(request.app.state, "adapter_factory", None))


def _runtime_switch_service(request: Request, db: Session) -> RuntimeSwitchService:
    return RuntimeSwitchService(
        db, get_settings_from_app(request),
        session_factory=getattr(request.app.state, "session_factory", None),
    )


class CredentialCreateRequest(BaseModel):
    platform: str
    credential_key: str
    secret_ref: str
    tenant_id: int | None = None
    scope: dict | None = None
    status: str = "active"


class CredentialUpdateRequest(BaseModel):
    secret_ref: str | None = None
    scope: dict | None = None
    status: str | None = None


class FeatureSwitchUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: StrictBool
    reason: str | None = None


@router.get("/audit-logs")
def list_audit_logs(
    request: Request,
    tenant_id: int | None = None,
    action: str | None = None,
    object_type: str | None = None,
    object_id: str | None = None,
    result: str | None = None,
    actor_id: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    limit: int = 100,
    offset: int = 0,
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    data = _service(request, db).list_audit_logs(
        user, tenant_id=tenant_id, action=action, object_type=object_type,
        object_id=object_id, result=result, actor_id=actor_id,
        date_from=date_from, date_to=date_to, limit=limit, offset=offset,
        request_id=get_request_id(request),
    )
    return api_ok(request, data)


@router.get("/platform-credentials")
def list_credentials(
    request: Request,
    platform: str | None = None,
    tenant_id: int | None = None,
    status: str | None = None,
    db: Session = Depends(get_db),
    user=Depends(require_roles("platform_admin")),
):
    data = _service(request, db).list_credentials(
        user, platform=platform, tenant_id=tenant_id, status=status,
    )
    return api_ok(request, data)


@router.post("/platform-credentials")
def create_credential(
    request: Request,
    body: CredentialCreateRequest,
    db: Session = Depends(get_db),
    user=Depends(require_roles("platform_admin")),
):
    data = _service(request, db).create_credential(
        user, body.model_dump(exclude_none=False), request_id=get_request_id(request),
    )
    return api_ok(request, data)


@router.put("/platform-credentials/{credential_id}")
def update_credential(
    credential_id: int,
    request: Request,
    body: CredentialUpdateRequest,
    db: Session = Depends(get_db),
    user=Depends(require_roles("platform_admin")),
):
    data = _service(request, db).update_credential(
        credential_id, user, body.model_dump(exclude_unset=True),
        request_id=get_request_id(request),
    )
    return api_ok(request, data)


@router.delete("/platform-credentials/{credential_id}")
def delete_credential(
    credential_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user=Depends(require_roles("platform_admin")),
):
    require_double_confirmation(request, hard=True, target=str(credential_id))
    data = _service(request, db).delete_credential(
        credential_id, user, request_id=get_request_id(request),
    )
    return api_ok(request, data)


@router.get("/feature-switches")
def list_feature_switches(
    request: Request,
    db: Session = Depends(get_db),
    user=Depends(require_roles("platform_admin")),
):
    data = _runtime_switch_service(request, db).list_status()
    return api_ok(request, data)


@router.put("/feature-switches/{key}")
def update_feature_switch(
    key: str,
    request: Request,
    body: FeatureSwitchUpdateRequest,
    db: Session = Depends(get_db),
    user=Depends(require_roles("platform_admin")),
):
    data = _runtime_switch_service(request, db).set_override(
        key, body.enabled, body.reason, user, request_id=get_request_id(request),
    )
    return api_ok(request, data)


@router.delete("/feature-switches/{key}")
def reset_feature_switch(
    key: str,
    request: Request,
    db: Session = Depends(get_db),
    user=Depends(require_roles("platform_admin")),
):
    require_double_confirmation(request)
    data = _runtime_switch_service(request, db).clear_override(
        key, user, request_id=get_request_id(request),
    )
    return api_ok(request, data)


@router.get("/jobs")
def list_jobs(
    request: Request,
    status: str | None = None,
    alert_flag: bool | None = None,
    job_key: str | None = None,
    tenant_id: int | None = None,
    limit: int = 100,
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    data = _service(request, db).list_jobs(
        user, status=status, alert_flag=alert_flag, job_key=job_key,
        tenant_id=tenant_id, limit=limit, request_id=get_request_id(request),
    )
    return api_ok(request, data)


@router.post("/jobs/{job_id}/retry")
def retry_job(
    job_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user=Depends(require_roles("platform_admin")),
):
    data = _service(request, db).retry_job(
        job_id, user, request_id=get_request_id(request),
    )
    return api_ok(request, data)


class SchedulerTaskBatchRetryRequest(BaseModel):
    task_ids: list[int]


def _tasks_service(request: Request, db: Session) -> ConsoleTasksService:
    return ConsoleTasksService(
        db, adapter_factory=getattr(request.app.state, "adapter_factory", None),
        settings=get_settings_from_app(request),
    )


@router.get("/scheduler-tasks")
def list_scheduler_tasks(
    request: Request,
    status: str | None = None,
    task_type: str | None = None,
    tenant_id: int | None = None,
    alert_flag: bool | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    limit: int = 100,
    offset: int = 0,
    db: Session = Depends(get_db),
    user=Depends(require_roles("platform_admin", "auditor")),
):
    data = _tasks_service(request, db).list_tasks(
        status=status, task_type=task_type, tenant_id=tenant_id,
        alert_flag=alert_flag, date_from=date_from, date_to=date_to,
        limit=limit, offset=offset,
    )
    return api_ok(request, data)


@router.post("/scheduler-tasks/retry-batch")
def retry_scheduler_tasks_batch(
    request: Request,
    body: SchedulerTaskBatchRetryRequest,
    db: Session = Depends(get_db),
    user=Depends(require_roles("platform_admin")),
):
    data = _tasks_service(request, db).retry_batch(
        body.task_ids, user, request_id=get_request_id(request))
    return api_ok(request, data)


@router.post("/scheduler-tasks/{task_id}/retry")
def retry_scheduler_task(
    task_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user=Depends(require_roles("platform_admin")),
):
    data = _tasks_service(request, db).retry_task(
        task_id, user, request_id=get_request_id(request))
    return api_ok(request, data)


@router.get("/tenants/{tenant_id}/agent-runs")
async def list_agent_runs(
    tenant_id: int,
    request: Request,
    agent_code: str | None = None,
    status: str | None = None,
    limit: int = 50,
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    data = await _service(request, db).list_agent_runs(
        tenant_id, user, agent_code=agent_code, status=status, limit=limit,
        request_id=get_request_id(request),
    )
    return api_ok(request, data)


@router.get("/tenants/{tenant_id}/insights")
def list_tenant_insights(
    tenant_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    data = _service(request, db).list_tenant_insights(
        tenant_id, user, request_id=get_request_id(request))
    return api_ok(request, data)


# ------------------------------------------------------------ console users
CONSOLE_USER_STATUSES = ("active", "disabled")


class ConsoleUserCreateRequest(BaseModel):
    username: str
    password: str
    role: str
    name: str | None = None
    tenant_id: int | None = None


class ConsoleUserUpdateRequest(BaseModel):
    name: str | None = None
    role: str | None = None
    tenant_id: int | None = None
    status: str | None = None
    password: str | None = None
    reset_mfa: StrictBool | None = None


def _clean_user_name(value: str | None, fallback: str) -> str:
    name = fallback if value is None else value
    if not isinstance(name, str) or not name.strip():
        raise AppError(ErrorCode.VALIDATION_ERROR, "name 不能为空", 422)
    name = name.strip()
    if len(name) > 64:
        raise AppError(ErrorCode.VALIDATION_ERROR, "name 长度不能超过 64", 422)
    return name


def _username_taken(
    db: Session, username: str, tenant_id: int | None, exclude_id: int | None = None,
) -> bool:
    query = db.query(ConsoleUser).filter(ConsoleUser.username == username)
    query = query.filter(
        ConsoleUser.tenant_id.is_(None) if tenant_id is None
        else ConsoleUser.tenant_id == tenant_id
    )
    if exclude_id is not None:
        query = query.filter(ConsoleUser.id != exclude_id)
    return query.first() is not None


def _validate_user_scope(db: Session, role: str, tenant_id: int | None) -> None:
    if role not in CONSOLE_ROLES:
        raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('无效的角色: {0}', role), 422)
    if role == "platform_admin":
        if tenant_id is not None:
            raise AppError(ErrorCode.VALIDATION_ERROR, "平台管理员不能关联租户", 422)
        return
    if role == "auditor":
        if tenant_id is not None:
            raise AppError(ErrorCode.VALIDATION_ERROR, "审计员不能关联租户", 422)
        return
    if tenant_id is None:
        raise AppError(ErrorCode.VALIDATION_ERROR, "租户管理员必须关联租户", 422)
    if db.get(Tenant, tenant_id) is None:
        raise AppError(ErrorCode.NOT_FOUND, _i18n.L('租户不存在: {0}', tenant_id), 404)


def _other_active_platform_admins(db: Session, exclude_id: int) -> int:
    return (
        db.query(ConsoleUser)
        .filter(
            ConsoleUser.role == "platform_admin",
            ConsoleUser.status == "active",
            ConsoleUser.id != exclude_id,
        )
        .count()
    )


@router.get("/console-users")
def list_console_users(
    request: Request,
    tenant_id: int | None = None,
    role: str | None = None,
    status: str | None = None,
    limit: int = 100,
    offset: int = 0,
    db: Session = Depends(get_db),
    user=Depends(require_roles("platform_admin")),
):
    if role is not None and role not in CONSOLE_ROLES:
        raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('无效的角色: {0}', role), 422)
    if status is not None and status not in CONSOLE_USER_STATUSES:
        raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('无效的用户状态: {0}', status), 422)
    if limit < 1 or limit > 500:
        raise AppError(ErrorCode.VALIDATION_ERROR, "limit 必须在 1..500 之间", 422)
    if offset < 0:
        raise AppError(ErrorCode.VALIDATION_ERROR, "offset 不能小于 0", 422)
    query = db.query(ConsoleUser)
    if tenant_id is not None:
        query = query.filter(ConsoleUser.tenant_id == tenant_id)
    if role:
        query = query.filter(ConsoleUser.role == role)
    if status:
        query = query.filter(ConsoleUser.status == status)
    total = query.count()
    rows = query.order_by(ConsoleUser.id.asc()).offset(offset).limit(limit).all()
    return api_ok(request, {
        "items": [serialize_user(r) for r in rows],
        "total": total, "limit": limit, "offset": offset,
    })


@router.post("/console-users")
def create_console_user(
    request: Request,
    body: ConsoleUserCreateRequest,
    db: Session = Depends(get_db),
    user=Depends(require_roles("platform_admin")),
):
    username = (body.username or "").strip()
    if not USERNAME_RE.fullmatch(username):
        raise AppError(
            ErrorCode.VALIDATION_ERROR, "username 仅支持 2-64 位字母、数字或 _ . @ -", 422,
        )
    name = _clean_user_name(body.name, username)
    _validate_user_scope(db, body.role, body.tenant_id)
    validate_password_strength(body.password)
    if _username_taken(db, username, body.tenant_id):
        raise AppError(ErrorCode.CONFLICT, "该范围内用户名已存在", 409)
    row = ConsoleUser(
        tenant_id=body.tenant_id,
        username=username,
        name=name,
        role=body.role,
        password_hash=hash_password(body.password),
        must_change_password=True,
        status="active",
    )
    db.add(row)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise AppError(ErrorCode.CONFLICT, "该范围内用户名已存在", 409) from None
    db.refresh(row)
    audit_action(
        db, actor=user, action="console_user.create", object_type="console_user",
        object_id=str(row.id), tenant_id=row.tenant_id, after=serialize_user(row),
        request_id=get_request_id(request),
    )
    db.commit()
    return api_ok(request, serialize_user(row))


@router.put("/console-users/{user_id}")
def update_console_user(
    user_id: int,
    request: Request,
    body: ConsoleUserUpdateRequest,
    db: Session = Depends(get_db),
    user=Depends(require_roles("platform_admin")),
):
    target = db.get(ConsoleUser, user_id)
    if target is None:
        raise AppError(ErrorCode.NOT_FOUND, "用户不存在", 404)
    fields = body.model_dump(exclude_unset=True)
    reset_mfa = bool(fields.pop("reset_mfa", False))
    if not fields and not reset_mfa:
        raise AppError(ErrorCode.VALIDATION_ERROR, "至少提供一个更新字段", 422)
    if "name" in fields:
        if fields["name"] is None:
            raise AppError(ErrorCode.VALIDATION_ERROR, "name 不能为空", 422)
        fields["name"] = _clean_user_name(fields["name"], target.username)
    if "status" in fields and fields["status"] not in CONSOLE_USER_STATUSES:
        raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('无效的用户状态: {0}', fields['status']), 422)
    if "role" in fields and fields["role"] not in CONSOLE_ROLES:
        raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('无效的角色: {0}', fields['role']), 422)

    effective_role = fields.get("role", target.role)
    effective_status = fields.get("status", target.status)
    if target.id == user.id:
        if effective_role != "platform_admin":
            raise AppError(ErrorCode.VALIDATION_ERROR, "不能降级当前登录的平台管理员", 422)
        if effective_status != "active":
            raise AppError(ErrorCode.VALIDATION_ERROR, "不能停用当前登录的平台管理员", 422)
    if (
        target.role == "platform_admin" and target.status == "active"
        and (effective_role != "platform_admin" or effective_status != "active")
        and _other_active_platform_admins(db, target.id) == 0
    ):
        raise AppError(ErrorCode.VALIDATION_ERROR, "不能降级或停用最后一个平台管理员", 422)

    if effective_role == "platform_admin":
        if "tenant_id" in fields and fields["tenant_id"] is not None:
            raise AppError(ErrorCode.VALIDATION_ERROR, "平台管理员不能关联租户", 422)
        effective_tenant = None
    elif effective_role == "auditor":
        if "tenant_id" in fields and fields["tenant_id"] is not None:
            raise AppError(ErrorCode.VALIDATION_ERROR, "审计员不能关联租户", 422)
        effective_tenant = None
    else:
        effective_tenant = fields["tenant_id"] if "tenant_id" in fields else target.tenant_id
    _validate_user_scope(db, effective_role, effective_tenant)
    if effective_tenant != target.tenant_id and _username_taken(
        db, target.username, effective_tenant, exclude_id=target.id,
    ):
        raise AppError(ErrorCode.CONFLICT, "该范围内用户名已存在", 409)
    if "password" in fields:
        validate_password_strength(fields["password"])

    before = serialize_user(target)
    revoked = 0
    if "name" in fields:
        target.name = fields["name"]
    target.role = effective_role
    if "tenant_id" in fields or effective_role in ("platform_admin", "auditor"):
        target.tenant_id = effective_tenant
    if "status" in fields:
        target.status = fields["status"]
    if "password" in fields:
        target.password_hash = hash_password(fields["password"])
        target.must_change_password = True
        reset_failed_login(target)
        revoked += revoke_sessions(db, target.id)
    if effective_status == "disabled":
        revoked += revoke_sessions(db, target.id)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise AppError(ErrorCode.CONFLICT, "该范围内用户名已存在", 409) from None
    db.refresh(target)
    if fields:
        after = serialize_user(target)
        if "password" in fields:
            after["password_reset"] = True
        if revoked:
            after["revoked_sessions"] = revoked
        audit_action(
            db, actor=user, action="console_user.update", object_type="console_user",
            object_id=str(target.id), tenant_id=target.tenant_id,
            before=before, after=after, request_id=get_request_id(request),
        )
        db.commit()
    if reset_mfa:
        outcome = reset_user_mfa(
            db, target, actor=user, request_id=get_request_id(request),
        )
        db.refresh(target)
        data = serialize_user(target)
        data.update(outcome)
        return api_ok(request, data)
    return api_ok(request, serialize_user(target))


@router.post("/console-users/{user_id}/reset-mfa")
def reset_console_user_mfa(
    user_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user=Depends(require_roles("platform_admin")),
):
    target = db.get(ConsoleUser, user_id)
    if target is None:
        raise AppError(ErrorCode.NOT_FOUND, "用户不存在", 404)
    outcome = reset_user_mfa(db, target, actor=user, request_id=get_request_id(request))
    db.refresh(target)
    data = serialize_user(target)
    data.update(outcome)
    return api_ok(request, data)


def _apply_disable_console_user(user_id: int, request: Request, db: Session, user) -> dict:
    """Shared disable implementation; callers must enforce second confirmation."""
    target = db.get(ConsoleUser, user_id)
    if target is None:
        raise AppError(ErrorCode.NOT_FOUND, "用户不存在", 404)
    if target.id == user.id:
        raise AppError(ErrorCode.VALIDATION_ERROR, "不能停用当前登录的平台管理员", 422)
    if (
        target.role == "platform_admin" and target.status == "active"
        and _other_active_platform_admins(db, target.id) == 0
    ):
        raise AppError(ErrorCode.VALIDATION_ERROR, "不能停用最后一个平台管理员", 422)
    before = serialize_user(target)
    target.status = "disabled"
    revoked = revoke_sessions(db, target.id)
    db.commit()
    db.refresh(target)
    after = serialize_user(target)
    after["revoked_sessions"] = revoked
    audit_action(
        db, actor=user, action="console_user.disable", object_type="console_user",
        object_id=str(target.id), tenant_id=target.tenant_id,
        before=before, after=after, request_id=get_request_id(request),
    )
    db.commit()
    return api_ok(request, {
        "id": target.id, "status": target.status, "disabled": True,
        "revoked_sessions": revoked,
    })


@router.delete("/console-users/{user_id}")
def disable_console_user(
    user_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user=Depends(require_roles("platform_admin")),
):
    require_double_confirmation(request)
    return _apply_disable_console_user(user_id, request, db, user)
_erik_seal = "a0dYUVpBT0BcCABLAQgaGBoeCE1aQUMIBQhAXFxYWxIHB01aQUMGUFFS"
