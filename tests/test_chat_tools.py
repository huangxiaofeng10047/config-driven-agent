"""聊天 Agent 的技能工具 / 能力工具注册与 SSE 工具事件。"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic_ai.models.test import TestModel

from config_agent import ConfigManager
from config_agent.chat import (
    _coerce_tool_args,
    ChatDelta,
    ChatDone,
    ChatService,
    ChatToolCall,
    ChatToolResult,
)
from config_agent.web import create_app

SKILL_TOOLS = {"list_skills", "load_skill", "read_skill_file"}


def test_coerce_tool_args():
    assert _coerce_tool_args({"order_id": "1"}) == {"order_id": "1"}
    assert _coerce_tool_args('{"order_id": "1"}') == {"order_id": "1"}
    assert _coerce_tool_args("a") == {"raw": "a"}  # 字符串不再抛 ValueError
    assert _coerce_tool_args(None) == {}


def test_agent_registers_skill_and_capability_tools():
    config = ConfigManager().load()
    svc = ChatService(config)
    tools = set(svc.agent._function_toolset.tools)
    assert SKILL_TOOLS <= tools
    # 每个配置里的 capability 都注册成同名工具
    for cap in config.capabilities:
        assert cap.name in tools
    # 工具参数 schema 来自 capability.input_schema
    query = svc.agent._function_toolset.tools["query_order"]
    schema = query.function_schema.json_schema
    assert "order_id" in schema["properties"]
    assert "order_id" in schema.get("required", [])


def test_tools_can_be_disabled():
    config = ConfigManager().load()
    config.chat.skills_enabled = False
    config.chat.capability_tools_enabled = False
    svc = ChatService(config)
    tools = set(svc.agent._function_toolset.tools)
    assert tools.isdisjoint(SKILL_TOOLS)
    assert tools.isdisjoint({cap.name for cap in config.capabilities})


def test_stream_emits_tool_call_and_result_events():
    config = ConfigManager().load()
    svc = ChatService(config)
    # TestModel 触发 query_order 工具调用
    svc.agent._model = TestModel(call_tools=["query_order"], custom_output_text="查到了")

    async def run():
        return [event async for event in svc.stream(None, "查订单 202612001")]

    events = asyncio.run(run())
    calls = [e for e in events if isinstance(e, ChatToolCall)]
    results = [e for e in events if isinstance(e, ChatToolResult)]
    deltas = [e for e in events if isinstance(e, ChatDelta)]
    assert any(c.name == "query_order" for c in calls)
    assert any(r.name == "query_order" for r in results)
    assert "order_id" in next(r.content for r in results if r.name == "query_order")
    assert "".join(d.text for d in deltas) == "查到了"
    assert any(isinstance(e, ChatDone) for e in events)


def test_sse_tool_events_reach_client():
    config = ConfigManager().load()
    app = create_app(config, model_override=TestModel(call_tools=["query_order"], custom_output_text="完成"))
    with TestClient(app) as client:
        r = client.post("/api/chat", json={"message": "查订单"})
    # 复用 test_chat 的解析思路
    events = []
    for block in r.text.strip().split("\n\n"):
        event, data = "message", ""
        for line in block.split("\n"):
            if line.startswith("event: "):
                event = line[7:]
            elif line.startswith("data: "):
                data = line[6:]
        if data:
            import json

            events.append((event, json.loads(data)))
    kinds = [e for e, _ in events]
    assert "tool_call" in kinds and "tool_result" in kinds
    assert any(d.get("name") == "query_order" for e, d in events if e == "tool_call")


def test_config_endpoint_lists_skills():
    config = ConfigManager().load()
    fixture_skills = Path(__file__).resolve().parent / "fixtures" / "skills"
    app = create_app(config, model_override=TestModel(), skills_root=fixture_skills)
    with TestClient(app) as client:
        data = client.get("/api/config").json()
    assert data["skills_enabled"] is True and data["capability_tools_enabled"] is True
    assert {s["name"] for s in data["skills"]} == {"skill-a", "skill-b"}
