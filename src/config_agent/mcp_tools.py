"""MCP 工具集加载：从 mcpServers JSON 动态发现外部工具并挂到 Agent。

依赖 pydantic-ai v2 的 MCPToolset（底层 fastmcp），支持 stdio 与 streamable HTTP。
本模块只做「配置路径解析 + 加载 + 白名单过滤 + 容错」，不碰模型/会话逻辑。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from .models import McpConfig


def resolve_mcp_config_path(config_file: str, project_root: Path) -> Path:
    """解析 mcp 配置文件路径：~ 展开、相对路径相对项目根、绝对路径原样。"""
    candidate = Path(config_file).expanduser()
    if not candidate.is_absolute():
        candidate = project_root / candidate
    return candidate


def load_mcp_toolsets(config: McpConfig, project_root: Path) -> tuple[list[Any], list[str]]:
    """返回 (toolsets, warnings)。任何失败都降级为空 toolsets + 警告，不抛异常阻断对话。"""
    if not config.enabled or not config.config_file:
        return [], []
    path = resolve_mcp_config_path(config.config_file, project_root)
    if not path.is_file():
        return [], [f"MCP 配置文件不存在：{path}"]
    try:
        from pydantic_ai.mcp import load_mcp_toolsets as _load
    except ImportError as exc:
        return [], [f"MCP 支持不可用：{exc}"]

    try:
        toolsets = _load(path)
    except Exception as exc:  # noqa: BLE001 - 外部 server 配置错误不应让聊天服务起不来
        return [], [f"MCP 加载失败（{type(exc).__name__}）：{exc}"]

    if config.allowed_tools:
        allow = set(config.allowed_tools)
        toolsets = [
            ts.filtered(lambda ctx, tool, _allow=allow: _match(tool.name, _allow))
            for ts in toolsets
        ]
    return toolsets, [f"已加载 {len(toolsets)} 个 MCP server（{path.name}）"]


def _match(tool_name: str, allow: set[str]) -> bool:
    """工具名可能带 server 前缀（如 server.tool）；白名单项可用裸名或全名。"""
    if tool_name in allow:
        return True
    return tool_name.split(".", 1)[-1] in allow
