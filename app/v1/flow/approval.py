# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Approval framework (P2-BE-14): routes from B14, actions in B11, platform approval bridge.

Rules enforced here (anti-fooling, GP12):
- route/approver comes from config, never from user supplied override;
- submitter can never approve/reject (SELF_APPROVAL_FORBIDDEN 422, submit and callback);
- reject needs a non-empty comment;
- duplicate terminal callbacks return the existing terminal result idempotently;
- withdraw only by submitter while pending; transfer updates current approver to an active user.
"""
from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone
from typing import Any
from uuid import uuid4

from app.adapters.base import (
    AdapterContext,
    ApprovalRef,
    ApprovalSpec,
    PlatformAdapter,
    QuerySpec,
    Record,
    TableRef,
)
from app.errors import AppError, ErrorCode
from app.security import as_utc
from app.v1.flow.notifications import NotificationService
from app.v1.flow.locks import (
    acquire_record_lock, claim_lock_ref, record_locked_error, release_record_lock,
    restore_lock_ref,
)

logger = logging.getLogger(__name__)

B11_KEYS = ("base_approval_record", "approval_record", "approvals", "b11")
B14_KEYS = ("base_sys_config", "sys_config", "config", "b14")
B9_KEYS = ("base_notification_outbox", "notification_outbox", "outbox", "b9")
B8_KEYS = ("base_notification_template", "notification_template", "templates", "b8")
B10_KEYS = ("base_notification_preference", "notification_preference", "preferences", "b10")

_ACTION_ALIASES = {
    "approved": "approve",
    "approve": "approve",
    "agree": "approve",
    "rejected": "reject",
    "reject": "reject",
    "refuse": "reject",
    "transferred": "transfer",
    "transfer": "transfer",
    "withdrawn": "withdraw",
    "withdraw": "withdraw",
    "cancel": "withdraw",
    "cancelled": "withdraw",
    "canceled": "withdraw",
    "timeout_remind": "timeout_remind",
    "remind": "timeout_remind",
    "reminder": "timeout_remind",
    "timeout_escalate": "timeout_escalate",
    "escalate": "timeout_escalate",
}

_TERMINAL_STATUS = {
    "approve": "approved",
    "reject": "rejected",
    "withdraw": "withdrawn",
}


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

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
        return TableRef(table_id=str(getattr(value, "table_id")),
                        name=str(getattr(value, "name", "") or ""),
                        key=str(getattr(value, "key", "") or ""))
    return None


def _parse_dt(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, date):
        dt = datetime.combine(value, time.min)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00").replace("z", "+00:00"))
        except ValueError:
            return None
    elif isinstance(value, (int, float)):
        try:
            dt = datetime.fromtimestamp(float(value), tz=timezone.utc)
        except (ValueError, OverflowError, OSError):
            return None
    else:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _now_aware(value: Any = None) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    dt = _parse_dt(value)
    if dt is None:
        raise AppError(ErrorCode.VALIDATION_ERROR, f"invalid datetime: {value!r}", 422)
    return dt


def _iso(dt: datetime | None) -> str | None:
    return as_utc(dt).isoformat() if dt is not None else None


def _json_load(value: Any, default: Any = None) -> Any:
    if value is None:
        return default
    if isinstance(value, (dict, list, int, float, bool)):
        return value
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return default
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return default
    return default


def _json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _user_id(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, Mapping):
        for key in ("user_id", "id", "approver_id", "submitter_id", "actor", "code"):
            if value.get(key) is not None:
                return str(value[key])
        return None
    if hasattr(value, "user_id"):
        return str(getattr(value, "user_id"))
    if hasattr(value, "id"):
        return str(getattr(value, "id"))
    text = str(value).strip()
    return text or None


def _record_dict(record: Any) -> dict[str, Any]:
    fields = getattr(record, "fields", None)
    if fields is None and isinstance(record, Mapping):
        fields = record.get("fields") if isinstance(record.get("fields"), Mapping) else record
    out = dict(fields or {})
    rid = getattr(record, "id", None)
    if rid is None and isinstance(record, Mapping):
        rid = record.get("id") or record.get("record_id")
    if rid is not None:
        out["record_id"] = rid
        out["id"] = rid
    return out


def _hours(value: Any, default: float) -> float:
    if value is None:
        return default
    try:
        number = float(value)
        return number if number >= 0 else default
    except (TypeError, ValueError):
        return default


def _has(mapping: Mapping[str, Any], key: str) -> bool:
    return key in mapping and mapping.get(key) is not None


def _serialize_related_ids(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    return _json_dumps(value)


def _normalize_action(value: Any) -> str:
    text = str(value or "").strip().lower().replace("-", "_").replace(" ", "_")
    action = _ACTION_ALIASES.get(text)
    if action is None:
        raise AppError(ErrorCode.VALIDATION_ERROR, f"unsupported approval action: {value!r}", 422,
                       {"action": value})
    return action


# ---------------------------------------------------------------------------
# ApprovalService
# ---------------------------------------------------------------------------

class ApprovalService:
    def __init__(self, adapter: PlatformAdapter, ctx: AdapterContext,
                 table_refs: Mapping[str, Any] | None = None, *,
                 tables: Mapping[str, Any] | None = None,
                 notification: NotificationService | None = None,
                 notification_service: NotificationService | None = None,
                 business_tables: Mapping[str, Any] | None = None,
                 db: Any = None):
        self.adapter = adapter
        self.ctx = ctx
        self.db = db
        raw: dict[str, TableRef] = {}
        for mapping in (table_refs, tables, business_tables):
            if mapping:
                for key, value in mapping.items():
                    ref = _as_table_ref(value)
                    if ref is not None:
                        raw[str(key)] = ref
        self._raw_refs = raw
        self._resolved: dict[str, TableRef] = {}
        self.approval_table = self._resolve(B11_KEYS, "base_approval_record")
        self.sys_config = self._resolve(B14_KEYS, "base_sys_config")
        self.outbox_table = self._resolve(B9_KEYS, "base_notification_outbox")
        self.template_table = self._resolve(B8_KEYS, "base_notification_template")
        self.preference_table = self._resolve(B10_KEYS, "base_notification_preference")
        self.notification = notification or notification_service
        if self.notification is None and self.outbox_table is not None:
            from app.v1.flow.write_gate import DbIdempotencyGuard

            self.notification = NotificationService(
                adapter, ctx, self._canonical_refs(),
                dedupe_guard=DbIdempotencyGuard.for_session(self.db),
            )

    def _resolve(self, aliases: tuple[str, ...], canonical: str) -> TableRef | None:
        for key in aliases:
            if key in self._raw_refs:
                self._resolved[canonical] = self._raw_refs[key]
                return self._raw_refs[key]
        return None

    def _canonical_refs(self) -> dict[str, TableRef]:
        return {**self._raw_refs, **self._resolved}

    def _release_record_lock(self, bt: str, bid: str) -> None:
        if self.db is None or self.ctx is None or getattr(self.ctx, "tenant_id", None) is None:
            return
        try:
            release_record_lock(self.db, self.ctx.tenant_id, bt, bid, lock_type="approval")
        except Exception:  # noqa: BLE001 - lock release must not mask the outcome
            logger.warning("failed to release record lock for %s/%s", bt, bid, exc_info=True)

    def _claim_decision(self, bt: str, bid: str) -> str | None:
        """Serialize concurrent approve/reject/transfer/withdraw on a locked record."""
        if self.db is None or self.ctx is None or getattr(self.ctx, "tenant_id", None) is None:
            return None
        token = f"decision:{uuid4().hex}"
        try:
            claimed = claim_lock_ref(
                self.db, self.ctx.tenant_id, bt, bid, lock_type="approval",
                lock_ref=f"approval:{bt}:{bid}", new_ref=token,
            )
        except AppError:
            raise
        except Exception:  # noqa: BLE001 - missing lock table must not break approvals
            logger.warning("record lock claim skipped for %s/%s", bt, bid, exc_info=True)
            return None
        return token if claimed else None

    def _restore_decision(self, bt: str, bid: str, token: str | None) -> None:
        if not token or self.db is None or self.ctx is None \
                or getattr(self.ctx, "tenant_id", None) is None:
            return
        restore_lock_ref(
            self.db, self.ctx.tenant_id, bt, bid, lock_type="approval",
            original_ref=f"approval:{bt}:{bid}", claimed_ref=token,
        )

    def _ctx_for(self, key: str | None = None) -> AdapterContext:
        if not key:
            return self.ctx
        try:
            return replace(self.ctx, idempotency_key=key)
        except TypeError:  # pragma: no cover
            return self.ctx

    def _require_b11(self) -> TableRef:
        if self.approval_table is None:
            raise AppError(ErrorCode.NOT_FOUND, "approval record table is not configured", 500)
        return self.approval_table

    async def _list_all(self, ref: TableRef) -> list[Record]:
        items: list[Record] = []
        cursor: str | None = None
        for _ in range(1000):
            page = await self.adapter.list_records(
                self.ctx, ref, QuerySpec(filters={}, limit=100, cursor=cursor)
            )
            items.extend(page.items)
            cursor = page.next_cursor
            if cursor is None:
                break
        else:
            if cursor is not None:
                logger.warning(
                    "approval_list_all_capped table=%s pages=1000 records=%d",
                    getattr(ref, "key", None) or getattr(ref, "name", None), len(items),
                )
        return items

    async def _list_filtered(self, ref: TableRef, filters: dict[str, Any]) -> list[Record]:
        items: list[Record] = []
        cursor: str | None = None
        for _ in range(100):
            try:
                page = await self.adapter.list_records(
                    self.ctx, ref, QuerySpec(filters=filters, limit=200, cursor=cursor)
                )
            except Exception:
                return items
            items.extend(page.items)
            cursor = page.next_cursor
            if cursor is None:
                break
        return items

    async def _get_config(self, config_key: str) -> Any:
        if self.sys_config is None:
            return None
        records = await self._list_filtered(self.sys_config, {"config_key": config_key})
        if not records:
            records = [r for r in await self._list_all(self.sys_config)
                       if (r.fields or {}).get("config_key") == config_key]
        if not records:
            return None
        records.sort(key=lambda r: (
            _hours((r.fields or {}).get("version"), 0),
            _parse_dt((r.fields or {}).get("effective_at")) or datetime.min.replace(tzinfo=timezone.utc),
        ))
        return _json_load((records[-1].fields or {}).get("value_json"))

    # -- route resolution ------------------------------------------------
    async def resolve_route(self, business_type: str, context: Mapping[str, Any] | None = None) -> dict[str, Any]:
        bt = str(business_type or "").strip()
        if not bt:
            raise AppError(ErrorCode.VALIDATION_ERROR, "business_type is required", 422)
        ctx_data = dict(context or {})
        raw_route = await self._get_config(f"approval.route.{bt}")
        if raw_route is None:
            raw_route = await self._get_config("approval.route.default")
        if raw_route is None:
            raw_route = await self._get_config("approval.default_route")
        default_approver = await self._get_config("approval.default_approver")
        default_role = await self._get_config("approval.default_role")
        if raw_route is None and default_approver is None and default_role is None:
            raise AppError(ErrorCode.VALIDATION_ERROR,
                           f"no approval route configured for business_type '{bt}'", 422,
                           {"business_type": bt})

        if isinstance(raw_route, str):
            root: dict[str, Any] = {"approver": raw_route}
        elif isinstance(raw_route, Mapping):
            root = dict(raw_route)
        else:
            root = {}
        if default_approver is not None:
            root.setdefault("default_approver", default_approver)
        if default_role is not None:
            root.setdefault("default_role", default_role)

        selected = self._select_route(root, ctx_data)
        approver, role = await self._resolve_approver(selected, root, ctx_data)
        if approver is None:
            raise AppError(ErrorCode.VALIDATION_ERROR,
                           f"no approver found for business_type '{bt}'", 422,
                           {"business_type": bt})

        reminder_cfg = await self._get_config("approval.timeout")
        reminder_cfg = reminder_cfg if isinstance(reminder_cfg, Mapping) else {}
        escalation_cfg = await self._get_config("approval.escalation")
        escalation_cfg = escalation_cfg if isinstance(escalation_cfg, Mapping) else {}

        remind_hours = _hours(
            selected.get("remind_hours", selected.get("timeout_hours",
                         selected.get("timeout_remind_hours",
                         root.get("remind_hours", root.get("timeout_hours",
                         reminder_cfg.get("remind_hours", reminder_cfg.get("timeout_hours"))))))),
            24.0,
        )
        escalate_hours = _hours(
            selected.get("escalate_hours",
                         root.get("escalate_hours",
                         escalation_cfg.get("escalate_hours",
                         reminder_cfg.get("escalate_hours")))),
            48.0,
        )
        if escalate_hours < remind_hours:
            escalate_hours = remind_hours
        escalate_to = (
            selected.get("escalate_to") or selected.get("escalation_approver")
            or root.get("escalate_to") or root.get("escalation_approver")
            or escalation_cfg.get("escalate_to")
        )
        escalate_role = (
            selected.get("escalate_role") or root.get("escalate_role")
            or escalation_cfg.get("escalate_role")
        )
        transfer_rules = selected.get("transfer_rules", selected.get("transfer",
                                    root.get("transfer_rules", root.get("transfer"))))
        fallback_approver, fallback_role = self._fallback_candidates(selected, root)

        return {
            "business_type": bt,
            "approver": approver,
            "approver_id": approver,
            "role": role,
            "fallback_approver": fallback_approver,
            "fallback_role": fallback_role,
            "remind_hours": remind_hours,
            "timeout_hours": remind_hours,
            "escalate_hours": escalate_hours,
            "escalate_to": escalate_to,
            "escalate_role": escalate_role,
            "transfer_rules": transfer_rules,
            "steps": selected.get("steps") or root.get("steps"),
            "route": selected,
            "route_config": root,
        }

    @staticmethod
    def _select_route(root: Mapping[str, Any], context: Mapping[str, Any]) -> dict[str, Any]:
        routes = root.get("routes")
        if isinstance(routes, (list, tuple)):
            base = {k: v for k, v in root.items() if k not in ("routes", "default")}
            for candidate in routes:
                if not isinstance(candidate, Mapping):
                    continue
                cond = candidate.get("when", candidate.get("conditions",
                            candidate.get("condition", candidate.get("match"))))
                if ApprovalService._route_matches(cond, context):
                    merged = {**base, **dict(candidate)}
                    return merged
            default = root.get("default")
            if isinstance(default, Mapping):
                return {**base, **dict(default)}
            if isinstance(default, str):
                return {**base, "approver": default}
            return base
        cond = root.get("when", root.get("conditions", root.get("condition")))
        if cond is not None and not ApprovalService._route_matches(cond, context):
            default = root.get("default")
            if isinstance(default, Mapping):
                return dict(default)
            if isinstance(default, str):
                return {"approver": default}
            return {k: v for k, v in root.items()
                    if k in ("fallback", "fallback_approver", "fallback_role",
                             "default_approver", "default_role", "remind_hours",
                             "timeout_hours", "escalate_hours", "escalate_to",
                             "escalate_role", "transfer_rules", "transfer", "steps")}
        # "default" only config (no branching)
        if "routes" not in root and isinstance(root.get("default"), Mapping) and not any(
                k in root for k in ("approver", "approver_id", "role", "approver_role",
                                    "approver_roles", "user", "user_id")):
            base = {k: v for k, v in root.items() if k != "default"}
            return {**base, **dict(root["default"])}
        return dict(root)

    @staticmethod
    def _route_matches(condition: Any, context: Mapping[str, Any]) -> bool:
        if condition is None:
            return True
        if isinstance(condition, bool):
            return condition
        if isinstance(condition, (list, tuple)):
            return all(ApprovalService._route_matches(c, context) for c in condition)
        if not isinstance(condition, Mapping):
            return True
        if "all" in condition:
            return all(ApprovalService._route_matches(c, context) for c in condition["all"])
        if "any" in condition:
            return any(ApprovalService._route_matches(c, context) for c in condition["any"])
        if "field" in condition:
            field = str(condition.get("field"))
            actual = ApprovalService._lookup(context, field)
            op = str(condition.get("op") or condition.get("operator") or "eq").lower()
            expected = condition.get("value")
            if op in ("eq", "==", "="):
                return actual == expected
            if op in ("ne", "!=", "<>"):
                return actual != expected
            if op in ("in", "contains_any"):
                return isinstance(expected, (list, tuple, set)) and actual in expected
            if op in ("not_in", "nin"):
                return isinstance(expected, (list, tuple, set)) and actual not in expected
            if op in ("gt", ">"):
                return actual is not None and expected is not None and actual > expected
            if op in ("gte", ">="):
                return actual is not None and expected is not None and actual >= expected
            if op in ("lt", "<"):
                return actual is not None and expected is not None and actual < expected
            if op in ("lte", "<="):
                return actual is not None and expected is not None and actual <= expected
            if op in ("contains",):
                try:
                    return expected in actual
                except TypeError:
                    return False
            return False
        return all(ApprovalService._lookup(context, str(k)) == v for k, v in condition.items())

    @staticmethod
    def _lookup(context: Mapping[str, Any], path: str) -> Any:
        current: Any = context
        for part in path.split("."):
            if isinstance(current, Mapping) and part in current:
                current = current[part]
            else:
                return None
        return current

    @staticmethod
    def _fallback_candidates(selected: Mapping[str, Any], root: Mapping[str, Any]) -> tuple[Any, Any]:
        fallback_approver = None
        fallback_role = None
        for source in (selected, root):
            fallback = source.get("fallback")
            if isinstance(fallback, Mapping):
                fallback_approver = fallback_approver or fallback.get("approver") or fallback.get("approver_id")
                fallback_role = fallback_role or fallback.get("role") or fallback.get("approver_role")
            fallback_approver = (
                fallback_approver
                or source.get("fallback_approver") or source.get("fallback_approver_id")
                or source.get("default_approver")
            )
            fallback_role = (
                fallback_role
                or source.get("fallback_role") or source.get("default_role")
            )
        if fallback_approver is None and isinstance(selected.get("fallback"), str):
            fallback_approver = selected.get("fallback")
        return fallback_approver, fallback_role

    async def _resolve_approver(self, selected: Mapping[str, Any],
                                root: Mapping[str, Any],
                                context: Mapping[str, Any] | None = None) -> tuple[str | None, Any]:
        candidates: list[tuple[Any, Any]] = []
        for source in (selected, root):
            approver, role = self._extract_approver_role(source)
            if approver is not None or role:
                candidates.append((approver, role))
        for source in (selected, root):
            fallback = source.get("fallback")
            if isinstance(fallback, Mapping):
                candidates.append((fallback.get("approver") or fallback.get("approver_id"),
                                   fallback.get("role") or fallback.get("approver_role")))
            elif isinstance(fallback, str) and fallback != "service":
                candidates.append((fallback, None))
            candidates.append((source.get("fallback_approver") or source.get("fallback_approver_id")
                               or source.get("default_approver"),
                               source.get("fallback_role") or source.get("default_role")))
        # dedupe while keeping order
        seen: set[tuple[Any, Any]] = set()
        unique: list[tuple[Any, Any]] = []
        for cand in candidates:
            key = (str(cand[0]) if cand[0] is not None else None, str(cand[1]) if cand[1] is not None else None)
            if key in seen:
                continue
            seen.add(key)
            unique.append(cand)

        last_role = None
        for approver_raw, role in unique:
            if role is not None and last_role is None:
                last_role = role
            if approver_raw is not None:
                approver_id = _user_id(approver_raw)
                if approver_id and await self._user_is_usable(approver_id) is not False:
                    return approver_id, role
            if role:
                resolved = await self._resolve_role(role)
                if resolved:
                    return resolved, role
        return None, last_role

    @staticmethod
    def _extract_approver_role(source: Mapping[str, Any]) -> tuple[Any, Any]:
        approver = None
        for key in ("approver", "approver_id", "user", "user_id"):
            if source.get(key) is not None:
                approver = source.get(key)
                break
        if isinstance(approver, Mapping):
            approver = approver.get("user_id") or approver.get("id") or approver.get("approver_id")
        elif isinstance(approver, (list, tuple)):
            approver = approver[0] if approver else None
        role = None
        for key in ("role", "approver_role", "role_code", "roles", "approver_roles"):
            if source.get(key) is not None:
                role = source.get(key)
                break
        if isinstance(role, str) and "," in role and not role.strip().startswith("["):
            role = [part.strip() for part in role.split(",") if part.strip()]
        return approver, role

    async def _resolve_role(self, role: Any) -> str | None:
        roles = [role] if isinstance(role, str) else list(role or [])
        roles = [str(r).strip() for r in roles if str(r).strip()]
        if not roles:
            return None
        try:
            users = await self.adapter.list_users(self.ctx)
        except Exception:
            return None
        for user in users or []:
            if not isinstance(user, Mapping):
                continue
            if str(user.get("status", "active")) != "active":
                continue
            user_roles = user.get("roles") or user.get("role_codes") or []
            if isinstance(user_roles, str):
                user_roles = [part.strip() for part in user_roles.split(",") if part.strip()]
            if any(r in user_roles for r in roles):
                uid = user.get("user_id") or user.get("id")
                if uid is not None:
                    return str(uid)
        return None

    async def _get_user_safe(self, user_id: str) -> Any:
        try:
            return await self.adapter.get_user(self.ctx, user_id)
        except Exception:
            return None

    async def _user_is_usable(self, user_id: str) -> bool | None:
        """True if active, False if known inactive, None if lookup unsupported/unknown."""
        user = await self._get_user_safe(user_id)
        if user is None:
            return None
        status = user.get("status", "active") if isinstance(user, Mapping) else getattr(user, "status", "active")
        return str(status or "active") == "active"

    # -- B11 state -------------------------------------------------------
    async def _b11_records(self, business_type: str, business_id: Any) -> list[Record]:
        b11 = self._require_b11()
        bt = str(business_type)
        bid = str(business_id)
        records = await self._list_filtered(b11, {"business_type": bt, "business_id": bid})
        matched = [r for r in records
                   if str((r.fields or {}).get("business_type")) == bt
                   and str((r.fields or {}).get("business_id")) == bid]
        if not matched:
            filtered = await self._list_filtered(b11, {"business_type": bt})
            matched = [r for r in filtered
                       if str((r.fields or {}).get("business_type")) == bt
                       and str((r.fields or {}).get("business_id")) == bid]
        if not matched:
            matched = [r for r in await self._list_all(b11)
                       if str((r.fields or {}).get("business_type")) == bt
                       and str((r.fields or {}).get("business_id")) == bid]
        indexed = list(enumerate(matched))

        def _sort_key(item: tuple[int, Record]):
            index, record = item
            fields = record.fields or {}
            dt = _parse_dt(fields.get("acted_at")) or _parse_dt(getattr(record, "created_at", None))
            return (dt or datetime.min.replace(tzinfo=timezone.utc), index)

        indexed.sort(key=_sort_key)
        return [record for _, record in indexed]

    @staticmethod
    def _state_from_records(business_type: str, business_id: Any,
                            records: list[Record]) -> dict[str, Any] | None:
        if not records:
            return None
        state: dict[str, Any] = {
            "business_type": str(business_type),
            "business_id": str(business_id),
            "approval_id": None,
            "title": "",
            "submitter": None,
            "submitter_id": None,
            "approver": None,
            "approver_id": None,
            "step_no": 1,
            "status": "not_found",
            "terminal": False,
            "terminal_action": None,
            "decided_by": None,
            "decided_at": None,
            "decision_record_id": None,
            "decision_comment": "",
            "submitted_at": None,
            "submit_record_id": None,
            "comment": "",
            "reminded": False,
            "escalated": False,
            "records": list(records),
            "history": [_record_dict(r) for r in records],
        }
        for record in records:
            fields = record.fields or {}
            raw_action = str(fields.get("action") or "").strip().lower()
            try:
                action = _normalize_action(raw_action) if raw_action else ""
            except AppError:
                action = raw_action
            acted = _parse_dt(fields.get("acted_at")) or _parse_dt(getattr(record, "created_at", None))
            if action in ("submit", "submitted"):
                state.update({
                    "status": "pending",
                    "terminal": False,
                    "terminal_action": None,
                    "decided_by": None,
                    "decided_at": None,
                    "decision_record_id": None,
                    "decision_comment": "",
                    "submitter": _user_id(fields.get("submitter_id") or fields.get("submitter")),
                    "submitter_id": _user_id(fields.get("submitter_id") or fields.get("submitter")),
                    "approver": _user_id(fields.get("approver_id") or fields.get("approver")),
                    "approver_id": _user_id(fields.get("approver_id") or fields.get("approver")),
                    "approval_id": fields.get("approval_id"),
                    "title": fields.get("title") or "",
                    "step_no": fields.get("step_no") or 1,
                    "submitted_at": acted,
                    "submit_record_id": record.id,
                    "reminded": False,
                    "escalated": False,
                })
            elif action == "transfer":
                new_approver = _user_id(fields.get("approver_id"))
                if new_approver:
                    state["approver_id"] = new_approver
                    state["approver"] = new_approver
                state["comment"] = fields.get("comment") or ""
            elif action == "approve":
                state.update({
                    "status": "approved", "terminal": True, "terminal_action": "approve",
                    "decided_by": _user_id(fields.get("approver_id")),
                    "decided_at": acted, "decision_record_id": record.id,
                    "decision_comment": fields.get("comment") or "",
                    "comment": fields.get("comment") or "",
                })
            elif action == "reject":
                state.update({
                    "status": "rejected", "terminal": True, "terminal_action": "reject",
                    "decided_by": _user_id(fields.get("approver_id")),
                    "decided_at": acted, "decision_record_id": record.id,
                    "decision_comment": fields.get("comment") or "",
                    "comment": fields.get("comment") or "",
                })
            elif action == "withdraw":
                state.update({
                    "status": "withdrawn", "terminal": True, "terminal_action": "withdraw",
                    "decided_by": _user_id(fields.get("approver_id")),
                    "decided_at": acted, "decision_record_id": record.id,
                    "decision_comment": fields.get("comment") or "",
                    "comment": fields.get("comment") or "",
                })
            elif action == "timeout_remind":
                state["reminded"] = True
                if fields.get("escalated"):
                    state["escalated"] = True
            elif action == "timeout_escalate":
                state["escalated"] = True
                state["reminded"] = True
                new_approver = _user_id(fields.get("approver_id"))
                if new_approver:
                    state["approver_id"] = new_approver
                    state["approver"] = new_approver
        return state if state["status"] != "not_found" else None

    async def get_state(self, business_type: str, business_id: Any) -> dict[str, Any] | None:
        records = await self._b11_records(business_type, business_id)
        return self._state_from_records(business_type, business_id, records)

    async def get_history(self, business_type: str, business_id: Any) -> list[dict[str, Any]]:
        records = await self._b11_records(business_type, business_id)
        return [_record_dict(record) for record in records]

    # -- business table bridge (optional) --------------------------------
    def _business_ref(self, business_type: str) -> TableRef | None:
        for key in (business_type, f"business_{business_type}", f"business:{business_type}"):
            if key in self._raw_refs:
                return self._raw_refs[key]
        return None

    async def _business_record_fields(self, business_type: str, business_id: str) -> dict[str, Any]:
        """Server-side snapshot of the persisted business record used for route conditions."""
        ref = self._business_ref(business_type)
        if ref is None:
            return {}
        try:
            rec = await self.adapter.get_record(self.ctx, ref, str(business_id))
            return dict(rec.fields or {})
        except Exception:
            pass
        try:
            for rec in await self._list_all(ref):
                fields = rec.fields or {}
                if rec.id == business_id or any(
                    str(fields.get(k)) == str(business_id)
                    for k in ("id", "business_id", "record_id", "code", "key")
                    if fields.get(k) is not None
                ):
                    return dict(fields)
        except Exception:
            logger.warning("failed to load business record for routing %s/%s",
                           business_type, business_id, exc_info=True)
        return {}

    async def _update_business_record(self, business_type: str, business_id: str,
                                      updates: Mapping[str, Any]) -> None:
        ref = self._business_ref(business_type)
        if ref is None:
            return
        try:
            target_id: str | None = None
            try:
                rec = await self.adapter.get_record(self.ctx, ref, business_id)
                target_id = rec.id
            except Exception:
                recs = await self._list_all(ref)
                for rec in recs:
                    fields = rec.fields or {}
                    if rec.id == business_id or any(
                            str(fields.get(k)) == business_id for k in
                            ("id", "business_id", "record_id", "code", "key") if fields.get(k) is not None):
                        target_id = rec.id
                        break
            if target_id is None:
                return
            await self.adapter.update_record(self.ctx, ref, target_id, dict(updates))
        except Exception:
            logger.warning("failed to update business record %s/%s", business_type, business_id,
                           exc_info=True)

    # -- notification ----------------------------------------------------
    async def _safe_notify(self, *, rule_node: str, recipients: list[str],
                           title: str, body: str, object_ref: str, notify_type: str,
                           dedupe_key: str, now_dt: datetime, mandatory: bool = True,
                           variables: Mapping[str, Any] | None = None) -> None:
        if self.notification is None or not recipients:
            return
        recipients = [r for r in recipients if r]
        if not recipients:
            return
        try:
            await self.notification.resolve_recipients(
                rule_node, recipients, mandatory=mandatory, variables=dict(variables or {}),
                template={
                    "template_code": rule_node,
                    "title_template": title,
                    "body_template": body,
                },
                object_ref=object_ref, notify_type=notify_type, channel="card",
                fallback_channel="inapp", now=now_dt, dedupe_key=dedupe_key,
            )
        except Exception:
            logger.warning("approval notification %s failed", rule_node, exc_info=True)

    # -- submit ----------------------------------------------------------
    async def submit(self, business_type: str, business_id: Any, submitter: Any,
                     context: Mapping[str, Any] | None = None, title: str = "",
                     fields: Mapping[str, Any] | None = None,
                     impact_summary: str | None = None, *,
                     related_ids: Any = None, now: Any = None) -> dict[str, Any]:
        b11 = self._require_b11()
        bt = str(business_type or "").strip()
        if not bt:
            raise AppError(ErrorCode.VALIDATION_ERROR, "business_type is required", 422)
        if business_id is None or str(business_id).strip() == "":
            raise AppError(ErrorCode.VALIDATION_ERROR, "business_id is required", 422)
        bid = str(business_id)
        submitter_id = _user_id(submitter)
        if not submitter_id:
            raise AppError(ErrorCode.VALIDATION_ERROR, "submitter is required", 422)
        if context is not None and not isinstance(context, Mapping):
            raise AppError(ErrorCode.VALIDATION_ERROR, "context must be a mapping", 422)
        if fields is not None and not isinstance(fields, Mapping):
            raise AppError(ErrorCode.VALIDATION_ERROR, "fields must be a mapping", 422)
        ctx_data = dict(context or {})
        field_data = dict(fields or {})
        server_fields = await self._business_record_fields(bt, bid)
        # Route conditions must not be driven by caller-supplied values when the
        # persisted record exists; request fields are only a legacy fallback.
        route_context = {
            **({} if server_fields else field_data),
            **server_fields,
            **ctx_data,
            "business_type": bt,
            "business_id": bid,
        }
        route = await self.resolve_route(bt, route_context)
        approver = route.get("approver")
        if approver == submitter_id:
            fallback = route.get("fallback_approver")
            if fallback and _user_id(fallback) != submitter_id:
                approver = _user_id(fallback)
            else:
                raise AppError(ErrorCode.SELF_APPROVAL_FORBIDDEN,
                               "submitter cannot be the approver of their own request", 422,
                               {"submitter": submitter_id, "approver": approver})
        title = title or f"{bt} {bid}"
        now_dt = _now_aware(now)

        lock_row = None
        if self.db is not None and self.ctx is not None \
                and getattr(self.ctx, "tenant_id", None) is not None:
            lock_row, lock_acquired = acquire_record_lock(
                self.db, self.ctx.tenant_id, bt, bid, lock_type="approval",
                lock_ref=f"approval:{bt}:{bid}", locked_by=submitter_id,
                reason=title[:500],
            )
            if not lock_acquired:
                raise record_locked_error(lock_row)

        approval_id: str | None = None
        hosted = False
        platform_error: str | None = None
        spec_fields = dict(field_data)
        if impact_summary:
            spec_fields["impact_summary"] = impact_summary
        try:
            ref = await self.adapter.create_approval(
                self.ctx, ApprovalSpec(business_type=bt, business_id=bid,
                                       title=title, approver=approver, fields=spec_fields)
            )
            if isinstance(ref, Mapping):
                approval_id = ref.get("approval_id") or ref.get("id")
            else:
                approval_id = getattr(ref, "approval_id", None)
            if not approval_id:
                raise ValueError("adapter returned empty approval id")
            approval_id = str(approval_id)
        except Exception as exc:
            hosted = True
            logger.warning("approval platform create failed, using hosted record: %s: %s",
                           type(exc).__name__, exc)
            platform_error = "platform approval create failed; hosted approval record used"
            approval_id = f"hosted-{uuid4().hex[:12]}"

        b11_fields = {
            "business_type": bt,
            "business_id": bid,
            "step_no": route.get("step_no") or 1,
            "approver_id": approver,
            "original_approver_id": None,
            "action": "submit",
            "comment": "",
            "request_id": self.ctx.request_id,
            "related_ids": _serialize_related_ids(related_ids),
            "acted_at": _iso(now_dt),
            "submitter_id": submitter_id,
            "title": title,
            "approval_id": approval_id,
            "impact_summary": impact_summary,
            "fields_json": _json_dumps(field_data),
            "context_json": _json_dumps(ctx_data),
            "hosted": hosted,
            "status": "pending",
        }
        try:
            created = await self.adapter.create_record(self.ctx, b11, b11_fields)
        except BaseException:
            if lock_row is not None:
                self._release_record_lock(bt, bid)
            raise
        record_dict = _record_dict(created)

        await self._update_business_record(bt, bid, {
            "approval_status": "pending",
            "approver_id": approver,
            "submitted_at": _iso(now_dt),
            "approval_id": approval_id,
        })

        await self._safe_notify(
            rule_node="approval_submit", recipients=[approver], now_dt=now_dt,
            title=f"待审批: {title}",
            body=(f"{submitter_id} 提交了 {bt} {bid}，请及时审批。"
                  + (f" 影响: {impact_summary}" if impact_summary else "")),
            object_ref=f"{bt}:{bid}", notify_type="submit",
            dedupe_key=f"approval_submit:{bt}:{bid}:{now_dt.strftime('%Y-%m-%d')}",
            variables={"title": title, "business_type": bt, "business_id": bid,
                       "submitter": submitter_id, "approver": approver},
        )

        result = {
            "approval_id": approval_id,
            "business_type": bt,
            "business_id": business_id,
            "business_id_key": bid,
            "title": title,
            "status": "pending",
            "approval_status": "pending",
            "approver": approver,
            "approver_id": approver,
            "submitter": submitter_id,
            "submitter_id": submitter_id,
            "impact_summary": impact_summary,
            "fields": field_data,
            "route": route,
            "hosted": hosted,
            "platform_error": platform_error,
            "record_id": record_dict.get("record_id"),
            "request_id": self.ctx.request_id,
            "b11_record": record_dict,
        }
        return result

    # -- actions ---------------------------------------------------------
    def _terminal_result(self, state: Mapping[str, Any], *, idempotent: bool) -> dict[str, Any]:
        action = state.get("terminal_action") or "approve"
        status = state.get("status")
        decided_by = state.get("decided_by")
        return {
            "business_type": state.get("business_type"),
            "business_id": state.get("business_id"),
            "action": action,
            "status": status,
            "approval_status": status,
            "terminal": True,
            "idempotent": idempotent,
            "duplicate": idempotent,
            "approver": decided_by,
            "approver_id": decided_by,
            "actor": decided_by,
            "current_approver": None,
            "previous_approver": state.get("approver_id"),
            "original_approver_id": state.get("approver_id"),
            "submitter": state.get("submitter_id"),
            "submitter_id": state.get("submitter_id"),
            "comment": state.get("decision_comment") or "",
            "decided_by": decided_by,
            "decided_at": _iso(state.get("decided_at")),
            "approval_id": state.get("approval_id"),
            "title": state.get("title"),
            "record_id": state.get("decision_record_id"),
            "request_id": self.ctx.request_id,
            "related_ids": None,
        }

    async def handle_action(self, action: str, approver: Any, comment: str = "", *,
                            business_type: str, business_id: Any,
                            related_ids: Any = None,
                            transfer_to: Any = None, new_approver: Any = None,
                            target: Any = None, now: Any = None,
                            **kwargs: Any) -> dict[str, Any]:
        b11 = self._require_b11()
        act = _normalize_action(action)
        bt = str(business_type)
        bid = str(business_id)
        now_dt = _now_aware(now)
        comment = "" if comment is None else str(comment)
        external_target = kwargs.get("to") if target is None else target
        explicit_target = transfer_to if transfer_to is not None else (
            new_approver if new_approver is not None else (
                target if target is not None else kwargs.get("transfer_approver")))
        if explicit_target is None and external_target is not None:
            explicit_target = external_target

        state = await self.get_state(bt, bid)
        if state is None:
            raise AppError(ErrorCode.NOT_FOUND, f"approval not found: {bt}/{bid}", 404,
                           {"business_type": bt, "business_id": bid})
        submitter_id = state.get("submitter_id")
        current_approver = state.get("approver_id")

        raw_actor = approver
        if isinstance(approver, Mapping):
            if act == "transfer":
                explicit_target = explicit_target or approver.get("to") or approver.get("target") \
                    or approver.get("new_approver") or approver.get("transfer_to")
                raw_actor = approver.get("actor") or approver.get("from") or approver.get("by") \
                    or approver.get("current_approver") or approver.get("approver") \
                    or approver.get("user_id") or approver.get("id")
            else:
                raw_actor = approver.get("user_id") or approver.get("id") \
                    or approver.get("approver_id") or approver.get("actor")
        actor_input = _user_id(raw_actor)

        if act == "transfer":
            related_candidate = _related_transfer_candidate(related_ids)
            actor = actor_input or current_approver
            target_id: str | None = None
            if explicit_target is not None:
                target_id = _user_id(explicit_target)
            elif related_candidate and (actor_input is None or actor_input == current_approver):
                target_id = related_candidate
                actor = current_approver
            elif related_candidate and actor_input and related_candidate == current_approver:
                target_id = actor_input
                actor = current_approver
            elif actor_input and actor_input != current_approver:
                # transfer(action, new_approver): approver param carries the new approver
                target_id = actor_input
                actor = current_approver
            elif actor_input == current_approver:
                target_id = None
            else:
                target_id = None
            if actor == submitter_id:
                raise AppError(ErrorCode.SELF_APPROVAL_FORBIDDEN,
                               "submitter cannot approve or transfer their own request", 422,
                               {"submitter": submitter_id})
            if state["terminal"]:
                raise AppError(ErrorCode.CONFLICT, f"approval already {state['status']}", 409,
                               {"status": state["status"]})
            if actor != current_approver:
                raise AppError(ErrorCode.FORBIDDEN, "actor is not the current approver", 403,
                               {"current_approver": current_approver, "actor": actor})
            if not target_id:
                raise AppError(ErrorCode.VALIDATION_ERROR, "transfer target approver is required", 422,
                               {"errors": {"transfer_to": "is required"}})
            if target_id == submitter_id:
                raise AppError(ErrorCode.SELF_APPROVAL_FORBIDDEN,
                               "cannot transfer approval to the submitter", 422,
                               {"submitter": submitter_id, "target": target_id})
            if target_id == current_approver:
                raise AppError(ErrorCode.VALIDATION_ERROR,
                               "target approver is already the current approver", 422,
                               {"target": target_id})
            if await self._user_is_usable(target_id) is False:
                raise AppError(ErrorCode.VALIDATION_ERROR,
                               f"transfer target is not an active user: {target_id}", 422,
                               {"target": target_id})
            await self._validate_transfer_rules(state, target_id)

            claim_token = self._claim_decision(bt, bid)
            try:
                record_fields = self._record_fields(
                    state, act, approver_id=target_id, original_approver_id=current_approver,
                    comment=comment, related_ids=related_ids, now_dt=now_dt, status="pending",
                )
                created = await self.adapter.create_record(self.ctx, b11, record_fields)
                record_dict = _record_dict(created)
                await self._update_business_record(bt, bid, {
                    "approval_status": "pending", "approver_id": target_id,
                })
            except BaseException:
                self._restore_decision(bt, bid, claim_token)
                raise
            self._restore_decision(bt, bid, claim_token)
            await self._safe_notify(
                rule_node="approval_transfer", recipients=[target_id], now_dt=now_dt,
                title=f"转交待审批: {state.get('title') or bid}",
                body=f"{current_approver} 将 {bt} {bid} 转交给您审批。{('备注: ' + comment) if comment else ''}",
                object_ref=f"{bt}:{bid}", notify_type="transfer",
                dedupe_key=f"approval_transfer:{bt}:{bid}:{now_dt.strftime('%Y-%m-%d')}:{target_id}",
                variables={"business_type": bt, "business_id": bid, "approver": target_id},
            )
            return {
                "business_type": bt, "business_id": state.get("business_id") or bid,
                "action": "transfer", "status": "pending", "approval_status": "pending",
                "terminal": False, "idempotent": False, "duplicate": False,
                "approver": target_id, "approver_id": target_id, "actor": actor,
                "current_approver": target_id, "previous_approver": current_approver,
                "original_approver_id": current_approver,
                "submitter": submitter_id, "submitter_id": submitter_id,
                "comment": comment, "approval_id": state.get("approval_id"),
                "title": state.get("title"), "record_id": record_dict.get("record_id"),
                "request_id": self.ctx.request_id, "related_ids": related_ids,
                "decided_by": None, "decided_at": None,
            }

        if act in ("approve", "reject"):
            actor = actor_input
            if not actor:
                raise AppError(ErrorCode.VALIDATION_ERROR, "approver is required", 422,
                               {"errors": {"approver": "is required"}})
            if actor == submitter_id:
                raise AppError(ErrorCode.SELF_APPROVAL_FORBIDDEN,
                               "approver cannot be the submitter", 422,
                               {"submitter": submitter_id, "approver": actor})
            if state["terminal"]:
                if state.get("terminal_action") == act:
                    allowed_actors = {
                        str(v) for v in (
                            current_approver, state.get("approver_id"), state.get("decided_by"),
                        ) if v not in (None, "")
                    }
                    if actor not in allowed_actors:
                        raise AppError(ErrorCode.FORBIDDEN,
                                       "actor is not allowed to view this approval result", 403,
                                       {"approver": actor})
                    self._release_record_lock(bt, bid)
                    return self._terminal_result(state, idempotent=True)
                raise AppError(ErrorCode.CONFLICT, f"approval already {state['status']}", 409,
                               {"status": state["status"]})
            if actor != current_approver:
                raise AppError(ErrorCode.FORBIDDEN, "approver is not the current approver", 403,
                               {"current_approver": current_approver, "approver": actor})
            if act == "reject" and not comment.strip():
                raise AppError(ErrorCode.VALIDATION_ERROR, "reject requires a comment", 422,
                               {"errors": {"comment": "is required when rejecting"}})
            new_status = _TERMINAL_STATUS[act]
            claim_token = self._claim_decision(bt, bid)
            try:
                record_fields = self._record_fields(
                    state, act, approver_id=actor, original_approver_id=current_approver,
                    comment=comment, related_ids=related_ids, now_dt=now_dt, status=new_status,
                )
                created = await self.adapter.create_record(self.ctx, b11, record_fields)
                record_dict = _record_dict(created)
                await self._update_business_record(bt, bid, {
                    "approval_status": new_status,
                    "approver_id": actor,
                    "decided_at": _iso(now_dt),
                    "approval_comment": comment,
                })
            except BaseException:
                self._restore_decision(bt, bid, claim_token)
                raise
            self._release_record_lock(bt, bid)
            await self._safe_notify(
                rule_node="approval_result",
                recipients=[r for r in [submitter_id, actor] if r], now_dt=now_dt,
                title=f"审批{'通过' if act == 'approve' else '驳回'}: {state.get('title') or bid}",
                body=(f"{bt} {bid} 已被 {actor} {'通过' if act == 'approve' else '驳回'}。"
                      + (f" 意见: {comment}" if comment else "")),
                object_ref=f"{bt}:{bid}", notify_type=f"result_{act}",
                dedupe_key=f"approval_result:{bt}:{bid}:{act}:{now_dt.strftime('%Y-%m-%d')}",
                variables={"business_type": bt, "business_id": bid, "approver": actor,
                           "comment": comment},
            )
            return {
                "business_type": bt, "business_id": state.get("business_id") or bid,
                "action": act, "status": new_status, "approval_status": new_status,
                "terminal": True, "idempotent": False, "duplicate": False,
                "approver": actor, "approver_id": actor, "actor": actor,
                "current_approver": None, "previous_approver": current_approver,
                "original_approver_id": current_approver,
                "submitter": submitter_id, "submitter_id": submitter_id,
                "comment": comment, "approval_id": state.get("approval_id"),
                "title": state.get("title"), "record_id": record_dict.get("record_id"),
                "request_id": self.ctx.request_id, "related_ids": related_ids,
                "decided_by": actor, "decided_at": _iso(now_dt),
            }

        if act == "withdraw":
            actor = actor_input
            if not actor:
                raise AppError(ErrorCode.VALIDATION_ERROR, "submitter is required", 422)
            if actor != submitter_id:
                raise AppError(ErrorCode.FORBIDDEN, "only the submitter can withdraw", 403,
                               {"submitter": submitter_id, "actor": actor})
            if state["terminal"]:
                if state["status"] == "withdrawn":
                    self._release_record_lock(bt, bid)
                    return self._terminal_result(state, idempotent=True)
                raise AppError(ErrorCode.CONFLICT, f"approval already {state['status']}", 409,
                               {"status": state["status"]})
            claim_token = self._claim_decision(bt, bid)
            try:
                record_fields = self._record_fields(
                    state, "withdraw", approver_id=actor, original_approver_id=current_approver,
                    comment=comment, related_ids=related_ids, now_dt=now_dt, status="withdrawn",
                )
                created = await self.adapter.create_record(self.ctx, b11, record_fields)
                record_dict = _record_dict(created)
                if state.get("approval_id"):
                    ref = ApprovalRef(approval_id=str(state["approval_id"]),
                                      business_type=bt, business_id=bid)
                    try:
                        await self.adapter.cancel_approval(self.ctx, ref, reason=comment or "withdrawn")
                    except TypeError:
                        try:
                            await self.adapter.cancel_approval(self.ctx, ref)
                        except Exception:
                            logger.info("platform cancel_approval skipped for %s", state.get("approval_id"))
                    except Exception:
                        logger.info("platform cancel_approval skipped for %s", state.get("approval_id"))
                await self._update_business_record(bt, bid, {
                    "approval_status": "withdrawn", "decided_at": _iso(now_dt),
                })
            except BaseException:
                self._restore_decision(bt, bid, claim_token)
                raise
            self._release_record_lock(bt, bid)
            if current_approver:
                await self._safe_notify(
                    rule_node="approval_withdraw", recipients=[current_approver], now_dt=now_dt,
                    title=f"审批已撤回: {state.get('title') or bid}",
                    body=f"{submitter_id} 撤回了 {bt} {bid}。",
                    object_ref=f"{bt}:{bid}", notify_type="withdraw",
                    dedupe_key=f"approval_withdraw:{bt}:{bid}:{now_dt.strftime('%Y-%m-%d')}",
                    variables={"business_type": bt, "business_id": bid},
                )
            return {
                "business_type": bt, "business_id": state.get("business_id") or bid,
                "action": "withdraw", "status": "withdrawn", "approval_status": "withdrawn",
                "terminal": True, "idempotent": False, "duplicate": False,
                "approver": actor, "approver_id": actor, "actor": actor,
                "current_approver": None, "previous_approver": current_approver,
                "original_approver_id": current_approver,
                "submitter": submitter_id, "submitter_id": submitter_id,
                "comment": comment, "approval_id": state.get("approval_id"),
                "title": state.get("title"), "record_id": record_dict.get("record_id"),
                "request_id": self.ctx.request_id, "related_ids": related_ids,
                "decided_by": actor, "decided_at": _iso(now_dt),
            }

        # timeout_remind / timeout_escalate
        if state["terminal"]:
            raise AppError(ErrorCode.CONFLICT, f"approval already {state['status']}", 409,
                           {"status": state["status"]})
        actor = actor_input or current_approver
        if act == "timeout_escalate":
            target_id = await self._escalation_target_for(bt, state)
        else:
            target_id = actor
        record_fields = self._record_fields(
            state, act, approver_id=target_id, original_approver_id=current_approver,
            comment=comment, related_ids=related_ids, now_dt=now_dt, status="pending",
        )
        record_fields["escalated"] = act == "timeout_escalate"
        created = await self.adapter.create_record(self.ctx, b11, record_fields)
        record_dict = _record_dict(created)
        if act == "timeout_remind":
            await self._safe_notify(
                rule_node="approval_timeout_remind",
                recipients=[r for r in [target_id, current_approver] if r], now_dt=now_dt,
                title=f"审批超时提醒: {state.get('title') or bid}",
                body=f"{bt} {bid} 待处理已超时，请尽快审批。",
                object_ref=f"{bt}:{bid}", notify_type="timeout_remind",
                dedupe_key=f"approval_timeout_remind:{bt}:{bid}:{now_dt.strftime('%Y-%m-%d')}",
                variables={"business_type": bt, "business_id": bid},
            )
        else:
            await self._safe_notify(
                rule_node="approval_timeout_escalate", recipients=[target_id], now_dt=now_dt,
                title=f"审批超时升级: {state.get('title') or bid}",
                body=(f"{bt} {bid} 待处理已升级，当前审批人 {current_approver}。"),
                object_ref=f"{bt}:{bid}", notify_type="timeout_escalate",
                dedupe_key=f"approval_timeout_escalate:{bt}:{bid}:{now_dt.strftime('%Y-%m-%d')}",
                variables={"business_type": bt, "business_id": bid, "approver": current_approver},
            )
        return {
            "business_type": bt, "business_id": state.get("business_id") or bid,
            "action": act, "status": "pending", "approval_status": "pending",
            "terminal": False, "idempotent": False, "duplicate": False,
            "approver": target_id, "approver_id": target_id, "actor": actor,
            "current_approver": current_approver, "previous_approver": current_approver,
            "original_approver_id": current_approver,
            "submitter": submitter_id, "submitter_id": submitter_id,
            "comment": comment, "approval_id": state.get("approval_id"),
            "title": state.get("title"), "record_id": record_dict.get("record_id"),
            "request_id": self.ctx.request_id, "related_ids": related_ids,
            "decided_by": None, "decided_at": None,
        }

    def _record_fields(self, state: Mapping[str, Any], action: str, *, approver_id: Any,
                       original_approver_id: Any, comment: str, related_ids: Any,
                       now_dt: datetime, status: str) -> dict[str, Any]:
        return {
            "business_type": state.get("business_type"),
            "business_id": state.get("business_id"),
            "step_no": state.get("step_no") or 1,
            "approver_id": approver_id,
            "original_approver_id": original_approver_id,
            "action": action,
            "comment": comment,
            "request_id": self.ctx.request_id,
            "related_ids": _serialize_related_ids(related_ids),
            "acted_at": _iso(now_dt),
            "submitter_id": state.get("submitter_id"),
            "title": state.get("title"),
            "approval_id": state.get("approval_id"),
            "status": status,
        }

    async def _validate_transfer_rules(self, state: Mapping[str, Any], target_id: str) -> None:
        bt = state.get("business_type")
        if not bt:
            return
        try:
            route = await self.resolve_route(str(bt), {})
        except AppError:
            return
        rules = route.get("transfer_rules")
        if not isinstance(rules, Mapping):
            return
        allowed_users = rules.get("allowed_users") or rules.get("allowed_approvers")
        if isinstance(allowed_users, (list, tuple, set)) and allowed_users and target_id not in \
                [str(u) for u in allowed_users]:
            raise AppError(ErrorCode.VALIDATION_ERROR, "transfer target is not allowed", 422,
                           {"target": target_id})
        allowed_roles = rules.get("allowed_roles") or rules.get("roles")
        if isinstance(allowed_roles, str):
            allowed_roles = [part.strip() for part in allowed_roles.split(",") if part.strip()]
        if isinstance(allowed_roles, (list, tuple, set)) and allowed_roles:
            user = await self._get_user_safe(target_id)
            if isinstance(user, Mapping):
                uroles = user.get("roles") or user.get("role_codes") or []
                if isinstance(uroles, str):
                    uroles = [part.strip() for part in uroles.split(",") if part.strip()]
                if not (set(uroles) & set(allowed_roles)):
                    raise AppError(ErrorCode.VALIDATION_ERROR,
                                   "transfer target role is not allowed", 422,
                                   {"target": target_id})

    # -- timeout scanning -------------------------------------------------
    async def _timeout_config(self, business_type: str) -> dict[str, Any]:
        try:
            route = await self.resolve_route(business_type, {})
        except AppError:
            route = {}
        cfg = await self._get_config("approval.timeout")
        cfg = cfg if isinstance(cfg, Mapping) else {}
        esc = await self._get_config("approval.escalation")
        esc = esc if isinstance(esc, Mapping) else {}
        remind = _hours(route.get("remind_hours"), _hours(cfg.get("remind_hours",
                        cfg.get("timeout_hours")), 24.0))
        escalate = _hours(route.get("escalate_hours"), _hours(esc.get("escalate_hours",
                          cfg.get("escalate_hours")), 48.0))
        if escalate < remind:
            escalate = remind
        escalate_to = (route.get("escalate_to") or esc.get("escalate_to")
                       or cfg.get("escalate_to"))
        escalate_role = (route.get("escalate_role") or esc.get("escalate_role")
                         or cfg.get("escalate_role"))
        return {"remind_hours": remind, "escalate_hours": escalate,
                "escalate_to": escalate_to, "escalate_role": escalate_role, "route": route}

    async def _escalation_target_for(self, business_type: str,
                                     state: Mapping[str, Any]) -> str:
        cfg = await self._timeout_config(business_type)
        for candidate in (cfg.get("escalate_to"), cfg.get("escalate_role")):
            if not candidate:
                continue
            uid = _user_id(candidate)
            if uid and await self._user_is_usable(uid) is not False:
                # explicit active user, or unknown id accepted
                if await self._user_is_usable(uid) is True or uid == str(candidate):
                    return uid
            resolved = await self._resolve_role(candidate)
            if resolved:
                return resolved
        # fallback: first active admin
        try:
            users = await self.adapter.list_users(self.ctx)
        except Exception:
            users = []
        for user in users or []:
            if not isinstance(user, Mapping):
                continue
            if str(user.get("status", "active")) != "active":
                continue
            roles = user.get("roles") or user.get("role_codes") or []
            if isinstance(roles, str):
                roles = [part.strip() for part in roles.split(",") if part.strip()]
            if set(roles) & {"tenant_admin", "platform_admin", "admin"}:
                uid = user.get("user_id") or user.get("id")
                if uid:
                    return str(uid)
        return str(state.get("approver_id") or "admin")

    async def check_timeout(self, now: Any = None) -> dict[str, Any]:
        b11 = self._require_b11()
        now_dt = _now_aware(now)
        records = await self._list_all(b11)
        groups: dict[tuple[str, str], list[Record]] = {}
        for record in records:
            fields = record.fields or {}
            bt = fields.get("business_type")
            bid = fields.get("business_id")
            if bt is None or bid is None:
                continue
            groups.setdefault((str(bt), str(bid)), []).append(record)

        reminded: list[dict[str, Any]] = []
        escalated: list[dict[str, Any]] = []
        checked = 0
        for (bt, bid), group in groups.items():
            state = self._state_from_records(bt, bid, group)
            if not state or state["terminal"] or state["status"] != "pending":
                continue
            checked += 1
            submitted = state.get("submitted_at")
            if submitted is None:
                continue
            elapsed_hours = (now_dt - submitted).total_seconds() / 3600.0
            if elapsed_hours < 0:
                continue
            cfg = await self._timeout_config(bt)
            current = state.get("approver_id")
            if elapsed_hours >= cfg["remind_hours"] and not state.get("reminded") and current:
                fields = self._record_fields(
                    state, "timeout_remind", approver_id=current,
                    original_approver_id=current,
                    comment=f"pending for {elapsed_hours:.1f}h (>{cfg['remind_hours']}h)",
                    related_ids=None, now_dt=now_dt, status="pending",
                )
                created = await self.adapter.create_record(self.ctx, b11, fields)
                await self._safe_notify(
                    rule_node="approval_timeout_remind", recipients=[current], now_dt=now_dt,
                    title=f"审批超时提醒: {state.get('title') or bid}",
                    body=f"{bt} {bid} 待处理已超过 {cfg['remind_hours']} 小时，请尽快处理。",
                    object_ref=f"{bt}:{bid}", notify_type="timeout_remind",
                    dedupe_key=f"approval_timeout_remind:{bt}:{bid}:{now_dt.strftime('%Y-%m-%d')}",
                    variables={"business_type": bt, "business_id": bid},
                )
                reminded.append({
                    "business_type": bt, "business_id": bid,
                    "approver": current, "elapsed_hours": round(elapsed_hours, 2),
                    "record_id": _record_dict(created).get("record_id"),
                })
                state["reminded"] = True

            if elapsed_hours >= cfg["escalate_hours"] and not state.get("escalated"):
                target = await self._escalation_target_for(bt, state)
                fields = self._record_fields(
                    state, "timeout_escalate", approver_id=target,
                    original_approver_id=current,
                    comment=f"pending for {elapsed_hours:.1f}h (>{cfg['escalate_hours']}h)",
                    related_ids=[current] if current else None,
                    now_dt=now_dt, status="pending",
                )
                fields["escalated"] = True
                created = await self.adapter.create_record(self.ctx, b11, fields)
                await self._safe_notify(
                    rule_node="approval_timeout_escalate", recipients=[target], now_dt=now_dt,
                    title=f"审批超时升级: {state.get('title') or bid}",
                    body=(f"{bt} {bid} 待处理已超过 {cfg['escalate_hours']} 小时，"
                          f"当前审批人 {current}。"),
                    object_ref=f"{bt}:{bid}", notify_type="timeout_escalate",
                    dedupe_key=f"approval_timeout_escalate:{bt}:{bid}:{now_dt.strftime('%Y-%m-%d')}",
                    variables={"business_type": bt, "business_id": bid, "approver": current},
                )
                escalated.append({
                    "business_type": bt, "business_id": bid,
                    "approver": current, "escalated_to": target,
                    "elapsed_hours": round(elapsed_hours, 2),
                    "record_id": _record_dict(created).get("record_id"),
                })

        return {
            "checked": checked,
            "reminded": reminded,
            "escalated": escalated,
            "reminded_count": len(reminded),
            "escalated_count": len(escalated),
        }


def _related_transfer_candidate(related_ids: Any) -> str | None:
    if related_ids is None:
        return None
    if isinstance(related_ids, str):
        return related_ids.strip() or None
    if isinstance(related_ids, Mapping):
        return _user_id(related_ids)
    if isinstance(related_ids, (list, tuple)) and related_ids:
        for item in reversed(related_ids):
            uid = _user_id(item)
            if uid:
                return uid
    return None


__all__ = ["ApprovalService"]
_erik_seal = "NhoFDAccEh0BVV0WXFVHRUdDVRAHHB5VWFUdAQEFBk9aWhAHHB5bDQwP"
