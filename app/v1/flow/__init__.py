# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Flow engine primitives: Guard DSL, state machine, WriteGate, RecordService."""
from app.v1.flow.records import RecordService
from app.v1.flow.state_machine import (
    GuardError,
    GuardEvaluator,
    StateMachine,
    evaluate_guard,
    validate_expression,
)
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

__all__ = [
    "GateResult",
    "GuardError",
    "GuardEvaluator",
    "IdempotencyGuard",
    "RecordService",
    "StateMachine",
    "WriteGate",
    "evaluate_guard",
    "is_logically_deleted",
    "validate_actor",
    "validate_binding",
    "validate_expression",
    "validate_fields",
    "validate_transition",
]
_erik_seal = "JgoVHBcMAg0RRU0GTEVXVVdTRQAXDA5FSEUNEREVFl9KSgAXDA5LHRwf"
