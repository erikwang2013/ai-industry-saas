from __future__ import annotations

from datetime import date, datetime
from types import SimpleNamespace

import pytest

from app.errors import AppError, ErrorCode
from app.v1.flow.state_machine import StateMachine
from app.v1.flow.write_gate import (
    GateResult,
    IdempotencyGuard,
    WriteGate,
    is_logically_deleted,
    validate_actor,
    validate_binding,
    validate_fields,
    validate_transition,
)


def _err(exc_info) -> AppError:
    return exc_info.value


# ---------------------------------------------------------------------------
# Binding / actor
# ---------------------------------------------------------------------------

def test_validate_binding_accepts_active():
    assert validate_binding("active", "active") is None
    assert validate_binding("active", "active") is None


@pytest.mark.parametrize("tenant_status,binding_status,code,status", [
    ("frozen", "active", ErrorCode.TENANT_FROZEN, 423),
    ("terminated", "active", "TENANT_TERMINATED", 423),
    ("provisioning", "active", ErrorCode.WRITE_FORBIDDEN, 403),
    (None, "active", ErrorCode.WRITE_FORBIDDEN, 403),
    ("active", "frozen", ErrorCode.PACK_SWITCH_FROZEN_VIOLATION, 423),
    ("active", "switching", ErrorCode.PACK_SWITCH_FROZEN_VIOLATION, 423),
    ("active", "installing", ErrorCode.CONFLICT, 409),
    ("active", "archived", ErrorCode.CONFLICT, 409),
    ("active", None, ErrorCode.CONFLICT, 409),
    ("active", "unknown", ErrorCode.CONFLICT, 409),
])
def test_validate_binding_rejections(tenant_status, binding_status, code, status):
    with pytest.raises(AppError) as exc:
        validate_binding(tenant_status, binding_status)
    err = _err(exc)
    assert err.code == code
    assert err.status_code == status
    assert err.details


def test_validate_actor_intersection():
    assert validate_actor(None, None) is None
    assert validate_actor(None, []) is None
    assert validate_actor({"roles": ["R3", "R4"]}, ["R4"]) is None
    assert validate_actor({"role": "R3"}, ["R3"]) is None
    assert validate_actor({"role_codes": "R1,R2"}, ["R2"]) is None
    assert validate_actor(["R1"], ["R1"]) is None
    assert validate_actor("R1", ["R1"]) is None
    assert validate_actor("R1,R2", ["R2"]) is None


def test_validate_actor_denied():
    with pytest.raises(AppError) as exc:
        validate_actor({"roles": ["R1"]}, ["R3", "R4"])
    err = _err(exc)
    assert err.code == ErrorCode.WRITE_FORBIDDEN
    assert err.status_code == 403
    assert err.details["actor_roles"] == ["R1"]
    assert err.details["allowed_roles"] == ["R3", "R4"]

    with pytest.raises(AppError) as exc:
        validate_actor(None, ["R1"])
    assert exc.value.code == ErrorCode.WRITE_FORBIDDEN
    assert exc.value.status_code == 403

    with pytest.raises(AppError) as exc:
        validate_actor({"name": "no roles"}, ["R1"])
    assert exc.value.code == ErrorCode.WRITE_FORBIDDEN


# ---------------------------------------------------------------------------
# validate_fields
# ---------------------------------------------------------------------------

def test_validate_fields_whitelist_unknown_extra_and_readonly():
    form = {
        "fields": [
            "note",
            {"key": "calc", "type": "computed"},
            {"key": "code", "type": "string", "readonly": True},
        ],
        "readonly": ["locked"],
    }
    assert validate_fields(form, {"note": "hi"}) == {"note": "hi"}
    assert validate_fields(form, {"note": 123}) == {"note": 123}  # bare name: whitelist only

    with pytest.raises(AppError) as exc:
        validate_fields(form, {"note": "hi", "other": 1})
    err = _err(exc)
    assert err.code == ErrorCode.VALIDATION_ERROR
    assert err.status_code == 422
    assert err.details["errors"] == {"other": "unknown field"}

    with pytest.raises(AppError) as exc:
        validate_fields(form, {"calc": 1, "code": "X", "locked": True})
    errors = exc.value.details["errors"]
    assert set(errors) == {"calc", "code", "locked"}
    assert all("read-only" in message for message in errors.values())

    relaxed = {**form, "allow_extra": True}
    cleaned = validate_fields(relaxed, {"note": "hi", "extra": {"a": 1}})
    assert cleaned == {"note": "hi", "extra": {"a": 1}}


def test_validate_fields_mapping_fields_and_no_whitelist():
    form = {"fields": {"a": {"type": "integer"}, "b": {"type": "string", "required": True}}}
    assert validate_fields(form, {"a": "2", "b": "x"}) == {"a": 2, "b": "x"}
    with pytest.raises(AppError) as exc:
        validate_fields(form, {"a": "2"})
    assert exc.value.details["errors"] == {"b": "is required"}

    # form without "fields" does not restrict unknown keys, but still applies readonly/required
    form2 = {"required": ["a"], "readonly": ["id"]}
    assert validate_fields(form2, {"a": 1, "b": 2}) == {"a": 1, "b": 2}
    with pytest.raises(AppError) as exc:
        validate_fields(form2, {"id": 5})
    assert set(exc.value.details["errors"]) == {"id", "a"}


def test_validate_fields_required_and_current_record():
    form = {
        "fields": [
            {"key": "name", "type": "string", "required": True},
            {"key": "tags"},
        ],
        "required": ["tags"],
    }
    assert validate_fields(form, {"name": "M-1", "tags": ["a"]}) == {"name": "M-1", "tags": ["a"]}
    with pytest.raises(AppError) as exc:
        validate_fields(form, {"name": "   ", "tags": []})
    errors = exc.value.details["errors"]
    assert errors == {"name": "is required", "tags": "is required"}
    with pytest.raises(AppError) as exc:
        validate_fields(form, {"name": "M-1", "tags": None})
    assert exc.value.details["errors"] == {"tags": "is required"}

    # partial update satisfied by current_record
    cleaned = validate_fields(form, {"name": "M-2"}, current_record={"name": "M-1", "tags": ["a"]})
    assert cleaned == {"name": "M-2"}
    # current record missing required still fails
    with pytest.raises(AppError) as exc:
        validate_fields(form, {"name": "M-2"}, current_record={"name": "M-1"})
    assert exc.value.details["errors"] == {"tags": "is required"}

    # required key absent from fields list is accepted
    form2 = {"fields": ["a"], "required": ["b"]}
    assert validate_fields(form2, {"a": 1, "b": "x"}) == {"a": 1, "b": "x"}
    with pytest.raises(AppError) as exc:
        validate_fields(form2, {"a": 1})
    assert exc.value.details["errors"] == {"b": "is required"}


def test_validate_fields_string_and_text_types():
    form = {"fields": [
        {"key": "code", "type": "string", "min_length": 2, "max_length": 5},
        {"key": "body", "type": "text", "max_length": 4},
    ]}
    assert validate_fields(form, {"code": "ABC", "body": "ok"}) == {"code": "ABC", "body": "ok"}
    with pytest.raises(AppError) as exc:
        validate_fields(form, {"code": 123, "body": 5})
    errors = exc.value.details["errors"]
    assert "string" in errors["code"] and "string" in errors["body"]
    with pytest.raises(AppError) as exc:
        validate_fields(form, {"code": "A", "body": "toolong"})
    errors = exc.value.details["errors"]
    assert errors["code"] == "length must be >= 2"
    assert errors["body"] == "length must be <= 4"
    # optional empty string is a valid string value
    assert validate_fields({"fields": [{"key": "code", "type": "string"}]}, {"code": ""}) == {"code": ""}


def test_validate_fields_integer_coercion_and_bounds():
    form = {"fields": [{"key": "qty", "type": "integer", "min": 1, "max": 10}]}
    assert validate_fields(form, {"qty": 5}) == {"qty": 5}
    assert validate_fields(form, {"qty": "7"}) == {"qty": 7}
    assert validate_fields(form, {"qty": 4.0}) == {"qty": 4}
    assert validate_fields(form, {"qty": ""}) == {"qty": None}
    assert validate_fields(form, {"qty": None}) == {"qty": None}
    for bad in [4.5, "abc", True, [], {}, "nan"]:
        with pytest.raises(AppError) as exc:
            validate_fields(form, {"qty": bad})
        assert "integer" in exc.value.details["errors"]["qty"]
    with pytest.raises(AppError) as exc:
        validate_fields(form, {"qty": 0})
    assert exc.value.details["errors"]["qty"] == "must be >= 1"
    with pytest.raises(AppError) as exc:
        validate_fields(form, {"qty": 11})
    assert exc.value.details["errors"]["qty"] == "must be <= 10"

    meta_form = {"fields": [{"key": "qty", "type": "integer", "meta": {"gt": 0, "lt": 5}}]}
    assert validate_fields(meta_form, {"qty": 4}) == {"qty": 4}
    with pytest.raises(AppError) as exc:
        validate_fields(meta_form, {"qty": 5})
    assert exc.value.details["errors"]["qty"] == "must be < 5"


def test_validate_fields_decimal_coercion_and_bounds():
    form = {"fields": [{"key": "price", "type": "decimal", "min": 0, "max": 1000}]}
    assert validate_fields(form, {"price": "12.50"}) == {"price": 12.5}
    assert validate_fields(form, {"price": 3}) == {"price": 3.0}
    assert validate_fields(form, {"price": 0}) == {"price": 0.0}
    for bad in ["nan", "inf", "-inf", "abc", True, []]:
        with pytest.raises(AppError) as exc:
            validate_fields(form, {"price": bad})
        assert "number" in exc.value.details["errors"]["price"]
    with pytest.raises(AppError) as exc:
        validate_fields(form, {"price": "-0.01"})
    assert exc.value.details["errors"]["price"] == "must be >= 0"
    with pytest.raises(AppError) as exc:
        validate_fields(form, {"price": "1000.01"})
    assert exc.value.details["errors"]["price"] == "must be <= 1000"


def test_validate_fields_boolean():
    form = {"fields": [{"key": "urgent", "type": "boolean"}]}
    assert validate_fields(form, {"urgent": True}) == {"urgent": True}
    assert validate_fields(form, {"urgent": False}) == {"urgent": False}
    assert validate_fields(form, {"urgent": "true"}) == {"urgent": True}
    assert validate_fields(form, {"urgent": "FALSE"}) == {"urgent": False}
    assert validate_fields(form, {"urgent": 1}) == {"urgent": True}
    assert validate_fields(form, {"urgent": 0}) == {"urgent": False}
    assert validate_fields(form, {"urgent": ""}) == {"urgent": None}
    for bad in ["yes", 2, "maybe", [], {}]:
        with pytest.raises(AppError) as exc:
            validate_fields(form, {"urgent": bad})
        assert "boolean" in exc.value.details["errors"]["urgent"]


def test_validate_fields_date_and_datetime():
    form = {"fields": [
        {"key": "start", "type": "date"},
        {"key": "due", "type": "datetime"},
    ]}
    assert validate_fields(form, {"start": "2026-01-02"}) == {"start": "2026-01-02"}
    assert validate_fields(form, {"start": date(2026, 1, 3)}) == {"start": "2026-01-03"}
    assert validate_fields(form, {"start": datetime(2026, 1, 4, 8, 30)}) == {"start": "2026-01-04"}
    assert validate_fields(form, {"due": "2026-01-01T10:00:00Z"}) == {"due": "2026-01-01T10:00:00+00:00"}
    assert validate_fields(form, {"due": "2026-01-01 10:00"}) == {"due": "2026-01-01T10:00:00"}
    assert validate_fields(form, {"due": "2026-01-01T10:00:00+08:00"}) == {"due": "2026-01-01T10:00:00+08:00"}
    assert validate_fields(form, {"due": date(2026, 1, 1)}) == {"due": "2026-01-01T00:00:00"}
    assert validate_fields(form, {"start": ""}) == {"start": None}
    for bad in ["2026/01/01", "2026-13-01", 20260101, []]:
        with pytest.raises(AppError) as exc:
            validate_fields(form, {"start": bad})
        assert "ISO date" in exc.value.details["errors"]["start"]
    for bad in ["2026-01-01T99:00:00", "not-a-date", 123]:
        with pytest.raises(AppError) as exc:
            validate_fields(form, {"due": bad})
        assert "ISO datetime" in exc.value.details["errors"]["due"]


def test_validate_fields_enum_options():
    form = {"fields": [
        {"key": "status", "type": "enum", "options": ["设计中", "已完成"]},
        {"key": "level", "type": "enum", "options": [{"value": 1, "label": "低"}, {"value": 2, "label": "高"}]},
        {"key": "kind", "type": "enum", "options": {"A": "甲", "B": "乙"}},
    ]}
    assert validate_fields(form, {"status": "设计中"}) == {"status": "设计中"}
    assert validate_fields(form, {"level": 2}) == {"level": 2}
    assert validate_fields(form, {"level": "1"}) == {"level": 1}
    assert validate_fields(form, {"kind": "B"}) == {"kind": "B"}
    assert validate_fields(form, {"status": ""}) == {"status": None}
    with pytest.raises(AppError) as exc:
        validate_fields(form, {"status": "unknown"})
    assert "must be one of" in exc.value.details["errors"]["status"]
    with pytest.raises(AppError) as exc:
        validate_fields(form, {"level": 3, "kind": True})
    errors = exc.value.details["errors"]
    assert "must be one of" in errors["level"]
    assert "must be one of" in errors["kind"]
    with pytest.raises(AppError) as exc:
        validate_fields({"fields": [{"key": "x", "type": "enum"}]}, {"x": "a"})
    assert "options" in exc.value.details["errors"]["x"]


def test_validate_fields_reference_and_user():
    form = {"fields": [
        {"key": "ref", "type": "reference"},
        {"key": "owner", "type": "user"},
    ]}
    assert validate_fields(form, {"ref": "M-001", "owner": "u1"}) == {"ref": "M-001", "owner": "u1"}
    assert validate_fields(form, {"ref": 42}) == {"ref": "42"}
    assert validate_fields(form, {"owner": ["u1", "u2"]}) == {"owner": ["u1", "u2"]}
    assert validate_fields(form, {"ref": "", "owner": ""}) == {"ref": None, "owner": None}
    with pytest.raises(AppError) as exc:
        validate_fields(form, {"ref": 4.5, "owner": [1]})
    errors = exc.value.details["errors"]
    assert "reference" in errors["ref"]
    assert "user" in errors["owner"]
    with pytest.raises(AppError) as exc:
        validate_fields(form, {"owner": "  "})
    assert "user" in exc.value.details["errors"]["owner"]


def test_validate_fields_attachment_rules():
    form = {"fields": [{
        "key": "files", "type": "attachment", "max_count": 2,
        "allowed_extensions": [".pdf", "dwg"],
        "allowed_mimes": ["application/pdf", "image/png"],
    }]}
    ok = {"files": [
        {"filename": "a.pdf", "size_bytes": 100, "mime": "application/pdf"},
        {"filename": "b.dwg", "size_bytes": 200, "mime": "image/png"},
    ]}
    assert validate_fields(form, ok) == ok
    # mime is required when an allowed_mimes whitelist is configured
    with pytest.raises(AppError) as exc:
        validate_fields(form, {"files": {"filename": "b.dwg", "size_bytes": 200}})
    assert "mime" in exc.value.details["errors"]["files"]
    assert validate_fields(form, {"files": ""}) == {"files": None}
    assert validate_fields(form, {"files": None}) == {"files": None}

    # default 20MB limit (even without meta)
    plain = {"fields": [{"key": "files", "type": "attachment"}]}
    assert validate_fields(plain, {"files": {"name": "x.bin", "size_bytes": 20 * 1024 * 1024}})
    with pytest.raises(AppError) as exc:
        validate_fields(plain, {"files": {"name": "x.bin", "size_bytes": 20 * 1024 * 1024 + 1}})
    assert "maximum size" in exc.value.details["errors"]["files"]
    assert validate_fields(plain, {"files": {"name": "link.bin"}})  # url link without size ok

    # meta size override
    meta_form = {"fields": [{"key": "files", "type": "attachment", "meta": {"max_size_mb": 1}}]}
    with pytest.raises(AppError) as exc:
        validate_fields(meta_form, {"files": {"name": "big.bin", "size_bytes": 2 * 1024 * 1024}})
    assert "maximum size" in exc.value.details["errors"]["files"]

    # count limit
    three = {"files": [
        {"filename": "a.pdf", "size_bytes": 1, "mime": "application/pdf"},
        {"filename": "b.pdf", "size_bytes": 1, "mime": "application/pdf"},
        {"filename": "c.pdf", "size_bytes": 1, "mime": "application/pdf"},
    ]}
    with pytest.raises(AppError) as exc:
        validate_fields(form, three)
    assert "at most 2" in exc.value.details["errors"]["files"]

    # extension / mime violations
    with pytest.raises(AppError) as exc:
        validate_fields(form, {"files": {"filename": "evil.exe", "size_bytes": 1, "mime": "application/pdf"}})
    assert "not allowed" in exc.value.details["errors"]["files"]
    with pytest.raises(AppError) as exc:
        validate_fields(form, {"files": {"filename": "a.pdf", "size_bytes": 1, "mime": "text/html"}})
    assert "mime" in exc.value.details["errors"]["files"]
    with pytest.raises(AppError) as exc:
        validate_fields(form, {"files": {"filename": "a.pdf", "size_bytes": 1}})
    assert "mime" in exc.value.details["errors"]["files"]

    # URL strings need metadata when mime list configured; extension checked otherwise
    with pytest.raises(AppError) as exc:
        validate_fields(form, {"files": "https://cdn.example/a.pdf"})
    assert "metadata" in exc.value.details["errors"]["files"]
    ext_form = {"fields": [{"key": "files", "type": "attachment", "meta": {"allowed_extensions": ["pdf"]}}]}
    assert validate_fields(ext_form, {"files": ["https://cdn.example/a.pdf?x=1"]})
    with pytest.raises(AppError) as exc:
        validate_fields(ext_form, {"files": ["https://cdn.example/a.exe"]})
    assert "not allowed" in exc.value.details["errors"]["files"]

    # malformed attachments
    for bad in [
        {"size_bytes": 10},
        {"filename": "a.pdf", "size_bytes": -1},
        {"filename": "a.pdf", "size_bytes": True},
        {"filename": "a.pdf", "size_bytes": 1.5},
        123,
        [123],
    ]:
        with pytest.raises(AppError) as exc:
            validate_fields(plain, {"files": bad})
        assert "files" in exc.value.details["errors"]


def test_validate_fields_computed_and_unsupported_type():
    form = {"fields": [
        {"key": "total", "type": "computed"},
        {"key": "weird", "type": "blob"},
    ]}
    with pytest.raises(AppError) as exc:
        validate_fields(form, {"total": 10, "weird": 1})
    errors = exc.value.details["errors"]
    assert "read-only" in errors["total"]
    assert "unsupported field type" in errors["weird"]


def test_validate_fields_date_order_rule():
    form = {
        "fields": [
            {"key": "plan_start", "type": "date"},
            {"key": "plan_finish", "type": "date"},
        ],
        "extra_rules": [("plan_finish", ">=", "plan_start")],
    }
    assert validate_fields(form, {"plan_start": "2026-01-01", "plan_finish": "2026-01-02"}) == {
        "plan_start": "2026-01-01", "plan_finish": "2026-01-02",
    }
    assert validate_fields(form, {"plan_start": "2026-01-01", "plan_finish": "2026-01-01"})
    with pytest.raises(AppError) as exc:
        validate_fields(form, {"plan_start": "2026-01-05", "plan_finish": "2026-01-02"})
    err = _err(exc)
    assert err.code == ErrorCode.VALIDATION_ERROR
    assert err.status_code == 422
    assert "plan_finish" in err.details["errors"]
    assert ">= plan_start" in err.details["errors"]["plan_finish"]

    # rule uses current_record on partial update
    with pytest.raises(AppError) as exc:
        validate_fields(form, {"plan_finish": "2026-01-02"},
                        current_record={"plan_start": "2026-01-05"})
    assert "plan_finish" in exc.value.details["errors"]
    # untouched optional fields skip the rule
    assert validate_fields(form, {"plan_start": "2026-01-02"},
                           current_record={"plan_finish": None}) == {"plan_start": "2026-01-02"}

    # reversed comparison and custom message
    rev = {**form, "extra_rules": [("plan_start", "<=", "plan_finish", "开始日期不能晚于结束日期")]}
    with pytest.raises(AppError) as exc:
        validate_fields(rev, {"plan_start": "2026-02-01", "plan_finish": "2026-01-01"})
    assert exc.value.details["errors"] == {"plan_start": "开始日期不能晚于结束日期"}

    # single tuple (not wrapped in a list) is also accepted
    single = {**form, "extra_rules": ("plan_finish", ">=", "plan_start")}
    with pytest.raises(AppError) as exc:
        validate_fields(single, {"plan_start": "2026-01-05", "plan_finish": "2026-01-02"})
    assert "plan_finish" in exc.value.details["errors"]


def test_validate_fields_numeric_rule_and_bad_operator():
    form = {
        "fields": [{"key": "min_qty", "type": "integer"}, {"key": "max_qty", "type": "integer"}],
        "rules": [("max_qty", ">=", "min_qty")],
    }
    assert validate_fields(form, {"min_qty": 1, "max_qty": 2})
    with pytest.raises(AppError) as exc:
        validate_fields(form, {"min_qty": 5, "max_qty": 2})
    assert "max_qty" in exc.value.details["errors"]

    bad_op = {**form, "rules": [("max_qty", "~=", "min_qty")]}
    with pytest.raises(AppError) as exc:
        validate_fields(bad_op, {"min_qty": 1, "max_qty": 2})
    assert "unknown rule operator" in exc.value.details["errors"]["_rule"]


def test_validate_fields_callable_and_expression_validators():
    base = {"fields": [
        {"key": "qty", "type": "integer"},
        {"key": "plan_start", "type": "date"},
        {"key": "plan_finish", "type": "date"},
    ]}
    # callable returning False / str / dict / raising ValueError
    for validator, field_name in [
        (lambda c: c["qty"] <= 10, "_rule"),
        (lambda c: None if c["qty"] <= 10 else "too many", "_rule"),
        (lambda c: {} if c["qty"] <= 10 else {"qty": "too many"}, "qty"),
    ]:
        form = {**base, "validators": [validator]}
        assert validate_fields(form, {"qty": 5}) == {"qty": 5}
        with pytest.raises(AppError) as exc:
            validate_fields(form, {"qty": 20})
        assert field_name in exc.value.details["errors"]

    def raising(candidate):
        if candidate["qty"] > 10:
            raise ValueError("qty limit exceeded")

    with pytest.raises(AppError) as exc:
        validate_fields({**base, "extra_rules": [raising]}, {"qty": 20})
    assert exc.value.details["errors"]["_rule"] == "qty limit exceeded"

    # string guard expression and named guard
    guard_form = {
        **base,
        "guards": {"dates_ok": "is_before(plan_start, plan_finish) or plan_start == plan_finish"},
        "rules": ["dates_ok"],
    }
    assert validate_fields(guard_form, {"plan_start": "2026-01-01", "plan_finish": "2026-01-02"})
    with pytest.raises(AppError) as exc:
        validate_fields(guard_form, {"plan_start": "2026-01-03", "plan_finish": "2026-01-02"})
    assert "rule failed" in exc.value.details["errors"]["_rule"]

    with pytest.raises(AppError) as exc:
        validate_fields({**base, "rules": ["missing_field > 1"]}, {"qty": 1})
    assert "unknown field" in exc.value.details["errors"]["_rule"]


def test_validate_fields_payload_errors_and_none_form():
    source = {"a": 1}
    result = validate_fields(None, source)
    assert result == source and result is not source
    assert validate_fields(None, None) == {}
    with pytest.raises(AppError) as exc:
        validate_fields({"fields": ["a"]}, ["not", "a", "dict"])
    err = _err(exc)
    assert err.code == ErrorCode.VALIDATION_ERROR
    assert err.status_code == 422
    assert "_payload" in err.details["errors"]
    with pytest.raises(AppError) as exc:
        validate_fields({"fields": 123}, {})
    assert "_form" in exc.value.details["errors"]
    with pytest.raises(AppError) as exc:
        validate_fields({"fields": [{"type": "string"}]}, {})
    assert "_form" in exc.value.details["errors"]
    with pytest.raises(AppError) as exc:
        validate_fields({"fields": ["a"]}, {"a": 1}, current_record="bad")
    assert "_current" in exc.value.details["errors"]


def test_validate_fields_accumulates_multiple_errors():
    form = {"fields": [
        {"key": "qty", "type": "integer", "min": 1},
        {"key": "status", "type": "enum", "options": ["A"]},
        {"key": "name", "type": "string", "required": True},
    ]}
    with pytest.raises(AppError) as exc:
        validate_fields(form, {"qty": "abc", "status": "B", "nope": 1})
    errors = exc.value.details["errors"]
    assert set(errors) >= {"qty", "status", "name", "nope"}


def test_is_logically_deleted():
    assert is_logically_deleted({"record_status": "cancelled"}) is True
    assert is_logically_deleted({"record_status": "voided"}) is True
    assert is_logically_deleted({"record_status": "active"}) is False
    assert is_logically_deleted({}) is False
    assert is_logically_deleted(None) is False
    assert is_logically_deleted(SimpleNamespace(record_status="voided")) is True
    assert is_logically_deleted(SimpleNamespace(record_status="active")) is False


# ---------------------------------------------------------------------------
# Idempotency + WriteGate
# ---------------------------------------------------------------------------

def test_idempotency_guard_lifecycle():
    guard = IdempotencyGuard()
    assert guard.claim(None) is True
    guard.complete(None, {"x": 1})
    guard.release(None)
    assert guard.lookup(None) == (False, None)

    assert guard.claim("k1") is True
    assert guard.in_flight("k1") is True
    assert guard.is_completed("k1") is False
    assert guard.seen("k1") is True
    assert guard.lookup("k1") == (False, None)
    assert guard.claim("k1") is False

    guard.complete("k1", {"ok": True})
    assert guard.in_flight("k1") is False
    assert guard.is_completed("k1") is True
    assert guard.seen("k1") is True
    assert guard.claim("k1") is False
    assert guard.lookup("k1") == (True, {"ok": True})
    assert guard.get("k1") == {"ok": True}
    assert guard.get("missing", "default") == "default"

    assert guard.claim("k2") is True
    guard.release("k2")
    assert guard.seen("k2") is False
    assert guard.claim("k2") is True


def _sm():
    return StateMachine.from_definition({
        "entity": "mold_project",
        "main_object": "mold_no",
        "initial_state": "设计中",
        "states": [
            {"key": "设计中", "label": "设计中"},
            {"key": "采购中", "label": "采购中"},
            {"key": "已完成", "terminal": True},
        ],
        "guards": {"design_ready": "has_attachment('design_file') and design_complete == True"},
        "transitions": [
            {"from": "设计中", "to": "采购中", "action": "submit_design", "roles": ["R3"],
             "guard": "design_ready"},
            {"from": "采购中", "to": "已完成", "action": "finish", "roles": ["R8"]},
        ],
    })


def test_validate_transition_helper():
    sm = _sm()
    ctx = {"design_file": ["a"], "design_complete": True}
    assert validate_transition(sm, "设计中", "submit_design", context=ctx, roles=["R3"]) == "采购中"
    with pytest.raises(AppError) as exc:
        validate_transition(None, "设计中", "submit_design")
    err = _err(exc)
    assert err.code == ErrorCode.INVALID_TRANSITION
    assert err.status_code == 409
    assert err.details["action"] == "submit_design"


def test_write_gate_create_and_transition():
    sm = _sm()
    gate = WriteGate(state_machine=sm)
    tenant = {"id": 1, "status": "active"}
    binding = {"status": "active", "pack_id": "MOLD", "pack_version": "1.0.0"}
    form = {
        "fields": ["design_file"],
        "roles": ["R3"],
    }
    result = gate.check_write(
        tenant=tenant, binding=binding, actor={"id": "u1", "roles": ["R3"]},
        form_spec=form, payload={"design_file": ["a.dwg"]},
    )
    assert isinstance(result, GateResult)
    assert result.fields == {"design_file": ["a.dwg"]}
    assert result.new_state is None
    assert result.action is None

    # transition derives current state from current_record and merges guard context
    result = gate.check_write(
        tenant=tenant, binding=binding, actor={"id": "u1", "roles": ["R3"]},
        form_spec=form, payload={"design_file": ["a.dwg"]},
        current_record={"status": "设计中", "design_complete": True, "mold_no": "M-1"},
        action="submit_design",
    )
    assert result.new_state == "采购中"
    assert result.action == "submit_design"
    assert result.fields == {"design_file": ["a.dwg"]}

    # explicit context overrides current_record / payload fields
    with pytest.raises(AppError) as exc:
        gate.check_write(
            tenant=tenant, binding=binding, actor={"id": "u1", "roles": ["R3"]},
            form_spec=form, payload={"design_file": ["a.dwg"]},
            current_record={"status": "设计中", "design_complete": True},
            action="submit_design", context={"design_complete": False},
        )
    err = _err(exc)
    assert err.code == ErrorCode.INVALID_TRANSITION
    assert err.status_code == 409
    assert err.details["current_state"] == "设计中"
    assert err.details["action"] == "submit_design"
    assert err.details["allowed_actions"] == []

    # explicit current_state wins over current_record
    result = gate.check_write(
        tenant=tenant, binding=binding, actor={"id": "u1", "roles": ["R8"]},
        form_spec=None, payload={}, current_record={"status": "设计中"},
        current_state="采购中", action="finish",
    )
    assert result.new_state == "已完成"


def test_write_gate_binding_actor_and_deleted_checks():
    sm = _sm()
    gate = WriteGate(state_machine=sm)
    tenant = {"status": "active"}
    binding = {"status": "active"}
    actor = {"id": "u1", "roles": ["R3"]}

    with pytest.raises(AppError) as exc:
        gate.check_write(tenant={"status": "frozen"}, binding=binding, actor=actor,
                         form_spec=None, payload={})
    assert exc.value.code == ErrorCode.TENANT_FROZEN
    assert exc.value.status_code == 423

    with pytest.raises(AppError) as exc:
        gate.check_write(tenant=tenant, binding={"status": "frozen"}, actor=actor,
                         form_spec=None, payload={})
    assert exc.value.code == ErrorCode.PACK_SWITCH_FROZEN_VIOLATION
    assert exc.value.status_code == 423

    with pytest.raises(AppError) as exc:
        gate.check_write(tenant=tenant, binding=binding, actor={"roles": ["R1"]},
                         form_spec={"fields": ["a"], "roles": ["R3"]}, payload={"a": 1})
    assert exc.value.code == ErrorCode.WRITE_FORBIDDEN
    assert exc.value.status_code == 403

    with pytest.raises(AppError) as exc:
        gate.check_write(tenant=tenant, binding=binding, actor={"roles": ["R1"]},
                         form_spec={"fields": ["a"]}, payload={"a": 1},
                         current_record={"status": "设计中", "record_status": "active", "design_complete": True},
                         action="submit_design")
    assert exc.value.code == ErrorCode.INVALID_TRANSITION
    assert exc.value.status_code == 409

    with pytest.raises(AppError) as exc:
        gate.check_write(tenant=tenant, binding=binding, actor=actor,
                         form_spec={"fields": ["a"]}, payload={"a": 1},
                         current_record={"record_status": "cancelled"})
    assert exc.value.code == ErrorCode.CONFLICT
    assert exc.value.status_code == 409

    with pytest.raises(AppError) as exc:
        gate.check_write(tenant=tenant, binding=binding, actor=actor,
                         form_spec={"fields": ["a"]}, payload={"a": 1},
                         current_record={"record_status": "voided"})
    assert exc.value.code == ErrorCode.CONFLICT


def test_write_gate_field_errors_idempotency_and_missing_sm():
    sm = _sm()
    guard = IdempotencyGuard()
    gate = WriteGate(state_machine=sm, idempotency=guard)
    tenant = {"status": "active"}
    binding = {"status": "active"}
    actor = {"roles": ["R3"]}

    with pytest.raises(AppError) as exc:
        gate.check_write(tenant=tenant, binding=binding, actor=actor,
                         form_spec={"fields": [{"key": "qty", "type": "integer"}]},
                         payload={"qty": "abc"})
    assert exc.value.code == ErrorCode.VALIDATION_ERROR
    assert exc.value.status_code == 422
    assert "integer" in exc.value.details["errors"]["qty"]

    # fresh idempotency key passes, in-flight or completed key conflicts
    assert gate.check_write(tenant=tenant, binding=binding, actor=actor,
                            form_spec=None, payload={"a": 1}, idempotency_key="k1").fields == {"a": 1}
    assert guard.claim("k2") is True
    with pytest.raises(AppError) as exc:
        gate.check_write(tenant=tenant, binding=binding, actor=actor,
                         form_spec=None, payload={"a": 1}, idempotency_key="k2")
    assert exc.value.code == ErrorCode.IDEMPOTENCY_CONFLICT
    assert exc.value.status_code == 409
    guard.complete("k2", {"done": True})
    with pytest.raises(AppError) as exc:
        gate.check_write(tenant=tenant, binding=binding, actor=actor,
                         form_spec=None, payload={"a": 1}, idempotency_key="k2")
    assert exc.value.code == ErrorCode.IDEMPOTENCY_CONFLICT

    # action requires a state machine
    with pytest.raises(AppError) as exc:
        WriteGate().check_write(tenant=tenant, binding=binding, actor=actor,
                                form_spec=None, payload={}, current_state="设计中",
                                action="submit_design")
    err = _err(exc)
    assert err.code == ErrorCode.INVALID_TRANSITION
    assert err.status_code == 409
    assert err.details["current_state"] == "设计中"
    assert err.details["action"] == "submit_design"

    # non-object payload without a form spec
    with pytest.raises(AppError) as exc:
        gate.check_write(tenant=tenant, binding=binding, actor=actor,
                         form_spec=None, payload=["bad"])
    assert exc.value.code == ErrorCode.VALIDATION_ERROR
    assert "_payload" in exc.value.details["errors"]


def test_write_gate_accepts_simple_namespace_tenant_binding():
    gate = WriteGate()
    tenant = SimpleNamespace(status="active")
    binding = SimpleNamespace(status="active")
    result = gate.check_write(tenant=tenant, binding=binding, actor=["R1"],
                              form_spec=None, payload={"a": 1})
    assert result.fields == {"a": 1}
