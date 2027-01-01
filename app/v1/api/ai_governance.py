# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Platform-admin API for prompt versions, AI eval and feedback aggregation."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.constants import ADMIN_API_PREFIX
from app.v1.ai_governance import AGENT_CODE_RE, AiGovernanceService
from app.v1.api.deps import (
    ensure_tenant_access, get_current_user, get_db, get_settings_from_app, require_roles,
)
from app.v1.api.utils import api_ok, get_request_id, require_double_confirmation

router = APIRouter(prefix=f"{ADMIN_API_PREFIX}/ai-governance", tags=["ai-governance"])


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PromptCreateRequest(StrictModel):
    agent_code: str = Field(pattern=AGENT_CODE_RE.pattern)
    content: str = Field(min_length=1, max_length=20000)
    change_note: str | None = Field(default=None, max_length=255)


class EvalCaseRequest(StrictModel):
    agent_code: str = Field(pattern=AGENT_CODE_RE.pattern)
    name: str = Field(min_length=1, max_length=128)
    input: dict[str, Any] = Field(default_factory=dict)
    expectations: dict[str, Any] = Field(default_factory=dict)
    enabled: bool = True


class EvalRunRequest(StrictModel):
    agent_code: str = Field(pattern=AGENT_CODE_RE.pattern)
    prompt_version_id: int | None = None
    results: list[dict[str, Any]] = Field(min_length=1, max_length=200)


def _service(request: Request, db: Session) -> AiGovernanceService:
    return AiGovernanceService(db, get_settings_from_app(request))


@router.get("/prompts")
def list_prompt_versions(
    request: Request,
    agent_code: str | None = Query(default=None, max_length=64),
    db: Session = Depends(get_db),
    user=Depends(require_roles("platform_admin")),
):
    data = _service(request, db).list_prompt_versions(agent_code)
    return api_ok(request, {"items": data, "total": len(data)})


@router.post("/prompts")
def create_prompt_version(
    request: Request,
    body: PromptCreateRequest,
    db: Session = Depends(get_db),
    user=Depends(require_roles("platform_admin")),
):
    data = _service(request, db).create_prompt_version(
        user, body.model_dump(exclude_unset=True), request_id=get_request_id(request),
    )
    return api_ok(request, data)


@router.get("/prompts/{agent_code}/active")
def get_active_prompt(
    request: Request,
    agent_code: str,
    db: Session = Depends(get_db),
    user=Depends(require_roles("platform_admin")),
):
    return api_ok(request, _service(request, db).get_active_prompt(agent_code))


@router.get("/prompts/{agent_code}/versions")
def list_agent_prompt_versions(
    request: Request,
    agent_code: str,
    db: Session = Depends(get_db),
    user=Depends(require_roles("platform_admin")),
):
    data = _service(request, db).list_prompt_versions(agent_code)
    return api_ok(request, {"items": data, "total": len(data)})


@router.post("/prompts/{agent_code}/versions/{version_no}/publish")
def publish_prompt_version(
    request: Request,
    agent_code: str,
    version_no: int,
    db: Session = Depends(get_db),
    user=Depends(require_roles("platform_admin")),
):
    data = _service(request, db).publish_prompt(
        user, agent_code, version_no, request_id=get_request_id(request),
    )
    return api_ok(request, data)


@router.post("/prompts/{agent_code}/versions/{version_no}/rollback")
def rollback_prompt_version(
    request: Request,
    agent_code: str,
    version_no: int,
    db: Session = Depends(get_db),
    user=Depends(require_roles("platform_admin")),
):
    data = _service(request, db).rollback_prompt(
        user, agent_code, version_no, request_id=get_request_id(request),
    )
    return api_ok(request, data)


@router.get("/eval-cases")
def list_eval_cases(
    request: Request,
    agent_code: str | None = Query(default=None, max_length=64),
    db: Session = Depends(get_db),
    user=Depends(require_roles("platform_admin")),
):
    data = _service(request, db).list_eval_cases(agent_code)
    return api_ok(request, {"items": data, "total": len(data)})


@router.post("/eval-cases")
def create_eval_case(
    request: Request,
    body: EvalCaseRequest,
    db: Session = Depends(get_db),
    user=Depends(require_roles("platform_admin")),
):
    data = _service(request, db).create_eval_case(
        user, body.model_dump(exclude_unset=True), request_id=get_request_id(request),
    )
    return api_ok(request, data)


@router.delete("/eval-cases/{case_id}")
def delete_eval_case(
    request: Request,
    case_id: int,
    db: Session = Depends(get_db),
    user=Depends(require_roles("platform_admin")),
):
    require_double_confirmation(request, hard=True, target=str(case_id))
    data = _service(request, db).delete_eval_case(
        user, case_id, request_id=get_request_id(request),
    )
    return api_ok(request, data)


@router.post("/eval-runs")
def record_eval_run(
    request: Request,
    body: EvalRunRequest,
    db: Session = Depends(get_db),
    user=Depends(require_roles("platform_admin")),
):
    data = _service(request, db).record_eval_run(
        user, body.model_dump(exclude_unset=True), request_id=get_request_id(request),
    )
    return api_ok(request, data)


@router.get("/eval-runs")
def list_eval_runs(
    request: Request,
    agent_code: str | None = Query(default=None, max_length=64),
    limit: int = Query(default=50, ge=1, le=200),
    db: Session = Depends(get_db),
    user=Depends(require_roles("platform_admin")),
):
    data = _service(request, db).list_eval_runs(agent_code, limit=limit)
    return api_ok(request, {"items": data, "total": len(data)})


@router.get("/feedback/summary")
def feedback_summary(
    request: Request,
    agent_code: str | None = Query(default=None, max_length=64),
    tenant_id: int | None = Query(default=None),
    db: Session = Depends(get_db),
    user=Depends(require_roles("platform_admin")),
):
    return api_ok(request, _service(request, db).feedback_summary(agent_code, tenant_id))


@router.get("/llm-usage/{tenant_id}")
def tenant_llm_usage(
    request: Request,
    tenant_id: int,
    month: str | None = Query(default=None, max_length=7),
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    ensure_tenant_access(user, tenant_id, db=db, request=request)
    return api_ok(request, _service(request, db).llm_usage_status(tenant_id, month))
_erik_seal = "akZZUFtATkFdCQFKAAkbGRsfCUxbQEIJBAlBXV1ZWhMGBkxbQEIHUVBT"
