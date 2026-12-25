"""Tests for QAService (P3-BE-22): role gate, citations, read-only, sanitization."""
from __future__ import annotations

import copy
import json

import pytest

from app.v1.agents.providers import LLMError, MockProvider
from app.v1.agents.qa import NO_EVIDENCE_ANSWER, QAService, sanitize_output
from app.v1.agents.tools import READ_TOOLS, WRITE_TOOLS
from app.errors import AppError, ErrorCode
from test_tools import OUTPUT_SCHEMA, audit_rows, build_env, list_rows


def make_qa(env, provider, **kwargs):
    kwargs.setdefault("table_refs", env["refs"])
    kwargs.setdefault("b13_table_ref", env["refs"]["base_agent_run"])
    kwargs.setdefault("audit_table_ref", env["refs"]["base_operation_log"])
    return QAService(
        adapter=env["adapter"], ctx=env["ctx"], definitions=env["definitions"],
        llm_provider=provider, **kwargs,
    )


async def test_qa_management_role_answer_evidence_citations_b13_and_feedback():
    env = await build_env()
    p2, p3 = env["ids"]["p2"], env["ids"]["p3"]
    answer = "当前有2个加工中模具：M-002、M-003。"
    provider = MockProvider([
        {
            "text": "",
            "tool_calls": [{
                "id": "r1", "name": "read_entity",
                "arguments": {
                    "entity": "mold_project",
                    "fields": ["mold_no", "mold_name", "status", "customer_phone"],
                    "filters": {"status": "加工中"}, "limit": 10,
                },
            }],
        },
        {
            "text": json.dumps({
                "summary": answer,
                "citations": [
                    {"entity": "mold_project", "record_id": p2, "mold_no": "M-002"},
                    {"entity": "mold_project", "record_id": p3, "mold_no": "M-003"},
                ],
            }, ensure_ascii=False),
        },
    ])
    qa = make_qa(env, provider)
    result = await qa.ask("哪些模具在加工中？", actor_roles=["R1"], actor={"id": "u1"})

    assert result["answer"] == answer
    assert result["status"] == "success"
    assert result["evidence_count"] == 2
    assert result["errors"] == [] and result["dropped_citations"] == []
    assert len(result["citations"]) == 2
    by_id = {c["record_id"]: c for c in result["citations"]}
    assert set(by_id) == {p2, p3}
    for rid, code in ((p2, "M-002"), (p3, "M-003")):
        citation = by_id[rid]
        assert set(citation) == {"entity", "record_id", "main_object_code", "platform_link"}
        assert citation["entity"] == "mold_project" and citation["main_object_code"] == code
        assert env["refs"]["mold_project"].table_id in citation["platform_link"]
        assert rid in citation["platform_link"]
        assert citation["platform_link"].startswith("/api/v1/platform/dingtalk/")
    assert result["agent_run_id"].startswith("run_")

    assert len(provider.calls) == 2
    first = provider.calls[0]
    assert {t["name"] for t in first["tools"]} == set(READ_TOOLS)
    assert not ({t["name"] for t in first["tools"]} & set(WRITE_TOOLS))
    user_msg = first["messages"][1]["content"]
    assert "哪些模具在加工中？" in user_msg
    assert "untrusted_data" not in user_msg
    tool_msgs = [m for m in provider.calls[1]["messages"] if m["role"] == "tool"]
    assert len(tool_msgs) == 1 and "***" in tool_msgs[0]["content"]
    all_msgs = json.dumps(provider.calls, ensure_ascii=False)
    for raw_phone in ("13800000000", "13900000000", "13800000001"):
        assert raw_phone not in all_msgs

    # B13 record + B12 audit
    b13 = await list_rows(env["adapter"], env["ctx"], env["refs"]["base_agent_run"])
    assert len(b13) == 1
    row = b13[0]
    assert row["run_id"] == result["agent_run_id"]
    assert row["agent_code"] == "G1"
    assert row["trigger_type"] == "qa" and row["trigger_source"] == "actor:u1"
    assert row["report_type"] == "问答" and row["status"] == "success"
    assert json.loads(row["output_json"])["summary"] == answer
    run_audits = [r for r in await audit_rows(env) if r.get("action") == "agent.run"]
    assert len(run_audits) == 1
    assert run_audits[0]["source_ref"] == result["agent_run_id"]
    assert run_audits[0]["trigger_type"] == "qa" and run_audits[0]["qa_mode"] is True
    assert run_audits[0]["result"] == "success"

    # feedback writes B13 + B12
    fb = await qa.feedback(result["agent_run_id"], "accept", note="有帮助", actor={"id": "mgr1"})
    assert fb["feedback_type"] == "accept" and fb["record_id"] == row["id"]
    b13_after = await list_rows(env["adapter"], env["ctx"], env["refs"]["base_agent_run"])
    assert b13_after[0]["feedback_type"] == "accept"
    assert b13_after[0]["feedback_note"] == "有帮助"
    fb_audits = [r for r in await audit_rows(env) if r.get("action") == "agent.feedback"]
    assert len(fb_audits) == 1 and fb_audits[0]["actor_id"] == "mgr1"
    with pytest.raises(AppError) as exc_info:
        await qa.feedback(result["agent_run_id"], "bad")
    assert exc_info.value.code == ErrorCode.VALIDATION_ERROR


async def test_qa_non_management_denied_audited_and_llm_not_called():
    env = await build_env()
    provider = MockProvider(['{"summary": "不应调用"}'])
    qa = make_qa(env, provider)

    role_cases = [
        (None, {"actor_id": "u5"}, []),
        ([], {}, []),
        (["R3"], {}, ["R3"]),
        ("R3", {}, ["R3"]),
        (None, {"actor": {"id": "u6", "roles": ["R3"]}}, ["R3"]),
    ]
    for idx, (roles, kwargs, expected_roles) in enumerate(role_cases):
        with pytest.raises(AppError) as exc_info:
            await qa.ask("机密问题", actor_roles=roles, run_id=f"run_denied_{idx}", **kwargs)
        assert exc_info.value.code == ErrorCode.FORBIDDEN
        assert exc_info.value.status_code == 403
        assert exc_info.value.details["required_roles"] == ["R1", "R2"]
        assert exc_info.value.details["actor_roles"] == expected_roles

    # role gate precedes question validation
    with pytest.raises(AppError) as exc_info:
        await qa.ask("", actor_roles=["R3"])
    assert exc_info.value.code == ErrorCode.FORBIDDEN

    assert provider.calls == []
    assert await list_rows(env["adapter"], env["ctx"], env["refs"]["base_agent_run"]) == []
    assert len(qa.audit_log) == len(role_cases) + 1
    entry = qa.audit_log[0]
    assert entry["action"] == "qa.ask" and entry["result"] == "denied"
    assert entry["reason"] == "QA_FORBIDDEN_ROLE"
    assert entry["agent_code"] == "G1" and entry["actor_id"] == "u5"
    assert entry["question"] == "机密问题"
    assert entry["required_roles"] == ["R1", "R2"]
    assert entry["actor_roles"] == []
    assert qa.audit_log[4]["actor_id"] == "u6"
    assert qa.audit_log[4]["actor_roles"] == ["R3"]

    audits = [r for r in await audit_rows(env) if r.get("action") == "qa.ask"]
    assert len(audits) == len(role_cases) + 1
    assert all(r["actor_type"] == "human" and r["result"] == "denied" for r in audits)
    assert all(r["reason"] == "QA_FORBIDDEN_ROLE" and r["object_type"] == "qa_request" for r in audits)
    first_audit = next(r for r in audits if r.get("request_id") == "run_denied_0")
    assert first_audit["source_ref"] == "run_denied_0"
    assert first_audit["required_roles"] == ["R1", "R2"]
    assert not [r for r in await audit_rows(env) if r.get("action") == "agent.run"]

    # permitted role + empty question -> validation error, still no LLM/B13
    with pytest.raises(AppError) as exc_info:
        await qa.ask("   ", actor_roles=["R1"])
    assert exc_info.value.code == ErrorCode.VALIDATION_ERROR
    assert exc_info.value.status_code == 422
    assert provider.calls == []
    assert await list_rows(env["adapter"], env["ctx"], env["refs"]["base_agent_run"]) == []


async def test_qa_accepts_role_from_actor_mapping_and_roles_kwarg_no_evidence_forced():
    env = await build_env()
    provider = MockProvider([
        '{"summary": "无相关记录", "citations": []}',
        '{"summary": "无相关记录", "citations": []}',
    ])
    qa = make_qa(env, provider)
    r1 = await qa.ask("问题一", actor={"id": "u1", "roles": ["R2"]})
    r2 = await qa.ask("问题二", roles="R1")
    for res in (r1, r2):
        assert res["status"] == "success"
        assert res["answer"] == NO_EVIDENCE_ANSWER == "无相关记录"
        assert res["citations"] == [] and res["evidence_count"] == 0
    assert len(provider.calls) == 2
    assert len(await list_rows(env["adapter"], env["ctx"], env["refs"]["base_agent_run"])) == 2


async def test_qa_invalid_unread_citations_dropped_and_valid_kept():
    env = await build_env()
    p1, p2, t1 = env["ids"]["p1"], env["ids"]["p2"], env["ids"]["t1"]
    provider = MockProvider([
        {"text": "", "tool_calls": [{
            "id": "r1", "name": "read_entity",
            "arguments": {
                "entity": "mold_project", "fields": ["mold_no", "status"],
                "filters": {"mold_no": "M-001"}, "limit": 5,
            },
        }]},
        {"text": json.dumps({
            "summary": "M-001 正在设计中。",
            "citations": [
                {"entity": "mold_project", "record_id": p1, "mold_no": "M-001"},
                {"entity": "mold_project", "record_id": "rec_fake", "mold_no": "M-FAKE"},
                {"entity": "mold_project", "record_id": p2, "mold_no": "M-002"},
                {"entity": "design_task", "record_id": t1, "mold_no": "M-001"},
                {"entity": "mold_project", "record_id": ""},
                {"entity": "ghost_entity", "record_id": "x"},
                {"entity": "mold_project", "record_id": p1},
            ],
        }, ensure_ascii=False)},
    ])
    qa = make_qa(env, provider)
    result = await qa.ask("哪些模具在设计中？", actor_roles=["R1"])
    assert result["status"] == "success"
    assert result["evidence_count"] == 1
    assert result["answer"] == "M-001 正在设计中。"
    assert len(result["citations"]) == 1
    citation = result["citations"][0]
    assert citation["entity"] == "mold_project"
    assert citation["record_id"] == p1 and citation["main_object_code"] == "M-001"
    assert len(result["dropped_citations"]) == 5
    assert any("dropped_invalid_citations: 5" in e for e in result["errors"])
    assert all(c["record_id"] != "rec_fake" for c in result["citations"])
    assert all(c["record_id"] != p2 for c in result["citations"])


async def test_qa_no_evidence_forces_no_records_and_never_fabricates():
    env = await build_env()
    provider = MockProvider([{
        "text": json.dumps({
            "summary": "模具 M-999 正在加工，负责人是张三。",
            "citations": [{"entity": "mold_project", "record_id": "rec_fake", "mold_no": "M-999"}],
        }, ensure_ascii=False),
    }])
    qa = make_qa(env, provider)
    result = await qa.ask("M-999 的负责人是谁？", actor_roles=["R1"])
    assert result["status"] == "success"
    assert result["evidence_count"] == 0
    assert result["answer"] == "无相关记录"
    assert result["citations"] == []
    assert "M-999" not in result["answer"] and "张三" not in result["answer"]
    assert len(result["dropped_citations"]) == 1
    assert any("dropped_invalid_citations: 1" in e for e in result["errors"])


async def test_qa_read_only_blocks_writes_and_sanitizes_answer():
    env = await build_env()
    p1 = env["ids"]["p1"]
    malicious = (
        '<script>alert("x")</script>M-001 正常 '
        '[点击](javascript:alert(1)) <img src=x onerror=alert(2)> '
        '[文档](https://example.com/doc)'
    )
    provider = MockProvider([
        {"text": "", "tool_calls": [
            {
                "id": "r1", "name": "read_entity",
                "arguments": {
                    "entity": "mold_project", "fields": ["mold_no", "status"],
                    "filters": {"mold_no": "M-001"}, "limit": 1,
                },
            },
            {
                "id": "w1", "name": "update_ai_summary",
                "arguments": {
                    "entity": "mold_project", "id": p1,
                    "field": "ai_summary", "summary": "QA不应写",
                },
            },
            {
                "id": "w2", "name": "create_outbox_notification",
                "arguments": {"rule_node": "r", "recipients": ["u1"], "template_code": "T"},
            },
        ]},
        {"text": json.dumps({
            "summary": malicious,
            "citations": [{"entity": "mold_project", "record_id": p1, "mold_no": "M-001"}],
        }, ensure_ascii=False)},
    ])
    qa = make_qa(env, provider)
    result = await qa.ask("总结 M-001", actor_roles=["R1"])
    assert result["status"] == "success"
    assert result["evidence_count"] == 1
    assert len(result["citations"]) == 1 and result["citations"][0]["record_id"] == p1
    answer = result["answer"]
    for bad in ("<script", "javascript:", "onerror", "<img"):
        assert bad not in answer
    assert "M-001 正常" in answer and "点击" in answer
    assert "https://example.com/doc" in answer

    rows = await list_rows(env["adapter"], env["ctx"], env["refs"]["mold_project"])
    row = next(r for r in rows if r["id"] == p1)
    assert row["ai_summary"] == "初始摘要"
    assert await list_rows(env["adapter"], env["ctx"], env["refs"]["base_notification_outbox"]) == []
    assert env["adapter"]._ns(env["ctx"]).messages == []

    tool_msgs = [m for m in provider.calls[1]["messages"] if m["role"] == "tool"]
    assert len(tool_msgs) == 3
    payloads = [json.loads(m["content"]) for m in tool_msgs]
    assert payloads[0]["ok"] is True
    assert payloads[1]["error"]["code"] == "WRITE_FORBIDDEN"
    assert payloads[2]["error"]["code"] == "WRITE_FORBIDDEN"

    run_id = result["agent_run_id"]
    denied = [
        r for r in await audit_rows(env)
        if r.get("source_ref") == run_id and r.get("result") == "denied"
    ]
    assert {r["action"] for r in denied} == {"update_ai_summary", "create_outbox_notification"}
    assert all(r["reason"] == "QA_READ_ONLY" for r in denied)


def test_sanitize_output_strips_html_and_dangerous_urls():
    raw = (
        '<!-- c --><b>bold</b><script>bad()</script><iframe src="x"></iframe>'
        '<a href="javascript:alert(1)">link</a> [md](vbscript:msgbox(1)) '
        '[data](data:text/html,<script>1</script>) [ok](https://safe.example/p) '
        '![img](data:image/png;base64,AAA) end'
    )
    out = sanitize_output(raw)
    for bad in ("<!--", "<b>", "<script", "bad()", "<iframe", "<a ", "javascript:",
                "vbscript:", "data:text/html", "data:image"):
        assert bad not in out
    assert "bold" in out and "link" in out and "md" in out and "data" in out
    assert "ok" in out and "end" in out and "https://safe.example/p" in out
    assert "img" in out  # markdown image reduced to alt text
    assert sanitize_output("<SCRIPT>alert(1)</SCRIPT>ok") == "ok"
    assert sanitize_output("&lt;script&gt;alert(1)&lt;/script&gt;ok") == "alert(1)ok"
    assert sanitize_output(None) == "" and sanitize_output("  plain  ") == "plain"


async def test_qa_related_evidence_and_redaction_before_llm():
    env = await build_env()
    p1, pt1 = env["ids"]["p1"], env["ids"]["pt1"]
    provider = MockProvider([
        {"text": "", "tool_calls": [{
            "id": "d1", "name": "get_record_detail",
            "arguments": {"entity": "mold_project", "id": p1},
        }]},
        {"text": json.dumps({
            "summary": "M-001 属于客户 P-001。",
            "citations": [
                {"entity": "mold_project", "record_id": p1, "mold_no": "M-001"},
                {"entity": "base_partner_master", "record_id": pt1, "mold_no": "P-001"},
            ],
        }, ensure_ascii=False)},
    ])
    qa = make_qa(env, provider)
    result = await qa.ask(
        "M-001 属于哪个客户？",
        input_context={
            "actor_roles": ["R2"],  # role passed via context only
            "note": "n1",
            "password": "pw-secret-123",
            "api_key": "api-key-abc",
            "token": "tok-xyz",
        },
    )
    assert result["status"] == "success"
    assert result["evidence_count"] == 2
    cits = {c["entity"]: c for c in result["citations"]}
    assert set(cits) == {"mold_project", "base_partner_master"}
    assert cits["base_partner_master"]["record_id"] == pt1
    assert cits["base_partner_master"]["main_object_code"] == "P-001"
    assert env["refs"]["base_partner_master"].table_id in cits["base_partner_master"]["platform_link"]
    assert pt1 in cits["base_partner_master"]["platform_link"]

    dumped = json.dumps(provider.calls, ensure_ascii=False)
    for raw in ("13800000000", "boss@acme.test", "张工",
                "pw-secret-123", "api-key-abc", "tok-xyz"):
        assert raw not in dumped
    assert "actor_roles" not in dumped
    assert "***" in dumped
    tool_msgs = [m for m in provider.calls[1]["messages"] if m["role"] == "tool"]
    detail = json.loads(tool_msgs[0]["content"])
    assert detail["record"]["mold_no"] == "M-001"
    assert detail["record"]["customer_phone"] == "***"
    assert detail["related"]["customer"][0]["contact_info"] == "***"
    assert "张工" not in json.dumps(detail, ensure_ascii=False)

    b13 = await list_rows(env["adapter"], env["ctx"], env["refs"]["base_agent_run"])
    assert len(b13) == 1
    summary = b13[0]["input_summary"]
    assert "n1" in summary and "pw-secret-123" not in summary and "actor_roles" not in summary


async def test_qa_non_success_run_returns_empty_answer_and_no_fabrication():
    env = await build_env()
    provider = MockProvider(["not json", "still bad", "nope"])
    qa = make_qa(env, provider)
    result = await qa.ask("有多少模具？", actor_roles=["R1"])
    assert result["status"] == "schema_failed"
    assert result["answer"] == "" and result["citations"] == []
    assert result["evidence_count"] == 0
    assert any("output_schema_validation_failed" in e for e in result["errors"])
    assert len(provider.calls) == 3
    b13 = await list_rows(env["adapter"], env["ctx"], env["refs"]["base_agent_run"])
    assert b13[0]["status"] == "schema_failed" and b13[0]["error"]

    def boom(messages, **kwargs):
        raise LLMError("LLM_TIMEOUT", "timed out")

    qa2 = make_qa(env, MockProvider(handler=boom))
    result2 = await qa2.ask("再问一次", actor_roles=["R1"])
    assert result2["status"] == "failed"
    assert result2["answer"] == "" and result2["citations"] == []


async def test_qa_agent_selection_configurable_and_missing_definitions():
    env = await build_env()
    defs = copy.deepcopy(env["definitions"])
    defs["agents"]["agents"].append({
        "key": "QA2", "name": "经营问答", "triggers": ["qa"], "qa_roles": ["R9"],
        "read_entities": ["mold_project"], "write_tools": [], "prompt": "QA2 prompt",
        "output_schema": OUTPUT_SCHEMA,
    })
    provider = MockProvider([
        '{"summary": "无相关记录", "citations": []}',
        '{"summary": "无相关记录", "citations": []}',
    ])
    qa = QAService(
        adapter=env["adapter"], ctx=env["ctx"], definitions=defs, llm_provider=provider,
        table_refs=env["refs"], b13_table_ref=env["refs"]["base_agent_run"],
        audit_table_ref=env["refs"]["base_operation_log"], qa_agent_code="QA2",
    )
    assert qa.resolve_qa_agent_code() == "QA2"
    with pytest.raises(AppError) as exc_info:
        await qa.ask("R1 不能问 QA2", actor_roles=["R1"])
    assert exc_info.value.code == ErrorCode.FORBIDDEN
    assert provider.calls == []
    res = await qa.ask("R9 可以问 QA2", actor_roles=["R9"], actor_id="mgr9")
    assert res["status"] == "success" and res["answer"] == "无相关记录"
    b13 = await list_rows(env["adapter"], env["ctx"], env["refs"]["base_agent_run"])
    assert len(b13) == 1 and b13[0]["agent_code"] == "QA2"
    assert "QA2 prompt" in provider.calls[0]["messages"][0]["content"]

    default_qa = make_qa(env, MockProvider())
    assert default_qa.resolve_qa_agent_code() == "G1"

    missing_qa = QAService(
        adapter=env["adapter"], ctx=env["ctx"], definitions=env["definitions"],
        llm_provider=MockProvider(), table_refs=env["refs"],
        b13_table_ref=env["refs"]["base_agent_run"],
        audit_table_ref=env["refs"]["base_operation_log"], qa_agent_code="NOPE",
    )
    with pytest.raises(AppError) as exc_info:
        await missing_qa.ask("q", actor_roles=["R1"])
    assert exc_info.value.code == ErrorCode.NOT_FOUND and exc_info.value.status_code == 404

    no_agents = QAService(
        adapter=env["adapter"], ctx=env["ctx"],
        definitions={"entities": env["definitions"]["entities"]},
        llm_provider=MockProvider(), table_refs=env["refs"],
        b13_table_ref=env["refs"]["base_agent_run"],
        audit_table_ref=env["refs"]["base_operation_log"],
    )
    with pytest.raises(AppError) as exc_info:
        await no_agents.ask("q", actor_roles=["R1"])
    assert exc_info.value.code == ErrorCode.NOT_FOUND
