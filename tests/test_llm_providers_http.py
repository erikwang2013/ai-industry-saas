"""HTTP-level tests for Anthropic / OpenAI-compatible LLM providers."""
from __future__ import annotations

import json
import logging

import httpx
import pytest

from app.v1.agents.providers import (
    AnthropicProvider, LLMError, OpenAICompatibleProvider, _normalize_usage,
)

SECRET = "sk-ant-super-secret-value"
OPENAI_SECRET = "sk-openai-super-secret-value"


def _anthropic_ok(text: str = "ok", input_tokens: int = 10, output_tokens: int = 5) -> dict:
    return {
        "model": "claude-sonnet-5",
        "content": [{"type": "text", "text": text}],
        "usage": {"input_tokens": input_tokens, "output_tokens": output_tokens},
        "stop_reason": "end_turn",
    }


def _openai_ok(text: str = "ok", prompt_tokens: int = 10, completion_tokens: int = 5) -> dict:
    return {
        "model": "gpt-4o-mini",
        "choices": [{
            "message": {"role": "assistant", "content": text},
            "finish_reason": "stop",
        }],
        "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens},
    }


def _messages() -> list[dict]:
    return [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "first"},
        {"role": "user", "content": "second"},
        {"role": "assistant", "content": "answer", "tool_calls": [
            {"id": "call_1", "name": "read_entity", "arguments": {"entity": "mold_project"}},
        ]},
        {"role": "tool", "tool_call_id": "call_1", "name": "read_entity", "content": '{"ok": true}'},
        {"role": "tool", "tool_call_id": "call_2", "name": "lookup", "content": "row"},
    ]


# --- request shape ----------------------------------------------------------

async def test_anthropic_request_url_headers_payload_and_tool_schema():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["headers"] = dict(request.headers)
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json=_anthropic_ok())

    provider = AnthropicProvider(
        api_key=SECRET, base_url="https://api.anthropic.com/", model="claude-custom",
        transport=httpx.MockTransport(handler),
        extra_headers={"x-trace-id": "trace-1"},
    )
    tools = [{
        "type": "function",
        "function": {
            "name": "read_entity",
            "description": "read a table",
            "parameters": {"type": "object", "properties": {"entity": {"type": "string"}}},
        },
    }]
    schema = {"type": "object", "properties": {"summary": {"type": "string"}}}
    await provider.complete(
        _messages(), tools=tools,
        response_format={"type": "json_schema", "name": "g1_output", "schema": schema},
        max_tokens=256, temperature=0.2,
    )

    assert captured["url"] == "https://api.anthropic.com/v1/messages"
    headers = {k.lower(): v for k, v in captured["headers"].items()}
    assert headers["x-api-key"] == SECRET
    assert headers["anthropic-version"] == "2023-06-01"
    assert headers["content-type"].startswith("application/json")
    assert headers["x-trace-id"] == "trace-1"

    body = captured["body"]
    assert body["model"] == "claude-custom" and body["max_tokens"] == 256
    assert body["temperature"] == 0.2
    assert "sys" in body["system"]
    assert "Respond with strict JSON only" in body["system"]
    assert json.dumps(schema, ensure_ascii=False) in body["system"]
    assert body["messages"][0] == {"role": "user", "content": "first\nsecond"}
    assert body["messages"][1] == {
        "role": "assistant",
        "content": [
            {"type": "text", "text": "answer"},
            {"type": "tool_use", "id": "call_1", "name": "read_entity",
             "input": {"entity": "mold_project"}},
        ],
    }
    assert body["messages"][2] == {
        "role": "user",
        "content": [
            {"type": "tool_result", "tool_use_id": "call_1", "content": '{"ok": true}'},
            {"type": "tool_result", "tool_use_id": "call_2", "content": "row"},
        ],
    }
    assert body["tools"] == [{
        "name": "read_entity",
        "description": "read a table",
        "input_schema": {"type": "object", "properties": {"entity": {"type": "string"}}},
    }]


async def test_openai_request_url_headers_payload_and_tool_schema():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["headers"] = dict(request.headers)
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json=_openai_ok())

    provider = OpenAICompatibleProvider(
        api_key=OPENAI_SECRET, base_url="https://llm.example/v1/", model="m-1",
        transport=httpx.MockTransport(handler),
        extra_headers={"x-tenant": "t1"},
    )
    tools = [{
        "name": "read_entity", "description": "read",
        "input_schema": {"type": "object", "properties": {"entity": {"type": "string"}}},
    }]
    schema = {"type": "object", "properties": {"summary": {"type": "string"}}}
    await provider.complete(
        _messages(), tools=tools,
        response_format={"type": "json_schema", "name": "g1_output", "schema": schema},
        max_tokens=128, temperature=0,
    )

    assert captured["url"] == "https://llm.example/v1/chat/completions"
    headers = {k.lower(): v for k, v in captured["headers"].items()}
    assert headers["authorization"] == f"Bearer {OPENAI_SECRET}"
    assert headers["content-type"].startswith("application/json")
    assert headers["x-tenant"] == "t1"

    body = captured["body"]
    assert body["model"] == "m-1" and body["max_tokens"] == 128
    assert body["temperature"] == 0
    assert body["messages"][0] == {"role": "system", "content": "sys"}
    assert body["messages"][1] == {"role": "user", "content": "first"}
    assert body["messages"][2] == {"role": "user", "content": "second"}
    assert body["messages"][3] == {
        "role": "assistant", "content": "answer",
        "tool_calls": [{
            "id": "call_1", "type": "function",
            "function": {"name": "read_entity",
                         "arguments": json.dumps({"entity": "mold_project"})},
        }],
    }
    assert body["messages"][4] == {
        "role": "tool", "tool_call_id": "call_1", "content": '{"ok": true}'}
    assert body["messages"][5] == {"role": "tool", "tool_call_id": "call_2", "content": "row"}
    assert body["tools"] == [{
        "type": "function",
        "function": {"name": "read_entity", "description": "read",
                     "parameters": {"type": "object", "properties": {"entity": {"type": "string"}}}},
    }]
    assert body["response_format"] == {
        "type": "json_schema",
        "json_schema": {"name": "g1_output", "schema": schema, "strict": True},
    }


# --- response parsing -------------------------------------------------------

async def test_anthropic_response_text_tool_calls_usage_and_custom_cost():
    payload = {
        "model": "claude-sonnet-5",
        "content": [
            {"type": "text", "text": "part-1 "},
            {"type": "text", "text": "part-2"},
            {"type": "tool_use", "id": "toolu_9", "name": "write_record",
             "input": {"table": "t", "values": {"a": 1}}},
            {"type": "unknown", "text": "ignored"},
        ],
        "usage": {"input_tokens": 2000, "output_tokens": 1000},
        "stop_reason": "tool_use",
    }
    provider = AnthropicProvider(
        api_key=SECRET,
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json=payload)),
        price_input_per_mtok=2.0, price_output_per_mtok=8.0,
    )
    resp = await provider.complete([{"role": "user", "content": "hi"}])
    assert resp.text == "part-1 part-2"
    assert resp.tool_calls == [{
        "id": "toolu_9", "name": "write_record",
        "arguments": {"table": "t", "values": {"a": 1}},
    }]
    assert resp.usage == {"input_tokens": 2000, "output_tokens": 1000, "cost": 0.012}
    assert resp.finish_reason == "tool_use" and resp.model == "claude-sonnet-5"
    assert resp.raw == payload
    assert SECRET not in json.dumps(resp.usage) and SECRET not in str(resp.raw)


async def test_openai_response_text_parts_tool_calls_usage_and_custom_cost():
    payload = {
        "model": "gpt-4o-mini",
        "choices": [{
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": "hello "},
                            {"type": "output_text", "text": "world"}],
                "tool_calls": [
                    {"id": "call_a", "type": "function",
                     "function": {"name": "read_entity", "arguments": '{"entity": "t"}'}},
                    {"id": "call_b", "type": "function",
                     "function": {"name": "bad_json", "arguments": "{oops"}},
                    {"id": "call_c", "type": "function",
                     "function": {"name": "empty_args", "arguments": ""}},
                ],
            },
            "finish_reason": "tool_calls",
        }],
        "usage": {"prompt_tokens": 400, "completion_tokens": 100},
    }
    provider = OpenAICompatibleProvider(
        api_key=OPENAI_SECRET,
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json=payload)),
        price_input_per_mtok=1.0, price_output_per_mtok=4.0,
    )
    resp = await provider.complete([{"role": "user", "content": "hi"}])
    assert resp.text == "hello world"
    assert resp.tool_calls == [
        {"id": "call_a", "name": "read_entity", "arguments": {"entity": "t"}},
        {"id": "call_b", "name": "bad_json", "arguments": {"_invalid_json": "{oops"}},
        {"id": "call_c", "name": "empty_args", "arguments": {}},
    ]
    assert resp.usage == {"input_tokens": 400, "output_tokens": 100, "cost": 0.0008}
    assert resp.finish_reason == "tool_calls" and resp.model == "gpt-4o-mini"
    assert resp.raw == payload
    assert OPENAI_SECRET not in json.dumps(resp.usage) and OPENAI_SECRET not in str(resp.raw)


# --- retry / timeout / error mapping ---------------------------------------

@pytest.mark.parametrize("cls,model_kwargs,ok_factory", [
    (AnthropicProvider, {"api_key": SECRET}, _anthropic_ok),
    (OpenAICompatibleProvider, {"api_key": OPENAI_SECRET}, _openai_ok),
])
async def test_http_5xx_retries_and_timeout_retries_with_backoff(cls, model_kwargs, ok_factory):
    delays: list[float] = []

    async def fake_sleep(delay):
        delays.append(delay)

    responses = [500, 502]
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if responses:
            return httpx.Response(responses.pop(0), text="temporary")
        return httpx.Response(200, json=ok_factory("recovered"))

    provider = cls(
        **model_kwargs, transport=httpx.MockTransport(handler),
        retry_base_delay=0.05, sleep=fake_sleep,
    )
    resp = await provider.complete([{"role": "user", "content": "hi"}])
    assert resp.text == "recovered"
    assert len(requests) == 3 and delays == [0.05, 0.1]

    timeouts = {"count": 0}

    def timeout_handler(request: httpx.Request) -> httpx.Response:
        timeouts["count"] += 1
        raise httpx.ReadTimeout("timed out", request=request)

    delays.clear()
    provider = cls(
        **model_kwargs, transport=httpx.MockTransport(timeout_handler),
        retry_base_delay=0.04, sleep=fake_sleep, timeout_seconds=3.0,
    )
    with pytest.raises(LLMError) as exc_info:
        await provider.complete([{"role": "user", "content": "hi"}])
    err = exc_info.value
    assert err.code == "LLM_TIMEOUT" and err.retryable is True
    assert err.attempts == 3 and timeouts["count"] == 3
    assert delays == [0.04, 0.08]
    assert "3.0" in err.message


@pytest.mark.parametrize("cls,secret", [
    (AnthropicProvider, SECRET),
    (OpenAICompatibleProvider, OPENAI_SECRET),
])
async def test_transport_error_retries_and_redacts_secret(cls, secret):
    delays: list[float] = []
    attempts = {"count": 0}

    async def fake_sleep(delay):
        delays.append(delay)

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        raise httpx.ConnectError(f"connect failed while sending {secret}", request=request)

    provider = cls(
        api_key=secret, transport=httpx.MockTransport(handler),
        retry_base_delay=0.01, sleep=fake_sleep,
    )
    with pytest.raises(LLMError) as exc_info:
        await provider.complete([{"role": "user", "content": "hi"}])
    err = exc_info.value
    assert err.code == "LLM_TRANSPORT_ERROR" and err.retryable is True
    assert err.attempts == 3 and attempts["count"] == 3
    assert delays == [0.01, 0.02]
    assert secret not in str(err)
    assert secret not in json.dumps(err.to_dict())
    assert "[redacted]" in err.message


@pytest.mark.parametrize("cls,secret,ok_factory", [
    (AnthropicProvider, SECRET, _anthropic_ok),
    (OpenAICompatibleProvider, OPENAI_SECRET, _openai_ok),
])
async def test_http_401_429_5xx_error_mapping_and_secret_redaction(
    cls, secret, ok_factory, caplog,
):
    async def fake_sleep(delay):
        return None

    for status, expected_code, expected_retryable, expected_attempts in (
        (401, "LLM_HTTP_ERROR", False, 1),
        (429, "LLM_RATE_LIMITED", False, 1),
        (500, "LLM_HTTP_ERROR", True, 3),
        (503, "LLM_HTTP_ERROR", True, 3),
    ):
        calls = {"count": 0}

        def handler(request: httpx.Request, status=status) -> httpx.Response:
            calls["count"] += 1
            body = f"upstream failure for key {secret}: " + ("x" * 500)
            return httpx.Response(status, text=body)

        provider = cls(
            api_key=secret, transport=httpx.MockTransport(handler),
            retry_base_delay=0.01, sleep=fake_sleep,
        )
        with caplog.at_level(logging.DEBUG):
            with pytest.raises(LLMError) as exc_info:
                await provider.complete([{"role": "user", "content": "hi"}])
        err = exc_info.value
        assert err.code == expected_code
        assert err.retryable is expected_retryable
        assert err.status_code == status
        assert err.attempts == expected_attempts
        assert calls["count"] == expected_attempts
        assert secret not in str(err)
        assert secret not in err.message
        assert secret not in json.dumps(err.to_dict())
        assert secret not in caplog.text
        assert len(err.message) < 420  # body truncated after redaction

    # Retry<=2 cap and max_retries=0 short-circuit
    calls = {"count": 0}

    def always_500(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        return httpx.Response(500, text="down")

    capped = cls(
        api_key=secret, transport=httpx.MockTransport(always_500),
        max_retries=9, retry_base_delay=0.0, sleep=fake_sleep,
    )
    with pytest.raises(LLMError) as exc_info:
        await capped.complete([{"role": "user", "content": "hi"}])
    assert exc_info.value.attempts == 3 and calls["count"] == 3
    calls["count"] = 0
    no_retry = cls(
        api_key=secret, transport=httpx.MockTransport(always_500),
        max_retries=0, retry_base_delay=0.0, sleep=fake_sleep,
    )
    with pytest.raises(LLMError) as exc_info:
        await no_retry.complete([{"role": "user", "content": "hi"}])
    assert exc_info.value.attempts == 1 and calls["count"] == 1
    assert exc_info.value.retryable is True


async def test_http_401_openai_and_invalid_json_error_do_not_leak_secret(caplog):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text=f"bad authorization: Bearer {OPENAI_SECRET}")

    provider = OpenAICompatibleProvider(
        api_key=OPENAI_SECRET, transport=httpx.MockTransport(handler),
    )
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(LLMError) as exc_info:
            await provider.complete([{"role": "user", "content": "hi"}])
    err = exc_info.value
    assert err.code == "LLM_HTTP_ERROR" and err.status_code == 401
    assert err.retryable is False and err.attempts == 1
    assert OPENAI_SECRET not in str(err) and "[redacted]" in err.message
    assert OPENAI_SECRET not in caplog.text


# --- client injection / aclose ---------------------------------------------

async def test_injected_client_is_used_and_aclose_leaves_it_open():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["path"] = request.url.path
        captured["timeout"] = request.extensions.get("timeout")
        return httpx.Response(200, json=_anthropic_ok("injected"))

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider = AnthropicProvider(api_key=SECRET, client=client, timeout_seconds=7.5)
    resp = await provider.complete([{"role": "user", "content": "hi"}])
    assert resp.text == "injected"
    assert captured["path"] == "/v1/messages"
    assert captured["timeout"]["read"] == 7.5

    await provider.aclose()
    assert client.is_closed is False
    assert (await provider.complete([{"role": "user", "content": "again"}])).text == "injected"
    await client.aclose()
    assert client.is_closed is True


async def test_transport_only_provider_creates_and_closes_per_call_client():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(200, json=_openai_ok("ok"))

    provider = OpenAICompatibleProvider(
        api_key=OPENAI_SECRET, transport=httpx.MockTransport(handler),
    )
    assert (await provider.complete([{"role": "user", "content": "1"}])).text == "ok"
    assert (await provider.complete([{"role": "user", "content": "2"}])).text == "ok"
    await provider.aclose()
    assert calls == ["/v1/chat/completions", "/v1/chat/completions"]


def test_normalize_usage_prefers_explicit_cost_and_handles_missing_fields():
    assert _normalize_usage(None) == {"input_tokens": 0, "output_tokens": 0, "cost": 0.0}
    assert _normalize_usage({"prompt_tokens": 7, "completion_tokens": 3, "cost": 0.25}) == {
        "input_tokens": 7, "output_tokens": 3, "cost": 0.25,
    }
    assert _normalize_usage({"input_tokens": 7, "output_tokens": 3}, cost=1.5)["cost"] == 1.5
