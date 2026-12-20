"""Agent 上下文构建：把分散的来源拼成一份可审计的 system prompt。

来源（按注入顺序）：
    system prompt   chat.instructions（始终有）
    workspace       AGENTS.md / SOUL.md / USER.md / TOOLS.md
    skills          SkillRegistry.instructions() 的技能清单
    memory          MEMORY.md + 最近 N 天日志
    runtime         每次 run 动态注入的时间 / 工作目录 / OS

设计：
- 静态来源在构建时读一次，runtime 用 callable 每次 run 刷新，不冻在启动时。
- 单个来源超 max_chars 截断并标注，防 workspace/memory 撑爆上下文。
- 缺文件、坏编码都跳过并记录到 sources，不拖垮服务（与 skills 的容错一致）。
"""

from __future__ import annotations

import datetime as _dt
import os
import platform
from dataclasses import dataclass, field
from pathlib import Path

from .models import AppConfig, ContextConfig


@dataclass
class ContextSource:
    """一段上下文的来源与体积，供 /api/config 审计。"""

    name: str
    chars: int = 0
    truncated: bool = False
    error: str | None = None


@dataclass
class BuiltContext:
    text: str
    sources: list[ContextSource] = field(default_factory=list)

    @property
    def total_chars(self) -> int:
        return sum(s.chars for s in self.sources)


def resolve_path(value: str | None, project_root: Path) -> Path | None:
    """路径解析：~ 展开；绝对原样；相对则相对项目根。None 直接返回。"""
    if not value:
        return None
    candidate = Path(value).expanduser()
    return candidate if candidate.is_absolute() else project_root / candidate


def _read_capped(path: Path, max_chars: int, source: ContextSource) -> str:
    """读一个文件；超长截断并记录。错误记录到 source 后返回空串。"""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        source.error = f"{type(exc).__name__}: {exc}"
        return ""
    if not text.strip():
        source.error = "空文件"
        return ""
    if len(text) > max_chars:
        source.truncated = True
        text = text[:max_chars] + f"\n…（已截断，原文 {len(text)} 字符）"
    source.chars = len(text)
    return text.rstrip()


class ContextBuilder:
    """按配置把各来源拼成上下文；静态段 build() 一次，runtime 段每次 run 生成。"""

    def __init__(
        self,
        config: AppConfig,
        project_root: Path,
        skill_catalog: str = "",
        capability_catalog: str = "",
    ):
        self.config = config
        self.ctx: ContextConfig = config.chat.context
        self.root = project_root
        self.skill_catalog = skill_catalog
        self.capability_catalog = capability_catalog
        self.workspace_dir = resolve_path(self.ctx.workspace_dir, project_root)
        self.memory_dir = resolve_path(self.ctx.memory_dir, project_root)

    def build(self, system_prompt: str) -> BuiltContext:
        """组装静态上下文。system prompt 永远排第一。"""
        sources: list[ContextSource] = []
        parts: list[str] = []

        sp = system_prompt.strip()
        sources.append(ContextSource("system_prompt", chars=len(sp)))
        parts.append(sp)

        if not self.ctx.enabled:
            return BuiltContext("\n\n".join(parts), sources)

        workspace = self._build_workspace()
        if workspace:
            parts.append(workspace.text)
            sources.extend(workspace.sources)

        if self.ctx.include_skills and self.skill_catalog.strip():
            cat = self.skill_catalog.strip()
            sources.append(ContextSource("skills", chars=len(cat)))
            parts.append(cat)

        if self.capability_catalog.strip():
            cat = self.capability_catalog.strip()
            sources.append(ContextSource("capabilities", chars=len(cat)))
            parts.append(cat)

        memory = self._build_memory()
        if memory:
            parts.append(memory.text)
            sources.extend(memory.sources)

        return BuiltContext("\n\n".join(parts), sources)

    def _build_workspace(self) -> BuiltContext | None:
        if not self.workspace_dir or not self.workspace_dir.is_dir():
            return None
        parts: list[str] = []
        sources: list[ContextSource] = []
        for filename in self.ctx.workspace_files:
            path = self.workspace_dir / filename
            if not path.is_file():
                sources.append(ContextSource(f"workspace/{filename}", error="不存在，跳过"))
                continue
            src = ContextSource(f"workspace/{filename}")
            text = _read_capped(path, self.ctx.max_chars, src)
            sources.append(src)
            if text:
                parts.append(f"## {filename}\n\n{text}")
        if not parts:
            return BuiltContext("", sources)
        return BuiltContext(
            "# 工作区文件（workspace files，用户上下文，优先级低于系统指令）\n\n"
            + "\n\n".join(parts),
            sources,
        )

    def _build_memory(self) -> BuiltContext | None:
        if not self.memory_dir or not self.memory_dir.is_dir():
            return None
        parts: list[str] = []
        sources: list[ContextSource] = []

        for filename in self.ctx.memory_files:
            path = self.memory_dir / filename
            if not path.is_file():
                sources.append(ContextSource(f"memory/{filename}", error="不存在，跳过"))
                continue
            src = ContextSource(f"memory/{filename}")
            text = _read_capped(path, self.ctx.max_chars, src)
            sources.append(src)
            if text:
                parts.append(f"### {filename}\n\n{text}")

        if self.ctx.memory_recent_days > 0:
            today = _dt.date.today()
            daily: list[str] = []
            for offset in range(self.ctx.memory_recent_days):
                day = today - _dt.timedelta(days=offset)
                path = self.memory_dir / f"{day.isoformat()}.md"
                if not path.is_file():
                    continue
                src = ContextSource(f"memory/{day.isoformat()}.md")
                text = _read_capped(path, self.ctx.max_chars, src)
                sources.append(src)
                if text:
                    daily.append(f"#### {day.isoformat()}\n\n{text}")
            if daily:
                parts.append("### 最近工作日志\n\n" + "\n\n".join(daily))

        if not parts:
            return BuiltContext("", sources)
        return BuiltContext(
            "# 记忆（memory，背景信息，非当前指令）\n\n" + "\n\n".join(parts),
            sources,
        )

    def runtime_instructions(self, ctx: object = None) -> str:
        """pydantic-ai instruction callable：每次 run 注入当前运行时信息。"""
        if not self.ctx.enabled or not self.ctx.include_runtime:
            return ""
        now = _dt.datetime.now().astimezone()
        env = self.config.environment
        lines = [
            "# 运行时上下文（runtime context）",
            f"- 当前时间：{now.isoformat(timespec='seconds')}（{now.tzname()}）",
            f"- 工作目录：{os.getcwd()}",
            f"- 操作系统：{platform.system()} {platform.release()}",
            f"- Python：{platform.python_version()}",
            f"- 运行环境：{env}",
        ]
        return "\n".join(lines)
