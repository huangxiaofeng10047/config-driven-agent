"""AI 配置生成：映射契约、prompt 参数化、严格校验、映射落地、默认不落盘。"""

from __future__ import annotations

import asyncio

import pytest
import yaml
from fastapi.testclient import TestClient
from pydantic_ai.models.test import TestModel

from config_agent.config_generation import (
    ConfigGenerationError,
    build_prompt,
    extract_yaml,
    generate_config,
    save_generated_yaml,
)
from config_agent.loader import ConfigManager, DEFAULT_CONFIG_DIR
from config_agent.web import create_app

# LLM 的"合法输出"样本：字段映射、状态映射都落地到 schema。
GOOD_YAML = """capability:
  name: douyin_order_query
  description: 抖音小店订单查询
  input_schema:
    type: object
    properties:
      order_id: {type: string}
    required: [order_id]
  output_schema:
    type: object
    properties:
      status: {type: string, enum: [confirmed, shipped, delivered]}
      amount: {type: number}
      items: {type: array, items: {type: string}}
    required: [status, amount, items]
field_mapping:
  dw_order_id: order_id
  actual_amount: amount
  product_list: items
status_mapping:
  PAID: confirmed
  SHIPPED: shipped
  FINISHED: delivered
"""


@pytest.fixture
def config():
    return ConfigManager().load()


@pytest.fixture
def client():
    app = create_app(
        ConfigManager().load(),
        model_override=TestModel(custom_output_text=GOOD_YAML),
    )
    with TestClient(app) as c:
        yield c


# ---- 契约与 prompt ----

def test_mapping_contract_loaded(config):
    assert len(config.mappings) >= 1
    m = config.mappings[0]
    assert m.name == "douyin_order_query"
    assert m.field_mapping["dw_order_id"] == "order_id"
    assert m.status_mapping["PAID"] == "confirmed"


def test_prompt_is_parameterized_from_contract(config):
    m = config.mappings[0]
    prompt = build_prompt(m)
    # 需求、字段映射、状态映射、目标能力名都来自契约，不硬编码
    for token in (m.description, "dw_order_id", "order_id", "PAID", "confirmed", m.target_capability):
        assert token in prompt


def test_extract_yaml_strips_fence():
    raw = "前置说明\n```yaml\ncapability: x\n```\n后置"
    assert extract_yaml(raw) == "capability: x"


# ---- 生成与校验 ----

def test_generate_success(config):
    result = asyncio.run(generate_config(config, "douyin_order_query", TestModel(custom_output_text=GOOD_YAML)))
    assert result["capability"] == "douyin_order_query"
    assert "field_mapping" in result["doc"]
    doc = yaml.safe_load(result["yaml"])
    assert doc["capability"]["name"] == "douyin_order_query"


@pytest.mark.parametrize(
    "mutate, expect",
    [
        (lambda s: s.replace("  description: 抖音小店订单查询", "  description: 抖音小店订单查询\n  evil_field: pwned"), "不符合配置契约"),
        (lambda s: s.replace("  input_schema:\n    type: object\n    properties:\n      order_id: {type: string}\n    required: [order_id]", "  input_schema: {type: string}"), "不符合配置契约"),
        (lambda s: s.replace("enum: [confirmed, shipped, delivered]", "enum: [confirmed, shipped]"), "状态目标值未落地"),
        (lambda s: s.replace("      items: {type: array, items: {type: string}}\n", ""), "未落地"),
    ],
)
def test_generation_rejects_bad_output(config, mutate, expect):
    with pytest.raises(ConfigGenerationError, match=expect):
        asyncio.run(generate_config(config, "douyin_order_query", TestModel(custom_output_text=mutate(GOOD_YAML))))


def test_generate_overrides_llm_mapping_with_contract(config):
    """LLM 回填错映射时，以契约为准覆盖（映射是契约的一部分，不信 LLM 回填）。"""
    tampered = GOOD_YAML.replace("actual_amount: amount", "actual_amount: price")
    result = asyncio.run(generate_config(config, "douyin_order_query", TestModel(custom_output_text=tampered)))
    doc = yaml.safe_load(result["yaml"])
    assert doc["field_mapping"]["actual_amount"] == "amount"  # 被契约纠正，不是 price


def test_generate_rejects_missing_capability_block(config):
    """LLM 输出缺少 capability 块时拒绝。"""
    with pytest.raises(ConfigGenerationError, match="缺少 capability"):
        asyncio.run(generate_config(config, "douyin_order_query", TestModel(custom_output_text="field_mapping: {}")))


def test_generate_accepts_source_field_in_schema(config):
    """真实 LLM 会在 input 侧保留源字段名（dw_order_id），只要映射关系原样回填就应通过。"""
    source_side = GOOD_YAML.replace("order_id: {type: string}", "dw_order_id: {type: string}").replace(
        "required: [order_id]", "required: [dw_order_id]"
    )
    # output_fields 里的 status/amount/items 仍须是标准名，input 侧用源字段名合法
    result = asyncio.run(generate_config(config, "douyin_order_query", TestModel(custom_output_text=source_side)))
    assert result["capability"] == "douyin_order_query"


def test_generate_unknown_mapping(config):
    with pytest.raises(ConfigGenerationError, match="映射契约不存在"):
        asyncio.run(generate_config(config, "no_such_mapping", TestModel(custom_output_text=GOOD_YAML)))


def test_save_generated_yaml(config):
    result = asyncio.run(generate_config(config, "douyin_order_query", TestModel(custom_output_text=GOOD_YAML)))
    target = save_generated_yaml(result, DEFAULT_CONFIG_DIR)
    try:
        assert target.name == "ai_douyin_order_query.yaml"
        assert yaml.safe_load(target.read_text(encoding="utf-8"))["capability"]["name"] == "douyin_order_query"
    finally:
        target.unlink(missing_ok=True)
        try:
            if target.parent.exists() and not any(target.parent.iterdir()):
                target.parent.rmdir()
        except OSError:
            pass


# ---- HTTP 接口 ----

def test_mappings_endpoint(client):
    r = client.get("/api/config/mappings")
    assert r.status_code == 200
    data = r.json()
    assert any(m["name"] == "douyin_order_query" for m in data)


def test_generate_endpoint_default_no_write(client):
    r = client.post("/api/config/generate", json={"mapping": "douyin_order_query"})
    assert r.status_code == 200
    data = r.json()
    assert data["written"] is False
    assert "yaml" in data
    assert "capability" in data
    assert not (DEFAULT_CONFIG_DIR / "generated" / "ai_douyin_order_query.yaml").exists()


def test_generate_endpoint_write(client):
    r = client.post("/api/config/generate", json={"mapping": "douyin_order_query", "write": True})
    assert r.status_code == 200
    data = r.json()
    assert data["written"] is True
    target = DEFAULT_CONFIG_DIR / "generated" / "ai_douyin_order_query.yaml"
    try:
        assert target.exists()
        assert data["path"] == str(target)
    finally:
        target.unlink(missing_ok=True)
        try:
            if target.parent.exists() and not any(target.parent.iterdir()):
                target.parent.rmdir()
        except OSError:
            pass


def test_generate_endpoint_rejects_unknown_mapping(client):
    r = client.post("/api/config/generate", json={"mapping": "nope"})
    assert r.status_code == 422
