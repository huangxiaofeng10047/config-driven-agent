"""5.3 运行时配置演化：指标采集 / 规则评估 / 原子落盘 / Web 端到端。"""

import shutil
import time

import pytest
import yaml
from fastapi.testclient import TestClient
from pydantic import ValidationError

from config_agent.loader import ConfigManager
from config_agent.models import AppConfig, EvolutionRuleSpec
from config_agent.runtime_evolution import (
    EvolutionEngine,
    EvolutionError,
    MetricStore,
    StepObservation,
    apply_proposal,
    find_step_yaml,
)
from config_agent.web import create_app


@pytest.fixture
def config():
    return ConfigManager().load()


@pytest.fixture
def rules(config):
    return config.evolution_rules


def obs(scenario, step, outcome, duration_ms=100.0):
    return StepObservation(scenario=scenario, step=step, outcome=outcome, duration_ms=duration_ms)


# ---------------------------------------------------------------- 指标采集

def test_metric_store_counts_and_streak():
    store = MetricStore()
    for _ in range(10):
        store.record(obs("order_support", "query_order", "timeout", 15000))
    s = store.stats("order_support", "query_order")
    assert s["total"] == 10
    assert s["timeout"] == 10
    assert s["consecutive_timeouts"] == 10
    assert s["failure_rate"] == 1.0
    assert s["p95_duration_ms"] == 15000


def test_metric_store_streak_breaks_on_ok():
    store = MetricStore()
    for _ in range(5):
        store.record(obs("s", "st", "timeout"))
    store.record(obs("s", "st", "ok"))
    for _ in range(3):
        store.record(obs("s", "st", "timeout"))
    assert store.stats("s", "st")["consecutive_timeouts"] == 3


def test_metric_store_window_and_clear():
    store = MetricStore(window=5)
    for _ in range(20):
        store.record(obs("s", "st", "ok"))
    assert store.stats("s", "st")["total"] == 5  # 滑动窗口上限
    assert store.clear(scenario="s") == 5
    assert store.stats("s", "st")["total"] == 0


def test_metric_store_empty_stats():
    s = MetricStore().stats("none", "none")
    assert s["total"] == 0 and s["failure_rate"] == 0.0 and s["consecutive_timeouts"] == 0


# ---------------------------------------------------------------- 契约校验

def test_rule_target_must_exist(config):
    with pytest.raises(ValidationError):
        AppConfig.model_validate({
            **config.model_dump(exclude={"evolution_rules"}),
            "evolution_rules": [{
                "name": "bad_rule", "target_scenario": "no_such_scenario", "target_step": "x",
                "trigger": {"consecutive_timeouts": 3}, "actions": {"timeout": 30},
            }],
        })


def test_rule_trigger_requires_one_condition():
    with pytest.raises(ValidationError):
        EvolutionRuleSpec(
            name="r", target_scenario="s", target_step="st",
            trigger={}, actions={"timeout": 30},
        )


def test_rule_actions_requires_one_action():
    with pytest.raises(ValidationError):
        EvolutionRuleSpec(
            name="r", target_scenario="s", target_step="st",
            trigger={"consecutive_timeouts": 3}, actions={},
        )


# ---------------------------------------------------------------- 规则评估

def test_evaluate_triggers_at_threshold(config, rules):
    store = MetricStore()
    for _ in range(10):
        store.record(obs("order_support", "query_order", "timeout", 15000))
    engine = EvolutionEngine(rules)
    proposals = engine.evaluate(store, config, now=1000.0)
    assert len(proposals) == 1
    p = proposals[0]
    assert p.rule == "query_order_slowdown"
    assert "连续超时 10 次" in p.reason
    assert p.changes["timeout"]["to"] == 30
    assert p.changes["retries"]["to"] == 2
    assert p.alert == "ERP API响应变慢，建议联系供应商"
    assert p.changes["timeout"]["from"] == 3  # 当前继承 local_functions 的 3s


def test_evaluate_no_trigger_below_threshold(config, rules):
    store = MetricStore()
    for _ in range(9):
        store.record(obs("order_support", "query_order", "timeout"))
    assert EvolutionEngine(rules).evaluate(store, config, now=1000.0) == []


def test_evaluate_cooldown(config, rules):
    store = MetricStore()
    for _ in range(10):
        store.record(obs("order_support", "query_order", "timeout"))
    engine = EvolutionEngine(rules)
    engine.mark_applied("query_order_slowdown", now=1000.0)
    # 冷静期内不再提案
    assert engine.evaluate(store, config, now=1000.0 + 100) == []
    # 窗口过后重新提案
    assert len(engine.evaluate(store, config, now=1000.0 + 400)) == 1


def test_evaluate_failure_rate_and_p95_triggers(config):
    rules = [
        EvolutionRuleSpec(
            name="rate_rule", target_scenario="order_support", target_step="query_order",
            trigger={"failure_rate_above": 0.5}, actions={"retries": 3},
        ),
        EvolutionRuleSpec(
            name="p95_rule", target_scenario="order_support", target_step="query_order",
            trigger={"p95_duration_above_ms": 500}, actions={"timeout": 60},
        ),
    ]
    store = MetricStore()
    for _ in range(5):
        store.record(obs("order_support", "query_order", "error", 800))
    names = {p.rule for p in EvolutionEngine(rules).evaluate(store, config, now=1000.0)}
    assert names == {"rate_rule", "p95_rule"}


def test_disabled_rule_skipped(config):
    rules = [
        EvolutionRuleSpec(
            name="off", target_scenario="order_support", target_step="query_order",
            trigger={"consecutive_timeouts": 1}, actions={"timeout": 30}, enabled=False,
        )
    ]
    store = MetricStore()
    store.record(obs("order_support", "query_order", "timeout"))
    assert EvolutionEngine(rules).evaluate(store, config, now=1000.0) == []


# ---------------------------------------------------------------- 原子落盘

def _sandbox_tmp(name):
    """规避沙箱对 /var/folders 的 broker 冲突：在项目内建隔离测试目录。"""
    from pathlib import Path

    base = Path(__file__).resolve().parents[1] / ".test-tmp" / name
    if base.exists():
        shutil.rmtree(base, ignore_errors=True)
    base.mkdir(parents=True, exist_ok=True)
    return base


def test_apply_proposal_rewrites_step_yaml(config, rules):
    # 复制真实配置树到临时目录，在副本上演化，绝不碰项目配置
    src = ConfigManager().root
    sandbox_dir = _sandbox_tmp("apply_ok")
    shutil.copytree(src, sandbox_dir / "config")
    root = sandbox_dir / "config"
    manager = ConfigManager(root=root)

    store = MetricStore()
    for _ in range(10):
        store.record(obs("order_support", "query_order", "timeout"))
    proposal = EvolutionEngine(rules).evaluate(store, config, now=1000.0)[0]
    result = apply_proposal(proposal, root, manager)
    assert result["written"] is True
    assert result["before"]["timeout"] is None  # 原 step 未显式设 timeout
    assert result["after"] == {"timeout": 30, "retries": 2}

    path, doc = find_step_yaml(root, "order_support", "query_order")
    step = next(s for s in doc["steps"] if s["name"] == "query_order")
    assert step["timeout"] == 30
    assert step["retries"] == 2
    # 改后配置必须通过全量契约校验
    assert manager.reload_if_changed()[0] is True
    assert manager.config.scenario("order_support").steps_by_name["query_order"].timeout == 30


def test_apply_proposal_rollback_on_invalid(config):
    src = ConfigManager().root
    sandbox_dir = _sandbox_tmp("apply_rollback")
    shutil.copytree(src, sandbox_dir / "config")
    root = sandbox_dir / "config"
    manager = ConfigManager(root=root)
    path, _ = find_step_yaml(root, "order_support", "query_order")
    original = path.read_text(encoding="utf-8")

    # 构造一个会破坏契约的提案：timeout 写成非法字符串（StepSpec 要 float>0）
    from config_agent.runtime_evolution import EvolutionProposal

    bad = EvolutionProposal(
        rule="bad", scenario="order_support", step="query_order",
        current={}, changes={"timeout": {"from": 3, "to": "not-a-number"}},
        alert=None, reason="test", evidence={},
    )
    with pytest.raises(EvolutionError):
        apply_proposal(bad, root, manager)
    assert path.read_text(encoding="utf-8") == original  # 字节级回滚


# ---------------------------------------------------------------- Web 端到端

@pytest.fixture
def client():
    return TestClient(create_app(config_manager=ConfigManager(), model_override=object()))


def test_api_rules_and_metrics(client):
    rules = client.get("/api/evolution/rules").json()
    assert any(r["name"] == "query_order_slowdown" for r in rules)
    m = client.get("/api/evolution/metrics").json()
    assert "window" in m and "steps" in m


def test_api_simulate_evaluate_apply(client):
    # 注入 10 次超时 → 评估出提案 → 预览不落盘
    sim = client.post("/api/evolution/simulate", json={"count": 10}).json()
    assert sim["stats"]["consecutive_timeouts"] == 10
    ev = client.post("/api/evolution/evaluate").json()
    assert ev["count"] == 1
    assert ev["proposals"][0]["changes"]["timeout"]["to"] == 30
    # 注意：这里不点 apply（会改项目真实配置文件），落盘逻辑已在上面的 tmp_path 测试覆盖。


def test_api_observe_and_reset(client):
    client.post("/api/evolution/observe", json={
        "scenario": "s", "step": "st", "outcome": "error", "duration_ms": 500,
    })
    m = client.get("/api/evolution/metrics").json()
    assert any(x["scenario"] == "s" and x["step"] == "st" and x["error"] == 1 for x in m["steps"])
    cleared = client.post("/api/evolution/reset").json()
    assert cleared["cleared"] >= 1
    assert "cooldowns_cleared" in cleared


def test_diagnose_reports_cooldown_vs_threshold(config, rules):
    """诊断要区分 cooldown（指标已达标）与 below_threshold（未达标）。"""
    engine = EvolutionEngine(rules)
    store = MetricStore()
    # 场景1：指标为 0 → no_data
    d0 = engine.diagnose(store, config, now=1000.0)
    assert d0[0]["status"] == "no_data"
    # 场景2：注入 3 次超时（阈值 10）→ below_threshold，且带 threshold
    for _ in range(3):
        store.record(obs("order_support", "query_order", "timeout", 15000))
    d1 = engine.diagnose(store, config, now=1000.0)
    assert d1[0]["status"] == "below_threshold"
    assert d1[0]["threshold"]["consecutive_timeouts"] == 10
    # 场景3：注入到 10 次 → 达标；再 mark_applied 让它进入 cooldown
    for _ in range(7):
        store.record(obs("order_support", "query_order", "timeout", 15000))
    engine.mark_applied("query_order_slowdown", now=1000.0)
    d2 = engine.diagnose(store, config, now=1010.0)
    assert d2[0]["status"] == "cooldown"
    assert d2[0]["cooldown_remaining"] == 290.0  # 300 - 10
    # 场景4：cooldown 过期后 → matched
    d3 = engine.diagnose(store, config, now=1310.0)
    assert d3[0]["status"] == "matched"
    assert d3[0]["reasons"]


def test_clear_cooldown_resets_guard(config, rules):
    """clear_cooldown 后应立即能再次提案（复位语义）。"""
    engine = EvolutionEngine(rules)
    store = MetricStore()
    for _ in range(10):
        store.record(obs("order_support", "query_order", "timeout", 15000))
    engine.mark_applied("query_order_slowdown", now=1000.0)
    assert engine.evaluate(store, config, now=1005.0) == []  # cooldown 内无提案
    assert engine.clear_cooldown() == 1
    proposals = engine.evaluate(store, config, now=1006.0)
    assert len(proposals) == 1  # 复位后立刻恢复提案
    assert engine.clear_cooldown() == 0  # 再清无记录


def test_api_evaluate_includes_diagnostics(client):
    client.post("/api/evolution/simulate", json={"count": 3})
    ev = client.post("/api/evolution/evaluate").json()
    assert "diagnostics" in ev
    diag = next(d for d in ev["diagnostics"] if d["rule"] == "query_order_slowdown")
    assert diag["status"] == "below_threshold"
    assert ev["count"] == 0
    # 复位后 cooldown 也应清零
    r = client.post("/api/evolution/reset").json()
    assert r["cooldowns_cleared"] >= 0
