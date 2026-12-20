"""客户投诉场景的离线能力实现：纯函数、无外部副作用。

物流/赔偿/邮件都用内存数据模拟，便于离线演示 DAG 编排；真实项目里
把对应函数换成 HTTP / 数据库执行器即可，能力契约和场景 YAML 不用动。
"""

from __future__ import annotations

from typing import Any

# 假物流库：运单号 -> 预计到达时间（ISO 字符串，相对"现在"由场景模板计算延误天数）
_TRACKING: dict[str, dict[str, Any]] = {
    "SF1234567890": {"status": "delayed", "arrival_time": "2026-12-10T09:00:00+00:00", "carrier": "顺丰"},
    "YT9876543210": {"status": "delivered", "arrival_time": "2026-12-15T18:30:00+00:00", "carrier": "圆通"},
}

# 发件只记录到内存，不真发邮件（无外部副作用）
_SENT_MAIL: list[dict[str, str]] = []


def query_tracking(tracking_number: str) -> dict[str, Any]:
    record = _TRACKING.get(tracking_number)
    if record is None:
        return {"status": "not_found", "arrival_time": "", "carrier": ""}
    return dict(record)


def generate_compensation(order_status: str, delay_days: str) -> dict[str, Any]:
    """按延误天数算补偿：延迟越久额度越高，未结算订单不发放。"""
    try:
        days = int(delay_days)
    except (TypeError, ValueError):
        days = 0
    if order_status == "pending" or days <= 0:
        return {"eligible": False, "amount": 0.0, "reason": "未结算或无延误"}
    amount = min(50.0, round(days * 5.0, 2))
    return {"eligible": True, "amount": amount, "reason": f"延误 {days} 天"}


def send_email(to: str, content: str) -> dict[str, Any]:
    """只记录邮件内容到内存，不调用任何邮件服务。"""
    if "@" not in to:
        return {"ok": False, "to": to, "error": "非法邮箱地址"}
    _SENT_MAIL.append({"to": to, "content": content})
    return {"ok": True, "to": to, "sent": len(_SENT_MAIL)}


def sent_mail() -> list[dict[str, str]]:
    """测试辅助：查看已记录的邮件。"""
    return list(_SENT_MAIL)
