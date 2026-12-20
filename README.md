# config-driven-agent

把「配置驱动 Agent」的架构思路落成可运行代码：**YAML 表达意图，Pydantic v2 在启动期编译契约，Pydantic AI 负责 LLM 执行**。

参考文章：`~/Documents/笔记本/llm-brain/02-Sources/config-driven-agent-yaml-pydantic-csdn.md`。文章的代码是示意级（Pydantic v1、endpoint 硬编码、假热加载、DAG 实为串行），这里按批判清单重做了一遍。

## 快速开始

```bash
cd config-driven-agent
uv sync                                                # 按 uv.lock 建/同步环境（含 dev 依赖）

uv run config-agent validate
uv run config-agent run order_support --input '{"text":"查订单 202612009"}'
uv run config-agent run customer_complaint_resolution --input '{"order_id":"202612001","customer_email":"vip@example.com"}' --model test  # 文章同款投诉全流程
uv run config-agent --env prod validate
uv run config-agent run intent_support --input '{"text":"查订单"}' --model test   # mock，免 API
uv run config-agent run intent_support --input '{"text":"查订单"}'               # 真实本地 Ollama
uv run pytest -q
./scripts/check-openapi-export.sh   # 一键验证能力契约→OpenAPI 导出（含单测+本地断言+线上对比）
```

> **涉及密码/密钥？先看 [密码与密钥配置指南](SECRETS.md)**：Neo4j 密码怎么和容器对齐（前端「写入 Neo4j」不传密码，全靠服务端 `NEO4J_PASSWORD`）、可选的大模型 API Key、模板里 `APP_SECRET_*` 的用法，以及公开仓库提交前的安全检查。

### 大模型配置

`intent_support` 场景走真实模型，默认本地 Ollama `qwen3:8b`（不花钱、可离线）。模型在 `config/app.yaml` 里配：

```yaml
model: ollama:qwen3:8b
ollama_base_url: http://127.0.0.1:11434/v1
```

> **pydantic-ai v2 的坑**：`OllamaProvider` 不再默认 `localhost:11434`，构造时必须显式给 `base_url`，否则报 *Set the `OLLAMA_BASE_URL` environment variable…*。本项目的 `resolve_model()` 已把 `ollama:` 字符串自动注入 `OllamaProvider(base_url=...)`，注意地址要带 `/v1`（Ollama 的 OpenAI 兼容端点）。换模型只改 `model`：`openai:gpt-…` / `anthropic:…` 走各自 provider，无需 base_url；`--model test` 或配 `model: test` 用 TestModel 免调用。

跑真实模型前先确保 Ollama 在跑且有该模型（`ollama serve` + `ollama list`）。实测本机 `qwen3:8b` 一次结构化分类约 4.4s，输出经 Pydantic 校验。

## SSE 网页聊天 + 技能/工具

内置极简 chat 页面 + SSE 流式接口，**带两类工具**：SKILL.md 技能包（渐进式披露）和 YAML 能力工具（查订单等）。服务端按 `session_id` 存多轮上下文。

```bash
uv run config-agent chat                          # 默认 127.0.0.1:8000
uv run config-agent chat --port 8766 --model test # 换端口 / 用 mock 模型
```

浏览器打开 `http://127.0.0.1:8000/` 即可对话：逐字流式显示、工具/技能调用过程以可折叠卡片展示、Enter 发送。左侧**会话管理栏**：列出全部会话（标题取首句、轮数、多久前），点击切换并加载该会话的完整历史，悬停出现 `×` 可单独删除；顶部「新会话」按钮清空当前上下文。session_id 存 localStorage，刷新后自动恢复上次会话的历史接着聊。

另有一个**配置表单页** `http://127.0.0.1:8000/config`（入口在 chat 页右上角「配置表单」）。它解决文章 4.1 那个"手写 YAML 缩进错误"的坑，有三个 tab：

- **填表生成**：从能力契约 `input_schema` 动态渲染表单，用户填表后由后端用同一份 schema 校验、再用 PyYAML 生成缩进规范的 YAML——"用户填表，后台吐 YAML"。表单渲染器是**零依赖原生 JS**（不引 React/rjsf CDN），断网也能用。
- **AI 配置专家**：让 LLM 根据自然语言需求 + 映射契约生成能力配置。字段映射（`dw_order_id→order_id`…）和状态映射（`PAID→confirmed`…）**全部参数化进 `config/mappings/*.yaml`**，prompt 由契约动态拼装（改映射只改 YAML，不改 prompt）；LLM 输出用 `GeneratedConfigSpec`（内含 `CapabilitySpec`）严格校验，并额外校验映射未被篡改、目标字段/状态值确实落地到 schema——瞎编字段、schema 非 object、映射被改、状态没落地都会被拦。**默认只预览不落盘**，点「写入」才写 `config/generated/ai_<能力名>.yaml`。后端走 `config_generation.py`，测试见 `tests/test_config_generation.py`。

- **知识图谱**：把树状 YAML 投影成图（见下），能发现共享执行器、推理复用、导出 Cypher 导入 Neo4j。

两路的 YAML 源头都是 YAML 契约本身，没有第二份真相；落盘都要过 snake_case 路径校验防越界。

**配置即知识图谱（5.2）**：`knowledge_graph.py` 从 `AppConfig` 构建图——节点 `Capability / Executor / Scenario / Step / Mapping`，边 `(Capability)-[:SUPPORTED_BY]->(Executor)`（从执行器反向声明的 capabilities 建）、`(Capability)-[:USED_IN]->(Scenario)`、`(Step)-[:DEPENDS_ON]->(Step)`、`(Mapping)-[:TARGETS]->(Capability)`。树状 YAML 看不出的「多个能力共享同一执行器」在图上直接可查。

- **推理推荐**：`recommend(name, description, fields)` 用相似度找相似能力 → 沿 `SUPPORTED_BY` 聚合它们共享的执行器并打分 → 对比 input_schema 给出"需新增字段"提示。例如"拼多多订单查询 + pdd_order_id"会推荐复用现有执行器并提示补 `pdd_order_id` 字段。
- **Neo4j**：`to_cypher()` 导出幂等 `MERGE` 语句；`sync_to_neo4j()` 走 Neo4j HTTP 事务 API（零 driver 依赖）写入。Docker 启动：`docker run -d --name config-graph-neo4j -p 7474:7474 -p 7687:7687 -e NEO4J_AUTH=neo4j/${NEO4J_PASSWORD:-你的密码} neo4j:5.26-community`（前端「写入 Neo4j」的密码从环境变量 `NEO4J_PASSWORD` 读取，不写死在代码里；怎么和容器密码对齐见 [SECRETS.md](SECRETS.md)），前端「写入 Neo4j」按钮一键导入，之后在 `http://127.0.0.1:7474` 用 Cypher 查询（如 `MATCH (c:Capability)-[:SUPPORTED_BY]->(e:Executor) RETURN c.name, e.name`）。图构建/推理/Cypher 导出全是纯函数，不依赖 Neo4j 在线。测试见 `tests/test_knowledge_graph.py`。

**运行时配置演化（5.3）**：`runtime_evolution.py` 让配置从"人写的"变成"数据驱动、自适应的"。数据流：ScenarioStep 执行 → `MetricStore` 采集观测（成功/超时/失败 + 耗时 + 尝试次数，滑动窗口）→ `EvolutionEngine.evaluate()` 按规则评估 → 产出提案 → `apply_proposal()` 原子落盘 + 热加载。

- **规则即契约**：演化规则放在 `config/evolution/*.yaml`（一文件一规则），`EvolutionRuleSpec` 启动期严格校验；`trigger`（连续超时 N 次 / 失败率 > X / p95 > Yms，OR 关系）、`actions`（timeout / retries / 告警语）、`cooldown_seconds` 全部参数化，不写死在代码里。AppConfig 校验规则目标必须指向真实存在的场景/步骤，防止运行期打空。默认规则 `query_order_slowdown`：连续 10 次超时 → timeout 15→30、retries +2、告警"ERP API响应变慢，建议联系供应商"。
- **默认只预览**：`evaluate` 只产出提案（含 from→to、触发依据、证据指标），不碰文件；`apply` 才落盘。
- **原子性与最小 diff**：落盘先在隔离临时目录跑全量契约校验（DAG/绑定/类型/环境覆盖都过一遍），通过才写；写入用文本级精准 patch（只改目标 step 的字段行），保留原文件的缩进/引号/注释，diff 最小、审计友好；`os.replace` 原子替换，失败字节级回滚。改完立即触发热加载，新配置马上生效。
- **监控埋点**：`DagEngine` 有可选 `metric_sink`，真实执行自动落观测（默认 None 不影响既有调用）；生产监控也可调 `POST /api/evolution/observe` 注入。前端"运行时演化" tab 一键模拟连续超时→评估→应用。测试见 `tests/test_runtime_evolution.py`（17 项）。

**配置热加载（4.4 原子性）**：`chat`/`run --reload`/`watch` 启动后，`ConfigManager.reload_if_changed()` 用 SHA256 指纹检测变化；新配置先整体校验、通过后才由 `web.py` 的 `_config_watch_loop` 用新 config 重建 Agent 并**原子替换** holder 里的 config/service——会话表复用，历史不丢。新配置非法时保留旧配置继续服务，绝不出现"一半新一半旧"。CLI 的 `watch` 命令同理（打印"保留旧配置"）。

**模板安全（4.5 安全红线）**：YAML 全部用 `yaml.safe_load`（挡 `!!python/object/apply` 反序列化 RCE）；场景模板用 Jinja2 **`SandboxedEnvironment`**（挡 `{{ ''.__class__... }}` 属性逃逸的 SSTI）；环境变量不再全量注入模板，改为两处白名单——`APP_PUBLIC_*` → `{{ env.* }}`、`APP_SECRET_*` → `{{ secrets.* }}`。负面测试见 `tests/test_security_reload.py`（SSTI 逃逸、env 泄露、恶意 YAML、非法配置保留旧值、热加载原子替换）。

**HTTP 接口**（FastAPI，`/docs` 有 Swagger）：

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/chat` | body `{"message": "...", "session_id": "可选"}`，返回 `text/event-stream` |
| GET | `/api/sessions` | 列出会话（标题、轮数、空闲秒数） |
| GET | `/api/sessions/{id}/messages` | 读取会话历史 `[{"role","text"}]`，不存在返回 404 |
| DELETE | `/api/sessions/{id}` | 删除会话 |
| GET | `/api/config` | 模型、欢迎语、能力列表、技能列表、开关状态 |
| GET | `/config` | 配置表单页（填表生成 / AI 配置专家 / 知识图谱 / 运行时演化 四个 tab） |
| GET | `/api/config/forms` | 导出能力 input_schema，供填表 tab 动态渲染 |
| POST | `/api/config/render` | body `{"capability","values","write?"}`，校验表单值→YAML，默认不落盘 |
| GET | `/api/config/mappings` | 导出映射契约（AI 生成 tab 用） |
| POST | `/api/config/generate` | body `{"mapping","write?"}`，调 LLM 生成能力配置并严格校验，默认不落盘 |
| GET | `/api/graph` | 知识图谱快照（节点+边+统计+共享执行器） |
| GET | `/api/graph/cypher` | 导出幂等 Cypher（MERGE） |
| POST | `/api/graph/recommend` | body `{"name","description?","fields?"}`，推理推荐复用执行器+需补字段 |
| POST | `/api/graph/sync` | body `{"uri?","user?","password?"}`，把图写入 Neo4j（HTTP 事务 API） |
| GET | `/api/evolution/rules` | 演化规则契约（来自 config/evolution/*.yaml） |
| GET | `/api/evolution/metrics` | 指标快照（每步的失败率/连续超时/p95） |
| POST | `/api/evolution/observe` | body `{"scenario","step","outcome","duration_ms?"}`，注入一条真实观测 |
| POST | `/api/evolution/simulate` | body `{"scenario?","step?","count?","outcome?"}`，批量注入观测（演示用） |
| POST | `/api/evolution/evaluate` | 按规则评估当前指标 → 提案（默认不落盘） |
| POST | `/api/evolution/apply` | body `{"rule"}`，应用提案：原子落盘 + 契约校验 + 热加载 |
| POST | `/api/evolution/reset` | 清空指标（演示复位） |
| GET | `/api/health` | 健康检查 |
| GET | `/openapi.json` | OpenAPI 3.1 文档：HTTP 接口 + 能力契约的 input/output schema |

`/docs` 的 Swagger 里除了 `/api/*` 接口，还能看到每个能力的 input/output 数据契约，命名为 `Capability<能力名>Input/Output`（如 `CapabilityQueryOrderOutput`）。这是**单向导出**：schema 唯一源头是 `capabilities/registry.yaml`，OpenAPI 只是产物，不反向依赖——改契约仍只改 YAML，文档随服务启动自动更新。httprunner 等工具可直接从 `/openapi.json` 取这些 schema 生成用例。

SSE 事件顺序：`start`（`session_id=new` 表示新建）→ `tool_call`（`{"name","args"}`，模型发起工具/技能调用，可多次）→ `tool_result`（`{"name","content"}`）→ `delta`（`{"text"}` 逐块）→ `done`（`session_id`/`turns`/`usage`）；出错发 `error`（含 `message`）。前端按 `event:` 行分发即可。

会话配置在 `config/app.yaml` 的 `chat:` 块：`model`（空则复用顶层）、`instructions`（系统提示词，会被 ContextBuilder 拼上各来源）、`welcome`、`ttl_seconds`、`skills_enabled`、`capability_tools_enabled`、`skills_dir`（技能目录，默认项目根 `skills/`）、`context`（上下文构建，见下）。会话存内存（`chat.py` 的 `SessionStore`），空闲 TTL 清理；生产多实例换 Redis/DB。同一会话并发请求被拒绝（`error` 事件提示）。

### 上下文构建（Context building）

`context.py` 的 `ContextBuilder` 把分散的来源拼成一份可审计的 system prompt，注入顺序：

1. **system prompt**：`chat.instructions`，永远在最前；
2. **workspace 文件**：`AGENTS.md` / `SOUL.md` / `USER.md` / `TOOLS.md`（文件名可配），来自 `workspace_dir`；
3. **skills**：技能清单（`include_skills` 控制；技能工具注册仍由 `skills_enabled` 单独控制）；
4. **capabilities**：YAML 能力工具清单；
5. **memory**：`memory_files`（如 `MEMORY.md`）+ 最近 `memory_recent_days` 天的 `YYYY-MM-DD.md` 日志；
6. **runtime context**：当前时间、工作目录、OS、Python 版本、环境——用 callable instruction **每次 run 动态生成**，不冻在启动时。

配置（`config/app.yaml` 的 `chat.context`，全部有默认值、零配置也能跑）：

```yaml
context:
  enabled: true                 # 总开关；false 时退回只用 instructions（向后兼容）
  workspace_dir: ~/.workbuddy/...-personal   # ~ 展开；相对路径按项目根；绝对原样
  workspace_files: [AGENTS.md, SOUL.md, USER.md, TOOLS.md]
  memory_dir: /path/to/.workbuddy/memory
  memory_recent_days: 3         # 0 不加载日志
  memory_files: [MEMORY.md]
  include_skills: true
  include_runtime: true
  max_chars: 6000               # 单来源截断上限，防 workspace/memory 撑爆上下文
```

容错：缺文件/坏编码都跳过并在 `GET /api/config` 的 `context.sources` 里标注 `error`，单个坏文件不拖垮服务；超 `max_chars` 的来源截断并标 `truncated`。`/api/config` 的 `context` 字段列出每个来源的字符数与状态，便于审计体积。

实测（真实 Ollama `qwen3:8b`）：问「SOUL.md 里 Core Truths 第一条标题」→ 准确答出 `Be genuinely helpful, not performatively helpful`；问「当前年份和 OS」→ 答出 `2026 / macOS`，证明 workspace 文件与动态 runtime context 都进了上下文。

### 技能包（SKILL.md，渐进式披露）

目录约定（WorkBuddy / Claude Agent Skills 通用格式）：

```
skills/
└── order-support/
    ├── SKILL.md                     # YAML frontmatter(name/description) + Markdown 正文
    └── references/status-guide.md   # 可选：按需读取的参考文档
```

SKILL.md 顶部必须是 `---` 包裹的 frontmatter，`name` 用 kebab-case、`description` 写明何时启用；剩余是正文（可引用 `references/*`、`scripts/*`）。**三层加载**：

1. 启动时只把各技能的 `name + description` 注入系统提示（token 开销小）；
2. 模型判断匹配后调 `load_skill(skill_name)` 拿完整正文；也可用 `list_skills` 先看清单；
3. 正文提到的附带文件用 `read_skill_file(skill_name, path)` 按需读取（严格防目录穿越）。

实现见 `skills.py`。**没有用 pydantic-ai 实验性的 `harness.Skills`**：那套 deferred-capability 机制依赖 Anthropic/OpenAI 的原生工具更新，本地 Ollama 支持不完整；这里用稳定的普通 function tool 实现同样语义，任何模型都能跑。新增技能只要建目录 + SKILL.md，无需改代码，加载器容错（单个技能写错跳过并告警，不拖垮服务）。

#### 接入本机 poteto / 任意标准技能目录

poteto（pstack）的技能包就是标准 Agent Skills 格式，可整目录接入。在 `config/app.yaml` 设：

```yaml
chat:
  skills_dir: ~/.workbuddy/skills   # 绝对路径或 ~ 开头；留空用项目 skills/
```

- **跨技能引用**：poteto 正文大量用 `../<技能名>/SKILL.md` 互相引用（如 `poteto-help` → `poteto-mode`）。`read_skill_file` 支持这种相对路径，按真实路径解析后必须仍落在技能根目录内（符号链接也按真实路径判定），越界一律拒绝。所以要把 `skills_dir` 指向**整个技能根目录**，被引用的关联技能才能命中。
- **能力边界**：这里只做技能的发现/加载/阅读。poteto 正文里指挥模型用的 `Agent` 子代理、`TaskCreate/TaskUpdate`、`AskUserQuestion`、`Skill` 工具以及外部 skill 名，本 chat agent 并不具备；模型读到后可能按自身能力转述或忽略，无法完整执行 poteto 工作流。要真正跑 poteto 流程需另接对应工具。
- 体积：当前 73 个技能；第一层 `name + description` 注入约 8–9k tokens，`qwen3:8b` 32k 上下文可容纳；更长正文只在 `load_skill` 时按需进入。
- 实测：`list_skills` → `load_skill(poteto-help)` → `read_skill_file(poteto-mode, SKILL.md)` 全链路通过，无越界。

### YAML 能力工具

`config/capabilities/` 里每个 capability 会自动注册成同名 function tool：参数 schema 由 `input_schema` 编译（Pydantic 模型 → 工具 JSON Schema），执行复用现有 `executors`（python/http/llm/echo/sqlite），输出按 `output_schema` 校验后回传。**新增能力只改 YAML，不改 Python**；`capability_tools_enabled: false` 可整体关闭。

数据查询类能力走 `sqlite` 执行器（只读）：`check_compliance` / `fetch_policy` 的 SQL 与 `db_path` 全部写在 `config/executors/registry.yaml`，示例库在 `config/data/rules.db`。安全边界：`db_path` 相对项目根解析、拒绝 `../` 越界，绝对路径需显式 `allow_absolute: true`，文件必须已存在；SQL 只准单条 `SELECT`/`WITH`；参数用命名占位符（`:rule_id`）绑定，**绝不拼进 SQL**；连接以 `mode=ro` 打开，写操作在 DB 层也被拒。超时抛可重试错误。文章里的 `rules.db` 就是这样一类能力，本项目用只读执行器完整覆盖。

实测（真实 Ollama `qwen3:8b`）：
- `"查订单 202612001"` → 模型并行调用 `normalize_query` + `query_order`，参数正确，返回 `amount=21.5 / status=paid`；
- `"加载 order-support 技能说说查单流程"` → `list_skills` → `load_skill`，完整正文进入上下文；
- 工具返回结构化的 `error` 时，模型能据实转述而不编造。

### 内置只读工具 + Web 抓取

四个内置工具走**同一套能力机制**（声明在 `config/capabilities/registry.yaml`，由 `python` 执行器绑定到 `config_agent.builtin_tools.*`），因此自动获得契约校验、工具注册与 SSE 工具事件：

| 工具 | 作用 | 安全边界 |
|---|---|---|
| `read_file(path)` | 读取项目内文本文件 | 只读，`resolve` 后必须落在允许根内，挡 `../` 与符号链接越界，单文件上限 100KB |
| `glob_files(pattern, path)` | 按 glob 列文件 | 只读，返回相对路径，最多 200 条 |
| `grep_files(pattern, path, glob, case_sensitive)` | 正则搜文本行 | 只读，非法正则/越界均返回结构化 `error`，最多 200 命中 |
| `web_fetch(url, allowed_domains)` | 抓取公开网页正文 | 仅 http/https、禁内网/环回地址（SSRF）、域名白名单、重定向逐跳校验、限 100KB |

允许根目录默认是**项目根**，可用环境变量 `CONFIG_AGENT_TOOLS_ROOT` 覆盖（相对路径相对项目根）。白名单位于函数参数层，模型调用时可传 `allowed_domains: "example.com,docs.python.org"` 收窄。**没有写文件、没有 shell 执行**——这是刻意的窄设计。实现见 `builtin_tools.py`。

### MCP 动态工具加载

通过标准 `mcpServers` JSON（Claude Desktop / Cursor 同款格式）接入外部 MCP server，工具在启动时**动态发现**并挂到 Agent，无需改 Python：

```yaml
# config/app.yaml
chat:
  mcp:
    enabled: true
    config_file: config/mcp.json     # 相对项目根；~ 展开；绝对路径原样
    allowed_tools: []                # 空=全放行；如 ["echo", "web_search"] 可白名单过滤
```

```json
// config/mcp.json —— stdio 或 streamable HTTP server 均可
{
  "mcpServers": {
    "echo": { "command": "uv", "args": ["run", "python", "my_mcp_server.py"] },
    "remote": { "url": "https://example.com/mcp" }
  }
}
```

- 基于 pydantic-ai v2 的 `MCPToolset`（底层 fastmcp），每个 server 用其名字做工具前缀防冲突；`${VAR}` / `${VAR:-default}` 环境变量插值可用。
- **容错**：配置缺失、JSON 非法、server 连不上都只记警告、降级为空 toolset，不阻断聊天；状态可在 `GET /api/config` 的 `mcp.status` 查看。
- `allowed_tools` 非空时按工具名（含前缀或裸名）过滤，白名单之外不暴露给模型。
- 默认 `enabled: false`——外部 server 是独立进程，显式开启才连接。实现见 `mcp_tools.py`。


## 依赖管理

项目用 **uv 原生工作流**管理：`uv.lock` 锁死全部依赖并随代码提交；`uv sync --frozen` 严格按锁文件复现，`uv run` 自动确保环境就位，无需手动激活 `.venv`。

```bash
# 加运行时依赖 → 写入 [project.dependencies]，并刷新 uv.lock
uv add httpx

# 加开发/测试依赖 → 写入 [dependency-groups].dev，并刷新 uv.lock
uv add --group dev pytest

# 移除依赖（同样支持 --group dev）
uv remove httpx
uv remove --group dev pytest

# 一键补齐 httpx + pytest（幂等，重复跑只会刷新锁文件）
./scripts/add-deps.sh
```

离线场景 `order_support` 用的是本地 Python 函数，不联网；`intent_support` 走 Pydantic AI，默认本地 Ollama `qwen3:8b`，`--model test` 可用 Framework 自带的 TestModel 免 API 验证链路。

`customer_complaint_resolution` 是文章里"客户投诉全流程"的**离线可跑版**：查订单 → 查物流 → 按延误天数算补偿 → 记录邮件，四步线性 DAG。依赖的 `query_tracking`/`generate_compensation`/`send_email` 用 `complaint_demo.py` 的纯函数实现，**发邮件只记内存不真发**（无外部副作用）。场景 YAML 按本项目 DSL 改写（`steps` 列表 + `depends_on` + `args`），并用 `to_datetime()` 修正了文章里 `now() - arrival_time` 直接减字符串的错误——延误天数渲染成字符串，`delay_days` 契约相应声明为 string，函数内部转 int。示例库里 `SF1234567890` 是延迟单（可算出补偿），`YT9876543210` 是已送达单。

## 目录与四层解耦

```
config/
├── app.yaml                       # 名称/版本/默认 model
├── capabilities/registry.yaml     # 能力抽象层：只写输入/输出 JSON Schema
├── executors/registry.yaml        # 执行器绑定层：执行器反向声明支持哪些能力
├── scenarios/*.yaml               # 场景编排层：DAG 步骤 + {{ }} 模板
├── mappings/*.yaml                # AI 配置生成的映射契约（5.1）
├── evolution/*.yaml               # 运行时演化规则契约（5.3）
└── environments/{dev,prod}.yaml   # 环境适配层：只写差异项
src/config_agent/
├── models.py       # Pydantic v2 契约：snake_case、验环、绑定完整性
├── loader.py       # YAML 合并 + 环境覆盖 + 指纹热加载
├── contracts.py    # JSON Schema 运行时校验 + 编译成 output_type
├── render.py       # Jinja2 严格渲染，注册 now()/to_datetime()/secrets/env
├── executors.py    # 反向声明绑定；python/http/llm/echo/sqlite 五种执行器
├── data/rules.db   # sqlite 执行器示例库（合规规则 + 策略）
├── demo.py         # 离线演示能力函数（含 query_order 的 tracking_number）
├── complaint_demo.py # 投诉场景离线能力：查物流/算补偿/记录邮件（无副作用）
├── llm.py          # Pydantic AI Agent：依赖注入、工具、ModelRetry 纠偏
├── engine.py       # DAG 分层并行、重试退避、超时、熔断
├── skills.py       # SKILL.md 发现/解析/渐进式加载（含路径穿越防护）
├── context.py      # 上下文构建：system prompt/workspace/skills/memory/runtime 分层装配
├── builtin_tools.py # 内置只读工具：read_file/glob/grep/web_fetch（路径与 SSRF 防护）
├── mcp_tools.py    # MCP 动态工具：mcpServers JSON 加载 + 白名单过滤 + 容错
├── chat.py         # SSE 对话：会话表 + 流式 Agent + 技能/能力/MCP 工具注册 + 上下文装配
├── knowledge_graph.py # 配置即知识图谱（5.2）：图构建/推理/Cypher/Neo4j 双写
├── config_generation.py # AI 生成配置（5.1）：映射契约→prompt→LLM→严格校验
├── runtime_evolution.py # 运行时配置演化（5.3）：指标采集/规则评估/原子落盘
├── web.py          # FastAPI：/api/chat（SSE）、会话管理、静态页面
├── web/index.html  # chat 前端（会话管理栏 + 逐字显示 + 工具过程卡片）
└── cli.py          # validate / run / watch / chat
skills/
└── order-support/SKILL.md   # 示例技能：订单客服流程
```

## 文章里的坑，这里怎么处理的

| 文章问题 | 这里的做法 |
|---|---|
| Pydantic v1 API | 全量 v2：`field_validator` / `model_validator` / `model_validate`；实测 `pydantic-ai 2.82` |
| `endpoint_map` 硬编码 | endpoint 写在 `executors/registry.yaml` 的 `config.endpoints`，新增能力不改 Python |
| 号称热切换但只在 startup 加载一次 | `ConfigManager.reload_if_changed()` 按文件指纹检测；`run --reload` 自动重跑，`watch` 只打印重载结果 |
| DAG 声称并行，实际只走 `next_steps[0]` | `topological_levels()` 用 Kahn 分层，同层 `asyncio.gather` 真并行；`levels` 在输出里可见 |
| `max_retries` 配了没实现 | 每步重试 + 指数退避；`asyncio.wait_for` 单步超时；按执行器熔断 |
| `now()` / datetime 运算不可用 | Jinja2 注册 `now()`、`to_datetime()`、`iso` 过滤器；`StrictUndefined` 拼错变量直接报错 |
| `amount: number` 拒绝 `"N/A"` | schema 用 `anyOf: [number, string]` + `validation_rules`；LLM 输出违规时 `ModelRetry` 让模型重答 |
| 数字/效果无基线 | 这里只有可复现测试：156 项 pytest，覆盖契约、验环、覆盖合并、绑定、渲染、重试、超时、熔断、LLM 输出、SKILL.md 解析/加载/跨技能引用/路径穿越、上下文装配/容错/截断/runtime、工具注册与 SSE 事件、只读工具路径越界与 SSRF 防护、MCP 动态发现与容错、能力契约导出 OpenAPI 与幂等性、SQLite 路径/SQL 注入/只读/超时防护、客户投诉 DAG 全流程与日期运算、配置表单/AI 生成/知识图谱、安全沙箱与热加载原子性、运行时演化（指标/规则/cooldown/原子落盘回滚） |

## 怎么加能力

1. 在 `config/capabilities/registry.yaml` 加一个 capability，写清 `input_schema` / `output_schema`（这份 schema 同时用于参数校验、LLM 结构化输出，以后也能给前端生成表单）。
2. 在某个执行器的 `capabilities` 列表里声明它——**不用改能力定义，也不用改引擎**。
   - `python`：在 `config.functions` 里写 `module.function`；
   - `http`：在 `config.endpoints` 里写路径模板；
   - `llm`：直接用 output_schema 编译 Pydantic 模型，业务规则放 `validation_rules`。
3. 在场景 DAG 里加一步，`args` 用 `{{ input.* }}` / `{{ steps.<step>.output.* }}` 引用。
4. 跑 `validate`——命名拼错、环、悬空依赖、无执行器绑定都在启动期报错。

密钥走环境变量：注入 `APP_SECRET_ERP_TOKEN=xxx`，模板里用 `{{ secrets.erp_token }}`；不会落到 YAML 里。

## 已知边界

- 配置变更检测是 1 秒轮询（无 watchdog 依赖）；需要进程内多 worker 一致重载时，应换成共享配置版本/消息总线。
- 没有配置版本管理与回滚存储，只有文件指纹；生产落地要补 git 版本 pin + 回滚机制。
- 熔断状态存在进程内存；多实例部署需要 Redis 之类的共享状态。
- SQLite 执行器是**只读**的，只支持单条 SELECT/WITH；没有连接池、事务、写入与 schema 迁移，复杂查询请用 python 执行器封装。SQL 与 db_path 来自配置，属于可信方；模型只能影响占位符的值，不能改 SQL 结构。
- HTTP 执行器只做基础重试/熔断，没有幂等键与鉴权注入（工具参数校验不等于授权）。
- 聊天里的工具是"可执行即可调用"，没有按用户/会话做权限区分；生产环境需在执行器前加授权钩子。技能脚本（`scripts/*`）目前只读不执行，没有沙箱代码执行能力。
- **没有 shell 执行工具**：刻意押后——小模型 + 任意命令风险高，且会把窄框架拉向通用执行器。只读工具也仅覆盖项目根内文件与公开网页，不含写操作。若后续要加 shell，应默认关闭 + 严格命令白名单 + 工作目录隔离。
- MCP 外部 server 以子进程/远程连接运行，工具能力等同 server 自身；`allowed_tools` 白名单是唯一暴露面，接入第三方 server 前先审查其工具定义。MCP 工具调用不走本项目的契约校验层，返回内容直接进模型上下文。
- 上下文构建把 workspace 文件与 memory 当纯文本注入 system prompt，不做敏感信息过滤，也不隔离不可信内容；指向的目录要自己把关，避免把密钥文件纳入 `workspace_files`。runtime context 是加载时的静态快照注入，不是可调用的工具，模型不能主动查询实时状态。全量技能 + 记忆注入约 27k 字符（约 13k tokens），长上下文模型需留意成本，可用 `max_chars`/`memory_recent_days`/`include_skills` 收敛。
