"""SKILL.md 技能包：WorkBuddy / Claude Agent Skills 通用格式。

目录约定（默认项目根下的 skills/）：
    skills/
      order-lookup/
        SKILL.md          # YAML frontmatter(name/description) + Markdown 正文
        references/       # 可选：模型按需读取的参考文档
        scripts/          # 可选：配套脚本

设计遵循 Agent Skills 的渐进式披露（progressive disclosure）：
- 第一层：只把 name + description 注入 agent instructions，token 开销小
- 第二层：模型判断要用某技能时，调用 load_skill 工具拿到完整 SKILL.md 正文
- 第三层：正文里提到的 references/scripts 用 read_skill_file 按需读取

不依赖 pydantic-ai 实验性的 harness.Skills（其 deferred-capability 机制面向
Anthropic/OpenAI 原生工具更新，本地 Ollama 支持不完整），这里用稳定的
普通 function tool 实现同样的语义，任何模型都能跑。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

DEFAULT_SKILLS_DIR = Path(__file__).resolve().parents[2] / "skills"

_FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*\n?(.*)\Z", re.DOTALL)


class SkillError(Exception):
    """技能包解析/读取失败。"""


@dataclass
class SkillSpec:
    name: str
    description: str
    body: str
    path: Path
    files: dict[str, Path] = field(default_factory=dict)  # 相对路径 -> 绝对路径

    @property
    def skill_dir(self) -> Path:
        return self.path.parent

    def catalog_line(self) -> str:
        return f"- **{self.name}**: {self.description}"

    def full_text(self) -> str:
        parts = [f"# 技能：{self.name}", "", self.body.strip()]
        if self.files:
            parts += ["", "## 附带文件（可用 read_skill_file 读取）", ""]
            parts += [f"- {rel}" for rel in sorted(self.files)]
        return "\n".join(parts)


def parse_skill_md(text: str, path: Path) -> SkillSpec:
    """解析 SKILL.md：frontmatter 提供 name/description，其余为正文。"""
    match = _FRONTMATTER_RE.match(text)
    if not match:
        raise SkillError(f"SKILL.md 缺少 --- frontmatter --- 头：{path}")
    try:
        meta = yaml.safe_load(match.group(1)) or {}
    except yaml.YAMLError as exc:
        raise SkillError(f"SKILL.md frontmatter 不是合法 YAML：{path}: {exc}") from exc
    if not isinstance(meta, dict):
        raise SkillError(f"SKILL.md frontmatter 必须是映射：{path}")
    name = str(meta.get("name", "")).strip()
    description = str(meta.get("description", "")).strip()
    if not name:
        raise SkillError(f"SKILL.md 缺少 name：{path}")
    if not re.fullmatch(r"[a-z][a-z0-9-]*", name):
        raise SkillError(f"技能名必须是 kebab-case（字母数字和连字符）：{name!r} @ {path}")
    if not description:
        raise SkillError(f"SKILL.md 缺少 description：{path}")
    body = match.group(2)
    if not body.strip():
        raise SkillError(f"SKILL.md 正文为空：{path}")

    files: dict[str, Path] = {}
    for child in sorted(path.parent.rglob("*")):
        if child.is_file() and child.name != "SKILL.md":
            files[str(child.relative_to(path.parent))] = child
    return SkillSpec(name=name, description=description, body=body, path=path, files=files)


class SkillRegistry:
    """扫描技能目录并提供渐进式加载；目录不存在时返回空列表，不报错。"""

    def __init__(self, root: Path | str | None = None):
        self.root = Path(root) if root else DEFAULT_SKILLS_DIR
        self._skills: dict[str, SkillSpec] = {}
        self.scan()

    def scan(self) -> list[SkillSpec]:
        self._skills.clear()
        if not self.root.exists():
            return []
        for skill_md in sorted(self.root.glob("*/SKILL.md")):
            try:
                skill = parse_skill_md(skill_md.read_text(encoding="utf-8"), skill_md)
            except SkillError as exc:
                # 单个技能写错不拖垮整个服务：跳过并留警告，日志可追踪。
                print(f"[skills] 跳过无效技能：{exc}")
                continue
            if skill.name in self._skills:
                print(f"[skills] 跳过重名技能：{skill.name}（{skill_md}）")
                continue
            self._skills[skill.name] = skill
        return list(self._skills.values())

    def list(self) -> list[SkillSpec]:
        return list(self._skills.values())

    def get(self, name: str) -> SkillSpec:
        try:
            return self._skills[name]
        except KeyError as exc:
            raise SkillError(f"未找到技能 {name!r}，可用：{', '.join(sorted(self._skills)) or '无'}") from exc

    def load(self, name: str) -> str:
        """第二层：返回完整 SKILL.md 正文 + 附带文件清单。"""
        return self.get(name).full_text()

    def read_file(self, name: str, rel_path: str) -> str:
        """第三层：读取技能文件，支持 .. 跨技能引用，严格锁在技能根目录内。

        poteto / Claude Agent Skills 的技能正文常用 ``../other-skill/SKILL.md``
        互相引用。这里按相对技能目录解析任意相对路径，但解析后的真实路径必须
        仍在本注册表的 root 之内（符号链接也按真实路径判定），防止越界读取。
        """
        skill = self.get(name)
        normalized = rel_path.replace("\\", "/").lstrip("/")
        if not normalized:
            raise SkillError(f"技能 {name} 的文件路径为空：{rel_path!r}")
        root = self.root.resolve()

        # 先走本技能的已知文件清单（快路径，保持原有语义）。
        target = skill.files.get(normalized)
        if target is None:
            # 跨技能引用：相对当前技能目录解析，支持 ../。
            target = skill.skill_dir / normalized

        try:
            resolved = target.resolve()
            resolved.relative_to(root)  # 越界（含符号链接跳出）直接拒绝。
            if not resolved.is_file():
                raise SkillError(f"技能 {name} 没有文件 {rel_path!r}")
            return resolved.read_text(encoding="utf-8")
        except ValueError as exc:
            raise SkillError(f"拒绝越界读取 {name}/{rel_path!r}：超出技能根目录 {root}") from exc
        except OSError as exc:
            raise SkillError(f"读取技能文件失败 {name}/{rel_path}: {exc}") from exc

    def instructions(self) -> str:
        """第一层：注入系统提示的技能目录（只含 name + description）。"""
        if not self._skills:
            return ""
        lines = [
            "## 可用技能（Skills）",
            "下面是你可按需加载的技能。当用户请求匹配某项技能时，"
            "先调用 load_skill(skill_name) 读取完整说明，再严格按说明执行；"
            "说明里若提到 references/、scripts/ 等文件，用 read_skill_file(skill_name, path) 读取。"
            "技能正文若用 ../<技能名>/SKILL.md 之类的相对路径引用了别的技能，"
            "同样可以用 read_skill_file 读取该相对路径，或直接 load_skill(技能名)。",
            "",
            *[skill.catalog_line() for skill in self.list()],
        ]
        return "\n".join(lines)
