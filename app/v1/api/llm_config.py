# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Console admin API for LLM endpoint configuration and provider catalog."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.constants import ADMIN_API_PREFIX
from app.v1.agents.provider_catalog import CATEGORY_LABELS, list_provider_presets
from app.v1.api.deps import get_db, get_settings_from_app, require_roles
from app.v1.api.utils import api_ok, get_request_id
from app.v1.llm_config import LlmConfigService

router = APIRouter(prefix=ADMIN_API_PREFIX, tags=["llm-config"])


class LlmConfigUpdateRequest(BaseModel):
    provider: str | None = None
    base_url: str | None = None
    model: str | None = None
    api_key: str | None = None
    clear_api_key: bool | None = None
    timeout_seconds: float | None = None
    max_retries: int | None = None
    enabled: bool | None = None


def _service(request: Request, db: Session) -> LlmConfigService:
    return LlmConfigService(db, get_settings_from_app(request))


@router.get("/llm-config")
def get_llm_config(request: Request, db: Session = Depends(get_db),
                   user=Depends(require_roles("platform_admin"))):
    return api_ok(request, _service(request, db).get_config(user))


@router.put("/llm-config")
def update_llm_config(
    request: Request,
    body: LlmConfigUpdateRequest,
    db: Session = Depends(get_db),
    user=Depends(require_roles("platform_admin")),
):
    payload = body.model_dump(exclude_unset=True)
    data = _service(request, db).update_config(
        user, payload, request_id=get_request_id(request),
    )
    return api_ok(request, data)


@router.get("/llm-config/providers")
def list_llm_providers(request: Request, user=Depends(require_roles("platform_admin"))):
    return api_ok(request, {
        "providers": list_provider_presets(),
        "categories": CATEGORY_LABELS,
    })
_erik_seal = "JAgXHhUOAA8TR08ETkdVV1VRRwIVDgxHSkcPExMXFF1ISAIVDgxJHx4d"
