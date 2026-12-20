"""FastAPI + SSE 聊天端点。

- POST /api/chat          流式对话（SSE），body: {message, session_id?}
- GET  /api/sessions      列出会话
- DELETE /api/sessions/{id} 删除会话
- GET  /                  自带极简 chat 页面
"""

from __future__ import annotations

import asyncio
import copy
import json
import os
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field

from .chat import ChatBusy, ChatDelta, ChatDone, ChatService, ChatToolCall, ChatToolResult
from .config_form import FormError, capability_forms, render_yaml, save_yaml, to_yaml
from .config_generation import ConfigGenerationError, generate_config, save_generated_yaml
from .knowledge_graph import (
    Neo4jError,
    build_graph,
    recommend,
    sync_to_neo4j,
)
from .loader import ConfigError, ConfigManager, DEFAULT_CONFIG_DIR
from .models import AppConfig, EvolutionRuleSpec
from .runtime_evolution import (
    EvolutionEngine,
    EvolutionError,
    MetricStore,
    Outcome,
    StepObservation,
    apply_proposal,
)

WEB_DIR = Path(__file__).resolve().parent / "web"


class ChatRequest(BaseModel):
    message: str
    session_id: str | None = None


class ConfigFormRequest(BaseModel):
    capability: str
    values: dict
    write: bool = False


class ConfigGenerateRequest(BaseModel):
    mapping: str  # 映射契约名
    write: bool = False  # 默认只预览，不落盘


class GraphRecommendRequest(BaseModel):
    name: str  # 新能力名（snake_case）
    description: str = ""
    fields: list[str] = Field(default_factory=list)


class GraphSyncRequest(BaseModel):
    uri: str = Field(default_factory=lambda: os.getenv("NEO4J_URI", "http://127.0.0.1:7474"))
    user: str = Field(default_factory=lambda: os.getenv("NEO4J_USER", "neo4j"))
    # 密码不写死在源码里：优先读环境变量，仅本地 demo 用兜底默认值。
    password: str = Field(default_factory=lambda: os.getenv("NEO4J_PASSWORD", "change-me-locally"))
    database: str = "neo4j"


class EvolutionObserveRequest(BaseModel):
    scenario: str
    step: str
    outcome: Outcome
    duration_ms: float = 0.0
    attempts: int = 1


class EvolutionSimulateRequest(BaseModel):
    """演示用：批量注入连续超时观测，模拟生产监控。"""

    scenario: str = "order_support"
    step: str = "query_order"
    count: int = Field(default=10, ge=1, le=1000)
    outcome: Outcome = "timeout"
    duration_ms: float = 15000.0


class EvolutionApplyRequest(BaseModel):
    rule: str  # 要应用的规则名（来自 evaluate 的提案）


def _sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _pascal_case(name: str) -> str:
    """snake_case 能力名转 PascalCase，用于 OpenAPI schema 命名。"""
    return "".join(part[:1].upper() + part[1:] for part in name.split("_") if part)


def capability_schemas(config: AppConfig) -> dict[str, dict]:
    """把能力契约的 input/output schema 转换成 OpenAPI components.schemas 条目。

    单向导出：YAML 是唯一源头，OpenAPI 只是产物。命名加 Capability 前缀 +
    Input/Output 后缀，避免与 FastAPI 自带的 ChatRequest 等冲突。
    """
    out: dict[str, dict] = {}
    for cap in config.capabilities:
        for suffix, payload in (("Input", cap.input_schema), ("Output", cap.output_schema)):
            if not payload:
                continue
            name = f"Capability{_pascal_case(cap.name)}{suffix}"
            # 深拷贝，避免后续对 OpenAPI 文档的修改污染 config 里的契约对象。
            schema = copy.deepcopy(payload)
            schema.setdefault("title", name)
            schema.setdefault(
                "description",
                f"能力 `{cap.name}` 的 {suffix.lower()} 契约（源自 capabilities/registry.yaml）",
            )
            out[name] = schema
    return out


def _install_openapi_capabilities(app: FastAPI, config: AppConfig) -> None:
    """覆盖 app.openapi()，把能力契约注入生成的文档。幂等。"""
    original_openapi = app.openapi

    def openapi_with_capabilities() -> dict:
        schema = original_openapi()  # FastAPI 会缓存返回结果
        components = schema.setdefault("components", {})
        schemas = components.setdefault("schemas", {})
        for name, payload in capability_schemas(config).items():
            if name not in schemas:  # 已注入则跳过，保证幂等
                schemas[name] = payload
        return schema

    app.openapi = openapi_with_capabilities


def create_app(
    config: AppConfig | None = None,
    *,
    model_override: object = None,
    config_manager: ConfigManager | None = None,
    skills_root: object = None,
) -> FastAPI:
    config = config or (config_manager.config if config_manager else ConfigManager().load())
    service = ChatService(
        config,
        model_override=model_override,
        ttl_seconds=config.chat.ttl_seconds,
        skills_root=skills_root,
    )
    # 当前 config/service 的可变持有者：热加载时整体替换，避免"一半新一半旧"。
    # metrics/evolution 跨热加载保留（指标历史与 cooldown 不该因配置更新而丢失）。
    metrics = MetricStore()
    holder = {
        "config": config,
        "service": service,
        "metrics": metrics,
        "evolution": EvolutionEngine(config.evolution_rules),
    }

    def rebuild(new_config: AppConfig) -> None:
        """用新配置重建 Agent，复用会话表；在事件循环内同步执行，全程单线程无中间态。"""
        old = holder["service"]
        new_service = ChatService(
            new_config,
            model_override=model_override,
            ttl_seconds=new_config.chat.ttl_seconds,
            skills_root=skills_root,
            store=old.store,  # 复用会话，热加载不丢历史
        )
        holder["config"] = new_config
        holder["service"] = new_service
        # 原地更新规则，保留 cooldown 记录与指标历史。
        holder["evolution"].replace_rules(new_config.evolution_rules)
        app.state.chat = new_service  # 外部引用同步到新 service

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        tasks = [asyncio.create_task(_cleanup_loop(holder["service"]))]
        if config_manager is not None:
            tasks.append(asyncio.create_task(_config_watch_loop(holder, config_manager, rebuild)))
        yield
        for task in tasks:
            task.cancel()

    app = FastAPI(title="Config-driven Agent Chat", lifespan=lifespan)
    app.state.chat = service
    app.state.config_manager = config_manager
    app.state.holder = holder
    _install_openapi_capabilities(app, config)

    @app.get("/")
    async def index() -> FileResponse:
        return FileResponse(WEB_DIR / "index.html")

    @app.get("/api/config")
    async def get_config() -> dict:
        cfg, svc = holder["config"], holder["service"]
        return {
            "welcome": cfg.chat.welcome,
            "model": cfg.chat.model or cfg.model,
            "capabilities": [cap.name for cap in cfg.capabilities],
            "skills_enabled": cfg.chat.skills_enabled,
            "capability_tools_enabled": cfg.chat.capability_tools_enabled,
            "mcp": {
                "enabled": cfg.chat.mcp.enabled,
                "config_file": cfg.chat.mcp.config_file,
                "status": getattr(svc, "mcp_status", []),
            },
            "skills": [
                {"name": skill.name, "description": skill.description}
                for skill in svc.skills.list()
            ],
            "context": {
                "enabled": cfg.chat.context.enabled,
                "total_chars": sum(s.chars for s in (svc.context_sources if hasattr(svc, "context_sources") else [])),
                "sources": [
                    {
                        "name": s.name,
                        "chars": s.chars,
                        "truncated": s.truncated,
                        "error": s.error,
                    }
                    for s in (svc.context_sources if hasattr(svc, "context_sources") else [])
                ],
            },
        }

    # ---- 配置表单：表单 → YAML（最后一公里）----
    @app.get("/config")
    async def config_page() -> FileResponse:
        return FileResponse(WEB_DIR / "config-form.html")

    @app.get("/api/config/forms")
    async def config_forms() -> list[dict]:
        """导出能力 input_schema，供前端动态渲染表单。"""
        return capability_forms(holder["config"])

    @app.post("/api/config/render")
    async def config_render(req: ConfigFormRequest) -> dict:
        """校验表单值 → 生成 YAML；write=true 时落盘到 config/generated/。"""
        try:
            doc = render_yaml(holder["config"], req.capability, req.values)
        except FormError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        text = to_yaml(doc)
        result: dict = {"capability": req.capability, "yaml": text, "written": False}
        if req.write:
            root = config_manager.root if config_manager else DEFAULT_CONFIG_DIR
            target = save_yaml(doc, root)
            result["written"] = True
            result["path"] = str(target)
        return result

    # ---- AI 配置生成：映射契约 → prompt → LLM → 严格校验 → YAML（默认不落盘）----
    @app.get("/api/config/mappings")
    async def config_mappings() -> list[dict]:
        """导出映射契约，供前端「AI 生成」tab 选择。"""
        return [m.model_dump() for m in holder["config"].mappings]

    @app.post("/api/config/generate")
    async def config_generate(req: ConfigGenerateRequest) -> dict:
        """按映射契约生成能力配置；默认只预览，write=true 才落盘。"""
        try:
            result = await generate_config(holder["config"], req.mapping, model_override)
        except ConfigGenerationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        result["written"] = False
        if req.write:
            root = config_manager.root if config_manager else DEFAULT_CONFIG_DIR
            target = save_generated_yaml(result, root)
            result["written"] = True
            result["path"] = str(target)
        return result

    # ---- 配置即知识图谱（5.2）：图构建 / 推理推荐 / 写 Neo4j ----
    @app.get("/api/graph")
    async def graph_snapshot() -> dict:
        """把当前配置投影成知识图谱（节点+边+统计+共享执行器）。"""
        graph = build_graph(holder["config"])
        data = graph.to_dict()
        data["shared_executors"] = graph.shared_executors()
        return data

    @app.get("/api/graph/cypher")
    async def graph_cypher() -> dict:
        """导出标准 Cypher（幂等 MERGE），可粘进 Neo4j Browser。"""
        return {"cypher": build_graph(holder["config"]).to_cypher()}

    @app.post("/api/graph/recommend")
    async def graph_recommend(req: GraphRecommendRequest) -> dict:
        """新增能力时：找相似能力 → 推荐复用执行器 → 提示需新增字段。"""
        return recommend(build_graph(holder["config"]), req.name, req.description, req.fields)

    @app.post("/api/graph/sync")
    async def graph_sync(req: GraphSyncRequest) -> dict:
        """把图写进 Neo4j（HTTP 事务 API，MERGE 幂等）。"""
        try:
            return sync_to_neo4j(
                build_graph(holder["config"]),
                uri=req.uri,
                user=req.user,
                password=req.password,
                database=req.database,
            )
        except Neo4jError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    # ---- 5.3 运行时配置演化：监控 → 指标 → 评估 → 提案 → 原子落盘 ----
    @app.get("/api/evolution/rules")
    async def evolution_rules() -> list[dict]:
        """导出演化规则契约（来自 config/evolution/*.yaml，启动期已校验）。"""
        return [r.model_dump() for r in holder["config"].evolution_rules]

    @app.get("/api/evolution/metrics")
    async def evolution_metrics() -> dict:
        """当前指标快照：每个 (场景, 步骤) 的失败率/连续超时/p95 等。"""
        return {
            "window": holder["metrics"].window,
            "steps": holder["metrics"].snapshot(),
        }

    @app.post("/api/evolution/observe")
    async def evolution_observe(req: EvolutionObserveRequest) -> dict:
        """注入一条真实观测（生产监控埋点调用此接口）。"""
        obs = StepObservation(
            scenario=req.scenario, step=req.step, outcome=req.outcome,
            duration_ms=req.duration_ms, attempts=req.attempts,
        )
        holder["metrics"].record(obs)
        return {"recorded": obs.to_dict()}

    @app.post("/api/evolution/simulate")
    async def evolution_simulate(req: EvolutionSimulateRequest) -> dict:
        """演示用：批量注入观测，模拟生产监控采集到的连续超时。"""
        for _ in range(req.count):
            holder["metrics"].record(
                StepObservation(
                    scenario=req.scenario, step=req.step, outcome=req.outcome,
                    duration_ms=req.duration_ms,
                )
            )
        stats = holder["metrics"].stats(req.scenario, req.step)
        return {"injected": req.count, "stats": stats}

    @app.post("/api/evolution/evaluate")
    async def evolution_evaluate() -> dict:
        """按规则评估当前指标，产出提案（默认只预览，不落盘）。

        附带 diagnostics：逐条规则说明为何命中/未命中/处于冷静期，避免前端把
        cooldown 误报成"指标未达标"。
        """
        proposals = holder["evolution"].evaluate(
            holder["metrics"], holder["config"], now=time.time()
        )
        diagnostics = holder["evolution"].diagnose(
            holder["metrics"], holder["config"], now=time.time()
        )
        return {
            "count": len(proposals),
            "proposals": [p.to_dict() for p in proposals],
            "diagnostics": diagnostics,
        }

    @app.post("/api/evolution/apply")
    async def evolution_apply(req: EvolutionApplyRequest) -> dict:
        """应用指定规则的提案：原子写 YAML + 契约校验 + 立即热加载。"""
        proposals = holder["evolution"].evaluate(
            holder["metrics"], holder["config"], now=time.time()
        )
        target = next((p for p in proposals if p.rule == req.rule), None)
        if target is None:
            raise HTTPException(
                status_code=404,
                detail=f"规则 {req.rule!r} 当前没有待应用的提案（指标未达标或处于 cooldown）",
            )
        root = config_manager.root if config_manager else DEFAULT_CONFIG_DIR
        try:
            result = apply_proposal(target, root, config_manager)
        except EvolutionError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        holder["evolution"].mark_applied(req.rule)
        # 立即热加载：让新配置马上生效，不必等 watch 的 1 秒轮询。
        if config_manager is not None:
            try:
                changed, new_config = config_manager.reload_if_changed()
                if changed and new_config is not None:
                    rebuild(new_config)
                    result["hot_reloaded"] = True
            except ConfigError as exc:
                # 理论上 apply 已校验过，这里兜底：文件已改但内存未更新，下轮 watch 会重试。
                result["hot_reloaded"] = False
                result["warning"] = f"落盘成功但热加载稍后重试：{exc}"
        return result

    @app.post("/api/evolution/reset")
    async def evolution_reset() -> dict:
        """清空指标 + 冷静期记录（演示复位用）。

        只清指标不清 cooldown 会导致"复位后仍被冷静期拦住"的假象。
        """
        removed = holder["metrics"].clear()
        cooldowns = holder["evolution"].clear_cooldown()
        return {"cleared": removed, "cooldowns_cleared": cooldowns}

    @app.post("/api/chat")
    async def chat(req: ChatRequest) -> StreamingResponse:
        if not req.message.strip():
            raise HTTPException(status_code=400, detail="message 不能为空")

        async def event_stream() -> AsyncIterator[str]:
            try:
                yield _sse("start", {"session_id": req.session_id or "new"})
                # 流开始时读当前 service：热加载后新请求自动用新配置，旧流不受影响。
                async for event in holder["service"].stream(req.session_id, req.message):
                    if isinstance(event, ChatDelta):
                        yield _sse("delta", {"text": event.text})
                    elif isinstance(event, ChatToolCall):
                        yield _sse("tool_call", {"name": event.name, "args": event.args})
                    elif isinstance(event, ChatToolResult):
                        yield _sse("tool_result", {"name": event.name, "content": event.content})
                    elif isinstance(event, ChatDone):
                        yield _sse(
                            "done",
                            {
                                "session_id": event.session_id,
                                "turns": event.turns,
                                "usage": event.usage,
                            },
                        )
            except ChatBusy as exc:
                yield _sse("error", {"message": str(exc)})
            except Exception as exc:  # 流已经开始，只能用 SSE error 事件告知前端
                yield _sse("error", {"message": f"{type(exc).__name__}: {exc}"})

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache, no-transform",
                "X-Accel-Buffering": "no",  # 禁 nginx 缓冲，保证逐字到达
                "Connection": "keep-alive",
            },
        )

    @app.get("/api/sessions")
    async def list_sessions() -> list[dict]:
        return await holder["service"].store.list()

    @app.get("/api/sessions/{session_id}/messages")
    async def session_messages(session_id: str) -> list[dict]:
        history = await holder["service"].store.get_history(session_id)
        if history is None:
            raise HTTPException(status_code=404, detail="session 不存在")
        return history

    @app.delete("/api/sessions/{session_id}")
    async def delete_session(session_id: str) -> dict:
        ok = await holder["service"].store.delete(session_id)
        if not ok:
            raise HTTPException(status_code=404, detail="session 不存在")
        return {"deleted": session_id}

    @app.get("/api/health")
    async def health() -> dict:
        cfg = holder["config"]
        return {"status": "ok", "model": cfg.chat.model or cfg.model}

    return app


async def _cleanup_loop(service: ChatService) -> None:
    while True:
        await asyncio.sleep(60)
        await service.store.cleanup_expired()


async def _config_watch_loop(
    holder: dict,
    manager: ConfigManager,
    rebuild,
    interval: float = 1.0,
) -> None:
    """配置热加载：指纹变化 → 用新配置整体重建 service。

    新建配置非法时 reload_if_changed 抛 ConfigError，这里捕获后保留旧配置继续服务——
    这就是「原子性」：要么整体换成校验通过的新配置，要么维持现状，绝无半新半旧。
    """
    while True:
        await asyncio.sleep(interval)
        try:
            changed, new_config = manager.reload_if_changed()
        except ConfigError:
            continue  # 非法配置：保留旧配置，下一轮再试
        if changed and new_config is not None:
            rebuild(new_config)
