# 密码与密钥配置指南

本项目涉及三类「密码」，先分清它们，避免配错地方：

| 类型 | 用在哪 | 不配会怎样 |
|---|---|---|
| **Neo4j 数据库密码** | 知识图谱「写入 Neo4j」、`POST /api/graph/sync` | 写不进图，报 401 / 认证失败 |
| **大模型 API Key** | 调 OpenAI / Anthropic 等云端模型 | 默认走本地 Ollama，免费离线，可不配 |
| **场景模板业务密钥** | YAML 模板里 `{{ secrets.xxx }}` | 模板渲染报 `StrictUndefined` |

> 仓库里**没有任何真实密码**，全部从环境变量读取。下文所有 `<...>` 占位符请替换成你自己的值。涉及密码的示例一律用占位符，切勿把真实密钥写进 `config/*.yaml`、README 或源码。

---

## 一、Neo4j 密码（最容易踩坑的一处）

### 1. 启动 Neo4j 容器

```bash
docker run -d --name config-graph-neo4j \
  -p 7474:7474 -p 7687:7687 \
  -e NEO4J_AUTH=neo4j/<你的强密码> \
  neo4j:5.26-community
```

- 首次启动会用 `NEO4J_AUTH` 设定初始密码；容器重启后沿用，不必再设。
- 浏览器打开 `http://127.0.0.1:7474`，用户名 `neo4j`，密码就是上面那个。

### 2. 给服务端设**同一个**密码（关键）

前端「写入 Neo4j」按钮只传地址 `http://127.0.0.1:7474` 和用户名 `neo4j`，**不传密码**——密码由服务端从环境变量 `NEO4J_PASSWORD` 读取。所以这个变量必须和容器的 `NEO4J_AUTH` 密码**完全一致**，否则写入会 401。

两种方式二选一：

**方式 A：直接 export（最通用，任何启动方式都生效）**

```bash
export NEO4J_PASSWORD='<你的强密码>'
uv run config-agent chat --port 8766
```

**方式 B：写进 `.env` 文件**

```bash
cp .env.example .env
# 编辑 .env，把 NEO4J_PASSWORD 改成和容器一致的值
vim .env
uv run --env-file .env config-agent chat --port 8766
```

- `.env` 已在 `.gitignore` 中，不会被提交。
- 本机 uv（0.11+）支持 `--env-file` 显式加载；用其它方式启动时，请先 `export` 或 `source .env`。

### 3. 相关环境变量一览

| 变量 | 默认值 | 说明 |
|---|---|---|
| `NEO4J_URI` | `http://127.0.0.1:7474` | Neo4j HTTP 事务 API 地址 |
| `NEO4J_USER` | `neo4j` | 用户名 |
| `NEO4J_PASSWORD` | `change-me-locally` | **仅本地兜底值**，真要连 Neo4j 一定要覆盖 |

### 4. 写入报 401 时按顺序排查

1. 服务端 `NEO4J_PASSWORD` 和容器 `NEO4J_AUTH` 密码不一致 → 改成一致后**重启服务**。
2. 改过容器密码但服务还在用旧值 → 重启服务（环境变量在进程启动时读取）。
3. 想改容器已有密码（不是首次启动）→ 在 7474 的 Cypher 控制台执行：
   ```cypher
   ALTER CURRENT USER SET PASSWORD FROM '<旧密码>' TO '<新密码>'
   ```
   然后同步更新服务端 `NEO4J_PASSWORD` 并重启。

---

## 二、大模型 API Key（可选）

默认用本地 Ollama `qwen3:8b`，不花钱、可离线，**无需任何 Key**。要用云端模型时：

```bash
export OPENAI_API_KEY='sk-...'
# 或
export ANTHROPIC_API_KEY='sk-...'
```

再把 `config/app.yaml` 的 `model` 改成 `openai:gpt-...` / `anthropic:...`。

- `--model test` 用框架自带 `TestModel`，完全离线、不消耗额度，适合验证链路。
- MCP server 配置里的 `${VAR}` / `${VAR:-default}` 也走环境变量插值，见 `config/mcp.json`。

---

## 三、场景模板里的业务密钥

模板**不注入全部环境变量**，只有两个白名单前缀，这是安全红线（见 `tests/test_security_reload.py`）：

| 前缀 | 模板里怎么用 | 放什么 |
|---|---|---|
| `APP_SECRET_` | `{{ secrets.<小写名> }}` | 敏感值，如 token |
| `APP_PUBLIC_` | `{{ env.<小写名> }}` | 非敏感值，如区域、端点 |

示例：

```bash
export APP_SECRET_ERP_TOKEN='xxx'      # 敏感
export APP_PUBLIC_REGION='cn-east-1'   # 非敏感
```

```yaml
# 场景 YAML 的 args
token: "{{ secrets.erp_token }}"
region: "{{ env.region }}"
```

- `APP_SECRET_ERP_TOKEN` → 模板里写成 `{{ secrets.erp_token }}`（去掉前缀、转小写）。
- 其它任何环境变量模板都读不到；拼错变量名会直接报错（`StrictUndefined`），不会静默泄漏。
- 密钥走环境变量，永远不落到 YAML 文件里。

---

## 四、提交/公开仓库前的安全检查

- [ ] 真实密码只出现在环境变量或本地 `.env`，不写进 `config/*.yaml`、README、源码。
- [ ] `.env` 未被 `git add`（已在 `.gitignore`）。
- [ ] `git diff` / `git grep '<你的密码片段>'` 确认无泄漏。
- [ ] 公开仓库使用强随机密码，不复用其它系统的口令。
- [ ] 若曾误提交密钥，立即在对应服务侧轮换，再从历史里清除（改代码不够）。
