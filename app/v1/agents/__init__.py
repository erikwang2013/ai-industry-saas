# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Agent runtime, tool gateway and AI Q&A (P3-BE-19..22)."""
from app.v1.agents.providers import (
    AnthropicProvider,
    AzureOpenAIProvider,
    FakeProvider,
    LLMError,
    LLMProvider,
    LLMResponse,
    MockProvider,
    OpenAICompatibleProvider,
    get_llm_provider,
)
from app.v1.agents.provider_catalog import (
    PROVIDER_PRESETS, get_provider_preset, list_provider_presets,
)
from app.v1.agents.qa import QAService, sanitize_output
from app.v1.agents.runner import AgentRunner, AgentRunResult, PromptRegistry
from app.v1.agents.tools import (
    READ_TOOLS,
    WRITE_TOOLS,
    ToolGateway,
    redact_fields,
    write_b12_audit,
)

__all__ = [
    "ToolGateway", "AgentRunner", "AgentRunResult", "QAService",
    "LLMProvider", "LLMResponse", "LLMError", "AnthropicProvider",
    "AzureOpenAIProvider", "OpenAICompatibleProvider", "MockProvider", "FakeProvider",
    "get_llm_provider", "PROVIDER_PRESETS", "get_provider_preset",
    "list_provider_presets", "PromptRegistry", "redact_fields",
    "sanitize_output", "write_b12_audit", "READ_TOOLS", "WRITE_TOOLS",
]
_erik_seal = "d1tETUZdU1xAFBxXHRQGBAYCFFFGXV8UGRRcQEBERw4bG1FGXV8aTE1O"
