"""上下文构建：来源装配、容错、截断与 runtime 注入。"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from unittest.mock import patch

from config_agent import ConfigManager
from config_agent.context import ContextBuilder, resolve_path
from config_agent.models import AppConfig

PROJECT_ROOT = Path(__file__).resolve().parents[1]
FIXTURES = PROJECT_ROOT / "tests" / "fixtures" / "context"


def make_config(**overrides) -> AppConfig:
    config = ConfigManager().load()
    ctx = config.chat.context
    ctx.workspace_dir = str(FIXTURES / "workspace")
    ctx.memory_dir = str(FIXTURES / "memory")
    for key, value in overrides.items():
        setattr(ctx, key, value)
    return config


def test_path_resolution():
    assert resolve_path(None, PROJECT_ROOT) is None
    assert resolve_path(str(FIXTURES / "workspace"), PROJECT_ROOT) == FIXTURES / "workspace"
    assert resolve_path("tests/fixtures/context", PROJECT_ROOT) == PROJECT_ROOT / "tests" / "fixtures" / "context"
    assert resolve_path("~/.workbuddy", PROJECT_ROOT).is_absolute()


def test_builds_workspace_and_memory():
    config = make_config(memory_recent_days=1)
    builder = ContextBuilder(config, PROJECT_ROOT, skill_catalog="- **demo**: 测试技能")
    with patch("config_agent.context._dt.date") as mock_date:
        mock_date.today.return_value = date(2026, 1, 1)
        built = builder.build("你是中文助手")

    text = built.text
    assert "你是中文助手" in text
    assert "## AGENTS.md" in text and "用中文回答" in text
    assert "## USER.md" in text and "主人" in text
    assert "### MEMORY.md" in text and "简洁直接" in text
    assert "修复了一个上下文构建的 bug" in text
    names = {s.name for s in built.sources}
    assert "workspace/AGENTS.md" in names and "memory/MEMORY.md" in names
    assert "skills" in names


def test_missing_files_are_recorded_not_fatal():
    config = make_config(workspace_files=["AGENTS.md", "NOT_EXIST.md"], memory_files=["NOPE.md"], memory_recent_days=0)
    builder = ContextBuilder(config, PROJECT_ROOT)
    built = builder.build("system")
    errors = {s.name: s.error for s in built.sources if s.error}
    assert "workspace/AGENTS.md" not in errors  # 存在的文件没有 error
    assert "不存在" in errors["workspace/NOT_EXIST.md"]
    assert "不存在" in errors["memory/NOPE.md"]
    assert "用中文回答" in built.text  # 正常文件仍然加载


def test_truncation():
    config = make_config(max_chars=10, memory_recent_days=0, memory_files=["MEMORY.md"])
    builder = ContextBuilder(config, PROJECT_ROOT)
    built = builder.build("sys")
    mem = next(s for s in built.sources if s.name == "memory/MEMORY.md")
    assert mem.truncated is True
    assert "已截断" in built.text


def test_disabled_context_only_keeps_system_prompt():
    config = make_config(enabled=False)
    builder = ContextBuilder(config, PROJECT_ROOT, skill_catalog="- **demo**: x")
    built = builder.build("only system")
    assert built.text.strip() == "only system"
    assert [s.name for s in built.sources] == ["system_prompt"]
    assert builder.runtime_instructions() == ""


def test_runtime_instructions_dynamic():
    config = make_config(include_runtime=True)
    builder = ContextBuilder(config, PROJECT_ROOT)
    text = builder.runtime_instructions()
    assert "运行时上下文" in text and "Python" in text and config.environment in text

    config2 = make_config(include_runtime=False)
    assert ContextBuilder(config2, PROJECT_ROOT).runtime_instructions() == ""
