# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""LLM provider abstraction: Anthropic, OpenAI-compatible presets, Azure, Mock/Fake.

Provider presets (OpenAI/Claude/Gemini/Azure/Mistral/Groq/xAI, DeepSeek/Qwen/
Zhipu/Kimi/Doubao/Hunyuan/ERNIE/MiniMax/Spark/Baichuan/Yi, OpenRouter/
SiliconFlow/Ollama/custom) live in ``provider_catalog.py``; most use the shared
OpenAI-compatible transport. Canonical message format used by the runner:
- {"role": "system", "content": str}
- {"role": "user", "content": str}
- {"role": "assistant", "content": str, "tool_calls": [{"id", "name", "arguments": dict}]}
- {"role": "tool", "tool_call_id": str, "name": str, "content": str}

No provider SDK dependency: plain httpx.AsyncClient so tests can inject a
client/transport. Timeout 30s by default, retry <=2 on timeout/5xx.
"""
from __future__ import annotations

import asyncio
import copy
import inspect
import json
import os
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

from app import llm_usage
from app.errors import ErrorCode
from app.v1.agents.provider_catalog import (
    PROVIDER_PRESETS, canonical_provider_name, get_provider_preset,
    list_provider_presets, serialize_preset,
)

DEFAULT_TIMEOUT_SECONDS = 30.0
DEFAULT_MAX_RETRIES = 2
DEFAULT_MAX_TOKENS = 1024


class LLMError(Exception):
    """Normalized provider error. Codes: LLM_TIMEOUT, LLM_HTTP_ERROR, LLM_RATE_LIMITED,
    LLM_TRANSPORT_ERROR, LLM_INVALID_RESPONSE, LLM_NOT_CONFIGURED, MOCK_EXHAUSTED,
    LLM_BUDGET_EXCEEDED."""

    def __init__(
        self,
        code: str,
        message: str = "",
        *,
        retryable: bool = False,
        status_code: int = 0,
        attempts: int = 1,
    ) -> None:
        super().__init__(message or code)
        self.code = code
        self.message = message or code
        self.retryable = retryable
        self.status_code = status_code
        self.attempts = attempts

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code, "message": self.message,
            "retryable": self.retryable, "status_code": self.status_code,
            "attempts": self.attempts,
        }


def _normalize_usage(raw: Any, cost: float | None = None) -> dict[str, Any]:
    raw = raw if isinstance(raw, dict) else {}
    input_tokens = int(raw.get("input_tokens") or raw.get("prompt_tokens") or 0)
    output_tokens = int(raw.get("output_tokens") or raw.get("completion_tokens") or 0)
    raw_cost = raw.get("cost")
    if cost is None:
        cost = float(raw_cost) if isinstance(raw_cost, (int, float)) else 0.0
    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cost": float(cost or 0.0),
    }


@dataclass
class LLMResponse:
    text: str = ""
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    usage: dict[str, Any] = field(default_factory=lambda: {
        "input_tokens": 0, "output_tokens": 0, "cost": 0.0,
    })
    model: str = ""
    raw: Any = None
    finish_reason: str | None = None

    def __post_init__(self) -> None:
        self.text = self.text or ""
        self.tool_calls = normalize_tool_calls(self.tool_calls)
        self.usage = _normalize_usage(self.usage, self.usage.get("cost") if isinstance(self.usage, dict) else None)


def normalize_tool_calls(raw: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for idx, item in enumerate(raw or []):
        if not isinstance(item, dict):
            continue
        arguments = item.get("arguments", item.get("input", item.get("args", {})))
        if isinstance(arguments, str):
            try:
                parsed = json.loads(arguments)
                arguments = parsed if isinstance(parsed, dict) else {"value": parsed}
            except (ValueError, TypeError):
                arguments = {"_invalid_json": arguments}
        elif not isinstance(arguments, dict):
            arguments = {} if arguments is None else {"value": arguments}
        name = item.get("name") or (item.get("function") or {}).get("name") or ""
        call_id = item.get("id") or item.get("tool_call_id") or f"call_{idx + 1}"
        if not name:
            continue
        out.append({"id": str(call_id), "name": str(name), "arguments": arguments})
    return out


def resolve_secret_ref(value: Any) -> str | None:
    from app.secrets import resolve_secret_ref as _resolve

    return _resolve(value)


def _redact_secret(text: Any, secret: str | None) -> str:
    value = str(text)
    if secret:
        value = value.replace(secret, "[redacted]")
    return value


def _setting(settings: Any, *names: str, default: Any = None) -> Any:
    if settings is None:
        return default
    for name in names:
        value = getattr(settings, name, None)
        if value not in (None, ""):
            return value
    return default


class LLMProvider(ABC):
    name = "base"
    model = ""
    # True only on built-in providers that record their own usage; custom
    # duck-typed providers are recorded by the runner instead.
    _llm_usage_instrumented = False

    @property
    def supports_tools(self) -> bool:
        return True

    @abstractmethod
    async def complete(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None,
        response_format: Any = None, **kwargs: Any,
    ) -> LLMResponse:
        ...

    async def aclose(self) -> None:
        return None


def budget_error(provider_name: Any, model: Any, settings: Any = None) -> LLMError | None:
    """Return an LLMError when the monthly LLM budget is exhausted (no upstream call)."""
    reason = llm_usage.budget_exceeded(settings)
    if not reason:
        return None
    llm_usage.record_error(provider_name, model)
    return LLMError(
        ErrorCode.LLM_BUDGET_EXCEEDED, f"LLM monthly budget exceeded: {reason}",
        retryable=False, status_code=429,
    )


def _record_provider_success(provider_name: Any, model: Any, usage: Any) -> None:
    data = usage if isinstance(usage, dict) else {}
    llm_usage.record_usage(
        provider_name, model,
        input_tokens=data.get("input_tokens") or 0,
        output_tokens=data.get("output_tokens") or 0,
        cost_usd=data.get("cost") or 0.0,
    )


def _schema_from_response_format(response_format: Any) -> dict[str, Any] | None:
    if not isinstance(response_format, dict):
        return None
    if isinstance(response_format.get("schema"), dict):
        return response_format["schema"]
    json_schema = response_format.get("json_schema")
    if isinstance(json_schema, dict) and isinstance(json_schema.get("schema"), dict):
        return json_schema["schema"]
    if response_format.get("type") == "object" or "properties" in response_format:
        return response_format
    return None


class _HTTPLLMProvider(LLMProvider):
    default_base_url = ""
    default_model = ""
    default_price_input = 0.0
    default_price_output = 0.0
    requires_key = True
    _llm_usage_instrumented = True

    def __init__(
        self,
        *,
        api_key: Any = None,
        base_url: str | None = None,
        model: str | None = None,
        timeout_seconds: float | None = None,
        max_retries: int = DEFAULT_MAX_RETRIES,
        retry_base_delay: float = 0.2,
        client: httpx.AsyncClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        price_input_per_mtok: float | None = None,
        price_output_per_mtok: float | None = None,
        extra_headers: dict[str, str] | None = None,
        sleep: Callable[[float], Awaitable[Any]] | None = None,
        requires_key: bool | None = None,
        api_version: str | None = None,
    ) -> None:
        self.api_key = resolve_secret_ref(api_key)
        if requires_key is not None:
            self.requires_key = bool(requires_key)
        self.api_version = api_version
        self.base_url = (base_url or self.default_base_url).rstrip("/")
        self.model = model or self.default_model
        self.timeout_seconds = float(timeout_seconds if timeout_seconds is not None else DEFAULT_TIMEOUT_SECONDS)
        self.max_retries = max(0, min(int(max_retries), 2))
        self.retry_base_delay = float(retry_base_delay)
        self._client = client
        self._transport = transport
        self.price_input_per_mtok = float(
            price_input_per_mtok if price_input_per_mtok is not None else self.default_price_input
        )
        self.price_output_per_mtok = float(
            price_output_per_mtok if price_output_per_mtok is not None else self.default_price_output
        )
        self.extra_headers = dict(extra_headers or {})
        self._sleep = sleep or asyncio.sleep
        self._owns_client = False

    def _cost(self, input_tokens: int, output_tokens: int) -> float:
        return (
            input_tokens * self.price_input_per_mtok / 1_000_000
            + output_tokens * self.price_output_per_mtok / 1_000_000
        )

    def _headers(self) -> dict[str, str]:
        raise NotImplementedError

    def _payload(self, messages: list[dict[str, Any]], tools: Any, response_format: Any, kwargs: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError

    def _parse(self, data: Any) -> LLMResponse:
        raise NotImplementedError

    async def _post(self, path: str, body: dict[str, Any]) -> Any:
        url = f"{self.base_url}{path}"
        headers = self._headers()
        last_error: LLMError | None = None
        attempts = self.max_retries + 1
        for attempt in range(1, attempts + 1):
            try:
                if self._client is not None:
                    response = await self._client.request(
                        "POST", url, headers=headers, json=body, timeout=self.timeout_seconds
                    )
                else:
                    async with httpx.AsyncClient(
                        timeout=self.timeout_seconds, transport=self._transport,
                    ) as client:
                        response = await client.request("POST", url, headers=headers, json=body)
            except (httpx.TimeoutException, asyncio.TimeoutError) as exc:
                last_error = LLMError(
                    "LLM_TIMEOUT", f"LLM request timed out after {self.timeout_seconds}s",
                    retryable=True, attempts=attempt,
                )
                if attempt <= self.max_retries:
                    await self._sleep(self.retry_base_delay * (2 ** (attempt - 1)))
                    continue
                raise last_error from exc
            except httpx.TransportError as exc:
                last_error = LLMError(
                    "LLM_TRANSPORT_ERROR",
                    f"LLM transport error: {_redact_secret(exc, self.api_key)}",
                    retryable=True, attempts=attempt,
                )
                if attempt <= self.max_retries:
                    await self._sleep(self.retry_base_delay * (2 ** (attempt - 1)))
                    continue
                raise last_error from exc

            status = response.status_code
            if status >= 500:
                last_error = LLMError(
                    "LLM_HTTP_ERROR",
                    f"provider returned HTTP {status}: {_redact_secret(response.text, self.api_key)[:300]}",
                    retryable=True, status_code=status, attempts=attempt,
                )
                if attempt <= self.max_retries:
                    await self._sleep(self.retry_base_delay * (2 ** (attempt - 1)))
                    continue
                raise last_error
            if status == 429:
                raise LLMError(
                    "LLM_RATE_LIMITED",
                    f"provider rate limited (HTTP 429): {_redact_secret(response.text, self.api_key)[:300]}",
                    retryable=False, status_code=status, attempts=attempt,
                )
            if status >= 400:
                raise LLMError(
                    "LLM_HTTP_ERROR",
                    f"provider returned HTTP {status}: {_redact_secret(response.text, self.api_key)[:300]}",
                    retryable=False, status_code=status, attempts=attempt,
                )
            try:
                data = response.json()
            except ValueError as exc:
                raise LLMError(
                    "LLM_INVALID_RESPONSE", "provider returned a non-JSON response",
                    retryable=False, status_code=status, attempts=attempt,
                ) from exc
            if not isinstance(data, dict):
                raise LLMError(
                    "LLM_INVALID_RESPONSE", "provider returned an unexpected JSON shape",
                    retryable=False, status_code=status, attempts=attempt,
                )
            return data
        raise last_error or LLMError("LLM_HTTP_ERROR", "LLM request failed", attempts=attempts)

    async def complete(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None,
        response_format: Any = None, **kwargs: Any,
    ) -> LLMResponse:
        model_key = self.model or self.name
        error = budget_error(self.name, model_key, getattr(self, "_llm_settings", None))
        if error is not None:
            raise error
        try:
            if self.requires_key and not self.api_key:
                raise LLMError("LLM_NOT_CONFIGURED", f"{self.name} api key is not configured")
            if not self.base_url:
                raise LLMError("LLM_NOT_CONFIGURED", f"{self.name} base url is not configured")
            body = self._payload(messages, tools, response_format, kwargs)
            data = await self._post(self._path(), body)
            response = self._parse(data)
        except (Exception, asyncio.CancelledError):
            llm_usage.record_error(self.name, model_key)
            raise
        _record_provider_success(self.name, model_key, response.usage)
        return response

    def _path(self) -> str:
        raise NotImplementedError


class AnthropicProvider(_HTTPLLMProvider):
    name = "anthropic"
    default_base_url = "https://api.anthropic.com"
    default_model = "claude-sonnet-5"
    default_price_input = 3.0
    default_price_output = 15.0

    def _path(self) -> str:
        return "/v1/messages"

    def _headers(self) -> dict[str, str]:
        headers = {
            "x-api-key": self.api_key or "",
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        }
        headers.update(self.extra_headers)
        return headers

    def _payload(self, messages: list[dict[str, Any]], tools: Any, response_format: Any, kwargs: dict[str, Any]) -> dict[str, Any]:
        system_parts: list[str] = []
        converted: list[dict[str, Any]] = []
        for message in messages or []:
            role = message.get("role")
            content = message.get("content")
            if role == "system":
                if content:
                    system_parts.append(str(content))
                continue
            if role == "user":
                text = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False, default=str)
                if converted and converted[-1]["role"] == "user" and isinstance(converted[-1]["content"], str):
                    converted[-1]["content"] = f"{converted[-1]['content']}\n{text}"
                else:
                    converted.append({"role": "user", "content": text})
                continue
            if role == "assistant":
                blocks: list[dict[str, Any]] = []
                if content:
                    blocks.append({"type": "text", "text": str(content)})
                for tc in normalize_tool_calls(message.get("tool_calls")):
                    blocks.append({
                        "type": "tool_use", "id": tc["id"],
                        "name": tc["name"], "input": tc["arguments"],
                    })
                if not blocks:
                    blocks = [{"type": "text", "text": ""}]
                converted.append({"role": "assistant", "content": blocks})
                continue
            if role == "tool":
                block = {
                    "type": "tool_result",
                    "tool_use_id": str(message.get("tool_call_id") or message.get("id") or ""),
                    "content": content if isinstance(content, str) else json.dumps(content, ensure_ascii=False, default=str),
                }
                if (
                    converted and converted[-1]["role"] == "user"
                    and isinstance(converted[-1]["content"], list)
                    and all(b.get("type") == "tool_result" for b in converted[-1]["content"])
                ):
                    converted[-1]["content"].append(block)
                else:
                    converted.append({"role": "user", "content": [block]})
                continue

        schema = _schema_from_response_format(response_format)
        if schema is not None:
            system_parts.append(
                "Respond with strict JSON only (no markdown fences, no prose) matching this JSON schema: "
                + json.dumps(schema, ensure_ascii=False)
            )
        payload: dict[str, Any] = {
            "model": self.model,
            "max_tokens": int(kwargs.get("max_tokens") or DEFAULT_MAX_TOKENS),
            "messages": converted,
        }
        if system_parts:
            payload["system"] = "\n\n".join(system_parts)
        if tools:
            payload["tools"] = [
                {
                    "name": tool.get("name") or (tool.get("function") or {}).get("name"),
                    "description": tool.get("description") or (tool.get("function") or {}).get("description") or "",
                    "input_schema": tool.get("input_schema") or tool.get("parameters")
                    or (tool.get("function") or {}).get("parameters")
                    or {"type": "object", "properties": {}},
                }
                for tool in tools
            ]
        if kwargs.get("temperature") is not None:
            payload["temperature"] = kwargs["temperature"]
        return payload

    def _parse(self, data: Any) -> LLMResponse:
        blocks = data.get("content")
        if blocks is None:
            blocks = []
        if not isinstance(blocks, list):
            raise LLMError("LLM_INVALID_RESPONSE", "anthropic response content is not a list")
        texts: list[str] = []
        tool_calls: list[dict[str, Any]] = []
        for block in blocks:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "text":
                texts.append(str(block.get("text") or ""))
            elif btype == "tool_use":
                tool_calls.append({
                    "id": block.get("id") or "",
                    "name": block.get("name") or "",
                    "arguments": block.get("input") if isinstance(block.get("input"), dict) else {},
                })
        usage_raw = data.get("usage") or {}
        input_tokens = int(usage_raw.get("input_tokens") or 0)
        output_tokens = int(usage_raw.get("output_tokens") or 0)
        return LLMResponse(
            text="".join(texts), tool_calls=tool_calls,
            usage={"input_tokens": input_tokens, "output_tokens": output_tokens,
                   "cost": self._cost(input_tokens, output_tokens)},
            model=str(data.get("model") or self.model), raw=data,
            finish_reason=data.get("stop_reason"),
        )


class OpenAICompatibleProvider(_HTTPLLMProvider):
    name = "openai"
    default_base_url = "https://api.openai.com/v1"
    default_model = "gpt-4o-mini"
    default_price_input = 0.15
    default_price_output = 0.6

    def _path(self) -> str:
        return "/chat/completions"

    def _headers(self) -> dict[str, str]:
        headers = {"content-type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        headers.update(self.extra_headers)
        return headers

    def _payload(self, messages: list[dict[str, Any]], tools: Any, response_format: Any, kwargs: dict[str, Any]) -> dict[str, Any]:
        converted: list[dict[str, Any]] = []
        for message in messages or []:
            role = message.get("role")
            content = message.get("content")
            if role == "system":
                converted.append({"role": "system", "content": str(content or "")})
            elif role == "user":
                converted.append({
                    "role": "user",
                    "content": content if isinstance(content, (str, list)) else json.dumps(content, ensure_ascii=False, default=str),
                })
            elif role == "assistant":
                item: dict[str, Any] = {"role": "assistant", "content": content if content else None}
                calls = normalize_tool_calls(message.get("tool_calls"))
                if calls:
                    item["tool_calls"] = [
                        {
                            "id": tc["id"], "type": "function",
                            "function": {
                                "name": tc["name"],
                                "arguments": json.dumps(tc["arguments"], ensure_ascii=False, default=str),
                            },
                        }
                        for tc in calls
                    ]
                converted.append(item)
            elif role == "tool":
                converted.append({
                    "role": "tool",
                    "tool_call_id": str(message.get("tool_call_id") or message.get("id") or ""),
                    "content": content if isinstance(content, str) else json.dumps(content, ensure_ascii=False, default=str),
                })
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": converted,
            "max_tokens": int(kwargs.get("max_tokens") or DEFAULT_MAX_TOKENS),
        }
        if tools:
            payload["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": tool.get("name") or (tool.get("function") or {}).get("name"),
                        "description": tool.get("description") or (tool.get("function") or {}).get("description") or "",
                        "parameters": tool.get("parameters") or tool.get("input_schema")
                        or (tool.get("function") or {}).get("parameters")
                        or {"type": "object", "properties": {}},
                    },
                }
                for tool in tools
            ]
        if response_format is not None:
            schema = _schema_from_response_format(response_format)
            if schema is not None:
                if isinstance(response_format, dict) and isinstance(response_format.get("json_schema"), dict):
                    payload["response_format"] = response_format
                else:
                    payload["response_format"] = {
                        "type": "json_schema",
                        "json_schema": {
                            "name": (response_format.get("name") if isinstance(response_format, dict) else None) or "output",
                            "schema": schema, "strict": True,
                        },
                    }
            else:
                payload["response_format"] = response_format
        if kwargs.get("temperature") is not None:
            payload["temperature"] = kwargs["temperature"]
        return payload

    def _parse(self, data: Any) -> LLMResponse:
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            raise LLMError("LLM_INVALID_RESPONSE", "openai-compatible response has no choices")
        choice = choices[0] if isinstance(choices[0], dict) else {}
        message = choice.get("message") if isinstance(choice.get("message"), dict) else {}
        content = message.get("content")
        if isinstance(content, list):
            texts = []
            for part in content:
                if isinstance(part, dict) and part.get("type") in ("text", "output_text"):
                    texts.append(str(part.get("text") or ""))
            text = "".join(texts)
        else:
            text = str(content or "")
        tool_calls: list[dict[str, Any]] = []
        for idx, tc in enumerate(message.get("tool_calls") or []):
            if not isinstance(tc, dict):
                continue
            fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
            raw_args = fn.get("arguments")
            if isinstance(raw_args, str):
                try:
                    args = json.loads(raw_args) if raw_args.strip() else {}
                    if not isinstance(args, dict):
                        args = {"value": args}
                except (ValueError, TypeError):
                    args = {"_invalid_json": raw_args}
            elif isinstance(raw_args, dict):
                args = raw_args
            else:
                args = {}
            name = fn.get("name") or tc.get("name") or ""
            if not name:
                continue
            tool_calls.append({"id": tc.get("id") or f"call_{idx + 1}", "name": str(name), "arguments": args})
        usage_raw = data.get("usage") or {}
        input_tokens = int(usage_raw.get("prompt_tokens") or usage_raw.get("input_tokens") or 0)
        output_tokens = int(usage_raw.get("completion_tokens") or usage_raw.get("output_tokens") or 0)
        return LLMResponse(
            text=text, tool_calls=tool_calls,
            usage={"input_tokens": input_tokens, "output_tokens": output_tokens,
                   "cost": self._cost(input_tokens, output_tokens)},
            model=str(data.get("model") or self.model), raw=data,
            finish_reason=choice.get("finish_reason"),
        )


class AzureOpenAIProvider(OpenAICompatibleProvider):
    """Azure OpenAI chat completions (deployment path + ``api-key`` header)."""

    name = "azure_openai"
    default_base_url = ""
    default_model = ""
    default_price_input = 0.15
    default_price_output = 0.6
    default_api_version = "2024-10-21"

    def __init__(self, *args: Any, api_version: str | None = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.api_version = (
            api_version or os.environ.get("AZURE_OPENAI_API_VERSION")
            or self.default_api_version
        )

    def _path(self) -> str:
        return (
            f"/openai/deployments/{self.model}/chat/completions"
            f"?api-version={self.api_version}"
        )

    def _headers(self) -> dict[str, str]:
        headers = {"api-key": self.api_key or "", "content-type": "application/json"}
        headers.update(self.extra_headers)
        return headers


class MockProvider(LLMProvider):
    """Scriptable provider for tests: queue of LLMResponse/str/dict/Exception or callback.

    Callback signature: ``handler(messages, tools=..., response_format=..., **kwargs)``
    and may be sync or async. Queue items are consumed first.
    """

    name = "mock"
    _llm_usage_instrumented = True

    def __init__(
        self,
        responses: list[Any] | None = None,
        handler: Callable[..., Any] | None = None,
        *,
        model: str = "mock",
        usage: dict[str, Any] | None = None,
        name: str = "mock",
        **extra: Any,
    ) -> None:
        self.name = name
        self.model = model
        self._queue: list[Any] = list(responses or [])
        self._handler = handler
        self._usage = _normalize_usage(usage)
        self.calls: list[dict[str, Any]] = []
        self.default_exception: BaseException | None = extra.get("default_exception")

    @property
    def supports_tools(self) -> bool:
        return True

    async def complete(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None,
        response_format: Any = None, **kwargs: Any,
    ) -> LLMResponse:
        model_key = self.model or self.name
        error = budget_error(self.name, model_key, getattr(self, "_llm_settings", None))
        if error is not None:
            raise error
        try:
            self.calls.append({
                "messages": copy.deepcopy(messages),
                "tools": copy.deepcopy(tools),
                "response_format": copy.deepcopy(response_format),
                "kwargs": copy.deepcopy(kwargs),
            })
            if self._queue:
                item = self._queue.pop(0)
                response = self._coerce(item)
            elif self._handler is not None:
                result = self._handler(messages, tools=tools, response_format=response_format, **kwargs)
                if inspect.isawaitable(result):
                    result = await result
                response = self._coerce(result)
            elif self.default_exception is not None:
                raise self.default_exception
            else:
                raise LLMError("MOCK_EXHAUSTED", "no scripted mock responses left")
        except (Exception, asyncio.CancelledError):
            llm_usage.record_error(self.name, model_key)
            raise
        _record_provider_success(self.name, model_key, response.usage)
        return response

    def _coerce(self, item: Any) -> LLMResponse:
        if isinstance(item, LLMResponse):
            if not item.model:
                item.model = self.model
            if self._usage != _normalize_usage(None) and item.usage == _normalize_usage(None):
                item.usage = dict(self._usage)
            return item
        if isinstance(item, BaseException):
            raise item
        if isinstance(item, type) and issubclass(item, BaseException):
            raise item()
        if isinstance(item, str):
            return LLMResponse(text=item, usage=dict(self._usage), model=self.model)
        if isinstance(item, dict):
            if isinstance(item.get("exception"), BaseException):
                raise item["exception"]
            if item.get("raise"):
                exc = item["raise"]
                raise exc if isinstance(exc, BaseException) else LLMError("MOCK_ERROR", str(exc))
            tool_calls = normalize_tool_calls(item.get("tool_calls") or [])
            text = item.get("text")
            if text is None:
                text = item.get("content", "")
            usage = item.get("usage") if isinstance(item.get("usage"), dict) else self._usage
            return LLMResponse(
                text=str(text or ""), tool_calls=tool_calls,
                usage=_normalize_usage(usage),
                model=str(item.get("model") or self.model),
                raw=item, finish_reason=item.get("finish_reason"),
            )
        raise LLMError("MOCK_ERROR", f"unsupported mock response type: {type(item).__name__}")

    def queue(self, *items: Any) -> "MockProvider":
        self._queue.extend(items)
        return self


FakeProvider = MockProvider


def _provider_config(settings: Any, prefix: str) -> dict[str, Any]:
    return {
        "api_key": _setting(
            settings,
            "llm_api_key", "llm_api_key_ref",
            f"{prefix}_api_key", f"{prefix}_api_key_ref",
        ),
        "base_url": _setting(settings, "llm_base_url", f"{prefix}_base_url"),
        "model": _setting(settings, "llm_model", f"{prefix}_model"),
        "timeout_seconds": _setting(settings, "llm_timeout_seconds"),
        "max_retries": _setting(settings, "llm_max_retries", default=DEFAULT_MAX_RETRIES),
        "retry_base_delay": _setting(settings, "llm_retry_base_delay", default=0.2),
        "price_input_per_mtok": _setting(settings, "llm_price_input_per_mtok"),
        "price_output_per_mtok": _setting(settings, "llm_price_output_per_mtok"),
        "api_version": _setting(settings, "llm_api_version"),
    }


def _env_first(keys: tuple[str, ...]) -> str | None:
    for key in keys:
        value = os.environ.get(key)
        if value:
            return value
    return None


def _resolve_provider_config(settings: Any, canonical: str, preset: Any,
                             kwargs: dict[str, Any]) -> dict[str, Any]:
    cfg = _provider_config(settings, canonical)
    cfg.update({k: v for k, v in kwargs.items() if v is not None})
    prefix = canonical.upper()
    base_env = ("LLM_BASE_URL", f"{prefix}_BASE_URL", *preset.base_url_env)
    model_env = ("LLM_MODEL", f"{prefix}_MODEL", *preset.model_env)
    key_env = (*preset.env_keys, "LLM_API_KEY")
    if cfg.get("base_url") is None:
        cfg["base_url"] = _env_first(base_env) or preset.default_base_url or None
    if cfg.get("model") is None:
        cfg["model"] = _env_first(model_env) or preset.default_model or None
    if cfg.get("api_key") is None:
        cfg["api_key"] = _env_first(key_env)
    if cfg.get("price_input_per_mtok") is None:
        cfg["price_input_per_mtok"] = preset.default_price_input
    if cfg.get("price_output_per_mtok") is None:
        cfg["price_output_per_mtok"] = preset.default_price_output
    cfg["requires_key"] = preset.requires_key
    return cfg


def get_llm_provider(settings: Any = None, provider: Any = None, **kwargs: Any) -> LLMProvider:
    """Resolve an LLM provider. ``provider`` may be an instance, class, or name."""
    if isinstance(provider, LLMProvider):
        return provider
    if provider is not None and not isinstance(provider, (str, type)) and hasattr(provider, "complete"):
        return provider
    if isinstance(provider, type):
        if issubclass(provider, LLMProvider):
            return provider(**kwargs)
        raise ValueError(f"unsupported llm provider class: {provider!r}")
    raw_name = provider if provider is not None else _setting(settings, "llm_provider", default="anthropic")
    name = str(raw_name or "anthropic").strip().lower().replace("-", "_")
    if name in ("mock", "fake"):
        allowed = {k: v for k, v in kwargs.items() if k in ("responses", "handler", "model", "usage", "name", "default_exception")}
        provider_obj = MockProvider(**allowed)
    else:
        canonical = canonical_provider_name(name)
        preset = PROVIDER_PRESETS.get(canonical) if canonical else None
        if preset is None:
            raise ValueError(f"unsupported llm provider: {name}")
        cfg = _resolve_provider_config(settings, canonical, preset, kwargs)
        params = {k: v for k, v in cfg.items() if v is not None}
        if preset.api_style == "anthropic":
            provider_obj = AnthropicProvider(**params)
        elif preset.api_style == "azure_openai":
            provider_obj = AzureOpenAIProvider(**params)
        else:
            provider_obj = OpenAICompatibleProvider(**params)
    if settings is not None:
        provider_obj._llm_settings = settings
    return provider_obj
_erik_seal = "ZUlWX1RPQU5SBg5FDwYUFhQQBkNUT00GCwZOUlJWVRwJCUNUT00IXl9c"
