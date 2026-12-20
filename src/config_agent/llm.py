"""Pydantic AI 接线：capability 的 JSON Schema 编译成 output_type，业务规则用 ModelRetry 纠偏。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from pydantic_ai import Agent, ModelRetry, RunContext
from pydantic_ai.models.ollama import OllamaModel
from pydantic_ai.models.test import TestModel
from pydantic_ai.providers.ollama import OllamaProvider

from .contracts import build_output_model
from .models import CapabilitySpec


@dataclass
class AgentDeps:
    """类型化的依赖注入：模型可以用工具读取上游结果，而不是靠 prompt 拼接。"""

    capability: CapabilitySpec
    upstream: dict[str, dict[str, Any]]


def resolve_model(model: Any, ollama_base_url: str = "http://127.0.0.1:11434/v1") -> Any:
    """把配置里的模型字符串解析成 Model 对象。

    - `ollama:<name>` → 显式注入 OllamaProvider(base_url=...)（v2 强制要求）
    - `test` → TestModel，免 API 验证链路
    - 已经是 Model 实例（如 FunctionModel）→ 原样返回
    - 其他 provider 字符串（openai:/anthropic:…）→ 交给 pydantic-ai 自行推断
    """
    if isinstance(model, str) and model.startswith("ollama:"):
        name = model.split(":", 1)[1]
        return OllamaModel(name, provider=OllamaProvider(base_url=ollama_base_url))
    if model == "test":
        return TestModel()
    return model


def build_llm_agent(
    capability: CapabilitySpec,
    model: Any = None,
    ollama_base_url: str = "http://127.0.0.1:11434/v1",
) -> Agent[AgentDeps, Any]:
    output_model = build_output_model(capability)
    rules = "\n".join(
        f"- {rule.field}: 字符串只允许 {rule.allowed_strings or '无'}，数值下限 {rule.min_value}"
        for rule in capability.validation_rules
    )
    instructions = (
        f"你是「{capability.name}」能力的结构化输出生成器。\n"
        f"职责：{capability.description}\n"
        "只输出契约要求的字段，不要编造上游数据里没有的事实；缺失信息用 null。\n"
        f"业务规则：\n{rules or '- 无额外规则'}\n"
        "如果需要上游数据，调用 get_upstream_value 工具，不要凭空猜测。"
    )
    agent = Agent(
        resolve_model(model or "ollama:qwen3:8b", ollama_base_url),
        deps_type=AgentDeps,
        output_type=output_model,
        instructions=instructions,
        retries=2,
        defer_model_check=True,
    )

    @agent.tool
    def get_upstream_value(ctx: RunContext[AgentDeps], path: str) -> str:
        """按点号路径读取上游步骤输出，例如 steps.query_order.output.order_id。"""
        value: Any = ctx.deps.upstream
        for part in path.split("."):
            if not isinstance(value, dict) or part not in value:
                return ""
            value = value[part]
        return str(value)

    @agent.output_validator
    def validate_business_rules(ctx: RunContext[AgentDeps], output: Any) -> Any:
        for rule in ctx.deps.capability.validation_rules:
            value = getattr(output, rule.field, None)
            if isinstance(value, str) and rule.allowed_strings and value not in rule.allowed_strings:
                raise ModelRetry(
                    f"{rule.field}={value!r} 不合法，字符串只允许 {rule.allowed_strings}；请修正后重答。"
                )
            if rule.min_value is not None and isinstance(value, (int, float)) and value < rule.min_value:
                raise ModelRetry(f"{rule.field}={value} 小于下限 {rule.min_value}；请修正后重答。")
        return output

    return agent
