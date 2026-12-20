"""配置表单：表单 → YAML 的 schema 导出、校验、生成与落盘测试。"""

from __future__ import annotations

import pytest
import yaml
from fastapi.testclient import TestClient
from pydantic_ai.models.test import TestModel

from config_agent.config_form import (
    FormError,
    capability_forms,
    render_yaml,
    save_yaml,
    to_yaml,
)
from config_agent.loader import ConfigManager, DEFAULT_CONFIG_DIR
from config_agent.web import create_app


@pytest.fixture
def config():
    return ConfigManager().load()


@pytest.fixture
def client():
    app = create_app(ConfigManager().load(), model_override=TestModel())
    with TestClient(app) as c:
        yield c


def test_capability_forms_exports_input_schema(config):
    forms = capability_forms(config)
    assert forms, "应导出至少一个能力表单"
    names = {f["name"] for f in forms}
    assert "query_order" in names
    qo = next(f for f in forms if f["name"] == "query_order")
    assert qo["input_schema"]["type"] == "object"
    assert "order_id" in qo["input_schema"]["properties"]


def test_render_yaml_valid(config):
    doc = render_yaml(config, "query_order", {"order_id": "202612001"})
    assert doc == {"capability": "query_order", "args": {"order_id": "202612001"}}


def test_render_yaml_missing_required(config):
    with pytest.raises(FormError, match="order_id"):
        render_yaml(config, "query_order", {})


def test_render_yaml_unknown_capability(config):
    with pytest.raises(FormError, match="能力不存在"):
        render_yaml(config, "no_such_cap", {})


def test_to_yaml_is_valid_and_unicode(config):
    doc = render_yaml(config, "normalize_query", {"text": "查订单 2026"})
    text = to_yaml(doc)
    assert yaml.safe_load(text) == doc
    assert "查订单 2026" in text  # Unicode 不被转义成 \uXXXX


def test_save_yaml_writes_to_generated(config):
    # 用项目内固定目录规避沙箱 tmp_path 的 EEXIST 怪癖
    doc = render_yaml(config, "query_order", {"order_id": "SAVE001"})
    target = save_yaml(doc, DEFAULT_CONFIG_DIR)
    try:
        assert target.parent.name == "generated"
        assert target.name == "query_order.yaml"
        assert yaml.safe_load(target.read_text(encoding="utf-8")) == doc
    finally:
        target.unlink(missing_ok=True)
        try:
            if target.parent.exists() and not any(target.parent.iterdir()):
                target.parent.rmdir()
        except OSError:
            # 沙箱 trash broker 可能拦截 rmdir；空目录留着无害，不影响断言
            pass


def test_forms_endpoint(client):
    r = client.get("/api/config/forms")
    assert r.status_code == 200
    assert any(f["name"] == "query_order" for f in r.json())


def test_render_endpoint_preview(client):
    r = client.post("/api/config/render", json={
        "capability": "query_order", "values": {"order_id": "PREVIEW1"}, "write": False,
    })
    assert r.status_code == 200
    data = r.json()
    assert data["written"] is False
    assert yaml.safe_load(data["yaml"])["args"]["order_id"] == "PREVIEW1"


def test_render_endpoint_validation_error(client):
    r = client.post("/api/config/render", json={
        "capability": "query_order", "values": {}, "write": False,
    })
    assert r.status_code == 422
    assert "order_id" in r.json()["detail"]


def test_config_page_served(client):
    r = client.get("/config")
    assert r.status_code == 200
    assert "配置表单" in r.text
