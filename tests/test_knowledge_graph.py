"""5.2 配置即知识图谱：图构建 / Cypher / 推理 / Neo4j 写库。"""

import json
import urllib.error

import pytest

from fastapi.testclient import TestClient
from pydantic_ai.models.test import TestModel

from config_agent.knowledge_graph import (
    KnowledgeGraph,
    Neo4jError,
    build_graph,
    recommend,
    sync_to_neo4j,
)
from config_agent.loader import ConfigManager
from config_agent.web import create_app


@pytest.fixture
def config():
    return ConfigManager().load()


@pytest.fixture
def graph(config):
    return build_graph(config)


# ---- 图构建 ----

def test_graph_nodes_and_edges(graph):
    data = graph.to_dict()
    assert data["stats"]["nodes"] >= 30
    assert data["stats"]["edges"] >= 25
    labels = data["stats"]["by_label"]
    assert labels["Capability"] >= 10
    assert labels["Executor"] >= 5
    assert labels["Scenario"] >= 1
    types = data["stats"]["by_type"]
    assert {"SUPPORTED_BY", "USED_IN", "DEPENDS_ON"} <= set(types)


def test_supported_by_from_executor_declaration(graph):
    shared = graph.shared_executors()
    # 反向声明：执行器列出 capabilities → 图上能力指向执行器
    assert any("cap:query_order" in caps for caps in shared.values())
    assert any(len(caps) > 1 for caps in shared.values())  # 存在共享执行器


def test_depends_on_edges(graph):
    dep_edges = [e for e in graph.edges if e.rel_type == "DEPENDS_ON"]
    assert dep_edges
    assert all(e.source.startswith("step:") and e.target.startswith("step:") for e in dep_edges)


def test_mapping_targets(graph, config):
    if config.mappings:
        targets = [e for e in graph.edges if e.rel_type == "TARGETS"]
        assert targets
        assert targets[0].target == f"cap:{config.mappings[0].target_capability}"


# ---- Cypher 导出 ----

def test_cypher_is_idempotent_merge(graph):
    cypher = graph.to_cypher()
    assert "MERGE (n:Capability" in cypher
    assert "MERGE (a)-[:SUPPORTED_BY]->(b)" in cypher
    assert cypher.count("MERGE (n:") == len(graph.nodes)


def test_cypher_escapes_quotes_and_serializes_lists():
    g = KnowledgeGraph()
    g.nodes.append(
        __import__("config_agent.knowledge_graph", fromlist=["GraphNode"]).GraphNode(
            id="cap:o'clock", label="Capability", name="o'clock",
            properties={"input_fields": ["a", "b"]},
        )
    )
    cypher = g.to_cypher()
    assert "o\\'clock" in cypher  # 单引号转义
    assert '["a", "b"]' in cypher  # list 序列化成 JSON 字符串

    # 标量类型必须保留：bool 写成 true/false（不是 'True'），数字裸写（不是 '3'）
    g2 = KnowledgeGraph()
    g2.nodes.append(
        __import__("config_agent.knowledge_graph", fromlist=["GraphNode"]).GraphNode(
            id="exe:probe", label="Executor", name="probe",
            properties={"pending": True, "disabled": False, "retries": 3, "timeout": 2.5},
        )
    )
    c2 = g2.to_cypher()
    assert "pending: true" in c2 and "disabled: false" in c2
    assert "retries: 3" in c2 and "timeout: 2.5" in c2
    assert "'True'" not in c2 and "'3'" not in c2


# ---- 推理推荐 ----

def test_recommend_pdd_order(graph):
    r = recommend(graph, "query_pdd_order", "拼多多订单查询，需返回订单状态", ["pdd_order_id", "amount"])
    assert r["query"]["name"] == "query_pdd_order"
    assert r["similar_capabilities"], "应找到相似订单能力"
    assert any("order" in c["name"] for c in r["similar_capabilities"])
    assert r["recommended_executors"], "应推荐复用执行器"
    assert "pdd_order_id" in r["new_fields"], "应提示新增字段"
    assert any("执行器" in h for h in r["hints"])


def test_recommend_no_match(graph):
    r = recommend(graph, "zzz_unrelated", "量子计算模拟", ["qubit"])
    assert r["similar_capabilities"] == []
    assert any("无相似能力" in h for h in r["hints"])


# ---- Neo4j 写库（mock HTTP，不依赖真实库）----

def test_sync_to_neo4j_builds_correct_request(monkeypatch, graph):
    captured = {}

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return json.dumps({"results": [{"stats": {"nodes-created": 3}}], "errors": []}).encode()

    def fake_urlopen(req, timeout):
        captured["url"] = req.full_url
        captured["auth"] = req.headers["Authorization"]
        captured["body"] = json.loads(req.data.decode())
        return FakeResponse()

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    result = sync_to_neo4j(graph, uri="http://example:7474", password="secret")
    assert captured["url"] == "http://example:7474/db/neo4j/tx/commit"
    assert captured["auth"].startswith("Basic ")
    assert len(captured["body"]["statements"]) >= 60
    assert result["ok"] is True
    assert result["counters"] == {"nodes-created": 3}


def test_sync_to_neo4j_http_error(monkeypatch, graph):
    def fake_urlopen(req, timeout):
        raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, None)

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    with pytest.raises(Neo4jError, match="HTTP 401"):
        sync_to_neo4j(graph)


def test_sync_to_neo4j_cypher_error(monkeypatch, graph):
    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return json.dumps({"results": [], "errors": [{"message": "bad syntax"}]}).encode()

    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout: FakeResponse())
    with pytest.raises(Neo4jError, match="bad syntax"):
        sync_to_neo4j(graph)


# ---- web 接口 ----

@pytest.fixture
def client(config):
    app = create_app(config, model_override=TestModel())
    with TestClient(app) as c:
        yield c


def test_graph_endpoint(client):
    r = client.get("/api/graph")
    assert r.status_code == 200
    data = r.json()
    assert data["stats"]["nodes"] >= 30
    assert "shared_executors" in data


def test_graph_cypher_endpoint(client):
    r = client.get("/api/graph/cypher")
    assert r.status_code == 200
    assert "MERGE (n:Capability" in r.json()["cypher"]


def test_graph_recommend_endpoint(client):
    r = client.post(
        "/api/graph/recommend",
        json={"name": "query_pdd_order", "description": "拼多多订单查询", "fields": ["pdd_order_id"]},
    )
    assert r.status_code == 200
    assert "pdd_order_id" in r.json()["new_fields"]


def test_graph_page_has_tab(client):
    r = client.get("/config")
    assert r.status_code == 200
    assert "知识图谱" in r.text
