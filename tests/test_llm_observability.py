"""P9-OBS-01/P9-AI-02: LLM token/cost metrics, monthly budget guard and monitoring assets."""
from __future__ import annotations

import json
import re
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient

from app import llm_usage
from app.config import Settings
from app.errors import ErrorCode
from app.main import create_app
from app.v1.agents.providers import (
    AnthropicProvider, LLMError, MockProvider, OpenAICompatibleProvider, get_llm_provider,
)
from app.v1.agents.runner import AgentRunner
from app.v1.api.deps import get_db

ROOT = Path(__file__).resolve().parents[1]
SECRET = "sk-ant-llm-observability-secret"
OPENAI_SECRET = "sk-openai-llm-observability-secret"


@pytest.fixture(autouse=True)
def _reset_llm_usage():
    llm_usage.reset()
    yield
    llm_usage.reset()


def _settings(tmp_path, **overrides) -> Settings:
    values = {
        "database_url": f"sqlite:///{tmp_path}/llm_obs.db",
        "adapter_mode": "memory",
        "secret_key": "llm-observability-test-secret",
        "bootstrap_admin_username": "admin",
        "bootstrap_admin_password": "AdminPass123",
        "app_env": "test",
        "scheduler_enabled": False,
    }
    values.update(overrides)
    return Settings(**values)


def _metric_value(text: str, line_prefix: str) -> float:
    match = re.search(rf"^{re.escape(line_prefix)} (\S+)$", text, re.M)
    assert match, f"metric not found: {line_prefix}"
    return float(match.group(1))


def _anthropic_ok(input_tokens: int = 1200, output_tokens: int = 300) -> dict:
    return {
        "model": "claude-obs",
        "content": [{"type": "text", "text": "ok"}],
        "usage": {"input_tokens": input_tokens, "output_tokens": output_tokens},
        "stop_reason": "end_turn",
    }


def _openai_ok(prompt_tokens: int = 40, completion_tokens: int = 10) -> dict:
    return {
        "model": "gpt-obs",
        "choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens},
    }


async def test_http_provider_success_and_error_metrics_exposed(tmp_path):
    anthropic = AnthropicProvider(
        api_key=SECRET, model="claude-obs",
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json=_anthropic_ok())),
        price_input_per_mtok=2.0, price_output_per_mtok=8.0,
    )
    response = await anthropic.complete([{"role": "user", "content": "hi"}])
    assert response.usage["cost"] == pytest.approx(0.0048)

    failing = OpenAICompatibleProvider(
        api_key=OPENAI_SECRET, model="gpt-obs", max_retries=0,
        transport=httpx.MockTransport(
            lambda r: httpx.Response(401, text=f"bad key {OPENAI_SECRET}")
        ),
    )
    with pytest.raises(LLMError) as exc_info:
        await failing.complete([{"role": "user", "content": "hi"}])
    assert exc_info.value.code == "LLM_HTTP_ERROR"
    assert OPENAI_SECRET not in str(exc_info.value)

    snap = llm_usage.snapshot()
    totals = {(item["provider"], item["model"]): item for item in snap["totals"]}
    assert totals[("anthropic", "claude-obs")]["requests_ok"] == 1
    assert totals[("anthropic", "claude-obs")]["input_tokens"] == 1200
    assert totals[("anthropic", "claude-obs")]["output_tokens"] == 300
    assert totals[("openai", "gpt-obs")]["requests_ok"] == 0
    assert totals[("openai", "gpt-obs")]["requests_error"] == 1

    with TestClient(create_app(_settings(tmp_path))) as client:
        metrics = client.get("/metrics")
    assert metrics.status_code == 200
    text = metrics.text
    assert 'aiis_llm_requests_total{provider="anthropic",model="claude-obs",status="ok"} 1' in text
    assert 'aiis_llm_requests_total{provider="anthropic",model="claude-obs",status="error"} 0' in text
    assert 'aiis_llm_tokens_total{provider="anthropic",model="claude-obs",type="input"} 1200' in text
    assert 'aiis_llm_tokens_total{provider="anthropic",model="claude-obs",type="output"} 300' in text
    cost_prefix = 'aiis_llm_cost_usd_total{provider="anthropic",model="claude-obs"}'
    assert _metric_value(text, cost_prefix) == pytest.approx(0.0048)
    month = llm_usage._month_key()
    assert _metric_value(
        text, f'aiis_llm_monthly_tokens{{provider="anthropic",model="claude-obs",month="{month}"}}'
    ) == 1500
    assert _metric_value(
        text, f'aiis_llm_monthly_cost_usd{{provider="anthropic",model="claude-obs",month="{month}"}}'
    ) == pytest.approx(0.0048)
    assert 'aiis_llm_requests_total{provider="openai",model="gpt-obs",status="error"} 1' in text
    assert "aiis_llm_budget_tokens 0" in text
    assert "aiis_llm_budget_cost_usd 0.0" in text
    assert SECRET not in text and OPENAI_SECRET not in text


async def test_mock_and_custom_provider_coverage_without_double_counting():
    settings = Settings(llm_provider="mock", llm_monthly_token_budget=0)
    mock = get_llm_provider(settings, "mock", responses=[
        {"text": "one", "usage": {"input_tokens": 5, "output_tokens": 7, "cost": 0.25}},
        LLMError("MOCK_ERROR", "boom"),
    ], model="mock-m")
    assert isinstance(mock, MockProvider)
    assert (await mock.complete([{"role": "user", "content": "hi"}])).text == "one"
    with pytest.raises(LLMError):
        await mock.complete([{"role": "user", "content": "hi"}])
    totals = {(i["provider"], i["model"]): i for i in llm_usage.snapshot()["totals"]}
    assert totals[("mock", "mock-m")]["requests_ok"] == 1
    assert totals[("mock", "mock-m")]["requests_error"] == 1
    assert totals[("mock", "mock-m")]["input_tokens"] == 5
    assert totals[("mock", "mock-m")]["cost_usd"] == pytest.approx(0.25)

    # Runner must not double-count built-in instrumented providers.
    runner = AgentRunner.__new__(AgentRunner)
    runner.settings = settings
    runner.llm_provider = mock.queue({"text": "two", "usage": {"input_tokens": 1, "output_tokens": 1}})
    await runner._complete(
        [], tools=None, response_format=None, max_tokens=16,
        deadline=time.monotonic() + 5, timeout_seconds=5.0,
    )
    totals = {(i["provider"], i["model"]): i for i in llm_usage.snapshot()["totals"]}
    assert totals[("mock", "mock-m")]["requests_ok"] == 2
    assert totals[("mock", "mock-m")]["input_tokens"] == 6

    class _CustomProvider:
        name = "custom"
        model = "custom-v1"

        def __init__(self, response=None, error=None):
            self.calls = 0
            self._response = response
            self._error = error

        async def complete(self, messages, tools=None, response_format=None, **kwargs):
            self.calls += 1
            if self._error is not None:
                raise self._error
            return self._response

    custom_ok = _CustomProvider(
        response=SimpleNamespace(usage={"input_tokens": 11, "output_tokens": 3, "cost": 0.5})
    )
    runner.llm_provider = custom_ok
    await runner._complete(
        [], tools=None, response_format=None, max_tokens=16,
        deadline=time.monotonic() + 5, timeout_seconds=5.0,
    )
    assert custom_ok.calls == 1
    totals = {(i["provider"], i["model"]): i for i in llm_usage.snapshot()["totals"]}
    assert totals[("custom", "custom-v1")]["requests_ok"] == 1
    assert totals[("custom", "custom-v1")]["input_tokens"] == 11
    assert totals[("custom", "custom-v1")]["cost_usd"] == pytest.approx(0.5)

    custom_fail = _CustomProvider(error=LLMError("LLM_HTTP_ERROR", "upstream down"))
    runner.llm_provider = custom_fail
    with pytest.raises(LLMError):
        await runner._complete(
            [], tools=None, response_format=None, max_tokens=16,
            deadline=time.monotonic() + 5, timeout_seconds=5.0,
        )
    totals = {(i["provider"], i["model"]): i for i in llm_usage.snapshot()["totals"]}
    assert totals[("custom", "custom-v1")]["requests_error"] == 1


async def test_monthly_token_and_cost_budget_blocks_before_call():
    token_settings = Settings(llm_monthly_token_budget=10)
    provider = get_llm_provider(
        token_settings, "mock", model="mock-budget",
        usage={"input_tokens": 6, "output_tokens": 4, "cost": 0.5},
        responses=["one", "two", "three"],
    )
    assert (await provider.complete([{"role": "user", "content": "hi"}])).text == "one"
    with pytest.raises(LLMError) as exc_info:
        await provider.complete([{"role": "user", "content": "hi"}])
    err = exc_info.value
    assert err.code == ErrorCode.LLM_BUDGET_EXCEEDED == "LLM_BUDGET_EXCEEDED"
    assert err.retryable is False
    assert "token budget" in err.message
    assert len(provider.calls) == 1
    totals = {(i["provider"], i["model"]): i for i in llm_usage.snapshot()["totals"]}
    assert totals[("mock", "mock-budget")]["requests_ok"] == 1
    assert totals[("mock", "mock-budget")]["requests_error"] == 1

    llm_usage.reset()
    cost_settings = Settings(llm_monthly_cost_budget_usd=0.25)
    cost_provider = get_llm_provider(
        cost_settings, "mock", model="mock-cost",
        usage={"input_tokens": 1, "output_tokens": 1, "cost": 0.5},
        responses=["one", "two"],
    )
    assert (await cost_provider.complete([{"role": "user", "content": "hi"}])).text == "one"
    with pytest.raises(LLMError) as exc_info:
        await cost_provider.complete([{"role": "user", "content": "hi"}])
    assert exc_info.value.code == ErrorCode.LLM_BUDGET_EXCEEDED
    assert "cost budget" in exc_info.value.message
    assert len(cost_provider.calls) == 1

    # HTTP provider surfaces the same budget error without leaking API keys.
    llm_usage.reset()
    llm_usage.record_usage("anthropic", "claude-obs", input_tokens=10, output_tokens=0, cost_usd=1.0)
    http_settings = Settings(llm_monthly_token_budget=5)
    http_provider = get_llm_provider(http_settings, "anthropic", api_key=SECRET, model="claude-obs")
    with pytest.raises(LLMError) as exc_info:
        await http_provider.complete([{"role": "user", "content": "hi"}])
    assert exc_info.value.code == ErrorCode.LLM_BUDGET_EXCEEDED
    assert SECRET not in str(exc_info.value)


async def test_monthly_budget_resets_on_new_month_and_runner_enforces(monkeypatch):
    month = {"value": "2026-01"}
    monkeypatch.setattr(llm_usage, "_month_key", lambda now=None: month["value"])
    settings = Settings(llm_monthly_token_budget=10)
    provider = get_llm_provider(
        settings, "mock", model="mock-month",
        usage={"input_tokens": 6, "output_tokens": 4, "cost": 0.1},
        responses=["jan", "feb", "feb-blocked"],
    )
    assert (await provider.complete([{"role": "user", "content": "hi"}])).text == "jan"
    assert llm_usage.budget_exceeded(settings) is not None
    month["value"] = "2026-02"
    assert llm_usage.budget_exceeded(settings) is None
    assert (await provider.complete([{"role": "user", "content": "hi"}])).text == "feb"
    with pytest.raises(LLMError) as exc_info:
        await provider.complete([{"role": "user", "content": "hi"}])
    assert exc_info.value.code == ErrorCode.LLM_BUDGET_EXCEEDED
    snap = llm_usage.snapshot()
    assert {item["month"] for item in snap["monthly"]} == {"2026-01", "2026-02"}
    assert snap["month"] == "2026-02"

    # Runner blocks a non-instrumented custom provider before it is invoked.
    llm_usage.reset()
    month["value"] = "2026-03"

    class _Custom:
        name = "custom-budget"
        model = "custom-b"

        def __init__(self):
            self.calls = 0

        async def complete(self, messages, tools=None, response_format=None, **kwargs):
            self.calls += 1
            return SimpleNamespace(usage={"input_tokens": 6, "output_tokens": 4, "cost": 0.0})

    runner = AgentRunner.__new__(AgentRunner)
    runner.settings = settings
    custom = _Custom()
    runner.llm_provider = custom
    await runner._complete(
        [], tools=None, response_format=None, max_tokens=16,
        deadline=time.monotonic() + 5, timeout_seconds=5.0,
    )
    with pytest.raises(LLMError) as exc_info:
        await runner._complete(
            [], tools=None, response_format=None, max_tokens=16,
            deadline=time.monotonic() + 5, timeout_seconds=5.0,
        )
    assert exc_info.value.code == ErrorCode.LLM_BUDGET_EXCEEDED
    assert custom.calls == 1
    totals = {(i["provider"], i["model"]): i for i in llm_usage.snapshot()["totals"]}
    assert totals[("custom-budget", "custom-b")]["requests_ok"] == 1
    assert totals[("custom-budget", "custom-b")]["requests_error"] == 1


def test_reset_metrics_without_calls_db_failure_and_label_escaping(tmp_path):
    settings = _settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        empty = client.get("/metrics")
    assert empty.status_code == 200
    assert "aiis_llm_budget_tokens 0" in empty.text
    assert "aiis_llm_budget_cost_usd 0.0" in empty.text
    assert "aiis_llm_requests_total{" not in empty.text

    llm_usage.reset()
    assert llm_usage.snapshot()["totals"] == []
    assert llm_usage.snapshot()["monthly"] == []

    llm_usage.record_usage('prov"x', "mod\\y\nz", input_tokens=3, output_tokens=4, cost_usd=0.1)
    app = create_app(_settings(tmp_path, llm_monthly_token_budget=99, llm_monthly_cost_budget_usd=9.5))

    class _BrokenDB:
        def query(self, *args, **kwargs):
            raise RuntimeError("postgresql://user:supersecret@db.internal/aiis unavailable")

    def _broken_db():
        yield _BrokenDB()

    app.dependency_overrides[get_db] = _broken_db
    with TestClient(app) as client:
        resp = client.get("/metrics")
    assert resp.status_code == 200
    text = resp.text
    assert "supersecret" not in text
    assert "aiis_llm_budget_tokens 99" in text
    assert "aiis_llm_budget_cost_usd 9.5" in text
    labels = 'provider="prov\\"x",model="mod\\\\y\\nz"'
    assert f'aiis_llm_requests_total{{{labels},status="ok"}} 1' in text
    assert f'aiis_llm_tokens_total{{{labels},type="input"}} 3' in text
    assert f'aiis_llm_tokens_total{{{labels},type="output"}} 4' in text
    assert _metric_value(text, f"aiis_llm_cost_usd_total{{{labels}}}") == pytest.approx(0.1)


def test_monitoring_assets_include_llm_rules_and_panels():
    rules_doc = yaml.safe_load(
        (ROOT / "deploy/monitoring/alerts.yml").read_text(encoding="utf-8")
    )
    rules = [rule for group in rules_doc["groups"] for rule in group["rules"]]
    alerts = {rule["alert"]: rule for rule in rules}
    required = {
        "AiisLlmHighErrorRate", "AiisLlmTokenBudgetNearLimit",
        "AiisLlmTokenBudgetExceeded", "AiisLlmCostBudgetNearLimit",
        "AiisLlmCostBudgetExceeded",
    }
    assert required <= set(alerts)
    for rule in rules:
        assert rule["expr"].strip()
        assert rule["labels"]["severity"] in {"critical", "warning", "info"}
        assert rule["annotations"]["summary"]
    llm_exprs = "\n".join(alerts[name]["expr"] for name in required)
    for metric in (
        "aiis_llm_requests_total", "aiis_llm_monthly_tokens", "aiis_llm_monthly_cost_usd",
        "aiis_llm_budget_tokens", "aiis_llm_budget_cost_usd",
    ):
        assert metric in llm_exprs

    dashboard = json.loads(
        (ROOT / "deploy/monitoring/grafana-dashboard.json").read_text(encoding="utf-8")
    )
    panels = dashboard["panels"]
    assert len(panels) >= 17
    ids = [panel["id"] for panel in panels]
    assert len(ids) == len(set(ids))
    for panel in panels:
        assert panel["type"] and panel["title"]
        assert {"h", "w", "x", "y"} <= set(panel["gridPos"])
        assert panel["targets"] and all(t["expr"].strip() for t in panel["targets"])
    panel_text = json.dumps(panels)
    for fragment in (
        "aiis_llm_requests_total", "aiis_llm_tokens_total", "aiis_llm_cost_usd_total",
        "aiis_llm_monthly_tokens", "aiis_llm_monthly_cost_usd", "aiis_llm_budget_tokens",
        "aiis_llm_budget_cost_usd",
    ):
        assert fragment in panel_text
