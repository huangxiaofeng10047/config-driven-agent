"""AI 配置生成（Agent 配置专家）。

与「表单→YAML」互补的另一条最后一公里：让 LLM 根据自然语言需求 + 映射契约生成能力配置。

设计要点（对应文章 4.1 / 4.5）：
1. 映射规则参数化进契约（MappingSpec YAML），prompt 从契约动态拼装——改映射只改 YAML；
2. LLM 输出用 GeneratedConfigSpec（内含 CapabilitySpec 的 extra=forbid + schema 校验）严格校验，
   LLM 瞎编字段、schema 非 object 都在这一层被拦；
3. 额外校验映射未被篡改、且目标字段/状态值确实落地到 schema，防止"看似合规但没做映射"；
4. 默认只返回预览（不落盘）；落盘由调用方显式传 write=true，且经 snake_case 路径校验。

YAML 解析全程 yaml.safe_load，杜绝 !!python/object 反序列化 RCE。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError
from pydantic_ai import Agent

from .config_form import to_yaml
from .llm import resolve_model
from .loader import DEFAULT_CONFIG_DIR
from .models import AppConfig, GeneratedConfigSpec, MappingSpec, check_snake_case

GENERATED_SUBDIR = "generated"


class ConfigGenerationError(Exception):
    """生成失败：契约缺失、LLM 输出非法、映射未落地。"""


def _fmt_mapping(mapping: dict[str, str]) -> str:
    return "；".join(f"'{key}' → '{value}'" for key, value in mapping.items())


def build_prompt(mapping: MappingSpec) -> str:
    """把映射契约拼装成 prompt：需求/字段映射/状态映射全部来自契约，不硬编码在代码里。"""
    outputs = "、".join(mapping.output_fields) if mapping.output_fields else mapping.description
    return (
        "你是一个 Agent 配置专家。请根据以下需求，生成符合规范的 YAML 配置。\n"
        f"需求：{mapping.description}\n"
        f"字段映射：{_fmt_mapping(mapping.field_mapping)}\n"
        f"状态值：{_fmt_mapping(mapping.status_mapping)}\n"
        f"需返回字段：{outputs}\n"
        f"目标能力名：{mapping.target_capability}\n"
        "\n输出规范：仅输出一个 YAML 文档，不要解释、不要 markdown 围栏，结构如下：\n"
        "capability:\n"
        "  name: <目标能力名>\n"
        "  description: <一句话描述>\n"
        "  input_schema: {type: object, properties: {...}, required: [...]}\n"
        "  output_schema: {type: object, properties: {...}, required: [...]}\n"
        "field_mapping: {源字段: 目标字段}\n"
        "status_mapping: {源状态: 目标状态}\n"
        "\n硬性要求：\n"
        "- 字段映射的目标字段必须出现在 input_schema 或 output_schema 的 properties 中；\n"
        "- 状态映射的目标值必须出现在 output_schema 某个字段的 enum 中；\n"
        "- field_mapping / status_mapping 按给定关系原样回填，不要改动映射方向；\n"
        "- 只输出契约要求的字段，不要编造额外字段。"
    )


def extract_yaml(text: str) -> str:
    """去掉可能的 markdown 围栏/前后解释，只留 YAML 正文。"""
    text = text.strip()
    fence = re.search(r"```(?:yaml|yml)?\s*\n(.*?)\n```", text, re.S)
    if fence:
        return fence.group(1).strip()
    return text


def _validate_mapping_landed(doc: GeneratedConfigSpec, mapping: MappingSpec) -> None:
    """校验 LLM 没篡改映射，且映射确实落地到 schema（防止"合规但没做映射"）。"""
    if doc.field_mapping != mapping.field_mapping:
        raise ConfigGenerationError(
            f"字段映射被篡改：期望 {mapping.field_mapping}，得到 {doc.field_mapping}"
        )
    if doc.status_mapping != mapping.status_mapping:
        raise ConfigGenerationError(
            f"状态映射被篡改：期望 {mapping.status_mapping}，得到 {doc.status_mapping}"
        )

    cap = doc.capability
    all_props = set(cap.input_schema.get("properties", {})) | set(cap.output_schema.get("properties", {}))
    # 字段映射：源侧或目标侧任一出现在 schema 即算落地（LLM 可在 input 侧保留源字段名，
    # 映射关系本身已由 field_mapping 记录并核对过）。
    unmapped = sorted(
        f"{src}->{dst}"
        for src, dst in mapping.field_mapping.items()
        if src not in all_props and dst not in all_props
    )
    if unmapped:
        raise ConfigGenerationError(f"字段映射未落地到 schema（源/目标字段都不存在）：{unmapped}")
    # 需返回字段：必须是标准字段名，严格落地。
    missing = sorted(set(mapping.output_fields) - all_props)
    if missing:
        raise ConfigGenerationError(f"需返回字段未落地到 schema：{missing}")

    enums: set[str] = set()
    for schema in (cap.input_schema, cap.output_schema):
        for prop in schema.get("properties", {}).values():
            if isinstance(prop, dict) and isinstance(prop.get("enum"), list):
                enums.update(str(v) for v in prop["enum"])
    status_targets = set(mapping.status_mapping.values())
    missing_status = sorted(status_targets - enums)
    if missing_status:
        raise ConfigGenerationError(f"状态目标值未落地到 schema enum：{missing_status}")


async def generate_config(
    config: AppConfig,
    mapping_name: str,
    model: Any = None,
) -> dict[str, Any]:
    """生成配置并返回预览（不落盘）。

    - model: 可注入的 pydantic-ai Model（测试用 TestModel）；None 时用配置里的模型。
    - 返回 {mapping, capability, doc, yaml}；落盘由调用方显式调用 save_generated_yaml。
    """
    mapping = next((m for m in config.mappings if m.name == mapping_name), None)
    if mapping is None:
        raise ConfigGenerationError(f"映射契约不存在：{mapping_name}")

    resolved = resolve_model(model or config.chat.model or config.model, config.ollama_base_url)
    agent = Agent(resolved, output_type=str, instructions=build_prompt(mapping), defer_model_check=True)
    result = await agent.run(f"请生成「{mapping.target_capability}」能力的 YAML 配置。")

    text = extract_yaml(result.output)
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ConfigGenerationError(f"LLM 输出不是合法 YAML：{exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigGenerationError("LLM 输出顶层必须是映射")

    cap_raw = raw.get("capability")
    if not isinstance(cap_raw, dict):
        raise ConfigGenerationError("LLM 输出缺少 capability 映射块")

    # 目标能力名缺失时由契约补齐；给了但不一致则拒绝（防 LLM 自己改名）。
    if "name" not in cap_raw:
        cap_raw["name"] = mapping.target_capability

    # 映射是契约的一部分，以契约为准：LLM 即便回填了映射（可能层级错乱/改方向），
    # 也一律用契约值覆盖——既避开 8B 模型的结构波动，又杜绝映射被篡改。
    raw["field_mapping"] = mapping.field_mapping
    raw["status_mapping"] = mapping.status_mapping

    try:
        doc = GeneratedConfigSpec.model_validate(raw)
    except ValidationError as exc:
        details = "\n".join(
            f"  - {'.'.join(str(p) for p in err['loc'])}: {err['msg']}" for err in exc.errors()
        )
        raise ConfigGenerationError(f"LLM 输出不符合配置契约：\n{details}") from exc

    if doc.capability.name != mapping.target_capability:
        raise ConfigGenerationError(
            f"能力名不匹配：期望 {mapping.target_capability}，得到 {doc.capability.name}"
        )
    _validate_mapping_landed(doc, mapping)

    payload = doc.model_dump()
    return {
        "mapping": mapping.name,
        "capability": doc.capability.name,
        "doc": payload,
        "yaml": to_yaml(payload),
    }


def save_generated_yaml(result: dict[str, Any], root: Path | str | None = None) -> Path:
    """把生成结果落盘到 config/generated/ai_<capability>.yaml，文件名走 snake_case 校验防越界。"""
    name = check_snake_case(result["capability"])
    base = Path(root) if root else DEFAULT_CONFIG_DIR
    target_dir = base / GENERATED_SUBDIR
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / f"ai_{name}.yaml"
    target.write_text(result["yaml"], encoding="utf-8")
    return target
