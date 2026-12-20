from __future__ import annotations

import asyncio
import copy
import time
from pathlib import Path

import pytest

import config_agent
from config_agent.engine import CircuitBreaker, CircuitOpen, DagEngine, StepError
from config_agent.executors import RetryableExecutorError, bind_executors
from config_agent.loader import ConfigManager
from config_agent.models import AppConfig, CircuitBreakerSpec
from config_agent.render import RenderError, TemplateRenderer

CALLS = 0


def flaky_query_order(order_id: str):
    global CALLS  # noqa: PLW0603
    CALLS += 1
    if CALLS < 3:
        raise RetryableExecutorError("模拟瞬时故障")
    return {"order_id": order_id, "amount": 18.0, "status": "paid"}


async def slow_query_order(order_id: str):
    await asyncio.sleep(0.3)
    return {"order_id": order_id, "amount": 18.0, "status": "paid"}


@pytest.fixture
def config():
    return ConfigManager().load()


def make_engine(config: AppConfig):
    return DagEngine(config, bind_executors(config))


def yaml_source() -> str:
    root = Path(config_agent.__file__).resolve().parents[2] / "config"
    return (root / "executors" / "registry.yaml").read_text(encoding="utf-8")


def test_reverse_binding_has_no_hardcoded_endpoint_map(config):
    bindings = bind_executors(config)
    assert set(bindings) == {cap.name for cap in config.capabilities}
    assert bindings["query_order"].spec.name == "local_functions"
    assert bindings["classify_intent"].spec.name == "intent_llm"
    # endpoint 只存在于 YAML，不在 Python 代码里
    assert "/orders/{order_id}" in yaml_source()
    assert "endpoint_map" not in yaml_source()


def test_renderer_now_and_secrets(monkeypatch):
    monkeypatch.setenv("APP_SECRET_ERP_TOKEN", "s3cr3t")
    renderer = TemplateRenderer()
    assert renderer.render_value("{{ now().year }}", {}) == str(time.localtime().tm_year)
    assert renderer.render_value("{{ secrets.erp_token }}", {}) == "s3cr3t"
    with pytest.raises(RenderError):
        renderer.render_value("{{ does_not_exist }}", {})


def test_end_to_end_order_support(config):
    summary = asyncio.run(make_engine(config).run("order_support", {"text": "查订单 202612009"}))
    assert summary.output("query_order")["amount"] == "N/A"  # 业务例外穿过契约
    assert "订单 202612009" in summary.output("summarize_order")["summary"]
    assert summary.levels == [["normalize_query"], ["query_order"], ["summarize_order"]]
    assert summary.results["normalize_query"].attempts == 1


def test_parallel_levels(config):
    raw = config.model_dump()
    raw["scenarios"].append(
        {
            "name": "parallel_demo",
            "start_step": "root",
            "steps": [
                {"name": "root", "capability": "normalize_query", "args": {"text": "{{ input.text }}"}},
                {
                    "name": "left",
                    "capability": "summarize_order",
                    "depends_on": ["root"],
                    "args": {
                        "order_id": "{{ steps.root.output.order_id }}",
                        "amount": 1,
                        "status": "paid",
                    },
                },
                {
                    "name": "right",
                    "capability": "summarize_order",
                    "depends_on": ["root"],
                    "args": {
                        "order_id": "{{ steps.root.output.order_id }}",
                        "amount": 2,
                        "status": "paid",
                    },
                },
            ],
        }
    )
    parallel_config = AppConfig.model_validate(raw)
    summary = asyncio.run(make_engine(parallel_config).run("parallel_demo", {"text": "订单 123456"}))
    assert summary.levels == [["root"], ["left", "right"]]
    assert set(summary.results) == {"root", "left", "right"}


def test_retry_with_backoff(config):
    global CALLS  # noqa: PLW0603
    CALLS = 0
    raw = config.model_dump()
    executor = next(e for e in raw["executors"] if e["name"] == "local_functions")
    executor["config"]["functions"]["query_order"] = "tests.test_engine.flaky_query_order"
    executor["retries"] = 2
    retry_config = AppConfig.model_validate(raw)
    summary = asyncio.run(make_engine(retry_config).run("order_support", {"text": "订单 111111"}))
    assert summary.results["query_order"].attempts == 3
    assert CALLS == 3


def test_step_timeout(config):
    raw = config.model_dump()
    executor = next(e for e in raw["executors"] if e["name"] == "local_functions")
    executor["config"]["functions"]["query_order"] = "tests.test_engine.slow_query_order"
    executor["timeout"] = 0.05
    timeout_config = AppConfig.model_validate(raw)
    with pytest.raises(StepError, match="query_order"):
        asyncio.run(make_engine(timeout_config).run("order_support", {"text": "订单 111111"}))


async def test_circuit_breaker_opens():
    breaker = CircuitBreaker(CircuitBreakerSpec(failure_threshold=2, reset_after=60))

    async def always_fail():
        raise RuntimeError("boom")

    for _ in range(2):
        with pytest.raises(RuntimeError):
            await breaker.call(always_fail)
    with pytest.raises(CircuitOpen):
        await breaker.call(always_fail)


def test_missing_input_contract_rejected(config):
    with pytest.raises(StepError, match="输入"):
        asyncio.run(make_engine(config).run("order_support", {}))


def test_bad_scenario_name(config):
    with pytest.raises(KeyError):
        asyncio.run(make_engine(config).run("not_a_scenario", {}))
