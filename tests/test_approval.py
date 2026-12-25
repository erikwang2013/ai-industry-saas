from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from app.adapters.base import AdapterContext, ApprovalRef, QuerySpec, TableSpec
from app.adapters.memory import DEFAULT_USERS, MemoryAdapter
from app.errors import AppError, ErrorCode
from app.v1.flow.approval import ApprovalService
from app.v1.pack.base_tables import BASE_TABLE_SPECS

ROUTE = {
    "routes": [
        {"when": {"field": "amount", "op": "gte", "value": 10000}, "approver": "u001",
         "remind_hours": 12, "escalate_hours": 24},
        {"when": {"field": "category", "op": "eq", "value": "it"}, "role": ["operator"]},
    ],
    "default": {
        "role": "inspector", "fallback_approver": "u001",
        "remind_hours": 24, "escalate_hours": 48, "escalate_to": "u001",
        "transfer_rules": {"allowed_roles": ["operator", "inspector", "tenant_admin"]},
    },
}


async def _setup(adapter=None, *, platform="test"):
    if adapter is None:
        users = list(DEFAULT_USERS) + [
            {"user_id": "u004", "name": "离职", "email": "gone@example.com",
             "roles": ["operator"], "status": "inactive"},
        ]
        adapter = MemoryAdapter(platform=platform, users=users)
    ctx = AdapterContext(tenant_id=1, platform=platform, request_id="req-test")
    refs = {}
    for spec in BASE_TABLE_SPECS:
        refs[spec.key] = await adapter.create_table(ctx, spec)
    refs["business_purchase_order"] = await adapter.create_table(
        ctx, TableSpec(key="purchase_order", name="purchase_order", label="采购单", fields=[])
    )
    svc = ApprovalService(adapter, ctx, refs)
    return adapter, ctx, refs, svc


async def _set_route(adapter, ctx, refs, business_type, config):
    await adapter.create_record(ctx, refs["base_sys_config"], {
        "config_key": f"approval.route.{business_type}",
        "value_json": json.dumps(config), "version": 1,
    })


async def _rows(adapter, ctx, ref):
    page = await adapter.list_records(ctx, ref, QuerySpec(limit=1000))
    return [r.fields for r in page.items]


async def test_resolve_route_branches_role_and_no_route_error():
    adapter, ctx, refs, svc = await _setup()
    await _set_route(adapter, ctx, refs, "purchase_order", ROUTE)

    r_high = await svc.resolve_route("purchase_order", {"amount": 20000})
    assert r_high["approver"] == "u001"
    assert r_high["remind_hours"] == 12
    assert r_high["escalate_hours"] == 24

    r_it = await svc.resolve_route("purchase_order", {"amount": 100, "category": "it"})
    assert r_it["approver"] == "u002"
    assert r_it["role"] == ["operator"]

    r_default = await svc.resolve_route("purchase_order", {"amount": 100})
    assert r_default["approver"] == "u003"
    assert r_default["remind_hours"] == 24
    assert r_default["escalate_hours"] == 48

    with pytest.raises(AppError) as missing:
        await svc.resolve_route("unknown_type", {})
    assert missing.value.code == ErrorCode.VALIDATION_ERROR
    assert missing.value.status_code == 422


async def test_submit_records_b11_updates_business_and_notifies():
    adapter, ctx, refs, svc = await _setup()
    await _set_route(adapter, ctx, refs, "purchase_order", ROUTE)
    biz = await adapter.create_record(ctx, refs["business_purchase_order"], {
        "code": "PO-1", "status": "open",
    })
    now = datetime(2026, 3, 10, 9, 0, tzinfo=timezone.utc)
    result = await svc.submit(
        "purchase_order", biz.id, "u001", context={"amount": 500},
        title="采购申请 PO-1", fields={"amount": 500}, now=now,
    )
    assert result["status"] == "pending"
    assert result["approver"] == "u003"
    assert result["hosted"] is False
    assert result["approval_id"].startswith("appr_")
    assets = await adapter.inspect_assets(ctx)
    assert result["approval_id"] in assets["approvals"]

    b11 = await _rows(adapter, ctx, refs["base_approval_record"])
    assert len(b11) == 1
    assert b11[0]["action"] == "submit"
    assert b11[0]["submitter_id"] == "u001"
    assert b11[0]["approver_id"] == "u003"
    assert b11[0]["approval_id"] == result["approval_id"]

    business = await adapter.get_record(ctx, refs["business_purchase_order"], biz.id)
    assert business.fields["approval_status"] == "pending"
    assert business.fields["approver_id"] == "u003"
    assert business.fields["approval_id"] == result["approval_id"]

    outbox = await _rows(adapter, ctx, refs["base_notification_outbox"])
    assert any(o["rule_id"] == "approval_submit" and o["recipient_id"] == "u003" for o in outbox)


async def test_submit_self_approval_fallback_and_hosted_mode():
    adapter, ctx, refs, svc = await _setup()
    await _set_route(adapter, ctx, refs, "leave", {"approver": "u001"})
    with pytest.raises(AppError) as self_err:
        await svc.submit("leave", "L1", "u001")
    assert self_err.value.code == ErrorCode.SELF_APPROVAL_FORBIDDEN
    assert self_err.value.status_code == 422

    await _set_route(adapter, ctx, refs, "leave2", {
        "approver": "u001", "fallback_approver": "u002",
    })
    ok = await svc.submit("leave2", "L2", "u001")
    assert ok["approver"] == "u002"

    failing = MemoryAdapter(platform="test", fail_on=["create_approval"])
    adapter2, ctx2, refs2, svc2 = await _setup(failing)
    await _set_route(adapter2, ctx2, refs2, "purchase_order", ROUTE)
    hosted = await svc2.submit("purchase_order", "PO-H", "u001", context={"amount": 1})
    assert hosted["hosted"] is True
    assert hosted["approval_id"].startswith("hosted-")
    assert hosted["platform_error"]
    assert len(await _rows(adapter2, ctx2, refs2["base_approval_record"])) == 1


async def test_actions_validation_and_self_approval_on_callback():
    adapter, ctx, refs, svc = await _setup()
    await _set_route(adapter, ctx, refs, "purchase_order", ROUTE)
    await svc.submit("purchase_order", "PO-1", "u001", context={"amount": 1})

    with pytest.raises(AppError) as wrong:
        await svc.handle_action("approve", "u002", business_type="purchase_order",
                                business_id="PO-1")
    assert wrong.value.code == ErrorCode.FORBIDDEN
    assert wrong.value.status_code == 403

    with pytest.raises(AppError) as self_err:
        await svc.handle_action("approve", "u001", business_type="purchase_order",
                                business_id="PO-1")
    assert self_err.value.code == ErrorCode.SELF_APPROVAL_FORBIDDEN
    assert self_err.value.status_code == 422

    with pytest.raises(AppError) as no_comment:
        await svc.handle_action("reject", "u003", "", business_type="purchase_order",
                                business_id="PO-1")
    assert no_comment.value.code == ErrorCode.VALIDATION_ERROR
    assert no_comment.value.status_code == 422

    with pytest.raises(AppError) as not_found:
        await svc.handle_action("approve", "u002", business_type="purchase_order",
                                business_id="MISSING")
    assert not_found.value.code == ErrorCode.NOT_FOUND
    assert not_found.value.status_code == 404

    with pytest.raises(AppError) as bad_action:
        await svc.handle_action("destroy", "u002", business_type="purchase_order",
                                business_id="PO-1")
    assert bad_action.value.code == ErrorCode.VALIDATION_ERROR


async def test_reject_comment_duplicate_terminal_and_conflict():
    adapter, ctx, refs, svc = await _setup()
    await _set_route(adapter, ctx, refs, "purchase_order", ROUTE)
    now = datetime(2026, 3, 10, 10, 0, tzinfo=timezone.utc)
    await svc.submit("purchase_order", "PO-R", "u001", context={"amount": 1}, now=now)

    rejected = await svc.handle_action(
        "reject", "u003", "资料不全", business_type="purchase_order",
        business_id="PO-R", now=now + timedelta(minutes=5),
    )
    assert rejected["status"] == "rejected"
    assert rejected["terminal"] is True
    assert rejected["idempotent"] is False
    assert rejected["decided_by"] == "u003"
    assert rejected["comment"] == "资料不全"

    duplicate = await svc.handle_action(
        "reject", "u003", "资料不全", business_type="purchase_order",
        business_id="PO-R", now=now + timedelta(minutes=6),
    )
    assert duplicate["status"] == "rejected"
    assert duplicate["terminal"] is True
    assert duplicate["idempotent"] is True
    assert duplicate["duplicate"] is True
    assert duplicate["record_id"] == rejected["record_id"]

    with pytest.raises(AppError) as conflict:
        await svc.handle_action("approve", "u003", business_type="purchase_order",
                                business_id="PO-R")
    assert conflict.value.code == ErrorCode.CONFLICT
    assert conflict.value.status_code == 409

    history = await svc.get_history("purchase_order", "PO-R")
    assert [h["action"] for h in history] == ["submit", "reject"]
    state = await svc.get_state("purchase_order", "PO-R")
    assert state["status"] == "rejected"
    assert state["terminal"] is True


async def test_approve_idempotent_and_transfer_rules():
    adapter, ctx, refs, svc = await _setup()
    await _set_route(adapter, ctx, refs, "purchase_order", ROUTE)
    now = datetime(2026, 3, 10, 10, 0, tzinfo=timezone.utc)
    await svc.submit("purchase_order", "PO-A", "u001", context={"amount": 1}, now=now)
    approved = await svc.handle_action(
        "approve", "u003", "ok", business_type="purchase_order",
        business_id="PO-A", now=now + timedelta(minutes=1),
    )
    assert approved["status"] == "approved"
    assert approved["terminal"] is True
    again = await svc.handle_action(
        "approve", "u003", "ok", business_type="purchase_order", business_id="PO-A",
    )
    assert again["idempotent"] is True
    assert again["status"] == "approved"

    # transfer: current approver u003 -> u002
    await svc.submit("purchase_order", "PO-T", "u001", context={"amount": 1}, now=now)
    transferred = await svc.handle_action(
        "transfer", "u003", "代班", business_type="purchase_order", business_id="PO-T",
        transfer_to="u002", now=now + timedelta(minutes=2),
    )
    assert transferred["status"] == "pending"
    assert transferred["current_approver"] == "u002"
    assert transferred["previous_approver"] == "u003"
    state = await svc.get_state("purchase_order", "PO-T")
    assert state["approver_id"] == "u002"
    history = await svc.get_history("purchase_order", "PO-T")
    assert history[-1]["action"] == "transfer"
    assert history[-1]["approver_id"] == "u002"
    assert history[-1]["original_approver_id"] == "u003"

    with pytest.raises(AppError) as old_approver:
        await svc.handle_action("approve", "u003", business_type="purchase_order",
                                business_id="PO-T")
    assert old_approver.value.code == ErrorCode.FORBIDDEN

    # transfer validation failures
    await svc.submit("purchase_order", "PO-T2", "u001", context={"amount": 1}, now=now)
    with pytest.raises(AppError) as missing_target:
        await svc.handle_action("transfer", "u003", business_type="purchase_order",
                                business_id="PO-T2")
    assert missing_target.value.code == ErrorCode.VALIDATION_ERROR
    with pytest.raises(AppError) as to_submitter:
        await svc.handle_action("transfer", "u003", business_type="purchase_order",
                                business_id="PO-T2", transfer_to="u001")
    assert to_submitter.value.code == ErrorCode.SELF_APPROVAL_FORBIDDEN
    with pytest.raises(AppError) as inactive:
        await svc.handle_action("transfer", "u003", business_type="purchase_order",
                                business_id="PO-T2", transfer_to="u004")
    assert inactive.value.code == ErrorCode.VALIDATION_ERROR
    with pytest.raises(AppError) as non_current:
        await svc.handle_action("transfer", "u002", business_type="purchase_order",
                                business_id="PO-T2", transfer_to="u003")
    assert non_current.value.code == ErrorCode.FORBIDDEN

    final = await svc.handle_action(
        "approve", "u002", "done", business_type="purchase_order", business_id="PO-T",
    )
    assert final["status"] == "approved"


async def test_withdraw_only_submitter_and_cancels_platform_approval():
    adapter, ctx, refs, svc = await _setup()
    await _set_route(adapter, ctx, refs, "purchase_order", ROUTE)
    sub = await svc.submit("purchase_order", "PO-W", "u001", context={"amount": 1})
    approval_id = sub["approval_id"]

    with pytest.raises(AppError) as forbidden:
        await svc.handle_action("withdraw", "u003", business_type="purchase_order",
                                business_id="PO-W")
    assert forbidden.value.code == ErrorCode.FORBIDDEN

    withdrawn = await svc.handle_action(
        "withdraw", "u001", "不需要了", business_type="purchase_order", business_id="PO-W"
    )
    assert withdrawn["status"] == "withdrawn"
    assert withdrawn["terminal"] is True
    asset = await adapter.query_approval(ctx, ApprovalRef(approval_id=approval_id))
    assert asset.status == "cancelled"
    assert asset.detail["reason"] == "不需要了"

    dup = await svc.handle_action(
        "withdraw", "u001", business_type="purchase_order", business_id="PO-W"
    )
    assert dup["idempotent"] is True
    assert dup["status"] == "withdrawn"

    with pytest.raises(AppError) as conflict:
        await svc.handle_action("approve", "u003", business_type="purchase_order",
                                business_id="PO-W")
    assert conflict.value.code == ErrorCode.CONFLICT


async def test_check_timeout_reminds_then_escalates():
    adapter, ctx, refs, svc = await _setup()
    await _set_route(adapter, ctx, refs, "purchase_order", ROUTE)
    t0 = datetime(2026, 3, 10, 0, 0, tzinfo=timezone.utc)
    await svc.submit("purchase_order", "PO-TO", "u001", context={"amount": 1}, now=t0)

    first = await svc.check_timeout(now=t0 + timedelta(hours=25))
    assert first["reminded_count"] == 1
    assert first["escalated_count"] == 0
    state = await svc.get_state("purchase_order", "PO-TO")
    assert state["reminded"] is True
    assert state["escalated"] is False
    assert state["approver_id"] == "u003"

    second = await svc.check_timeout(now=t0 + timedelta(hours=49))
    assert second["reminded_count"] == 0
    assert second["escalated_count"] == 1
    state = await svc.get_state("purchase_order", "PO-TO")
    assert state["escalated"] is True
    assert state["approver_id"] == "u001"
    assert state["approver"] == "u001"
    history = await svc.get_history("purchase_order", "PO-TO")
    assert [h["action"] for h in history] == [
        "submit", "timeout_remind", "timeout_escalate",
    ]
    assert history[-1]["approver_id"] == "u001"
    assert history[-1]["original_approver_id"] == "u003"

    third = await svc.check_timeout(now=t0 + timedelta(hours=50))
    assert third["reminded_count"] == 0
    assert third["escalated_count"] == 0
