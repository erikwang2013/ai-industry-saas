# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Safe Guard DSL and StateMachine (detailed design 03 §1.2, P2-BE-11).

Guard expressions are parsed with ``ast.parse(..., mode="eval")`` and evaluated
by walking a strict node allowlist. ``eval`` / ``exec`` are never used.
"""
from __future__ import annotations

import ast
import operator
from collections.abc import Mapping
from datetime import date, datetime, time, timezone
from pathlib import Path
from typing import Any

import yaml

from app.errors import AppError, ErrorCode


class GuardError(AppError):
    """Invalid guard expression or a runtime evaluation failure."""

    def __init__(self, message: str, details: dict | None = None):
        super().__init__(ErrorCode.VALIDATION_ERROR, message, 422, details)


_ALLOWED_FUNCTIONS = frozenset({
    "has_attachment", "len", "is_before", "is_after", "now", "today",
    "min", "max", "abs", "contains",
})
_CONSTANT_TYPES = (str, int, float, bool, type(None))
_BIN_OPS = {
    ast.Add: ("+", operator.add),
    ast.Sub: ("-", operator.sub),
    ast.Mult: ("*", operator.mul),
    ast.Div: ("/", operator.truediv),
}
_CMP_OPS = (ast.Eq, ast.NotEq, ast.Gt, ast.GtE, ast.Lt, ast.LtE, ast.In, ast.NotIn)
_MISSING = object()


def _to_datetime(value: Any) -> datetime:
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, date):
        dt = datetime.combine(value, time.min)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise GuardError("invalid date value: empty string")
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00").replace("z", "+00:00"))
        except ValueError as exc:
            raise GuardError(f"invalid date value: {value!r}") from exc
    else:
        raise GuardError(f"invalid date value: {value!r}")
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _has_attachment(context: Mapping[str, Any], name: str) -> bool:
    if name in context:
        return bool(context[name])
    attachments = context.get("attachments")
    if attachments is None:
        return False
    if isinstance(attachments, Mapping):
        return bool(attachments.get(name))
    if isinstance(attachments, (list, tuple, set, frozenset)):
        for item in attachments:
            if isinstance(item, str):
                if item == name:
                    return True
            elif isinstance(item, Mapping):
                for key in ("field", "field_code", "field_name", "name", "key", "code"):
                    if item.get(key) == name:
                        return True
    return False


def _contains(container: Any, item: Any) -> bool:
    if not isinstance(container, (str, list, tuple, Mapping, set, frozenset)):
        raise GuardError("contains() first argument must be a string, list, tuple, dict or set")
    try:
        return item in container
    except TypeError as exc:
        raise GuardError(f"contains(): {exc}") from exc


def _attr_path(node: ast.Attribute) -> str:
    parts = [node.attr]
    cur: ast.AST = node.value
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
    return ".".join(reversed(parts))


class GuardEvaluator:
    """Compiles and evaluates Guard DSL expressions against a context mapping."""

    def __init__(self, guards: Mapping[str, str] | None = None, *, known_fields: set[str] | None = None):
        if guards is not None and not isinstance(guards, Mapping):
            raise GuardError("guards must be a mapping of name -> expression")
        self.guards: dict[str, str] = {}
        for name, expr in (guards or {}).items():
            if not isinstance(name, str) or not name:
                raise GuardError("guard names must be non-empty strings")
            if not isinstance(expr, str) or not expr.strip():
                raise GuardError(f"guard {name!r} must be a non-empty expression string")
            self.guards[name] = expr
        self.known_fields = set(known_fields) if known_fields is not None else None
        self._parsed: dict[str, ast.Expression] = {}
        for name in self.guards:
            self._parse(self.guards[name])
        self._check_cycles()

    # -- compilation / validation --------------------------------------
    def _parse(self, expr: str) -> ast.Expression:
        if not isinstance(expr, str) or not expr.strip():
            raise GuardError("guard expression must be a non-empty string")
        cached = self._parsed.get(expr)
        if cached is not None:
            return cached
        try:
            tree = ast.parse(expr.strip(), mode="eval")
        except SyntaxError as exc:
            raise GuardError(f"invalid guard expression: {exc.msg}") from exc
        self._validate_node(tree, expr)
        self._parsed[expr] = tree
        return tree

    def _validate_node(self, node: ast.AST, expr: str) -> None:
        if isinstance(node, ast.Expression):
            self._validate_node(node.body, expr)
        elif isinstance(node, ast.Constant):
            if type(node.value) not in _CONSTANT_TYPES:
                raise GuardError(f"unsupported constant in guard: {node.value!r}")
        elif isinstance(node, ast.Name):
            if not isinstance(node.ctx, ast.Load):
                raise GuardError("assignment is not allowed in guards")
            self._validate_field_name(node.id)
            if self.known_fields is not None and node.id not in self.known_fields and node.id not in self.guards:
                raise GuardError(f"unknown field: {node.id}")
        elif isinstance(node, ast.Attribute):
            root, chain = self._validate_attribute_chain(node)
            if self.known_fields is not None and root not in self.known_fields and root not in self.guards:
                raise GuardError(f"unknown field: {root}")
        elif isinstance(node, ast.BoolOp):
            if not isinstance(node.op, (ast.And, ast.Or)):
                raise GuardError("unsupported boolean operator in guard")
            for value in node.values:
                self._validate_node(value, expr)
        elif isinstance(node, ast.UnaryOp):
            if not isinstance(node.op, (ast.Not, ast.USub, ast.UAdd)):
                raise GuardError("unsupported unary operator in guard")
            self._validate_node(node.operand, expr)
        elif isinstance(node, ast.BinOp):
            if type(node.op) not in _BIN_OPS:
                raise GuardError("unsupported arithmetic operator in guard")
            self._validate_node(node.left, expr)
            self._validate_node(node.right, expr)
        elif isinstance(node, ast.Compare):
            if not all(isinstance(op, _CMP_OPS) for op in node.ops):
                raise GuardError("unsupported comparison operator in guard")
            self._validate_node(node.left, expr)
            for comparator in node.comparators:
                self._validate_node(comparator, expr)
        elif isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name):
                raise GuardError("only direct calls to allowed functions are allowed")
            if node.keywords:
                raise GuardError("keyword arguments are not allowed in guards")
            fname = node.func.id
            if fname.startswith("_"):
                raise GuardError(f"unknown function: {fname}")
            if fname not in _ALLOWED_FUNCTIONS and fname not in self.guards:
                raise GuardError(f"unknown function: {fname}")
            if fname in self.guards and fname not in _ALLOWED_FUNCTIONS and node.args:
                raise GuardError(f"named guard {fname!r} takes no arguments")
            for arg in node.args:
                if isinstance(arg, ast.Starred):
                    raise GuardError("starred arguments are not allowed in guards")
                self._validate_node(arg, expr)
        elif isinstance(node, ast.Subscript):
            self._validate_node(node.value, expr)
            self._validate_slice(node.slice, expr)
        elif isinstance(node, ast.Slice):
            self._validate_slice(node, expr)
        elif isinstance(node, ast.List):
            for elt in node.elts:
                self._validate_node(elt, expr)
        elif isinstance(node, ast.Tuple):
            for elt in node.elts:
                self._validate_node(elt, expr)
        elif isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values):
                if key is None:
                    raise GuardError("dict unpacking is not allowed in guards")
                self._validate_node(key, expr)
                self._validate_node(value, expr)
        else:
            raise GuardError(f"unsupported guard syntax: {type(node).__name__}")

    def _validate_slice(self, node: ast.AST, expr: str) -> None:
        if isinstance(node, ast.Slice):
            for part in (node.lower, node.upper, node.step):
                if part is None:
                    continue
                if isinstance(part, ast.UnaryOp) and isinstance(part.op, ast.USub):
                    if isinstance(part.operand, ast.Constant) and type(part.operand.value) is int:
                        continue
                    raise GuardError("slice bounds must be integer constants")
                if not (isinstance(part, ast.Constant) and (part.value is None or type(part.value) is int)):
                    raise GuardError("slice bounds must be integer constants")
            return
        self._validate_node(node, expr)

    @staticmethod
    def _validate_field_name(name: str) -> None:
        if name.startswith("_"):
            raise GuardError(f"names starting with '_' are not allowed: {name}")

    def _validate_attribute_chain(self, node: ast.Attribute) -> tuple[str, list[str]]:
        chain: list[str] = []
        cur: ast.AST = node
        while isinstance(cur, ast.Attribute):
            if cur.attr.startswith("_"):
                raise GuardError(f"attribute access with '_' is not allowed: {cur.attr}")
            chain.append(cur.attr)
            cur = cur.value
        if not isinstance(cur, ast.Name):
            raise GuardError("attribute access is only allowed on context fields")
        self._validate_field_name(cur.id)
        chain.reverse()
        return cur.id, chain

    def _guard_references(self, tree: ast.Expression) -> set[str]:
        refs: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and node.id in self.guards:
                refs.add(node.id)
        return refs

    def _check_cycles(self) -> None:
        refs = {name: self._guard_references(self._parse(expr)) for name, expr in self.guards.items()}
        visiting: list[str] = []
        done: set[str] = set()

        def dfs(name: str) -> None:
            if name in done:
                return
            if name in visiting:
                cycle = " -> ".join(visiting[visiting.index(name):] + [name])
                raise GuardError(f"cyclic guard reference: {cycle}")
            visiting.append(name)
            for ref in refs.get(name, ()):
                dfs(ref)
            visiting.pop()
            done.add(name)

        for name in self.guards:
            dfs(name)

    # -- evaluation -----------------------------------------------------
    def evaluate(self, expr: str, context: Mapping[str, Any] | None = None) -> bool:
        if context is not None and not isinstance(context, Mapping):
            raise GuardError("guard context must be a mapping")
        ctx: Mapping[str, Any] = context or {}
        tree = self._parse(expr)
        try:
            return bool(self._eval(tree.body, ctx, frozenset()))
        except GuardError:
            raise
        except (TypeError, ValueError, ZeroDivisionError, KeyError, IndexError, AttributeError) as exc:
            raise GuardError(f"guard evaluation failed: {exc}") from exc

    def _resolve_name(self, name: str, ctx: Mapping[str, Any], active: frozenset[str]) -> Any:
        if name in ctx:
            return ctx[name]
        if name in self.guards:
            if name in active:
                cycle = " -> ".join([*active, name])
                raise GuardError(f"cyclic guard reference: {cycle}")
            tree = self._parse(self.guards[name])
            return self._eval(tree.body, ctx, active | {name})
        raise GuardError(f"unknown field: {name}")

    def _eval(self, node: ast.AST, ctx: Mapping[str, Any], active: frozenset[str]) -> Any:
        if isinstance(node, ast.Constant):
            return node.value
        if isinstance(node, ast.Name):
            return self._resolve_name(node.id, ctx, active)
        if isinstance(node, ast.Attribute):
            path = _attr_path(node)
            base = self._eval(node.value, ctx, active)
            if not isinstance(base, Mapping):
                raise GuardError(f"cannot read attribute '{node.attr}' of non-mapping value")
            if node.attr not in base:
                raise GuardError(f"unknown field: {path}")
            return base[node.attr]
        if isinstance(node, ast.Subscript):
            container = self._eval(node.value, ctx, active)
            if isinstance(node.slice, ast.Slice):
                sl = self._eval_slice(node.slice, ctx, active)
                if not isinstance(container, (str, list, tuple)):
                    raise GuardError("slice subscript requires a string, list or tuple")
                try:
                    return container[sl]
                except (TypeError, IndexError) as exc:
                    raise GuardError(f"invalid slice: {exc}") from exc
            key = self._eval(node.slice, ctx, active)
            if not isinstance(key, (str, int)) or isinstance(key, bool):
                raise GuardError("subscript index must be a string or integer")
            if isinstance(container, Mapping):
                if key not in container:
                    raise GuardError(f"missing key in subscript: {key!r}")
                return container[key]
            if isinstance(container, (list, tuple, str)):
                try:
                    return container[key]
                except (TypeError, IndexError) as exc:
                    raise GuardError(f"invalid subscript: {exc}") from exc
            raise GuardError("subscript is only allowed on mappings, lists, tuples and strings")
        if isinstance(node, ast.Slice):
            return self._eval_slice(node, ctx, active)
        if isinstance(node, ast.List):
            return [self._eval(elt, ctx, active) for elt in node.elts]
        if isinstance(node, ast.Tuple):
            return tuple(self._eval(elt, ctx, active) for elt in node.elts)
        if isinstance(node, ast.Dict):
            out: dict[Any, Any] = {}
            for key_node, value_node in zip(node.keys, node.values):
                key = self._eval(key_node, ctx, active)
                try:
                    hash(key)
                except TypeError as exc:
                    raise GuardError("unhashable dict key in guard") from exc
                out[key] = self._eval(value_node, ctx, active)
            return out
        if isinstance(node, ast.BoolOp):
            if isinstance(node.op, ast.And):
                result: Any = True
                for value in node.values:
                    result = self._eval(value, ctx, active)
                    if not result:
                        return result
                return result
            result = False
            for value in node.values:
                result = self._eval(value, ctx, active)
                if result:
                    return result
            return result
        if isinstance(node, ast.UnaryOp):
            operand = self._eval(node.operand, ctx, active)
            if isinstance(node.op, ast.Not):
                return not operand
            if isinstance(node.op, ast.USub):
                if isinstance(operand, bool) or not isinstance(operand, (int, float)):
                    raise GuardError("unary minus requires a number")
                return -operand
            if isinstance(node.op, ast.UAdd):
                if isinstance(operand, bool) or not isinstance(operand, (int, float)):
                    raise GuardError("unary plus requires a number")
                return +operand
            raise GuardError("unsupported unary operator in guard")
        if isinstance(node, ast.BinOp):
            left = self._eval(node.left, ctx, active)
            right = self._eval(node.right, ctx, active)
            symbol, fn = _BIN_OPS[type(node.op)]
            if isinstance(left, bool) or isinstance(right, bool):
                raise GuardError(f"boolean is not a number for '{symbol}'")
            try:
                return fn(left, right)
            except ZeroDivisionError as exc:
                raise GuardError("division by zero in guard") from exc
            except TypeError as exc:
                raise GuardError(f"unsupported operand types for '{symbol}'") from exc
        if isinstance(node, ast.Compare):
            left = self._eval(node.left, ctx, active)
            for op, comparator in zip(node.ops, node.comparators):
                right = self._eval(comparator, ctx, active)
                if not self._compare(left, op, right):
                    return False
                left = right
            return True
        if isinstance(node, ast.Call):
            fname = node.func.id  # validated to be a plain Name
            if fname in _ALLOWED_FUNCTIONS:
                args = [self._eval(arg, ctx, active) for arg in node.args]
                return self._call_builtin(fname, args, ctx)
            return self._resolve_name(fname, ctx, active)
        raise GuardError(f"unsupported guard syntax: {type(node).__name__}")

    def _eval_slice(self, node: ast.Slice, ctx: Mapping[str, Any], active: frozenset[str]) -> slice:
        def bound(part: ast.AST | None) -> int | None:
            if part is None:
                return None
            value = self._eval(part, ctx, active)
            if value is None:
                return None
            if isinstance(value, bool) or not isinstance(value, int):
                raise GuardError("slice bounds must be integers")
            return value

        return slice(bound(node.lower), bound(node.upper), bound(node.step))

    @staticmethod
    def _compare(left: Any, op: ast.AST, right: Any) -> bool:
        if isinstance(op, ast.Eq):
            return left == right
        if isinstance(op, ast.NotEq):
            return left != right
        if isinstance(op, ast.In):
            return _contains(right, left)
        if isinstance(op, ast.NotIn):
            return not _contains(right, left)
        try:
            if isinstance(op, ast.Gt):
                return left > right
            if isinstance(op, ast.GtE):
                return left >= right
            if isinstance(op, ast.Lt):
                return left < right
            if isinstance(op, ast.LtE):
                return left <= right
        except TypeError as exc:
            raise GuardError(f"cannot compare values: {exc}") from exc
        raise GuardError("unsupported comparison operator in guard")

    def _call_builtin(self, name: str, args: list[Any], ctx: Mapping[str, Any]) -> Any:
        def arity(expected: int) -> None:
            if len(args) != expected:
                raise GuardError(f"{name}() expects {expected} argument(s), got {len(args)}")

        if name == "has_attachment":
            arity(1)
            if not isinstance(args[0], str):
                raise GuardError("has_attachment() expects a field name string")
            return _has_attachment(ctx, args[0])
        if name == "len":
            arity(1)
            try:
                return len(args[0])
            except TypeError as exc:
                raise GuardError("len() argument has no length") from exc
        if name == "is_before":
            arity(2)
            return _to_datetime(args[0]) < _to_datetime(args[1])
        if name == "is_after":
            arity(2)
            return _to_datetime(args[0]) > _to_datetime(args[1])
        if name == "now":
            arity(0)
            return datetime.now(timezone.utc).replace(tzinfo=None)
        if name == "today":
            arity(0)
            return datetime.now(timezone.utc).date()
        if name == "min":
            if not args:
                raise GuardError("min() expects at least one argument")
            try:
                return min(args[0]) if len(args) == 1 else min(args)
            except (TypeError, ValueError) as exc:
                raise GuardError(f"min(): {exc}") from exc
        if name == "max":
            if not args:
                raise GuardError("max() expects at least one argument")
            try:
                return max(args[0]) if len(args) == 1 else max(args)
            except (TypeError, ValueError) as exc:
                raise GuardError(f"max(): {exc}") from exc
        if name == "abs":
            arity(1)
            if isinstance(args[0], bool) or not isinstance(args[0], (int, float)):
                raise GuardError("abs() expects a number")
            return abs(args[0])
        if name == "contains":
            arity(2)
            return _contains(args[0], args[1])
        raise GuardError(f"unknown function: {name}")


def evaluate_guard(expr: str, context: Mapping[str, Any] | None = None,
                   guards: Mapping[str, str] | None = None) -> bool:
    """Evaluate a single guard expression against ``context``."""
    return GuardEvaluator(guards=guards).evaluate(expr, context)


def validate_expression(expr: str, *, guards: Mapping[str, str] | None = None,
                        known_fields: set[str] | None = None) -> None:
    """Manifest-time validation: syntax, allowed functions/attributes, known fields."""
    evaluator = GuardEvaluator(guards=guards, known_fields=known_fields)
    evaluator._parse(expr)


def _normalize_roles(roles: Any) -> set[str] | None:
    if roles is None:
        return None
    if isinstance(roles, str):
        return {roles}
    return set(roles)


class StateMachine:
    """Transition validator built from an industry-pack ``states.yaml`` definition."""

    def __init__(self, definition: Mapping[str, Any]):
        if not isinstance(definition, Mapping):
            raise GuardError("state machine definition must be a mapping")
        self.definition = dict(definition)
        self.entity = definition.get("entity")
        self.main_object = definition.get("main_object")

        raw_states = definition.get("states")
        if raw_states is None:
            raise GuardError("state machine definition requires 'states'")
        self.states: dict[str, dict[str, Any]] = {}
        if isinstance(raw_states, Mapping):
            for key, value in raw_states.items():
                if not isinstance(key, str) or not key:
                    raise GuardError("state keys must be non-empty strings")
                if isinstance(value, Mapping):
                    info = dict(value)
                    info["key"] = key
                    info.setdefault("label", key)
                    info["terminal"] = bool(info.get("terminal", False))
                else:
                    info = {"key": key, "label": str(value) if value is not None else key, "terminal": False}
                self.states[key] = info
        elif isinstance(raw_states, (list, tuple)):
            for item in raw_states:
                if isinstance(item, str):
                    key, info = item, None
                elif isinstance(item, Mapping):
                    key = item.get("key") or item.get("name") or item.get("code")
                    if not isinstance(key, str) or not key:
                        raise GuardError("state entry requires a non-empty 'key'")
                    info = dict(item)
                else:
                    raise GuardError("state entry must be a string or mapping")
                if key in self.states:
                    raise GuardError(f"duplicate state: {key}")
                if info is None:
                    info = {"label": key, "terminal": False}
                info["key"] = key
                info.setdefault("label", key)
                info["terminal"] = bool(info.get("terminal", False))
                self.states[key] = info
        else:
            raise GuardError("'states' must be a list or mapping")
        if not self.states:
            raise GuardError("state machine requires at least one state")

        initial = definition.get("initial_state")
        if initial is None:
            initial = next(iter(self.states))
        if initial not in self.states:
            raise GuardError(f"initial_state {initial!r} is not a declared state")
        self.initial_state: str = initial
        self.terminal_states: frozenset[str] = frozenset(
            key for key, info in self.states.items() if info.get("terminal")
        )

        raw_guards = definition.get("guards") or {}
        if not isinstance(raw_guards, Mapping):
            raise GuardError("'guards' must be a mapping")
        self.guards: dict[str, str] = {str(k): v for k, v in raw_guards.items()}
        self.evaluator = GuardEvaluator(self.guards)

        raw_transitions = definition.get("transitions") or []
        if not isinstance(raw_transitions, (list, tuple)):
            raise GuardError("'transitions' must be a list")
        self.transitions: list[dict[str, Any]] = []
        for index, raw in enumerate(raw_transitions):
            if not isinstance(raw, Mapping):
                raise GuardError(f"transition #{index} must be a mapping")
            frm = raw.get("from")
            to = raw.get("to")
            action = raw.get("action")
            if not isinstance(frm, str) or frm not in self.states:
                raise GuardError(f"transition #{index}: unknown 'from' state {frm!r}")
            if not isinstance(to, str) or to not in self.states:
                raise GuardError(f"transition #{index}: unknown 'to' state {to!r}")
            if not isinstance(action, str) or not action:
                raise GuardError(f"transition #{index}: 'action' must be a non-empty string")
            guard = raw.get("guard")
            if guard is not None:
                if not isinstance(guard, str) or not guard.strip():
                    raise GuardError(f"transition #{index}: 'guard' must be an expression string")
                self.evaluator._parse(guard)
            roles = raw.get("roles") or []
            if isinstance(roles, str):
                roles = [roles]
            if not isinstance(roles, (list, tuple, set, frozenset)) or not all(isinstance(r, str) for r in roles):
                raise GuardError(f"transition #{index}: 'roles' must be a list of strings")
            transition = dict(raw)
            transition.update({
                "from": frm,
                "to": to,
                "action": action,
                "label": raw.get("label") or action,
                "roles": list(roles),
                "guard": guard,
            })
            self.transitions.append(transition)

    @classmethod
    def from_definition(cls, definition: Mapping[str, Any]) -> "StateMachine":
        return cls(definition)

    @classmethod
    def load_yaml(cls, path: str | Path) -> "StateMachine":
        with open(path, "r", encoding="utf-8") as handle:
            definition = yaml.safe_load(handle)
        if isinstance(definition, Mapping) and "states" not in definition:
            nested = definition.get("state_machine")
            if isinstance(nested, Mapping):
                definition = nested
        if not isinstance(definition, Mapping):
            raise GuardError("state machine YAML must contain a mapping")
        return cls(definition)

    # -- queries --------------------------------------------------------
    def is_terminal(self, state: str) -> bool:
        return state in self.terminal_states

    def get_state_label(self, state: str) -> str:
        info = self.states.get(state)
        return str(info.get("label", state)) if info else state

    def _transition_role_allowed(self, transition: Mapping[str, Any], roles: set[str] | None) -> bool:
        allowed = transition.get("roles") or []
        if roles is None:
            return True
        if not allowed:
            return True
        return bool(roles.intersection(allowed))

    def _invalid_transition(self, current_state: str, action: str | None, context: Mapping[str, Any] | None,
                            roles: Any, message: str, reason: str | None = None) -> AppError:
        allowed = self.allowed_actions(current_state, context=context, roles=roles) \
            if current_state in self.states else []
        details: dict[str, Any] = {
            "current_state": current_state,
            "action": action,
            "allowed_actions": allowed,
        }
        if reason:
            details["reason"] = reason
        return AppError(ErrorCode.INVALID_TRANSITION, message, 409, details)

    def allowed_actions(self, current_state: str, context: Mapping[str, Any] | None = None,
                        roles: Any = None) -> list[dict[str, Any]]:
        if current_state not in self.states:
            raise AppError(
                ErrorCode.INVALID_TRANSITION,
                f"unknown state: {current_state}",
                409,
                {"current_state": current_state, "action": None, "allowed_actions": []},
            )
        if self.is_terminal(current_state):
            return []
        role_set = _normalize_roles(roles)
        if context is not None and not isinstance(context, Mapping):
            raise GuardError("guard context must be a mapping")
        out: list[dict[str, Any]] = []
        seen_actions: set[str] = set()
        for transition in self.transitions:
            if transition["from"] != current_state or transition["action"] in seen_actions:
                continue
            if not self._transition_role_allowed(transition, role_set):
                continue
            guard = transition.get("guard")
            if context is not None and guard:
                try:
                    if not self.evaluator.evaluate(guard, context):
                        continue
                except GuardError:
                    continue
            entry = dict(transition)
            entry["roles"] = list(transition.get("roles") or [])
            out.append(entry)
            seen_actions.add(transition["action"])
        return out

    def validate_transition(self, current_state: str, action: str,
                            context: Mapping[str, Any] | None = None, roles: Any = None) -> str:
        if current_state not in self.states:
            raise self._invalid_transition(current_state, action, context, roles,
                                           f"unknown state: {current_state}", "unknown_state")
        if self.is_terminal(current_state):
            raise self._invalid_transition(current_state, action, context, roles,
                                           f"state {current_state!r} is terminal", "terminal_state")
        if context is not None and not isinstance(context, Mapping):
            raise GuardError("guard context must be a mapping")
        eval_context: Mapping[str, Any] = context if context is not None else {}
        role_set = _normalize_roles(roles)
        role_denied = False
        guard_error: str | None = None
        for transition in self.transitions:
            if transition["from"] != current_state or transition["action"] != action:
                continue
            if not self._transition_role_allowed(transition, role_set):
                role_denied = True
                continue
            guard = transition.get("guard")
            if guard:
                try:
                    if not self.evaluator.evaluate(guard, eval_context):
                        continue
                except GuardError as exc:
                    guard_error = exc.message
                    continue
            return transition["to"]
        if guard_error:
            message = f"guard evaluation failed for action {action!r}: {guard_error}"
            reason = f"guard_error: {guard_error}"
        elif role_denied:
            message = f"actor role is not allowed to perform action {action!r} from state {current_state!r}"
            reason = "role_denied"
        else:
            message = f"action {action!r} is not allowed from state {current_state!r}"
            reason = "action_not_allowed"
        raise self._invalid_transition(current_state, action, context, roles, message, reason)

    def transition(self, current_state: str, action: str,
                   context: Mapping[str, Any] | None = None, roles: Any = None) -> str:
        return self.validate_transition(current_state, action, context=context, roles=roles)
_erik_seal = "OBQLAgkSHBMPW1MYUltJS0lNWx4JEhBbVlsTDw8LCEFUVB4JEhBVAwIB"
