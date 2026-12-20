"""内置只读工具 + Web 抓取的功能与安全边界测试。"""

from __future__ import annotations

import pytest

from config_agent.builtin_tools import glob_files, grep_files, read_file, web_fetch
from config_agent import ConfigManager
from config_agent.chat import ChatService
from pydantic_ai.models.test import TestModel


def test_read_file_ok_and_truncate(monkeypatch):
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    monkeypatch.setenv("CONFIG_AGENT_TOOLS_ROOT", str(root))
    r = read_file("pyproject.toml")
    assert r["ok"] and r["bytes"] > 0 and "config-driven-agent" in r["content"]


def test_read_file_path_traversal_rejected(monkeypatch):
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    monkeypatch.setenv("CONFIG_AGENT_TOOLS_ROOT", str(root))
    r = read_file("../../etc/passwd")
    assert not r["ok"] and "越界" in r["error"]


def test_glob_and_grep():
    r = glob_files("*.py", "src/config_agent")
    assert r["ok"] and any(m.endswith("chat.py") for m in r["matches"])
    g = grep_files("class SessionStore", "src/config_agent", glob="chat.py")
    assert g["ok"] and any(h["path"].endswith("chat.py") for h in g["hits"])
    bad = grep_files("[", "src/config_agent")  # 非法正则
    assert not bad["ok"] and "正则无效" in bad["error"]


def test_web_fetch_rejects_private_and_bad_scheme():
    assert not web_fetch("http://127.0.0.1:8766/")["ok"]
    assert not web_fetch("file:///etc/passwd")["ok"]
    assert not web_fetch("http://localhost/x")["ok"]
    blocked = web_fetch("https://example.com", allowed_domains="trusted.com")
    assert not blocked["ok"] and "白名单" in blocked["error"]


def test_builtin_tools_registered_as_capabilities():
    config = ConfigManager().load()
    names = {cap.name for cap in config.capabilities}
    assert {"read_file", "glob_files", "grep_files", "web_fetch"} <= names
    svc = ChatService(config, model_override=TestModel())
    tools = set(svc.agent._function_toolset.tools)
    assert {"read_file", "grep_files", "web_fetch"} <= tools
