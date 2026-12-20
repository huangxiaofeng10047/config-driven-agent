"""命令行入口：validate / run / watch。"""

from __future__ import annotations

import argparse
import asyncio
import json
import time
from pathlib import Path
from typing import Any

from .engine import DagEngine, StepError
from .executors import bind_executors
from .loader import ConfigError, ConfigManager
from .models import AppConfig


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="config-agent", description="配置驱动的 Pydantic AI Agent")
    parser.add_argument("--config", type=Path, default=None, help="配置目录，默认项目 config/")
    parser.add_argument("--env", default="dev", help="环境名，对应 config/environments/<env>.yaml")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("validate", help="只加载并校验配置")

    run = sub.add_parser("run", help="运行一个场景")
    run.add_argument("scenario", help="场景名")
    run.add_argument("--input", default="{}", help="输入 JSON 字符串")
    run.add_argument("--model", default=None, help="临时覆盖 LLM 模型（测试可用 test）")
    run.add_argument("--reload", action="store_true", help="监听配置变化并自动重跑")

    sub.add_parser("watch", help="监听配置变化，打印校验结果")

    chat = sub.add_parser("chat", help="启动 SSE 网页聊天服务")
    chat.add_argument("--host", default="127.0.0.1", help="监听地址，默认 127.0.0.1")
    chat.add_argument("--port", type=int, default=8000, help="端口，默认 8000")
    chat.add_argument("--model", default=None, help="覆盖对话模型（如 test / ollama:qwen3:8b）")
    return parser


def _load(manager: ConfigManager) -> AppConfig:
    try:
        return manager.load()
    except ConfigError as exc:
        raise SystemExit(str(exc)) from exc


def _parse_input(raw: str) -> dict[str, Any]:
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise SystemExit(f"--input 不是合法 JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise SystemExit("--input 必须是 JSON 对象")
    return data


def _run_once(manager: ConfigManager, scenario: str, inputs: dict[str, Any], model: str | None) -> dict[str, Any]:
    config = manager.load()
    engine = DagEngine(config, bind_executors(config, model_override=model))
    try:
        summary = asyncio.run(engine.run(scenario, inputs))
    except StepError as exc:
        raise SystemExit(f"场景 {scenario} 失败: {exc}") from exc
    except KeyError as exc:
        raise SystemExit(f"场景 {scenario} 不存在: {exc}") from exc
    return {
        "scenario": summary.scenario,
        "environment": summary.environment,
        "levels": summary.levels,
        "results": {
            name: {
                "capability": result.capability,
                "output": result.output,
                "attempts": result.attempts,
                "duration_ms": result.duration_ms,
            }
            for name, result in summary.results.items()
        },
    }


def main(argv: list[str] | None = None) -> None:
    args = _build_parser().parse_args(argv)
    manager = ConfigManager(args.config, args.env)

    if args.command == "validate":
        config = _load(manager)
        print(
            json.dumps(
                {
                    "status": "ok",
                    "environment": config.environment,
                    "capabilities": [cap.name for cap in config.capabilities],
                    "executors": [exe.name for exe in config.executors],
                    "scenarios": [sc.name for sc in config.scenarios],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return

    if args.command == "run":
        inputs = _parse_input(args.input)
        print(json.dumps(_run_once(manager, args.scenario, inputs, args.model), ensure_ascii=False, indent=2))
        if not args.reload:
            return
        print("[watch] 配置变更会自动重跑，Ctrl-C 退出")
        try:
            while True:
                time.sleep(1)
                changed, _ = manager.reload_if_changed()
                if not changed:
                    continue
                print(f"\n[watch] 检测到配置变化（{time.strftime('%H:%M:%S')}），重新加载并运行")
                print(json.dumps(_run_once(manager, args.scenario, inputs, args.model), ensure_ascii=False, indent=2))
        except KeyboardInterrupt:
            print("\n[watch] 已停止")
        return

    if args.command == "chat":
        import uvicorn

        from .web import create_app

        config = _load(manager)
        app = create_app(config, model_override=args.model, config_manager=manager)
        print(f"[chat] 打开 http://{args.host}:{args.port}/  模型={config.chat.model or config.model}")
        uvicorn.run(app, host=args.host, port=args.port, log_level="info")
        return

    if args.command == "watch":
        _load(manager)
        fingerprint = manager.fingerprint()
        print(f"[watch] 监听 {manager.root} (env={args.env})，Ctrl-C 退出")
        try:
            while True:
                time.sleep(1)
                try:
                    changed, config = manager.reload_if_changed()
                except ConfigError as exc:
                    print(f"[watch] 新配置非法，保留旧配置：{exc}")
                    continue
                if changed:
                    fingerprint = manager.fingerprint()
                    print(f"[watch] {time.strftime('%H:%M:%S')} 已热加载：{config.name}/{config.environment}")
        except KeyboardInterrupt:
            print("\n[watch] 已停止")
