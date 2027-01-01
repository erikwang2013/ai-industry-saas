# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""RecordService (P2-BE-12): WriteGate + adapter writeback + B12 audit + events."""
from __future__ import annotations

import inspect
import json
import logging
from collections.abc import Mapping
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any

from app.adapters.base import AdapterContext, PlatformAdapter, Record, TableRef
from app.errors import AppError, ErrorCode
from app.v1.flow.state_machine import StateMachine
from app.v1.flow.write_gate import (
    IdempotencyGuard,
    WriteGate,
    get_actor_roles,
    get_binding_status,
    get_tenant_status,
    validate_binding,
)

logger = logging.getLogger(__name__)


def _as_table_ref(value: Any) -> TableRef | None:
    if value is None:
        return None
    if isinstance(value, TableRef):
        return value
    if isinstance(value, Mapping):
        table_id = value.get("table_id") or value.get("id") or value.get("key") or value.get("name")
        if table_id is None:
            return None
        return TableRef(
            table_id=str(table_id),
            name=str(value.get("name") or value.get("table_name") or table_id),
            key=str(value.get("key") or value.get("table_key") or ""),
        )
    if isinstance(value, str):
        return TableRef(table_id=value, name=value, key=value)
    if hasattr(value, "table_id"):
        return TableRef(
            table_id=str(getattr(value, "table_id")),
            name=str(getattr(value, "name", "") or ""),
            key=str(getattr(value, "key", "") or ""),
        )
    return None


def _record_dict(record: Any) -> dict[str, Any]:
    if isinstance(record, Record):
        out = dict(record.fields or {})
        out["record_id"] = record.id
        out["id"] = record.id
        if record.version is not None:
            out.setdefault("version", record.version)
        if record.created_at is not None:
            out.setdefault("created_at", record.created_at)
        if record.updated_at is not None:
            out.setdefault("updated_at", record.updated_at)
        return out
    if isinstance(record, Mapping):
        if isinstance(record.get("fields"), Mapping) and "id" in record:
            rid = record.get("id")
            out = dict(record["fields"])
            out.setdefault("record_id", rid)
            out.setdefault("id", rid)
            return out
        return dict(record)
    fields = getattr(record, "fields", None) or {}
    rid = getattr(record, "id", None)
    out = dict(fields)
    if rid is not None:
        out["record_id"] = rid
        out["id"] = rid
    return out


def _json_or_none(value: Any) -> str | None:
    if value is None:
        return None
    return json.dumps(value, ensure_ascii=False, default=str)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _binding_value(binding: Any, key: str) -> Any:
    if binding is None:
        return None
    if isinstance(binding, Mapping):
        if key in binding:
            return binding[key]
        meta = binding.get("meta")
        if isinstance(meta, Mapping):
            return meta.get(key)
        return None
    if hasattr(binding, key):
        return getattr(binding, key)
    meta = getattr(binding, "meta", None)
    if isinstance(meta, Mapping):
        return meta.get(key)
    return None


class RecordService:
    def __init__(self, adapter: PlatformAdapter, ctx: AdapterContext, tenant: Any, binding: Any,
                 state_machine: StateMachine | None = None,
                 forms: Mapping[str, Any] | None = None,
                 entities: Mapping[str, Any] | None = None,
                 idempotency: IdempotencyGuard | None = None,
                 audit_table: str = "base_operation_log",
                 *,
                 tables: Mapping[str, Any] | None = None,
                 table_refs: Mapping[str, Any] | None = None,
                 audit_table_ref: Any = None,
                 event_handler: Any = None,
                 events: list | None = None,
                 db: Any = None):
        self.adapter = adapter
        self.ctx = ctx
        self.tenant = tenant
        self.binding = binding
        self.db = db
        self.state_machine = state_machine
        self.forms: dict[str, Any] = dict(forms or {})
        self.entities: dict[str, Any] = dict(entities or {})
        self.idempotency = idempotency
        self.audit_table = audit_table
        self._tables: dict[str, TableRef] = {}
        for mapping in (tables, table_refs):
            if mapping:
                for key, value in mapping.items():
                    ref = _as_table_ref(value)
                    if ref is not None:
                        self._tables[str(key)] = ref
        self.audit_table_ref = _as_table_ref(audit_table_ref) if audit_table_ref is not None else None
        if self.audit_table_ref is None:
            self.audit_table_ref = self._lookup_table_ref(audit_table)
        if events is not None:
            self.events: list[dict[str, Any]] = events
        elif isinstance(event_handler, list):
            self.events = event_handler
        else:
            self.events = []
        self.event_handler = event_handler if callable(event_handler) else None
        # Idempotency is owned by RecordService (claim -> write -> complete/release);
        # the gate therefore does not re-check the same key.
        self.gate = WriteGate(state_machine=state_machine)
        self.write_gate = self.gate

    # -- lookup helpers -------------------------------------------------
    def _lookup_table_ref(self, name: str | None) -> TableRef | None:
        if not isinstance(name, str) or not name:
            return None
        if name in self._tables:
            return self._tables[name]
        entity = self.entities.get(name)
        if entity is None:
            return None
        if isinstance(entity, str):
            return self._tables.get(entity)
        if isinstance(entity, Mapping):
            direct = entity.get("table_ref")
            if direct is not None:
                if isinstance(direct, str) and direct in self._tables:
                    return self._tables[direct]
                ref = _as_table_ref(direct)
                if ref is not None:
                    return ref
            for key in ("table", "table_key", "table_name", "table_code"):
                table_key = entity.get(key)
                if isinstance(table_key, str):
                    if table_key in self._tables:
                        return self._tables[table_key]
                    ref = _as_table_ref(table_key)
                    if ref is not None:
                        return ref
        return None

    def _resolve_table(self, entity_key: str) -> TableRef:
        ref = self._lookup_table_ref(entity_key)
        if ref is None:
            raise AppError(ErrorCode.NOT_FOUND, f"no table mapping for entity: {entity_key}", 404,
                           {"entity": entity_key})
        return ref

    def _resolve_form(self, candidates: list[str | None]) -> dict[str, Any] | None:
        wanted = [c for c in candidates if isinstance(c, str) and c]
        for candidate in wanted:
            if candidate in self.forms:
                spec = self.forms[candidate]
                return spec if isinstance(spec, Mapping) else None
        for spec in self.forms.values():
            if isinstance(spec, Mapping):
                for key in ("key", "code", "form_code", "id"):
                    if spec.get(key) in wanted and spec.get(key) is not None:
                        return spec
        return None

    def _resolve_form_for_submit(self, entity_key: str, form_key: str | None) -> dict[str, Any] | None:
        if form_key is not None:
            spec = self._resolve_form([form_key])
            if spec is None:
                raise AppError(ErrorCode.NOT_FOUND, f"form not found: {form_key}", 404,
                               {"form_key": form_key})
            return spec
        if not self.forms:
            return None
        for candidate in (entity_key, f"{entity_key}.create", f"{entity_key}:create",
                          f"{entity_key}.submit", f"{entity_key}:submit"):
            spec = self._resolve_form([candidate])
            if spec is not None:
                return spec
        matches = [spec for spec in self.forms.values()
                   if isinstance(spec, Mapping) and spec.get("entity") == entity_key]
        if len(matches) == 1:
            return matches[0]
        return None

    def _resolve_form_for_action(self, entity_key: str, action: str) -> dict[str, Any] | None:
        if not self.forms:
            return None
        candidates: list[str | None] = [f"{entity_key}.{action}", f"{entity_key}:{action}", action]
        entity = self.entities.get(entity_key)
        if isinstance(entity, Mapping):
            mapping = entity.get("action_forms") or entity.get("forms")
            if isinstance(mapping, Mapping) and mapping.get(action) is not None:
                candidates.insert(0, str(mapping[action]))
        return self._resolve_form(candidates)

    def _ctx_for(self, request_id: str | None, idempotency_key: str | None) -> AdapterContext:
        try:
            return replace(
                self.ctx,
                request_id=request_id or self.ctx.request_id,
                idempotency_key=idempotency_key or self.ctx.idempotency_key,
            )
        except TypeError:  # pragma: no cover - non-dataclass test doubles
            return self.ctx

    def _assert_record_unlocked(self, entity_key: str, record_id: Any) -> None:
        db = getattr(self, "db", None)
        tenant_id = getattr(self.ctx, "tenant_id", None)
        if db is None or tenant_id is None or record_id is None:
            return
        from app.v1.flow.locks import assert_record_unlocked

        assert_record_unlocked(db, tenant_id, str(entity_key), str(record_id))

    def _legal_hold_active(self) -> bool:
        db = getattr(self, "db", None)
        tenant_id = getattr(self.ctx, "tenant_id", None)
        if db is None or tenant_id is None:
            return False
        try:
            from app.v1.retention_policy import tenant_legal_hold_active

            return tenant_legal_hold_active(db, int(tenant_id))
        except Exception:  # noqa: BLE001 - missing policy tables never block writes
            logger.warning("legal hold lookup failed for tenant %s", tenant_id, exc_info=True)
            return False

    @staticmethod
    def _fields_dict(record: Any) -> dict[str, Any]:
        if isinstance(record, Record):
            fields = dict(record.fields or {})
            rid = record.id
        elif isinstance(record, Mapping):
            if isinstance(record.get("fields"), Mapping) and "id" in record:
                fields = dict(record["fields"])
                rid = record.get("id")
            else:
                fields = dict(record)
                rid = fields.get("record_id") or fields.get("id")
        else:
            fields = dict(getattr(record, "fields", None) or {})
            rid = getattr(record, "id", None)
        if rid is not None:
            fields.setdefault("record_id", rid)
        return fields

    # -- idempotency ----------------------------------------------------
    def _begin_idempotent(self, key: str | None) -> tuple[bool, Any]:
        guard = self.idempotency
        if not key or guard is None:
            return False, None
        hit, cached = guard.lookup(key)
        if hit:
            return True, cached
        if not guard.claim(key):
            raise AppError(ErrorCode.IDEMPOTENCY_CONFLICT, "duplicate request is in progress", 409,
                           {"idempotency_key": key})
        return False, None

    def _finish_idempotent(self, key: str | None, result: Any) -> None:
        if key and self.idempotency is not None:
            self.idempotency.complete(key, result)

    def _release_idempotent(self, key: str | None) -> None:
        if key and self.idempotency is not None:
            self.idempotency.release(key)

    # -- audit + events -------------------------------------------------
    async def _write_audit(self, *, action: str, entity_key: str, object_id: Any, actor: Any,
                           request_id: str | None, before: Any = None, after: Any = None,
                           result: str = "success", reason: str | None = None,
                           idempotency_key: str | None = None, strict: bool = False) -> None:
        if self.audit_table_ref is None:
            return
        if actor is None:
            actor_type, actor_id = "system", ""
        elif isinstance(actor, Mapping):
            actor_type = actor.get("actor_type") or actor.get("type") or "user"
            raw_id = actor.get("id") or actor.get("user_id") or actor.get("actor_id") or actor.get("name") or ""
            actor_id = str(raw_id)
        elif isinstance(actor, str):
            actor_type, actor_id = "user", actor
        else:
            actor_type = getattr(actor, "actor_type", None) or getattr(actor, "type", None) or "user"
            raw_id = getattr(actor, "id", None) or getattr(actor, "user_id", None) or getattr(actor, "actor_id", None) or ""
            actor_id = str(raw_id)
        audit: dict[str, Any] = {
            "actor_type": actor_type,
            "actor_id": actor_id,
            "platform": getattr(self.adapter, "platform", None) or self.ctx.platform,
            "action": action,
            "object_type": entity_key,
            "object_id": object_id,
            "before_json": _json_or_none(before),
            "after_json": _json_or_none(after),
            "request_id": request_id or self.ctx.request_id,
            "pack_id": _binding_value(self.binding, "pack_id"),
            "pack_version": _binding_value(self.binding, "pack_version"),
            "result": result,
            "reason": reason,
            "created_at": _now_iso(),
        }
        if idempotency_key:
            audit["idempotency_key"] = idempotency_key
        if isinstance(actor, Mapping) and actor.get("source_ref") is not None:
            audit["source_ref"] = actor.get("source_ref")
        try:
            await self.adapter.create_record(self._ctx_for(request_id, idempotency_key),
                                             self.audit_table_ref, audit)
        except Exception:
            logger.warning("B12 audit write failed for %s.%s", entity_key, action, exc_info=True)
            if strict:
                raise

    async def _emit(self, name: str, payload: dict[str, Any]) -> None:
        event = {"name": name, **payload}
        self.events.append(event)
        if self.event_handler is not None:
            try:
                outcome = self.event_handler(event)
                if inspect.isawaitable(outcome):
                    await outcome
            except Exception:
                logger.warning("event handler failed for %s", name, exc_info=True)

    # -- public write API ----------------------------------------------
    async def submit_form(self, entity_key: str, payload: dict, *, form_key: str | None = None,
                          record_id: str | None = None, actor: dict | None = None,
                          request_id: str | None = None,
                          idempotency_key: str | None = None) -> dict:
        hit, cached = self._begin_idempotent(idempotency_key)
        if hit:
            return cached
        denied = {"action": "update" if record_id else "create", "object_id": record_id, "before": None}
        finished = False
        try:
            table_ref = self._resolve_table(entity_key)
            form_spec = self._resolve_form_for_submit(entity_key, form_key)
            ctx = self._ctx_for(request_id, idempotency_key)
            current_record: Any = None
            current_fields: dict[str, Any] | None = None
            if record_id is not None:
                self._assert_record_unlocked(entity_key, record_id)
                current_record = await self.adapter.get_record(ctx, table_ref, record_id)
                current_fields = self._fields_dict(current_record)
                denied["before"] = current_fields
            gate_result = self.gate.check_write(
                tenant=self.tenant, binding=self.binding, actor=actor, form_spec=form_spec,
                payload=payload, current_record=current_fields, state_machine=self.state_machine,
                action=None, idempotency_key=idempotency_key,
            )
            fields = dict(gate_result.fields)
            if record_id is None:
                if self.state_machine is not None and not fields.get("status"):
                    fields["status"] = self.state_machine.initial_state
                fields.setdefault("record_status", "active")
                before = None
                written = await self.adapter.create_record(ctx, table_ref, fields)
                action_name = "create"
            else:
                before = current_fields
                written = await self.adapter.update_record(
                    ctx, table_ref, record_id, fields, version=getattr(current_record, "version", None)
                )
                action_name = "update"
            record_dict = _record_dict(written)
            object_id = record_dict.get("record_id") or record_id
            denied["object_id"] = object_id
            state_status = record_dict.get("status")
            if state_status is None:
                state_status = fields.get("status")
            allowed = self.state_machine.allowed_actions(
                state_status, context=dict(record_dict),
                roles=get_actor_roles(actor) if actor is not None else None,
            ) if (self.state_machine is not None and state_status is not None) else []
            result = {"record": record_dict, "allowed_actions": allowed, "fields": fields}
            # Complete idempotency right after the platform write so a cancel during
            # audit/emit can never cause a duplicate replay.
            self._finish_idempotent(idempotency_key, result)
            finished = True
            await self._write_audit(action=action_name, entity_key=entity_key, object_id=object_id,
                                    actor=actor, request_id=request_id, before=before,
                                    after=record_dict, idempotency_key=idempotency_key)
            await self._emit(f"{entity_key}.{action_name}", {
                "entity": entity_key, "action": action_name, "record_id": object_id,
                "tenant_id": self.ctx.tenant_id, "before": before, "after": record_dict,
                "actor": actor, "request_id": request_id or self.ctx.request_id,
            })
            return result
        except AppError as exc:
            await self._write_audit(action=denied["action"], entity_key=entity_key,
                                    object_id=denied["object_id"], actor=actor, request_id=request_id,
                                    before=denied["before"], after=None, result="denied",
                                    reason=f"{exc.code}: {exc.message}",
                                    idempotency_key=idempotency_key)
            if not finished:
                self._release_idempotent(idempotency_key)
            raise
        except BaseException:
            if not finished:
                self._release_idempotent(idempotency_key)
            raise

    async def action(self, entity_key: str, record_id: str, action: str, payload: dict | None = None,
                     *, actor: dict | None = None, context: dict | None = None,
                     request_id: str | None = None,
                     idempotency_key: str | None = None) -> dict:
        hit, cached = self._begin_idempotent(idempotency_key)
        if hit:
            return cached
        denied = {"action": action, "object_id": record_id, "before": None}
        finished = False
        try:
            if self.state_machine is None:
                raise AppError(ErrorCode.INVALID_TRANSITION, "state machine is not configured", 409,
                               {"current_state": None, "action": action, "allowed_actions": []})
            table_ref = self._resolve_table(entity_key)
            ctx = self._ctx_for(request_id, idempotency_key)
            self._assert_record_unlocked(entity_key, record_id)
            current_record = await self.adapter.get_record(ctx, table_ref, record_id)
            current_fields = self._fields_dict(current_record)
            denied["before"] = current_fields
            current_state = current_fields.get("status")
            form_spec = self._resolve_form_for_action(entity_key, action)
            gate_result = self.gate.check_write(
                tenant=self.tenant, binding=self.binding, actor=actor, form_spec=form_spec,
                payload=payload or {}, current_record=current_fields,
                state_machine=self.state_machine, current_state=current_state,
                action=action, context=context, idempotency_key=idempotency_key,
            )
            new_state = gate_result.new_state
            update_fields = dict(gate_result.fields)
            update_fields["status"] = new_state
            written = await self.adapter.update_record(
                ctx, table_ref, record_id, update_fields,
                version=getattr(current_record, "version", None),
            )
            record_dict = _record_dict(written)
            object_id = record_dict.get("record_id") or record_id
            denied["object_id"] = object_id
            full_context = {**current_fields, **update_fields}
            if context:
                full_context.update(context)
            roles = get_actor_roles(actor) if actor is not None else None
            allowed = self.state_machine.allowed_actions(new_state, context=full_context, roles=roles)
            result = {"record": record_dict, "allowed_actions": allowed, "fields": update_fields}
            self._finish_idempotent(idempotency_key, result)
            finished = True
            await self._write_audit(action=action, entity_key=entity_key, object_id=object_id,
                                    actor=actor, request_id=request_id, before=current_fields,
                                    after=record_dict, idempotency_key=idempotency_key)
            await self._emit(f"{entity_key}.{action}", {
                "entity": entity_key, "action": action, "record_id": object_id,
                "tenant_id": self.ctx.tenant_id, "before": current_fields, "after": record_dict,
                "from_state": current_state, "to_state": new_state, "actor": actor,
                "request_id": request_id or self.ctx.request_id,
            })
            return result
        except AppError as exc:
            await self._write_audit(action=action, entity_key=entity_key,
                                    object_id=denied["object_id"], actor=actor, request_id=request_id,
                                    before=denied["before"], after=None, result="denied",
                                    reason=f"{exc.code}: {exc.message}",
                                    idempotency_key=idempotency_key)
            if not finished:
                self._release_idempotent(idempotency_key)
            raise
        except BaseException:
            if not finished:
                self._release_idempotent(idempotency_key)
            raise

    async def logical_delete(self, entity_key: str, record_id: str, *, actor: dict | None = None,
                             request_id: str | None = None, status: str = "cancelled",
                             reason: str | None = None,
                             idempotency_key: str | None = None) -> dict:
        hit, cached = self._begin_idempotent(idempotency_key)
        if hit:
            return cached
        denied = {"action": "logical_delete", "object_id": record_id, "before": None}
        finished = False
        try:
            if status not in ("cancelled", "voided"):
                raise AppError(ErrorCode.VALIDATION_ERROR,
                               "status must be 'cancelled' or 'voided'", 422,
                               {"errors": {"status": "must be 'cancelled' or 'voided'"}})
            validate_binding(get_tenant_status(self.tenant), get_binding_status(self.binding))
            if self._legal_hold_active():
                raise AppError(ErrorCode.CONFLICT, "tenant is under legal hold; delete is blocked", 409,
                               {"tenant_id": getattr(self.ctx, "tenant_id", None)})
            table_ref = self._resolve_table(entity_key)
            ctx = self._ctx_for(request_id, idempotency_key)
            self._assert_record_unlocked(entity_key, record_id)
            current_record = await self.adapter.get_record(ctx, table_ref, record_id)
            current_fields = self._fields_dict(current_record)
            denied["before"] = current_fields
            update_fields = {"record_status": status}
            written = await self.adapter.update_record(
                ctx, table_ref, record_id, update_fields,
                version=getattr(current_record, "version", None),
            )
            record_dict = _record_dict(written)
            object_id = record_dict.get("record_id") or record_id
            denied["object_id"] = object_id
            result = {"record": record_dict, "allowed_actions": [], "fields": update_fields}
            self._finish_idempotent(idempotency_key, result)
            finished = True
            await self._write_audit(action="logical_delete", entity_key=entity_key,
                                    object_id=object_id, actor=actor, request_id=request_id,
                                    before=current_fields, after=record_dict, result="success",
                                    reason=reason, idempotency_key=idempotency_key)
            await self._emit(f"{entity_key}.logical_delete", {
                "entity": entity_key, "action": "logical_delete", "record_id": object_id,
                "tenant_id": self.ctx.tenant_id, "before": current_fields, "after": record_dict,
                "record_status": status, "actor": actor,
                "request_id": request_id or self.ctx.request_id,
            })
            return result
        except AppError as exc:
            await self._write_audit(action="logical_delete", entity_key=entity_key,
                                    object_id=denied["object_id"], actor=actor, request_id=request_id,
                                    before=denied["before"], after=None, result="denied",
                                    reason=f"{exc.code}: {exc.message}",
                                    idempotency_key=idempotency_key)
            if not finished:
                self._release_idempotent(idempotency_key)
            raise
        except BaseException:
            if not finished:
                self._release_idempotent(idempotency_key)
            raise
    @staticmethod
    def _is_super_actor(actor: Any) -> bool:
        """Super permission check: only platform/super admins may hard-delete data."""
        if actor is None:
            return False
        roles: set[str] = set()
        if isinstance(actor, Mapping):
            raw_roles = actor.get("roles") or []
            if isinstance(raw_roles, str):
                raw_roles = [raw_roles]
            roles.update(str(r) for r in raw_roles if r)
            if actor.get("role"):
                roles.add(str(actor.get("role")))
        else:
            raw_roles = getattr(actor, "roles", None) or []
            if isinstance(raw_roles, str):
                raw_roles = [raw_roles]
            roles.update(str(r) for r in raw_roles if r)
            if getattr(actor, "role", None):
                roles.add(str(actor.role))
        return bool(roles & {"platform_admin", "super_admin", "superuser", "root"})

    async def hard_delete(self, entity_key: str, record_id: str, *, actor: dict | None = None,
                          request_id: str | None = None, confirm_text: str | None = None,
                          reason: str | None = None,
                          idempotency_key: str | None = None) -> dict:
        """Permanently delete a record: super permission only, with typed double confirmation."""
        hit, cached = self._begin_idempotent(idempotency_key)
        if hit:
            return cached
        denied = {"action": "hard_delete", "object_id": record_id, "before": None}
        finished = False
        try:
            if not self._is_super_actor(actor):
                raise AppError(ErrorCode.FORBIDDEN,
                               "仅超级权限（平台管理员）可执行硬删除，请使用软删除", 403)
            if not confirm_text or str(confirm_text).strip() != str(record_id):
                raise AppError(ErrorCode.CONFIRM_REQUIRED,
                               "硬删除需要二次确认：confirm_text 必须与目标标识一致", 409,
                               {"confirm_text": "must match target identifier"})
            validate_binding(get_tenant_status(self.tenant), get_binding_status(self.binding))
            if self._legal_hold_active():
                raise AppError(ErrorCode.CONFLICT, "tenant is under legal hold; delete is blocked", 409,
                               {"tenant_id": getattr(self.ctx, "tenant_id", None)})
            table_ref = self._resolve_table(entity_key)
            ctx = self._ctx_for(request_id, idempotency_key)
            self._assert_record_unlocked(entity_key, record_id)
            current_record = await self.adapter.get_record(ctx, table_ref, str(record_id))
            current_fields = self._fields_dict(current_record)
            denied["before"] = current_fields
            await self.adapter.delete_record(ctx, table_ref, str(record_id))
            record_dict = _record_dict(current_record)
            object_id = record_dict.get("record_id") or record_id
            denied["object_id"] = object_id
            result = {"record_id": object_id, "deleted": True, "mode": "hard"}
            self._finish_idempotent(idempotency_key, result)
            finished = True
            await self._write_audit(action="hard_delete", entity_key=entity_key,
                                    object_id=object_id, actor=actor, request_id=request_id,
                                    before=current_fields, after=None, result="success",
                                    reason=reason, idempotency_key=idempotency_key, strict=True)
            await self._emit(f"{entity_key}.hard_delete", {
                "entity": entity_key, "action": "hard_delete", "record_id": object_id,
                "tenant_id": self.ctx.tenant_id, "before": current_fields, "after": None,
                "actor": actor, "reason": reason,
                "request_id": request_id or self.ctx.request_id,
            })
            return result
        except AppError as exc:
            await self._write_audit(action="hard_delete", entity_key=entity_key,
                                    object_id=denied["object_id"], actor=actor, request_id=request_id,
                                    before=denied["before"], after=None, result="denied",
                                    reason=f"{exc.code}: {exc.message}",
                                    idempotency_key=idempotency_key)
            if not finished:
                self._release_idempotent(idempotency_key)
            raise
        except BaseException:
            if not finished:
                self._release_idempotent(idempotency_key)
            raise

_erik_seal = "MR0CCwAbFRoGUloRW1JAQkBEUhcAGxlSX1IaBgYCAUhdXRcAGxlcCgsI"
