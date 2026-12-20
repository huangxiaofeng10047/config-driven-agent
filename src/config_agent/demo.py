"""离线演示用的能力实现。真实项目里换成 HTTP / 数据库 / 内部 SDK 即可。"""

from __future__ import annotations

import re
from typing import Any


def normalize_query(text: str) -> dict[str, Any]:
    match = re.search(r"\d{6,}", text)
    return {
        "order_id": match.group(0) if match else "202612001",
        "keywords": [word for word in re.split(r"\W+", text) if word],
    }


def query_order(order_id: str) -> dict[str, Any]:
    # 以 9 结尾的订单表示未结算：amount 用 "N/A"，验证业务例外能穿过契约。
    amount: float | str = "N/A" if order_id.endswith("9") else round(12.5 + len(order_id), 2)
    # 运单号供客户投诉场景的物流查询步骤使用；无额外副作用。
    tracking_number = "SF1234567890" if order_id.endswith("1") else "YT9876543210"
    return {
        "order_id": order_id,
        "amount": amount,
        "status": "pending" if amount == "N/A" else "paid",
        "tracking_number": tracking_number,
    }


def summarize_order(order_id: str, amount: Any, status: str) -> dict[str, Any]:
    return {"summary": f"订单 {order_id} 状态 {status}，金额 {amount}"}
