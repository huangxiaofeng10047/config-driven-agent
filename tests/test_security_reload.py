"""4.4 热加载原子性 + 4.5 安全红线（YAML 注入 / 模板执行）的负面测试。"""

from __future__ import annotations

import asyncio
import copy
from pathlib import Path

import pytest
from pydantic_ai.models.test import TestModel
from fastapi.testclient import TestClient

from config_agent.loader import ConfigError, ConfigManager, _read_yaml
from config_agent.render import PUBLIC_ENV_PREFIX, RenderError, TemplateRenderer
from config_agent.web import _config_watch_loop, create_app


# ---------- 4.5 安全红线 ----------

def test_yaml_safe_load_blocks_python_object():
    """恶意 YAML 标签（!!python/object/apply）必须在解析期被拒，不能反序列化成对象。"""
    class FakePath:
        def read_text(self, encoding="utf-8"):
            return "!!python/object/apply:os.system ['echo pwned']"

        def __str__(self):
            return "evil.yaml"

    with pytest.raises(ConfigError, match="YAML 解析失败"):
        _read_yaml(FakePath())


def test_template_sandbox_blocks_ssti():
    """普通 Environment 下这段能列子类逃逸到任意代码；沙箱必须拦下。"""
    r = TemplateRenderer()
    payload = "{{ ''.__class__.__mro__[1].__subclasses__() }}"
    with pytest.raises(RenderError):
        r.render_value(payload, {})


def test_template_env_whitelist_blocks_secret(monkeypatch):
    """env 全量注入曾让模板读到任意环境变量；现在只放行 APP_PUBLIC_ 前缀。"""
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "should-not-leak")
    monkeypatch.setenv(f"{PUBLIC_ENV_PREFIX}REGION", "cn-public")
    r = TemplateRenderer()
    # 白名单内的能读到
    assert r.render_value("{{ env.region }}", {}) == "cn-public"
    # 白名单外的读不到（StrictUndefined → RenderError）
    with pytest.raises(RenderError):
        r.render_value("{{ env.AWS_SECRET_ACCESS_KEY }}", {})
    with pytest.raises(RenderError):
        r.render_value("{{ env.aws_secret_access_key }}", {})


def test_template_secrets_still_whitelisted(monkeypatch):
    monkeypatch.setenv("APP_SECRET_ERP_TOKEN", "s3cr3t")
    monkeypatch.setenv("UNRELATED_SECRET", "nope")
    r = TemplateRenderer()
    assert r.render_value("{{ secrets.erp_token }}", {}) == "s3cr3t"
    with pytest.raises(RenderError):
        r.render_value("{{ secrets.unrelated_secret }}", {})


# ---------- 4.4 热加载原子性 ----------

def test_reload_invalid_config_keeps_old(monkeypatch):
    """新配置非法时保留旧配置，绝不出现半新半旧。"""
    base_raw = ConfigManager().load().model_dump()
    manager = ConfigManager(Path("/virtual"), "dev")
    state = {"fp": "v1"}

    def raw():
        if state["fp"] == "v1":
            return base_raw
        bad = copy.deepcopy(base_raw)
        bad["capabilities"][0]["name"] = "Bad-Name"  # 破坏契约
        return bad

    monkeypatch.setattr(manager, "fingerprint", lambda: state["fp"])
    monkeypatch.setattr(manager, "_raw", raw)
    old_config = manager.load()

    state["fp"] = "v2"
    with pytest.raises(ConfigError):
        manager.reload_if_changed()
    assert manager.config is old_config  # 旧配置原样保留


def test_watch_loop_calls_rebuild_on_change(monkeypatch):
    """配置指纹变化时 watch 循环调用 rebuild；非法配置被吞掉、不触发 rebuild。"""
    manager = ConfigManager(Path("/virtual"), "dev")
    calls: list[str] = []

    def make_reload(changed, valid=True):
        def _reload():
            if not changed:
                return False, None
            if not valid:
                raise ConfigError("非法配置")
            return True, object()
        return _reload

    async def scenario():
        # 1) 无变化：不 rebuild
        monkeypatch.setattr(manager, "reload_if_changed", make_reload(False))
        task = asyncio.create_task(_config_watch_loop({}, manager, lambda cfg: calls.append("rebuild"), interval=0.01))
        await asyncio.sleep(0.03)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        assert calls == []

        # 2) 有变化：rebuild 一次
        monkeypatch.setattr(manager, "reload_if_changed", make_reload(True))
        task = asyncio.create_task(_config_watch_loop({}, manager, lambda cfg: calls.append("rebuild"), interval=0.01))
        await asyncio.sleep(0.03)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        assert calls.count("rebuild") >= 1

        # 3) 非法配置：不 rebuild（保留旧配置）
        before = len(calls)
        monkeypatch.setattr(manager, "reload_if_changed", make_reload(True, valid=False))
        task = asyncio.create_task(_config_watch_loop({}, manager, lambda cfg: calls.append("rebuild"), interval=0.01))
        await asyncio.sleep(0.03)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        assert len(calls) == before

    asyncio.run(scenario())


def test_web_holder_replaces_service_and_keeps_session(monkeypatch):
    """create_app 的 holder 整体替换后，接口读到新配置且会话表复用。"""
    base = ConfigManager().load()
    app = create_app(base, model_override=TestModel())
    holder = app.state.holder
    old_store = holder["service"].store

    new_raw = base.model_dump()
    new_raw["chat"]["welcome"] = "热加载后的新欢迎语"
    new_config = type(base).model_validate(new_raw)

    # 模拟 rebuild 的原子替换
    new_service = type(holder["service"])(
        new_config,
        model_override=TestModel(),
        ttl_seconds=new_config.chat.ttl_seconds,
        store=old_store,
    )
    holder["config"] = new_config
    holder["service"] = new_service

    assert holder["service"].store is old_store  # 会话表复用，历史不丢
    with TestClient(app) as client:
        assert client.get("/api/config").json()["welcome"] == "热加载后的新欢迎语"
