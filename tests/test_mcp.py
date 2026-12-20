"""MCP 动态工具加载测试：路径解析、容错降级、stdio 工具发现、白名单。"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from config_agent.mcp_tools import load_mcp_toolsets, resolve_mcp_config_path
from config_agent.models import McpConfig

ROOT = Path(__file__).resolve().parents[1]
_TMP = ROOT / "tests" / "_mcp_tmp"


@pytest.fixture
def tmpdir_project():
    """用项目内固定目录替代 tmp_path（规避本机沙箱的 EEXIST）。"""
    if not _TMP.exists():
        try:
            _TMP.mkdir()
        except FileExistsError:
            pass
    yield _TMP


def test_resolve_path():
    assert resolve_mcp_config_path("config/mcp.json", ROOT) == ROOT / "config" / "mcp.json"
    assert resolve_mcp_config_path(str(ROOT / "abs.json"), ROOT) == ROOT / "abs.json"


def test_disabled_and_missing_file_degrade():
    ts, status = load_mcp_toolsets(McpConfig(enabled=False), ROOT)
    assert ts == [] and status == []
    ts, status = load_mcp_toolsets(McpConfig(enabled=True, config_file="config/no-such.json"), ROOT)
    assert ts == [] and any("不存在" in s for s in status)


def test_bad_json_degrades_gracefully(tmpdir_project: Path):
    bad = tmpdir_project / "bad.json"
    bad.write_text("not json", encoding="utf-8")
    ts, status = load_mcp_toolsets(
        McpConfig(enabled=True, config_file=f"tests/_mcp_tmp/bad.json"), ROOT
    )
    assert ts == [] and any("失败" in s for s in status)


def test_stdio_server_tool_discovery(tmpdir_project: Path):
    """端到端：stdio MCP server 的工具被动态发现并挂到 toolset。"""
    server = ROOT / "tests" / "fixtures" / "mcp" / "echo_server.py"
    cfg = tmpdir_project / "mcp.json"
    cfg.write_text(
        '{"mcpServers": {"echo": {"command": "uv", "args": ["run", "python", "%s"]}}}' % server,
        encoding="utf-8",
    )
    ts, status = load_mcp_toolsets(
        McpConfig(enabled=True, config_file="tests/_mcp_tmp/mcp.json"), ROOT
    )
    assert len(ts) == 1 and any("已加载" in s for s in status)
    assert type(ts[0]).__name__ == "PrefixedToolset"


def test_allowed_tools_filter(tmpdir_project: Path):
    from config_agent.mcp_tools import _match

    assert _match("echo", {"echo"})
    assert _match("echo_server.echo", {"echo"})
    assert not _match("secret", {"echo"})
