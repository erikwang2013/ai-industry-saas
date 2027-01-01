# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""AI governance: prompt template versions, manual eval and feedback aggregation."""
from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Awaitable, Callable
from typing import Any

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import llm_usage
from app.audit import audit_action
from app.db import utcnow
from app.errors import AppError, ErrorCode
from app.models import AiEvalCase, AiEvalRun, AiFeedback, PromptTemplate
from app.v1.billing_support import iso, parse_month
from app import i18n as _i18n

logger = logging.getLogger(__name__)

AGENT_CODE_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
PROMPT_MAX_CHARS = 20000
EVAL_RULE_KEYS = (
    "expect_status", "must_include", "must_not_include",
    "citations_required", "no_citations", "min_length", "max_length",
)
FEEDBACK_TYPES = ("accept", "reject", "correct")

EvalExecutor = Callable[[dict[str, Any]], Awaitable[dict[str, Any]] | dict[str, Any]]


def clean_agent_code(value: Any) -> str:
    code = str(value or "").strip()
    if not AGENT_CODE_RE.match(code):
        raise AppError(ErrorCode.VALIDATION_ERROR, "agent_code 格式无效", 422)
    return code


def _clean_text(value: Any, field: str, *, max_len: int, required: bool = True) -> str:
    text = "" if value is None else str(value).strip()
    if required and not text:
        raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('{0} 不能为空', field), 422)
    if len(text) > max_len:
        raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('{0} 超过最大长度 {1}', field, max_len), 422)
    return text


def _clean_string_list(value: Any, field: str, *, max_items: int = 100) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('{0} 必须是字符串数组', field), 422)
    if len(value) > max_items:
        raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('{0} 最多 {1} 项', field, max_items), 422)
    return [item for item in value if item]


def _validate_expectations(raw: Any) -> dict[str, Any]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise AppError(ErrorCode.VALIDATION_ERROR, "expectations 必须是对象", 422)
    unknown = [key for key in raw if key not in EVAL_RULE_KEYS]
    if unknown:
        raise AppError(
            ErrorCode.VALIDATION_ERROR, _i18n.L('expectations 包含未知规则: {0}', ', '.join(unknown)), 422,
            {"allowed": list(EVAL_RULE_KEYS)},
        )
    out: dict[str, Any] = {}
    if "expect_status" in raw:
        out["expect_status"] = _clean_text(raw["expect_status"], "expect_status", max_len=32)
    for key in ("must_include", "must_not_include"):
        if key in raw:
            out[key] = _clean_string_list(raw[key], key)
    for key in ("citations_required", "no_citations"):
        if key in raw:
            if not isinstance(raw[key], bool):
                raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('{0} 必须是布尔值', key), 422)
            out[key] = raw[key]
    for key in ("min_length", "max_length"):
        if key in raw:
            value = raw[key]
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('{0} 必须是非负整数', key), 422)
            out[key] = value
    if "min_length" in out and "max_length" in out and out["min_length"] > out["max_length"]:
        raise AppError(ErrorCode.VALIDATION_ERROR, "min_length 不能大于 max_length", 422)
    return out


def serialize_prompt(row: PromptTemplate) -> dict[str, Any]:
    return {
        "id": row.id,
        "agent_code": row.agent_code,
        "version_no": row.version_no,
        "version": f"v{row.version_no}",
        "content": row.content,
        "checksum": row.checksum,
        "status": row.status,
        "change_note": row.change_note,
        "created_by": row.created_by,
        "published_by": row.published_by,
        "published_at": iso(row.published_at),
        "created_at": iso(row.created_at),
        "updated_at": iso(row.updated_at),
    }


def prompt_label(row: PromptTemplate) -> str:
    return f"template:v{row.version_no}:{row.checksum[:12]}"


def resolve_published_prompt(
    db: Any, agent_code: str, prompt_version_id: int | None = None,
) -> tuple[str | None, str | None, int | None]:
    """Return (content, version_label, row_id) from DB; (None, None, None) if unavailable."""
    if db is None:
        return None, None, None
    try:
        query = db.query(PromptTemplate)
        if prompt_version_id is not None:
            row = query.filter(PromptTemplate.id == int(prompt_version_id)).first()
            if row is None or row.agent_code != agent_code:
                return None, None, None
        else:
            row = query.filter(
                PromptTemplate.agent_code == agent_code,
                PromptTemplate.status == "published",
            ).order_by(PromptTemplate.version_no.desc()).first()
            if row is None:
                return None, None, None
        return row.content, prompt_label(row), row.id
    except Exception as exc:  # noqa: BLE001 - prompt DB is optional/best-effort
        logger.warning("prompt lookup failed for %s: %s", agent_code, type(exc).__name__)
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            pass
        return None, None, None


def serialize_eval_case(row: AiEvalCase) -> dict[str, Any]:
    return {
        "id": row.id,
        "agent_code": row.agent_code,
        "name": row.name,
        "input": dict(row.input_json or {}),
        "expectations": dict(row.expected_json or {}),
        "enabled": bool(row.enabled),
        "created_by": row.created_by,
        "created_at": iso(row.created_at),
        "updated_at": iso(row.updated_at),
    }


def serialize_eval_run(row: AiEvalRun) -> dict[str, Any]:
    return {
        "id": row.id,
        "agent_code": row.agent_code,
        "prompt_version_id": row.prompt_version_id,
        "prompt_version": row.prompt_version,
        "status": row.status,
        "total": row.total,
        "passed": row.passed,
        "failed": row.failed,
        "pass_rate": (round(row.passed / row.total, 4) if row.total else 0.0),
        "results": list(row.case_results or []),
        "created_by": row.created_by,
        "created_at": iso(row.created_at),
    }


def _result_text(result: dict[str, Any]) -> tuple[str, str, list[Any]]:
    status = str(result.get("status") or "success")
    output = result.get("output", result.get("answer", ""))
    citations_extra = result.get("citations")
    if isinstance(output, dict):
        text = (
            output.get("answer") or output.get("summary") or output.get("text")
            or json.dumps(output, ensure_ascii=False, default=str)
        )
        citations = citations_extra if isinstance(citations_extra, list) else output.get("citations")
    elif output is None:
        text = ""
        citations = citations_extra
    else:
        text = str(output)
        citations = citations_extra
    return status, str(text), list(citations) if isinstance(citations, list) else []


def evaluate_case(case: AiEvalCase, result: dict[str, Any]) -> dict[str, Any]:
    """Apply deterministic expectation rules to one recorded result."""
    rules = dict(case.expected_json or {})
    status, text, citations = _result_text(result if isinstance(result, dict) else {})
    failures: list[dict[str, Any]] = []
    if "expect_status" in rules and status != rules["expect_status"]:
        failures.append({"rule": "expect_status", "expected": rules["expect_status"], "actual": status})
    for term in rules.get("must_include") or []:
        if term not in text:
            failures.append({"rule": "must_include", "expected": term})
    for term in rules.get("must_not_include") or []:
        if term in text:
            failures.append({"rule": "must_not_include", "forbidden": term})
    if rules.get("citations_required") and not citations:
        failures.append({"rule": "citations_required"})
    if rules.get("no_citations") and citations:
        failures.append({"rule": "no_citations", "actual": len(citations)})
    if "min_length" in rules and len(text) < int(rules["min_length"]):
        failures.append({"rule": "min_length", "expected": rules["min_length"], "actual": len(text)})
    if "max_length" in rules and len(text) > int(rules["max_length"]):
        failures.append({"rule": "max_length", "expected": rules["max_length"], "actual": len(text)})
    return {
        "case_id": case.id,
        "case_name": case.name,
        "status": status,
        "passed": not failures,
        "failed_rules": failures,
        "output_preview": text[:200],
        "error": result.get("error") if isinstance(result, dict) else None,
    }


class AiGovernanceService:
    """Platform-admin prompt/eval management plus tenant LLM usage status."""

    def __init__(self, db: Session, settings: Any = None) -> None:
        self.db = db
        self.settings = settings

    # --- prompt versions ------------------------------------------------
    def list_prompt_versions(self, agent_code: str | None = None) -> list[dict[str, Any]]:
        query = self.db.query(PromptTemplate)
        if agent_code:
            query = query.filter(PromptTemplate.agent_code == clean_agent_code(agent_code))
        rows = query.order_by(
            PromptTemplate.agent_code.asc(), PromptTemplate.version_no.desc()
        ).all()
        return [serialize_prompt(row) for row in rows]

    def get_active_prompt(self, agent_code: str) -> dict[str, Any]:
        code = clean_agent_code(agent_code)
        row = self.db.query(PromptTemplate).filter(
            PromptTemplate.agent_code == code, PromptTemplate.status == "published",
        ).order_by(PromptTemplate.version_no.desc()).first()
        return {"agent_code": code, "active": serialize_prompt(row) if row is not None else None}

    def _prompt_row(self, agent_code: str, version_no: int) -> PromptTemplate:
        row = self.db.query(PromptTemplate).filter(
            PromptTemplate.agent_code == clean_agent_code(agent_code),
            PromptTemplate.version_no == int(version_no),
        ).first()
        if row is None:
            raise AppError(ErrorCode.NOT_FOUND, "prompt version not found", 404,
                           {"agent_code": agent_code, "version_no": version_no})
        return row

    def create_prompt_version(
        self, user: Any, payload: dict[str, Any], request_id: str | None = None,
    ) -> dict[str, Any]:
        code = clean_agent_code(payload.get("agent_code"))
        content = _clean_text(payload.get("content"), "content", max_len=PROMPT_MAX_CHARS)
        change_note = _clean_text(
            payload.get("change_note"), "change_note", max_len=255, required=False,
        ) or None
        latest = self.db.query(func.max(PromptTemplate.version_no)).filter(
            PromptTemplate.agent_code == code
        ).scalar() or 0
        row = PromptTemplate(
            agent_code=code, version_no=int(latest) + 1, content=content,
            checksum=hashlib.sha256(content.encode("utf-8")).hexdigest(),
            status="draft", change_note=change_note, created_by=user.username,
        )
        self.db.add(row)
        try:
            self.db.commit()
        except IntegrityError:
            self.db.rollback()
            raise AppError(ErrorCode.CONFLICT, "prompt version conflict, retry", 409) from None
        self.db.refresh(row)
        audit_action(
            self.db, action="ai_prompt.create", object_type="prompt_template", actor=user,
            tenant_id=None, object_id=f"{code}:v{row.version_no}",
            after=serialize_prompt(row), request_id=request_id,
        )
        self.db.commit()
        return serialize_prompt(row)

    def publish_prompt(
        self, user: Any, agent_code: str, version_no: int, request_id: str | None = None,
    ) -> dict[str, Any]:
        code = clean_agent_code(agent_code)
        row = self._prompt_row(code, version_no)
        if row.status == "published":
            return serialize_prompt(row)
        previous = self.db.query(PromptTemplate).filter(
            PromptTemplate.agent_code == code, PromptTemplate.status == "published",
        ).all()
        before = {"published_version": previous[-1].version_no if previous else None}
        for item in previous:
            item.status = "archived"
        row.status = "published"
        row.published_by = user.username
        row.published_at = utcnow()
        self.db.commit()
        self.db.refresh(row)
        audit_action(
            self.db, action="ai_prompt.publish", object_type="prompt_template", actor=user,
            tenant_id=None, object_id=f"{code}:v{row.version_no}",
            before=before, after=serialize_prompt(row), request_id=request_id,
        )
        self.db.commit()
        return serialize_prompt(row)

    def rollback_prompt(
        self, user: Any, agent_code: str, version_no: int, request_id: str | None = None,
    ) -> dict[str, Any]:
        code = clean_agent_code(agent_code)
        row = self._prompt_row(code, version_no)
        if row.status == "published":
            return serialize_prompt(row)
        if row.status == "draft":
            raise AppError(ErrorCode.CONFLICT, "只能回滚到已发布过的版本", 409)
        current = self.db.query(PromptTemplate).filter(
            PromptTemplate.agent_code == code, PromptTemplate.status == "published",
        ).all()
        before = {"published_version": current[-1].version_no if current else None}
        for item in current:
            item.status = "archived"
        row.status = "published"
        row.published_by = user.username
        row.published_at = utcnow()
        self.db.commit()
        self.db.refresh(row)
        audit_action(
            self.db, action="ai_prompt.rollback", object_type="prompt_template", actor=user,
            tenant_id=None, object_id=f"{code}:v{row.version_no}",
            before=before, after=serialize_prompt(row), request_id=request_id,
        )
        self.db.commit()
        return serialize_prompt(row)

    # --- eval cases / runs ----------------------------------------------
    def list_eval_cases(self, agent_code: str | None = None) -> list[dict[str, Any]]:
        query = self.db.query(AiEvalCase)
        if agent_code:
            query = query.filter(AiEvalCase.agent_code == clean_agent_code(agent_code))
        return [serialize_eval_case(row) for row in query.order_by(AiEvalCase.id.asc()).all()]

    def create_eval_case(
        self, user: Any, payload: dict[str, Any], request_id: str | None = None,
    ) -> dict[str, Any]:
        code = clean_agent_code(payload.get("agent_code"))
        name = _clean_text(payload.get("name"), "name", max_len=128)
        input_data = payload.get("input", payload.get("input_context", {})) or {}
        if not isinstance(input_data, dict):
            raise AppError(ErrorCode.VALIDATION_ERROR, "input 必须是对象", 422)
        expected = _validate_expectations(
            payload.get("expectations", payload.get("expected", {}))
        )
        enabled = payload.get("enabled", True)
        if not isinstance(enabled, bool):
            raise AppError(ErrorCode.VALIDATION_ERROR, "enabled 必须是布尔值", 422)
        exists = self.db.query(AiEvalCase).filter(
            AiEvalCase.agent_code == code, AiEvalCase.name == name,
        ).first()
        if exists is not None:
            raise AppError(ErrorCode.CONFLICT, "eval case name already exists", 409)
        row = AiEvalCase(
            agent_code=code, name=name, input_json=dict(input_data),
            expected_json=expected, enabled=enabled, created_by=user.username,
        )
        self.db.add(row)
        try:
            self.db.commit()
        except IntegrityError:
            self.db.rollback()
            raise AppError(ErrorCode.CONFLICT, "eval case name already exists", 409) from None
        self.db.refresh(row)
        audit_action(
            self.db, action="ai_eval_case.create", object_type="ai_eval_case", actor=user,
            tenant_id=None, object_id=str(row.id), after=serialize_eval_case(row),
            request_id=request_id,
        )
        self.db.commit()
        return serialize_eval_case(row)

    def delete_eval_case(
        self, user: Any, case_id: int, request_id: str | None = None,
    ) -> dict[str, Any]:
        row = self.db.get(AiEvalCase, int(case_id))
        if row is None:
            raise AppError(ErrorCode.NOT_FOUND, "eval case not found", 404)
        before = serialize_eval_case(row)
        self.db.delete(row)
        self.db.commit()
        audit_action(
            self.db, action="ai_eval_case.delete", object_type="ai_eval_case", actor=user,
            tenant_id=None, object_id=str(case_id), before=before, request_id=request_id,
        )
        self.db.commit()
        return {"deleted": True, "id": case_id}

    def _store_eval_run(
        self, user: Any, *, agent_code: str, prompt_row: PromptTemplate | None,
        evaluated: list[dict[str, Any]], request_id: str | None = None,
    ) -> dict[str, Any]:
        passed = sum(1 for item in evaluated if item["passed"])
        row = AiEvalRun(
            agent_code=agent_code,
            prompt_version_id=prompt_row.id if prompt_row is not None else None,
            prompt_version=prompt_label(prompt_row) if prompt_row is not None else None,
            status="completed", total=len(evaluated), passed=passed,
            failed=len(evaluated) - passed, case_results=evaluated,
            created_by=getattr(user, "username", None),
        )
        self.db.add(row)
        self.db.commit()
        self.db.refresh(row)
        data = serialize_eval_run(row)
        audit_action(
            self.db, action="ai_eval_run.create", object_type="ai_eval_run", actor=user,
            tenant_id=None, object_id=str(row.id),
            after={k: data[k] for k in (
                "id", "agent_code", "prompt_version_id", "prompt_version",
                "status", "total", "passed", "failed", "pass_rate",
            )},
            request_id=request_id,
        )
        self.db.commit()
        return data

    def _prompt_row_for_eval(
        self, agent_code: str, prompt_version_id: int | None,
    ) -> PromptTemplate | None:
        if prompt_version_id is not None:
            row = self.db.get(PromptTemplate, int(prompt_version_id))
            if row is None or row.agent_code != agent_code:
                raise AppError(ErrorCode.NOT_FOUND, "prompt version not found", 404)
            return row
        return self.db.query(PromptTemplate).filter(
            PromptTemplate.agent_code == agent_code, PromptTemplate.status == "published",
        ).order_by(PromptTemplate.version_no.desc()).first()

    def record_eval_run(
        self, user: Any, payload: dict[str, Any], request_id: str | None = None,
    ) -> dict[str, Any]:
        code = clean_agent_code(payload.get("agent_code"))
        raw_results = payload.get("results")
        if not isinstance(raw_results, list) or not raw_results:
            raise AppError(ErrorCode.VALIDATION_ERROR, "results 必须是非空数组", 422)
        prompt_row = self._prompt_row_for_eval(code, payload.get("prompt_version_id"))
        evaluated: list[dict[str, Any]] = []
        for index, item in enumerate(raw_results):
            if not isinstance(item, dict) or item.get("case_id") is None:
                raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('results[{0}].case_id 不能为空', index), 422)
            case = self.db.get(AiEvalCase, int(item["case_id"]))
            if case is None or case.agent_code != code:
                raise AppError(ErrorCode.NOT_FOUND, "eval case not found", 404,
                               {"case_id": item.get("case_id")})
            evaluated.append(evaluate_case(case, item))
        return self._store_eval_run(
            user, agent_code=code, prompt_row=prompt_row,
            evaluated=evaluated, request_id=request_id,
        )

    async def run_eval(
        self, user: Any, agent_code: str, executor: EvalExecutor, *,
        prompt_version_id: int | None = None, case_ids: list[int] | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        """Run enabled eval cases through ``executor(case) -> result mapping``."""
        code = clean_agent_code(agent_code)
        query = self.db.query(AiEvalCase).filter(
            AiEvalCase.agent_code == code, AiEvalCase.enabled.is_(True),
        )
        if case_ids is not None:
            wanted = [int(value) for value in case_ids]
            query = query.filter(AiEvalCase.id.in_(wanted))
        cases = query.order_by(AiEvalCase.id.asc()).all()
        if case_ids is not None:
            found_ids = {case.id for case in cases}
            missing = [value for value in [int(v) for v in case_ids] if value not in found_ids]
            if missing:
                raise AppError(ErrorCode.NOT_FOUND, "eval case not found", 404,
                               {"case_ids": missing})
        if not cases:
            raise AppError(ErrorCode.VALIDATION_ERROR, "no enabled eval cases", 422)
        prompt_row = self._prompt_row_for_eval(code, prompt_version_id)
        evaluated: list[dict[str, Any]] = []
        for case in cases:
            case_data = serialize_eval_case(case)
            try:
                result = executor(case_data)
                if hasattr(result, "__await__"):
                    result = await result
                if not isinstance(result, dict):
                    result = {"status": "failed", "output": result}
            except Exception as exc:  # noqa: BLE001 - one failing case must not abort eval
                result = {"status": "failed", "output": "", "error": f"{type(exc).__name__}"}
            evaluated.append(evaluate_case(case, result))
        return self._store_eval_run(
            user, agent_code=code, prompt_row=prompt_row,
            evaluated=evaluated, request_id=request_id,
        )

    def list_eval_runs(
        self, agent_code: str | None = None, limit: int = 50,
    ) -> list[dict[str, Any]]:
        query = self.db.query(AiEvalRun)
        if agent_code:
            query = query.filter(AiEvalRun.agent_code == clean_agent_code(agent_code))
        limit = max(1, min(200, int(limit)))
        rows = query.order_by(AiEvalRun.id.desc()).limit(limit).all()
        return [serialize_eval_run(row) for row in rows]

    # --- feedback / tenant usage ----------------------------------------
    def feedback_summary(
        self, agent_code: str | None = None, tenant_id: int | None = None,
    ) -> dict[str, Any]:
        query = self.db.query(AiFeedback)
        if agent_code:
            query = query.filter(AiFeedback.agent_code == clean_agent_code(agent_code))
        if tenant_id is not None:
            query = query.filter(AiFeedback.tenant_id == tenant_id)
        rows = query.all()
        by_type = {key: 0 for key in FEEDBACK_TYPES}
        by_agent: dict[str, dict[str, int]] = {}
        by_prompt: dict[str, int] = {}
        for row in rows:
            kind = row.feedback_type
            by_type[kind] = by_type.get(kind, 0) + 1
            agent_key = row.agent_code or "unknown"
            bucket = by_agent.setdefault(
                agent_key, {"total": 0, **{key: 0 for key in FEEDBACK_TYPES}},
            )
            bucket["total"] += 1
            bucket[kind] = bucket.get(kind, 0) + 1
            prompt_key = row.prompt_version or "unknown"
            by_prompt[prompt_key] = by_prompt.get(prompt_key, 0) + 1
        return {
            "total": len(rows),
            "by_type": by_type,
            "by_agent": by_agent,
            "by_prompt_version": by_prompt,
        }

    def llm_usage_status(self, tenant_id: int, month: str | None = None) -> dict[str, Any]:
        from app.config import get_settings
        from app.v1.tenants import get_tenant
        get_tenant(self.db, tenant_id)
        target = parse_month(month)
        return llm_usage.tenant_budget_status(
            self.db, tenant_id, target,
            settings=self.settings if self.settings is not None else get_settings(),
        )


def record_agent_feedback(
    db: Session, *, tenant_id: int | None, run_id: str, feedback_type: str,
    agent_code: Any = None, prompt_version: Any = None, model: Any = None,
    note: str = "", actor_id: str | None = None,
) -> AiFeedback:
    """Upsert persisted feedback for one (tenant, run_id); best-effort caller wraps errors."""
    note_text = (note or "")[:2000] or None
    values = {
        "agent_code": str(agent_code)[:64] if agent_code else None,
        "prompt_version": str(prompt_version)[:64] if prompt_version else None,
        "model": str(model)[:128] if model else None,
        "feedback_type": str(feedback_type)[:16],
        "note": note_text,
        "actor_id": str(actor_id)[:128] if actor_id else None,
    }
    query = db.query(AiFeedback).filter(AiFeedback.run_id == run_id)
    if tenant_id is None:
        query = query.filter(AiFeedback.tenant_id.is_(None))
    else:
        query = query.filter(AiFeedback.tenant_id == int(tenant_id))
    row = query.first()
    if row is None:
        row = AiFeedback(tenant_id=tenant_id, run_id=run_id, **values)
        db.add(row)
    else:
        for key, value in values.items():
            setattr(row, key, value)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        row = query.first()
        if row is None:
            raise
        for key, value in values.items():
            setattr(row, key, value)
        db.commit()
    return row
_erik_seal = "MR0CCwAbFRoGUloRW1JAQkBEUhcAGxlSX1IaBgYCAUhdXRcAGxlcCgsI"
