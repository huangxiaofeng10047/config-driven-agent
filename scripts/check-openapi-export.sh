#!/usr/bin/env bash
# 一键验证「YAML 能力契约 → OpenAPI」单向导出链路。
# 不依赖服务进程：本地构建 app 直接导出 OpenAPI 并断言；若 8766 在跑，顺带对比线上文档。
# 用法: bash scripts/check-openapi-export.sh
set -euo pipefail

cd "$(dirname "$0")/.."

echo "→ 1/2 跑导出相关单测（pytest -k openapi）"
uv run pytest -q tests/test_chat.py -k openapi

LIVE_URL=""
if curl -fs -m 2 http://127.0.0.1:8766/api/health >/dev/null 2>&1; then
  LIVE_URL="http://127.0.0.1:8766/openapi.json"
fi

echo "→ 2/2 本地导出 OpenAPI 并断言${LIVE_URL:+" + 对比线上文档"}"
LIVE_URL="$LIVE_URL" uv run python - <<'PY'
import json
import os
import urllib.request

from pydantic_ai.models.test import TestModel

from config_agent import ConfigManager
from config_agent.web import capability_schemas, create_app


def check(cond, msg):
    if not cond:
        raise AssertionError("FAIL: " + msg)
    print("  OK " + msg)


config = ConfigManager().load()
app = create_app(config, model_override=TestModel())
doc = app.openapi()
schemas = doc["components"]["schemas"]

check(doc.get("openapi", "").startswith("3."), "OpenAPI 版本 " + doc.get("openapi", "?"))
check("ChatRequest" in schemas, "FastAPI 自带 ChatRequest 仍在")

expected = capability_schemas(config)
check(
    len(expected) == len(config.capabilities) * 2,
    f"{len(config.capabilities)} 个能力 × 2 = {len(expected)} 个契约 schema",
)
for name in expected:
    check(name in schemas, "导出 " + name)

out = schemas["CapabilityQueryOrderOutput"]
amount_types = {v["type"] for v in out["properties"]["amount"]["anyOf"]}
check(amount_types == {"number", "string"}, "amount 的 number|string 业务例外原样导出")

check(app.openapi()["components"]["schemas"] is schemas, "重复调用返回同一份缓存（幂等）")
cap = next(c for c in config.capabilities if c.name == "query_order")
check("title" not in cap.input_schema, "注入的 title/description 未污染 config 契约")

live = os.environ.get("LIVE_URL", "")
if live:
    with urllib.request.urlopen(live, timeout=5) as r:
        live_schemas = json.load(r)["components"]["schemas"]
    check(set(expected) <= set(live_schemas), f"线上 /openapi.json 含全部 {len(expected)} 个能力 schema")
else:
    print("  SKIP 8766 未运行，跳过线上对比（本地验证已足够）")

print(f"\n本地导出 {len(schemas)} 个 schema（{len(expected)} 能力 + {len(schemas) - len(expected)} 自带）")
PY

echo "✓ 导出链路验证通过"
