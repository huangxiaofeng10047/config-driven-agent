from __future__ import annotations

import asyncio

import pytest
from pydantic_ai.models.test import TestModel

from pydantic_ai.models.ollama import OllamaModel

from config_agent.engine import DagEngine
from config_agent.executors import ExecContext, LlmExecutor, bind_executors
from config_agent.llm import AgentDeps, build_llm_agent, resolve_model
from config_agent.loader import ConfigManager


@pytest.fixture
def config():
    return ConfigManager().load()


def test_resolve_model_injects_ollama_base_url():
    model = resolve_model("ollama:qwen3:8b", "http://example.test:11434/v1")
    assert isinstance(model, OllamaModel)
    assert "example.test:11434" in model.provider.base_url

    assert isinstance(resolve_model("test"), TestModel)
    sentinel = TestModel()
    assert resolve_model(sentinel) is sentinel  # Model 实例原样返回


def test_ollama_base_url_configurable():
    assert ConfigManager().load().ollama_base_url == "http://127.0.0.1:11434/v1"


def test_output_type_compiled_from_json_schema(config):
    cap = config.capability("classify_intent")
    agent = build_llm_agent(cap, "test")
    with agent.override(model=TestModel(custom_output_args={"intent": "query_order", "confidence": 0.9})):
        result = agent.run_sync("查订单", deps=AgentDeps(capability=cap, upstream={}))
    assert result.output.intent == "query_order"
    assert result.output.confidence == 0.9
    assert type(result.output).__name__ == "ClassifyIntentOutput"


def test_business_rule_rejects_bad_output(config):
    cap = config.capability("classify_intent")
    agent = build_llm_agent(cap, "test")
    with agent.override(
        model=TestModel(custom_output_args={"intent": "refund", "confidence": -0.5}, call_tools=[])
    ), pytest.raises(Exception) as exc_info:
        agent.run_sync("我要退款", deps=AgentDeps(capability=cap, upstream={}))
    # ModelRetry 的原因保存在 __cause__：规则确实把「哪里错了」回给了模型
    assert "confidence" in str(exc_info.value.__cause__)


def test_llm_executor_returns_validated_dict(config):
    spec = config.executor("intent_llm")
    cap = config.capability("classify_intent")
    executor = LlmExecutor(spec, config, model_override=TestModel(custom_output_args={"intent": "small_talk", "confidence": 0.7}))
    output = asyncio.run(
        executor.run(
            ExecContext(
                capability=cap,
                args={"text": "你好", "recovered_at": "2026-12-17T00:00:00Z"},
                inputs={"text": "你好"},
                upstream={},
            )
        )
    )
    assert output == {"intent": "small_talk", "confidence": 0.7}


def test_end_to_end_llm_scenario(config):
    bindings = bind_executors(config, model_override=TestModel(custom_output_args={"intent": "query_order", "confidence": 0.8}))
    summary = asyncio.run(DagEngine(config, bindings).run("intent_support", {"text": "查一下订单"}))
    assert summary.output("classify_intent")["intent"] == "query_order"
