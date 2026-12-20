"""配置即知识图谱（Config-as-Knowledge-Graph）。

把树状的 YAML 配置投影成图：
  节点  Capability / Executor / Scenario / Mapping / Step
  边    (Capability)-[:SUPPORTED_BY]->(Executor)
        (Capability)-[:USED_IN]->(Scenario)
        (Step)-[:DEPENDS_ON]->(Step)
        (Mapping)-[:TARGETS]->(Capability)

有了图就能做树状 YAML 做不到的事：
  - 发现「哪些能力共享同一执行器」
  - 新增能力时推荐复用已有执行器，并提示 input_schema 需补的字段
  - 导出标准 Cypher，导入 Neo4j 后用 Cypher 查询/推理

写库走 Neo4j HTTP 事务 API（urllib + basic auth），不引入 neo4j driver 依赖。
图构建、推理、Cypher 导出全是纯函数，不依赖 Neo4j 是否在线。
"""

from __future__ import annotations

import base64
import json
import os
import re
import urllib.error
import urllib.request
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

from .models import AppConfig


@dataclass(frozen=True)
class GraphNode:
    id: str  # 全局唯一，如 "cap:query_order" / "step:order_support:query_order"
    label: str  # Capability / Executor / Scenario / Mapping / Step
    name: str
    properties: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "label": self.label, "name": self.name, "properties": self.properties}


@dataclass(frozen=True)
class GraphEdge:
    source: str
    target: str
    rel_type: str
    properties: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "target": self.target,
            "type": self.rel_type,
            "properties": self.properties,
        }


@dataclass
class KnowledgeGraph:
    nodes: list[GraphNode] = field(default_factory=list)
    edges: list[GraphEdge] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "nodes": [n.to_dict() for n in self.nodes],
            "edges": [e.to_dict() for e in self.edges],
            "stats": {
                "nodes": len(self.nodes),
                "edges": len(self.edges),
                "by_label": _count_by(n.label for n in self.nodes),
                "by_type": _count_by(e.rel_type for e in self.edges),
            },
        }

    def shared_executors(self) -> dict[str, list[str]]:
        """执行器 → 它支持的能力列表（文章里「共享同一 HTTP 执行器」的发现）。"""
        out: dict[str, list[str]] = defaultdict(list)
        for edge in self.edges:
            if edge.rel_type == "SUPPORTED_BY":
                out[edge.target].append(edge.source)
        return dict(out)

    def to_cypher(self) -> str:
        """导出标准 Cypher（MERGE 幂等），可直接粘进 Neo4j Browser 或由 sync_to_neo4j 执行。"""
        lines: list[str] = [
            "// 配置即知识图谱：由 config/*.yaml 自动投影生成（幂等 MERGE）",
            "// 节点",
        ]
        for node in self.nodes:
            props = {"name": node.name, **node.properties}
            lines.append(f"MERGE (n:{node.label} {{id: {_cypher_str(node.id)}}}) SET n += {_cypher_map(props)};")
        lines.append("// 关系")
        for edge in self.edges:
            rel_props = f" {_cypher_map(edge.properties)}" if edge.properties else ""
            lines.append(
                f"MATCH (a {{id: {_cypher_str(edge.source)}}}), (b {{id: {_cypher_str(edge.target)}}}) "
                f"MERGE (a)-[:{edge.rel_type}{rel_props}]->(b);"
            )
        return "\n".join(lines)


def _count_by(values: Any) -> dict[str, int]:
    out: dict[str, int] = defaultdict(int)
    for value in values:
        out[value] += 1
    return dict(out)


def _cypher_str(value: Any) -> str:
    """Cypher 字符串字面量：转义反斜杠与单引号。"""
    return "'" + str(value).replace("\\", "\\\\").replace("'", "\\'") + "'"


def _cypher_value(value: Any) -> str:
    """Cypher 字面量：保留 bool/int/float 原生类型，list/dict 序列化成 JSON 字符串。"""
    if isinstance(value, bool):  # 注意 bool 是 int 的子类，必须先判
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, (dict, list)):
        value = json.dumps(value, ensure_ascii=False)
    return _cypher_str(value)


def _cypher_map(mapping: dict[str, Any]) -> str:
    """Cypher map 字面量；保持标量类型，复合结构存 JSON 字符串。"""
    return "{" + ", ".join(f"{key}: {_cypher_value(value)}" for key, value in mapping.items()) + "}"


def build_graph(config: AppConfig) -> KnowledgeGraph:
    """从配置构建图。纯函数，不碰 Neo4j。"""
    graph = KnowledgeGraph()
    caps = {cap.name: cap for cap in config.capabilities}

    for cap in config.capabilities:
        graph.nodes.append(
            GraphNode(
                id=f"cap:{cap.name}",
                label="Capability",
                name=cap.name,
                properties={
                    "description": cap.description,
                    "input_fields": list(cap.input_schema.get("properties", {})),
                    "output_fields": list(cap.output_schema.get("properties", {})),
                },
            )
        )
    for exe in config.executors:
        graph.nodes.append(
            GraphNode(
                id=f"exe:{exe.name}",
                label="Executor",
                name=exe.name,
                properties={"kind": exe.kind, "retries": exe.retries, "timeout": exe.timeout},
            )
        )
        # 反向声明：执行器列出 capabilities → (Capability)-[:SUPPORTED_BY]->(Executor)
        for cap_name in exe.capabilities:
            if cap_name in caps:
                graph.edges.append(
                    GraphEdge(f"cap:{cap_name}", f"exe:{exe.name}", "SUPPORTED_BY")
                )
    for scenario in config.scenarios:
        graph.nodes.append(
            GraphNode(
                id=f"scn:{scenario.name}",
                label="Scenario",
                name=scenario.name,
                properties={"start_step": scenario.start_step},
            )
        )
        for step in scenario.steps:
            step_id = f"step:{scenario.name}:{step.name}"
            graph.nodes.append(
                GraphNode(
                    id=step_id,
                    label="Step",
                    name=step.name,
                    properties={
                        "scenario": scenario.name,
                        "capability": step.capability,
                        "depends_on": list(step.depends_on),
                    },
                )
            )
            if step.capability in caps:
                graph.edges.append(
                    GraphEdge(f"cap:{step.capability}", f"scn:{scenario.name}", "USED_IN")
                )
            for dep in step.depends_on:
                graph.edges.append(
                    GraphEdge(f"step:{scenario.name}:{dep}", step_id, "DEPENDS_ON")
                )
    for mapping in config.mappings:
        graph.nodes.append(
            GraphNode(
                id=f"map:{mapping.name}",
                label="Mapping",
                name=mapping.name,
                properties={
                    "description": mapping.description,
                    "target_capability": mapping.target_capability,
                    "field_mapping": mapping.field_mapping,
                    "status_mapping": mapping.status_mapping,
                },
            )
        )
        # 目标能力可能还没落盘（AI 生成契约指向未来能力）：也建节点并标 pending，
        # 否则图谱会丢掉「这个映射打算生成哪个能力」这条关系。
        target = mapping.target_capability
        if target not in caps:
            graph.nodes.append(
                GraphNode(
                    id=f"cap:{target}",
                    label="Capability",
                    name=target,
                    properties={"description": mapping.description, "pending": True, "input_fields": [], "output_fields": []},
                )
            )
        graph.edges.append(
            GraphEdge(f"map:{mapping.name}", f"cap:{target}", "TARGETS")
        )
    return graph


# ---- 推理：新增能力时推荐复用执行器 ----

_TOKEN_RE = re.compile(r"[a-z0-9]+|[\u4e00-\u9fff]")


def _tokens(text: str) -> set[str]:
    """中英文混排切词：英文/数字整词，中文按单字（对订单/查询这类短词够用）。"""
    return {t for t in _TOKEN_RE.findall(text.lower()) if t}


def _similarity(name: str, description: str, fields: list[str], cap: GraphNode) -> float:
    """新能力需求 vs 现有能力的相似度：名字 > 描述 > 字段，加权求和。"""
    cap_name = cap.name
    cap_desc = str(cap.properties.get("description", ""))
    cap_fields = set(cap.properties.get("input_fields", [])) | set(cap.properties.get("output_fields", []))

    name_tokens = _tokens(name)
    cap_name_tokens = _tokens(cap_name)
    desc_tokens = _tokens(description)
    cap_desc_tokens = _tokens(cap_desc)

    def jaccard(a: set[str], b: set[str]) -> float:
        return len(a & b) / len(a | b) if a | b else 0.0

    score = 0.0
    score += 2.0 * jaccard(name_tokens, cap_name_tokens)  # 名字权重最高
    score += 1.0 * jaccard(desc_tokens, cap_desc_tokens)
    score += 1.0 * (len(set(fields) & cap_fields) / len(set(fields)) if fields else 0.0)
    return score


def recommend(
    graph: KnowledgeGraph,
    name: str,
    description: str = "",
    fields: list[str] | None = None,
    top_k: int = 3,
) -> dict[str, Any]:
    """给定新能力需求，返回：相似能力 → 推荐复用执行器 → 需新增字段提示。

    这是树状 YAML 做不到的「推理/发现」：基于图里的共享关系给出可解释建议。
    """
    fields = fields or []
    cap_nodes = [n for n in graph.nodes if n.label == "Capability"]

    ranked = sorted(
        ((_similarity(name, description, fields, cap), cap) for cap in cap_nodes),
        key=lambda pair: pair[0],
        reverse=True,
    )
    # 阈值：中文按单字切词会有偶发单字重合（如「子」「单」），低于 0.3 不算相似。
    min_score = 0.3
    similar = [
        {"name": cap.name, "score": round(score, 3), "description": cap.properties.get("description", "")}
        for score, cap in ranked
        if score >= min_score and not cap.properties.get("pending")
    ][:top_k]

    # 从相似能力出发，沿 SUPPORTED_BY 找共享执行器，按命中数+相似度打分
    cap_scores = {
        cap.name: score
        for score, cap in ranked
        if score >= min_score and not cap.properties.get("pending")
    }
    exe_hits: dict[str, dict[str, Any]] = defaultdict(lambda: {"caps": [], "score": 0.0})
    node_by_id = {n.id: n for n in graph.nodes}
    for edge in graph.edges:
        if edge.rel_type != "SUPPORTED_BY":
            continue
        cap_name = node_by_id[edge.source].name
        if cap_name in cap_scores and cap_scores[cap_name] >= min_score:
            exe = node_by_id[edge.target]
            exe_hits[exe.name]["caps"].append(cap_name)
            exe_hits[exe.name]["score"] += cap_scores[cap_name]
    recommended = sorted(
        (
            {
                "name": exe_name,
                "kind": node_by_id[f"exe:{exe_name}"].properties.get("kind"),
                "shared_with": data["caps"],
                "score": round(data["score"], 3),
            }
            for exe_name, data in exe_hits.items()
        ),
        key=lambda item: item["score"],
        reverse=True,
    )[:top_k]

    # 需新增字段：新能力要求的字段 vs 相似能力已有的字段，差集即需补的 input_schema 字段
    existing_fields: set[str] = set()
    for _, cap in ranked[:top_k]:
        existing_fields |= set(cap.properties.get("input_fields", []))
    required = set(fields)
    missing = sorted(required - existing_fields)
    hints: list[str] = []
    if recommended:
        hints.append(f"建议复用执行器 {recommended[0]['name']}（{recommended[0]['kind']}），无需新建执行器")
    if missing:
        hints.append(f"input_schema 需新增字段：{missing}")
    if not similar:
        hints.append("图中无相似能力，建议人工确认是否需要新执行器")

    return {
        "query": {"name": name, "description": description, "fields": fields},
        "similar_capabilities": similar,
        "recommended_executors": recommended,
        "new_fields": missing,
        "hints": hints,
    }


# ---- 写库：Neo4j HTTP 事务 API（零依赖） ----

class Neo4jError(Exception):
    """Neo4j 写库失败。"""


def sync_to_neo4j(
    graph: KnowledgeGraph,
    uri: str = "http://127.0.0.1:7474",
    user: str = "neo4j",
    password: str | None = None,
    database: str = "neo4j",
) -> dict[str, Any]:
    """用 Cypher 把图写入 Neo4j（MERGE 幂等，重复导入不产生重复节点）。

    走 HTTP 事务端点而非 bolt driver：零依赖、易测试、和 Cypher 导出共用同一份语句。
    password 未显式传入时读环境变量 NEO4J_PASSWORD（本地 demo 兜底 "change-me-locally"）。
    """
    if password is None:
        password = os.getenv("NEO4J_PASSWORD", "change-me-locally")
    url = uri.rstrip("/") + f"/db/{database}/tx/commit"
    statements = [
        {"statement": line}
        for line in graph.to_cypher().splitlines()
        if line.strip() and not line.strip().startswith("//")
    ]
    payload = json.dumps({"statements": statements}).encode("utf-8")
    token = base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={
            "Authorization": f"Basic {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as response:
            result = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")[:400]
        raise Neo4jError(f"Neo4j HTTP {exc.code}: {body}") from exc
    except urllib.error.URLError as exc:
        raise Neo4jError(f"Neo4j 不可达：{exc.reason}") from exc

    errors = result.get("errors") or []
    if errors:
        raise Neo4jError(f"Cypher 执行失败：{errors[0].get('message', errors[0])}")
    counters: dict[str, int] = {}
    for item in result.get("results", []):
        for stat in item.get("stats", {}).items():
            counters[stat[0]] = counters.get(stat[0], 0) + int(stat[1])
    return {"ok": True, "statements": len(statements), "counters": counters}
