"""表单 → YAML 配置生成（最后一公里）。

把 capability 的 input_schema 作为唯一真相源：
1. capability_forms() 把契约导出成前端表单可消费的 schema；
2. render_yaml() 用同一份契约校验表单值，再生成缩进规范的 YAML；
3. save_yaml() 把结果落盘到 config/generated/<capability>.yaml（路径安全）。

这样「用户填表、后台吐 YAML」，彻底消灭手写 YAML 的缩进/转义错误。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from .contracts import ContractViolation, validate_payload
from .loader import DEFAULT_CONFIG_DIR
from .models import AppConfig, check_snake_case

CONFIG_SUBDIR = "generated"


class FormError(Exception):
    """表单数据不符合契约，或能力不存在。"""


def capability_forms(config: AppConfig) -> list[dict[str, Any]]:
    """导出所有能力的输入契约，供表单动态渲染。"""
    return [
        {
            "name": cap.name,
            "description": cap.description,
            "input_schema": cap.input_schema,
        }
        for cap in config.capabilities
    ]


def render_yaml(config: AppConfig, capability: str, values: dict[str, Any]) -> dict[str, Any]:
    """校验表单值并生成 YAML 文档结构（不落盘）。"""
    cap = next((item for item in config.capabilities if item.name == capability), None)
    if cap is None:
        raise FormError(f"能力不存在: {capability}")
    try:
        validate_payload(values, cap.input_schema, f"{capability}.input")
    except ContractViolation as exc:
        raise FormError(str(exc)) from exc
    return {"capability": cap.name, "args": values}


def to_yaml(doc: dict[str, Any]) -> str:
    """用 PyYAML 序列化——缩进、转义、Unicode 全部交给库，杜绝手写错误。"""
    return yaml.safe_dump(doc, allow_unicode=True, sort_keys=False)


def save_yaml(doc: dict[str, Any], root: Path | str | None = None) -> Path:
    """写入 config/generated/<capability>.yaml，文件名走 snake_case 校验防越界。"""
    name = check_snake_case(doc["capability"])
    base = Path(root) if root else DEFAULT_CONFIG_DIR
    target_dir = base / CONFIG_SUBDIR
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / f"{name}.yaml"
    target.write_text(to_yaml(doc), encoding="utf-8")
    return target
