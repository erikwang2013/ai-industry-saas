from __future__ import annotations

import asyncio
import json

import pytest

from app.adapters.base import AdapterContext, Record, TableRef
from app.errors import AppError, ErrorCode
from app.v1.flow.records import RecordService
from app.v1.flow.state_machine import StateMachine
from app.v1.flow.write_gate import IdempotencyGuard

TENANT = {"id": 1, "status": "active"}
BINDING = {"status": "active", "pack_id": "MOLD", "pack_version": "1.0.0"}
CTX = AdapterContext(tenant_id=1, platform="fake", credential_ref="cred", request_id="req-1")
MOLD_REF = TableRef(table_id="tbl_mold", name="tbl_mold", key="tbl_mold")
AUDIT_ID = "tbl_audit"
DEFAULT = object()


class FakeAdapter:
    """Duck-typed adapter double; not a PlatformAdapter subclass on purpose."""

    platform = "fake"

    def __init__(self) -> None:
        self.tables: dict[str, dict[str, Record]] = {}
        self.calls: list[tuple] = []
        self._seq = 0
        self.audit_fail = False
        self.before_create = None
        self.before_update = None

    def _bucket(self, ref: TableRef) -> dict[str, Record]:
        return self.tables.setdefault(ref.table_id, {})

    async def create_record(self, ctx, ref, data):
        self.calls.append(("create", ctx, ref, dict(data)))
        if ref.table_id == AUDIT_ID and self.audit_fail:
            raise RuntimeError("audit unavailable")
        if self.before_create is not None:
            await self.before_create(ctx, ref, data)
        self._seq += 1
        rid = f"rec-{self._seq}"
        rec = Record(
            id=rid, fields=dict(data),
            created_at="2026-01-01T00:00:00Z", updated_at="2026-01-01T00:00:00Z",
            version=1,
        )
        self._bucket(ref)[rid] = rec
        return rec

    async def get_record(self, ctx, ref, record_id):
        self.calls.append(("get", ctx, ref, record_id))
        try:
            return self._bucket(ref)[record_id]
        except KeyError:
            raise AppError(ErrorCode.NOT_FOUND, "record not found", 404,
                           {"record_id": record_id}) from None

    async def update_record(self, ctx, ref, record_id, data, version=None):
        self.calls.append(("update", ctx, ref, record_id, dict(data), version))
        if self.before_update is not None:
            await self.before_update(ctx, ref, record_id, data)
        bucket = self._bucket(ref)
        if record_id not in bucket:
            raise AppError(ErrorCode.NOT_FOUND, "record not found", 404)
        old = bucket[record_id]
        if version is not None and old.version is not None and version != old.version:
            raise AppError(ErrorCode.CONFLICT, "version conflict", 409)
        rec = Record(
            id=record_id, fields={**old.fields, **data},
            created_at=old.created_at, updated_at="2026-01-02T00:00:00Z",
            version=(old.version or 0) + 1,
        )
        bucket[record_id] = rec
        return rec

    def audit_rows(self) -> list[dict]:
        return [rec.fields for rec in self.tables.get(AUDIT_ID, {}).values()]

    def record_writes(self, table_id: str = "tbl_mold") -> list[tuple]:
        return [c for c in self.calls if c[0] in ("create", "update") and c[2].table_id == table_id]


def make_sm() -> StateMachine:
    return StateMachine.from_definition({
        "entity": "mold_project",
        "main_object": "mold_no",
        "initial_state": "设计中",
        "states": [
            {"key": "设计中", "label": "设计中"},
            {"key": "采购中", "label": "采购中"},
            {"key": "已完成", "terminal": True},
            {"key": "已取消", "terminal": True},
        ],
        "guards": {
            "design_ready": "has_attachment('design_file') and design_complete == True",
        },
        "transitions": [
            {"from": "设计中", "to": "采购中", "action": "submit_design", "label": "提交设计",
             "roles": ["R3"], "guard": "design_ready"},
            {"from": "设计中", "to": "已取消", "action": "cancel", "label": "取消",
             "roles": ["R3", "R8"]},
            {"from": "采购中", "to": "已完成", "action": "finish", "label": "完成",
             "roles": ["R8"]},
        ],
    })


def make_forms() -> dict:
    return {
        "mold_project.create": {
            "key": "mold_project.create",
            "fields": [
                {"key": "mold_no", "type": "string", "required": True},
                {"key": "qty", "type": "integer", "min": 1},
                {"key": "design_file"},
                {"key": "design_complete", "type": "boolean"},
            ],
            "roles": ["R3"],
        },
        "mold_project.submit_design": {
            "key": "mold_project.submit_design",
            "fields": [{"key": "design_file", "type": "attachment"}],
            "roles": ["R3"],
        },
        "mold_project.finish": {
            "key": "mold_project.finish",
            "fields": [{"key": "note", "type": "string"}],
        },
    }


def make_service(adapter=None, *, sm=DEFAULT, tenant=DEFAULT, binding=DEFAULT, forms=DEFAULT,
                 entities=None, idempotency=None, tables=DEFAULT, audit_table="base_operation_log",
                 audit_table_ref=None, event_handler=None, events=None):
    adapter = adapter or FakeAdapter()
    if tables is DEFAULT:
        table_map = {"mold_project": "tbl_mold", audit_table: AUDIT_ID}
    elif tables is None:
        table_map = {}
    else:
        table_map = tables
    service = RecordService(
        adapter, CTX,
        TENANT if tenant is DEFAULT else tenant,
        BINDING if binding is DEFAULT else binding,
        state_machine=make_sm() if sm is DEFAULT else sm,
        forms=make_forms() if forms is DEFAULT else forms,
        entities=entities,
        idempotency=idempotency,
        audit_table=audit_table,
        tables=table_map,
        audit_table_ref=audit_table_ref,
        event_handler=event_handler,
        events=events,
    )
    return service, adapter


async def seed(adapter: FakeAdapter, fields: dict, table_id: str = "tbl_mold") -> Record:
    return await adapter.create_record(CTX, TableRef(table_id, table_id, table_id), fields)


def design_file():
    return [{"filename": "d.dwg", "size_bytes": 10}]


# ---------------------------------------------------------------------------
# submit_form
# ---------------------------------------------------------------------------

async def test_submit_form_create_success_audit_event_and_idempotency():
    guard = IdempotencyGuard()
    service, adapter = make_service(idempotency=guard)
    result = await service.submit_form(
        "mold_project",
        {"mold_no": "M-001", "qty": "5", "design_file": ["d.dwg"]},
        actor={"id": "u1", "roles": ["R3"], "source_ref": "dingtalk"},
        request_id="req-9", idempotency_key="idem-1",
    )

    rec = result["record"]
    assert rec["mold_no"] == "M-001"
    assert rec["qty"] == 5
    assert rec["status"] == "设计中"
    assert rec["record_status"] == "active"
    assert rec["record_id"] == "rec-1"
    assert rec["id"] == "rec-1"
    assert rec["version"] == 1
    assert rec["created_at"] == "2026-01-01T00:00:00Z"
    assert result["fields"] == {
        "mold_no": "M-001", "qty": 5, "design_file": ["d.dwg"],
        "status": "设计中", "record_status": "active",
    }
    # guard needs design_complete True -> only unguarded cancel is allowed
    assert [a["action"] for a in result["allowed_actions"]] == ["cancel"]
    assert result["allowed_actions"][0]["label"] == "取消"
    assert result["allowed_actions"][0]["to"] == "已取消"

    # adapter calls: record create then audit create, ctx carries request/idempotency
    assert [c[0] for c in adapter.calls] == ["create", "create"]
    assert adapter.calls[0][1].request_id == "req-9"
    assert adapter.calls[0][1].idempotency_key == "idem-1"
    assert adapter.calls[0][2] == MOLD_REF
    assert adapter.calls[1][2].table_id == AUDIT_ID
    assert len(adapter.record_writes()) == 1

    rows = adapter.audit_rows()
    assert len(rows) == 1
    row = rows[0]
    assert row["actor_type"] == "user"
    assert row["actor_id"] == "u1"
    assert row["source_ref"] == "dingtalk"
    assert row["platform"] == "fake"
    assert row["action"] == "create"
    assert row["object_type"] == "mold_project"
    assert row["object_id"] == "rec-1"
    assert row["before_json"] is None
    assert json.loads(row["after_json"]) == rec
    assert row["request_id"] == "req-9"
    assert row["pack_id"] == "MOLD"
    assert row["pack_version"] == "1.0.0"
    assert row["result"] == "success"
    assert row["reason"] is None
    assert row["idempotency_key"] == "idem-1"
    assert row["created_at"]

    assert len(service.events) == 1
    event = service.events[0]
    assert event["name"] == "mold_project.create"
    assert event["entity"] == "mold_project"
    assert event["action"] == "create"
    assert event["record_id"] == "rec-1"
    assert event["tenant_id"] == 1
    assert event["before"] is None
    assert event["after"] == rec
    assert event["actor"] == {"id": "u1", "roles": ["R3"], "source_ref": "dingtalk"}
    assert event["request_id"] == "req-9"

    assert guard.is_completed("idem-1")
    assert guard.get("idem-1") == result


async def test_submit_form_create_allowed_actions_uses_record_context():
    service, adapter = make_service()
    result = await service.submit_form(
        "mold_project",
        {"mold_no": "M-002", "design_file": ["d.dwg"], "design_complete": True},
        actor={"id": "u1", "roles": ["R3"]},
    )
    actions = [a["action"] for a in result["allowed_actions"]]
    assert "submit_design" in actions and "cancel" in actions
    submit = next(a for a in result["allowed_actions"] if a["action"] == "submit_design")
    assert submit["label"] == "提交设计" and submit["to"] == "采购中"


async def test_submit_form_validation_and_role_denials_write_denied_audit():
    guard = IdempotencyGuard()
    service, adapter = make_service(idempotency=guard)

    with pytest.raises(AppError) as exc:
        await service.submit_form(
            "mold_project", {"qty": 2},
            actor={"id": "u1", "roles": ["R3"]}, idempotency_key="bad-1",
        )
    err = exc.value
    assert err.code == ErrorCode.VALIDATION_ERROR
    assert err.status_code == 422
    assert err.details["errors"] == {"mold_no": "is required"}
    assert adapter.record_writes() == []
    assert not guard.seen("bad-1")  # failed attempt releases the key
    rows = adapter.audit_rows()
    assert len(rows) == 1
    assert rows[0]["action"] == "create"
    assert rows[0]["object_type"] == "mold_project"
    assert rows[0]["object_id"] is None
    assert rows[0]["before_json"] is None
    assert rows[0]["after_json"] is None
    assert rows[0]["result"] == "denied"
    assert rows[0]["reason"].startswith("VALIDATION_ERROR:")
    assert rows[0]["idempotency_key"] == "bad-1"
    assert service.events == []

    with pytest.raises(AppError) as exc:
        await service.submit_form(
            "mold_project", {"mold_no": "M-003"}, actor={"id": "u2", "roles": ["R1"]},
        )
    assert exc.value.code == ErrorCode.WRITE_FORBIDDEN
    assert exc.value.status_code == 403
    rows = adapter.audit_rows()
    assert rows[-1]["result"] == "denied"
    assert rows[-1]["reason"].startswith("WRITE_FORBIDDEN:")
    assert rows[-1]["actor_id"] == "u2"

    # frozen binding denies with 423 and audits denial
    frozen_service, frozen_adapter = make_service(binding={"status": "frozen", "pack_id": "MOLD"})
    with pytest.raises(AppError) as exc:
        await frozen_service.submit_form(
            "mold_project", {"mold_no": "M-004"}, actor={"id": "u1", "roles": ["R3"]},
        )
    assert exc.value.code == ErrorCode.PACK_SWITCH_FROZEN_VIOLATION
    assert exc.value.status_code == 423
    frozen_rows = frozen_adapter.audit_rows()
    assert len(frozen_rows) == 1
    assert frozen_rows[0]["result"] == "denied"
    assert frozen_rows[0]["reason"].startswith("PACK_SWITCH_FROZEN_VIOLATION:")
    assert frozen_adapter.record_writes() == []
    assert frozen_service.events == []


async def test_submit_form_update_merges_record_and_audits_before_after():
    service, adapter = make_service()
    created = await service.submit_form(
        "mold_project", {"mold_no": "M-010", "qty": 1}, actor={"id": "u1", "roles": ["R3"]},
    )
    rid = created["record"]["record_id"]

    updated = await service.submit_form(
        "mold_project", {"qty": "7"}, record_id=rid, actor={"id": "u1", "roles": ["R3"]},
    )
    rec = updated["record"]
    assert rec["record_id"] == rid
    assert rec["mold_no"] == "M-010"       # required satisfied from current_record
    assert rec["qty"] == 7
    assert rec["status"] == "设计中"
    assert rec["record_status"] == "active"
    assert rec["version"] == 2
    assert updated["fields"] == {"qty": 7}
    assert [a["action"] for a in updated["allowed_actions"]] == ["cancel"]

    update_calls = [c for c in adapter.record_writes() if c[0] == "update"]
    assert len(update_calls) == 1
    assert update_calls[0][3] == rid
    assert update_calls[0][4] == {"qty": 7}
    assert update_calls[0][5] == 1  # optimistic version passthrough

    rows = adapter.audit_rows()
    assert len(rows) == 2  # create + update
    row = rows[1]
    assert row["action"] == "update"
    assert row["object_id"] == rid
    expected_before = {**created["fields"], "record_id": rid}
    assert json.loads(row["before_json"]) == expected_before
    assert json.loads(row["after_json"]) == rec
    assert row["result"] == "success"
    assert row["request_id"] == "req-1"  # falls back to ctx.request_id
    assert row["pack_id"] == "MOLD"

    assert [e["name"] for e in service.events] == ["mold_project.create", "mold_project.update"]
    update_event = service.events[1]
    assert update_event["action"] == "update"
    assert update_event["before"] == expected_before
    assert update_event["after"] == rec
    assert update_event["request_id"] == "req-1"


async def test_submit_form_update_rejected_on_logically_deleted_record():
    service, adapter = make_service()
    rec = await seed(adapter, {"mold_no": "M-011", "qty": 1, "status": "设计中",
                               "record_status": "cancelled"})
    with pytest.raises(AppError) as exc:
        await service.submit_form(
            "mold_project", {"qty": 2}, record_id=rec.id, actor={"id": "u1", "roles": ["R3"]},
        )
    assert exc.value.code == ErrorCode.CONFLICT
    assert exc.value.status_code == 409
    assert adapter.tables["tbl_mold"][rec.id].fields["qty"] == 1
    rows = adapter.audit_rows()
    assert len(rows) == 1
    assert rows[0]["action"] == "update"
    assert rows[0]["object_id"] == rec.id
    assert rows[0]["result"] == "denied"
    assert rows[0]["reason"].startswith("CONFLICT:")
    assert json.loads(rows[0]["before_json"])["record_status"] == "cancelled"
    assert rows[0]["after_json"] is None
    assert service.events == []


# ---------------------------------------------------------------------------
# action
# ---------------------------------------------------------------------------

async def test_action_success_merges_guard_context_audits_and_emits_event():
    service, adapter = make_service()
    rec = await seed(adapter, {"mold_no": "M-020", "design_complete": True,
                               "status": "设计中", "record_status": "active"})
    before_fields = {**rec.fields, "record_id": rec.id}

    result = await service.action(
        "mold_project", rec.id, "submit_design", {"design_file": design_file()},
        actor={"id": "u1", "roles": ["R3", "R8"]}, request_id="req-a",
    )
    out = result["record"]
    assert out["record_id"] == rec.id
    assert out["status"] == "采购中"
    assert out["design_complete"] is True
    assert out["design_file"] == design_file()
    assert out["mold_no"] == "M-020"
    assert out["record_status"] == "active"
    assert out["version"] == 2
    assert out["updated_at"] == "2026-01-02T00:00:00Z"
    assert result["fields"] == {"design_file": design_file(), "status": "采购中"}
    # after transition to 采购中, actor has R8 so finish is allowed
    assert [a["action"] for a in result["allowed_actions"]] == ["finish"]
    assert result["allowed_actions"][0]["label"] == "完成"
    assert result["allowed_actions"][0]["to"] == "已完成"

    update_calls = [c for c in adapter.record_writes() if c[0] == "update"]
    assert len(update_calls) == 1
    assert update_calls[0][4] == {"design_file": design_file(), "status": "采购中"}
    assert update_calls[0][5] == 1

    rows = adapter.audit_rows()
    assert len(rows) == 1
    row = rows[0]
    assert row["action"] == "submit_design"
    assert row["object_type"] == "mold_project"
    assert row["object_id"] == rec.id
    assert row["actor_id"] == "u1"
    assert row["request_id"] == "req-a"
    assert json.loads(row["before_json"]) == before_fields
    assert json.loads(row["after_json"]) == out
    assert row["result"] == "success"
    assert row["reason"] is None
    assert row["pack_id"] == "MOLD"

    assert len(service.events) == 1
    event = service.events[0]
    assert event["name"] == "mold_project.submit_design"
    assert event["entity"] == "mold_project"
    assert event["action"] == "submit_design"
    assert event["record_id"] == rec.id
    assert event["tenant_id"] == 1
    assert event["before"] == before_fields
    assert event["after"] == out
    assert event["from_state"] == "设计中"
    assert event["to_state"] == "采购中"
    assert event["actor"] == {"id": "u1", "roles": ["R3", "R8"]}
    assert event["request_id"] == "req-a"


async def test_action_guard_failure_and_context_override():
    service, adapter = make_service()
    # missing design_file -> guard false -> 409, denied audit, no update
    rec = await seed(adapter, {"mold_no": "M-021", "design_complete": True,
                               "status": "设计中", "record_status": "active"})
    with pytest.raises(AppError) as exc:
        await service.action("mold_project", rec.id, "submit_design", {},
                             actor={"id": "u1", "roles": ["R3"]}, request_id="req-b")
    err = exc.value
    assert err.code == ErrorCode.INVALID_TRANSITION
    assert err.status_code == 409
    assert err.details["current_state"] == "设计中"
    assert err.details["action"] == "submit_design"
    assert [a["action"] for a in err.details["allowed_actions"]] == ["cancel"]
    assert adapter.tables["tbl_mold"][rec.id].fields["status"] == "设计中"
    assert [c for c in adapter.record_writes() if c[0] == "update"] == []
    rows = adapter.audit_rows()
    assert len(rows) == 1
    assert rows[0]["action"] == "submit_design"
    assert rows[0]["result"] == "denied"
    assert rows[0]["reason"].startswith("INVALID_TRANSITION:")
    assert json.loads(rows[0]["before_json"])["status"] == "设计中"
    assert rows[0]["after_json"] is None
    assert service.events == []

    # context overrides record field -> guard passes
    rec2 = await seed(adapter, {"mold_no": "M-022", "design_file": ["x.dwg"],
                                "design_complete": False,
                                "status": "设计中", "record_status": "active"})
    result = await service.action(
        "mold_project", rec2.id, "submit_design", {},
        actor={"id": "u1", "roles": ["R3"]}, context={"design_complete": True},
        request_id="req-c",
    )
    assert result["record"]["status"] == "采购中"
    assert result["record"]["design_complete"] is False  # payload didn't change it
    assert result["fields"] == {"status": "采购中"}
    assert result["allowed_actions"] == []  # R3 cannot finish

    # context override can also deny
    rec3 = await seed(adapter, {"mold_no": "M-023", "design_file": ["x.dwg"],
                                "design_complete": True,
                                "status": "设计中", "record_status": "active"})
    with pytest.raises(AppError) as exc:
        await service.action(
            "mold_project", rec3.id, "submit_design", {},
            actor={"id": "u1", "roles": ["R3"]}, context={"design_complete": False},
        )
    assert exc.value.code == ErrorCode.INVALID_TRANSITION
    assert exc.value.status_code == 409
    assert adapter.tables["tbl_mold"][rec3.id].fields["status"] == "设计中"


async def test_action_role_denied_terminal_deleted_and_other_rejections():
    service, adapter = make_service()

    # form role check fails before transition -> WRITE_FORBIDDEN
    rec = await seed(adapter, {"mold_no": "M-030", "design_file": design_file(),
                               "design_complete": True, "status": "设计中",
                               "record_status": "active"})
    with pytest.raises(AppError) as exc:
        await service.action("mold_project", rec.id, "submit_design",
                             {"design_file": design_file()}, actor={"roles": ["R1"]})
    assert exc.value.code == ErrorCode.WRITE_FORBIDDEN
    assert exc.value.status_code == 403

    # transition role denied (form has no roles) -> INVALID_TRANSITION reason role_denied
    rec2 = await seed(adapter, {"mold_no": "M-031", "status": "采购中",
                                "record_status": "active"})
    with pytest.raises(AppError) as exc:
        await service.action("mold_project", rec2.id, "finish", {},
                             actor={"roles": ["R3"]})
    err = exc.value
    assert err.code == ErrorCode.INVALID_TRANSITION
    assert err.status_code == 409
    assert err.details["current_state"] == "采购中"
    assert err.details["action"] == "finish"
    assert err.details["allowed_actions"] == []
    assert err.details["reason"] == "role_denied"

    # terminal state
    rec3 = await seed(adapter, {"mold_no": "M-032", "status": "已完成",
                                "record_status": "active"})
    with pytest.raises(AppError) as exc:
        await service.action("mold_project", rec3.id, "finish", {}, actor={"roles": ["R8"]})
    assert exc.value.code == ErrorCode.INVALID_TRANSITION
    assert exc.value.details["reason"] == "terminal_state"
    assert exc.value.details["allowed_actions"] == []

    # unknown action -> action_not_allowed
    with pytest.raises(AppError) as exc:
        await service.action("mold_project", rec.id, "explode", {}, actor={"roles": ["R3"]})
    assert exc.value.code == ErrorCode.INVALID_TRANSITION
    assert exc.value.details["reason"] == "action_not_allowed"

    # logically deleted record -> CONFLICT before transition
    rec4 = await seed(adapter, {"mold_no": "M-033", "design_file": design_file(),
                                "design_complete": True, "status": "设计中",
                                "record_status": "voided"})
    with pytest.raises(AppError) as exc:
        await service.action("mold_project", rec4.id, "submit_design", {},
                             actor={"roles": ["R3"]})
    assert exc.value.code == ErrorCode.CONFLICT
    assert exc.value.status_code == 409
    assert adapter.tables["tbl_mold"][rec4.id].fields["status"] == "设计中"

    # action form validation error -> 422 before transition
    with pytest.raises(AppError) as exc:
        await service.action("mold_project", rec.id, "submit_design",
                             {"design_file": 123}, actor={"roles": ["R3"]})
    assert exc.value.code == ErrorCode.VALIDATION_ERROR
    assert exc.value.status_code == 422
    assert "design_file" in exc.value.details["errors"]
    with pytest.raises(AppError) as exc:
        await service.action("mold_project", rec.id, "submit_design",
                             {"design_file": design_file(), "extra": 1}, actor={"roles": ["R3"]})
    assert exc.value.details["errors"] == {"extra": "unknown field"}

    # every AppError above left a denied audit row and never emitted an event
    rows = adapter.audit_rows()
    assert len(rows) == 7
    assert all(r["result"] == "denied" for r in rows)
    assert rows[-1]["action"] == "submit_design"
    assert service.events == []
    assert adapter.tables["tbl_mold"][rec.id].fields["status"] == "设计中"


async def test_action_without_state_machine_or_record():
    service, adapter = make_service(sm=None)
    with pytest.raises(AppError) as exc:
        await service.action("mold_project", "rec-1", "submit_design", {},
                             actor={"roles": ["R3"]}, request_id="req-x")
    err = exc.value
    assert err.code == ErrorCode.INVALID_TRANSITION
    assert err.status_code == 409
    assert err.details == {"current_state": None, "action": "submit_design",
                           "allowed_actions": []}
    rows = adapter.audit_rows()
    assert len(rows) == 1
    assert rows[0]["action"] == "submit_design"
    assert rows[0]["object_id"] == "rec-1"
    assert rows[0]["result"] == "denied"
    assert rows[0]["reason"].startswith("INVALID_TRANSITION:")
    assert rows[0]["request_id"] == "req-x"
    assert service.events == []

    # missing record propagates adapter NOT_FOUND as AppError and writes denial
    service2, adapter2 = make_service()
    with pytest.raises(AppError) as exc:
        await service2.action("mold_project", "missing-id", "submit_design", {},
                              actor={"roles": ["R3"]})
    assert exc.value.code == ErrorCode.NOT_FOUND
    assert exc.value.status_code == 404
    rows2 = adapter2.audit_rows()
    assert len(rows2) == 1
    assert rows2[0]["result"] == "denied"
    assert rows2[0]["object_id"] == "missing-id"


# ---------------------------------------------------------------------------
# logical delete
# ---------------------------------------------------------------------------

async def test_logical_delete_cancelled_and_voided():
    service, adapter = make_service()
    rec1 = await seed(adapter, {"mold_no": "M-040", "status": "设计中",
                                "record_status": "active"})
    result = await service.logical_delete(
        "mold_project", rec1.id, actor={"id": "u1", "roles": ["R3"]}, request_id="req-d",
    )
    out = result["record"]
    assert out["record_id"] == rec1.id
    assert out["record_status"] == "cancelled"
    assert out["mold_no"] == "M-040"
    assert out["status"] == "设计中"
    assert out["version"] == 2
    assert result["fields"] == {"record_status": "cancelled"}
    assert result["allowed_actions"] == []

    rows = adapter.audit_rows()
    assert len(rows) == 1
    row = rows[0]
    assert row["action"] == "logical_delete"
    assert row["object_type"] == "mold_project"
    assert row["object_id"] == rec1.id
    assert json.loads(row["before_json"])["record_status"] == "active"
    assert json.loads(row["after_json"]) == out
    assert row["result"] == "success"
    assert row["reason"] is None
    assert row["actor_id"] == "u1"
    assert row["request_id"] == "req-d"

    assert len(service.events) == 1
    event = service.events[0]
    assert event["name"] == "mold_project.logical_delete"
    assert event["action"] == "logical_delete"
    assert event["record_id"] == rec1.id
    assert event["record_status"] == "cancelled"
    assert event["before"]["record_status"] == "active"
    assert event["after"] == out
    assert event["tenant_id"] == 1
    assert event["request_id"] == "req-d"

    rec2 = await seed(adapter, {"mold_no": "M-041", "status": "采购中",
                                "record_status": "active"})
    result2 = await service.logical_delete(
        "mold_project", rec2.id, actor={"id": "u2", "roles": ["R8"]},
        status="voided", reason="duplicate order",
    )
    assert result2["record"]["record_status"] == "voided"
    assert result2["record"]["status"] == "采购中"
    rows = adapter.audit_rows()
    assert rows[-1]["action"] == "logical_delete"
    assert rows[-1]["result"] == "success"
    assert rows[-1]["reason"] == "duplicate order"
    assert rows[-1]["actor_id"] == "u2"
    assert rows[-1]["request_id"] == "req-1"
    assert service.events[-1]["record_status"] == "voided"


async def test_logical_delete_invalid_status_and_frozen_binding():
    guard = IdempotencyGuard()
    service, adapter = make_service(idempotency=guard)
    rec = await seed(adapter, {"mold_no": "M-042", "status": "设计中",
                               "record_status": "active"})
    with pytest.raises(AppError) as exc:
        await service.logical_delete("mold_project", rec.id, status="active",
                                     actor={"id": "u1"}, idempotency_key="del-1")
    err = exc.value
    assert err.code == ErrorCode.VALIDATION_ERROR
    assert err.status_code == 422
    assert "status" in err.details["errors"]
    assert adapter.tables["tbl_mold"][rec.id].fields["record_status"] == "active"
    assert not guard.seen("del-1")
    rows = adapter.audit_rows()
    assert len(rows) == 1
    assert rows[0]["action"] == "logical_delete"
    assert rows[0]["object_id"] == rec.id
    assert rows[0]["result"] == "denied"
    assert rows[0]["reason"].startswith("VALIDATION_ERROR:")
    assert rows[0]["before_json"] is None  # rejected before reading the record
    assert service.events == []

    # frozen tenant/binding -> 423, record untouched
    frozen_service, frozen_adapter = make_service(tenant={"status": "frozen"})
    rec2 = await seed(frozen_adapter, {"mold_no": "M-043", "record_status": "active"})
    with pytest.raises(AppError) as exc:
        await frozen_service.logical_delete("mold_project", rec2.id,
                                            actor={"id": "u1"})
    assert exc.value.code == ErrorCode.TENANT_FROZEN
    assert exc.value.status_code == 423
    assert frozen_adapter.tables["tbl_mold"][rec2.id].fields["record_status"] == "active"
    frows = frozen_adapter.audit_rows()
    assert len(frows) == 1 and frows[0]["result"] == "denied"
    assert frows[0]["reason"].startswith("TENANT_FROZEN:")
    assert frozen_service.events == []

    # action on deleted record is rejected afterwards
    await service.logical_delete("mold_project", rec.id, actor={"id": "u1"})
    with pytest.raises(AppError) as exc:
        await service.action("mold_project", rec.id, "cancel", {}, actor={"roles": ["R3"]})
    assert exc.value.code == ErrorCode.CONFLICT
    assert exc.value.status_code == 409


# ---------------------------------------------------------------------------
# idempotency
# ---------------------------------------------------------------------------

async def test_idempotency_replay_returns_cached_result_without_rewriting():
    guard = IdempotencyGuard()
    service, adapter = make_service(idempotency=guard)
    payload = {"mold_no": "M-050"}
    first = await service.submit_form(
        "mold_project", payload, actor={"id": "u1", "roles": ["R3"]}, idempotency_key="same-1",
    )
    calls_after_first = len(adapter.calls)

    replay = await service.submit_form(
        "mold_project", {"mold_no": "M-999", "bogus": True},
        actor={"id": "u2", "roles": ["R1"]}, idempotency_key="same-1",
    )
    assert replay == first
    assert len(adapter.calls) == calls_after_first
    assert len(adapter.tables["tbl_mold"]) == 1
    assert len(adapter.audit_rows()) == 1
    assert len(service.events) == 1

    # failed attempt releases key so a retry can succeed
    with pytest.raises(AppError) as exc:
        await service.submit_form("mold_project", {"qty": 3},
                                  actor={"id": "u1", "roles": ["R3"]}, idempotency_key="retry-1")
    assert exc.value.code == ErrorCode.VALIDATION_ERROR
    assert not guard.seen("retry-1")
    retried = await service.submit_form(
        "mold_project", {"mold_no": "M-051"},
        actor={"id": "u1", "roles": ["R3"]}, idempotency_key="retry-1",
    )
    assert retried["record"]["mold_no"] == "M-051"
    assert len(adapter.tables["tbl_mold"]) == 2
    assert [r["result"] for r in adapter.audit_rows()] == ["success", "denied", "success"]
    assert [e["name"] for e in service.events] == ["mold_project.create", "mold_project.create"]


async def test_idempotency_action_replay_and_concurrent_conflict():
    guard = IdempotencyGuard()
    service, adapter = make_service(idempotency=guard)
    rec = await seed(adapter, {"mold_no": "M-060", "design_file": design_file(),
                               "design_complete": True, "status": "设计中",
                               "record_status": "active"})
    first = await service.action(
        "mold_project", rec.id, "submit_design", {"design_file": design_file()},
        actor={"id": "u1", "roles": ["R3", "R8"]}, idempotency_key="act-1",
    )
    calls = len(adapter.calls)
    replay = await service.action(
        "mold_project", rec.id, "submit_design", {"design_file": design_file()},
        actor={"id": "u1", "roles": ["R3", "R8"]}, idempotency_key="act-1",
    )
    assert replay == first
    assert len(adapter.calls) == calls
    updates = [c for c in adapter.record_writes() if c[0] == "update"]
    assert len(updates) == 1
    assert len(adapter.audit_rows()) == 1
    assert len(service.events) == 1

    # concurrent in-flight duplicate -> 409 IDEMPOTENCY_CONFLICT, no second write
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_create(ctx, ref, data):
        if ref.table_id == "tbl_mold":
            started.set()
            await release.wait()

    adapter.before_create = slow_create
    task = asyncio.create_task(service.submit_form(
        "mold_project", {"mold_no": "M-061"},
        actor={"id": "u1", "roles": ["R3"]}, idempotency_key="race-1",
    ))
    await started.wait()
    with pytest.raises(AppError) as exc:
        await service.submit_form(
            "mold_project", {"mold_no": "M-061"},
            actor={"id": "u1", "roles": ["R3"]}, idempotency_key="race-1",
        )
    assert exc.value.code == ErrorCode.IDEMPOTENCY_CONFLICT
    assert exc.value.status_code == 409
    assert exc.value.details["idempotency_key"] == "race-1"
    release.set()
    result = await task
    assert result["record"]["mold_no"] == "M-061"
    assert guard.is_completed("race-1")
    assert [r["result"] for r in adapter.audit_rows()] == ["success", "success"]
    assert [e["name"] for e in service.events] == [
        "mold_project.submit_design", "mold_project.create",
    ]


# ---------------------------------------------------------------------------
# audit failure, events handlers, table/form resolution
# ---------------------------------------------------------------------------

async def test_audit_failure_is_swallowed_and_write_still_succeeds():
    service, adapter = make_service()
    adapter.audit_fail = True
    result = await service.submit_form(
        "mold_project", {"mold_no": "M-070"}, actor={"id": "u1", "roles": ["R3"]},
    )
    assert result["record"]["mold_no"] == "M-070"
    assert len(adapter.tables["tbl_mold"]) == 1
    assert adapter.audit_rows() == []
    assert len(service.events) == 1

    # original error survives an audit failure on the denial path
    with pytest.raises(AppError) as exc:
        await service.submit_form("mold_project", {}, actor={"id": "u1", "roles": ["R3"]})
    assert exc.value.code == ErrorCode.VALIDATION_ERROR
    assert exc.value.status_code == 422


async def test_event_handler_sync_async_and_errors():
    seen_sync: list[dict] = []
    seen_async: list[dict] = []

    service_sync, adapter_sync = make_service(event_handler=seen_sync.append)
    await service_sync.submit_form("mold_project", {"mold_no": "M-080"},
                                   actor={"id": "u1", "roles": ["R3"]}, request_id="r-sync")
    assert len(seen_sync) == 1 and seen_sync[0] == service_sync.events[0]
    assert seen_sync[0]["request_id"] == "r-sync"

    async def async_handler(event):
        await asyncio.sleep(0)
        seen_async.append(event)

    service_async, adapter_async = make_service(event_handler=async_handler)
    await service_async.submit_form("mold_project", {"mold_no": "M-081"},
                                    actor={"id": "u1", "roles": ["R3"]})
    assert len(seen_async) == 1 and seen_async[0]["name"] == "mold_project.create"

    def broken(event):
        raise RuntimeError("handler down")

    service_broken, adapter_broken = make_service(event_handler=broken)
    result = await service_broken.submit_form("mold_project", {"mold_no": "M-082"},
                                               actor={"id": "u1", "roles": ["R3"]})
    assert result["record"]["mold_no"] == "M-082"
    assert len(service_broken.events) == 1  # event still recorded before handler ran
    assert len(adapter_broken.audit_rows()) == 1

    shared: list[dict] = []
    service_shared, _ = make_service(events=shared)
    await service_shared.submit_form("mold_project", {"mold_no": "M-083"},
                                     actor={"id": "u1", "roles": ["R3"]})
    assert service_shared.events is shared and len(shared) == 1


async def test_table_and_form_resolution():
    # missing entity table mapping -> 404 + denied audit
    service, adapter = make_service()
    with pytest.raises(AppError) as exc:
        await service.submit_form("no_such_entity", {}, actor={"id": "u1", "roles": ["R3"]})
    assert exc.value.code == ErrorCode.NOT_FOUND
    assert exc.value.status_code == 404
    assert exc.value.details == {"entity": "no_such_entity"}
    rows = adapter.audit_rows()
    assert len(rows) == 1
    assert rows[0]["object_type"] == "no_such_entity"
    assert rows[0]["result"] == "denied"
    assert rows[0]["reason"].startswith("NOT_FOUND:")

    # explicit missing form key -> 404
    with pytest.raises(AppError) as exc:
        await service.submit_form("mold_project", {"mold_no": "M-090"},
                                  form_key="does_not_exist", actor={"id": "u1", "roles": ["R3"]})
    assert exc.value.code == ErrorCode.NOT_FOUND
    assert exc.value.status_code == 404
    assert exc.value.details == {"form_key": "does_not_exist"}
    assert adapter.tables.get("tbl_mold", {}) == {}

    # explicit form key found works
    result = await service.submit_form(
        "mold_project", {"mold_no": "M-091"}, form_key="mold_project.create",
        actor={"id": "u1", "roles": ["R3"]},
    )
    assert result["record"]["mold_no"] == "M-091"

    # unique form with matching entity is auto-resolved for submit
    forms = {"custom_form": {
        "key": "custom_form", "entity": "mold_project",
        "fields": [{"key": "mold_no", "type": "string", "required": True}],
    }}
    ent_service, ent_adapter = make_service(forms=forms)
    with pytest.raises(AppError) as exc:
        await ent_service.submit_form("mold_project", {}, actor={"id": "u1"})
    assert exc.value.code == ErrorCode.VALIDATION_ERROR
    assert exc.value.details["errors"] == {"mold_no": "is required"}
    ok = await ent_service.submit_form("mold_project", {"mold_no": "M-092"},
                                       actor={"id": "u1"})
    assert ok["record"]["status"] == "设计中"  # no form roles, no transition needed

    # entities mapping to a TableRef alias (dict with table_ref and str form)
    tables = {
        "tbl_alias": TableRef("tbl_real", "Real", "real"),
        "base_operation_log": AUDIT_ID,
    }
    entity_service, entity_adapter = make_service(
        tables=tables, forms={}, entities={"mold_project": {"table_ref": "tbl_alias"}},
    )
    res = await entity_service.submit_form("mold_project", {"mold_no": "M-093"},
                                           actor={"id": "u1"})
    assert res["record"]["mold_no"] == "M-093"
    assert "M-093" in {r.fields["mold_no"] for r in entity_adapter.tables["tbl_real"].values()}
    assert "tbl_mold" not in entity_adapter.tables
    assert len(entity_adapter.audit_rows()) == 1

    str_entity_service, str_entity_adapter = make_service(
        tables=tables, forms={}, entities={"mold_project": "tbl_alias"},
    )
    await str_entity_service.submit_form("mold_project", {"mold_no": "M-094"},
                                         actor={"id": "u1"})
    assert "M-094" in {r.fields["mold_no"] for r in str_entity_adapter.tables["tbl_real"].values()}

    # action_forms mapping selects the action form
    action_entities = {
        "mold_project": {"table_ref": "tbl_alias", "action_forms": {"submit_design": "custom_submit"}},
    }
    action_forms = {"custom_submit": {
        "key": "custom_submit",
        "fields": [{"key": "design_file", "type": "attachment"}],
        "roles": ["R3"],
    }}
    act_service, act_adapter = make_service(
        tables=tables, forms=action_forms, entities=action_entities,
    )
    rec = await seed(act_adapter, {"mold_no": "M-095", "design_file": design_file(),
                                   "design_complete": True, "status": "设计中",
                                   "record_status": "active"}, table_id="tbl_real")
    with pytest.raises(AppError) as exc:
        await act_service.action("mold_project", rec.id, "submit_design", {"bad": 1},
                                 actor={"roles": ["R3"]})
    assert exc.value.code == ErrorCode.VALIDATION_ERROR
    assert exc.value.details["errors"] == {"bad": "unknown field"}
    ok_act = await act_service.action("mold_project", rec.id, "submit_design",
                                      {"design_file": design_file()}, actor={"roles": ["R3"]})
    assert ok_act["record"]["status"] == "采购中"

    # explicit audit_table_ref works without a base_operation_log mapping
    ref_service, ref_adapter = make_service(
        tables={"mold_project": "tbl_mold"}, forms={}, audit_table_ref=AUDIT_ID,
    )
    await ref_service.submit_form("mold_project", {"mold_no": "M-096"}, actor={"id": "u1"})
    assert len(ref_adapter.audit_rows()) == 1

    # no audit table mapping and no ref -> audit silently skipped
    no_audit_service, no_audit_adapter = make_service(
        tables={"mold_project": "tbl_mold"}, forms={},
    )
    res = await no_audit_service.submit_form("mold_project", {"mold_no": "M-097"},
                                             actor={"id": "u1"})
    assert res["record"]["mold_no"] == "M-097"
    assert "tbl_audit" not in no_audit_adapter.tables
