from __future__ import annotations

from datetime import date

import pytest
import yaml

from app.errors import AppError, ErrorCode
from app.v1.flow.state_machine import (
    GuardError,
    GuardEvaluator,
    StateMachine,
    evaluate_guard,
    validate_expression,
)


# ---------------------------------------------------------------------------
# Guard DSL
# ---------------------------------------------------------------------------

def test_guard_arithmetic_and_booleans():
    assert evaluate_guard("1 + 2 * 3 == 7") is True
    assert evaluate_guard("(1 + 2) * 3 == 9") is True
    assert evaluate_guard("(10 - 4) / 2 == 3") is True
    assert evaluate_guard("'a' + 'b' == 'ab'") is True
    assert evaluate_guard("-3 < 0") is True
    assert evaluate_guard("+4 == 4") is True
    assert evaluate_guard("1 + 2 * 3") is True  # truthiness of result


def test_guard_comparisons_membership_and_logic():
    ctx = {"amount": 100, "status": "待审", "tags": ["a", "b"]}
    assert evaluate_guard("amount > 50 and amount <= 100", ctx) is True
    assert evaluate_guard("amount >= 100 and amount < 200", ctx) is True
    assert evaluate_guard("amount != 99", ctx) is True
    assert evaluate_guard("status in ['待审', '草稿']", ctx) is True
    assert evaluate_guard("status not in ['已通过']", ctx) is True
    assert evaluate_guard("'x' not in tags", ctx) is True
    assert evaluate_guard("not (amount < 10)", ctx) is True
    assert evaluate_guard("1 < amount < 200", ctx) is True
    assert evaluate_guard("True and not False") is True
    assert evaluate_guard("False or True") is True
    assert evaluate_guard("None == None") is True
    assert evaluate_guard("1.5 + 0.5 == 2") is True


def test_guard_dotted_fields_and_subscripts():
    ctx = {
        "record": {"amount": 5, "meta": {"owner": "R2"}},
        "items": [1, 2, 3],
        "labels": "abc",
    }
    assert evaluate_guard("record.amount == 5", ctx) is True
    assert evaluate_guard("record.meta.owner == 'R2'", ctx) is True
    assert evaluate_guard("record['amount'] == 5", ctx) is True
    assert evaluate_guard("items[0] == 1 and items[-1] == 3", ctx) is True
    assert evaluate_guard("items[1:3] == [2, 3]", ctx) is True
    assert evaluate_guard("labels[1] == 'b'", ctx) is True
    assert evaluate_guard("{'a': 1}['a'] == 1") is True
    assert evaluate_guard("(1, 2) == (1, 2)") is True
    assert evaluate_guard("len([1, 2, 3]) == 3") is True


def test_guard_builtin_functions():
    assert evaluate_guard("has_attachment('design_file')", {"design_file": [{"name": "a.dwg"}]}) is True
    assert evaluate_guard("has_attachment('design_file')", {"design_file": []}) is False
    assert evaluate_guard("has_attachment('design_file')", {"attachments": [{"field_code": "design_file"}]}) is True
    assert evaluate_guard("has_attachment('design_file')", {"attachments": {"design_file": ["x"]}}) is True
    assert evaluate_guard("has_attachment('design_file')", {}) is False

    assert evaluate_guard("len(items) == 2", {"items": ["a", "b"]}) is True
    assert evaluate_guard("contains(tags, 'urgent')", {"tags": ["urgent", "x"]}) is True
    assert evaluate_guard("contains('hello', 'ell')") is True
    assert evaluate_guard("contains({'a': 1}, 'a')") is True

    assert evaluate_guard("is_before('2026-01-01', '2026-01-02')") is True
    assert evaluate_guard("is_after('2026-01-02', '2026-01-01')") is True
    assert evaluate_guard("is_before('2026-01-02', '2026-01-01')") is False
    assert evaluate_guard("is_before(plan_start, plan_finish)",
                          {"plan_start": date(2026, 1, 1), "plan_finish": "2026-01-02T00:00:00Z"}) is True
    # 2026-01-02T10:00+08:00 == 02:00Z, later than 01:00Z
    assert evaluate_guard("is_after('2026-01-02T10:00:00+08:00', '2026-01-02T01:00:00Z')") is True
    assert evaluate_guard("is_after(now(), '2000-01-01')") is True
    assert evaluate_guard("is_before(today(), '2999-01-01')") is True

    assert evaluate_guard("min(3, 1, 2) == 1") is True
    assert evaluate_guard("min([4, 2, 9]) == 2") is True
    assert evaluate_guard("max(3, 1, 2) == 3") is True
    assert evaluate_guard("max([4, 9, 2]) == 9") is True
    assert evaluate_guard("abs(-5) == 5") is True


def test_guard_named_guards_and_recursion():
    guards = {
        "high_value": "amount >= 100",
        "needs_approval": "high_value and not has_attachment('approval_file')",
    }
    assert evaluate_guard("needs_approval", {"amount": 150}, guards) is True
    assert evaluate_guard("needs_approval", {"amount": 50}, guards) is False
    assert evaluate_guard("needs_approval", {"amount": 150, "approval_file": ["ok"]}, guards) is False
    assert evaluate_guard("needs_approval()", {"amount": 150}, guards) is True
    # context field shadows a guard name
    assert evaluate_guard("high_value", {"high_value": False, "amount": 150}, guards) is False


def test_guard_named_guard_cycle_detection():
    with pytest.raises(GuardError, match="cyclic"):
        GuardEvaluator({"a": "b", "b": "a"})
    with pytest.raises(GuardError, match="cyclic"):
        GuardEvaluator({"a": "a"})
    with pytest.raises(GuardError):
        evaluate_guard("a", {}, {"a": "b", "b": "c", "c": "a"})


def test_guard_named_guard_with_args_rejected():
    with pytest.raises(GuardError, match="takes no arguments"):
        evaluate_guard("flag(1)", {"x": 1}, {"flag": "x > 0"})


def test_guard_unknown_field_raises():
    with pytest.raises(GuardError, match="unknown field: missing") as exc:
        evaluate_guard("missing > 1", {})
    assert exc.value.code == ErrorCode.VALIDATION_ERROR
    with pytest.raises(GuardError, match="unknown field: record.nope"):
        evaluate_guard("record.nope == 1", {"record": {"amount": 1}})
    with pytest.raises(GuardError, match="unknown field: record"):
        evaluate_guard("record.amount == 1", {})


@pytest.mark.parametrize("expr", [
    "__import__('os').system('echo hi')",
    "open('/etc/passwd')",
    "eval('1+1')",
    "exec('x=1')",
    "x.__class__",
    "x.__dict__",
    "(1).__class__",
    "().__class__.__bases__",
    "record.__class__.__mro__",
    "[i for i in items]",
    "{i for i in items}",
    "{i: i for i in items}",
    "(i for i in items)",
    "(lambda: 1)()",
    "f\"{x}\"",
    "'abc'.upper()",
    "len(x, y=1)",
    "x if y else z",
    "{**x}",
    "x is None",
    "x := 1",
    "x ** 2",
    "x // 2",
    "x % 2",
    "x[1.5]",
])
def test_guard_rejects_unsafe_or_unsupported_syntax(expr):
    with pytest.raises(GuardError):
        evaluate_guard(expr, {"x": 1, "y": 2, "z": 3, "items": [1, 2]})


def test_guard_runtime_errors_become_guard_errors():
    with pytest.raises(GuardError, match="division by zero"):
        evaluate_guard("1 / 0")
    with pytest.raises(GuardError, match="unsupported operand"):
        evaluate_guard("x + 1", {"x": "a"})
    with pytest.raises(GuardError, match="cannot compare"):
        evaluate_guard("x > 1", {"x": "a"})
    with pytest.raises(GuardError, match="subscript"):
        evaluate_guard("x[0]", {"x": 5})
    with pytest.raises(GuardError, match="subscript index"):
        evaluate_guard("x[1.5]", {"x": [1, 2]})
    with pytest.raises(GuardError, match="missing key"):
        evaluate_guard("x['nope']", {"x": {"a": 1}})
    with pytest.raises(GuardError, match="invalid date"):
        evaluate_guard("is_before('nope', '2026-01-01')")
    with pytest.raises(GuardError, match="min"):
        evaluate_guard("min()")
    with pytest.raises(GuardError, match="abs"):
        evaluate_guard("abs('x')")
    with pytest.raises(GuardError, match="len"):
        evaluate_guard("len(1)")
    with pytest.raises(GuardError, match="contains"):
        evaluate_guard("contains(1, 1)")
    with pytest.raises(GuardError, match="has_attachment"):
        evaluate_guard("has_attachment(1)")
    with pytest.raises(GuardError, match="mapping"):
        evaluate_guard("x == 1", ["not", "a", "mapping"])
    with pytest.raises(GuardError, match="non-empty"):
        evaluate_guard("   ")
    with pytest.raises(GuardError, match="invalid guard expression"):
        evaluate_guard("1 +")


def test_validate_expression_manifest_checks():
    validate_expression("amount >= min_amount and has_attachment('file')",
                        known_fields={"amount", "min_amount"})
    validate_expression("high_value", known_fields={"amount"},
                        guards={"high_value": "amount > 10"})
    with pytest.raises(GuardError, match="unknown field: foo"):
        validate_expression("foo > 1", known_fields={"bar"})
    with pytest.raises(GuardError, match="unknown field: rec"):
        validate_expression("rec.amount > 1", known_fields={"record"})
    with pytest.raises(GuardError, match="unknown function: do_evil"):
        validate_expression("do_evil(1)")
    with pytest.raises(GuardError, match="invalid guard expression"):
        validate_expression("amount >")


# ---------------------------------------------------------------------------
# StateMachine
# ---------------------------------------------------------------------------

def _definition():
    return {
        "entity": "mold_project",
        "main_object": "mold_no",
        "initial_state": "设计中",
        "states": [
            {"key": "设计中", "label": "设计中"},
            {"key": "采购中", "label": "采购中"},
            {"key": "生产中", "label": "生产中"},
            {"key": "已完成", "label": "已完成", "terminal": True},
            {"key": "已终止", "label": "已终止", "terminal": True},
        ],
        "guards": {
            "design_ready": "has_attachment('design_file') and design_complete == True",
        },
        "transitions": [
            {"from": "设计中", "to": "采购中", "action": "submit_design", "label": "提交设计",
             "roles": ["R3"], "guard": "design_ready"},
            {"from": "设计中", "to": "已终止", "action": "cancel", "label": "终止", "roles": ["R2"]},
            {"from": "采购中", "to": "生产中", "action": "start_production", "roles": ["R8"],
             "guard": "material_ready"},
            {"from": "采购中", "to": "已终止", "action": "cancel", "roles": ["R2"]},
            {"from": "生产中", "to": "已完成", "action": "finish", "roles": ["R8"]},
        ],
    }


@pytest.fixture
def sm():
    return StateMachine.from_definition(_definition())


def test_state_machine_metadata(sm):
    assert sm.entity == "mold_project"
    assert sm.main_object == "mold_no"
    assert sm.initial_state == "设计中"
    assert list(sm.states) == ["设计中", "采购中", "生产中", "已完成", "已终止"]
    assert sm.terminal_states == {"已完成", "已终止"}
    assert sm.is_terminal("已完成") is True
    assert sm.is_terminal("已终止") is True
    assert sm.is_terminal("设计中") is False
    assert sm.is_terminal("不存在") is False
    assert sm.get_state_label("采购中") == "采购中"
    assert sm.get_state_label("不存在") == "不存在"
    assert len(sm.transitions) == 5


def test_state_machine_states_as_mapping_and_initial_default():
    sm = StateMachine.from_definition({
        "states": {
            "draft": {"label": "草稿"},
            "done": "完成",
            "void": {"label": "作废", "terminal": True},
        },
    })
    assert sm.initial_state == "draft"
    assert sm.get_state_label("done") == "完成"
    assert sm.is_terminal("void") is True
    assert sm.terminal_states == {"void"}


def test_allowed_actions_and_roles(sm):
    actions = sm.allowed_actions("设计中")
    assert [a["action"] for a in actions] == ["submit_design", "cancel"]
    assert actions[0]["to"] == "采购中"
    assert actions[0]["label"] == "提交设计"
    assert actions[0]["roles"] == ["R3"]

    assert [a["action"] for a in sm.allowed_actions("设计中", roles=["R3"])] == ["submit_design"]
    assert [a["action"] for a in sm.allowed_actions("设计中", roles=["R2"])] == ["cancel"]
    assert sm.allowed_actions("设计中", roles=["R9"]) == []
    assert sm.allowed_actions("设计中", roles="R3")[0]["action"] == "submit_design"
    # mutating returned data must not affect the machine
    actions[0]["roles"].append("HACK")
    assert sm.transitions[0]["roles"] == ["R3"]


def test_allowed_actions_guard_filtering(sm):
    ready = {"design_file": [{"name": "a.dwg"}], "design_complete": True}
    assert [a["action"] for a in sm.allowed_actions("设计中", context=ready, roles=["R3"])] == ["submit_design"]
    not_ready = {"design_file": [{"name": "a.dwg"}], "design_complete": False}
    assert sm.allowed_actions("设计中", context=not_ready, roles=["R3"]) == []
    # missing guard field is treated as not allowed rather than crashing the listing
    assert sm.allowed_actions("设计中", context={}, roles=["R3"]) == []
    # unguarded action still listed with context
    assert [a["action"] for a in sm.allowed_actions("设计中", context={}, roles=["R2"])] == ["cancel"]


def test_allowed_actions_terminal_and_unknown_state(sm):
    assert sm.allowed_actions("已完成") == []
    with pytest.raises(AppError) as exc:
        sm.allowed_actions("不存在")
    assert exc.value.code == ErrorCode.INVALID_TRANSITION
    assert exc.value.status_code == 409
    assert exc.value.details["current_state"] == "不存在"
    assert exc.value.details["allowed_actions"] == []


def test_validate_transition_success_and_alias(sm):
    ctx = {"design_file": [{"name": "a.dwg"}], "design_complete": True}
    assert sm.validate_transition("设计中", "submit_design", context=ctx, roles=["R3"]) == "采购中"
    assert sm.transition("设计中", "submit_design", context=ctx, roles="R3") == "采购中"
    assert sm.validate_transition("采购中", "cancel", roles=["R2"]) == "已终止"
    assert sm.validate_transition("生产中", "finish") == "已完成"


def test_validate_transition_role_denied_details(sm):
    ctx = {"design_file": ["a"], "design_complete": True}
    with pytest.raises(AppError) as exc:
        sm.validate_transition("设计中", "submit_design", context=ctx, roles=["R2"])
    err = exc.value
    assert err.code == ErrorCode.INVALID_TRANSITION
    assert err.status_code == 409
    assert err.details["current_state"] == "设计中"
    assert err.details["action"] == "submit_design"
    assert [a["action"] for a in err.details["allowed_actions"]] == ["cancel"]
    assert err.details["reason"] == "role_denied"


def test_validate_transition_guard_false_and_guard_error(sm):
    with pytest.raises(AppError) as exc:
        sm.validate_transition("设计中", "submit_design",
                               context={"design_file": [], "design_complete": True}, roles=["R3"])
    err = exc.value
    assert err.code == ErrorCode.INVALID_TRANSITION
    assert err.status_code == 409
    assert err.details["current_state"] == "设计中"
    assert err.details["action"] == "submit_design"
    assert err.details["allowed_actions"] == []

    # missing guard field -> GuardError mapped to INVALID_TRANSITION with reason
    with pytest.raises(AppError) as exc:
        sm.validate_transition("设计中", "submit_design",
                               context={"design_file": ["a"]}, roles=["R3"])
    err = exc.value
    assert err.code == ErrorCode.INVALID_TRANSITION
    assert err.status_code == 409
    assert err.details["reason"].startswith("guard_error:")
    assert "unknown field" in err.details["reason"]


def test_validate_transition_unknown_action_and_state(sm):
    with pytest.raises(AppError) as exc:
        sm.validate_transition("设计中", "nope", roles=["R3"])
    err = exc.value
    assert err.code == ErrorCode.INVALID_TRANSITION
    assert err.status_code == 409
    assert err.details["current_state"] == "设计中"
    assert err.details["action"] == "nope"
    assert [a["action"] for a in err.details["allowed_actions"]] == ["submit_design"]

    with pytest.raises(AppError) as exc:
        sm.validate_transition("不存在", "nope")
    err = exc.value
    assert err.code == ErrorCode.INVALID_TRANSITION
    assert err.status_code == 409
    assert err.details["allowed_actions"] == []


def test_validate_transition_terminal_state(sm):
    with pytest.raises(AppError) as exc:
        sm.validate_transition("已完成", "finish")
    err = exc.value
    assert err.code == ErrorCode.INVALID_TRANSITION
    assert err.status_code == 409
    assert err.details["reason"] == "terminal_state"
    assert err.details["allowed_actions"] == []


def test_validate_transition_branching_guards():
    sm = StateMachine.from_definition({
        "initial_state": "待审",
        "states": ["待审", "已通过", "需复核"],
        "transitions": [
            {"from": "待审", "to": "已通过", "action": "approve", "guard": "amount <= 100"},
            {"from": "待审", "to": "需复核", "action": "approve", "guard": "amount > 100"},
        ],
    })
    assert sm.validate_transition("待审", "approve", context={"amount": 100}) == "已通过"
    assert sm.validate_transition("待审", "approve", context={"amount": 101}) == "需复核"
    assert [a["to"] for a in sm.allowed_actions("待审", context={"amount": 101})] == ["需复核"]
    with pytest.raises(AppError) as exc:
        sm.validate_transition("待审", "approve", context={"other": 1})
    assert exc.value.code == ErrorCode.INVALID_TRANSITION
    assert exc.value.details["reason"].startswith("guard_error:")


def test_state_machine_definition_validation_errors():
    with pytest.raises(GuardError, match="requires 'states'"):
        StateMachine.from_definition({"initial_state": "a"})
    with pytest.raises(GuardError, match="not a declared state"):
        StateMachine.from_definition({"initial_state": "x", "states": ["a"]})
    with pytest.raises(GuardError, match="duplicate state"):
        StateMachine.from_definition({"states": ["a", "a"]})
    with pytest.raises(GuardError, match="must be a list or mapping"):
        StateMachine.from_definition({"states": 123})
    with pytest.raises(GuardError, match="unknown 'from' state"):
        StateMachine.from_definition({"states": ["a"], "transitions": [
            {"from": "x", "to": "a", "action": "go"}]})
    with pytest.raises(GuardError, match="unknown 'to' state"):
        StateMachine.from_definition({"states": ["a"], "transitions": [
            {"from": "a", "to": "x", "action": "go"}]})
    with pytest.raises(GuardError, match="'action'"):
        StateMachine.from_definition({"states": ["a"], "transitions": [
            {"from": "a", "to": "a"}]})
    with pytest.raises(GuardError, match="invalid guard expression"):
        StateMachine.from_definition({"states": ["a"], "transitions": [
            {"from": "a", "to": "a", "action": "go", "guard": "1 +"}]})
    with pytest.raises(GuardError, match="unknown function"):
        StateMachine.from_definition({"states": ["a"], "transitions": [
            {"from": "a", "to": "a", "action": "go", "guard": "evil(1)"}]})
    with pytest.raises(GuardError, match="must be an expression string"):
        StateMachine.from_definition({"states": ["a"], "transitions": [
            {"from": "a", "to": "a", "action": "go", "guard": 123}]})
    with pytest.raises(GuardError, match="'roles'"):
        StateMachine.from_definition({"states": ["a"], "transitions": [
            {"from": "a", "to": "a", "action": "go", "roles": [1]}]})
    with pytest.raises(GuardError, match="'transitions' must be a list"):
        StateMachine.from_definition({"states": ["a"], "transitions": "nope"})
    with pytest.raises(GuardError, match="'guards' must be a mapping"):
        StateMachine.from_definition({"states": ["a"], "guards": ["bad"]})
    with pytest.raises(GuardError, match="mapping"):
        StateMachine.from_definition(["not", "a", "mapping"])


def test_state_machine_load_yaml(tmp_path, sm):
    path = tmp_path / "states.yaml"
    path.write_text(yaml.safe_dump(_definition(), allow_unicode=True), encoding="utf-8")
    loaded = StateMachine.load_yaml(path)
    assert loaded.initial_state == "设计中"
    assert loaded.terminal_states == sm.terminal_states
    assert len(loaded.transitions) == len(sm.transitions)
    assert loaded.validate_transition("生产中", "finish") == "已完成"

    nested = tmp_path / "nested.yaml"
    nested.write_text(yaml.safe_dump({"state_machine": _definition()}, allow_unicode=True), encoding="utf-8")
    assert StateMachine.load_yaml(nested).initial_state == "设计中"

    bad = tmp_path / "bad.yaml"
    bad.write_text("- not\n- a\n- mapping\n", encoding="utf-8")
    with pytest.raises(GuardError, match="mapping"):
        StateMachine.load_yaml(bad)
