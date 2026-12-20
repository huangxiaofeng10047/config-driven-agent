"""SqliteExecutor：只读查询、参数绑定与路径/SQL 安全边界。"""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path

import pytest

from config_agent.executors import (
    ExecContext,
    ExecutorError,
    RetryableExecutorError,
    SqliteExecutor,
    bind_executors,
)
from config_agent.loader import ConfigManager
from config_agent.models import ExecutorSpec

_ROOT = Path(__file__).resolve().parents[1]
_FIXTURE_DB = "tests/fixtures/sqlite/rules.db"


def make_spec(**overrides) -> ExecutorSpec:
    data = {
        "name": "rules_db",
        "kind": "sqlite",
        "capabilities": ["fetch_policy"],
        "config": {
            "db_path": _FIXTURE_DB,
            "queries": {"fetch_policy": "SELECT policy_key, content, owner FROM policies WHERE policy_key = :policy_key"},
        },
    }
    data.update(overrides)
    return ExecutorSpec.model_validate(data)


def ctx(capability, **args) -> ExecContext:
    return ExecContext(capability=capability, args=args, inputs={}, upstream={})


@pytest.fixture
def config():
    return ConfigManager().load()


def test_registered_and_bound(config):
    from config_agent.executors import _KINDS

    assert _KINDS["sqlite"] is SqliteExecutor
    bindings = bind_executors(config)
    for name in ("check_compliance", "fetch_policy"):
        assert isinstance(bindings[name].instance, SqliteExecutor)


@pytest.mark.asyncio
async def test_query_and_injection(config):
    bindings = bind_executors(config)
    cap = config.capability("fetch_policy")

    result = await bindings["fetch_policy"].instance.run(ctx(cap, policy_key="refund"))
    assert result == {"rows": [{"policy_key": "refund", "content": "7天无理由退款", "owner": "ops"}]}

    # 值走参数绑定：注入串被当作普通字符串，查不到任何行，SQL 语义未改变
    injected = await bindings["fetch_policy"].instance.run(ctx(cap, policy_key="refund' OR '1'='1"))
    assert injected == {"rows": []}

    # 空结果
    assert await bindings["fetch_policy"].instance.run(ctx(cap, policy_key="nope")) == {"rows": []}


@pytest.mark.asyncio
async def test_missing_param(config):
    bindings = bind_executors(config)
    with pytest.raises(ExecutorError, match="缺少 SQL 参数"):
        await bindings["fetch_policy"].instance.run(ctx(config.capability("fetch_policy")))


@pytest.mark.asyncio
async def test_extra_param_ignored(config):
    bindings = bind_executors(config)
    result = await bindings["fetch_policy"].instance.run(
        ctx(config.capability("fetch_policy"), policy_key="refund", unused="x")
    )
    assert len(result["rows"]) == 1


def test_path_absolute_rejected_by_default():
    spec = make_spec(config={"db_path": str(_ROOT / _FIXTURE_DB), "queries": {"fetch_policy": "SELECT 1 AS x"}})
    with pytest.raises(ExecutorError, match="不允许绝对路径"):
        SqliteExecutor(spec, ConfigManager().load())


def test_path_absolute_allowed_explicitly():
    spec = make_spec(config={
        "db_path": str(_ROOT / _FIXTURE_DB),
        "allow_absolute": True,
        "queries": {"fetch_policy": "SELECT 1 AS x"},
    })
    ex = SqliteExecutor(spec, ConfigManager().load())
    assert ex.db_path == (_ROOT / _FIXTURE_DB).resolve()


def test_path_traversal_rejected():
    spec = make_spec(config={"db_path": "../secret.db", "queries": {"fetch_policy": "SELECT 1 AS x"}})
    with pytest.raises(ExecutorError, match="越出项目根"):
        SqliteExecutor(spec, ConfigManager().load())


def test_path_missing_file_rejected():
    spec = make_spec(config={"db_path": "config/data/nope.db", "queries": {"fetch_policy": "SELECT 1 AS x"}})
    with pytest.raises(ExecutorError, match="不存在或不是文件"):
        SqliteExecutor(spec, ConfigManager().load())


def test_missing_db_path_rejected():
    spec = make_spec(config={"queries": {"fetch_policy": "SELECT 1 AS x"}})
    with pytest.raises(ExecutorError, match="缺少 db_path"):
        SqliteExecutor(spec, ConfigManager().load())


def test_missing_sql_mapping_rejected():
    spec = make_spec(capabilities=["fetch_policy", "check_compliance"])
    with pytest.raises(ExecutorError, match="缺少 SQL 映射"):
        SqliteExecutor(spec, ConfigManager().load())


@pytest.mark.parametrize("sql", [
    "DELETE FROM policies",
    "UPDATE policies SET content='x'",
    "SELECT 1; DROP TABLE policies",
    "PRAGMA table_info(policies)",
    "ATTACH DATABASE 'x.db' AS x",
])
def test_write_or_multi_sql_rejected(sql):
    spec = make_spec(config={"db_path": _FIXTURE_DB, "queries": {"fetch_policy": sql}})
    with pytest.raises(ExecutorError, match="只读的 SELECT/WITH|不允许多条语句"):
        SqliteExecutor(spec, ConfigManager().load())


def test_with_cte_allowed():
    sql = "WITH p AS (SELECT policy_key FROM policies) SELECT policy_key FROM p WHERE policy_key = :policy_key"
    spec = make_spec(config={"db_path": _FIXTURE_DB, "queries": {"fetch_policy": sql}})
    SqliteExecutor(spec, ConfigManager().load())  # 不抛异常即通过


def test_connection_is_read_only():
    """即使绕过 SQL 校验直接执行写操作，DB 层也拒绝。"""
    uri = f"file:{(_ROOT / _FIXTURE_DB).resolve()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    try:
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            conn.execute("UPDATE policies SET content='hacked'")
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_timeout_becomes_retryable(config, monkeypatch):
    import asyncio

    import config_agent.executors as exec_mod

    bindings = bind_executors(config)
    ex = bindings["fetch_policy"].instance

    async def slow_to_thread(func):
        await asyncio.sleep(0.2)
        return []

    monkeypatch.setattr(ex.spec, "timeout", 0.01)
    monkeypatch.setattr(exec_mod.asyncio, "to_thread", slow_to_thread)
    with pytest.raises(RetryableExecutorError, match="查询超时"):
        await ex.run(ctx(config.capability("fetch_policy"), policy_key="refund"))
