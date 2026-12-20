#!/usr/bin/env bash
# 一键补齐依赖：httpx（运行时）+ pytest（dev），并刷新 uv.lock。
# uv add 是幂等的：依赖已存在时只会确认/刷新锁文件，不会重复添加。
set -euo pipefail

cd "$(dirname "$0")/.."

echo "→ uv add httpx"
uv add httpx

echo "→ uv add --group dev pytest"
uv add --group dev pytest

echo "✓ 完成：httpx（runtime）+ pytest（dev），uv.lock 已同步"
