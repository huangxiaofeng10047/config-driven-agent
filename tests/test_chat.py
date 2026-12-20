"""SSE 聊天端点的集成测试（用 TestModel，不依赖真实模型）。"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from pydantic_ai.models.test import TestModel

from config_agent.loader import ConfigManager
from config_agent.web import create_app


@pytest.fixture
def client():
    config = ConfigManager().load()
    app = create_app(config, model_override=TestModel(custom_output_text="这是一段流式回复"))
    with TestClient(app) as c:
        yield c


def parse_sse(text: str) -> list[tuple[str, dict]]:
    events = []
    for block in text.strip().split("\n\n"):
        event, data = "message", ""
        for line in block.split("\n"):
            if line.startswith("event: "):
                event = line[7:]
            elif line.startswith("data: "):
                data = line[6:]
        if data:
            import json

            events.append((event, json.loads(data)))
    return events


def test_health(client):
    assert client.get("/api/health").json()["status"] == "ok"


def test_index_page(client):
    r = client.get("/")
    assert r.status_code == 200 and "配置驱动 Agent" in r.text


def test_sse_stream(client):
    with client.stream("POST", "/api/chat", json={"message": "你好"}) as r:
        assert r.status_code == 200
        assert "text/event-stream" in r.headers["content-type"]
        body = "".join(r.iter_text())

    events = parse_sse(body)
    assert events[0][0] == "start"
    assert any(e == "delta" for e, _ in events)
    assert events[-1][0] == "done"
    done = events[-1][1]
    assert done["session_id"] and done["turns"] >= 1 and done["usage"]["requests"] >= 1
    # 拼回所有 delta 应得到模型原文
    assert "".join(d["text"] for e, d in events if e == "delta") == "这是一段流式回复"


def test_multi_turn_session(client):
    r1 = client.post("/api/chat", json={"message": "第一句"})
    sid = next(d for e, d in parse_sse(r1.text) if e == "done")["session_id"]

    r2 = client.post("/api/chat", json={"message": "第二句", "session_id": sid})
    done2 = next(d for e, d in parse_sse(r2.text) if e == "done")
    assert done2["session_id"] == sid
    assert done2["turns"] == 2  # 两轮用户消息都在历史里

    # GET /api/sessions 能看到这个会话，标题取首句用户消息
    sessions = client.get("/api/sessions").json()
    match = next(s for s in sessions if s["session_id"] == sid)
    assert match["turns"] == 2
    assert match["title"] == "第一句"

    # GET /api/sessions/{id}/messages 读出可渲染的对话历史
    history = client.get(f"/api/sessions/{sid}/messages").json()
    assert [m["role"] for m in history] == ["user", "assistant", "user", "assistant"]
    assert history[0]["text"] == "第一句"
    assert history[2]["text"] == "第二句"
    assert all(m["text"] for m in history)

    # DELETE 后消失，历史接口 404
    assert client.delete(f"/api/sessions/{sid}").status_code == 200
    assert sid not in [s["session_id"] for s in client.get("/api/sessions").json()]
    assert client.get(f"/api/sessions/{sid}/messages").status_code == 404


def test_sessions_are_independent(client):
    """新建会话不应覆盖旧会话：两条独立会话共存，历史互不串。"""
    r1 = client.post("/api/chat", json={"message": "会话甲的第一句"})
    sid_a = next(d for e, d in parse_sse(r1.text) if e == "done")["session_id"]
    r2 = client.post("/api/chat", json={"message": "会话乙的第一句"})
    sid_b = next(d for e, d in parse_sse(r2.text) if e == "done")["session_id"]

    assert sid_a != sid_b  # 两次不传 session_id 必须生成不同会话
    ids = [s["session_id"] for s in client.get("/api/sessions").json()]
    assert sid_a in ids and sid_b in ids  # 两个都还在，没有互相覆盖

    hist_a = [m["text"] for m in client.get(f"/api/sessions/{sid_a}/messages").json() if m["role"] == "user"]
    hist_b = [m["text"] for m in client.get(f"/api/sessions/{sid_b}/messages").json() if m["role"] == "user"]
    assert hist_a == ["会话甲的第一句"]
    assert hist_b == ["会话乙的第一句"]

    # 删掉其中一个，另一个不受影响
    assert client.delete(f"/api/sessions/{sid_a}").status_code == 200
    ids = [s["session_id"] for s in client.get("/api/sessions").json()]
    assert sid_a not in ids and sid_b in ids


def test_empty_message_rejected(client):
    assert client.post("/api/chat", json={"message": "  "}).status_code == 400


def test_openapi_exports_capability_schemas(client):
    """能力契约单向导出到 OpenAPI：HTTP 接口文档 + 业务数据 schema 都在。"""
    schemas = client.get("/openapi.json").json()["components"]["schemas"]

    # FastAPI 自带的接口 schema 仍在
    assert "ChatRequest" in schemas
    # 能力契约以 Capability<Name>Input/Output 出现，不与自带 schema 冲突
    assert "CapabilityQueryOrderInput" in schemas
    assert "CapabilityQueryOrderOutput" in schemas

    inp = schemas["CapabilityQueryOrderInput"]
    assert inp["properties"]["order_id"]["type"] == "string"
    assert inp["required"] == ["order_id"]

    out = schemas["CapabilityQueryOrderOutput"]
    assert set(out["required"]) == {"order_id", "amount", "status"}
    # amount 的 anyOf(number|string) 业务例外原样导出
    assert {v["type"] for v in out["properties"]["amount"]["anyOf"]} == {"number", "string"}


def test_openapi_export_is_idempotent_and_non_mutating():
    """重复生成文档不重复注入，也不污染 config 里的契约对象。"""
    from pydantic_ai.models.test import TestModel

    from config_agent.web import create_app

    config = ConfigManager().load()
    app = create_app(config, model_override=TestModel())

    first = app.openapi()["components"]["schemas"]
    second = app.openapi()["components"]["schemas"]
    assert first is second  # FastAPI 缓存了同一份文档
    assert len([k for k in first if k.startswith("Capability")]) == len(config.capabilities) * 2

    exported = first["CapabilityQueryOrderInput"]
    assert "title" in exported and "description" in exported
    # 注入的是深拷贝：文档里加的 title/description 没写回 YAML 契约对象
    cap = next(c for c in config.capabilities if c.name == "query_order")
    assert "title" not in cap.input_schema
