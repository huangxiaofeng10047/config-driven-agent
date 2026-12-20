"""把配置语义编译成 Pydantic v2 契约。

YAML 负责表达意图，这一层负责在「启动期」把错误拦下来：
snake_case 命名、DAG 无环、依赖存在、能力有执行器、业务例外可表达。
"""

from __future__ import annotations

import re
from collections import defaultdict, deque
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

SNAKE_CASE = re.compile(r"^[a-z][a-z0-9]*(?:_[a-z0-9]+)*$")


class StrictModel(BaseModel):
    """所有配置模型都禁止未知字段：拼错一个键就在加载期炸，而不是静默忽略。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


def check_snake_case(value: str) -> str:
    if not SNAKE_CASE.match(value):
        raise ValueError(f"{value!r} 必须是 snake_case")
    return value


def empty_object_schema() -> dict[str, Any]:
    return {"type": "object", "properties": {}, "required": []}


class ValidationRuleSpec(StrictModel):
    """业务例外规则：schema 是契约，不是牢笼。"""

    field: str
    allowed_strings: list[str] = Field(default_factory=list)
    min_value: float | None = None


class CapabilitySpec(StrictModel):
    name: str
    description: str
    input_schema: dict[str, Any] = Field(default_factory=empty_object_schema)
    output_schema: dict[str, Any] = Field(default_factory=empty_object_schema)
    validation_rules: list[ValidationRuleSpec] = Field(default_factory=list)

    @field_validator("name")
    @classmethod
    def _name_is_snake(cls, v: str) -> str:
        return check_snake_case(v)

    @model_validator(mode="after")
    def _schemas_are_objects(self) -> CapabilitySpec:
        for label, schema in (("input_schema", self.input_schema), ("output_schema", self.output_schema)):
            if schema.get("type") != "object" or not isinstance(schema.get("properties", {}), dict):
                raise ValueError(f"{self.name}.{label} 必须是 type: object 的 JSON Schema")
        return self


class CircuitBreakerSpec(StrictModel):
    failure_threshold: int = Field(default=3, ge=1)
    reset_after: float = Field(default=30.0, gt=0)


class ExecutorSpec(StrictModel):
    name: str
    kind: Literal["python", "http", "llm", "echo", "sqlite"]
    # 反向声明：执行器说「我能干这些 capability」，capability 里不写执行器名。
    capabilities: list[str] = Field(min_length=1)
    config: dict[str, Any] = Field(default_factory=dict)
    retries: int = Field(default=0, ge=0)
    timeout: float = Field(default=10.0, gt=0)
    circuit_breaker: CircuitBreakerSpec = Field(default_factory=CircuitBreakerSpec)

    @field_validator("name")
    @classmethod
    def _name_is_snake(cls, v: str) -> str:
        return check_snake_case(v)

    @model_validator(mode="after")
    def _capabilities_unique(self) -> ExecutorSpec:
        if len(self.capabilities) != len(set(self.capabilities)):
            raise ValueError(f"执行器 {self.name} 声明了重复 capability")
        for capability in self.capabilities:
            check_snake_case(capability)
        return self


class StepSpec(StrictModel):
    name: str
    capability: str
    depends_on: list[str] = Field(default_factory=list)
    args: dict[str, Any] = Field(default_factory=dict)
    retries: int | None = Field(default=None, ge=0)
    timeout: float | None = Field(default=None, gt=0)

    @field_validator("name", "capability")
    @classmethod
    def _names_are_snake(cls, v: str) -> str:
        return check_snake_case(v)

    @model_validator(mode="after")
    def _deps_clean(self) -> StepSpec:
        if self.name in self.depends_on:
            raise ValueError(f"步骤 {self.name} 不能依赖自己")
        if len(self.depends_on) != len(set(self.depends_on)):
            raise ValueError(f"步骤 {self.name} 有重复 depends_on")
        return self


def topological_levels(steps: list[StepSpec]) -> list[list[str]]:
    """Kahn 分层：同一层无依赖，可以并行。有环抛 ValueError。"""
    names = [step.name for step in steps]
    if len(names) != len(set(names)):
        raise ValueError("步骤名重复")

    indegree: dict[str, int] = {name: 0 for name in names}
    dependents: dict[str, list[str]] = defaultdict(list)
    for step in steps:
        for dep in step.depends_on:
            if dep not in indegree:
                raise ValueError(f"步骤 {step.name} 依赖不存在的步骤 {dep!r}")
            indegree[step.name] += 1
            dependents[dep].append(step.name)

    queue = deque(sorted(name for name, degree in indegree.items() if degree == 0))
    levels: list[list[str]] = []
    visited = 0
    while queue:
        level = sorted(queue)
        queue.clear()
        levels.append(level)
        visited += len(level)
        for name in level:
            for child in dependents[name]:
                indegree[child] -= 1
                if indegree[child] == 0:
                    queue.append(child)

    if visited != len(names):
        cyclic = sorted(name for name, degree in indegree.items() if degree > 0)
        raise ValueError(f"DAG 存在环：{', '.join(cyclic)}")
    return levels


class ScenarioSpec(StrictModel):
    name: str
    description: str = ""
    start_step: str
    input_schema: dict[str, Any] = Field(default_factory=empty_object_schema)
    steps: list[StepSpec] = Field(min_length=1)
    levels: list[list[str]] = Field(default_factory=list, exclude=True)
    steps_by_name: dict[str, StepSpec] = Field(default_factory=dict, exclude=True)

    @field_validator("name", "start_step")
    @classmethod
    def _names_are_snake(cls, v: str) -> str:
        return check_snake_case(v)

    @model_validator(mode="after")
    def _validate_dag(self) -> ScenarioSpec:
        names = {step.name for step in self.steps}
        if self.start_step not in names:
            raise ValueError(f"start_step {self.start_step!r} not found in steps")

        levels = topological_levels(self.steps)  # 环/悬空依赖在这里被拦下

        # 从 start_step 沿「被依赖」方向走，所有步骤必须可达。
        dependents: dict[str, list[str]] = defaultdict(list)
        for step in self.steps:
            for dep in step.depends_on:
                dependents[dep].append(step.name)
        seen = {self.start_step}
        queue = deque([self.start_step])
        while queue:
            current = queue.popleft()
            for child in dependents[current]:
                if child not in seen:
                    seen.add(child)
                    queue.append(child)
        unreachable = sorted(names - seen)
        if unreachable:
            raise ValueError(f"步骤无法从 start_step 到达：{', '.join(unreachable)}")

        self.levels = levels
        self.steps_by_name = {step.name: step for step in self.steps}
        return self


class ContextConfig(StrictModel):
    """Agent 上下文构建配置：system prompt 之外拼进哪些来源。

    所有路径相对项目根；以 ~ 开头展开家目录；绝对路径原样使用。
    单个来源超过 max_chars 会被截断并标注，防止 workspace/memory 撑爆上下文。
    """

    enabled: bool = True  # 总开关；false 时只用 chat.instructions（向后兼容）
    workspace_dir: str | None = None  # 含 AGENTS.md/SOUL.md/USER.md/TOOLS.md 的目录
    workspace_files: list[str] = Field(
        default_factory=lambda: ["AGENTS.md", "SOUL.md", "USER.md", "TOOLS.md"]
    )
    memory_dir: str | None = None  # 含 YYYY-MM-DD.md / MEMORY.md 的目录
    memory_recent_days: int = Field(default=3, ge=0)  # 加载最近 N 天日志，0 表示不加载
    memory_files: list[str] = Field(default_factory=lambda: ["MEMORY.md"])  # 额外点名加载的文件
    include_skills: bool = True  # 把技能清单拼进上下文（技能工具注册仍由 skills_enabled 控制）
    include_runtime: bool = True  # 每次 run 注入当前时间/工作目录/OS 等运行时信息
    max_chars: int = Field(default=6000, gt=0)  # 单来源截断上限


class McpConfig(StrictModel):
    """MCP 工具集：从 Claude Desktop 格式的 mcpServers JSON 动态加载外部工具。

    config_file 指向一个 JSON，形如 {"mcpServers": {"name": {"command": ...} | {"url": ...}}}。
    allowed_tools 为空则放行该 server 的全部工具；非空时按前缀 `server.tool` 或裸 `tool` 过滤。
    """

    enabled: bool = False  # 默认关闭：MCP server 是外部进程，显式开启才连接
    config_file: str | None = None  # 相对项目根；~ 展开家目录；绝对路径原样
    allowed_tools: list[str] = Field(default_factory=list)


class ChatConfig(StrictModel):
    """SSE 对话服务的配置；model 留空则复用顶层 model。"""

    model: str | None = None
    instructions: str = "你是一个友好、简洁的中文助手。用自然语言回答用户问题。"
    welcome: str = "你好，我是配置驱动 Agent。有什么可以帮你？"
    ttl_seconds: float = Field(default=3600.0, gt=0)
    # 技能包与能力工具开关：默认都打开，可在环境覆盖里关掉。
    skills_dir: str | None = None  # 相对项目根；None 用默认 skills/
    skills_enabled: bool = True
    capability_tools_enabled: bool = True
    context: ContextConfig = Field(default_factory=ContextConfig)
    mcp: McpConfig = Field(default_factory=McpConfig)


class MappingSpec(StrictModel):
    """AI 配置生成的输入契约：字段映射/状态映射全部参数化在此，不写死在 prompt 代码里。"""

    name: str
    description: str  # 需求描述，如「抖音小店订单查询，需返回订单状态、实付金额、商品列表」
    target_capability: str  # 要生成的新能力名（snake_case）
    field_mapping: dict[str, str]  # 源系统字段 -> 我们标准字段
    status_mapping: dict[str, str] = Field(default_factory=dict)  # 源状态 -> 标准状态
    output_fields: list[str] = Field(default_factory=list)  # 需返回的目标字段

    @field_validator("name", "target_capability")
    @classmethod
    def _snake(cls, v: str) -> str:
        return check_snake_case(v)

    @model_validator(mode="after")
    def _nonempty_mapping(self) -> MappingSpec:
        if not self.field_mapping:
            raise ValueError("field_mapping 不能为空")
        return self


class GeneratedConfigSpec(StrictModel):
    """LLM 生成结果契约：能力定义 + 映射元数据（映射回写便于审计，防 LLM 篡改）。"""

    capability: CapabilitySpec
    field_mapping: dict[str, str]
    status_mapping: dict[str, str] = Field(default_factory=dict)


class EvolutionTriggerSpec(StrictModel):
    """运行时演化的触发条件：满足其一即可（OR）。阈值全部参数化，不写死在代码里。"""

    consecutive_timeouts: int | None = Field(default=None, ge=1)
    failure_rate_above: float | None = Field(default=None, ge=0.0, le=1.0)
    p95_duration_above_ms: float | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def _at_least_one(self) -> EvolutionTriggerSpec:
        if not any(
            v is not None
            for v in (self.consecutive_timeouts, self.failure_rate_above, self.p95_duration_above_ms)
        ):
            raise ValueError("trigger 至少要设一个条件")
        return self


class EvolutionActionSpec(StrictModel):
    """运行时演化的动作：调整 timeout / retries，并生成告警文本。"""

    timeout: float | None = Field(default=None, gt=0)
    retries: int | None = Field(default=None, ge=0)
    alert: str | None = None

    @model_validator(mode="after")
    def _at_least_one(self) -> EvolutionActionSpec:
        if self.timeout is None and self.retries is None and not self.alert:
            raise ValueError("actions 至少要有一个动作")
        return self


class EvolutionRuleSpec(StrictModel):
    """5.3 演化规则契约：监控指标达标时，自动改写目标步骤的配置。"""

    name: str
    description: str = ""
    target_scenario: str
    target_step: str
    trigger: EvolutionTriggerSpec
    actions: EvolutionActionSpec
    cooldown_seconds: float = Field(default=0.0, ge=0)  # 两次应用的最小间隔，防震荡
    enabled: bool = True

    @field_validator("name", "target_scenario", "target_step")
    @classmethod
    def _snake(cls, v: str) -> str:
        return check_snake_case(v)


class AppConfig(StrictModel):

    name: str
    version: int = Field(default=1, ge=1)
    environment: str = "dev"
    model: str = "ollama:qwen3:8b"
    # pydantic-ai v2 的 OllamaProvider 不再默认 localhost，必须显式给 base_url。
    ollama_base_url: str = "http://127.0.0.1:11434/v1"
    chat: ChatConfig = Field(default_factory=ChatConfig)
    capabilities: list[CapabilitySpec] = Field(min_length=1)
    executors: list[ExecutorSpec] = Field(min_length=1)
    scenarios: list[ScenarioSpec] = Field(min_length=1)
    mappings: list[MappingSpec] = Field(default_factory=list)  # AI 配置生成的映射契约
    evolution_rules: list[EvolutionRuleSpec] = Field(default_factory=list)  # 5.3 运行时演化规则

    @model_validator(mode="after")
    def _validate_bindings(self) -> AppConfig:
        cap_names = [cap.name for cap in self.capabilities]
        exec_names = [exe.name for exe in self.executors]
        scenario_names = [sc.name for sc in self.scenarios]
        for label, names in (
            ("capability", cap_names),
            ("executor", exec_names),
            ("scenario", scenario_names),
        ):
            if len(names) != len(set(names)):
                raise ValueError(f"重复的 {label} 名称：{names}")

        capability_set = set(cap_names)
        for exe in self.executors:
            for cap in exe.capabilities:
                if cap not in capability_set:
                    raise ValueError(f"执行器 {exe.name} 声明了未定义 capability {cap!r}")

        bound = {cap for exe in self.executors for cap in exe.capabilities}
        unbound = sorted(capability_set - bound)
        if unbound:
            raise ValueError(f"能力没有执行器可绑定：{', '.join(unbound)}")

        for sc in self.scenarios:
            for step in sc.steps:
                if step.capability not in capability_set:
                    raise ValueError(f"场景 {sc.name} 的步骤 {step.name} 使用了未定义 capability {step.capability!r}")

        # 演化规则的目标必须指向真实存在的场景/步骤，避免运行期才发现打空的提案。
        for rule in self.evolution_rules:
            if rule.target_scenario not in scenario_names:
                raise ValueError(f"演化规则 {rule.name} 指向不存在的场景 {rule.target_scenario!r}")
            sc = self.scenario(rule.target_scenario)
            if rule.target_step not in sc.steps_by_name:
                raise ValueError(f"演化规则 {rule.name} 指向不存在的步骤 {rule.target_step!r}")
        return self

    def capability(self, name: str) -> CapabilitySpec:
        for cap in self.capabilities:
            if cap.name == name:
                return cap
        raise KeyError(f"未定义 capability: {name}")

    def executor(self, name: str) -> ExecutorSpec:
        for exe in self.executors:
            if exe.name == name:
                return exe
        raise KeyError(f"未定义 executor: {name}")

    def scenario(self, name: str) -> ScenarioSpec:
        for sc in self.scenarios:
            if sc.name == name:
                return sc
        raise KeyError(f"未定义 scenario: {name}")
