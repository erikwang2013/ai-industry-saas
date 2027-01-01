from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from app.adapters.base import AdapterContext, CallbackEvent, QuerySpec, TableSpec
from app.adapters.memory import MemoryAdapter
from app.errors import AppError, ErrorCode
from app.v1.flow.automation import (
    AutomationEngine,
    DefinitionRecordService,
    assign_trigger_owner,
    decide_trigger_owner,
    normalize_definitions,
    resolve_callback_route,
)
from app.v1.pack.base_tables import BASE_TABLE_SPECS


async def _env(**adapter_kwargs):
    adapter = MemoryAdapter(platform="test", **adapter_kwargs)
    ctx = AdapterContext(tenant_id=1, platform="test", request_id="req-auto")
    refs = {}
    for spec in BASE_TABLE_SPECS:
        refs[spec.key] = await adapter.create_table(ctx, spec)
    refs["order"] = await adapter.create_table(
        ctx, TableSpec(key="order", name="order", label="订单", fields=[])
    )
    return adapter, ctx, refs


def test_trigger_owner_decide_assign_and_conflicts():
    native = {"automation.native": "native"}
    rule = {"key": "r1", "capabilities": ["automation.native"]}
    assert decide_trigger_owner(rule, native) == "platform"
    assert decide_trigger_owner(rule, {"automation.native": "none"}) == "service"
    assert decide_trigger_owner({"key": "r", "trigger_owner": "platform"}, native) == "platform"
    assert decide_trigger_owner(
        {"key": "r", "trigger_owner": "platform"}, native,
        {"fallback_reason": "automation api unsupported"},
    ) == "service"
    assert decide_trigger_owner({"key": "r"}, None) == "service"

    assigned = assign_trigger_owner({"key": "r", "capabilities": ["automation.native"]}, native)
    assert assigned["trigger_owner"] == "platform"
    assigned_service = assign_trigger_owner(
        {"key": "r2", "capabilities": ["automation.native"]}, {"automation.native": "none"}
    )
    assert assigned_service["trigger_owner"] == "service"

    with pytest.raises(AppError) as conflict:
        decide_trigger_owner(
            {"key": "r", "trigger_owner": "platform",
             "config": {"trigger_owner": "service"}}, native,
        )
    assert conflict.value.code == ErrorCode.VALIDATION_ERROR
    with pytest.raises(AppError) as plural:
        decide_trigger_owner(
            {"key": "r", "trigger_owners": ["platform", "service"]}, native,
        )
    assert plural.value.code == ErrorCode.VALIDATION_ERROR
    with pytest.raises(AppError) as bad:
        decide_trigger_owner({"key": "r", "trigger_owner": "both"}, native)
    assert bad.value.code == ErrorCode.VALIDATION_ERROR


def test_normalize_definitions_and_callback_route_kinds():
    defs = normalize_definitions({"automations": [{
        "code": "A1", "trigger_owner": "platform",
        "body_json": {"trigger": {"type": "event", "event": "order.created"}, "actions": []},
    }]})
    assert len(defs) == 1
    assert defs[0]["key"] == "A1"
    assert defs[0]["trigger_owner"] == "platform"

    assert resolve_callback_route({"event_type": "form.submit"})["kind"] == "form_submit"
    assert resolve_callback_route({"event_type": "card.action"})["kind"] == "card_action"
    approval_route = resolve_callback_route({
        "event_type": "approval.callback",
        "payload": {"business_type": "order", "business_id": "O1", "action": "approve"},
    })
    assert approval_route["kind"] == "approval_callback"
    assert approval_route["business_type"] == "order"
    assert resolve_callback_route({"event_type": "message.receipt"})["kind"] == "message_receipt"
    assert resolve_callback_route({"event_type": "contact.change"})["kind"] == "directory_change"
    assert resolve_callback_route({"event_type": "order.created"})["kind"] == "automation_event"


async def test_event_owner_exclusivity_dedupe_and_no_double_trigger():
    adapter, ctx, refs = await _env()
    calls: list[tuple] = []

    async def executor(action, context):
        calls.append((action["type"], context["object_id"], context["rule_key"]))
        return {"ok": True}

    defs = [
        {"key": "P1", "trigger_owner": "platform",
         "trigger": {"type": "event", "event": "order.created"},
         "actions": [{"type": "notify"}]},
        {"key": "S1", "trigger_owner": "service",
         "trigger": {"type": "event", "event": "order.created"},
         "actions": [{"type": "create_record", "entity": "order"}]},
        {"key": "S2", "trigger_owner": "service",
         "trigger": {"type": "event", "event": "order.created"},
         "actions": [{"type": "create_record", "entity": "order"}]},
    ]
    engine = AutomationEngine(action_executor=executor, table_refs=refs)
    event = CallbackEvent(
        event_id="evt-1", event_type="order.created",
        payload={"entity": "order", "action": "created", "record_id": "R1",
                 "date": "2026-03-10", "order_no": "ORD-1"},
    )
    first = await engine.handle_event(
        event, tenant={"id": 1}, definitions=defs, adapter=adapter, ctx=ctx
    )
    assert first["matched"] == 2
    assert first["executed"] == 2
    assert first["skipped_platform"] == 1
    assert first["dead"] == 0
    assert len(calls) == 2
    assert {c[2] for c in calls} == {"S1", "S2"}

    second = await engine.handle_event(
        event, tenant={"id": 1}, definitions=defs, adapter=adapter, ctx=ctx
    )
    assert second["matched"] == 2
    assert second["executed"] == 0
    assert second["duplicates"] == 2
    assert len(calls) == 2

    event2 = CallbackEvent(
        event_id="evt-2", event_type="order.created",
        payload={"entity": "order", "action": "created", "record_id": "R1",
                 "date": "2026-03-11"},
    )
    third = await engine.handle_event(
        event2, tenant={"id": 1}, definitions=defs, adapter=adapter, ctx=ctx
    )
    assert third["executed"] == 2
    assert len(calls) == 4


async def test_event_action_retries_then_succeeds_and_dead_letters():
    adapter, ctx, refs = await _env()
    attempts: list[str] = []

    async def flaky(action, context):
        attempts.append(context["rule_key"])
        if len(attempts) < 3:
            raise RuntimeError("temporary")
        return {"ok": True, "done": True}

    engine = AutomationEngine(action_executor=flaky, max_retries=3, table_refs=refs)
    defs = [{"key": "OK1", "trigger_owner": "service",
             "trigger": {"type": "event", "event": "order.created"},
             "actions": [{"type": "notify"}]}]
    ok = await engine.handle_event(
        {"event_type": "order.created", "record_id": "R1", "date": "2026-03-10"},
        tenant=1, definitions=defs, adapter=adapter, ctx=ctx,
    )
    assert ok["executed"] == 1
    assert ok["results"][0]["attempts"] == 3
    assert len(attempts) == 3

    fail_attempts: list[str] = []

    async def failing(action, context):
        fail_attempts.append(context["rule_key"])
        raise RuntimeError("boom")

    engine2 = AutomationEngine(action_executor=failing, max_retries=3, table_refs=refs)
    defs_dead = [{"key": "F1", "trigger_owner": "service",
                  "trigger": {"type": "event", "event": "order.created"},
                  "actions": [{"type": "update_record", "entity": "order",
                               "fields": {"status": "x"}}]}]
    event = {"event_type": "order.created", "entity": "order",
             "record_id": "R9", "date": "2026-03-10"}
    dead = await engine2.handle_event(
        event, tenant={"id": 1}, definitions=defs_dead, adapter=adapter, ctx=ctx
    )
    assert len(fail_attempts) == 3
    assert dead["dead"] == 1
    assert dead["failed"] == 1
    assert dead["errors"] == 1
    assert dead["executed"] == 0
    entry = dead["results"][0]
    assert entry["status"] == "dead"
    assert entry["alert_flag"] is True
    assert entry["attempts"] == 3
    assert "boom" in entry["error"]
    run = engine2.runs[entry["dedupe_key"]]
    assert run["status"] == "dead"
    assert run["alert_flag"] is True

    outbox = await adapter.list_records(
        ctx, refs["base_notification_outbox"], QuerySpec(limit=100)
    )
    assert any(r.fields.get("rule_id") == "automation_dead_letter" for r in outbox.items)

    again = await engine2.handle_event(
        event, tenant={"id": 1}, definitions=defs_dead, adapter=adapter, ctx=ctx
    )
    assert len(fail_attempts) == 3
    assert again["duplicates"] == 1


async def test_builtin_actions_create_update_transition_notify_and_ai_field():
    adapter, ctx, refs = await _env()
    engine = AutomationEngine(table_refs=refs)
    now = datetime(2026, 3, 10, 12, 0, tzinfo=timezone.utc)
    defs = [
        {"key": "CREATE", "trigger_owner": "service",
         "trigger": {"type": "event", "event": "order.created"},
         "actions": [{"type": "create_record", "entity": "order",
                      "fields": {"order_no": "$event.order_no", "created_at": "$now",
                                 "record_ref": "$event.record_id"}}]},
        {"key": "UPDATE", "trigger_owner": "service",
         "trigger": {"type": "event", "event": "order.updated"},
         "actions": [{"type": "update_record", "entity": "order",
                      "record_id": "$event.record_id", "fields": {"note": "$event.note"}}]},
        {"key": "TRANS", "trigger_owner": "service",
         "trigger": {"type": "event", "event": "order.submitted"},
         "actions": [{"type": "transition_state", "entity": "order",
                      "record_id": "$event.record_id", "action": "submit_design",
                      "to": "approved"}]},
        {"key": "AI", "trigger_owner": "service",
         "trigger": {"type": "event", "event": "order.scored"},
         "actions": [{"type": "update_ai_field", "entity": "order",
                      "record_id": "$event.record_id",
                      "fields": {"ai_level": "$event.level"}}]},
        {"key": "NOTIFY", "trigger_owner": "service",
         "trigger": {"type": "event", "event": "order.notified"},
         "actions": [{"type": "notify", "recipients": ["operator"],
                      "title": "订单 {order_no} 已创建", "body": "单号 {order_no}",
                      "channel": "card", "fallback_channel": "inapp"}]},
    ]
    created = await engine.handle_event(
        {"event_type": "order.created", "event_id": "e1", "record_id": "R1",
         "date": "2026-03-10", "order_no": "ORD-1"},
        tenant={"id": 1}, definitions=defs, adapter=adapter, ctx=ctx, now=now,
    )
    assert created["executed"] == 1
    page = await adapter.list_records(ctx, refs["order"], QuerySpec(limit=10))
    assert len(page.items) == 1
    record = page.items[0]
    assert record.fields["order_no"] == "ORD-1"
    assert record.fields["created_at"] == now.isoformat()
    assert record.fields["record_ref"] == "R1"
    rid = record.id

    updated = await engine.handle_event(
        {"event_type": "order.updated", "event_id": "e2", "record_id": rid,
         "date": "2026-03-10", "note": "hello"},
        tenant={"id": 1}, definitions=defs, adapter=adapter, ctx=ctx,
    )
    assert updated["executed"] == 1
    assert (await adapter.get_record(ctx, refs["order"], rid)).fields["note"] == "hello"

    transitioned = await engine.handle_event(
        {"event_type": "order.submitted", "event_id": "e3", "record_id": rid,
         "date": "2026-03-10"},
        tenant={"id": 1}, definitions=defs, adapter=adapter, ctx=ctx,
    )
    assert transitioned["executed"] == 1
    assert (await adapter.get_record(ctx, refs["order"], rid)).fields["status"] == "approved"

    scored = await engine.handle_event(
        {"event_type": "order.scored", "event_id": "e4", "record_id": rid,
         "date": "2026-03-10", "level": "A"},
        tenant={"id": 1}, definitions=defs, adapter=adapter, ctx=ctx,
    )
    assert scored["executed"] == 1
    assert (await adapter.get_record(ctx, refs["order"], rid)).fields["ai_level"] == "A"

    notified = await engine.handle_event(
        {"event_type": "order.notified", "event_id": "e5", "record_id": "ORD-1",
         "date": "2026-03-10", "order_no": "ORD-1"},
        tenant={"id": 1}, definitions=defs, adapter=adapter, ctx=ctx, now=now,
    )
    assert notified["executed"] == 1
    outbox = await adapter.list_records(
        ctx, refs["base_notification_outbox"], QuerySpec(limit=100)
    )
    assert len(outbox.items) == 1
    assert outbox.items[0].fields["recipient_id"] == "u002"
    payload = json.loads(outbox.items[0].fields["payload_json"])
    assert payload["title"] == "订单 ORD-1 已创建"
    assert payload["body"] == "单号 ORD-1"


async def test_scan_due_purchase_due_cursor_interval_and_platform_skip():
    adapter, ctx, refs = await _env()
    now = datetime(2026, 3, 10, 8, 0, tzinfo=timezone.utc)
    await adapter.create_record(ctx, refs["order"], {
        "order_no": "DUE", "expected_date": "2026-03-12", "status": "open",
    })
    await adapter.create_record(ctx, refs["order"], {
        "order_no": "FAR", "expected_date": "2026-03-30", "status": "open",
    })
    await adapter.create_record(ctx, refs["order"], {
        "order_no": "DONE", "expected_date": "2026-03-11", "status": "done",
    })
    calls: list[str] = []

    async def executor(action, context):
        calls.append(context["object_id"])
        return {"ok": True}

    defs = [
        {"key": "SCAN-P", "trigger_owner": "service",
         "trigger": {"type": "schedule", "scan_type": "purchase_due",
                     "entity": "order", "cron": "*/5 * * * *"},
         "actions": [{"type": "notify"}]},
        {"key": "PLAT", "trigger_owner": "platform",
         "trigger": {"type": "schedule", "scan_type": "purchase_due",
                     "entity": "order", "cron": "*/5 * * * *"},
         "actions": [{"type": "notify"}]},
    ]
    engine = AutomationEngine(action_executor=executor, table_refs=refs)
    first = await engine.scan_due(
        tenant={"id": 1}, definitions=defs, adapter=adapter, ctx=ctx, now=now
    )
    assert first["executed"] == 1
    assert first["skipped"] == 1
    assert first["errors"] == 0
    assert len(calls) == 1
    assert "SCAN-P" in first["cursor"]
    assert any(r.get("reason") == "platform_owned" for r in first["results"])

    # same due object on same date is deduped on later scan
    second = await engine.scan_due(
        tenant={"id": 1}, definitions=defs, adapter=adapter, ctx=ctx,
        now=now + timedelta(minutes=5), cursor=first["cursor"],
    )
    assert second["executed"] == 0
    assert second["errors"] == 0
    assert len(calls) == 1
    assert any(r.get("reason") == "duplicate" for r in second["results"])

    # interval-based rule: cursor blocks rerun inside interval
    defs_interval = [{
        "key": "SCAN-I", "trigger_owner": "service",
        "trigger": {"type": "schedule", "scan_type": "task_overdue",
                    "entity": "order", "interval_minutes": 10},
        "actions": [{"type": "notify"}],
    }]
    await adapter.create_record(ctx, refs["order"], {
        "order_no": "LATE", "due_date": "2026-03-09", "status": "open",
    })
    calls2: list[str] = []

    async def executor2(action, context):
        calls2.append(context["object_id"])
        return {"ok": True}

    engine3 = AutomationEngine(action_executor=executor2, table_refs=refs)
    i1 = await engine3.scan_due(
        tenant={"id": 1}, definitions=defs_interval, adapter=adapter, ctx=ctx, now=now
    )
    assert i1["executed"] == 1
    assert i1["cursor"]["SCAN-I"] == now.isoformat()
    engine4 = AutomationEngine(action_executor=executor2, table_refs=refs)
    i2 = await engine4.scan_due(
        tenant={"id": 1}, definitions=defs_interval, adapter=adapter, ctx=ctx,
        now=now + timedelta(minutes=5), cursor=i1["cursor"],
    )
    assert i2["executed"] == 0
    assert i2["skipped"] == 1
    assert any(r.get("reason") == "interval_not_elapsed" for r in i2["results"])

    # next day executes a fresh due object run
    engine5 = AutomationEngine(action_executor=executor2, table_refs=refs)
    i3 = await engine5.scan_due(
        tenant={"id": 1}, definitions=defs_interval, adapter=adapter, ctx=ctx,
        now=now + timedelta(days=1), cursor=i1["cursor"],
    )
    assert i3["executed"] == 1
    assert len(calls2) == 2


async def test_scan_due_approval_timeout_delegation_and_action_failure_counters():
    adapter, ctx, refs = await _env()

    class FakeApproval:
        def __init__(self):
            self.called = []

        async def check_timeout(self, now):
            self.called.append(now)
            return {"reminded": [{"business_id": "L1"}], "escalated": []}

    fake = FakeApproval()
    engine = AutomationEngine(approval_service=fake)
    now = datetime(2026, 3, 10, 8, 0, tzinfo=timezone.utc)
    defs = [{"key": "APPR", "trigger_owner": "service",
             "trigger": {"type": "schedule", "scan_type": "approval_timeout",
                         "cron": "* * * * *"},
             "actions": [{"type": "notify"}]}]
    res = await engine.scan_due(
        tenant=1, definitions=defs, adapter=adapter, ctx=ctx, now=now
    )
    assert fake.called
    assert res["executed"] == 1
    assert res["errors"] == 0
    assert res["results"][0]["scan_type"] == "approval_timeout"

    await adapter.create_record(ctx, refs["order"], {
        "order_no": "FAIL", "expected_date": "2026-03-10", "status": "open",
    })
    attempts: list[int] = []

    async def failing(action, context):
        attempts.append(1)
        raise RuntimeError("scan boom")

    engine2 = AutomationEngine(action_executor=failing, max_retries=2, table_refs=refs)
    defs2 = [{"key": "SCAN-F", "trigger_owner": "service",
              "trigger": {"type": "schedule", "scan_type": "purchase_due",
                          "entity": "order", "interval_minutes": 1},
              "actions": [{"type": "notify"}]}]
    failed = await engine2.scan_due(
        tenant={"id": 1}, definitions=defs2, adapter=adapter, ctx=ctx, now=now
    )
    assert len(attempts) == 2
    assert failed["executed"] == 0
    assert failed["errors"] == 1
    entry = failed["results"][0]
    assert entry["status"] == "dead"
    assert entry["alert_flag"] is True
    assert "scan boom" in entry["error"]


async def test_failed_action_compensates_prior_record_writes():
    adapter, ctx, refs = await _env()
    original = await adapter.create_record(ctx, refs["order"], {
        "order_no": "SAGA-1", "note": "orig", "status": "open",
    })
    engine = AutomationEngine(table_refs=refs, max_retries=1)
    defs = [{"key": "SAGA", "trigger_owner": "service",
             "trigger": {"type": "event", "event": "order.saga"},
             "actions": [
                 {"type": "update_record", "entity": "order",
                  "record_id": "$event.record_id", "fields": {"note": "changed"}},
                 {"type": "transition_state", "entity": "order",
                  "record_id": "$event.record_id", "action": "go", "to": "shipped"},
                 {"type": "update_record", "entity": "no_such_entity",
                  "record_id": "$event.record_id", "fields": {"note": "never"}},
             ]}]
    res = await engine.handle_event(
        {"event_type": "order.saga", "event_id": "s1", "record_id": original.id,
         "date": "2026-03-10"},
        tenant={"id": 1}, definitions=defs, adapter=adapter, ctx=ctx,
    )
    assert res["dead"] == 1
    actions = res["results"][0]["actions"]
    assert [a.get("status") for a in actions if a.get("type") == "compensation"] == [
        "reverted", "reverted",
    ]
    record = await adapter.get_record(ctx, refs["order"], original.id)
    assert record.fields["note"] == "orig"
    assert record.fields["status"] == "open"

    # A created record is deleted again when a later action in the chain fails.
    defs2 = [{"key": "SAGA2", "trigger_owner": "service",
              "trigger": {"type": "event", "event": "order.saga2"},
              "actions": [
                  {"type": "create_record", "entity": "order",
                   "fields": {"order_no": "$event.order_no", "status": "open"}},
                  {"type": "update_record", "entity": "no_such_entity",
                   "record_id": "$event.record_id", "fields": {"note": "never"}},
              ]}]
    res2 = await engine.handle_event(
        {"event_type": "order.saga2", "event_id": "s2", "record_id": "R-NEW",
         "date": "2026-03-10", "order_no": "SAGA-NEW"},
        tenant={"id": 1}, definitions=defs2, adapter=adapter, ctx=ctx,
    )
    assert res2["dead"] == 1
    page = await adapter.list_records(ctx, refs["order"], QuerySpec(limit=10))
    assert [item.id for item in page.items] == [original.id]


def test_cron_match_fails_closed_and_uses_standard_dom_dow_or():
    from datetime import datetime, timezone

    from app.v1.flow.automation import AutomationEngine

    dt = datetime(2026, 3, 10, 9, 30, tzinfo=timezone.utc)  # Tuesday
    assert AutomationEngine._cron_matches("0 9 * * *", dt) is False
    assert AutomationEngine._cron_matches("30 9 * * *", dt) is True
    assert AutomationEngine._cron_matches("*/15 * * * *", dt) is True
    # Malformed or unsupported syntax must never mean "always due".
    assert AutomationEngine._cron_matches("0 30 9 * * ?", dt) is False
    assert AutomationEngine._cron_matches("30 9 * * MON-FRI", dt) is False
    assert AutomationEngine._cron_matches("not a cron", dt) is False
    # Standard cron: when both dom and dow are restricted, either may match.
    assert AutomationEngine._cron_matches("30 9 10 * 1", dt) is True   # dom=10 matches
    assert AutomationEngine._cron_matches("30 9 11 * 2", dt) is True   # dow=2 (Tue) matches
    assert AutomationEngine._cron_matches("30 9 11 * 1", dt) is False


async def test_create_record_with_definition_service_does_not_update_trigger_or_delete_it():
    from types import SimpleNamespace

    adapter, ctx, refs = await _env()
    original = await adapter.create_record(ctx, refs["order"], {
        "order_no": "ORIG-1", "note": "keep", "status": "open",
    })
    definitions = {
        "entities": [{"key": "order", "fields": [
            {"key": "order_no"}, {"key": "note"}, {"key": "status"},
        ]}],
        "forms": [{"key": "order", "entity": "order", "roles": [],
                   "fields": ["order_no", "note", "status"]}],
    }
    tenant = SimpleNamespace(id=1, status="active")
    binding = SimpleNamespace(pack_id="TEST", pack_version="1.0.0", binding_status="active")
    record_service = DefinitionRecordService(
        adapter, ctx, tenant, binding, definitions, refs, db=None,
    )
    engine = AutomationEngine(table_refs=refs, record_service=record_service, max_retries=1)
    defs = [{"key": "CREATE-ONLY", "trigger_owner": "service",
             "trigger": {"type": "event", "event": "order.created"},
             "actions": [
                 {"type": "create_record", "entity": "order",
                  "fields": {"order_no": "NEW-1", "note": "created"}},
             ]}]
    res = await engine.handle_event(
        {"event_type": "order.created", "event_id": "c1", "record_id": original.id,
         "date": "2026-03-10"},
        tenant={"id": 1}, definitions=defs, adapter=adapter, ctx=ctx,
    )
    assert res["executed"] == 1
    page = await adapter.list_records(ctx, refs["order"], QuerySpec(limit=20))
    assert len(page.items) == 2
    untouched = await adapter.get_record(ctx, refs["order"], original.id)
    assert untouched.fields["order_no"] == "ORIG-1" and untouched.fields["note"] == "keep"

    # Failing second action must remove the newly created record, never the trigger record.
    defs_fail = [{"key": "CREATE-FAIL", "trigger_owner": "service",
                  "trigger": {"type": "event", "event": "order.created2"},
                  "actions": [
                      {"type": "create_record", "entity": "order",
                       "fields": {"order_no": "NEW-2", "note": "temp"}},
                      {"type": "update_record", "entity": "no_such_entity",
                       "fields": {"note": "never"}},
                  ]}]
    res2 = await engine.handle_event(
        {"event_type": "order.created2", "event_id": "c2", "record_id": original.id,
         "date": "2026-03-10"},
        tenant={"id": 1}, definitions=defs_fail, adapter=adapter, ctx=ctx,
    )
    assert res2["dead"] == 1
    page = await adapter.list_records(ctx, refs["order"], QuerySpec(limit=20))
    assert sorted(item.fields.get("order_no") for item in page.items) == ["NEW-1", "ORIG-1"]
    assert (await adapter.get_record(ctx, refs["order"], original.id)).fields["order_no"] == "ORIG-1"
