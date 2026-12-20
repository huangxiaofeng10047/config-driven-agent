"""执行器绑定层：执行器反向声明能力，端点/函数映射全部来自 YAML。"""

from __future__ import annotations

import asyncio
import importlib
import inspect
import json
import re
import sqlite3
from abc import ABC, abstractmethod
from pathlib import Path
from dataclasses import dataclass
from typing import Any

import httpx

from .llm import AgentDeps, build_llm_agent
from .models import AppConfig, CapabilitySpec, ExecutorSpec


@dataclass
class ExecContext:
    capability: CapabilitySpec
    args: dict[str, Any]
    inputs: dict[str, Any]
    upstream: dict[str, dict[str, Any]]


class ExecutorError(Exception):
    """执行器自身失败（区别于契约校验失败）。"""


class RetryableExecutorError(ExecutorError):
    """可以重试的失败（网络超时、5xx 等）。"""


class BaseExecutor(ABC):
    def __init__(self, spec: ExecutorSpec, config: AppConfig, model_override: Any = None):
        self.spec = spec
        self.config = config
        self.model_override = model_override

    @abstractmethod
    async def run(self, ctx: ExecContext) -> Any: ...


class EchoExecutor(BaseExecutor):
    """把渲染后的参数原样返回，方便离线演示和契约测试。"""

    async def run(self, ctx: ExecContext) -> Any:
        return dict(ctx.args)


class PythonExecutor(BaseExecutor):
    """从 YAML 配置的函数表里解析 dotted path，不再往代码里塞能力映射。"""

    def __init__(self, spec: ExecutorSpec, config: AppConfig, model_override: Any = None):
        super().__init__(spec, config, model_override)
        self.functions = {
            capability: self._resolve(path)
            for capability, path in spec.config.get("functions", {}).items()
        }
        missing = set(spec.capabilities) - set(self.functions)
        if missing:
            raise ExecutorError(f"执行器 {spec.name} 缺少函数映射：{', '.join(sorted(missing))}")

    @staticmethod
    def _resolve(path: str) -> Any:
        module_name, _, func_name = path.rpartition(".")
        if not module_name:
            raise ExecutorError(f"函数路径必须是 module.func 形式：{path!r}")
        module = importlib.import_module(module_name)
        try:
            return getattr(module, func_name)
        except AttributeError as exc:
            raise ExecutorError(f"找不到函数 {path}") from exc

    async def run(self, ctx: ExecContext) -> Any:
        func = self.functions[ctx.capability.name]
        try:
            result = func(**ctx.args)
            if inspect.isawaitable(result):
                result = await result
            return result
        except (RetryableExecutorError, ExecutorError):
            raise
        except Exception as exc:
            raise ExecutorError(f"Python 执行器 {self.spec.name} 调用 {ctx.capability.name} 失败: {exc}") from exc


class HttpExecutor(BaseExecutor):
    """endpoint 来自执行器 YAML 的 endpoints 映射，新增能力只改配置。"""

    async def run(self, ctx: ExecContext) -> Any:
        endpoints = self.spec.config.get("endpoints", {})
        endpoint = endpoints.get(ctx.capability.name)
        if not endpoint:
            raise ExecutorError(f"执行器 {self.spec.name} 没有配置 {ctx.capability.name} 的 endpoint")
        base_url = self.spec.config.get("base_url")
        if not base_url:
            raise ExecutorError(f"执行器 {self.spec.name} 缺少 base_url")

        try:
            path = endpoint.format(**ctx.args)
        except KeyError as exc:
            raise ExecutorError(f"endpoint {endpoint!r} 缺少参数 {exc}") from exc

        method = str(self.spec.config.get("method", "GET")).upper()
        async with httpx.AsyncClient(base_url=base_url, timeout=self.spec.timeout) as client:
            try:
                if method == "GET":
                    response = await client.get(path, params=ctx.args)
                else:
                    response = await client.request(method, path, json=ctx.args)
                response.raise_for_status()
            except (httpx.TimeoutException, httpx.NetworkError, httpx.HTTPStatusError) as exc:
                retryable = not isinstance(exc, httpx.HTTPStatusError) or exc.response.status_code >= 500
                error_cls = RetryableExecutorError if retryable else ExecutorError
                raise error_cls(f"HTTP {method} {path} 失败: {exc}") from exc
        try:
            return response.json()
        except ValueError:
            return {"text": response.text}


class LlmExecutor(BaseExecutor):
    """每个 capability 编译成一个 Pydantic AI Agent，输出直接是校验过的模型。"""

    def __init__(self, spec: ExecutorSpec, config: AppConfig, model_override: Any = None):
        super().__init__(spec, config, model_override)
        model = model_override or spec.config.get("model") or config.model
        base_url = spec.config.get("base_url") or config.ollama_base_url
        self.agents = {
            cap: build_llm_agent(config.capability(cap), model, base_url) for cap in spec.capabilities
        }

    async def run(self, ctx: ExecContext) -> Any:
        prompt = (
            f"任务：{ctx.capability.description}\n"
            f"输入：{json.dumps(ctx.args, ensure_ascii=False, default=str)}\n"
            "请严格按契约输出。"
        )
        deps = AgentDeps(capability=ctx.capability, upstream=ctx.upstream)
        result = await self.agents[ctx.capability.name].run(prompt, deps=deps)
        return result.output.model_dump()


class SqliteExecutor(BaseExecutor):
    """只读 SQLite 查询执行器：SQL 来自 YAML，参数走命名占位符绑定。

    安全边界：db_path 相对项目根解析（拒绝 ../ 越界；绝对路径需显式 allow_absolute）、
    文件必须已存在、SQL 只准单条 SELECT/WITH、参数只绑定 SQL 里出现的占位符、
    以只读模式打开连接（写操作在 DB 层也被拒绝）。
    """

    _PLACEHOLDER = re.compile(r":([A-Za-z_][A-Za-z0-9_]*)")
    _MULTI_STMT = re.compile(r";\s*\S")

    def __init__(self, spec: ExecutorSpec, config: AppConfig, model_override: Any = None):
        super().__init__(spec, config, model_override)
        cfg = spec.config
        raw_path = cfg.get("db_path")
        if not raw_path or not isinstance(raw_path, str):
            raise ExecutorError(f"执行器 {spec.name} 缺少 db_path")

        self.db_path = self._resolve_db_path(raw_path, bool(cfg.get("allow_absolute", False)))
        self.queries = cfg.get("queries", {})
        if not isinstance(self.queries, dict):
            raise ExecutorError(f"执行器 {spec.name} 的 queries 必须是映射")
        missing = set(spec.capabilities) - set(self.queries)
        if missing:
            raise ExecutorError(f"执行器 {spec.name} 缺少 SQL 映射：{', '.join(sorted(missing))}")
        for cap, sql in self.queries.items():
            self._validate_sql(cap, sql)

    @staticmethod
    def _resolve_db_path(raw: str, allow_absolute: bool) -> Path:
        root = Path(__file__).resolve().parents[2]
        path = Path(raw).expanduser()
        if path.is_absolute():
            if not allow_absolute:
                raise ExecutorError(
                    f"db_path 不允许绝对路径 {raw!r}（确需则用 allow_absolute: true 显式开启）"
                )
            resolved = path.resolve()
        else:
            resolved = (root / path).resolve()
            try:
                resolved.relative_to(root)
            except ValueError as exc:
                raise ExecutorError(f"db_path 越出项目根：{raw!r}") from exc
        if not resolved.is_file():
            raise ExecutorError(f"db_path 不存在或不是文件：{resolved}")
        return resolved

    @classmethod
    def _validate_sql(cls, cap: str, sql: Any) -> None:
        if not isinstance(sql, str) or not sql.strip():
            raise ExecutorError(f"{cap} 的 SQL 必须是非空字符串")
        if cls._MULTI_STMT.search(sql):
            raise ExecutorError(f"{cap} 的 SQL 不允许多条语句")
        head = sql.lstrip().upper()
        if not (head.startswith("SELECT ") or head.startswith("WITH ")):
            raise ExecutorError(f"{cap} 的 SQL 必须是只读的 SELECT/WITH")

    async def run(self, ctx: ExecContext) -> Any:
        sql = self.queries[ctx.capability.name]
        placeholders = set(self._PLACEHOLDER.findall(sql))
        missing = placeholders - set(ctx.args)
        if missing:
            raise ExecutorError(f"{ctx.capability.name} 缺少 SQL 参数：{', '.join(sorted(missing))}")
        # 只绑定 SQL 里实际出现的占位符，忽略多余参数；值一律走参数绑定，绝不拼进 SQL。
        params = {name: ctx.args[name] for name in placeholders}

        def query() -> dict[str, Any]:
            # uri=True + mode=ro：在 DB 层再上一道只读锁，即使 SQL 被改也写不进去。
            uri = f"file:{self.db_path}?mode=ro"
            conn = sqlite3.connect(uri, uri=True, timeout=self.spec.timeout)
            try:
                conn.row_factory = sqlite3.Row
                cursor = conn.execute(sql, params)
                # 包成 {"rows": [...]} 以匹配 output_schema 的 object 契约。
                return {"rows": [dict(row) for row in cursor.fetchall()]}
            finally:
                conn.close()

        try:
            return await asyncio.wait_for(asyncio.to_thread(query), timeout=self.spec.timeout)
        except asyncio.TimeoutError as exc:
            raise RetryableExecutorError(f"SQLite 查询超时：{ctx.capability.name}") from exc
        except sqlite3.Error as exc:
            raise ExecutorError(f"SQLite 查询失败：{ctx.capability.name}: {exc}") from exc


_KINDS: dict[str, type[BaseExecutor]] = {
    "echo": EchoExecutor,
    "python": PythonExecutor,
    "http": HttpExecutor,
    "llm": LlmExecutor,
    "sqlite": SqliteExecutor,
}


@dataclass
class BoundExecutor:
    capability: str
    spec: ExecutorSpec
    instance: BaseExecutor


def bind_executors(config: AppConfig, model_override: Any = None) -> dict[str, BoundExecutor]:
    """反向声明绑定：遍历执行器的 capabilities，得到 capability -> executor 路由。"""
    bindings: dict[str, BoundExecutor] = {}
    duplicate: list[str] = []
    for spec in config.executors:
        instance = _KINDS[spec.kind](spec, config, model_override)
        for capability in spec.capabilities:
            if capability in bindings:
                duplicate.append(capability)
                continue  # 先声明者优先；环境覆盖可通过改 capabilities 列表换绑
            bindings[capability] = BoundExecutor(capability, spec, instance)
    if duplicate:
        # 不静默吞掉：让运维知道哪些能力有多个可选执行器。
        print(f"[config-agent] 警告：能力有多个执行器，采用先声明者：{', '.join(sorted(set(duplicate)))}")
    return bindings
