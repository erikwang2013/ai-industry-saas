from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from app.adapters.base import AdapterContext, QuerySpec
from app.adapters.memory import MemoryAdapter
from app.errors import AppError, ErrorCode
from app.v1.flow.notifications import NotificationService, RETRY_BACKOFF_SECONDS
from app.v1.pack.base_tables import BASE_TABLE_SPECS


async def _setup(**adapter_kwargs):
    adapter = MemoryAdapter(platform="test", **adapter_kwargs)
    ctx = AdapterContext(tenant_id=1, platform="test", request_id="req-test")
    refs = {}
    for spec in BASE_TABLE_SPECS:
        refs[spec.key] = await adapter.create_table(ctx, spec)
    svc = NotificationService(adapter, ctx, refs)
    return adapter, ctx, refs, svc


async def _rows(adapter, ctx, ref):
    page = await adapter.list_records(ctx, ref, QuerySpec(limit=1000))
    return page.items


async def test_render_template_validates_schema_and_renders():
    adapter, ctx, refs, svc = await _setup()
    schema = json.dumps({
        "order_no": {"type": "string", "required": True},
        "customer": {"type": "string", "required": True},
        "amount": {"type": "number", "required": True},
    })
    await adapter.create_record(ctx, refs["base_notification_template"], {
        "template_code": "T_ORDER_DUE", "channel": "card",
        "title_template": "订单 {order_no} 到期",
        "body_template": "客户 {{customer}} 金额 ${amount}",
        "variables_schema": schema, "enabled": True,
    })
    await adapter.create_record(ctx, refs["base_notification_template"], {
        "template_code": "T_ORDER_DUE", "channel": "email",
        "title_template": "Email {order_no}",
        "body_template": "Email body {customer} {amount}",
        "variables_schema": schema, "enabled": True,
    })
    title, body = await svc.render_template(
        "T_ORDER_DUE", {"order_no": "PO-1", "customer": "ACME", "amount": 12.5}
    )
    assert title == "订单 PO-1 到期"
    assert body == "客户 ACME 金额 12.5"
    e_title, _ = await svc.render_template(
        "T_ORDER_DUE", {"order_no": "PO-1", "customer": "ACME", "amount": 12.5},
        channel="email",
    )
    assert e_title == "Email PO-1"

    with pytest.raises(AppError) as missing:
        await svc.render_template("T_ORDER_DUE", {"order_no": "PO-1"})
    assert missing.value.code == ErrorCode.VALIDATION_ERROR
    assert missing.value.status_code == 422
    assert "customer" in missing.value.details["errors"]

    with pytest.raises(AppError) as bad_type:
        await svc.render_template(
            "T_ORDER_DUE", {"order_no": "PO-1", "customer": "ACME", "amount": "abc"}
        )
    assert bad_type.value.code == ErrorCode.VALIDATION_ERROR

    m_title, m_body = svc.render_template(
        {"title_template": "Hi {name}", "body_template": "Bye ${name}",
         "variables_schema": ["name"]},
        {"name": "Bob"},
    )
    assert (m_title, m_body) == ("Hi Bob", "Bye Bob")

    with pytest.raises(AppError) as unknown:
        svc.render_template(
            {"title_template": "{name} {extra}", "variables_schema": ["name"]},
            {"name": "Bob", "extra": "x"},
        )
    assert unknown.value.code == ErrorCode.VALIDATION_ERROR

    with pytest.raises(AppError) as not_found:
        await svc.render_template("MISSING_CODE", {})
    assert not_found.value.code == ErrorCode.NOT_FOUND


async def test_preferences_quiet_hours_mandatory_and_dedupe():
    adapter, ctx, refs, svc = await _setup()
    now = datetime(2026, 3, 10, 23, 0, tzinfo=timezone.utc)
    await adapter.create_record(ctx, refs["base_notification_preference"], {
        "user_id": "u002", "rule_node": "order_due", "subscribed": False,
        "quiet_hours": "22:00-08:00", "preferred_channel": "email",
        "fallback_channel": "sms",
    })
    await adapter.create_record(ctx, refs["base_notification_preference"], {
        "user_id": "u003", "rule_node": "order_due", "subscribed": True,
        "quiet_hours": "22:00-08:00", "preferred_channel": "card",
        "fallback_channel": "inapp",
    })

    res = await svc.resolve_recipients("order_due", ["u003"], object_ref="OBJ-1", now=now)
    assert res["count"] == 1
    recipient = res["recipients"][0]
    assert recipient["quiet_delayed"] is True
    assert recipient["channel"] == "card"
    assert recipient["fallback_channel"] == "inapp"
    assert recipient["scheduled_at"] == "2026-03-11T08:00:00+00:00"
    assert res["records"][0]["dedupe_key"] == "order_due:OBJ-1:2026-03-10:notify"

    dup = await svc.resolve_recipients("order_due", ["u003"], object_ref="OBJ-1", now=now)
    assert dup["count"] == 0
    assert dup["skipped"][0]["reason"] == "duplicate"

    unsub = await svc.resolve_recipients("order_due", ["u002"], object_ref="OBJ-2", now=now)
    assert unsub["count"] == 0
    assert unsub["skipped"][0]["reason"] == "unsubscribed"

    mand = await svc.resolve_recipients(
        "order_due", ["u002"], object_ref="OBJ-2", mandatory=True, now=now
    )
    assert mand["count"] == 1
    mrec = mand["recipients"][0]
    assert mrec["mandatory"] is True
    assert mrec["quiet_delayed"] is False
    assert mrec["channel"] == "email"
    assert mrec["fallback_channel"] == "sms"
    assert mrec["scheduled_at"] == now.isoformat()

    await adapter.create_record(ctx, refs["base_sys_config"], {
        "config_key": "notification.mandatory",
        "value_json": json.dumps(["rule_mandatory"]), "version": 1,
    })
    m2 = await svc.resolve_recipients(
        "rule_mandatory", ["u002"], object_ref="OBJ-3", now=now
    )
    assert m2["count"] == 1
    assert m2["recipients"][0]["mandatory"] is True
    assert m2["recipients"][0]["quiet_delayed"] is False


async def test_dispatch_retry_backoff_fallback_and_dead_letter():
    adapter, ctx, refs, svc = await _setup(fail_on=["send_card"])
    now = datetime(2026, 3, 10, 10, 0, tzinfo=timezone.utc)
    await svc.resolve_recipients(
        "rule1", ["u001"], title="Hi", body="Body", object_ref="O1",
        channel="card", fallback_channel="email", now=now,
    )
    first = await svc.dispatch_due(now=now)
    rows = await _rows(adapter, ctx, refs["base_notification_outbox"])
    primary = [r.fields for r in rows if not r.fields.get("is_fallback")][0]
    fallback = [r.fields for r in rows if r.fields.get("is_fallback")][0]
    assert first["processed"] == 1
    assert first["retried"] == 1
    assert first["fallback"] == 1
    assert first["delivered"] == 1
    assert primary["status"] == "pending"
    assert primary["retry_count"] == 1
    assert primary["alert_flag"] is False
    assert primary["next_retry_at"] == "2026-03-10T10:01:00+00:00"
    assert primary["error"]
    assert fallback["dedupe_key"].endswith(":fallback")
    assert fallback["channel"] == "email"
    assert fallback["status"] == "delivered"
    fallback_payload = json.loads(fallback["payload_json"])
    assert fallback_payload["channel"] == "email"
    assert fallback_payload["fallback_of"] == primary["dedupe_key"]

    mid = await svc.dispatch_due(now=datetime(2026, 3, 10, 10, 0, 30, tzinfo=timezone.utc))
    assert mid["processed"] == 0

    second = await svc.dispatch_due(
        now=datetime(2026, 3, 10, 10, 1, 1, tzinfo=timezone.utc), max_retries=1
    )
    rows = await _rows(adapter, ctx, refs["base_notification_outbox"])
    primary = [r.fields for r in rows if not r.fields.get("is_fallback")][0]
    fallbacks = [r for r in rows if r.fields.get("is_fallback")]
    assert primary["status"] == "failed"
    assert primary["retry_count"] == 2
    assert primary["alert_flag"] is True
    assert len(fallbacks) == 1
    assert second["dead"] == 1


async def test_dispatch_backoff_sequence_max_five_retries_then_dead():
    assert RETRY_BACKOFF_SECONDS == (60, 300, 900, 3600, 14400)
    adapter, ctx, refs, svc = await _setup(fail_on=["send_card"])
    t = datetime(2026, 3, 10, 10, 0, tzinfo=timezone.utc)
    await svc.resolve_recipients(
        "r", ["u001"], title="Hi", body="B", object_ref="O", channel="card", now=t
    )
    for i, seconds in enumerate(RETRY_BACKOFF_SECONDS, start=1):
        result = await svc.dispatch_due(now=t)
        assert result["processed"] == 1
        fields = (await _rows(adapter, ctx, refs["base_notification_outbox"]))[0].fields
        assert fields["status"] == "pending"
        assert fields["retry_count"] == i
        expected_next = t + timedelta(seconds=seconds)
        assert fields["next_retry_at"] == expected_next.isoformat()
        assert fields["alert_flag"] is False
        t = expected_next + timedelta(seconds=1)

    dead = await svc.dispatch_due(now=t)
    fields = (await _rows(adapter, ctx, refs["base_notification_outbox"]))[0].fields
    assert dead["dead"] == 1
    assert fields["status"] == "failed"
    assert fields["retry_count"] == 6
    assert fields["alert_flag"] is True
    assert fields["next_retry_at"] is None

    again = await svc.dispatch_due(now=t + timedelta(days=2))
    assert again["processed"] == 0

    alert = await svc.channel_health_alert(now=t)
    assert alert["count"] >= 1
    assert alert["alerts"][0]["rule_id"] == "channel_health_alert"


async def test_receipt_mark_delivered_read_and_record_receipt():
    adapter, ctx, refs, svc = await _setup()
    now = datetime(2026, 3, 10, 10, 0, tzinfo=timezone.utc)
    res = await svc.resolve_recipients(
        "r", ["u001"], title="Hi", body="B", object_ref="O", channel="card", now=now
    )
    record_id = res["records"][0]["record_id"]
    delivered = await svc.mark_delivered(record_id, {"message_id": "msg-ext-1"}, now=now)
    assert delivered["status"] == "delivered"
    assert delivered["delivered_at"]
    read = await svc.mark_read("msg-ext-1", now=now)
    assert read["read_at"]
    receipt = await svc.record_receipt(record_id, {"clicked": True}, now=now)
    assert "clicked" in receipt["receipt_json"]


async def test_build_daily_digest_merges_pending_only():
    adapter, ctx, refs, svc = await _setup()
    now = datetime(2026, 3, 11, 9, 0, tzinfo=timezone.utc)
    await svc.resolve_recipients(
        "r1", ["u001"], title="A", body="a", object_ref="O1", channel="card", now=now
    )
    await svc.resolve_recipients(
        "r2", ["u001"], title="B", body="b", object_ref="O2", channel="card", now=now
    )
    await svc.resolve_recipients(
        "r3", ["u001"], title="C", body="c", object_ref="O3", channel="card", now=now,
        scheduled_at=now + timedelta(hours=2),
    )
    out = await svc.build_daily_digest(now=now)
    assert out["count"] == 1
    assert out["merged"] == 2
    digest = out["digests"][0]
    assert digest["dedupe_key"] == "digest:u001:2026-03-11"
    assert digest["channel"] == "inapp"
    assert digest["scheduled_at"] == "2026-03-11T08:30:00+00:00"
    payload = json.loads(digest["payload_json"])
    assert payload["count"] == 2
    assert digest["digest_items"] == ["r1:O1:2026-03-11:notify", "r2:O2:2026-03-11:notify"]

    rows = await _rows(adapter, ctx, refs["base_notification_outbox"])
    by_key = {r.fields["dedupe_key"]: r.fields for r in rows}
    assert by_key["r1:O1:2026-03-11:notify"]["status"] == "cancelled"
    assert by_key["r2:O2:2026-03-11:notify"]["status"] == "cancelled"
    assert by_key["r3:O3:2026-03-11:notify"]["status"] == "pending"

    second = await svc.build_daily_digest(now=now)
    assert second["count"] == 0


async def test_escalate_overdue_reminds_and_escalates():
    adapter, ctx, refs, svc = await _setup()
    submitted = datetime(2026, 3, 10, 0, 0, tzinfo=timezone.utc)
    await adapter.create_record(ctx, refs["base_approval_record"], {
        "business_type": "leave", "business_id": "L1", "step_no": 1,
        "approver_id": "u002", "original_approver_id": None, "action": "submit",
        "comment": "", "request_id": "req-1", "related_ids": None,
        "acted_at": submitted.isoformat(), "submitter_id": "u001",
        "title": "Leave", "approval_id": "appr-1",
    })
    first = await svc.escalate_overdue(now=submitted + timedelta(hours=25))
    assert first["reminded_count"] == 1
    assert first["escalated_count"] == 0
    second = await svc.escalate_overdue(now=submitted + timedelta(hours=49))
    assert second["reminded_count"] == 0
    assert second["escalated_count"] == 1
    records = await _rows(adapter, ctx, refs["base_approval_record"])
    actions = [r.fields["action"] for r in records]
    assert actions.count("timeout_remind") == 1
    assert actions.count("timeout_escalate") == 1


async def test_quiet_hours_and_daily_dedupe_use_tenant_timezone():
    from types import SimpleNamespace

    adapter, ctx, refs, svc = await _setup()
    svc.tenant = SimpleNamespace(timezone="Asia/Shanghai")
    await adapter.create_record(ctx, refs["base_notification_preference"], {
        "user_id": "u010", "rule_node": "order_due", "subscribed": True,
        "quiet_hours": "22:00-08:00", "preferred_channel": "card",
    })
    # 02:00 UTC == 10:00 local: outside quiet hours, not delayed.
    morning_utc = datetime(2026, 3, 10, 2, 0, tzinfo=timezone.utc)
    res = await svc.resolve_recipients("order_due", ["u010"], object_ref="OBJ-TZ",
                                       now=morning_utc)
    rec = res["recipients"][0]
    assert rec["quiet_delayed"] is False
    assert rec["scheduled_at"] == morning_utc.isoformat()
    # 15:00 UTC == 23:00 local: inside quiet hours, delayed to 08:00 local = 00:00 UTC next day.
    evening_utc = datetime(2026, 3, 10, 15, 0, tzinfo=timezone.utc)
    res2 = await svc.resolve_recipients("order_due", ["u010"], object_ref="OBJ-TZ2",
                                        now=evening_utc)
    rec2 = res2["recipients"][0]
    assert rec2["quiet_delayed"] is True
    assert rec2["scheduled_at"] == "2026-03-11T00:00:00+00:00"
    # 23:00 UTC is already 07:00 on 2026-03-11 in Asia/Shanghai: dedupe uses the local date.
    late_utc = datetime(2026, 3, 10, 23, 0, tzinfo=timezone.utc)
    res3 = await svc.resolve_recipients("order_due", ["u010"], object_ref="OBJ-TZ3",
                                        now=late_utc, mandatory=True)
    assert res3["records"][0]["dedupe_key"] == "order_due:OBJ-TZ3:2026-03-11:notify"
