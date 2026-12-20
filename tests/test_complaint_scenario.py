"""客户投诉场景：离线 DAG 全流程 + 日期运算 + 无副作用。"""

from __future__ import annotations

import asyncio

import pytest

from config_agent.complaint_demo import sent_mail
from config_agent.engine import DagEngine, StepError
from config_agent.executors import bind_executors
from config_agent.loader import ConfigManager

SCENARIO = "customer_complaint_resolution"


@pytest.fixture
def engine():
    config = ConfigManager().load()
    return DagEngine(config, bind_executors(config, model_override=object()))


@pytest.mark.asyncio
async def test_full_flow(engine):
    summary = await engine.run(SCENARIO, {"order_id": "202612001", "customer_email": "vip@example.com"})

    # 4 步线性 DAG
    assert summary.levels == [["query_order"], ["query_tracking"], ["generate_compensation"], ["send_email"]]

    order = summary.output("query_order")
    assert order["order_id"] == "202612001" and order["status"] == "paid"
    assert order["tracking_number"] == "SF1234567890"

    tracking = summary.output("query_tracking")
    assert tracking["status"] == "delayed" and tracking["carrier"] == "顺丰"

    comp = summary.output("generate_compensation")
    assert comp["eligible"] is True and comp["amount"] > 0
    assert "延误" in comp["reason"]

    mail = summary.output("send_email")
    assert mail["ok"] is True and mail["to"] == "vip@example.com"
    assert mail["sent"] == len(sent_mail())


@pytest.mark.asyncio
async def test_compensation_amount_matches_delay(engine):
    """延误天数由 now() - to_datetime(arrival) 算出，赔偿按 5 元/天、上限 50。"""
    summary = await engine.run(SCENARIO, {"order_id": "202612001", "customer_email": "a@b.com"})
    comp = summary.output("generate_compensation")
    assert 0 < comp["amount"] <= 50.0


@pytest.mark.asyncio
async def test_invalid_email_rejected_by_capability(engine):
    """非法邮箱：send_email 能力返回 ok=False，契约仍通过（结构化 error 供模型转述）。"""
    summary = await engine.run(SCENARIO, {"order_id": "202612001", "customer_email": "not-an-email"})
    assert summary.output("send_email")["ok"] is False


@pytest.mark.asyncio
async def test_bad_scenario_input_rejected(engine):
    with pytest.raises(StepError, match="输入"):
        await engine.run(SCENARIO, {"order_id": "202612001"})  # 缺 customer_email


@pytest.mark.parametrize("order_id,tracking", [
    ("202612001", "SF1234567890"),
    ("202612009", "YT9876543210"),
])
@pytest.mark.asyncio
async def test_tracking_number_from_order(engine, order_id, tracking):
    summary = await engine.run(SCENARIO, {"order_id": order_id, "customer_email": "x@y.com"})
    assert summary.output("query_order")["tracking_number"] == tracking
