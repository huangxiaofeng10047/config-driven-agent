"""技能包解析、渐进式加载与路径穿越防护。"""

from __future__ import annotations

from pathlib import Path

import pytest

from config_agent.skills import SkillError, SkillRegistry, parse_skill_md

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SKILLS_DIR = PROJECT_ROOT / "skills"


def test_discover_example_skill():
    registry = SkillRegistry(SKILLS_DIR)
    names = [s.name for s in registry.list()]
    assert "order-support" in names
    skill = registry.get("order-support")
    assert "订单" in skill.description
    assert "references/status-guide.md" in skill.files


def test_parse_skill_md_frontmatter():
    # parse_skill_md 是纯函数，path 只用于错误信息，不需要真实文件
    md = SKILLS_DIR / "order-support" / "SKILL.md"
    text = "---\nname: demo-skill\ndescription: 一个测试技能\n---\n\n# 正文\n\n做点事情。\n"
    skill = parse_skill_md(text, md)
    assert skill.name == "demo-skill"
    assert skill.description == "一个测试技能"
    assert "做点事情" in skill.body


@pytest.mark.parametrize(
    "text",
    [
        "# 没有 frontmatter",
        "---\nname: Bad_Name\ndescription: x\n---\n正文",
        "---\ndescription: 缺名字\n---\n正文",
        "---\nname: ok-name\ndescription: x\n---\n",  # 空正文
    ],
)
def test_parse_skill_rejects_invalid(text):
    md = SKILLS_DIR / "order-support" / "SKILL.md"
    with pytest.raises(SkillError):
        parse_skill_md(text, md)


def test_load_and_catalog():
    registry = SkillRegistry(SKILLS_DIR)
    catalog = registry.instructions()
    assert "order-support" in catalog and "可用技能" in catalog
    full = registry.load("order-support")
    assert "订单客服流程" in full and "references/status-guide.md" in full
    assert len(full) > len(catalog)  # 渐进式：全文比目录大


def test_read_file_and_path_traversal():
    registry = SkillRegistry(SKILLS_DIR)
    content = registry.read_file("order-support", "references/status-guide.md")
    assert "pending" in content and "待付款" in content
    # 目录穿越 / 未登记文件都要拒绝
    with pytest.raises(SkillError):
        registry.read_file("order-support", "../../../config/app.yaml")
    with pytest.raises(SkillError):
        registry.read_file("order-support", "does-not-exist.md")


def test_cross_skill_reference_within_root():
    """poteto 风格：正文用 ../<技能名>/SKILL.md 引用同根下另一技能。"""
    registry = SkillRegistry(PROJECT_ROOT / "tests" / "fixtures" / "skills")
    assert {s.name for s in registry.list()} == {"skill-a", "skill-b"}
    body = registry.read_file("skill-a", "../skill-b/SKILL.md")
    assert "被跨技能引用的正文" in body
    nested = registry.read_file("skill-a", "../skill-b/references/note.md")
    assert "参考笔记内容" in nested


def test_cross_skill_reference_cannot_escape_root():
    registry = SkillRegistry(PROJECT_ROOT / "tests" / "fixtures" / "skills")
    with pytest.raises(SkillError):
        registry.read_file("skill-a", "../../../../etc/passwd")
    with pytest.raises(SkillError):
        registry.read_file("skill-a", "../../skills/order-support/SKILL.md")


def test_missing_dir_is_empty():
    registry = SkillRegistry(Path("/nonexistent-skills-dir-xyz"))
    assert registry.list() == []
    assert registry.instructions() == ""
