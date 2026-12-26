# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Built-in LLM provider presets for mainstream international and Chinese models.

Most providers expose an OpenAI-compatible ``/chat/completions`` API, so they
share :class:`OpenAICompatibleProvider`; Anthropic and Azure OpenAI use
dedicated request shapes/paths. Presets only hold defaults (base URL, model,
env var names); users override them in the Console or via environment.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ProviderPreset:
    name: str
    label: str
    category: str  # international | domestic | aggregator | local | custom
    api_style: str  # anthropic | openai | azure_openai
    default_base_url: str = ""
    default_model: str = ""
    default_price_input: float = 0.0
    default_price_output: float = 0.0
    env_keys: tuple[str, ...] = ()
    base_url_env: tuple[str, ...] = ()
    model_env: tuple[str, ...] = ()
    aliases: tuple[str, ...] = ()
    requires_key: bool = True
    docs_url: str = ""


CATEGORY_LABELS = {
    "international": "国际主流",
    "domestic": "国内主流",
    "aggregator": "聚合/托管",
    "local": "本地部署",
    "custom": "自定义兼容",
}

PROVIDER_PRESETS: dict[str, ProviderPreset] = {
    # ---- international -------------------------------------------------
    "openai": ProviderPreset(
        name="openai", label="OpenAI", category="international", api_style="openai",
        default_base_url="https://api.openai.com/v1", default_model="gpt-4o-mini",
        default_price_input=0.15, default_price_output=0.6,
        env_keys=("OPENAI_API_KEY",), base_url_env=("OPENAI_BASE_URL",),
        aliases=("gpt", "chatgpt"),
        docs_url="https://platform.openai.com/docs",
    ),
    "anthropic": ProviderPreset(
        name="anthropic", label="Anthropic Claude", category="international",
        api_style="anthropic", default_base_url="https://api.anthropic.com",
        default_model="claude-sonnet-5", default_price_input=3.0, default_price_output=15.0,
        env_keys=("ANTHROPIC_API_KEY",), base_url_env=("ANTHROPIC_BASE_URL",),
        aliases=("claude",),
        docs_url="https://docs.anthropic.com",
    ),
    "gemini": ProviderPreset(
        name="gemini", label="Google Gemini", category="international", api_style="openai",
        default_base_url="https://generativelanguage.googleapis.com/v1beta/openai",
        default_model="gemini-2.5-flash", env_keys=("GEMINI_API_KEY", "GOOGLE_API_KEY"),
        aliases=("google", "google_gemini"),
        docs_url="https://ai.google.dev/gemini-api/docs/openai",
    ),
    "azure_openai": ProviderPreset(
        name="azure_openai", label="Azure OpenAI", category="international",
        api_style="azure_openai", default_base_url="", default_model="",
        env_keys=("AZURE_OPENAI_API_KEY",),
        base_url_env=("AZURE_OPENAI_ENDPOINT",),
        model_env=("AZURE_OPENAI_DEPLOYMENT",),
        aliases=("azure",),
        docs_url="https://learn.microsoft.com/azure/ai-services/openai/",
    ),
    "mistral": ProviderPreset(
        name="mistral", label="Mistral AI", category="international", api_style="openai",
        default_base_url="https://api.mistral.ai/v1", default_model="mistral-small-latest",
        env_keys=("MISTRAL_API_KEY",), docs_url="https://docs.mistral.ai",
    ),
    "groq": ProviderPreset(
        name="groq", label="Groq", category="international", api_style="openai",
        default_base_url="https://api.groq.com/openai/v1",
        default_model="llama-3.3-70b-versatile", env_keys=("GROQ_API_KEY",),
        docs_url="https://console.groq.com/docs",
    ),
    "xai": ProviderPreset(
        name="xai", label="xAI Grok", category="international", api_style="openai",
        default_base_url="https://api.x.ai/v1", default_model="grok-2-latest",
        env_keys=("XAI_API_KEY",), aliases=("grok",), docs_url="https://docs.x.ai",
    ),
    # ---- aggregators / local -------------------------------------------
    "openrouter": ProviderPreset(
        name="openrouter", label="OpenRouter", category="aggregator", api_style="openai",
        default_base_url="https://openrouter.ai/api/v1",
        default_model="openai/gpt-4o-mini", env_keys=("OPENROUTER_API_KEY",),
        docs_url="https://openrouter.ai/docs",
    ),
    "ollama": ProviderPreset(
        name="ollama", label="Ollama（本地）", category="local", api_style="openai",
        default_base_url="http://localhost:11434/v1", default_model="llama3.1",
        env_keys=("OLLAMA_API_KEY",), aliases=("local", "localhost"),
        requires_key=False, docs_url="https://ollama.com/blog/openai-compatibility",
    ),
    "openai_compatible": ProviderPreset(
        name="openai_compatible", label="自定义 OpenAI 兼容", category="custom",
        api_style="openai", default_base_url="https://api.openai.com/v1",
        default_model="gpt-4o-mini", default_price_input=0.15, default_price_output=0.6,
        env_keys=("OPENAI_API_KEY",), base_url_env=("OPENAI_BASE_URL",),
        aliases=("openai_compat", "compatible", "custom"),
        requires_key=False,
    ),
    # ---- domestic (China) ----------------------------------------------
    "deepseek": ProviderPreset(
        name="deepseek", label="DeepSeek 深度求索", category="domestic", api_style="openai",
        default_base_url="https://api.deepseek.com/v1", default_model="deepseek-chat",
        env_keys=("DEEPSEEK_API_KEY",), docs_url="https://api-docs.deepseek.com",
    ),
    "qwen": ProviderPreset(
        name="qwen", label="通义千问 Qwen（阿里云百炼）", category="domestic",
        api_style="openai",
        default_base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        default_model="qwen-plus", env_keys=("DASHSCOPE_API_KEY", "QWEN_API_KEY"),
        aliases=("dashscope", "tongyi", "aliyun_qwen"),
        docs_url="https://help.aliyun.com/zh/model-studio/",
    ),
    "zhipu": ProviderPreset(
        name="zhipu", label="智谱 GLM", category="domestic", api_style="openai",
        default_base_url="https://open.bigmodel.cn/api/paas/v4",
        default_model="glm-4-flash", env_keys=("ZHIPU_API_KEY", "GLM_API_KEY"),
        aliases=("glm", "chatglm"), docs_url="https://open.bigmodel.cn/dev/api",
    ),
    "moonshot": ProviderPreset(
        name="moonshot", label="月之暗面 Kimi", category="domestic", api_style="openai",
        default_base_url="https://api.moonshot.cn/v1", default_model="moonshot-v1-8k",
        env_keys=("MOONSHOT_API_KEY", "KIMI_API_KEY"), aliases=("kimi",),
        docs_url="https://platform.moonshot.cn/docs",
    ),
    "doubao": ProviderPreset(
        name="doubao", label="豆包 Doubao（火山方舟）", category="domestic", api_style="openai",
        default_base_url="https://ark.cn-beijing.volces.com/api/v3",
        default_model="doubao-1-5-pro-32k-250115",
        env_keys=("ARK_API_KEY", "VOLCENGINE_API_KEY"),
        aliases=("volcengine", "ark"), docs_url="https://www.volcengine.com/docs/82379",
    ),
    "hunyuan": ProviderPreset(
        name="hunyuan", label="腾讯混元 Hunyuan", category="domestic", api_style="openai",
        default_base_url="https://api.hunyuan.cloud.tencent.com/v1",
        default_model="hunyuan-lite", env_keys=("HUNYUAN_API_KEY",),
        aliases=("tencent_hunyuan",), docs_url="https://cloud.tencent.com/document/product/1729",
    ),
    "ernie": ProviderPreset(
        name="ernie", label="百度文心 ERNIE（千帆）", category="domestic", api_style="openai",
        default_base_url="https://qianfan.baidubce.com/v2",
        default_model="ernie-4.0-turbo-8k",
        env_keys=("QIANFAN_API_KEY", "ERNIE_API_KEY"),
        aliases=("wenxin", "baidu", "qianfan"),
        docs_url="https://cloud.baidu.com/doc/WENXINWORKSHOP/index.html",
    ),
    "minimax": ProviderPreset(
        name="minimax", label="MiniMax 稀宇", category="domestic", api_style="openai",
        default_base_url="https://api.minimax.chat/v1", default_model="MiniMax-Text-01",
        env_keys=("MINIMAX_API_KEY",), aliases=("abab",),
        docs_url="https://platform.minimaxi.com/document",
    ),
    "spark": ProviderPreset(
        name="spark", label="讯飞星火 Spark", category="domestic", api_style="openai",
        default_base_url="https://spark-api-open.xf-yun.com/v1",
        default_model="generalv3.5", env_keys=("SPARK_API_KEY", "IFLYTEK_API_KEY"),
        aliases=("xunfei", "iflytek"), docs_url="https://www.xfyun.cn/doc/spark/",
    ),
    "baichuan": ProviderPreset(
        name="baichuan", label="百川智能 Baichuan", category="domestic", api_style="openai",
        default_base_url="https://api.baichuan-ai.com/v1", default_model="Baichuan4",
        env_keys=("BAICHUAN_API_KEY",), docs_url="https://platform.baichuan-ai.com/docs",
    ),
    "yi": ProviderPreset(
        name="yi", label="零一万物 Yi", category="domestic", api_style="openai",
        default_base_url="https://api.lingyiwanwu.com/v1", default_model="yi-lightning",
        env_keys=("YI_API_KEY", "LINGYIWANWU_API_KEY"), aliases=("lingyi",),
        docs_url="https://platform.lingyiwanwu.com/docs",
    ),
    "siliconflow": ProviderPreset(
        name="siliconflow", label="硅基流动 SiliconFlow", category="aggregator",
        api_style="openai", default_base_url="https://api.siliconflow.cn/v1",
        default_model="deepseek-ai/DeepSeek-V3", env_keys=("SILICONFLOW_API_KEY",),
        docs_url="https://docs.siliconflow.cn",
    ),
}

_ALIASES: dict[str, str] = {}
for _preset in PROVIDER_PRESETS.values():
    for _alias in _preset.aliases:
        _ALIASES.setdefault(_alias, _preset.name)


def canonical_provider_name(name: Any) -> str | None:
    """Normalize a provider name/alias to a preset key, or ``None`` if unknown."""
    normalized = str(name or "").strip().lower().replace("-", "_").replace(" ", "_")
    if normalized in PROVIDER_PRESETS:
        return normalized
    return _ALIASES.get(normalized)


def get_provider_preset(name: Any) -> ProviderPreset | None:
    canonical = canonical_provider_name(name)
    return PROVIDER_PRESETS.get(canonical) if canonical else None


def serialize_preset(preset: ProviderPreset) -> dict[str, Any]:
    return {
        "name": preset.name,
        "label": preset.label,
        "category": preset.category,
        "category_label": CATEGORY_LABELS.get(preset.category, preset.category),
        "api_style": preset.api_style,
        "default_base_url": preset.default_base_url,
        "default_model": preset.default_model,
        "env_keys": list(preset.env_keys),
        "aliases": list(preset.aliases),
        "requires_key": preset.requires_key,
        "docs_url": preset.docs_url,
    }


def list_provider_presets() -> list[dict[str, Any]]:
    return [serialize_preset(p) for p in PROVIDER_PRESETS.values()]
_erik_seal = "JwsUHRYNAwwQREwHTURWVFZSRAEWDQ9ESUQMEBAUF15LSwEWDQ9KHB0e"
