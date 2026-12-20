"""SSE 聊天服务：会话管理 + 流式 Agent 运行 + 技能/能力工具。

设计：
- 服务端按 session_id 存 ModelMessage 历史，支持空闲 TTL 清理
- 流式输出用 pydantic-ai 的 `run_stream_events()`：文本 delta + 工具调用/结果 + 最终 usage
- 两类工具在 Agent 创建时注册：
  1. 技能工具（SKILL.md）：list_skills / load_skill / read_skill_file，渐进式披露
  2. YAML 能力工具：把 config/ 里每个 capability 编译成带 schema 的 function tool，
     复用现有执行器（python/http/llm/echo），新增能力只改 YAML 不改代码
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import Field, create_model
from pydantic_ai import Agent, RunContext
from pydantic_ai.messages import ModelMessage, ModelRequest, ModelResponse, TextPart, UserPromptPart

from .contracts import _type_for, validate_payload
from .executors import ExecContext, bind_executors
from .llm import resolve_model
from .models import AppConfig, CapabilitySpec
from .context import ContextBuilder
from .skills import SkillError, SkillRegistry

# pydantic-ai 2.82 的事件类型（从顶层导入，稳定公开 API）
from pydantic_ai import FunctionToolCallEvent, FunctionToolResultEvent, PartDeltaEvent, TextPartDelta


@dataclass
class ChatSession:
    session_id: str
    messages: list[ModelMessage] = field(default_factory=list)
    updated_at: float = field(default_factory=time.monotonic)
    locked: bool = False  # 同一会话同时只允许一个生成，避免历史交错

    def touch(self) -> None:
        self.updated_at = time.monotonic()


class SessionStore:
    """内存会话表：并发安全，空闲超时清理。生产可换成 Redis/DB。"""

    def __init__(self, ttl_seconds: float = 3600):
        self.ttl = ttl_seconds
        self._sessions: dict[str, ChatSession] = {}
        self._lock = asyncio.Lock()

    async def get_or_create(self, session_id: str | None) -> ChatSession:
        async with self._lock:
            key = session_id or uuid.uuid4().hex
            session = self._sessions.get(key)
            if session is None:
                session = ChatSession(session_id=key)
                self._sessions[key] = session
            else:
                session.touch()
            return session

    async def list(self) -> list[dict[str, object]]:
        async with self._lock:
            now = time.monotonic()
            return [
                {
                    "session_id": s.session_id,
                    "title": self._title(s),
                    "turns": self._turn_count(s),
                    "idle_seconds": round(now - s.updated_at, 1),
                }
                for s in self._sessions.values()
            ]

    async def get_history(self, session_id: str) -> list[dict[str, str]] | None:
        """返回可读的对话历史 [{"role": "user"|"assistant", "text": ...}]；不存在返回 None。"""
        async with self._lock:
            session = self._sessions.get(session_id)
            if session is None:
                return None
            return self._readable(session.messages)

    async def delete(self, session_id: str) -> bool:
        async with self._lock:
            return self._sessions.pop(session_id, None) is not None

    async def save_messages(self, session: ChatSession, messages: list[ModelMessage]) -> None:
        async with self._lock:
            session.messages = messages
            session.touch()

    async def cleanup_expired(self) -> int:
        async with self._lock:
            now = time.monotonic()
            expired = [key for key, s in self._sessions.items() if not s.locked and now - s.updated_at > self.ttl]
            for key in expired:
                del self._sessions[key]
            return len(expired)

    @staticmethod
    def _turn_count(session: ChatSession) -> int:
        return sum(
            1
            for msg in session.messages
            if isinstance(msg, ModelRequest) and any(isinstance(part, UserPromptPart) for part in msg.parts)
        )

    @staticmethod
    def _readable(messages: list[ModelMessage]) -> list[dict[str, str]]:
        """把 pydantic-ai 消息转成前端可直接渲染的 user/assistant 文本对。"""
        out: list[dict[str, str]] = []
        for msg in messages:
            if isinstance(msg, ModelRequest):
                for part in msg.parts:
                    if isinstance(part, UserPromptPart) and isinstance(part.content, str):
                        out.append({"role": "user", "text": part.content})
            elif isinstance(msg, ModelResponse):
                for part in msg.parts:
                    if isinstance(part, TextPart) and part.content:
                        out.append({"role": "assistant", "text": part.content})
        return out

    @staticmethod
    def _title(session: ChatSession) -> str:
        """用首条用户消息作为会话标题，截断到 24 字。"""
        for msg in session.messages:
            if isinstance(msg, ModelRequest):
                for part in msg.parts:
                    if isinstance(part, UserPromptPart) and isinstance(part.content, str) and part.content.strip():
                        text = part.content.strip().replace("\n", " ")
                        return text[:24] + ("…" if len(text) > 24 else "")
        return "新会话"


class ChatBusy(Exception):
    """同一会话已有生成在进行中。"""


@dataclass
class ChatDelta:
    text: str


@dataclass
class ChatToolCall:
    """模型发起一次工具调用（技能加载或能力执行）。"""

    name: str
    args: dict[str, Any]


@dataclass
class ChatToolResult:
    name: str
    content: str


@dataclass
class ChatDone:
    session_id: str
    turns: int
    usage: dict[str, int]


@dataclass
class ChatDeps:
    """工具函数的运行时依赖：技能注册表 + 能力执行器绑定。"""

    skills: SkillRegistry
    bindings: dict[str, Any]


def _coerce_tool_args(raw: Any) -> dict[str, Any]:
    """把工具调用参数规范成 dict。

    pydantic-ai 通常给 dict，但部分模型（如 Ollama 的某些返回）会把 args
    塞成字符串化 JSON 甚至普通字符串，直接 dict(raw) 会抛 ValueError。
    """
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except (ValueError, TypeError):
            pass
        return {"raw": raw}
    return {}


def _build_capability_model(capability: CapabilitySpec) -> type:
    """把 capability 的 input_schema 编译成 Pydantic 模型，作为工具参数 schema。"""
    schema = capability.input_schema
    required = set(schema.get("required", []))
    fields: dict[str, Any] = {}
    for name, prop in schema.get("properties", {}).items():
        annotation = _type_for(prop)
        desc = prop.get("description")
        if name in required:
            fields[name] = (annotation, Field(..., description=desc) if desc else ...)
        else:
            fields[name] = (annotation, Field(None, description=desc) if desc else None)
    model_name = "".join(part.title() for part in capability.name.split("_")) + "ToolArgs"
    return create_model(model_name, **fields)


class ChatService:
    """封装 Agent：配置驱动模型/instructions，流式产出事件，注册技能与能力工具。"""

    def __init__(
        self,
        config: AppConfig,
        model_override: object = None,
        ttl_seconds: float = 3600,
        skills_root: Path | str | None = None,
        store: SessionStore | None = None,
    ):
        self.config = config
        # 热加载重建 service 时复用同一 store，避免会话历史丢失。
        self.store = store if store is not None else SessionStore(ttl_seconds)

        if skills_root is not None:
            root: Path | str | None = skills_root
        elif config.chat.skills_dir:
            candidate = Path(config.chat.skills_dir).expanduser()
            root = candidate if candidate.is_absolute() else Path(__file__).resolve().parents[2] / candidate
        else:
            root = None
        self.skills = SkillRegistry(root) if config.chat.skills_enabled else SkillRegistry(Path("/nonexistent-skills"))
        self.bindings = bind_executors(config, model_override=model_override) if config.chat.capability_tools_enabled else {}

        model = resolve_model(
            model_override or config.chat.model or config.model,
            config.ollama_base_url,
        )

        skill_catalog = self.skills.instructions()
        capability_catalog = ""
        if self.bindings:
            caps = "\n".join(
                f"- **{cap.name}**: {cap.description}；参数："
                + json.dumps(cap.input_schema.get("properties", {}), ensure_ascii=False)
                for cap in config.capabilities
                if cap.name in self.bindings
            )
            capability_catalog = (
                "## 可用业务能力（工具）\n"
                "当用户请求匹配下列能力时，调用同名工具并把参数填好；"
                "工具返回结构化结果后，用自然语言把结果回答给用户。\n" + caps
            )

        project_root = Path(__file__).resolve().parents[2]
        self.context = ContextBuilder(config, project_root, skill_catalog, capability_catalog)
        built = self.context.build(config.chat.instructions)
        self.instructions = built.text  # 静态全文，供审计与测试
        self.context_sources = built.sources  # /api/config 展示

        # MCP 外部工具：配置驱动、失败降级为警告，不阻断对话服务。
        from .mcp_tools import load_mcp_toolsets

        mcp_toolsets, self.mcp_status = load_mcp_toolsets(config.chat.mcp, project_root)

        # 静态上下文 + 动态 runtime instruction（每次 run 刷新，不冻在启动时）。
        agent_instructions: list[object] = [self.instructions]
        if config.chat.context.enabled and config.chat.context.include_runtime:
            agent_instructions.append(self.context.runtime_instructions)

        self.agent = Agent(
            model,
            deps_type=ChatDeps,
            instructions=agent_instructions,
            toolsets=mcp_toolsets or None,
            defer_model_check=True,
        )
        if config.chat.skills_enabled:
            self._register_skill_tools()
        if config.chat.capability_tools_enabled:
            self._register_capability_tools()

    def _register_skill_tools(self) -> None:
        skills = self.skills

        def list_skills() -> str:
            """列出所有可用技能及其简介。选择技能后用 load_skill 读取详情。"""
            items = skills.list()
            return json.dumps(
                [{"name": s.name, "description": s.description} for s in items],
                ensure_ascii=False,
            )

        def load_skill(skill_name: str) -> str:
            """加载指定技能的完整说明（SKILL.md 正文 + 附带文件清单）。"""
            try:
                return skills.load(skill_name)
            except SkillError as exc:
                return f"错误：{exc}"

        def read_skill_file(skill_name: str, path: str) -> str:
            """读取技能附带的参考文档或脚本文件。path 是相对技能目录的路径。"""
            try:
                return skills.read_file(skill_name, path)
            except SkillError as exc:
                return f"错误：{exc}"

        for fn in (list_skills, load_skill, read_skill_file):
            self.agent.tool_plain(fn)

    def _register_capability_tools(self) -> None:
        for cap in self.config.capabilities:
            if cap.name not in self.bindings:
                continue
            args_model = _build_capability_model(cap)
            binding = self.bindings[cap.name]

            def make_tool(c: CapabilitySpec = cap, m: type = args_model, b: Any = binding) -> Any:
                async def tool_fn(ctx: RunContext[ChatDeps], args: Any) -> str:
                    """执行配置里的业务能力，返回结构化结果。"""
                    payload = args.model_dump(exclude_none=True) if hasattr(args, "model_dump") else {}
                    try:
                        validate_payload(payload, c.input_schema, f"{c.name} 工具参数")
                    except Exception as exc:
                        return json.dumps({"error": str(exc)}, ensure_ascii=False)
                    exec_ctx = ExecContext(capability=c, args=payload, inputs=payload, upstream={})
                    try:
                        output = await b.instance.run(exec_ctx)
                        validate_payload(output, c.output_schema, f"{c.name} 工具输出")
                        return json.dumps(output, ensure_ascii=False, default=str)
                    except Exception as exc:
                        return json.dumps({"error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False)

                # 显式绑定真实类型对象：模块用了 future annotations，
                # get_type_hints 无法解析闭包里的 m，只能直接注入注解。
                tool_fn.__name__ = c.name
                tool_fn.__qualname__ = c.name
                tool_fn.__doc__ = c.description
                tool_fn.__annotations__ = {"ctx": RunContext[ChatDeps], "args": m, "return": str}
                return tool_fn

            self.agent.tool(make_tool())

    async def stream(self, session_id: str | None, user_text: str) -> AsyncIterator[
        ChatDelta | ChatToolCall | ChatToolResult | ChatDone
    ]:
        session = await self.store.get_or_create(session_id)
        if session.locked:
            raise ChatBusy(f"会话 {session.session_id} 正在生成中，请稍后再试")
        session.locked = True
        try:
            history = list(session.messages)
            deps = ChatDeps(skills=self.skills, bindings=self.bindings)
            async with self.agent.run_stream_events(user_text, message_history=history, deps=deps) as events:
                async for event in events:
                    if isinstance(event, PartDeltaEvent) and isinstance(event.delta, TextPartDelta):
                        if event.delta.content_delta:
                            yield ChatDelta(text=event.delta.content_delta)
                    elif isinstance(event, FunctionToolCallEvent):
                        yield ChatToolCall(
                            name=event.part.tool_name,
                            args=_coerce_tool_args(event.part.args),
                        )
                    elif isinstance(event, FunctionToolResultEvent):
                        content = event.part.content
                        yield ChatToolResult(name=event.part.tool_name, content=str(content))
                result = events.result
                await self.store.save_messages(session, result.all_messages())
                usage = result.usage
                yield ChatDone(
                    session_id=session.session_id,
                    turns=SessionStore._turn_count(session),
                    usage={
                        "input_tokens": usage.input_tokens,
                        "output_tokens": usage.output_tokens,
                        "requests": usage.requests,
                    },
                )
        finally:
            session.locked = False
            session.touch()
