# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""AI Q&A API (P3-BE-22/24): management-only QA + feedback.

Auth uses the same signed form token as hosted forms (X-Form-Token or
Authorization: Bearer <token>); the token carries tenant_code, user_id, roles.
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.v1.agents.qa import QAService
from app.v1.api.deps import get_db, get_settings_from_app
from app.v1.api.forms import _hosted_audit
from app.v1.api.utils import api_ok, get_request_id
from app.constants import API_PREFIX
from app.errors import AppError, ErrorCode
from app.v1.hosted_forms import HostedFormService, verify_form_token
from app.v1.llm_config import build_llm_provider

router = APIRouter(prefix=f"{API_PREFIX}/qa", tags=["qa"])


class AskRequest(BaseModel):
    question: str = Field(min_length=1, max_length=4000)
    tenant_code: str | None = None
    run_id: str | None = None
    input_context: dict[str, Any] | None = None
    prompt_version_id: int | None = None


class FeedbackRequest(BaseModel):
    run_id: str
    feedback_type: str
    note: str = ""
    tenant_code: str | None = None


def _token(request: Request) -> str:
    header = request.headers.get("X-Form-Token")
    if header and header.strip():
        return header.strip()
    auth = request.headers.get("Authorization") or ""
    if auth.lower().startswith("bearer "):
        value = auth[7:].strip()
        if value:
            return value
    raise AppError(ErrorCode.UNAUTHORIZED, "缺少访问令牌", 401, headers={"WWW-Authenticate": "Bearer"})


async def _build_service(request: Request, db: Session) -> tuple[QAService, dict[str, Any]]:
    settings = get_settings_from_app(request)
    user = verify_form_token(settings.secret_key, _token(request), db=db,
                             request_id=get_request_id(request))
    tenant_code = user.get("tenant_code")
    if not tenant_code:
        raise AppError(ErrorCode.FORBIDDEN, "令牌缺少租户信息", 403)
    state = request.app.state
    hosted = HostedFormService(
        db, adapter_factory=getattr(state, "adapter_factory", None),
        secret=settings.secret_key,
        public_base_url=settings.client_api_base_url,
    )
    ctx = await hosted._resolve(str(tenant_code), user, request_id=get_request_id(request))
    provider = getattr(state, "llm_provider", None)
    if provider is None:
        # Prefer Console-managed LLM config from the runtime DB, then env/settings.
        provider = build_llm_provider(db, settings)
    qa = QAService(
        adapter=ctx.adapter, ctx=ctx.adapter_ctx, definitions=ctx.definitions,
        llm_provider=provider, table_refs=ctx.table_refs,
        b13_table_ref=ctx.table_refs.get("base_agent_run"),
        audit_table_ref=ctx.table_refs.get("base_operation_log"),
        tenant=ctx.tenant, binding=ctx.binding, tenant_roles=ctx.roles,
        settings=settings, db=db,
        session_factory=getattr(state, "session_factory", None),
    )
    return qa, user


@router.post("/ask")
async def qa_ask(payload: AskRequest, request: Request, db: Session = Depends(get_db)):
    qa, user = await _build_service(request, db)
    if payload.tenant_code and str(payload.tenant_code) != str(user.get("tenant_code")):
        _hosted_audit(
            request, action="tenant.access_denied", object_type="tenant",
            object_id=payload.tenant_code, tenant_id=user.get("tenant_id"),
            actor_id=user.get("user_id"), reason="tenant_mismatch",
            after={"token_tenant_code": user.get("tenant_code"),
                   "requested_tenant_code": payload.tenant_code,
                   "user_id": user.get("user_id"), "jti": user.get("jti")},
            db=db,
        )
        raise AppError(ErrorCode.FORBIDDEN, "令牌与租户不匹配", 403)
    roles = list(user.get("roles") or [])
    actor_id = str(user.get("user_id") or "")
    result = await qa.ask(
        payload.question,
        actor_roles=roles,
        actor={"id": actor_id, "roles": roles},
        actor_id=actor_id or None,
        input_context=payload.input_context,
        run_id=payload.run_id,
        trigger_source=f"actor:{actor_id}" if actor_id else "qa_api",
        prompt_version_id=payload.prompt_version_id,
    )
    return api_ok(request, result)


@router.post("/feedback")
async def qa_feedback(payload: FeedbackRequest, request: Request, db: Session = Depends(get_db)):
    qa, user = await _build_service(request, db)
    if payload.tenant_code and str(payload.tenant_code) != str(user.get("tenant_code")):
        _hosted_audit(
            request, action="tenant.access_denied", object_type="tenant",
            object_id=payload.tenant_code, tenant_id=user.get("tenant_id"),
            actor_id=user.get("user_id"), reason="tenant_mismatch",
            after={"token_tenant_code": user.get("tenant_code"),
                   "requested_tenant_code": payload.tenant_code,
                   "user_id": user.get("user_id"), "jti": user.get("jti")},
            db=db,
        )
        raise AppError(ErrorCode.FORBIDDEN, "令牌与租户不匹配", 403)
    result = await qa.feedback(
        payload.run_id, payload.feedback_type, note=payload.note,
        actor={"id": str(user.get("user_id") or ""), "roles": list(user.get("roles") or [])},
    )
    return api_ok(request, result)
_erik_seal = "Iw8QGRIJBwgUQEgDSUBSUFJWQAUSCQtATUAIFBQQE1pPTwUSCQtOGBka"
