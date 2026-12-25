"""Tests for ToolGateway S1-S10 (tools, write gates, redaction, audit)."""
from __future__ import annotations

import json
from typing import Any

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.adapters.base import AdapterContext, FieldSpec, TableSpec
from app.adapters.memory import MemoryAdapter
from app.v1.agents.tools import (
    READ_TOOLS, WRITE_TOOLS, ToolGateway, redact_fields, sanitize_output,
    write_b12_audit,
)
from app.db import Base
from app.errors import AppError, ErrorCode
from app.models import (
    PackInstalledAsset, PackInstalledDefinition, PackRegistry, Tenant, TenantPackBinding,
)

ENTITY_SPECS: list[dict[str, Any]] = [
    {
        "key": "mold_project", "label": "模具项目", "main_object": True,
        "fields": [
            {"key": "mold_no", "label": "模具编号", "type": "string", "unique": True,
             "meta": {"coding_rule": "MOLD-{seq}"}},
            {"key": "customer", "label": "客户", "type": "reference", "ref": "base_partner_master"},
            {"key": "mold_name", "label": "模具名称", "type": "string", "meta": {"searchable": True}},
            {"key": "status", "label": "状态", "type": "enum", "options": ["设计中", "加工中", "已完成"]},
            {"key": "quantity", "label": "数量", "type": "decimal"},
            {"key": "customer_phone", "label": "客户电话", "type": "string", "meta": {"sensitive": True}},
            {"key": "contact_email", "label": "邮箱", "type": "string"},
            {"key": "plan_finish", "label": "计划完成", "type": "date"},
            {"key": "contract_amount", "label": "合同金额", "type": "decimal"},
            {"key": "ai_summary", "label": "AI摘要", "type": "text",
             "meta": {"ai_writable": True, "ai_tool": "update_ai_summary"}},
            {"key": "notes", "label": "备注", "type": "text"},
            {"key": "start_time", "label": "开始日期", "type": "date"},
        ],
    },
    {
        "key": "design_task", "label": "设计任务",
        "fields": [
            {"key": "task_no", "label": "任务编号", "type": "string", "unique": True},
            {"key": "mold_no", "label": "模具编号", "type": "reference", "ref": "mold_project.mold_no"},
            {"key": "task_name", "label": "任务名称", "type": "string"},
            {"key": "assignee", "label": "负责人", "type": "user"},
            {"key": "task_status", "label": "状态", "type": "enum"},
            {"key": "estimated_hours", "label": "工时", "type": "decimal"},
            {"key": "plan_end", "label": "计划完成", "type": "date"},
            {"key": "spec_file", "label": "图纸", "type": "attachment"},
            {"key": "ai_summary", "label": "AI摘要", "type": "text",
             "meta": {"ai_writable": True, "ai_tool": "update_ai_summary"}},
        ],
    },
    {
        "key": "unplanned_change", "label": "计划外变更",
        "fields": [
            {"key": "change_no", "label": "变更编号", "type": "string"},
            {"key": "mold_no", "label": "模具编号", "type": "reference", "ref": "mold_project.mold_no"},
            {"key": "change_status", "label": "状态", "type": "enum"},
            {"key": "status", "label": "状态", "type": "enum", "meta": {"ai_writable": True}},
            {"key": "ai_status", "label": "AI状态", "type": "text", "meta": {"ai_writable": True}},
            {"key": "ai_due_date", "label": "AI日期", "type": "text", "meta": {"ai_writable": True}},
            {"key": "ai_impact_summary", "label": "AI影响摘要", "type": "text",
             "meta": {"ai_writable": True, "ai_tool": "update_ai_impact_summary"}},
            {"key": "ai_summary", "label": "AI摘要", "type": "text",
             "meta": {"ai_writable": True, "ai_tool": "update_ai_summary"}},
        ],
    },
    {
        "key": "quality_issue", "label": "质量问题", "meta": {"ai_fields": ["analysis"]},
        "fields": [
            {"key": "issue_no", "label": "编号", "type": "string", "unique": True},
            {"key": "description", "label": "描述", "type": "text"},
            {"key": "analysis", "label": "分析", "type": "text"},
            {"key": "reporter_contact", "label": "报告人联系方式", "type": "string", "sensitive": True},
            {"key": "ai_status", "label": "AI状态", "type": "text", "meta": {"ai_writable": True}},
        ],
    },
    {
        "key": "base_partner_master", "label": "往来单位",
        "fields": [
            {"key": "code", "label": "编码", "type": "string", "unique": True},
            {"key": "name", "label": "名称", "type": "string"},
            {"key": "partner_type", "label": "类型", "type": "enum"},
            {"key": "contact", "label": "联系人", "type": "string"},
            {"key": "contact_info", "label": "联系方式", "type": "string"},
            {"key": "enabled", "label": "启用", "type": "boolean"},
        ],
    },
    {
        "key": "base_work_calendar", "label": "工作日历",
        "fields": [
            {"key": "work_date", "label": "日期", "type": "date"},
            {"key": "is_workday", "label": "是否工作日", "type": "boolean"},
            {"key": "available_hours", "label": "可用工时", "type": "decimal"},
            {"key": "note", "label": "备注", "type": "string"},
        ],
    },
    {
        "key": "base_notification_outbox", "label": "通知发件箱",
        "fields": [
            {"key": "rule_id", "type": "string"},
            {"key": "dedupe_key", "type": "string"},
            {"key": "recipient_type", "type": "string"},
            {"key": "recipient_id", "type": "string"},
            {"key": "recipient", "type": "string"},
            {"key": "channel", "type": "string"},
            {"key": "template_code", "type": "string"},
            {"key": "payload_json", "type": "text"},
            {"key": "content", "type": "text"},
            {"key": "status", "type": "string"},
            {"key": "retry_count", "type": "integer"},
            {"key": "read_status", "type": "string"},
            {"key": "object_ref", "type": "string"},
        ],
    },
    {
        "key": "base_operation_log", "label": "操作日志",
        "fields": [
            {"key": "actor_type", "type": "string"},
            {"key": "actor_id", "type": "string"},
            {"key": "action", "type": "string"},
            {"key": "object_type", "type": "string"},
            {"key": "object_id", "type": "string"},
            {"key": "source_ref", "type": "string"},
            {"key": "result", "type": "string"},
            {"key": "reason", "type": "text"},
            {"key": "before_json", "type": "text"},
            {"key": "after_json", "type": "text"},
            {"key": "before_value", "type": "text"},
            {"key": "after_value", "type": "text"},
            {"key": "request_id", "type": "string"},
            {"key": "pack_id", "type": "string"},
            {"key": "pack_version", "type": "string"},
            {"key": "is_sensitive", "type": "boolean"},
            {"key": "created_at", "type": "string"},
            {"key": "occurred_at", "type": "string"},
            {"key": "tool", "type": "string"},
            {"key": "agent_code", "type": "string"},
            {"key": "arguments_json", "type": "text"},
        ],
    },
    {
        "key": "base_agent_run", "label": "Agent运行记录",
        "fields": [
            {"key": "run_id", "type": "string"},
            {"key": "tenant_id", "type": "integer"},
            {"key": "agent_code", "type": "string"},
            {"key": "trigger_type", "type": "string"},
            {"key": "trigger_source", "type": "string"},
            {"key": "model", "type": "string"},
            {"key": "prompt_version", "type": "string"},
            {"key": "input_summary", "type": "text"},
            {"key": "output_json", "type": "text"},
            {"key": "report_type", "type": "string"},
            {"key": "status", "type": "string"},
            {"key": "error", "type": "text"},
            {"key": "token_input", "type": "integer"},
            {"key": "token_output", "type": "integer"},
            {"key": "cost", "type": "decimal"},
            {"key": "feedback_type", "type": "string"},
            {"key": "feedback_note", "type": "text"},
            {"key": "started_at", "type": "string"},
            {"key": "finished_at", "type": "string"},
        ],
    },
]

OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "citations": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "entity": {"type": "string"},
                    "record_id": {"type": "string"},
                    "mold_no": {"type": "string"},
                },
                "required": ["entity", "record_id"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["summary"],
    "additionalProperties": False,
}

AGENTS: list[dict[str, Any]] = [
    {
        "key": "G1", "name": "经营分析助手", "triggers": ["schedule", "qa"],
        "qa_roles": ["R1", "R2"],
        "read_entities": [
            "mold_project", "design_task", "unplanned_change", "quality_issue",
            "base_partner_master", "base_work_calendar",
        ],
        "write_tools": ["update_ai_summary", "update_ai_impact_summary", "create_outbox_notification"],
        "prompt": "You are G1, the management analysis assistant.",
        "prompt_version": "1.0.0",
        "limits": {"max_tool_rounds": 8, "timeout_seconds": 30, "max_tokens": 500},
        "output_schema": OUTPUT_SCHEMA,
    },
    {
        "key": "G2", "name": "项目日报助手", "triggers": ["schedule"],
        "read_entities": ["design_task"],
        "write_tools": ["create_outbox_notification"],
        "prompt_version": "2.0.0",
        "output_schema": OUTPUT_SCHEMA,
    },
    {
        "key": "G3", "name": "只读分析助手", "triggers": ["manual"],
        "read_entities": ["mold_project"],
        "write_tools": [],
        "output_schema": OUTPUT_SCHEMA,
    },
    {
        "key": "G4", "name": "已停用助手", "enabled": False,
        "read_entities": ["mold_project"], "write_tools": [],
        "output_schema": OUTPUT_SCHEMA,
    },
]

DEFINITIONS: dict[str, Any] = {
    "entities": {"entities": ENTITY_SPECS},
    "agents": {"agents": AGENTS},
    "states": {"entity": "mold_project"},
}


async def build_env() -> dict[str, Any]:
    adapter = MemoryAdapter(platform="dingtalk")
    ctx = AdapterContext(tenant_id=1, platform="dingtalk")
    refs: dict[str, Any] = {}
    for ent in ENTITY_SPECS:
        fields = [
            FieldSpec(
                key=f["key"], label=f.get("label", ""), type=f.get("type", "string"),
                required=f.get("required", False), meta=dict(f.get("meta") or {}),
            )
            for f in ent["fields"]
        ]
        refs[ent["key"]] = await adapter.create_table(
            ctx, TableSpec(key=ent["key"], name=ent["key"], label=ent.get("label", ent["key"]), fields=fields)
        )
    ids: dict[str, str] = {}

    async def add(key: str, entity: str, data: dict[str, Any]) -> str:
        rec = await adapter.create_record(ctx, refs[entity], data)
        ids[key] = rec.id
        return rec.id

    await add("p1", "mold_project", {
        "mold_no": "M-001", "customer": "P-001", "mold_name": "外壳注塑模", "status": "设计中",
        "quantity": 10, "customer_phone": "13800000000", "contact_email": "boss@acme.test",
        "plan_finish": "2026-02-01", "contract_amount": 100000, "ai_summary": "初始摘要",
        "notes": "注塑", "start_time": "2026-01-05",
    })
    await add("p2", "mold_project", {
        "mold_no": "M-002", "customer": "P-002", "mold_name": "面板模具", "status": "加工中",
        "quantity": 5, "customer_phone": "13900000000", "contact_email": "x@b.test",
        "plan_finish": "2026-03-01", "contract_amount": 50000, "ai_summary": "",
        "notes": "面板", "start_time": "2026-02-10",
    })
    await add("p3", "mold_project", {
        "mold_no": "M-003", "customer": "P-001", "mold_name": "外壳改模", "status": "加工中",
        "quantity": 2, "customer_phone": "13800000001", "contact_email": "y@a.test",
        "plan_finish": "2026-03-15", "contract_amount": 20000, "notes": "",
        "start_time": "2026-02-20",
    })
    await add("t1", "design_task", {
        "task_no": "T-001", "mold_no": "M-001", "task_name": "结构设计", "assignee": "u1",
        "task_status": "待开始", "estimated_hours": 12, "plan_end": "2026-01-20",
        "spec_file": "https://files.example/spec.pdf", "ai_summary": "",
    })
    await add("t2", "design_task", {
        "task_no": "T-002", "mold_no": "M-002", "task_name": "模流分析", "assignee": "u2",
        "task_status": "进行中", "estimated_hours": 8, "plan_end": "2026-02-15", "ai_summary": "",
    })
    await add("c1", "unplanned_change", {
        "change_no": "C-001", "mold_no": "M-001", "change_status": "待评估",
        "status": "待评估", "ai_impact_summary": "", "ai_summary": "",
    })
    await add("q1", "quality_issue", {
        "issue_no": "Q-001", "description": "缩水", "analysis": "",
        "reporter_contact": "13800009999",
    })
    await add("pt1", "base_partner_master", {
        "code": "P-001", "name": "华东精密", "partner_type": "客户",
        "contact": "张工", "contact_info": "13800000000", "enabled": True,
    })
    await add("pt2", "base_partner_master", {
        "code": "P-002", "name": "南方塑胶", "partner_type": "客户",
        "contact": "李工", "contact_info": "13900000000", "enabled": True,
    })
    await add("d1", "base_work_calendar", {
        "work_date": "2026-01-05", "is_workday": True, "available_hours": 8, "note": "周一",
    })
    await add("d2", "base_work_calendar", {
        "work_date": "2026-01-10", "is_workday": False, "available_hours": 0, "note": "周六",
    })
    await add("d3", "base_work_calendar", {
        "work_date": "2026-02-10", "is_workday": True, "available_hours": 8, "note": "周二",
    })
    await add("d4", "base_work_calendar", {
        "work_date": "2026-02-11", "is_workday": True, "available_hours": 4, "note": "周三",
    })
    return {
        "adapter": adapter, "ctx": ctx, "refs": refs, "definitions": DEFINITIONS,
        "ids": ids,
    }


def make_gateway(env: dict[str, Any], agent_code: str = "G1", **kwargs: Any) -> ToolGateway:
    kwargs.setdefault("audit_table_ref", env["refs"]["base_operation_log"])
    return ToolGateway(
        env["adapter"], env["ctx"], env["refs"], env["definitions"],
        agent_code=agent_code, **kwargs,
    )


async def list_rows(adapter: MemoryAdapter, ctx: AdapterContext, ref: Any) -> list[dict[str, Any]]:
    from app.adapters.base import QuerySpec
    page = await adapter.list_records(ctx, ref, QuerySpec(limit=1000))
    return [{"id": r.id, **r.fields} for r in page.items]


async def audit_rows(env: dict[str, Any]) -> list[dict[str, Any]]:
    return await list_rows(env["adapter"], env["ctx"], env["refs"]["base_operation_log"])


# ---------------------------------------------------------------------------
# Read tools
# ---------------------------------------------------------------------------

async def test_read_entity_fields_redaction_filters_order_limit_and_audit():
    env = await build_env()
    gw = make_gateway(env, "G1")
    res = await gw.call_tool(
        "read_entity",
        {
            "entity": "mold_project",
            "fields": ["mold_no", "customer_phone", "contact_email", "contract_amount", "status"],
            "filters": {"status": "加工中"},
            "order": ["-mold_no"],
            "limit": 1,
        },
        run_id="run-read-1",
    )
    assert res["ok"] is True
    assert res["count"] == 1
    assert res["total"] == 2
    assert res["limit"] == 1
    rec = res["records"][0]
    assert rec["mold_no"] == "M-003"
    assert rec["status"] == "加工中"
    assert rec["customer_phone"] == "***"
    assert rec["contact_email"] == "***"
    assert rec["contract_amount"] == "***"
    assert "notes" not in rec
    assert rec["id"] == env["ids"]["p3"] and rec["record_id"] == env["ids"]["p3"]
    assert {"customer_phone", "contact_email", "contract_amount"} <= set(res["redacted_fields"])

    audits = [r for r in await audit_rows(env) if r.get("action") == "read_entity"]
    assert audits, "read tool call must be audited"
    assert audits[-1]["actor_type"] == "ai_agent"
    assert audits[-1]["source_ref"] == "run-read-1"
    assert audits[-1]["result"] == "success"
    assert audits[-1]["is_sensitive"] is True
    after = json.loads(audits[-1]["after_json"])
    assert after["count"] == 1

    # DSL operator filters
    res2 = await gw.call_tool("read_entity", {
        "entity": "mold_project",
        "fields": ["mold_no", "quantity"],
        "filters": [{"field": "quantity", "op": "gte", "value": 5}],
        "order": "mold_no",
    })
    assert [r["mold_no"] for r in res2["records"]] == ["M-001", "M-002"]

    # Limit / field / filter validation -> structured error dicts, not raises
    bad_limit = await gw.call_tool("read_entity", {"entity": "mold_project", "limit": 201})
    assert bad_limit["ok"] is False and bad_limit["error"]["code"] == "VALIDATION_ERROR"
    bad_field = await gw.call_tool("read_entity", {"entity": "mold_project", "fields": ["nope"]})
    assert bad_field["ok"] is False and bad_field["error"]["code"] == "VALIDATION_ERROR"
    bad_inject = await gw.call_tool(
        "read_entity", {"entity": "mold_project", "filters": {"mold_no; DROP TABLE mold_project": "x"}}
    )
    assert bad_inject["ok"] is False and bad_inject["error"]["code"] == "VALIDATION_ERROR"
    assert len((await gw.read_entity("mold_project"))["records"]) == 3

    # Permission denials raise and are audited as denied
    with pytest.raises(AppError) as exc_info:
        await gw.call_tool("read_entity", {"entity": "base_operation_log"})
    assert exc_info.value.code == ErrorCode.FORBIDDEN and exc_info.value.status_code == 403
    with pytest.raises(AppError) as exc_info:
        await gw.call_tool("run_sql", {"sql": "select * from mold_project"})
    assert exc_info.value.code == ErrorCode.FORBIDDEN
    with pytest.raises(AppError) as exc_info:
        await gw.call_tool("read_entity", {"entity": "mold_project", "sql": "DROP TABLE mold_project"})
    assert exc_info.value.code == ErrorCode.FORBIDDEN
    denied = [r for r in await audit_rows(env) if r.get("result") == "denied"]
    assert len(denied) >= 3
    assert all(r["actor_type"] == "ai_agent" for r in denied)


async def test_query_aggregate_grouping_ops_time_and_validation():
    env = await build_env()
    gw = make_gateway(env, "G1")
    res = await gw.call_tool("query_aggregate", {
        "entity": "mold_project",
        "group_by": ["status"],
        "aggregates": [
            {"op": "count", "field": "*", "alias": "cnt"},
            {"op": "sum", "field": "quantity", "alias": "total_qty"},
            {"op": "avg", "field": "contract_amount", "alias": "avg_amount"},
            {"op": "min", "field": "quantity", "alias": "min_qty"},
            {"op": "max", "field": "quantity", "alias": "max_qty"},
        ],
    })
    assert res["ok"] is True
    rows = {r["status"]: r for r in res["rows"]}
    assert rows["加工中"]["cnt"] == 2
    assert rows["加工中"]["total_qty"] == 7
    assert rows["加工中"]["avg_amount"] == 35000
    assert rows["加工中"]["min_qty"] == 2 and rows["加工中"]["max_qty"] == 5
    assert rows["设计中"]["cnt"] == 1 and rows["设计中"]["total_qty"] == 10

    # time range
    time_res = await gw.call_tool("query_aggregate", {
        "entity": "mold_project",
        "aggregates": [{"op": "count", "field": "*", "alias": "cnt"}],
        "time": {"field": "start_time", "from": "2026-02-01", "to": "2026-02-28"},
    })
    assert time_res["rows"] == [{"cnt": 2}]

    # dsl filters
    filt_res = await gw.call_tool("query_aggregate", {
        "entity": "mold_project",
        "aggregates": [{"op": "count", "field": "*", "alias": "cnt"}],
        "filters": [{"field": "quantity", "op": ">=", "value": 5}],
    })
    assert filt_res["rows"] == [{"cnt": 2}]

    # mapping-form aggregates, default alias, no group_by => single row (even empty)
    dict_res = await gw.call_tool("query_aggregate", {
        "entity": "mold_project",
        "aggregates": {"cnt": {"op": "count", "field": "*"}, "sum_qty": {"op": "sum", "field": "quantity"}},
    })
    assert dict_res["rows"] == [{"cnt": 3, "sum_qty": 17}]
    empty_res = await gw.call_tool("query_aggregate", {
        "entity": "mold_project",
        "aggregates": {"cnt": {"op": "count", "field": "*"}, "total": {"op": "sum", "field": "quantity"}},
        "filters": {"status": "不存在"},
    })
    assert empty_res["rows"] == [{"cnt": 0, "total": 0}]

    # validation errors are returned as structured errors
    for args in (
        {"entity": "mold_project", "aggregates": [{"op": "sum", "field": "nope"}]},
        {"entity": "mold_project", "aggregates": [{"op": "drop", "field": "quantity"}]},
        {"entity": "mold_project", "aggregates": [{"op": "count", "field": "*"}], "limit": 1001},
        {"entity": "mold_project", "aggregates": [{"op": "count", "field": "*"}], "group_by": ["nope"]},
        {"entity": "mold_project", "aggregates": [], "limit": 10},
        {"entity": "mold_project", "aggregates": [{"op": "count", "field": "*", "alias": "status"}], "group_by": ["status"]},
        {"entity": "mold_project", "aggregates": [{"op": "count", "field": "*"}], "filters": [{"field": "quantity", "op": "like", "value": 1}]},
        {"entity": "mold_project", "aggregates": [{"op": "count", "field": "*"}], "time": {"field": "start_time", "from": "not-a-date"}},
    ):
        out = await gw.call_tool("query_aggregate", args)
        assert out["ok"] is False, args
        assert out["error"]["code"] == "VALIDATION_ERROR", args


async def test_search_records_detail_and_work_calendar():
    env = await build_env()
    gw = make_gateway(env, "G1")
    res = await gw.call_tool("search_records", {"q": "M-00", "limit": 10}, run_id="run-search-1")
    assert res["ok"] is True and res["entity"] == "mold_project"
    assert {r["mold_no"] for r in res["records"]} == {"M-001", "M-002", "M-003"}
    by_code = {r["mold_no"]: r for r in res["records"]}
    assert by_code["M-001"]["customer_phone"] == "***"
    assert by_code["M-001"]["contact_email"] == "***"
    res_name = await gw.call_tool("search_records", {"q": "外壳"})
    assert {r["mold_no"] for r in res_name["records"]} == {"M-001", "M-003"}
    assert (await gw.call_tool("search_records", {"q": ""}))["ok"] is False
    assert (await gw.call_tool("search_records", {"q": "M", "limit": 201}))["ok"] is False

    # limited agent cannot search the main entity
    gw2 = make_gateway(env, "G2")
    with pytest.raises(AppError) as exc_info:
        await gw2.call_tool("search_records", {"q": "M-001"})
    assert exc_info.value.code == ErrorCode.FORBIDDEN
    res_task = await gw2.call_tool("search_records", {"q": "T-001", "entity": "design_task"})
    assert res_task["ok"] and res_task["count"] == 1 and res_task["records"][0]["task_no"] == "T-001"

    # record detail + related summaries + redaction + evidence
    detail = await gw.call_tool(
        "get_record_detail", {"entity": "mold_project", "id": env["ids"]["p1"]}, run_id="run-detail-1"
    )
    assert detail["ok"] is True
    assert detail["record"]["mold_no"] == "M-001"
    assert detail["record"]["customer_phone"] == "***"
    assert detail["record"]["contact_email"] == "***"
    related_customer = detail["related"]["customer"]
    assert len(related_customer) == 1
    assert related_customer[0]["code"] == "P-001"
    assert related_customer[0]["name"] == "华东精密"
    assert related_customer[0]["contact_info"] == "***"
    assert "13800000000" not in json.dumps(detail, ensure_ascii=False)
    assert "boss@acme.test" not in json.dumps(detail, ensure_ascii=False)

    evidence = gw.evidence_for("run-detail-1")
    ev_by_code = {(e["entity"], e["main_object_code"]): e for e in evidence}
    assert ("mold_project", "M-001") in ev_by_code
    assert ("base_partner_master", "P-001") in ev_by_code
    assert env["ids"]["p1"] in ev_by_code[("mold_project", "M-001")]["platform_link"]
    assert env["refs"]["mold_project"].table_id in ev_by_code[("mold_project", "M-001")]["platform_link"]
    assert "/api/v1/platform/dingtalk/" in ev_by_code[("mold_project", "M-001")]["platform_link"]

    missing = await gw.call_tool("get_record_detail", {"entity": "mold_project", "id": "rec_missing"})
    assert missing["ok"] is False and missing["error"]["code"] == "NOT_FOUND"
    with pytest.raises(AppError) as exc_info:
        await gw.call_tool("get_record_detail", {"entity": "base_operation_log", "id": "1"})
    assert exc_info.value.code == ErrorCode.FORBIDDEN

    # work calendar
    cal = await gw.call_tool("get_work_calendar", {"start_date": "2026-01-01", "end_date": "2026-02-15"})
    assert cal["ok"] is True and cal["count"] == 4
    assert [d["work_date"] for d in cal["days"]] == ["2026-01-05", "2026-01-10", "2026-02-10", "2026-02-11"]
    assert (await gw.call_tool("get_work_calendar", {"start_date": "2026-02-15", "end_date": "2026-01-01"}))["ok"] is False
    assert (await gw.call_tool("get_work_calendar", {"start_date": "bad", "end_date": "2026-01-01"}))["ok"] is False
    with pytest.raises(AppError) as exc_info:
        await gw2.call_tool("get_work_calendar", {"start_date": "2026-01-01", "end_date": "2026-02-01"})
    assert exc_info.value.code == ErrorCode.FORBIDDEN

    # calendar fallback when the table is absent
    refs_no_cal = {k: v for k, v in env["refs"].items() if k != "base_work_calendar"}
    gw_no_cal = ToolGateway(env["adapter"], env["ctx"], refs_no_cal, env["definitions"], agent_code="G1")
    fallback = await gw_no_cal.call_tool("get_work_calendar", {"start_date": "2026-01-01", "end_date": "2026-02-01"})
    assert fallback["ok"] is True and fallback["days"] == [] and fallback["count"] == 0


# ---------------------------------------------------------------------------
# Write tools
# ---------------------------------------------------------------------------

async def test_update_ai_summary_write_gate_forbidden_fields_and_toctou():
    env = await build_env()
    gw = make_gateway(env, "G1")
    res = await gw.call_tool("update_ai_summary", {
        "entity": "mold_project", "id": env["ids"]["p1"],
        "field": "ai_summary", "summary": "项目正常推进",
    }, run_id="run-w1")
    assert res["ok"] is True and res["field"] == "ai_summary"
    assert res["record"]["ai_summary"] == "项目正常推进"
    rows = await list_rows(env["adapter"], env["ctx"], env["refs"]["mold_project"])
    p1 = next(r for r in rows if r["id"] == env["ids"]["p1"])
    assert p1["ai_summary"] == "项目正常推进"

    audits = [r for r in await audit_rows(env) if r.get("action") == "update_ai_summary"]
    assert audits and audits[-1]["actor_type"] == "ai_agent"
    assert audits[-1]["source_ref"] == "run-w1" and audits[-1]["result"] == "success"
    assert json.loads(audits[-1]["before_json"]) == {"ai_summary": "初始摘要"}
    assert json.loads(audits[-1]["after_json"]) == {"ai_summary": "项目正常推进"}

    # meta.ai_fields field (not ai_* prefix) is allowed
    res_q = await gw.call_tool("update_ai_summary", {
        "entity": "quality_issue", "id": env["ids"]["q1"], "field": "analysis", "summary": "浇口偏小",
    })
    assert res_q["ok"] is True

    # entity-specific update_ai_impact_summary
    res_c = await gw.call_tool("update_ai_impact_summary", {
        "entity": "unplanned_change", "id": env["ids"]["c1"],
        "field": "ai_impact_summary", "summary": "预计延期2天",
    })
    assert res_c["ok"] is True

    # forbidden fields / entities / wrong tool / roles => permission AppError
    forbidden_calls = [
        ("update_ai_summary", {"entity": "mold_project", "id": env["ids"]["p1"], "field": "status", "summary": "已完成"}),
        ("update_ai_summary", {"entity": "mold_project", "id": env["ids"]["p1"], "field": "quantity", "summary": "1"}),
        ("update_ai_summary", {"entity": "mold_project", "id": env["ids"]["p1"], "field": "plan_finish", "summary": "2026-01-01"}),
        ("update_ai_summary", {"entity": "mold_project", "id": env["ids"]["p1"], "field": "notes", "summary": "x"}),
        ("update_ai_summary", {"entity": "mold_project", "id": env["ids"]["p1"], "field": "made_up", "summary": "x"}),
        ("update_ai_summary", {"entity": "unplanned_change", "id": env["ids"]["c1"], "field": "status", "summary": "x"}),
        ("update_ai_summary", {"entity": "unplanned_change", "id": env["ids"]["c1"], "field": "ai_status", "summary": "x"}),
        ("update_ai_summary", {"entity": "unplanned_change", "id": env["ids"]["c1"], "field": "ai_due_date", "summary": "x"}),
        ("update_ai_summary", {"entity": "quality_issue", "id": env["ids"]["q1"], "field": "ai_status", "summary": "x"}),
        ("update_ai_summary", {"entity": "base_operation_log", "id": "1", "field": "ai_summary", "summary": "x"}),
        ("update_ai_summary", {"entity": "base_notification_outbox", "id": "1", "field": "status", "summary": "x"}),
        ("update_ai_summary", {"entity": "nope", "id": "1", "field": "ai_summary", "summary": "x"}),
        ("update_ai_impact_summary", {"entity": "mold_project", "id": env["ids"]["p1"], "field": "ai_summary", "summary": "x"}),
        ("update_ai_impact_summary", {"entity": "unplanned_change", "id": env["ids"]["c1"], "field": "ai_summary", "summary": "x"}),
        ("update_ai_summary", {"entity": "quality_issue", "id": env["ids"]["q1"], "field": "reporter_contact", "summary": "x"}),
    ]
    for tool, args in forbidden_calls:
        with pytest.raises(AppError) as exc_info:
            await gw.call_tool(tool, args)
        assert exc_info.value.status_code in (403, 404), (tool, args)
        assert exc_info.value.code in (ErrorCode.WRITE_FORBIDDEN, ErrorCode.FORBIDDEN)

    # write tool not listed in the agent definition
    with pytest.raises(AppError) as exc_info:
        await gw.call_tool("update_ai_summary", {
            "entity": "design_task", "id": env["ids"]["t1"], "field": "ai_summary", "summary": "x",
        }, agent_code="G2")
    assert exc_info.value.code == ErrorCode.WRITE_FORBIDDEN

    # value / missing record validation => structured errors (no permission escape)
    for args in (
        {"entity": "mold_project", "id": env["ids"]["p1"], "field": "ai_summary", "summary": ""},
        {"entity": "mold_project", "id": env["ids"]["p1"], "field": "ai_summary", "summary": 123},
        {"entity": "mold_project", "id": "missing", "field": "ai_summary", "summary": "x"},
        {"entity": "mold_project", "id": env["ids"]["p1"], "field": "ai_summary"},
    ):
        out = await gw.call_tool("update_ai_summary", args)
        assert out["ok"] is False and out["error"]["code"] in ("VALIDATION_ERROR", "NOT_FOUND"), args

    # summary length bound
    gw_short = make_gateway(env, "G1", max_summary_length=10)
    too_long = await gw_short.call_tool("update_ai_summary", {
        "entity": "mold_project", "id": env["ids"]["p1"], "field": "ai_summary", "summary": "x" * 20,
    })
    assert too_long["ok"] is False and too_long["error"]["code"] == "VALIDATION_ERROR"

    # frozen tenant / frozen binding / installing binding via WriteGate
    gw_frozen = make_gateway(env, "G1", tenant={"status": "frozen"}, binding={"status": "active"})
    with pytest.raises(AppError) as exc_info:
        await gw_frozen.call_tool("update_ai_summary", {
            "entity": "mold_project", "id": env["ids"]["p1"], "field": "ai_summary", "summary": "x",
        })
    assert exc_info.value.code == ErrorCode.TENANT_FROZEN and exc_info.value.status_code == 423
    gw_bfrozen = make_gateway(env, "G1", tenant={"status": "active"}, binding={"status": "frozen"})
    with pytest.raises(AppError) as exc_info:
        await gw_bfrozen.call_tool("update_ai_summary", {
            "entity": "mold_project", "id": env["ids"]["p1"], "field": "ai_summary", "summary": "x",
        })
    assert exc_info.value.status_code == 423
    gw_installing = make_gateway(env, "G1", tenant={"status": "active"}, binding={"status": "installing"})
    out = await gw_installing.call_tool("update_ai_summary", {
        "entity": "mold_project", "id": env["ids"]["p1"], "field": "ai_summary", "summary": "x",
    })
    assert out["ok"] is False and out["error"]["code"] == "CONFLICT"

    # role gate
    gw_role = make_gateway(env, "G1", tenant_roles={"R1"})
    with pytest.raises(AppError) as exc_info:
        await gw_role.call_tool("read_entity", {"entity": "mold_project"}, role="R2")
    assert exc_info.value.code == ErrorCode.FORBIDDEN
    assert (await gw_role.call_tool("read_entity", {"entity": "mold_project"}, role="R1"))["ok"] is True

    # TOCTOU / optimistic concurrency: stale version must conflict and not overwrite
    class RacingAdapter(MemoryAdapter):
        def __init__(self):
            super().__init__(platform="dingtalk")
            self.raced = False

        async def update_record(self, ctx, table_ref, record_id, data, version=None):
            if not self.raced:
                self.raced = True
                await super().update_record(ctx, table_ref, record_id, {"notes": "concurrent edit"}, version=None)
            return await super().update_record(ctx, table_ref, record_id, data, version=version)

    race_env = await build_env()
    racing = RacingAdapter()
    race_ctx = AdapterContext(tenant_id=1, platform="dingtalk")
    race_refs = {}
    for ent in ENTITY_SPECS:
        fields = [
            FieldSpec(key=f["key"], label=f.get("label", ""), type=f.get("type", "string"),
                      meta=dict(f.get("meta") or {}))
            for f in ent["fields"]
        ]
        race_refs[ent["key"]] = await racing.create_table(
            race_ctx, TableSpec(key=ent["key"], name=ent["key"], label=ent.get("label", ent["key"]), fields=fields)
        )
    rec = await racing.create_record(race_ctx, race_refs["mold_project"], {
        "mold_no": "M-900", "status": "设计中", "ai_summary": "old", "notes": "orig",
    })
    race_gw = ToolGateway(
        racing, race_ctx, race_refs, env["definitions"], agent_code="G1",
        audit_table_ref=race_refs["base_operation_log"],
    )
    out = await race_gw.call_tool("update_ai_summary", {
        "entity": "mold_project", "id": rec.id, "field": "ai_summary", "summary": "stale write",
    })
    assert out["ok"] is False and out["error"]["code"] == "CONFLICT"
    current = await racing.get_record(race_ctx, race_refs["mold_project"], rec.id)
    assert current.fields["ai_summary"] == "old"
    assert current.fields["notes"] == "concurrent edit"


async def test_create_outbox_notification_pending_dedupe_validation_audit():
    env = await build_env()
    gw = make_gateway(env, "G1")
    args = {
        "rule_node": "G1.daily_digest",
        "recipients": ["u1", "u2"],
        "template_code": "T_DAILY",
        "vars": {"mold_no": "M-001", "password": "topsecret", "api_key": "sk-123"},
        "object_ref": {"entity": "mold_project", "id": env["ids"]["p1"]},
    }
    res = await gw.call_tool("create_outbox_notification", args, run_id="run-outbox-1")
    assert res["ok"] is True and res["status"] == "待发"
    assert len(res["outbox_record_ids"]) == 2 and res["deduped"] is False
    rows = await list_rows(env["adapter"], env["ctx"], env["refs"]["base_notification_outbox"])
    assert len(rows) == 2
    assert all(r["status"] == "待发" for r in rows)
    assert {r["recipient"] for r in rows} == {"u1", "u2"}
    assert {r["template_code"] for r in rows} == {"T_DAILY"}
    for r in rows:
        assert r["rule_id"] == "G1.daily_digest"
        payload = json.loads(r["payload_json"])
        assert payload["vars"]["mold_no"] == "M-001"
        assert payload["vars"]["password"] == "***"
        assert payload["vars"]["api_key"] == "***"
        assert "topsecret" not in r["payload_json"] and "sk-123" not in r["payload_json"]
        assert r["channel"] == "站内"
    # no direct message send
    assert env["adapter"]._ns(env["ctx"]).messages == []

    audits = [r for r in await audit_rows(env) if r.get("action") == "create_outbox_notification"]
    assert audits and audits[-1]["actor_type"] == "ai_agent"
    assert audits[-1]["source_ref"] == "run-outbox-1" and audits[-1]["result"] == "success"
    audit_after = json.loads(audits[-1]["after_json"])
    assert audit_after["template_code"] == "T_DAILY" and len(audit_after["record_ids"]) == 2

    # dedupe (same object_ref + template + day): no new records
    res2 = await gw.call_tool("create_outbox_notification", args, run_id="run-outbox-2")
    assert res2["deduped"] is True
    assert {r["record_id"] for r in res2["records"]} == set(res["outbox_record_ids"])
    rows2 = await list_rows(env["adapter"], env["ctx"], env["refs"]["base_notification_outbox"])
    assert len(rows2) == 2

    # different object_ref / explicit dedupe_key creates new pending records
    args_diff = {**args, "object_ref": {"entity": "mold_project", "id": env["ids"]["p2"]}}
    res3 = await gw.call_tool("create_outbox_notification", args_diff)
    assert res3["ok"] and res3["deduped"] is False
    rows3 = await list_rows(env["adapter"], env["ctx"], env["refs"]["base_notification_outbox"])
    assert len(rows3) == 4
    res4 = await gw.call_tool("create_outbox_notification", {**args, "dedupe_key": "custom-key", "recipients": "u9"})
    assert res4["ok"] and len(res4["outbox_record_ids"]) == 1 and res4["records"][0]["recipient"] == "u9"
    rows4 = await list_rows(env["adapter"], env["ctx"], env["refs"]["base_notification_outbox"])
    assert len(rows4) == 5
    assert any(r["dedupe_key"] == "custom-key" for r in rows4)

    # validation errors (structured)
    for bad in (
        {"rule_node": "", "recipients": ["u1"], "template_code": "T"},
        {"rule_node": "r", "recipients": [], "template_code": "T"},
        {"rule_node": "r", "recipients": ["u1"], "template_code": ""},
        {"rule_node": "r", "recipients": ["u1"], "template_code": "T", "vars": ["x"]},
        {"rule_node": "r", "recipients": ["u1"], "template_code": "T", "dedupe_key": ""},
        {"rule_node": "r", "recipients": ["u1"], "template_code": "T", "vars": {}, "unknown_arg": 1},
    ):
        out = await gw.call_tool("create_outbox_notification", bad)
        assert out["ok"] is False and out["error"]["code"] == "VALIDATION_ERROR", bad

    # write tool not in agent definition
    gw_g3 = make_gateway(env, "G3")
    with pytest.raises(AppError) as exc_info:
        await gw_g3.call_tool("create_outbox_notification", {
            "rule_node": "r", "recipients": ["u1"], "template_code": "T",
        })
    assert exc_info.value.code == ErrorCode.WRITE_FORBIDDEN
    with pytest.raises(AppError) as exc_info:
        await gw.call_tool("send_direct_message", {"recipient": "u1"})
    assert exc_info.value.code == ErrorCode.FORBIDDEN


# ---------------------------------------------------------------------------
# Helpers / redaction / sanitization / installed-pack wiring
# ---------------------------------------------------------------------------

async def test_redact_fields_and_sanitize_output_helpers():
    data = {
        "mold_no": "M-001", "customer_phone": "13800000000", "contact_email": "a@b.test",
        "notes": "ok", "nested": {"phone": "139", "name": "x"},
    }
    masked = redact_fields("mold_project", ["mold_no", "customer_phone", "contact_email", "notes"], data)
    assert masked == {"mold_no": "M-001", "customer_phone": "***", "contact_email": "***", "notes": "ok"}
    all_masked = redact_fields("mold_project", None, data)
    assert all_masked["customer_phone"] == "***" and all_masked["contact_email"] == "***"
    assert all_masked["nested"]["phone"] == "***" and all_masked["nested"]["name"] == "x"

    env = await build_env()
    gw = make_gateway(env, "G1")
    gw_masked = await gw.redact_fields("quality_issue", ["issue_no", "reporter_contact"], {
        "issue_no": "Q-001", "reporter_contact": "13800009999",
    })
    assert gw_masked == {"issue_no": "Q-001", "reporter_contact": "***"}

    res = await gw.call_tool("read_entity", {"entity": "quality_issue", "fields": ["issue_no", "reporter_contact"]})
    assert res["records"][0]["reporter_contact"] == "***"
    assert res["redacted_fields"] == ["reporter_contact"]

    raw = (
        "<script>alert(1)</script><b>加粗</b> [链接](javascript:alert(2)) "
        "![图](data:image/png;base64,xxx) [官网](https://example.com/a) "
        "<img src=x onerror=alert(3)> javascript:alert(4) <!-- hidden -->"
    )
    cleaned = sanitize_output(raw)
    for bad in ("<script", "</script", "<b>", "javascript:", "data:image", "onerror", "<!--", "<img"):
        assert bad not in cleaned
    assert "加粗" in cleaned and "链接" in cleaned and "官网" in cleaned
    assert "https://example.com/a" in cleaned
    assert sanitize_output(None) == ""
    assert sanitize_output("plain <not a tag") == "plain <not a tag"
    assert sanitize_output("a &lt; b") == "a < b"


async def test_from_installed_pack_and_write_b12_audit_helper():
    env = await build_env()
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    db = Session()
    try:
        tenant = Tenant(
            id=1, tenant_code="t1", name="测试租户", platform="dingtalk",
            platform_tenant_key="k1", status="active",
        )
        db.add(tenant)
        db.flush()
        binding = TenantPackBinding(
            tenant_id=1, pack_id="MOLD", pack_version="1.0.0",
            binding_status="active", resource_namespace="ns1",
        )
        db.add(binding)
        db.flush()
        db.add(PackRegistry(
            pack_id="MOLD", version="1.0.0", name="模具行业包", core_version_range=">=1.0 <2.0",
            manifest={
                "definitions": {
                    "entities": {"entities": ENTITY_SPECS},
                    "agents": {"agents": [{"key": "G0", "name": "旧版", "enabled": False}]},
                }
            },
            manifest_checksum="sum", status="active",
        ))
        for key in ("mold_project", "base_operation_log", "base_agent_run"):
            ref = env["refs"][key]
            db.add(PackInstalledAsset(
                tenant_id=1, pack_id="MOLD", pack_version="1.0.0",
                asset_type="table", asset_key=key,
                platform_ref={"table_id": ref.table_id, "name": ref.name, "key": ref.key, "kind": "business_table"},
                status="active",
            ))
        db.add(PackInstalledDefinition(
            tenant_id=1, pack_id="MOLD", pack_version="1.0.0", def_type="agent", code="G1",
            body_json={
                "key": "G1", "name": "QA助手", "triggers": ["qa"], "qa_roles": ["R1"],
                "read_entities": ["mold_project"], "write_tools": ["update_ai_summary"],
                "output_schema": OUTPUT_SCHEMA,
            },
            checksum="x",
        ))
        db.commit()

        gw = ToolGateway.from_installed_pack(db, tenant, binding, env["adapter"], agent_code="G1")
        assert set(gw.table_refs) == {"mold_project", "base_operation_log", "base_agent_run"}
        assert gw.table_refs["mold_project"].table_id == env["refs"]["mold_project"].table_id
        assert gw.audit_table_ref.table_id == env["refs"]["base_operation_log"].table_id
        assert gw.b13_table_ref.table_id == env["refs"]["base_agent_run"].table_id
        assert gw.agents["G1"]["qa_roles"] == ["R1"]
        assert gw.ctx.tenant_id == 1 and gw.ctx.platform == "dingtalk"
        res = await gw.call_tool("read_entity", {"entity": "mold_project", "fields": ["mold_no"], "limit": 1})
        assert res["ok"] is True and res["count"] == 1
        with pytest.raises(AppError):
            await gw.call_tool("read_entity", {"entity": "design_task"})
    finally:
        db.close()

    # direct write_b12_audit helper
    rec = await write_b12_audit(
        env["adapter"], env["ctx"], env["refs"]["base_operation_log"],
        action="custom.action", object_type="thing", object_id="1",
        actor_type="ai_agent", actor_id="G1", source_ref="run-audit-1",
        before={"a": 1}, after={"a": 2}, extra={"tool": "custom", "secret_token": "abc"},
    )
    assert rec is not None and rec["action"] == "custom.action"
    rows = [r for r in await audit_rows(env) if r.get("source_ref") == "run-audit-1"]
    assert len(rows) == 1
    assert rows[0]["actor_type"] == "ai_agent" and rows[0]["result"] == "success"
    assert json.loads(rows[0]["before_json"]) == {"a": 1}
    assert json.loads(rows[0]["after_json"]) == {"a": 2}
    assert "abc" not in json.dumps(rows[0])
    assert await write_b12_audit(env["adapter"], env["ctx"], None, action="x", object_type="y") is None
