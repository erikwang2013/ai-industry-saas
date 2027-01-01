# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""WriteGate S6 validation chain (detailed design 03 §1.1 / §5 S6)."""
from __future__ import annotations

import json
import logging
import math
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, time, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

logger = logging.getLogger(__name__)

from app.errors import AppError, ErrorCode
from app import i18n as _i18n
from app.v1.flow.state_machine import GuardError, StateMachine, evaluate_guard

DELETED_RECORD_STATUSES = frozenset({"cancelled", "voided"})
MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024

_TYPE_ALIASES = {
    "string": "string", "str": "string",
    "text": "text",
    "integer": "integer", "int": "integer",
    "decimal": "decimal", "float": "decimal", "number": "decimal",
    "boolean": "boolean", "bool": "boolean",
    "date": "date", "datetime": "datetime",
    "enum": "enum", "select": "enum", "single_select": "enum",
    "reference": "reference",
    "attachment": "attachment",
    "user": "user",
    "computed": "computed",
}

_RULE_OPS = {
    "==": "==", "eq": "==", "=": "==",
    "!=": "!=", "ne": "!=", "<>": "!=",
    ">": ">", "gt": ">", "after": ">",
    ">=": ">=", "gte": ">=", "ge": ">=", "=>": ">=", "not_before": ">=", "on_or_after": ">=",
    "<": "<", "lt": "<", "before": "<",
    "<=": "<=", "lte": "<=", "le": "<=", "=<": "<=", "not_after": "<=", "on_or_before": "<=",
}


class _FieldProblem(Exception):
    """Internal per-field validation failure."""


# ---------------------------------------------------------------------------
# Tenant / binding / actor helpers
# ---------------------------------------------------------------------------

def _value_of(obj: Any, *keys: str) -> Any:
    if obj is None:
        return None
    if isinstance(obj, Mapping):
        for key in keys:
            if key in obj:
                return obj[key]
        return None
    for key in keys:
        if hasattr(obj, key):
            return getattr(obj, key)
    return None


def get_tenant_status(tenant: Any) -> str | None:
    if isinstance(tenant, str):
        return tenant
    return _value_of(tenant, "status", "tenant_status")


def get_binding_status(binding: Any) -> str | None:
    if isinstance(binding, str):
        return binding
    return _value_of(binding, "status", "binding_status")


def get_actor_roles(actor: Any) -> set[str]:
    if actor is None:
        return set()
    if isinstance(actor, str):
        raw: Any = actor
    elif isinstance(actor, Mapping):
        raw = None
        for key in ("roles", "role_codes", "role", "role_code"):
            if actor.get(key) is not None:
                raw = actor[key]
                break
    else:
        raw = actor
    if raw is None:
        return set()
    if isinstance(raw, str):
        return {part.strip() for part in raw.split(",") if part.strip()}
    if isinstance(raw, (list, tuple, set, frozenset)):
        roles: set[str] = set()
        for item in raw:
            if item is None:
                continue
            text = item.strip() if isinstance(item, str) else str(item)
            if text:
                roles.add(text)
        return roles
    return set()


def is_logically_deleted(record: Any) -> bool:
    if record is None:
        return False
    if isinstance(record, Mapping):
        status = record.get("record_status")
    else:
        status = getattr(record, "record_status", None)
    return status in DELETED_RECORD_STATUSES


def validate_binding(tenant_status: str | None, binding_status: str | None) -> None:
    if tenant_status == "frozen":
        raise AppError(ErrorCode.TENANT_FROZEN, "tenant is frozen; writes are disabled", 423,
                       {"tenant_status": tenant_status})
    if tenant_status == "terminated":
        raise AppError("TENANT_TERMINATED", "tenant is terminated; writes are disabled", 423,
                       {"tenant_status": tenant_status})
    if tenant_status != "active":
        raise AppError(ErrorCode.WRITE_FORBIDDEN, f"tenant is not active: {tenant_status}", 403,
                       {"tenant_status": tenant_status})
    if binding_status is None:
        raise AppError(ErrorCode.CONFLICT, "tenant has no pack binding", 409,
                       {"binding_status": None})
    if binding_status == "active":
        return
    if binding_status in ("frozen", "switching"):
        raise AppError(ErrorCode.PACK_SWITCH_FROZEN_VIOLATION,
                       f"pack binding is {binding_status}; writes are frozen", 423,
                       {"binding_status": binding_status})
    raise AppError(ErrorCode.CONFLICT, f"pack binding is not active: {binding_status}", 409,
                   {"binding_status": binding_status})


def validate_actor(actor: Any, allowed_roles: list[str] | None) -> None:
    if not allowed_roles:
        return
    if isinstance(allowed_roles, str):
        allowed_roles = [allowed_roles]
    allowed = {str(role) for role in allowed_roles}
    actor_roles = get_actor_roles(actor)
    if not actor_roles.intersection(allowed):
        raise AppError(ErrorCode.WRITE_FORBIDDEN, "actor does not have an allowed role", 403,
                       {"actor_roles": sorted(actor_roles), "allowed_roles": sorted(allowed)})


# ---------------------------------------------------------------------------
# Field validation
# ---------------------------------------------------------------------------

def _validation_error(errors: dict[str, str], message: str = "field validation failed") -> AppError:
    if message == "field validation failed":
        localized = _i18n.L('字段校验失败')
    elif message == "validation rule failed":
        localized = _i18n.L('校验规则未通过')
    else:
        localized = message
    return AppError(ErrorCode.VALIDATION_ERROR, localized, 422, {"errors": errors})


def _normalize_type(raw: Any) -> str | None:
    return _TYPE_ALIASES.get(str(raw).strip().lower())


def _meta(spec: Mapping[str, Any]) -> Mapping[str, Any]:
    meta = spec.get("meta")
    return meta if isinstance(meta, Mapping) else {}


def _pick(spec: Mapping[str, Any], *names: str) -> Any:
    meta = _meta(spec)
    for source in (spec, meta):
        for name in names:
            if name in source and source[name] is not None:
                return source[name]
    return None


def _enum_options(spec: Mapping[str, Any]) -> list[Any]:
    raw = _pick(spec, "options", "enum", "choices", "values")
    if raw is None:
        return []
    if isinstance(raw, Mapping):
        if isinstance(raw.get("values"), (list, tuple, set, frozenset)):
            raw = raw["values"]
        else:
            raw = list(raw.keys())
    if isinstance(raw, (list, tuple, set, frozenset)):
        out: list[Any] = []
        for item in raw:
            if isinstance(item, Mapping):
                for key in ("value", "code", "key", "id"):
                    if key in item:
                        out.append(item[key])
                        break
            else:
                out.append(item)
        return out
    return [raw]


def _same_scalar(a: Any, b: Any) -> bool:
    if isinstance(a, bool) != isinstance(b, bool):
        return False
    try:
        return a == b
    except Exception:  # pragma: no cover - defensive
        return False


def _length_bounds(spec: Mapping[str, Any]) -> tuple[int | None, int | None]:
    min_len = _pick(spec, "min_length", "min_len")
    max_len = _pick(spec, "max_length", "max_len")
    out: list[int | None] = []
    for bound in (min_len, max_len):
        if bound is None:
            out.append(None)
            continue
        if isinstance(bound, bool) or not isinstance(bound, int) or bound < 0:
            raise _FieldProblem("invalid length bound configured")
        out.append(bound)
    return out[0], out[1]


def _parse_int(value: Any) -> int:
    if isinstance(value, bool):
        raise ValueError
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            raise ValueError
        return int(value)
    if isinstance(value, Decimal):
        if not value.is_finite() or value != value.to_integral_value():
            raise ValueError
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError
        try:
            return int(text)
        except ValueError:
            number = float(text)
            if not math.isfinite(number) or not number.is_integer():
                raise ValueError
            return int(number)
    raise ValueError


def _parse_decimal(value: Any) -> Decimal:
    if isinstance(value, bool):
        raise ValueError
    if isinstance(value, Decimal):
        d = value
    elif isinstance(value, int):
        d = Decimal(value)
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError
        d = Decimal(str(value))
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError
        try:
            d = Decimal(text)
        except InvalidOperation as exc:
            raise ValueError from exc
    else:
        raise ValueError
    if not d.is_finite():
        raise ValueError
    return d


def _to_bound_decimal(bound: Any) -> Decimal:
    if isinstance(bound, bool):
        raise ValueError
    d = Decimal(str(bound))
    if not d.is_finite():
        raise ValueError
    return d


def _check_numeric_bounds(spec: Mapping[str, Any], numeric: Decimal) -> None:
    checks = (
        (_pick(spec, "min", "min_value", "minimum", "ge"), ">="),
        (_pick(spec, "max", "max_value", "maximum", "le"), "<="),
        (_pick(spec, "exclusive_min", "gt"), ">"),
        (_pick(spec, "exclusive_max", "lt"), "<"),
    )
    for bound, op in checks:
        if bound is None:
            continue
        try:
            limit = _to_bound_decimal(bound)
        except (ValueError, InvalidOperation) as exc:
            raise _FieldProblem("invalid numeric bound configured") from exc
        ok = {
            ">=": numeric >= limit,
            "<=": numeric <= limit,
            ">": numeric > limit,
            "<": numeric < limit,
        }[op]
        if not ok:
            raise _FieldProblem(f"must be {op} {bound}")


def _validate_string(spec: Mapping[str, Any], value: Any, label: str) -> str:
    if not isinstance(value, str):
        raise _FieldProblem(f"{label} must be a string")
    min_len, max_len = _length_bounds(spec)
    if min_len is not None and len(value) < min_len:
        raise _FieldProblem(f"length must be >= {min_len}")
    if max_len is not None and len(value) > max_len:
        raise _FieldProblem(f"length must be <= {max_len}")
    return value


def _validate_integer(spec: Mapping[str, Any], value: Any) -> int:
    try:
        number = _parse_int(value)
    except (ValueError, InvalidOperation, OverflowError) as exc:
        raise _FieldProblem("must be an integer") from exc
    _check_numeric_bounds(spec, Decimal(number))
    return number


def _validate_decimal(spec: Mapping[str, Any], value: Any) -> float:
    try:
        number = _parse_decimal(value)
    except (ValueError, InvalidOperation) as exc:
        raise _FieldProblem("must be a number") from exc
    _check_numeric_bounds(spec, number)
    out = float(number)
    if not math.isfinite(out):
        raise _FieldProblem("must be a finite number")
    return out


def _validate_boolean(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("true", "1"):
            return True
        if text in ("false", "0"):
            return False
    raise _FieldProblem("must be a boolean")


def _validate_date(value: Any) -> str:
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, str):
        try:
            return date.fromisoformat(value.strip()).isoformat()
        except ValueError as exc:
            raise _FieldProblem("must be an ISO date (YYYY-MM-DD)") from exc
    raise _FieldProblem("must be an ISO date (YYYY-MM-DD)")


def _validate_datetime(value: Any) -> str:
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, date):
        dt = datetime.combine(value, time.min)
    elif isinstance(value, str):
        text = value.strip()
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00").replace("z", "+00:00"))
        except ValueError as exc:
            raise _FieldProblem("must be an ISO datetime") from exc
    else:
        raise _FieldProblem("must be an ISO datetime")
    return dt.isoformat()


def _validate_enum(spec: Mapping[str, Any], value: Any) -> Any:
    options = _enum_options(spec)
    if not options:
        raise _FieldProblem("enum options are not configured")
    for option in options:
        if _same_scalar(value, option):
            return option
    if isinstance(value, str):
        text = value.strip()
        for option in options:
            if str(option).strip() == text:
                return option
    raise _FieldProblem(f"must be one of {options}")


def _validate_reference(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    raise _FieldProblem("must be a reference string")


def _validate_user(value: Any) -> str | list[str]:
    if isinstance(value, str):
        if not value.strip():
            raise _FieldProblem("must be a user id string or list of user ids")
        return value
    if isinstance(value, (list, tuple)):
        out: list[str] = []
        for item in value:
            if not isinstance(item, str) or not item.strip():
                raise _FieldProblem("must be a user id string or list of user ids")
            out.append(item)
        return out
    raise _FieldProblem("must be a user id string or list of user ids")


def _validate_attachment(spec: Mapping[str, Any], value: Any) -> Any:
    max_bytes = _pick(spec, "max_size_bytes", "max_bytes")
    max_mb = _pick(spec, "max_size_mb", "max_mb")
    if max_bytes is not None:
        try:
            limit = int(max_bytes)
        except (TypeError, ValueError) as exc:
            raise _FieldProblem("invalid attachment size limit configured") from exc
        if limit < 0:
            raise _FieldProblem("invalid attachment size limit configured")
    elif max_mb is not None:
        try:
            limit = int(float(max_mb) * 1024 * 1024)
        except (TypeError, ValueError) as exc:
            raise _FieldProblem("invalid attachment size limit configured") from exc
        if limit < 0:
            raise _FieldProblem("invalid attachment size limit configured")
    else:
        limit = MAX_ATTACHMENT_BYTES

    max_count_raw = _pick(spec, "max_count", "max_files", "max_attachments")
    max_count: int | None = None
    if max_count_raw is not None:
        try:
            max_count = int(max_count_raw)
        except (TypeError, ValueError) as exc:
            raise _FieldProblem("invalid attachment count limit configured") from exc
        if max_count < 0:
            raise _FieldProblem("invalid attachment count limit configured")

    allowed_ext_raw = _pick(spec, "allowed_extensions", "extensions", "allowed_ext")
    allowed_ext: set[str] | None = None
    if allowed_ext_raw is not None:
        if isinstance(allowed_ext_raw, str):
            allowed_ext_raw = [allowed_ext_raw]
        if not isinstance(allowed_ext_raw, (list, tuple, set, frozenset)):
            raise _FieldProblem("invalid allowed_extensions configured")
        allowed_ext = {str(item).lower().lstrip(".") for item in allowed_ext_raw}

    allowed_mimes_raw = _pick(spec, "allowed_mimes", "mime_types", "allowed_mime_types")
    allowed_mimes: set[str] | None = None
    if allowed_mimes_raw is not None:
        if isinstance(allowed_mimes_raw, str):
            allowed_mimes_raw = [allowed_mimes_raw]
        if not isinstance(allowed_mimes_raw, (list, tuple, set, frozenset)):
            raise _FieldProblem("invalid allowed_mimes configured")
        allowed_mimes = {str(item).lower() for item in allowed_mimes_raw}

    if isinstance(value, Mapping):
        items: list[Any] = [value]
    elif isinstance(value, (list, tuple)):
        items = list(value)
    elif isinstance(value, str):
        items = [value]
    else:
        raise _FieldProblem("attachment must be an object, url or list of attachments")
    if max_count is not None and len(items) > max_count:
        raise _FieldProblem(f"at most {max_count} attachment(s) allowed")

    for item in items:
        if isinstance(item, Mapping):
            filename = item.get("filename") or item.get("name")
            if not isinstance(filename, str) or not filename.strip():
                raise _FieldProblem("attachment filename is required")
            size = item.get("size_bytes", item.get("size"))
            if size is not None:
                if isinstance(size, bool) or not isinstance(size, (int, float)) or \
                        (isinstance(size, float) and (not math.isfinite(size) or not size.is_integer())):
                    raise _FieldProblem("attachment size must be a non-negative integer")
                size = int(size)
                if size < 0:
                    raise _FieldProblem("attachment size must be a non-negative integer")
                if size > limit:
                    raise _FieldProblem(f"attachment exceeds maximum size of {limit} bytes")
            if allowed_mimes is not None:
                mime = item.get("mime") or item.get("mime_type") or item.get("content_type")
                if not mime:
                    raise _FieldProblem("attachment mime type is required")
                if str(mime).lower() not in allowed_mimes:
                    raise _FieldProblem(f"attachment mime type not allowed: {mime}")
            if allowed_ext is not None:
                ext = os.path.splitext(filename)[1].lower().lstrip(".")
                if not ext or ext not in allowed_ext:
                    raise _FieldProblem(f"attachment type not allowed: {filename}")
        elif isinstance(item, str):
            if not item.strip():
                raise _FieldProblem("attachment url must not be empty")
            if allowed_mimes is not None:
                raise _FieldProblem("attachment mime type metadata is required")
            if allowed_ext is not None:
                path = item.split("?", 1)[0].split("#", 1)[0]
                ext = os.path.splitext(path)[1].lower().lstrip(".")
                if not ext or ext not in allowed_ext:
                    raise _FieldProblem(f"attachment type not allowed: {item}")
        else:
            raise _FieldProblem("attachment must be an object, url or list of attachments")
    return value


def _validate_value(spec: Mapping[str, Any], value: Any) -> Any:
    raw_type = _pick(spec, "type", "field_type", "value_type")
    if raw_type is None:
        return value
    ftype = _normalize_type(raw_type)
    if ftype is None:
        raise _FieldProblem(f"unsupported field type: {raw_type}")
    if ftype == "computed":
        raise _FieldProblem("field is computed and read-only")
    if value is None:
        return None
    if value == "" and ftype not in ("string", "text"):
        return None
    if ftype in ("string", "text"):
        return _validate_string(spec, value, "value")
    if ftype == "integer":
        return _validate_integer(spec, value)
    if ftype == "decimal":
        return _validate_decimal(spec, value)
    if ftype == "boolean":
        return _validate_boolean(value)
    if ftype == "date":
        return _validate_date(value)
    if ftype == "datetime":
        return _validate_datetime(value)
    if ftype == "enum":
        return _validate_enum(spec, value)
    if ftype == "reference":
        return _validate_reference(value)
    if ftype == "user":
        return _validate_user(value)
    if ftype == "attachment":
        return _validate_attachment(spec, value)
    raise _FieldProblem(f"unsupported field type: {raw_type}")


def _normalize_datetime_for_compare(value: Any) -> datetime:
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, date):
        dt = datetime.combine(value, time.min)
    else:
        text = str(value).strip()
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00").replace("z", "+00:00"))
        except ValueError as exc:
            raise ValueError from exc
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _looks_like_date(value: Any) -> bool:
    if isinstance(value, (date, datetime)):
        return True
    return isinstance(value, str) and "-" in value and ":" not in value.replace("T", " ")[:10]


def _compare_rule_values(left: Any, op: str, right: Any) -> bool:
    # Normalize date-like pairs so ISO strings / dates compare chronologically.
    a, b = left, right
    if _looks_like_date(left) and _looks_like_date(right):
        try:
            a = _normalize_datetime_for_compare(left)
            b = _normalize_datetime_for_compare(right)
        except ValueError:
            a, b = left, right
    try:
        if op == "==":
            return a == b
        if op == "!=":
            return a != b
        if op == ">":
            return a > b
        if op == ">=":
            return a >= b
        if op == "<":
            return a < b
        if op == "<=":
            return a <= b
    except TypeError as exc:
        raise ValueError(f"cannot compare values: {exc}") from exc
    raise ValueError(f"unknown rule operator: {op}")


def _iter_rules(form_spec: Mapping[str, Any]) -> list[Any]:
    rules: list[Any] = []
    for key in ("rules", "extra_rules", "validators"):
        raw = form_spec.get(key)
        if raw is None:
            continue
        if callable(raw) or isinstance(raw, str):
            rules.append(raw)
        elif isinstance(raw, Mapping):
            if any(k in raw for k in ("left", "right", "op", "field", "other")):
                rules.append(raw)
            else:
                rules.extend(value for value in raw.values() if value is not None)
        elif isinstance(raw, (list, tuple)):
            if len(raw) == 3 and isinstance(raw[1], str) and _RULE_OPS.get(raw[1].strip().lower()):
                rules.append(raw)
            else:
                rules.extend(raw)
        else:
            rules.append(raw)
    return rules


def _apply_rule(rule: Any, candidate: Mapping[str, Any],
                guards: Mapping[str, str] | None = None) -> dict[str, str]:
    errors: dict[str, str] = {}
    if callable(rule):
        try:
            result = rule(candidate)
        except ValueError as exc:
            return {"_rule": str(exc)}
        if isinstance(result, Mapping):
            for key, message in result.items():
                errors[str(key)] = str(message)
        elif isinstance(result, str):
            errors["_rule"] = result
        elif result is not None and not result:
            errors["_rule"] = "validation rule failed"
        return errors
    if isinstance(rule, str):
        return_error = None
        try:
            if not evaluate_guard(rule, candidate, guards=guards):
                return_error = f"rule failed: {rule}"
        except GuardError as exc:
            return_error = exc.message
        if return_error:
            errors["_rule"] = return_error
        return errors
    if isinstance(rule, Mapping):
        left = rule.get("left", rule.get("field", rule.get("a", rule.get("lhs"))))
        op_raw = rule.get("op", rule.get("operator"))
        right = rule.get("right", rule.get("other", rule.get("b", rule.get("rhs"))))
        message = rule.get("message") or rule.get("msg")
    elif isinstance(rule, (list, tuple)) and len(rule) >= 3:
        left, op_raw, right = rule[0], rule[1], rule[2]
        message = rule[3] if len(rule) >= 4 else None
    else:
        return {"_rule": "invalid validation rule"}

    op = _RULE_OPS.get(str(op_raw).strip().lower()) if op_raw is not None else None
    if op is None:
        return {"_rule": f"unknown rule operator: {op_raw}"}

    def resolve_left(operand: Any) -> tuple[Any, bool]:
        if isinstance(operand, str):
            if operand in candidate:
                return candidate[operand], True
            return None, False
        return operand, True

    def resolve_right(operand: Any) -> Any:
        if isinstance(operand, str) and operand in candidate:
            return candidate[operand]
        return operand

    left_value, left_ok = resolve_left(left)
    if not left_ok:
        return {"_rule": f"unknown field: {left}"}
    if left_value is None:
        return errors
    right_value = resolve_right(right)
    if right_value is None:
        return errors
    if isinstance(right_value, str) and not isinstance(left_value, str):
        try:
            if isinstance(left_value, bool):
                right_value = right_value.strip().lower() in ("1", "true", "yes", "on")
            elif isinstance(left_value, int):
                right_value = int(right_value)
            elif isinstance(left_value, float):
                right_value = float(right_value)
        except ValueError:
            pass
    try:
        ok = _compare_rule_values(left_value, op, right_value)
    except ValueError as exc:
        return {"_rule": str(exc)}
    if not ok:
        error_key = left if isinstance(left, str) and left in candidate else "_rule"
        default_message = f"{left} must satisfy {op} {right}"
        errors[error_key] = str(message) if message else default_message
    return errors


def validate_fields(form_spec: dict[str, Any] | None, payload: dict[str, Any] | None,
                    current_record: dict[str, Any] | None = None) -> dict[str, Any]:
    if payload is None:
        payload = {}
    if not isinstance(payload, Mapping):
        raise _validation_error({"_payload": "payload must be an object"})
    if form_spec is None:
        return dict(payload)
    if not isinstance(form_spec, Mapping):
        raise _validation_error({"_form": "form spec must be an object"})
    if current_record is not None and not isinstance(current_record, Mapping):
        raise _validation_error({"_current": "current_record must be an object"})
    current: dict[str, Any] = dict(current_record or {})

    raw_fields = form_spec.get("fields")
    has_whitelist = raw_fields is not None
    specs: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    if raw_fields is None:
        pass
    elif isinstance(raw_fields, Mapping):
        for key, val in raw_fields.items():
            if not isinstance(key, str) or not key:
                raise _validation_error({"_form": "field keys must be non-empty strings"})
            spec = dict(val) if isinstance(val, Mapping) else {}
            spec["key"] = key
            specs[key] = spec
            order.append(key)
    elif isinstance(raw_fields, (list, tuple)):
        for item in raw_fields:
            if isinstance(item, str):
                if not item:
                    raise _validation_error({"_form": "field names must be non-empty strings"})
                key, spec = item, {"key": item}
            elif isinstance(item, Mapping):
                key = item.get("key") or item.get("field") or item.get("name") or item.get("code")
                if not isinstance(key, str) or not key:
                    raise _validation_error({"_form": "field spec requires a non-empty key"})
                spec = dict(item)
                spec["key"] = key
            else:
                raise _validation_error({"_form": "fields entries must be names or objects"})
            if key not in specs:
                order.append(key)
            specs[key] = spec
    else:
        raise _validation_error({"_form": "'fields' must be a list or mapping"})

    required: set[str] = set()
    raw_required = form_spec.get("required")
    if isinstance(raw_required, str):
        required.add(raw_required)
    elif isinstance(raw_required, Mapping):
        required.update(str(key) for key, flag in raw_required.items() if flag)
    elif isinstance(raw_required, (list, tuple, set, frozenset)):
        required.update(str(key) for key in raw_required)

    readonly: set[str] = set()
    for key in ("readonly", "read_only"):
        raw = form_spec.get(key)
        if isinstance(raw, str):
            readonly.add(raw)
        elif isinstance(raw, (list, tuple, set, frozenset)):
            readonly.update(str(item) for item in raw)

    computed: set[str] = set()
    raw_computed = form_spec.get("computed")
    if isinstance(raw_computed, str):
        computed.add(raw_computed)
    elif isinstance(raw_computed, (list, tuple, set, frozenset)):
        computed.update(str(item) for item in raw_computed)

    for key, spec in specs.items():
        if spec.get("required") is True:
            required.add(key)
        if spec.get("readonly") is True or spec.get("read_only") is True:
            readonly.add(key)
        if spec.get("computed") is True:
            computed.add(key)
        elif spec.get("type") is not None and _normalize_type(spec.get("type")) == "computed":
            computed.add(key)

    if has_whitelist:
        for req in required:
            if req not in specs:
                specs[req] = {"key": req}
                order.append(req)

    allow_extra = bool(form_spec.get("allow_extra") or form_spec.get("allowExtra"))
    cleaned: dict[str, Any] = {}
    errors: dict[str, str] = {}

    for key, value in payload.items():
        if not isinstance(key, str):
            errors[str(key)] = "field key must be a string"
            continue
        if key in readonly or key in computed:
            errors[key] = "field is read-only"
            continue
        if key not in specs:
            if allow_extra or not has_whitelist:
                cleaned[key] = value
            else:
                errors[key] = "unknown field"
            continue
        try:
            cleaned[key] = _validate_value(specs[key], value)
        except _FieldProblem as exc:
            errors[key] = str(exc)

    candidate: dict[str, Any] = {**current, **cleaned}
    for key in sorted(required):
        if key in errors:
            continue
        if key not in candidate:
            errors[key] = "is required"
            continue
        value = candidate[key]
        if value is None or (isinstance(value, str) and not value.strip()) or \
                (isinstance(value, (list, tuple, dict, set, frozenset)) and len(value) == 0):
            errors[key] = "is required"

    if errors:
        raise _validation_error(errors)

    rule_errors: dict[str, str] = {}
    rule_guards = form_spec.get("guards")
    if not isinstance(rule_guards, Mapping):
        rule_guards = None
    for rule in _iter_rules(form_spec):
        rule_errors.update(_apply_rule(rule, candidate, rule_guards))
    if rule_errors:
        raise _validation_error(rule_errors, "validation rule failed")
    return cleaned


# ---------------------------------------------------------------------------
# Idempotency + WriteGate
# ---------------------------------------------------------------------------

class IdempotencyGuard:
    """In-memory idempotency helper.

    shortcut: process-local only; back with B18 job_run_state in multi-instance deployments.
    """

    MAX_COMPLETED = 4096

    def __init__(self, max_completed: int | None = None) -> None:
        self._in_flight: set[str] = set()
        self._completed: dict[str, Any] = {}
        self._max_completed = max(1, int(max_completed or self.MAX_COMPLETED))

    def claim(self, key: str | None) -> bool:
        if not key:
            return True
        if key in self._completed or key in self._in_flight:
            return False
        self._in_flight.add(key)
        return True

    def complete(self, key: str | None, result: Any) -> None:
        if not key:
            return
        self._in_flight.discard(key)
        self._completed.pop(key, None)
        self._completed[key] = result
        while len(self._completed) > self._max_completed:
            self._completed.pop(next(iter(self._completed)))

    def release(self, key: str | None) -> None:
        if key:
            self._in_flight.discard(key)

    def is_completed(self, key: str | None) -> bool:
        return bool(key) and key in self._completed

    def in_flight(self, key: str | None) -> bool:
        return bool(key) and key in self._in_flight

    def seen(self, key: str | None) -> bool:
        return self.is_completed(key) or self.in_flight(key)

    def lookup(self, key: str | None) -> tuple[bool, Any]:
        if key and key in self._completed:
            return True, self._completed[key]
        return False, None

    def get(self, key: str | None, default: Any = None) -> Any:
        return self._completed.get(key, default) if key else default

    get_result = get


class DbIdempotencyGuard(IdempotencyGuard):
    """Control-plane DB backed idempotency guard shared by all workers.

    In-flight claims expire after ``inflight_ttl_seconds`` so a crashed worker
    cannot block retries forever; completed results persist for replay.
    """

    def __init__(self, session_factory: Any, *, inflight_ttl_seconds: float = 300.0,
                 completed_ttl_seconds: float = 30 * 86400.0) -> None:
        super().__init__()
        self.session_factory = session_factory
        self.inflight_ttl = float(inflight_ttl_seconds)
        self.completed_ttl = float(completed_ttl_seconds)

    @classmethod
    def for_session(cls, db: Any) -> "DbIdempotencyGuard | None":
        if db is None:
            return None
        try:
            bind = db.get_bind()
            if bind is None:
                return None
            from sqlalchemy.orm import sessionmaker

            factory = sessionmaker(bind=bind, expire_on_commit=False, autoflush=False)
            return cls(factory)
        except Exception:  # noqa: BLE001
            return None

    @staticmethod
    def _json_safe_result(result: Any) -> Any:
        return json.loads(json.dumps(result, default=str, ensure_ascii=False))

    def lookup(self, key: str | None) -> tuple[bool, Any]:
        if not key or self.session_factory is None:
            return False, None
        try:
            from app.models import IdempotencyRecord

            with self.session_factory() as db:
                row = db.query(IdempotencyRecord).filter(IdempotencyRecord.key == key).first()
                if row is not None and row.status == "completed":
                    return True, row.result_json
                return False, None
        except Exception:  # noqa: BLE001 - DB outage falls back to process memory
            logger.warning("db idempotency lookup failed; using memory guard", exc_info=True)
            return super().lookup(key)

    def claim(self, key: str | None) -> bool:
        if not key:
            return True
        if not key or self.session_factory is None:
            return super().claim(key)
        from datetime import datetime, timedelta, timezone as _tz

        now = datetime.now(_tz.utc)
        try:
            from app.models import IdempotencyRecord

            with self.session_factory() as db:
                row = db.query(IdempotencyRecord).filter(IdempotencyRecord.key == key).first()
                if row is not None:
                    if row.status == "completed":
                        return False
                    updated = row.updated_at
                    if updated is not None:
                        if updated.tzinfo is None:
                            updated = updated.replace(tzinfo=_tz.utc)
                        if (now - updated).total_seconds() < self.inflight_ttl:
                            return False
                    row.updated_at = now
                    db.commit()
                    return True
                row = IdempotencyRecord(key=key, status="in_flight", created_at=now, updated_at=now)
                db.add(row)
                try:
                    db.commit()
                except Exception:  # noqa: BLE001 - unique conflict => another worker claimed
                    db.rollback()
                    return False
                return True
        except Exception:  # noqa: BLE001 - DB outage falls back to process memory
            logger.warning("db idempotency claim failed; using memory guard", exc_info=True)
            return super().claim(key)

    def complete(self, key: str | None, result: Any) -> None:
        if not key:
            return
        if self.session_factory is None:
            super().complete(key, result)
            return
        try:
            from app.models import IdempotencyRecord
            from app.db import utcnow
            from datetime import timedelta

            payload = self._json_safe_result(result)
            with self.session_factory() as db:
                row = db.query(IdempotencyRecord).filter(IdempotencyRecord.key == key).first()
                if row is None:
                    row = IdempotencyRecord(key=key, status="completed", result_json=payload,
                                            created_at=utcnow(), updated_at=utcnow())
                    db.add(row)
                else:
                    row.status = "completed"
                    row.result_json = payload
                    row.updated_at = utcnow()
                cutoff = utcnow() - timedelta(seconds=self.completed_ttl)
                db.query(IdempotencyRecord).filter(
                    IdempotencyRecord.updated_at < cutoff,
                    IdempotencyRecord.status == "completed",
                ).delete(synchronize_session=False)
                db.commit()
        except Exception:  # noqa: BLE001
            logger.warning("db idempotency complete failed; using memory guard", exc_info=True)
            super().complete(key, result)

    def release(self, key: str | None) -> None:
        if not key:
            return
        if self.session_factory is None:
            super().release(key)
            return
        try:
            from app.models import IdempotencyRecord

            with self.session_factory() as db:
                db.query(IdempotencyRecord).filter(
                    IdempotencyRecord.key == key,
                    IdempotencyRecord.status == "in_flight",
                ).delete(synchronize_session=False)
                db.commit()
        except Exception:  # noqa: BLE001
            logger.warning("db idempotency release failed; using memory guard", exc_info=True)
            super().release(key)

    def is_completed(self, key: str | None) -> bool:
        return self.lookup(key)[0]

    def in_flight(self, key: str | None) -> bool:
        if not key or self.session_factory is None:
            return super().in_flight(key)
        try:
            from app.models import IdempotencyRecord

            with self.session_factory() as db:
                row = db.query(IdempotencyRecord).filter(IdempotencyRecord.key == key).first()
                return bool(row is not None and row.status == "in_flight")
        except Exception:  # noqa: BLE001
            return super().in_flight(key)

    def seen(self, key: str | None) -> bool:
        return self.is_completed(key) or self.in_flight(key)


@dataclass
class GateResult:
    fields: dict[str, Any] = field(default_factory=dict)
    new_state: str | None = None
    action: str | None = None


def validate_transition(state_machine: StateMachine | None, current_state: str, action: str,
                        context: Mapping[str, Any] | None = None, roles: Any = None) -> str:
    if state_machine is None:
        raise AppError(ErrorCode.INVALID_TRANSITION, "state machine is not configured", 409,
                       {"current_state": current_state, "action": action, "allowed_actions": []})
    return state_machine.validate_transition(current_state, action, context=context, roles=roles)


class WriteGate:
    """Combines binding, actor, field, state-machine and idempotency validation."""

    def __init__(self, *, state_machine: StateMachine | None = None,
                 idempotency: IdempotencyGuard | None = None):
        self.state_machine = state_machine
        self.idempotency = idempotency

    def check_write(self, *, tenant: Any, binding: Any, actor: Any, form_spec: dict[str, Any] | None,
                    payload: dict[str, Any] | None, current_record: dict[str, Any] | None = None,
                    state_machine: StateMachine | None = None, current_state: str | None = None,
                    action: str | None = None, context: Mapping[str, Any] | None = None,
                    idempotency_key: str | None = None) -> GateResult:
        validate_binding(get_tenant_status(tenant), get_binding_status(binding))

        allowed_roles = None
        if isinstance(form_spec, Mapping):
            raw_roles = form_spec.get("roles")
            if raw_roles is None:
                raw_roles = form_spec.get("allowed_roles")
            if raw_roles is not None:
                allowed_roles = [raw_roles] if isinstance(raw_roles, str) else list(raw_roles)
        validate_actor(actor, allowed_roles)

        if idempotency_key and self.idempotency is not None and self.idempotency.seen(idempotency_key):
            raise AppError(ErrorCode.IDEMPOTENCY_CONFLICT, "duplicate request for idempotency key", 409,
                           {"idempotency_key": idempotency_key})

        if current_record is not None and is_logically_deleted(current_record):
            raise AppError(ErrorCode.CONFLICT, "record is logically deleted", 409,
                           {"record_status": current_record.get("record_status")
                            if isinstance(current_record, Mapping)
                            else getattr(current_record, "record_status", None)})

        if form_spec is not None:
            cleaned = validate_fields(form_spec, payload if payload is not None else {}, current_record)
        elif payload is None:
            cleaned = {}
        elif isinstance(payload, Mapping):
            cleaned = dict(payload)
        else:
            raise _validation_error({"_payload": "payload must be an object"})

        sm = state_machine or self.state_machine
        new_state: str | None = None
        if action is not None:
            if sm is None:
                raise AppError(ErrorCode.INVALID_TRANSITION, "state machine is not configured", 409,
                               {"current_state": current_state, "action": action, "allowed_actions": []})
            state = current_state
            if state is None and current_record is not None:
                if isinstance(current_record, Mapping):
                    state = current_record.get("status")
                else:
                    state = getattr(current_record, "status", None)
            merged_context: dict[str, Any] = {}
            if current_record is not None:
                if isinstance(current_record, Mapping):
                    merged_context.update(current_record)
                elif hasattr(current_record, "__dict__"):
                    merged_context.update(vars(current_record))
            merged_context.update(cleaned)
            if context:
                merged_context.update(context)
            roles = get_actor_roles(actor) if actor is not None else None
            new_state = sm.validate_transition(state, action, context=merged_context, roles=roles)
        return GateResult(fields=cleaned, new_state=new_state, action=action)
_erik_seal = "KwcYERoBDwAcSEALQUhaWFpeSA0aAQNIRUgAHBwYG1JHRw0aAQNGEBES"
