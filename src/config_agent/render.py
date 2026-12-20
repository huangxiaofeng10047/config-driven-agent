"""Jinja2 渲染层：YAML 表达意图，渲染时把上游输出/上下文注入。"""

from __future__ import annotations

import os
from datetime import datetime, timezone
from typing import Any

from jinja2 import StrictUndefined, TemplateError
from jinja2.sandbox import SandboxedEnvironment

from .contracts import ContractViolation, validate_payload


class RenderError(Exception):
    """模板渲染失败。"""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _to_datetime(value: str | datetime) -> datetime:
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


PUBLIC_ENV_PREFIX = "APP_PUBLIC_"


class TemplateRenderer:
    """Jinja2 渲染器。

    用 SandboxedEnvironment 而非普通 Environment：YAML 的 args 属于可被注入的模板源，
    普通 Environment 下 `{{ ''.__class__.__mro__[1].__subclasses__() }}` 能逃逸到任意代码。
    环境变量不再全量暴露——只有 APP_PUBLIC_（公开）与 APP_SECRET_（→ secrets）两处白名单，
    模板读不到其它环境变量（4.5「YAML 注入 + 模板执行」致命组合的两道闸门）。
    """

    def __init__(self, secret_prefix: str = "APP_SECRET_"):
        self.secret_prefix = secret_prefix
        self.env = SandboxedEnvironment(undefined=StrictUndefined, autoescape=False, keep_trailing_newline=True)
        self.env.globals.update(
            now=_now,
            to_datetime=_to_datetime,
            env=self._public_env(),
            secrets=self._secrets(),
        )
        self.env.filters["iso"] = lambda value: _to_datetime(value).isoformat()

    def _public_env(self) -> dict[str, str]:
        """只放行显式标记为公开的环境变量，避免模板读到密钥/token。"""
        return {
            key[len(PUBLIC_ENV_PREFIX) :].lower(): value
            for key, value in os.environ.items()
            if key.startswith(PUBLIC_ENV_PREFIX)
        }

    def _secrets(self) -> dict[str, str]:
        return {
            key[len(self.secret_prefix) :].lower(): value
            for key, value in os.environ.items()
            if key.startswith(self.secret_prefix)
        }

    def render_value(self, value: Any, context: dict[str, Any]) -> Any:
        if isinstance(value, str):
            try:
                rendered = self.env.from_string(value).render(**context)
            except TemplateError as exc:
                raise RenderError(f"模板渲染失败 {value!r}: {exc}") from exc
            return rendered
        if isinstance(value, dict):
            return {key: self.render_value(item, context) for key, item in value.items()}
        if isinstance(value, list):
            return [self.render_value(item, context) for item in value]
        return value

    def render_step_args(
        self,
        *,
        args: dict[str, Any],
        inputs: dict[str, Any],
        steps: dict[str, dict[str, Any]],
        input_schema: dict[str, Any],
        contract_label: str,
    ) -> dict[str, Any]:
        context = {
            "input": inputs,
            "steps": steps,
            "env": self._public_env(),
            "secrets": self._secrets(),
        }
        rendered = self.render_value(args, context)
        try:
            validate_payload(rendered, input_schema, contract_label)
        except ContractViolation as exc:
            raise RenderError(str(exc)) from exc
        return rendered
