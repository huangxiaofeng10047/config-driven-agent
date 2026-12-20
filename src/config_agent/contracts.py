"""JSON Schema 一处定义，多处复用：运行时校验 + LLM 结构化输出类型。"""

from __future__ import annotations

from typing import Any, Literal, Union

from jsonschema import Draft202012Validator
from pydantic import BaseModel, Field, create_model

from .models import CapabilitySpec

_PRIMITIVES: dict[str, Any] = {
    "string": str,
    "number": float,
    "integer": int,
    "boolean": bool,
    "null": type(None),
}


class ContractViolation(Exception):
    """输入/输出不符合 capability 的 JSON Schema。"""


def validate_payload(instance: Any, schema: dict[str, Any], label: str) -> None:
    errors = sorted(Draft202012Validator(schema).iter_errors(instance), key=lambda e: e.path)
    if errors:
        details = "; ".join(f"{'/'.join(map(str, e.absolute_path)) or '<root>'}: {e.message}" for e in errors)
        raise ContractViolation(f"{label} 不符合契约: {details}")


def _type_for(schema: dict[str, Any]) -> Any:
    if "anyOf" in schema:
        members = tuple(_type_for(part) for part in schema["anyOf"])
        return Union[members]  # noqa: UP007 - 运行时构造，保留 Union 以兼容 3.10+
    kind = schema.get("type")
    if kind in _PRIMITIVES:
        return _PRIMITIVES[kind]
    if kind == "array":
        item = _type_for(schema.get("items", {}))
        return list[item]
    if kind == "object" or isinstance(kind, list):
        return dict[str, Any]
    if "enum" in schema and kind is None:
        return Literal.__getitem__(tuple(schema["enum"]))
    return Any


def build_output_model(capability: CapabilitySpec) -> type[BaseModel]:
    """把 capability 的 output_schema 编译成 Pydantic 模型，交给 Agent 做 output_type。"""
    schema = capability.output_schema
    required = set(schema.get("required", []))
    fields: dict[str, Any] = {}
    for name, prop in schema.get("properties", {}).items():
        annotation = _type_for(prop)
        description = prop.get("description")
        if name in required:
            fields[name] = (annotation, Field(..., description=description) if description else ...)
        else:
            fields[name] = (annotation, Field(None, description=description) if description else None)
    model_name = "".join(part.title() for part in capability.name.split("_")) + "Output"
    return create_model(model_name, __base__=BaseModel, **fields)
