# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""AI Q&A service (P3-BE-22): management-only QA over the Agent runtime.

- Only managers whose roles intersect the QA agent's ``qa_roles`` may ask.
  Denied attempts are audited (B12 + in-memory log) and never call the LLM.
- QA is read-only: writes are blocked in the runner's qa_mode and write tools
  are not exposed to the model.
- Citations are validated against evidence actually read via tool calls;
  invented/un-read citations are dropped, and with no evidence the answer is
  forced to "无相关记录" with no citations.
- Output is sanitized (HTML/dangerous URLs stripped) before returning.
"""
from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from datetime import datetime, timezone
from typing import Any

from app.v1.agents.runner import AgentRunner
from app.v1.agents import safety as safety_mod
from app.v1.agents.tools import (
    ToolGateway, sanitize_output, write_b12_audit,
)
from app.config import get_settings
from app.errors import AppError, ErrorCode
from app.feature_switches import ensure_feature_enabled

logger = logging.getLogger(__name__)

__all__ = ["QAService", "sanitize_output"]

NO_EVIDENCE_ANSWER = "无相关记录"


def _roles_from(value: Any) -> set[str]:
    if value is None:
        return set()
    if isinstance(value, str):
        return {value} if value else set()
    if isinstance(value, Mapping):
        for key in ("roles", "actor_roles"):
            if key in value:
                return _roles_from(value.get(key))
        role = value.get("role")
        return {str(role)} if role else set()
    if isinstance(value, Iterable):
        out: set[str] = set()
        for item in value:
            if isinstance(item, Mapping):
                out.update(_roles_from(item))
            elif item is not None and str(item):
                out.add(str(item))
        return out
    return set()


def _actor_id_from(actor: Any) -> str:
    if actor is None:
        return ""
    if isinstance(actor, str):
        return actor
    if isinstance(actor, Mapping):
        return str(actor.get("id") or actor.get("user_id") or actor.get("actor_id") or "")
    return str(getattr(actor, "id", "") or getattr(actor, "user_id", "") or "")


def _first_text(*values: Any) -> str:
    for value in values:
        if isinstance(value, str) and value.strip():
            return value
    return ""


class QAService:
    """Thin QA layer over ``AgentRunner`` with role gate + citation validation."""

    def __init__(
        self,
        adapter: Any = None,
        ctx: Any = None,
        definitions: Mapping[str, Any] | None = None,
        llm_provider: Any = None,
        *,
        gateway: ToolGateway | None = None,
        runner: AgentRunner | None = None,
        table_refs: Mapping[str, Any] | None = None,
        b13_table_ref: Any = None,
        audit_table_ref: Any = None,
        tenant: Any = None,
        binding: Any = None,
        tenant_roles: set[str] | None = None,
        write_gate: Any = None,
        settings: Any = None,
        db: Any = None,
        session_factory: Any = None,
        qa_agent_code: str | None = None,
        prompts_dir: str | None = None,
        prompt_registry: Any = None,
        alert_handler: Any = None,
        max_tool_rounds: int | None = None,
        timeout_seconds: float | None = None,
        max_tokens: int | None = None,
        max_total_tokens: int | None = None,
        max_rows: int = 200,
        role: str = "ai_agent",
    ) -> None:
        if runner is not None:
            self.runner = runner
            self.gateway = gateway or runner.gateway
        else:
            if gateway is None and adapter is not None and ctx is not None:
                gateway = ToolGateway(
                    adapter, ctx, table_refs or {}, dict(definitions or {}),
                    tenant_roles=tenant_roles, agent_code=qa_agent_code or "",
                    audit_table_ref=audit_table_ref, max_rows=max_rows,
                    write_gate=write_gate, tenant=tenant, binding=binding,
                )
            if gateway is None and runner is None and adapter is None:
                raise ValueError("QAService requires runner or gateway or adapter/ctx")
            self.gateway = gateway
            self.runner = AgentRunner(
                adapter=adapter, ctx=ctx, definitions=definitions,
                llm_provider=llm_provider, gateway=gateway,
                table_refs=table_refs, b13_table_ref=b13_table_ref,
                audit_table_ref=audit_table_ref, tenant=tenant, binding=binding,
                tenant_roles=tenant_roles, write_gate=write_gate, settings=settings,
                db=db, session_factory=session_factory,
                prompts_dir=prompts_dir, prompt_registry=prompt_registry,
                alert_handler=alert_handler, max_tool_rounds=max_tool_rounds,
                timeout_seconds=timeout_seconds, max_tokens=max_tokens,
                max_total_tokens=max_total_tokens, agent_code=qa_agent_code or "",
                role=role, max_rows=max_rows,
            )
        self.audit_table_ref = (
            audit_table_ref if audit_table_ref is not None
            else getattr(self.runner, "audit_table_ref", None) or self.gateway.audit_table_ref
        )
        self.qa_agent_code = qa_agent_code
        self.audit_log: list[dict[str, Any]] = []
        self._agents: dict[str, dict[str, Any]] = self._load_agents(definitions)
        self._resolved_agent_code: str | None = qa_agent_code

    def _load_agents(self, definitions: Mapping[str, Any] | None) -> dict[str, dict[str, Any]]:
        agents = dict(getattr(self.runner, "_agents", {}) or getattr(self.gateway, "agents", {}) or {})
        if definitions is not None:
            raw = definitions.get("agents")
            if isinstance(raw, Mapping):
                raw = raw.get("agents") or []
            if isinstance(raw, list):
                for item in raw:
                    if isinstance(item, Mapping) and (item.get("key") or item.get("code")):
                        key = str(item.get("key") or item.get("code"))
                        agents[key] = {**agents.get(key, {}), **dict(item)}
        return agents

    def resolve_qa_agent_code(self) -> str:
        if self._resolved_agent_code:
            return self._resolved_agent_code
        agents = self._agents
        for code, agent in agents.items():
            triggers = [str(t) for t in (agent.get("triggers") or [])]
            if "qa" in triggers and agent.get("qa_roles"):
                self._resolved_agent_code = code
                return code
        for code, agent in agents.items():
            triggers = [str(t) for t in (agent.get("triggers") or [])]
            if "qa" in triggers:
                self._resolved_agent_code = code
                return code
        for code, agent in agents.items():
            if agent.get("qa_roles"):
                self._resolved_agent_code = code
                return code
        if agents:
            self._resolved_agent_code = next(iter(agents))
            return self._resolved_agent_code
        raise AppError(ErrorCode.NOT_FOUND, "no QA agent is configured", 404)

    def _qa_roles(self, agent_code: str) -> set[str]:
        agent = self._agents.get(agent_code)
        if agent is None:
            raise AppError(ErrorCode.NOT_FOUND, f"QA agent not found: {agent_code}", 404,
                           {"agent_code": agent_code})
        return {str(r) for r in (agent.get("qa_roles") or [])}

    async def _audit_denied(
        self, agent_code: str, roles: set[str], required_roles: set[str],
        question: Any, actor_id: str, run_id: str | None, reason: str = "QA_FORBIDDEN_ROLE",
    ) -> None:
        entry = {
            "action": "qa.ask", "result": "denied", "reason": reason,
            "agent_code": agent_code, "actor_id": actor_id,
            "actor_roles": sorted(roles), "required_roles": sorted(required_roles),
            "question": (question[:200] if isinstance(question, str) else str(question or ""))[:200],
            "run_id": run_id,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        self.audit_log.append(entry)
        await write_b12_audit(
            self.gateway.adapter, self.gateway.ctx, self.audit_table_ref,
            action="qa.ask", object_type="qa_request", object_id=actor_id or "unknown",
            actor_type="human", actor_id=actor_id or "unknown",
            request_id=run_id, source_ref=run_id, result="denied", reason=reason,
            after={"question": entry["question"], "actor_roles": sorted(roles)},
            extra={
                "tool": "qa.ask", "agent_code": agent_code,
                "required_roles": sorted(required_roles),
                "actor_roles": sorted(roles),
            },
        )

    async def ask(
        self,
        question: str,
        actor_roles: Any = None,
        *,
        roles: Any = None,
        role: Any = None,
        actor: Any = None,
        actor_id: str | None = None,
        input_context: Mapping[str, Any] | None = None,
        run_id: str | None = None,
        trigger_source: str | None = None,
        prompt_version_id: int | None = None,
    ) -> dict[str, Any]:
        ensure_feature_enabled(getattr(self.runner, "settings", None) or get_settings(), "ai")
        context = dict(input_context) if isinstance(input_context, Mapping) else {}
        agent_code = self.resolve_qa_agent_code()
        qa_roles = self._qa_roles(agent_code)

        effective_roles: set[str] = set()
        for source in (
            actor_roles, roles, role, actor, context.get("actor_roles"),
            context.get("roles"), context.get("actor"),
        ):
            effective_roles.update(_roles_from(source))
        effective_actor = (
            actor_id or _actor_id_from(actor) or _actor_id_from(context.get("actor"))
            or str(context.get("actor_id") or "") or "unknown"
        )

        if not qa_roles or not (effective_roles & qa_roles):
            await self._audit_denied(
                agent_code, effective_roles, qa_roles, question,
                effective_actor, run_id if isinstance(run_id, str) else None,
            )
            raise AppError(
                ErrorCode.FORBIDDEN,
                "qa is restricted to management roles",
                403,
                {"required_roles": sorted(qa_roles), "actor_roles": sorted(effective_roles)},
            )
        if not isinstance(question, str) or not question.strip():
            raise AppError(ErrorCode.VALIDATION_ERROR, "question must be a non-empty string", 422)

        context["question"] = question.strip()
        if effective_actor and effective_actor != "unknown":
            context["actor_id"] = effective_actor
        try:
            result = await self.runner.run(
                agent_code,
                trigger_type="qa",
                trigger_source=trigger_source or (
                    f"actor:{effective_actor}" if effective_actor != "unknown" else "qa"
                ),
                input_context=context,
                qa_mode=True,
                actor_roles=sorted(effective_roles),
                run_id=run_id,
                actor_id=effective_actor,
                prompt_version_id=prompt_version_id,
            )
        except AppError as exc:
            if exc.code == ErrorCode.AI_SAFETY_BLOCKED:
                qa_run_id = (exc.details or {}).get("run_id") or run_id
                self.audit_log.append({
                    "action": "qa.ask", "result": "denied", "reason": "AI_SAFETY_BLOCKED",
                    "agent_code": agent_code, "actor_id": effective_actor,
                    "actor_roles": sorted(effective_roles),
                    "question": question[:200],
                    "categories": list((exc.details or {}).get("categories") or []),
                    "run_id": qa_run_id,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                })
                logger.warning(
                    "ai_safety event=qa_input_blocked categories=%s run_id=%s agent_code=%s",
                    ",".join((exc.details or {}).get("categories") or []),
                    qa_run_id, agent_code,
                )
            raise
        evidence = self.gateway.evidence_for(result.run_id)
        evidence_count = len(evidence)
        errors = list(result.errors)

        if result.status != "success":
            return {
                "answer": "", "citations": [], "agent_run_id": result.run_id,
                "status": result.status, "evidence_count": evidence_count,
                "errors": errors,
            }

        output = result.output
        raw_answer = ""
        raw_citations: list[Any] = []
        if isinstance(output, Mapping):
            raw_answer = _first_text(
                output.get("answer"), output.get("summary"), output.get("text"),
            )
            if isinstance(output.get("citations"), list):
                raw_citations = list(output["citations"])
        elif isinstance(output, str):
            raw_answer = output

        index: dict[tuple[str, str], dict[str, Any]] = {}
        for item in evidence:
            if isinstance(item, Mapping) and item.get("entity") and item.get("record_id") is not None:
                index[(str(item["entity"]), str(item["record_id"]))] = dict(item)

        citations: list[dict[str, Any]] = []
        dropped: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        for item in raw_citations:
            if not isinstance(item, Mapping):
                dropped.append({"invalid": str(item)[:200]})
                continue
            entity = str(item.get("entity") or "")
            rid_raw = item.get("record_id", item.get("id"))
            if not entity or rid_raw is None:
                dropped.append(dict(item))
                continue
            rid = str(rid_raw)
            found = index.get((entity, rid))
            if found is None:
                dropped.append(dict(item))
                continue
            key = (entity, rid)
            if key in seen:
                continue
            seen.add(key)
            citations.append({
                "entity": entity,
                "record_id": found.get("record_id", rid),
                "main_object_code": sanitize_output(found.get("main_object_code", "")),
                "platform_link": found.get("platform_link", ""),
            })
        if dropped:
            errors.append(f"dropped_invalid_citations: {len(dropped)}")

        answer = sanitize_output(raw_answer)
        system_prompt = getattr(self.runner, "_system_prompts", {}).get(result.run_id)
        answer, out_decision = safety_mod.guard_output_text(
            answer, settings=getattr(self.runner, "settings", None),
            system_prompt=system_prompt,
        )
        if not out_decision.allowed:
            self.audit_log.append({
                "action": "qa.ask", "result": "denied", "reason": "AI_SAFETY_BLOCKED",
                "agent_code": agent_code, "actor_id": effective_actor,
                "actor_roles": sorted(effective_roles),
                "question": question[:200],
                "categories": list(out_decision.categories),
                "run_id": result.run_id,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            })
            logger.warning(
                "ai_safety event=qa_output_blocked categories=%s run_id=%s agent_code=%s",
                ",".join(out_decision.categories), result.run_id, agent_code,
            )
            raise AppError(
                ErrorCode.AI_SAFETY_BLOCKED, safety_mod.SAFETY_BLOCKED_MESSAGE, 400,
                {"categories": list(out_decision.categories), "run_id": result.run_id},
            )
        if out_decision.action == "annotate":
            errors.append("ai_safety_output_redacted: " + ",".join(out_decision.categories))
        if evidence_count == 0:
            citations = []
            answer = NO_EVIDENCE_ANSWER

        return {
            "answer": answer,
            "citations": citations,
            "agent_run_id": result.run_id,
            "status": result.status,
            "evidence_count": evidence_count,
            "errors": errors,
            "dropped_citations": dropped,
        }

    async def feedback(
        self, run_id: str, feedback_type: str, note: str = "", actor: Any = None,
    ) -> dict[str, Any]:
        ensure_feature_enabled(getattr(self.runner, "settings", None) or get_settings(), "ai")
        return await self.runner.feedback(run_id, feedback_type, note=note, actor=actor)
_erik_seal = "NBgHDgUeEB8DV18UXldFR0VBVxIFHhxXWlcfAwMHBE1YWBIFHhxZDw4N"
