from __future__ import annotations

import copy
from pathlib import Path

import pytest
from pydantic import ValidationError

from config_agent.contracts import ContractViolation, validate_payload
from config_agent.loader import ConfigManager
from config_agent.models import AppConfig, CapabilitySpec, ScenarioSpec


@pytest.fixture
def raw_config():
    return ConfigManager().load().model_dump()


def test_snake_case_contract(raw_config):
    raw = copy.deepcopy(raw_config)
    raw["capabilities"][0]["name"] = "Bad-Name"
    with pytest.raises(ValidationError, match="snake_case"):
        AppConfig.model_validate(raw)


def test_unknown_key_rejected_at_load(raw_config):
    raw = copy.deepcopy(raw_config)
    raw["executors"][0]["endpoint_map"] = {"query_order": "/orders/{order_id}"}
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        AppConfig.model_validate(raw)


def test_dag_cycle_detected(raw_config):
    raw = copy.deepcopy(raw_config)
    scenario = next(s for s in raw["scenarios"] if s["name"] == "order_support")
    by_name = {s["name"]: s for s in scenario["steps"]}
    by_name["normalize_query"]["depends_on"] = ["summarize_order"]
    with pytest.raises(ValidationError, match="DAG 存在环"):
        AppConfig.model_validate(raw)


def test_start_step_typo_detected(raw_config):
    raw = copy.deepcopy(raw_config)
    scenario = next(s for s in raw["scenarios"] if s["name"] == "order_support")
    scenario["start_step"] = "normalize query"
    with pytest.raises(ValidationError, match="snake_case|not found"):
        AppConfig.model_validate(raw)


def test_unbound_capability_rejected(raw_config):
    raw = copy.deepcopy(raw_config)
    raw["executors"] = [e for e in raw["executors"] if e["name"] != "intent_llm"]
    with pytest.raises(ValidationError, match="没有执行器"):
        AppConfig.model_validate(raw)


def test_env_overlay_merges_by_name():
    dev = ConfigManager(environment="dev").load().executor("http_orders")
    prod = ConfigManager(environment="prod").load().executor("http_orders")
    assert dev.config["base_url"] == "http://127.0.0.1:9000"
    assert prod.config["base_url"] == "https://api.example.com"
    assert prod.config["endpoints"]["query_order_http"] == "/v2/orders/{order_id}"
    assert prod.retries == 2 and dev.retries == 1
    assert dev.capabilities == prod.capabilities  # 差异覆盖不丢原有能力声明


def test_money_business_exception_accepted():
    config = ConfigManager().load()
    cap = config.capability("query_order")
    validate_payload({"order_id": "X", "amount": "N/A", "status": "pending"}, cap.output_schema, "测试")
    validate_payload({"order_id": "X", "amount": 12.5, "status": "paid"}, cap.output_schema, "测试")
    with pytest.raises(ContractViolation):
        validate_payload({"order_id": "X", "amount": {"value": 1}, "status": "paid"}, cap.output_schema, "测试")


def test_fingerprint_reload(monkeypatch):
    # 本机工具沙箱对任何 mkdir 都可能误报 EEXIST；用内存指纹验证重载逻辑本身
    base_raw = ConfigManager().load().model_dump()
    changed_raw = copy.deepcopy(base_raw)
    changed_raw["model"] = "test"
    state = {"fingerprint": "v1"}

    manager = ConfigManager(Path("/virtual"), "dev")
    monkeypatch.setattr(manager, "fingerprint", lambda: state["fingerprint"])
    monkeypatch.setattr(manager, "_raw", lambda: base_raw if state["fingerprint"] == "v1" else changed_raw)

    assert manager.load().model == "ollama:qwen3:8b"
    assert manager.reload_if_changed() == (False, None)

    state["fingerprint"] = "v2"
    changed, new_config = manager.reload_if_changed()
    assert changed is True and new_config is not None
    assert new_config.model == "test"


def test_scenario_levels_computed(raw_config):
    scenario = next(s for s in raw_config["scenarios"] if s["name"] == "order_support")
    parsed = ScenarioSpec.model_validate(scenario)
    assert parsed.levels == [["normalize_query"], ["query_order"], ["summarize_order"]]


def test_capability_snake_case_helper():
    with pytest.raises(ValidationError, match="snake_case"):
        CapabilitySpec(name="BadName", description="x")
