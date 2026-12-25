"""Tests for AgentRunner, providers and prompt resolution (P3-BE-20/21)."""
from __future__ import annotations

import asyncio
import copy
import json
import time
from types import SimpleNamespace

import httpx
import pytest

from app.v1.agents.providers import (
    AnthropicProvider, FakeProvider, LLMError, LLMResponse, MockProvider,
    OpenAICompatibleProvider, get_llm_provider,
)
from app.v1.agents.runner import AgentRunner, PromptRegistry, resolve_prompt
from app.v1.agents.tools import READ_TOOLS, WRITE_TOOLS
from app.errors import AppError, ErrorCode
from test_tools import OUTPUT_SCHEMA, audit_rows, build_env, list_rows


def make_runner(env, provider, **kwargs):
    kwargs.setdefault("b13_table_ref", env["refs"]["base_agent_run"])
    kwargs.setdefault("audit_table_ref", env["refs"]["base_operation_log"])
    return AgentRunner(
        adapter=env["adapter"], ctx=env["ctx"], definitions=env["definitions"],
        llm_provider=provider, table_refs=env["refs"], **kwargs,
    )


def _usage(input_tokens=0, output_tokens=0, cost=0.0):
    return {"input_tokens": input_tokens, "output_tokens": output_tokens, "cost": cost}


# ---------------------------------------------------------------------------
# Runner core
# ---------------------------------------------------------------------------

async def test_runner_success_b13_audit_usage_and_redaction():
    env = await build_env()
    p1 = env["ids"]["p1"]
    output = {
        "summary": "项目整体正常",
        "citations": [{"entity": "mold_project", "record_id": p1, "mold_no": "M-001"}],
    }
    provider = MockProvider([{
        "text": json.dumps(output, ensure_ascii=False),
        "usage": _usage(100, 40, 0.002),
    }], model="mock-v1")
    runner = make_runner(env, provider)
    result = await runner.run(
        "G1", trigger_type="schedule", trigger_source="cron:daily",
        input_context={
            "report_type": "项目日报", "note": "hello",
            "password": "topsecret", "actor_roles": ["R1"],
        },
    )
    assert result.status == "success"
    assert result.output == output
    assert result.citations == output["citations"]
    assert result.usage == {"input_tokens": 100, "output_tokens": 40, "cost": 0.002}
    assert result.model == "mock-v1"
    assert result.prompt_version == "1.0.0"
    assert result.trigger_type == "schedule"
    assert result.report_type == "项目日报"
    assert result.alert is False and runner.alerts == []
    assert result.tool_calls == [] and result.tool_rounds == 0 and result.schema_repairs == 0
    assert result.started_at and result.finished_at
    assert result.to_dict()["run_id"] == result.run_id
    assert any(e["entity"] == "mold_project" and e["main_object_code"] == "M-001" for e in result.evidence)

    # LLM request shape + redaction of preloaded records and secrets
    assert len(provider.calls) == 1
    call = provider.calls[0]
    assert call["tools"], "agent tools must be offered to the LLM"
    tool_names = {t["name"] for t in call["tools"]}
    assert set(READ_TOOLS) <= tool_names
    assert set(WRITE_TOOLS) <= tool_names
    assert call["response_format"]["type"] == "json_schema"
    assert call["response_format"]["schema"] == OUTPUT_SCHEMA
    assert call["kwargs"]["max_tokens"] == 500
    messages = call["messages"]
    assert messages[0]["role"] == "system"
    assert "You are G1" in messages[0]["content"]
    assert "Output JSON schema" in messages[0]["content"]
    user_text = messages[1]["content"]
    assert "task_context:" in user_text and "hello" in user_text
    assert "<untrusted_data entity=mold_project>" in user_text
    dumped = json.dumps(messages, ensure_ascii=False)
    for secret in ("topsecret", "13800000000", "boss@acme.test", "13800009999", "13900000000"):
        assert secret not in dumped
    assert "***" in dumped

    # B13 record
    b13_rows = await list_rows(env["adapter"], env["ctx"], env["refs"]["base_agent_run"])
    assert len(b13_rows) == 1
    row = b13_rows[0]
    assert row["run_id"] == result.run_id and row["tenant_id"] == 1
    assert row["agent_code"] == "G1"
    assert row["trigger_type"] == "schedule" and row["trigger_source"] == "cron:daily"
    assert row["model"] == "mock-v1" and row["prompt_version"] == "1.0.0"
    assert row["report_type"] == "项目日报"
    assert row["status"] == "success" and row["error"] is None
    assert json.loads(row["output_json"]) == output
    assert row["token_input"] == 100 and row["token_output"] == 40
    assert float(row["cost"]) == pytest.approx(0.002)
    assert row["feedback_type"] is None and row["feedback_note"] is None
    assert row["started_at"] and row["finished_at"]
    assert "hello" in row["input_summary"] and "topsecret" not in row["input_summary"]
    assert result.b13_write["record_id"] == row["id"]
    assert result.b13_write["status"] == "success"
    assert result.b13_write["run_id"] == result.run_id

    # B12 audit (agent.run + preload read tools)
    rows = await audit_rows(env)
    run_audits = [r for r in rows if r.get("action") == "agent.run"]
    assert len(run_audits) == 1
    audit = run_audits[0]
    assert audit["actor_type"] == "ai_agent" and audit["source_ref"] == result.run_id
    assert audit["result"] == "success" and audit["agent_code"] == "G1"
    assert audit["tool"] == "agent.run" and audit["model"] == "mock-v1"
    assert audit["prompt_version"] == "1.0.0" and audit["qa_mode"] is False
    assert json.loads(audit["after_json"])["status"] == "success"
    preload_audits = [r for r in rows if r.get("action") == "read_entity" and r.get("source_ref") == result.run_id]
    assert preload_audits
    assert all(r["actor_type"] == "ai_agent" for r in preload_audits)
    assert "topsecret" not in json.dumps(rows, ensure_ascii=False)


async def test_runner_tool_loop_executes_deferred_write_after_schema_success():
    env = await build_env()
    p1 = env["ids"]["p1"]
    r3_audit_before = len(await audit_rows(env))
    provider = MockProvider([
        {
            "text": "",
            "usage": _usage(20, 5, 0.0001),
            "tool_calls": [
                {
                    "id": "call_1", "name": "read_entity",
                    "arguments": {
                        "entity": "mold_project",
                        "fields": ["mold_no", "status", "customer_phone"],
                        "filters": {"mold_no": "M-001"}, "limit": 5,
                    },
                },
                {
                    "id": "call_2", "name": "update_ai_summary",
                    "arguments": {
                        "entity": "mold_project", "id": p1,
                        "field": "ai_summary", "summary": "自动摘要：进行中",
                    },
                },
            ],
        },
        {
            "text": json.dumps({
                "summary": "完成",
                "citations": [{"entity": "mold_project", "record_id": p1, "mold_no": "M-001"}],
            }, ensure_ascii=False),
            "usage": _usage(30, 10, 0.0002),
        },
    ])
    runner = make_runner(env, provider)
    result = await runner.run(
        "G1", trigger_type="manual", trigger_source="test",
        input_context={"preload": False},
    )
    assert result.status == "success"
    assert result.output["summary"] == "完成"
    assert result.tool_rounds == 1 and result.schema_repairs == 0
    assert result.usage["input_tokens"] == 50 and result.usage["output_tokens"] == 15
    assert result.usage["cost"] == pytest.approx(0.0003)

    assert len(result.tool_calls) == 2
    read_entry, write_entry = result.tool_calls
    assert read_entry["name"] == "read_entity" and read_entry["ok"] is True
    assert read_entry["deferred"] is False
    assert read_entry["result"]["records"][0]["mold_no"] == "M-001"
    assert read_entry["result"]["records"][0]["customer_phone"] == "***"
    assert write_entry["name"] == "update_ai_summary"
    assert write_entry["deferred"] is True and write_entry["ok"] is True
    assert write_entry["result"]["ok"] is True
    assert write_entry["result"]["record"]["ai_summary"] == "自动摘要：进行中"

    assert len(result.write_results) == 1
    assert result.write_results[0]["name"] == "update_ai_summary"
    assert result.write_results[0]["ok"] is True

    rows = await list_rows(env["adapter"], env["ctx"], env["refs"]["mold_project"])
    p1_row = next(r for r in rows if r["id"] == p1)
    assert p1_row["ai_summary"] == "自动摘要：进行中"

    # evidence came from the actual read tool call, not from preload
    ev = [e for e in result.evidence if e["entity"] == "mold_project"]
    assert len(ev) == 1 and ev[0]["main_object_code"] == "M-001"
    assert p1 in ev[0]["platform_link"]

    # second LLM call saw tool results (redacted) for both calls
    assert len(provider.calls) == 2
    second_messages = provider.calls[1]["messages"]
    tool_msgs = [m for m in second_messages if m["role"] == "tool"]
    assert [m["tool_call_id"] for m in tool_msgs] == ["call_1", "call_2"]
    deferred_payload = json.loads(tool_msgs[1]["content"])
    assert deferred_payload["ok"] is True and deferred_payload["deferred"] is True
    dumped = json.dumps(second_messages, ensure_ascii=False)
    assert "13800000000" not in dumped and "***" in dumped

    new_audits = (await audit_rows(env))[r3_audit_before:]
    write_audits = [r for r in new_audits if r.get("action") == "update_ai_summary"]
    assert len(write_audits) == 1 and write_audits[0]["result"] == "success"
    assert write_audits[0]["source_ref"] == result.run_id
    assert write_audits[0]["actor_type"] == "ai_agent"
    run_audits = [r for r in new_audits if r.get("action") == "agent.run"]
    assert len(run_audits) == 1 and run_audits[0]["result"] == "success"
    assert json.loads(run_audits[0]["after_json"])["tool_rounds"] == 1


async def test_runner_max_tool_rounds_fails_and_skips_writeback():
    env = await build_env()
    p1 = env["ids"]["p1"]
    provider = MockProvider()
    alerts = []

    async def handler(messages, tools=None, response_format=None, **kwargs):
        n = len(provider.calls)
        if n == 1:
            return {
                "text": "", "usage": _usage(10, 5),
                "tool_calls": [
                    {
                        "id": "w1", "name": "update_ai_summary",
                        "arguments": {
                            "entity": "mold_project", "id": p1,
                            "field": "ai_summary", "summary": "应被跳过",
                        },
                    },
                    {
                        "id": "r1", "name": "read_entity",
                        "arguments": {"entity": "mold_project", "limit": 1},
                    },
                ],
            }
        return {
            "text": "", "usage": _usage(10, 5),
            "tool_calls": [{
                "id": f"r{n}", "name": "read_entity",
                "arguments": {"entity": "mold_project", "limit": 1},
            }],
        }

    async def on_alert(payload):
        alerts.append(payload)

    provider._handler = handler
    runner = make_runner(env, provider, alert_handler=on_alert)
    result = await runner.run("G1", input_context={"preload": False}, max_tool_rounds=2)

    assert result.status == "failed"
    assert result.alert is True
    assert any("max_tool_rounds exceeded (limit=2)" in e for e in result.errors)
    assert result.tool_rounds == 2
    assert len(result.tool_calls) == 3  # w1, r1, r2 (third response rejected before execution)
    assert len(provider.calls) == 3
    assert result.usage["input_tokens"] == 30 and result.usage["output_tokens"] == 15

    rows = await list_rows(env["adapter"], env["ctx"], env["refs"]["mold_project"])
    p1_row = next(r for r in rows if r["id"] == p1)
    assert p1_row["ai_summary"] == "初始摘要"
    assert result.write_results == []
    assert not [r for r in await audit_rows(env) if r.get("action") == "update_ai_summary"]

    b13 = await list_rows(env["adapter"], env["ctx"], env["refs"]["base_agent_run"])
    assert len(b13) == 1 and b13[0]["status"] == "failed"
    assert "max_tool_rounds" in b13[0]["error"]
    assert b13[0]["output_json"] is None

    assert len(runner.alerts) == 1 and alerts == runner.alerts
    assert alerts[0]["type"] == "agent_run_failed"
    assert alerts[0]["agent_code"] == "G1" and alerts[0]["run_id"] == result.run_id
    run_audits = [r for r in await audit_rows(env) if r.get("action") == "agent.run"]
    assert len(run_audits) == 1 and run_audits[0]["result"] == "failed"


async def test_runner_schema_repair_then_writeback():
    env = await build_env()
    p1 = env["ids"]["p1"]
    provider = MockProvider([
        {
            "text": "", "usage": _usage(10, 2, 0.00001),
            "tool_calls": [{
                "id": "w1", "name": "update_ai_summary",
                "arguments": {
                    "entity": "mold_project", "id": p1,
                    "field": "ai_summary", "summary": "修复后写入",
                },
            }],
        },
        {"text": '{"summary": 123}', "usage": _usage(10, 2, 0.00001)},
        {"text": "not json at all", "usage": _usage(10, 2, 0.00001)},
        {"text": '```json\n{"summary": "修复成功", "citations": []}\n```', "usage": _usage(10, 2, 0.00001)},
    ])
    runner = make_runner(env, provider)
    result = await runner.run("G1", input_context={"preload": False})

    assert result.status == "success"
    assert result.output == {"summary": "修复成功", "citations": []}
    assert result.schema_repairs == 2
    assert result.tool_rounds == 1
    assert len(provider.calls) == 4
    assert result.usage["input_tokens"] == 40 and result.usage["output_tokens"] == 8

    # initial loop call offers tools; repair calls do not
    assert provider.calls[1]["tools"]
    assert provider.calls[2]["tools"] is None and provider.calls[3]["tools"] is None
    repair_msg_1 = provider.calls[2]["messages"][-1]
    repair_msg_2 = provider.calls[3]["messages"][-1]
    assert repair_msg_1["role"] == "user" and "failed output validation" in repair_msg_1["content"]
    assert repair_msg_2["role"] == "user" and "failed output validation" in repair_msg_2["content"]
    assert "summary" in repair_msg_1["content"]

    # deferred write applied only after repaired output passed validation
    rows = await list_rows(env["adapter"], env["ctx"], env["refs"]["mold_project"])
    p1_row = next(r for r in rows if r["id"] == p1)
    assert p1_row["ai_summary"] == "修复后写入"
    assert len(result.write_results) == 1 and result.write_results[0]["ok"] is True
    assert result.tool_calls[0]["deferred"] is True and result.tool_calls[0]["ok"] is True

    run_audits = [r for r in await audit_rows(env) if r.get("action") == "agent.run"]
    assert json.loads(run_audits[0]["after_json"])["schema_repairs"] == 2
    b13 = await list_rows(env["adapter"], env["ctx"], env["refs"]["base_agent_run"])
    assert b13[0]["status"] == "success"
    assert json.loads(b13[0]["output_json"])["summary"] == "修复成功"


async def test_runner_schema_failed_skips_writeback_and_alerts():
    env = await build_env()
    p1 = env["ids"]["p1"]
    provider = MockProvider([
        {
            "text": "", "usage": _usage(10, 2),
            "tool_calls": [{
                "id": "w1", "name": "update_ai_summary",
                "arguments": {
                    "entity": "mold_project", "id": p1,
                    "field": "ai_summary", "summary": "不应写入",
                },
            }],
        },
        {"text": '{"summary": 1}', "usage": _usage(10, 2)},
        {"text": "still not json", "usage": _usage(10, 2)},
        {"text": "nope", "usage": _usage(10, 2)},
    ])
    runner = make_runner(env, provider)
    result = await runner.run("G1", input_context={"preload": False})

    assert result.status == "schema_failed"
    assert result.alert is True and result.output is None
    assert result.schema_repairs == 2
    assert len(provider.calls) == 4
    assert any("output_schema_validation_failed after 2 repairs" in e for e in result.errors)
    assert provider.calls[2]["tools"] is None and provider.calls[3]["tools"] is None

    rows = await list_rows(env["adapter"], env["ctx"], env["refs"]["mold_project"])
    p1_row = next(r for r in rows if r["id"] == p1)
    assert p1_row["ai_summary"] == "初始摘要"
    assert result.write_results == []
    assert not [r for r in await audit_rows(env) if r.get("action") == "update_ai_summary"]

    b13 = await list_rows(env["adapter"], env["ctx"], env["refs"]["base_agent_run"])
    assert len(b13) == 1 and b13[0]["status"] == "schema_failed"
    assert "output_schema_validation_failed" in b13[0]["error"]
    assert b13[0]["output_json"] is None
    assert len(runner.alerts) == 1
    assert runner.alerts[0]["type"] == "agent_run_schema_failed"
    run_audits = [r for r in await audit_rows(env) if r.get("action") == "agent.run"]
    assert run_audits[0]["result"] == "failed"
    assert json.loads(run_audits[0]["after_json"])["status"] == "schema_failed"


async def test_runner_llm_error_timeout_token_budget_and_max_tokens():
    env = await build_env()

    # LLM error -> failed + alert + B13 failed
    def raise_err(messages, tools=None, response_format=None, **kwargs):
        raise LLMError("LLM_HTTP_ERROR", "upstream boom", status_code=500)

    provider = MockProvider(handler=raise_err)
    runner = make_runner(env, provider)
    result = await runner.run("G1", input_context={"preload": False})
    assert result.status == "failed" and result.alert is True
    assert any("LLM_HTTP_ERROR: upstream boom" in e for e in result.errors)
    assert len(provider.calls) == 1
    assert len(runner.alerts) == 1 and runner.alerts[0]["type"] == "agent_run_failed"
    b13 = await list_rows(env["adapter"], env["ctx"], env["refs"]["base_agent_run"])
    assert b13[0]["status"] == "failed" and "LLM_HTTP_ERROR" in b13[0]["error"]
    assert b13[0]["finished_at"] is not None

    # timeout enforcement
    class SlowProvider(MockProvider):
        async def complete(self, messages, tools=None, response_format=None, **kwargs):
            self.calls.append({"messages": messages, "tools": tools,
                               "response_format": response_format, "kwargs": kwargs})
            await asyncio.sleep(0.5)
            return LLMResponse(text='{"summary": "late"}')

    slow = SlowProvider()
    slow_runner = make_runner(env, slow)
    t0 = time.monotonic()
    timed = await slow_runner.run("G1", input_context={"preload": False}, timeout_seconds=0.05)
    elapsed = time.monotonic() - t0
    assert elapsed < 0.45
    assert timed.status == "failed" and timed.alert is True
    assert any("LLM_TIMEOUT" in e for e in timed.errors)
    assert len(slow.calls) == 1

    # token budget exceeded
    budget_provider = MockProvider([
        {"text": '{"summary": "ok"}', "usage": _usage(100, 50)},
    ])
    budget_runner = make_runner(env, budget_provider)
    budget = await budget_runner.run("G1", input_context={"preload": False}, max_total_tokens=100)
    assert budget.status == "failed" and budget.alert is True
    assert any("token budget exceeded" in e for e in budget.errors)
    assert budget.usage["input_tokens"] == 100 and budget.usage["output_tokens"] == 50
    b13_rows = await list_rows(env["adapter"], env["ctx"], env["refs"]["base_agent_run"])
    budget_b13 = next(r for r in b13_rows if r["run_id"] == budget.run_id)
    assert budget_b13["status"] == "failed" and budget_b13["token_input"] == 100

    # explicit max_tokens override is forwarded to the provider
    provider_ok = MockProvider(['{"summary": "ok"}'])
    runner_ok = make_runner(env, provider_ok)
    ok = await runner_ok.run("G1", input_context={"preload": False}, max_tokens=123)
    assert ok.status == "success"
    assert provider_ok.calls[0]["kwargs"]["max_tokens"] == 123


async def test_runner_qa_mode_role_gate_read_only_and_agent_validation():
    env = await build_env()
    p1 = env["ids"]["p1"]
    provider = MockProvider(['{"summary": "无相关记录", "citations": []}'])
    runner = make_runner(env, provider)

    with pytest.raises(AppError) as exc_info:
        await runner.run("G4")
    assert exc_info.value.code == ErrorCode.FORBIDDEN and exc_info.value.status_code == 403
    with pytest.raises(AppError) as exc_info:
        await runner.run("ZZZ")
    assert exc_info.value.code == ErrorCode.NOT_FOUND and exc_info.value.status_code == 404
    with pytest.raises(AppError) as exc_info:
        await runner.run("G1", qa_mode=True, input_context={"question": "q"})
    assert exc_info.value.code == ErrorCode.FORBIDDEN and exc_info.value.status_code == 403
    with pytest.raises(AppError) as exc_info:
        await runner.run("G1", qa_mode=True, actor_roles=["R3"], input_context={"question": "q"})
    assert exc_info.value.code == ErrorCode.FORBIDDEN
    with pytest.raises(AppError) as exc_info:
        await runner.run("G2", qa_mode=True, actor_roles=["R1"], input_context={"question": "q"})
    assert exc_info.value.code == ErrorCode.FORBIDDEN
    assert provider.calls == []
    assert await list_rows(env["adapter"], env["ctx"], env["refs"]["base_agent_run"]) == []

    # successful QA run: read-only tools only, no preload, no context secrets leaked
    qa_provider = MockProvider(['{"summary": "无相关记录", "citations": []}'])
    qa_runner = make_runner(env, qa_provider)
    qa_result = await qa_runner.run(
        "G1", qa_mode=True, actor_roles=["R1"], trigger_source="actor:u1",
        input_context={"question": "有哪些模具？", "secret_token": "s3cr3t"},
    )
    assert qa_result.status == "success"
    assert qa_result.trigger_type == "qa" and qa_result.report_type == "问答"
    call = qa_provider.calls[0]
    assert {t["name"] for t in call["tools"]} == set(READ_TOOLS)
    assert not ({t["name"] for t in call["tools"]} & set(WRITE_TOOLS))
    user_text = call["messages"][1]["content"]
    assert "question: 有哪些模具？" in user_text
    assert "无相关记录" in user_text
    assert "untrusted_data" not in user_text
    assert "s3cr3t" not in json.dumps(call["messages"], ensure_ascii=False)

    # QA write tool calls are blocked and audited, no record changed
    write_provider = MockProvider([
        {
            "text": "",
            "tool_calls": [{
                "id": "w1", "name": "update_ai_summary",
                "arguments": {
                    "entity": "mold_project", "id": p1,
                    "field": "ai_summary", "summary": "QA不应写",
                },
            }],
        },
        '{"summary": "只读回答", "citations": []}',
    ])
    write_runner = make_runner(env, write_provider)
    write_result = await write_runner.run(
        "G1", qa_mode=True, actor_roles=["R2"], input_context={"question": "改摘要"},
    )
    assert write_result.status == "success"
    assert {t["name"] for t in write_provider.calls[0]["tools"]} == set(READ_TOOLS)
    assert len(write_result.tool_calls) == 1
    entry = write_result.tool_calls[0]
    assert entry["ok"] is False and entry["error"]["code"] == "WRITE_FORBIDDEN"
    assert write_result.write_results == []
    rows = await list_rows(env["adapter"], env["ctx"], env["refs"]["mold_project"])
    p1_row = next(r for r in rows if r["id"] == p1)
    assert p1_row["ai_summary"] == "初始摘要"
    tool_msgs = [m for m in write_provider.calls[1]["messages"] if m["role"] == "tool"]
    assert len(tool_msgs) == 1
    payload = json.loads(tool_msgs[0]["content"])
    assert payload["ok"] is False and payload["error"]["code"] == "WRITE_FORBIDDEN"
    denied = [
        r for r in await audit_rows(env)
        if r.get("source_ref") == write_result.run_id and r.get("result") == "denied"
    ]
    assert len(denied) == 1
    assert denied[0]["action"] == "update_ai_summary" and denied[0]["reason"] == "QA_READ_ONLY"


async def test_runner_denied_tool_calls_are_recoverable_and_audited():
    env = await build_env()
    provider = MockProvider([
        {
            "text": "",
            "tool_calls": [
                {
                    "id": "w1", "name": "create_outbox_notification",
                    "arguments": {"rule_node": "r", "recipients": ["u1"], "template_code": "T"},
                },
                {
                    "id": "b1", "name": "read_entity",
                    "arguments": {"entity": "base_operation_log"},
                },
            ],
        },
        '{"summary": "继续完成"}',
    ])
    runner = make_runner(env, provider)
    result = await runner.run("G3", input_context={"preload": False})
    assert result.status == "success"
    assert result.output == {"summary": "继续完成"}
    assert provider.calls[0]["kwargs"]["max_tokens"] == 1024  # no limits in G3 -> default
    assert result.tool_rounds == 1
    assert len(result.tool_calls) == 2
    assert [e["ok"] for e in result.tool_calls] == [False, False]
    assert result.tool_calls[0]["error"]["code"] == "WRITE_FORBIDDEN"
    assert result.tool_calls[1]["error"]["code"] == "FORBIDDEN"
    assert result.write_results == []
    assert await list_rows(env["adapter"], env["ctx"], env["refs"]["base_notification_outbox"]) == []
    tool_msgs = [m for m in provider.calls[1]["messages"] if m["role"] == "tool"]
    assert len(tool_msgs) == 2
    assert "WRITE_FORBIDDEN" in tool_msgs[0]["content"]
    assert "FORBIDDEN" in tool_msgs[1]["content"]
    denied = [
        r for r in await audit_rows(env)
        if r.get("source_ref") == result.run_id and r.get("result") == "denied"
    ]
    assert {r["action"] for r in denied} == {"create_outbox_notification", "read_entity"}
    assert len(denied) == 2


async def test_prompt_resolution_file_registry_and_traversal(tmp_path):
    env = await build_env()
    base = tmp_path / "prompts"
    base.mkdir()
    (base / "g1.md").write_text("FILE PROMPT G1", encoding="utf-8")
    (tmp_path / "outside-secret.txt").write_text("OUTSIDE SECRET", encoding="utf-8")

    defs = copy.deepcopy(env["definitions"])
    g1 = next(a for a in defs["agents"]["agents"] if a["key"] == "G1")
    g1.pop("prompt")
    g1["prompt_file"] = "g1.md"
    g1["prompt_version"] = "9.9.9"
    provider = MockProvider(['{"summary": "ok"}'])
    runner = AgentRunner(
        adapter=env["adapter"], ctx=env["ctx"], definitions=defs,
        llm_provider=provider, table_refs=env["refs"],
        b13_table_ref=env["refs"]["base_agent_run"],
        audit_table_ref=env["refs"]["base_operation_log"],
        prompts_dir=str(base),
    )
    result = await runner.run("G1", input_context={"preload": False})
    assert result.status == "success"
    assert result.prompt_version == "9.9.9"
    assert "FILE PROMPT G1" in provider.calls[0]["messages"][0]["content"]

    # PromptRegistry fallback with its own version when agent has none
    defs2 = copy.deepcopy(defs)
    g1b = next(a for a in defs2["agents"]["agents"] if a["key"] == "G1")
    g1b.pop("prompt_file", None)
    g1b.pop("prompt_version", None)
    registry = PromptRegistry({"G1": {"prompt": "REGISTRY PROMPT G1", "version": "reg-1"}})
    provider2 = MockProvider(['{"summary": "ok"}'])
    runner2 = AgentRunner(
        adapter=env["adapter"], ctx=env["ctx"], definitions=defs2,
        llm_provider=provider2, table_refs=env["refs"],
        b13_table_ref=env["refs"]["base_agent_run"],
        audit_table_ref=env["refs"]["base_operation_log"],
        prompt_registry=registry,
    )
    result2 = await runner2.run("G1", input_context={"preload": False})
    assert result2.status == "success"
    assert result2.prompt_version == "reg-1"
    assert "REGISTRY PROMPT G1" in provider2.calls[0]["messages"][0]["content"]

    # registry hash version helper
    auto = PromptRegistry()
    auto.register("A", "hello")
    assert auto.prompt("A") == "hello"
    assert auto.version("A") == f"sha256:{PromptRegistry.prompt_hash('hello')}"

    # path traversal is ignored; fallback version is content hash
    text, version = resolve_prompt(
        "X", {"prompt_file": "../outside-secret.txt"}, prompts_dir=str(base),
    )
    assert "OUTSIDE SECRET" not in text
    assert version.startswith("sha256:")


async def test_runner_feedback_updates_b13_and_audits():
    env = await build_env()
    provider = MockProvider(['{"summary": "ok"}'])
    runner = make_runner(env, provider)
    result = await runner.run("G1", input_context={"preload": False})
    assert result.status == "success"
    run_id = result.run_id
    b13_id = result.b13_write["record_id"]

    out = await runner.feedback(run_id, "accept", note="不错", actor={"id": "u9"})
    assert out["ok"] is True
    assert out["feedback_type"] == "accept" and out["feedback_note"] == "不错"
    assert out["record_id"] == b13_id
    assert out["b13_write"]["record_id"] == b13_id and out["b13_write"]["feedback_type"] == "accept"
    rows = await list_rows(env["adapter"], env["ctx"], env["refs"]["base_agent_run"])
    row = next(r for r in rows if r["id"] == b13_id)
    assert row["feedback_type"] == "accept" and row["feedback_note"] == "不错"

    audits = [r for r in await audit_rows(env) if r.get("action") == "agent.feedback"]
    assert len(audits) == 1
    assert audits[0]["actor_type"] == "human" and audits[0]["actor_id"] == "u9"
    assert audits[0]["source_ref"] == run_id and audits[0]["result"] == "success"
    assert json.loads(audits[0]["after_json"]) == {"feedback_type": "accept", "feedback_note": "不错"}

    out2 = await runner.feedback(run_id, "rejected", note="不准")
    assert out2["feedback_type"] == "reject"
    out3 = await runner.feedback(run_id, "corrected", note="已修正", actor="u10")
    assert out3["feedback_type"] == "correct"
    rows = await list_rows(env["adapter"], env["ctx"], env["refs"]["base_agent_run"])
    row = next(r for r in rows if r["id"] == b13_id)
    assert row["feedback_type"] == "correct" and row["feedback_note"] == "已修正"
    audits = [r for r in await audit_rows(env) if r.get("action") == "agent.feedback"]
    assert audits[-1]["actor_id"] == "u10"

    # a fresh runner instance (process restart) can still locate the B13 record
    runner2 = make_runner(env, MockProvider())
    out4 = await runner2.feedback(run_id, "accept", note="重启后")
    assert out4["record_id"] == b13_id
    rows = await list_rows(env["adapter"], env["ctx"], env["refs"]["base_agent_run"])
    row = next(r for r in rows if r["id"] == b13_id)
    assert row["feedback_type"] == "accept" and row["feedback_note"] == "重启后"

    with pytest.raises(AppError) as exc_info:
        await runner.feedback(run_id, "meh")
    assert exc_info.value.code == ErrorCode.VALIDATION_ERROR and exc_info.value.status_code == 422
    with pytest.raises(AppError) as exc_info:
        await runner.feedback("", "accept")
    assert exc_info.value.code == ErrorCode.VALIDATION_ERROR
    with pytest.raises(AppError) as exc_info:
        await runner.feedback("run_missing", "accept")
    assert exc_info.value.code == ErrorCode.NOT_FOUND and exc_info.value.status_code == 404


# ---------------------------------------------------------------------------
# Providers
# ---------------------------------------------------------------------------

async def test_anthropic_provider_request_conversion_response_and_cost():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["api_key"] = request.headers.get("x-api-key")
        captured["version"] = request.headers.get("anthropic-version")
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json={
            "model": "claude-sonnet-5",
            "content": [
                {"type": "text", "text": "hello "},
                {"type": "tool_use", "id": "toolu_1", "name": "read_entity",
                 "input": {"entity": "mold_project", "limit": 2}},
            ],
            "usage": {"input_tokens": 1000, "output_tokens": 500},
            "stop_reason": "tool_use",
        })

    provider = AnthropicProvider(api_key="sk-ant-test", transport=httpx.MockTransport(handler))
    messages = [
        {"role": "system", "content": "sys prompt"},
        {"role": "user", "content": "question"},
        {"role": "assistant", "content": "",
         "tool_calls": [{"id": "toolu_0", "name": "read_entity", "arguments": {"entity": "mold_project"}}]},
        {"role": "tool", "tool_call_id": "toolu_0", "name": "read_entity", "content": '{"ok": true}'},
    ]
    tools = [{"name": "read_entity", "description": "read",
              "parameters": {"type": "object", "properties": {"entity": {"type": "string"}}}}]
    schema = {"type": "object", "properties": {"summary": {"type": "string"}}, "required": ["summary"]}
    resp = await provider.complete(
        messages, tools=tools,
        response_format={"type": "json_schema", "name": "g1_output", "schema": schema},
        max_tokens=321,
    )

    assert captured["url"] == "https://api.anthropic.com/v1/messages"
    assert captured["api_key"] == "sk-ant-test" and captured["version"] == "2023-06-01"
    body = captured["body"]
    assert body["model"] == "claude-sonnet-5" and body["max_tokens"] == 321
    assert "sys prompt" in body["system"]
    assert "Respond with strict JSON only" in body["system"]
    assert json.dumps(schema) in body["system"]
    assert body["messages"][0] == {"role": "user", "content": "question"}
    assert body["messages"][1] == {
        "role": "assistant",
        "content": [{"type": "tool_use", "id": "toolu_0", "name": "read_entity",
                     "input": {"entity": "mold_project"}}],
    }
    assert body["messages"][2] == {
        "role": "user",
        "content": [{"type": "tool_result", "tool_use_id": "toolu_0", "content": '{"ok": true}'}],
    }
    assert body["tools"] == [{
        "name": "read_entity", "description": "read",
        "input_schema": {"type": "object", "properties": {"entity": {"type": "string"}}},
    }]
    assert resp.text == "hello "
    assert resp.tool_calls == [{
        "id": "toolu_1", "name": "read_entity",
        "arguments": {"entity": "mold_project", "limit": 2},
    }]
    assert resp.usage["input_tokens"] == 1000 and resp.usage["output_tokens"] == 500
    assert resp.usage["cost"] == pytest.approx(1000 * 3 / 1_000_000 + 500 * 15 / 1_000_000)
    assert resp.finish_reason == "tool_use" and resp.model == "claude-sonnet-5"


async def test_anthropic_provider_retries_timeout_and_error_mapping():
    async def fake_sleep(delay):
        delays.append(delay)

    # retry 500 twice, then succeed; max_retries capped at 2
    requests = []
    delays = []

    def handler_500_then_ok(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if len(requests) < 3:
            return httpx.Response(500, text="server error")
        return httpx.Response(200, json={
            "content": [{"type": "text", "text": "ok"}],
            "usage": {"input_tokens": 1, "output_tokens": 1},
        })

    provider = AnthropicProvider(
        api_key="k", transport=httpx.MockTransport(handler_500_then_ok),
        max_retries=5, retry_base_delay=0.1, sleep=fake_sleep,
    )
    resp = await provider.complete([{"role": "user", "content": "hi"}])
    assert resp.text == "ok"
    assert len(requests) == 3 and delays == [0.1, 0.2]

    # always 500 -> LLM_HTTP_ERROR after 2 retries (3 attempts)
    requests = []
    delays = []

    def handler_500(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(500, text="down")

    provider = AnthropicProvider(
        api_key="k", transport=httpx.MockTransport(handler_500),
        retry_base_delay=0.1, sleep=fake_sleep,
    )
    with pytest.raises(LLMError) as exc_info:
        await provider.complete([{"role": "user", "content": "hi"}])
    err = exc_info.value
    assert err.code == "LLM_HTTP_ERROR" and err.retryable is True
    assert err.status_code == 500 and err.attempts == 3
    assert len(requests) == 3 and delays == [0.1, 0.2]

    # timeout -> retried then LLM_TIMEOUT
    requests = []
    delays = []

    def handler_timeout(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        raise httpx.ReadTimeout("timeout", request=request)

    provider = AnthropicProvider(
        api_key="k", transport=httpx.MockTransport(handler_timeout),
        retry_base_delay=0.05, sleep=fake_sleep,
    )
    with pytest.raises(LLMError) as exc_info:
        await provider.complete([{"role": "user", "content": "hi"}])
    err = exc_info.value
    assert err.code == "LLM_TIMEOUT" and err.retryable is True and err.attempts == 3
    assert len(requests) == 3 and delays == [0.05, 0.1]

    # 4xx and 429 are not retried
    for status, code in ((400, "LLM_HTTP_ERROR"), (429, "LLM_RATE_LIMITED")):
        requests = []
        delays = []

        def handler_4xx(request: httpx.Request, status=status) -> httpx.Response:
            requests.append(request)
            return httpx.Response(status, text="err")

        provider = AnthropicProvider(
            api_key="k", transport=httpx.MockTransport(handler_4xx),
            retry_base_delay=0.05, sleep=fake_sleep,
        )
        with pytest.raises(LLMError) as exc_info:
            await provider.complete([{"role": "user", "content": "hi"}])
        err = exc_info.value
        assert err.code == code and err.retryable is False
        assert err.status_code == status and err.attempts == 1
        assert len(requests) == 1 and delays == []

    # missing API key -> no request made
    requests = []

    def handler_unused(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"content": []})

    provider = AnthropicProvider(transport=httpx.MockTransport(handler_unused))
    with pytest.raises(LLMError) as exc_info:
        await provider.complete([{"role": "user", "content": "hi"}])
    assert exc_info.value.code == "LLM_NOT_CONFIGURED" and requests == []

    # non-JSON 200 body -> LLM_INVALID_RESPONSE
    provider = AnthropicProvider(
        api_key="k",
        transport=httpx.MockTransport(lambda r: httpx.Response(200, text="<html>oops</html>")),
    )
    with pytest.raises(LLMError) as exc_info:
        await provider.complete([{"role": "user", "content": "hi"}])
    assert exc_info.value.code == "LLM_INVALID_RESPONSE"


async def test_openai_provider_request_conversion_tool_calls_usage_and_errors():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["auth"] = request.headers.get("authorization")
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json={
            "model": "gpt-4o-mini",
            "choices": [{
                "message": {
                    "role": "assistant", "content": None,
                    "tool_calls": [{
                        "id": "call_1", "type": "function",
                        "function": {
                            "name": "read_entity",
                            "arguments": json.dumps({"entity": "mold_project", "limit": 2}),
                        },
                    }],
                },
                "finish_reason": "tool_calls",
            }],
            "usage": {"prompt_tokens": 200, "completion_tokens": 50},
        })

    provider = OpenAICompatibleProvider(
        api_key="sk-test", base_url="https://llm.example/v1/",
        transport=httpx.MockTransport(handler), model="gpt-4o-mini",
    )
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": "",
         "tool_calls": [{"id": "call_0", "name": "read_entity", "arguments": {"entity": "mold_project"}}]},
        {"role": "tool", "tool_call_id": "call_0", "name": "read_entity", "content": "{}"},
    ]
    tools = [{"name": "read_entity", "description": "read", "parameters": {"type": "object"}}]
    schema = {"type": "object", "properties": {"summary": {"type": "string"}}}
    resp = await provider.complete(
        messages, tools=tools,
        response_format={"type": "json_schema", "name": "g1_output", "schema": schema},
        max_tokens=111,
    )

    assert captured["url"] == "https://llm.example/v1/chat/completions"
    assert captured["auth"] == "Bearer sk-test"
    body = captured["body"]
    assert body["model"] == "gpt-4o-mini" and body["max_tokens"] == 111
    assert body["messages"] == [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "q"},
        {
            "role": "assistant", "content": None,
            "tool_calls": [{
                "id": "call_0", "type": "function",
                "function": {
                    "name": "read_entity",
                    "arguments": json.dumps({"entity": "mold_project"}),
                },
            }],
        },
        {"role": "tool", "tool_call_id": "call_0", "content": "{}"},
    ]
    assert body["tools"] == [{
        "type": "function",
        "function": {"name": "read_entity", "description": "read", "parameters": {"type": "object"}},
    }]
    assert body["response_format"] == {
        "type": "json_schema",
        "json_schema": {"name": "g1_output", "schema": schema, "strict": True},
    }
    assert resp.text == ""
    assert resp.tool_calls == [{
        "id": "call_1", "name": "read_entity",
        "arguments": {"entity": "mold_project", "limit": 2},
    }]
    assert resp.usage["input_tokens"] == 200 and resp.usage["output_tokens"] == 50
    assert resp.usage["cost"] == pytest.approx(200 * 0.15 / 1_000_000 + 50 * 0.6 / 1_000_000)
    assert resp.finish_reason == "tool_calls" and resp.model == "gpt-4o-mini"

    bad = OpenAICompatibleProvider(
        api_key="k",
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"choices": []})),
    )
    with pytest.raises(LLMError) as exc_info:
        await bad.complete([{"role": "user", "content": "hi"}])
    assert exc_info.value.code == "LLM_INVALID_RESPONSE"


async def test_mock_provider_queue_handler_and_factory(monkeypatch):
    provider = MockProvider([
        "plain",
        {"content": "dict", "usage": {"input_tokens": 7, "output_tokens": 3, "cost": 0.5}},
        {"text": "", "tool_calls": [{
            "id": "c1", "name": "read_entity",
            "arguments": '{"entity": "mold_project"}',
        }]},
        LLMResponse(text="resp", tool_calls=[{
            "id": "c2", "name": "search_records", "arguments": {"q": "x"},
        }]),
        {"raise": "oops"},
    ])
    r1 = await provider.complete([{"role": "user", "content": "1"}])
    assert r1.text == "plain"
    r2 = await provider.complete(
        [{"role": "user", "content": "2"}], tools=[{"name": "t"}],
        response_format={"type": "json_schema"},
    )
    assert r2.text == "dict"
    assert r2.usage == {"input_tokens": 7, "output_tokens": 3, "cost": 0.5}
    r3 = await provider.complete([])
    assert r3.tool_calls == [{"id": "c1", "name": "read_entity", "arguments": {"entity": "mold_project"}}]
    r4 = await provider.complete([])
    assert r4.text == "resp"
    assert r4.tool_calls == [{"id": "c2", "name": "search_records", "arguments": {"q": "x"}}]
    with pytest.raises(LLMError, match="oops"):
        await provider.complete([])
    with pytest.raises(LLMError) as exc_info:
        await provider.complete([])
    assert exc_info.value.code == "MOCK_EXHAUSTED"
    assert len(provider.calls) == 6
    assert provider.calls[1]["tools"] == [{"name": "t"}]
    assert provider.calls[1]["response_format"] == {"type": "json_schema"}

    default_exc = MockProvider(default_exception=LLMError("LLM_TIMEOUT", "t"))
    with pytest.raises(LLMError) as exc_info:
        await default_exc.complete([])
    assert exc_info.value.code == "LLM_TIMEOUT"

    def handler(messages, **kwargs):
        return {"text": "handled:" + str(kwargs.get("max_tokens"))}

    sync_provider = MockProvider(handler=handler)
    assert (await sync_provider.complete([], max_tokens=9)).text == "handled:9"

    async def async_handler(messages, **kwargs):
        return LLMResponse(text="async-handled")

    async_provider = MockProvider(handler=async_handler)
    async_provider.queue("queued-first")
    assert (await async_provider.complete([])).text == "queued-first"
    assert (await async_provider.complete([])).text == "async-handled"
    assert FakeProvider is MockProvider

    # factory
    instance = MockProvider()
    assert get_llm_provider(None, instance) is instance
    custom = SimpleNamespace(complete=lambda *a, **k: None)
    assert get_llm_provider(None, custom) is custom
    mock = get_llm_provider(None, "mock", responses=["hi"])
    assert isinstance(mock, MockProvider) and mock.name == "mock"
    assert isinstance(get_llm_provider(None, "fake"), MockProvider)

    monkeypatch.setenv("TEST_ANTHROPIC_KEY", "sk-from-env")
    settings = SimpleNamespace(
        llm_provider="anthropic", llm_api_key="env:TEST_ANTHROPIC_KEY",
        llm_model="claude-custom", llm_base_url="https://proxy.example",
        llm_timeout_seconds=12, llm_max_retries=1,
    )
    anth = get_llm_provider(settings)
    assert isinstance(anth, AnthropicProvider)
    assert anth.api_key == "sk-from-env" and anth.model == "claude-custom"
    assert anth.base_url == "https://proxy.example"
    assert anth.timeout_seconds == 12 and anth.max_retries == 1

    oai = get_llm_provider(None, "openai_compatible", api_key="k",
                           base_url="https://x/v1", model="m")
    assert isinstance(oai, OpenAICompatibleProvider)
    assert oai.model == "m" and oai.base_url == "https://x/v1"
    with pytest.raises(ValueError):
        get_llm_provider(None, "nope")
