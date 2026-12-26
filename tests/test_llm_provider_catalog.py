"""Provider catalog and factory tests: domestic + international LLM providers."""
from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import pytest

from app.v1.agents.provider_catalog import (
    PROVIDER_PRESETS, canonical_provider_name, get_provider_preset,
    list_provider_presets,
)
from app.v1.agents.providers import (
    AnthropicProvider, AzureOpenAIProvider, LLMError, OpenAICompatibleProvider,
    get_llm_provider,
)

EXPECTED_PROVIDERS = {
    # international
    "openai", "anthropic", "gemini", "azure_openai", "mistral", "groq", "xai",
    # domestic
    "deepseek", "qwen", "zhipu", "moonshot", "doubao", "hunyuan", "ernie",
    "minimax", "spark", "baichuan", "yi",
    # aggregator / local / custom
    "openrouter", "siliconflow", "ollama", "openai_compatible",
}


@pytest.fixture(autouse=True)
def _clean_llm_env(monkeypatch):
    keys = {"LLM_PROVIDER", "LLM_BASE_URL", "LLM_MODEL", "LLM_API_KEY",
            "OPENAI_BASE_URL", "ANTHROPIC_BASE_URL", "AZURE_OPENAI_API_VERSION"}
    for preset in PROVIDER_PRESETS.values():
        keys.update(preset.env_keys)
        keys.update(preset.base_url_env)
        keys.update(preset.model_env)
        keys.add(f"{preset.name.upper()}_MODEL")
        keys.add(f"{preset.name.upper()}_BASE_URL")
    for key in keys:
        monkeypatch.delenv(key, raising=False)


def test_catalog_covers_mainstream_domestic_and_international_providers():
    presets = {p["name"]: p for p in list_provider_presets()}
    assert EXPECTED_PROVIDERS <= set(presets)
    assert presets["deepseek"]["category"] == "domestic"
    assert presets["qwen"]["category"] == "domestic"
    assert presets["zhipu"]["category"] == "domestic"
    assert presets["moonshot"]["category"] == "domestic"
    assert presets["openai"]["category"] == "international"
    assert presets["anthropic"]["category"] == "international"
    assert presets["gemini"]["category"] == "international"
    assert presets["azure_openai"]["api_style"] == "azure_openai"
    assert presets["anthropic"]["api_style"] == "anthropic"
    assert presets["ollama"]["requires_key"] is False
    # default catalog is JSON-serializable and has no secret fields
    encoded = json.dumps(list_provider_presets(), ensure_ascii=False)
    assert "api_key_enc" not in encoded and "sk-" not in encoded
    # aliases resolve to canonical names
    assert canonical_provider_name("claude") == "anthropic"
    assert canonical_provider_name("kimi") == "moonshot"
    assert canonical_provider_name("glm") == "zhipu"
    assert canonical_provider_name("dashscope") == "qwen"
    assert canonical_provider_name("volcengine") == "doubao"
    assert canonical_provider_name("wenxin") == "ernie"
    assert get_provider_preset("grok").name == "xai"
    assert canonical_provider_name("nope") is None


def test_factory_builds_every_preset_with_defaults_and_aliases():
    for name, preset in PROVIDER_PRESETS.items():
        provider = get_llm_provider(None, name, api_key="test-key")
        if preset.api_style == "anthropic":
            assert isinstance(provider, AnthropicProvider), name
        elif preset.api_style == "azure_openai":
            assert isinstance(provider, AzureOpenAIProvider), name
        else:
            assert isinstance(provider, OpenAICompatibleProvider), name
        if preset.default_base_url:
            assert provider.base_url == preset.default_base_url, name
        if preset.default_model:
            assert provider.model == preset.default_model, name
    assert isinstance(get_llm_provider(None, "claude", api_key="k"), AnthropicProvider)
    qwen = get_llm_provider(None, "dashscope", api_key="k")
    assert "dashscope.aliyuncs.com" in qwen.base_url
    kimi = get_llm_provider(None, "kimi", api_key="k")
    assert kimi.model == "moonshot-v1-8k"
    with pytest.raises(ValueError):
        get_llm_provider(None, "unknown-provider")


def test_settings_overrides_and_env_key_resolution(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-deepseek-env")
    provider = get_llm_provider(None, "deepseek")
    assert isinstance(provider, OpenAICompatibleProvider)
    assert provider.api_key == "sk-deepseek-env"
    assert provider.base_url == "https://api.deepseek.com/v1"

    settings = SimpleNamespace(
        llm_provider="qwen", llm_api_key="env:TEST_QWEN_KEY",
        llm_base_url="https://proxy.example/qwen", llm_model="qwen-max",
        llm_timeout_seconds=15, llm_max_retries=1,
    )
    monkeypatch.setenv("TEST_QWEN_KEY", "sk-qwen-from-env")
    qwen = get_llm_provider(settings)
    assert qwen.api_key == "sk-qwen-from-env"
    assert qwen.base_url == "https://proxy.example/qwen"
    assert qwen.model == "qwen-max"
    assert qwen.timeout_seconds == 15 and qwen.max_retries == 1

    # Generic env fallbacks (provider-specific env wins over LLM_API_KEY)
    monkeypatch.setenv("LLM_MODEL", "glm-4-plus")
    monkeypatch.setenv("LLM_API_KEY", "sk-generic")
    monkeypatch.setenv("ZHIPU_API_KEY", "sk-zhipu")
    zhipu = get_llm_provider(None, "zhipu")
    assert zhipu.api_key == "sk-zhipu" and zhipu.model == "glm-4-plus"


async def test_openai_compatible_domestic_request_and_ollama_without_key():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["auth"] = request.headers.get("authorization")
        return httpx.Response(200, json={
            "choices": [{"message": {"role": "assistant", "content": "ok"},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 2},
        })

    deepseek = OpenAICompatibleProvider(
        api_key="sk-ds", base_url="https://api.deepseek.com/v1", model="deepseek-chat",
        transport=httpx.MockTransport(handler),
    )
    resp = await deepseek.complete([{"role": "user", "content": "hi"}])
    assert resp.text == "ok"
    assert captured["url"] == "https://api.deepseek.com/v1/chat/completions"
    assert captured["auth"] == "Bearer sk-ds"

    captured.clear()
    ollama = get_llm_provider(None, "ollama", transport=httpx.MockTransport(handler))
    assert ollama.requires_key is False and ollama.base_url == "http://localhost:11434/v1"
    await ollama.complete([{"role": "user", "content": "hi"}])
    assert captured["auth"] is None


async def test_azure_openai_path_headers_and_required_config():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["api_key"] = request.headers.get("api-key")
        captured["auth"] = request.headers.get("authorization")
        return httpx.Response(200, json={
            "choices": [{"message": {"role": "assistant", "content": "azure-ok"}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        })

    provider = AzureOpenAIProvider(
        api_key="azure-key", base_url="https://demo.openai.azure.com",
        model="my-deployment", api_version="2024-10-21",
        transport=httpx.MockTransport(handler),
    )
    resp = await provider.complete([{"role": "user", "content": "hi"}])
    assert resp.text == "azure-ok"
    assert captured["url"] == (
        "https://demo.openai.azure.com/openai/deployments/my-deployment/"
        "chat/completions?api-version=2024-10-21"
    )
    assert captured["api_key"] == "azure-key" and captured["auth"] is None

    missing = get_llm_provider(None, "azure_openai", api_key="k",
                               transport=httpx.MockTransport(handler))
    with pytest.raises(LLMError) as exc:
        await missing.complete([{"role": "user", "content": "hi"}])
    assert exc.value.code == "LLM_NOT_CONFIGURED"
