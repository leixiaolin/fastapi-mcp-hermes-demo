# FastAPI-MCP-Demo 项目分析与 Hermes Agent 业务交互流程

## 一、项目概览

这是一个**订单管理系统的智能分析 Demo**，展示了 FastAPI + MCP (Model Context Protocol) + AI Agent 的集成架构。

### 核心文件

| 文件 | 职责 |
|------|------|
| `main.py` | FastAPI 应用入口，REST API + MCP 服务挂载 |
| `mcp_server.py` | FastMCP 定义 3 个订单查询工具 |
| `hermes_runtime.py` | Hermes 运行时核心：任务调度、Agent/LLM 调用、监控 |
| `hermes_memory.py` | 持久化层：任务记录、监控配置、订单快照 |
| `database.py` | orders.db 数据库初始化与连接管理 |

---

## 二、架构与业务交互流程

### 整体架构（三层）

```
┌─────────────────────────────────────────────────────┐
│                   FastAPI 应用层                      │
│  REST API (/orders, /hermes/*) + MCP 挂载            │
├─────────────────────────────────────────────────────┤
│                Hermes 智能分析层                      │
│  HermesRuntime（调度） + HermesMemory（持久化）       │
│  ┌──────────┐    ┌────────────┐    ┌──────────────┐ │
│  │ Agent模式 │ or │ Fallback模式│ or │ 规则化兜底   │ │
│  └─────┬────┘    └──────┬─────┘    └──────────────┘ │
├────────┼────────────────┼───────────────────────────┤
│        ▼                ▼                           │
│  Hermes Agent 服务    OpenAI 兼容 API               │
│  (自主调用MCP工具)     (接收构造好的prompt)            │
├─────────────────────────────────────────────────────┤
│                数据层                                │
│  orders.db（业务数据） + data/hermes.db（任务/监控）   │
└─────────────────────────────────────────────────────┘
```

### 核心交互流程

**1. Agent 模式（优先路径）**
```
用户 → POST /hermes/tasks → HermesRuntime.run_task()
  → _check_hermes_agent() [探测 Agent 健康状态]
  → _do_order_analysis_agent()
    → 构造任务描述（含数据采集指引 + JSON 输出格式要求）
    → _delegate_to_hermes_agent() [HTTP POST → Agent 的 /v1/chat/completions]
      → Agent 自主调用 MCP 工具 (query_order / list_orders / get_order_stats)
      → Agent 分析数据并返回结构化 JSON
    → 解析结果，返回给用户
```

**2. Fallback 降级模式**
```
Agent 不可用 → _do_order_analysis_fallback()
  → _collect_order_stats() [直接查 orders.db]
  → save_order_snapshot() [保存快照用于趋势分析]
  → 构造含真实数据的 prompt → _call_llm()
    → 优先 OpenAI API（强制 JSON 输出）
    → 其次 Hermes Agent API
    → 都不可用 → _rule_based_order_diagnosis() [阈值规则兜底]
```

**3. 智能监控**
```
monitor_loop [后台循环]
  → 检查配置 enabled + 工作时间 9:00-22:00 + 间隔条件
  → run_monitor_tick()
    → 采集数据 → 保存快照
    → _call_monitor_llm() [产出自由格式文本报告]
    → 存入 agent_monitor_messages 表
```

### MCP 工具定义

| 工具 | 功能 | 参数 |
|------|------|------|
| `query_order` | 按订单号查询详情 | `order_no: str` |
| `list_orders` | 列出/筛选订单 | `status?, customer?` |
| `get_order_stats` | 按状态统计数量和金额 | 无 |

Agent 模式下，Hermes Agent **自主决定调用哪些工具**，不依赖预定义流程。

---

### 项目与 Hermes Agent 数据交互流程图

```
                              ┌──────────────────────────────────────────────────────────────┐
                              │                     用户 / 客户端                             │
                              └──────────────────────────┬───────────────────────────────────┘
                                                         │
                                                         │  POST /hermes/tasks
                                                         │  {"task_type": "order_analysis",
                                                         │   "parameters": {...}}
                                                         ▼
                              ┌──────────────────────────────────────────────────────────────┐
                              │                  FastAPI (main.py)                           │
                              │                                                              │
                              │   api_run_task(body)                                         │
                              │     ├─ 解析 task_type                                        │
                              │     └─ 调用 HermesRuntime.run_task(task_type, params)         │
                              └──────────────────────────┬───────────────────────────────────┘
                                                         │
                                                         ▼
                              ┌──────────────────────────────────────────────────────────────┐
                              │               HermesRuntime (hermes_runtime.py)              │
                              │                                                              │
                              │   run_task()                                                 │
                              │     │                                                        │
                              │     ├─ ① _check_hermes_agent() ──── HTTP GET /v1/models      │
                              │     │      ┌──────────────────────────────────────────────┐   │
                              │     │      │  Agent 返回: {"data": [{"id":"hermes-agent"}]} │   │
                              │     │      │  → Agent 在线 ✅                                 │   │
                              │     │      │  Agent 超时/拒绝 → Agent 离线 ❌                │   │
                              │     │      └──────────────────────────────────────────────┘   │
                              │     │                                                        │
                              │     ├─ ② Agent 在线 → _do_order_analysis_agent()             │
                              │     │                                                        │
                              │     └─ ② Agent 离线 → _do_order_analysis_fallback()          │
                              └──────────┬──────────────────────────────┬────────────────────┘
                                         │                              │
                        ┌────────────────┘                              └──────────────────┐
                        ▼                                                                  ▼
         ╔═══════════════════════════════╗                            ╔═══════════════════════════════╗
         ║   Agent 模式（优先路径）       ║                            ║   Fallback 降级模式           ║
         ╚══════════════╤════════════════╝                            ╚══════════════╤════════════════╝
                        │                                                          │
                        ▼                                                          ▼
    ┌───────────────────────────────────────┐                  ┌───────────────────────────────────────┐
    │  构造任务 prompt（含数据采集指引）      │                  │  _collect_order_stats()                │
    │                                       │                  │    → 直接查 orders.db                  │
    │  "请分析订单数据，先调用 MCP 工具       │                  │    → 采集各状态订单数量/金额            │
    │   采集数据，再给出诊断建议..."         │                  │                                       │
    │                                       │                  │  save_order_snapshot()                 │
    │  要求输出 JSON 格式:                   │                  │    → 保存快照到 hermes.db              │
    │  {diagnosis, alerts, suggestions}     │                  └──────────────────┬────────────────────┘
    └───────────────────┬───────────────────┘                                     │
                        │                                                         ▼
                        │                                          ┌───────────────────────────────────────┐
                        │                                          │  构造含真实数据的 prompt                │
                        │                                          │  "以下是当前订单数据: {stats}           │
                        │                                          │   请分析并给出建议..."                  │
                        │                                          └───────────────────┬───────────────────┘
                        │                                                              │
                        ▼                                                              ▼
    ┌───────────────────────────────────────┐          ┌───────────────────────────────────────────────┐
    │  _delegate_to_hermes_agent()          │          │  _call_llm()                                  │
    │                                       │          │                                               │
    │  HTTP POST                            │          │  优先: OpenAI ChatCompletion                  │
    │  → Agent /v1/chat/completions         │          │    → response_format={"type":"json_object"}   │
    │                                       │          │                                               │
    │  Request:                             │          │  其次: Hermes Agent API                       │
    │  { "model": "hermes-agent",           │          │    → 同 Agent 模式但不含 MCP 指引              │
    │    "messages": [                      │          │                                               │
    │      {system prompt + 诊断阈值},      │          │  都不可用:                                     │
    │      {user task prompt}               │          │    → _rule_based_order_diagnosis()             │
    │    ],                                 │          │    → 纯规则阈值判断（无 LLM 调用）             │
    │    "temperature": 0.3                 │          │                                               │
    │  }                                    │          │                                               │
    └───────────────┬───────────────────────┘          └───────────────────────┬───────────────────────┘
                    │                                                          │
                    ▼                                                          │
    ┌───────────────────────────────────────┐                                  │
    │         Hermes Agent 服务              │                                  │
    │                                       │                                  │
    │  Agent 接收到任务后自主决策：           │                                  │
    │                                       │                                  │
    │  ┌───────────────────────────────┐    │                                  │
    │  │ ① 调用 get_order_stats        │    │                                  │
    │  │    → 获取各状态订单统计        │    │                                  │
    │  └──────────────┬────────────────┘    │                                  │
    │                 │                     │                                  │
    │                 ▼                     │                                  │
    │  ┌───────────────────────────────┐    │                                  │
    │  │ ② 调用 list_orders            │    │                                  │
    │  │    → 获取异常状态订单列表      │    │                                  │
    │  │    (status=pending/cancelled)  │    │                                  │
    │  └──────────────┬────────────────┘    │                                  │
    │                 │                     │                                  │
    │                 ▼                     │                                  │
    │  ┌───────────────────────────────┐    │                                  │
    │  │ ③ 调用 query_order            │    │                                  │
    │  │    → 查询特定问题订单详情      │    │                                  │
    │  └──────────────┬────────────────┘    │                                  │
    │                 │                     │                                  │
    │                 ▼                     │                                  │
    │  ┌───────────────────────────────┐    │                                  │
    │  │ Agent 综合分析数据             │    │                                  │
    │  │ → 生成结构化 JSON 诊断报告    │    │                                  │
    │  └──────────────┬────────────────┘    │                                  │
    │                 │                     │                                  │
    └─────────────────┼─────────────────────┘                                  │
                      │                                                        │
                      │  Response:                                             │
                      │  { "choices": [{                                       │
                      │    "message": {                                        │
                      │      "content": "{diagnosis, alerts,                   │
                      │       suggestions, metrics}"                           │
                      │    }                                                   │
                      │  }] }                                                  │
                      │                                                        │
                      ▼                                                        │
    ┌───────────────────────────────────────────────────────────────────────────────┐
    │                          结果解析与持久化                                      │
    │                                                                               │
    │   解析 JSON → 提取 diagnosis / alerts / suggestions                           │
    │       │                                                                       │
    │       ├─ HermesMemory.save_task() → 存入 hermes.db                            │
    │       │    task_type, status, result, tool_calls                              │
    │       │                                                                       │
    │       └─ 返回给用户                                                            │
    │            { "status": "success",                                              │
    │              "data": { diagnosis, alerts, suggestions } }                     │
    └───────────────────────────────────────────────────────────────────────────────┘

```

#### 关键数据格式说明

| 交互环节 | 请求体 | 响应体 |
|----------|--------|--------|
| 用户 → FastAPI | `{"task_type": "order_analysis/customer_insight/full_report", "parameters": {...}}` | `{"status": "success/error", "data": {...}, "mode": "agent/fallback/rule"}` |
| FastAPI → Agent (健康检查) | `GET /v1/models` | `{"data": [{"id": "hermes-agent"}]}` |
| FastAPI → Agent (任务) | OpenAI 兼容格式 `chat/completions` | OpenAI 兼容格式，content 为 JSON 字符串 |
| Agent → MCP Server | `{"tool": "get_order_stats", "args": {}}` | `{"status": "completed", "result": {...}}` |
| LLM 调用 | OpenAI ChatCompletion + `response_format=json` | JSON 结构化诊断报告 |

---

## 三、优点分析

### 1. 三级降级策略，高可用性
- **Agent → LLM → 规则化**，每层都有独立兜底
- 即使没有任何外部 AI 服务，仍能通过规则化诊断产出有价值的分析
- 熔断器（连续 3 次失败后冷却 1 小时）防止雪崩

### 2. Agent 模式设计优雅
- Agent 接收任务描述后**自主决策**调用哪些 MCP 工具，而非硬编码调用链
- 通过 OpenAI 兼容的 `/v1/chat/completions` 接口与 Agent 通信，协议通用
- System Prompt 中内置了诊断参考阈值（pending > 40%、取消率 > 20%），给 Agent 明确的分析框架

### 3. FastAPI + MCP 融合架构
- 同一个 FastAPI 应用同时提供 REST API 和 MCP 服务
- MCP 服务挂载在 `/mcp-server` 路径下，互不冲突
- 共享 `lifespan` 确保 task group 正确初始化

### 4. 持久化设计完善
- `HermesMemory` 独立管理任务记录、监控配置、订单快照
- 快照机制支持历史趋势对比分析
- 监控消息支持分页查询和按天过滤

### 5. 可观测性良好
- 每个任务记录 `tool_calls` 链路，可追踪完整执行过程
- 任务统计 API（成功/失败/超时计数）
- 运行时状态 API（Agent 在线状态、当前模式、最近任务）

### 6. 代码组织清晰
- 模块职责单一：`database.py`（数据）、`mcp_server.py`（工具）、`hermes_memory.py`（记忆）、`hermes_runtime.py`（运行时）
- 方法命名和注释一致性强，中英文注释详尽
- 类型注解完整（Python 3.10+ 语法）

---

## 四、缺点与改进建议

### 1. 数据库层面

**问题：同步 SQLite 阻塞异步事件循环**
- `_collect_order_stats()`、`HermesMemory` 的所有方法都是同步调用
- 在 `async def run_task()` 中直接调用同步数据库操作，会阻塞 asyncio 事件循环
- **建议**：使用 `asyncio.to_thread()` 或 `aiosqlite` 替换

**问题：两个独立的 SQLite 数据库**
- `orders.db`（业务数据）和 `data/hermes.db`（任务/监控）分离
- 两个数据库之间没有事务一致性保证
- **建议**：合并为同一数据库或使用外键关联

**问题：无连接池**
- `HermesMemory` 每次操作都新建连接（`_connect()`），高频场景下开销大
- **建议**：引入连接池或长连接复用

### 2. Agent 交互层面

**问题：Agent 模式下的错误处理不够细粒度**
- `_delegate_to_hermes_agent()` 失败时仅 `print` 日志，然后静默降级
- 无法区分 Agent "返回了无法解析的结果" vs "服务宕机" vs "网络超时"
- **建议**：区分错误类型，对不同故障采取不同策略（如仅 JSON 解析失败可重试）

**问题：每次任务执行都探测 Agent 健康（`_check_hermes_agent`）**
- 每个任务触发 2 次 HTTP 请求（健康检查 + 实际任务）
- Agent 模式下每个分析任务有 3 次 HTTP 调用（健康检查 + Agent 调用 + 可能的健康检查）
- **建议**：引入健康状态缓存（TTL 30-60 秒），减少探测开销

**问题：`full_report` 串行执行两个分析**
- `_do_full_report` 先执行 `order_analysis`，再执行 `customer_insight`
- 两次分析共享同一数据源，但各自独立采集
- **建议**：并行执行（`asyncio.gather`），并复用同一份采集数据

### 3. 安全层面

**问题：API Key 通过环境变量硬编码传递**
- `_HERMES_AGENT_BASE`、`OPENAI_API_KEY`、`API_SERVER_KEY` 直接 `os.environ.get()`
- 没有统一的配置管理和校验
- **建议**：引入 Pydantic Settings 做配置验证

**问题：REST API 缺少认证和鉴权**
- `/hermes/tasks`、`/hermes/monitor/config` 等敏感端点无任何认证
- PUT `/hermes/monitor/config` 可被任何人修改监控配置
- **建议**：至少添加 API Key 或 JWT 认证中间件

**问题：用户输入未做充分校验**
- `api_run_task(body: dict)` 直接使用 `body.get()`，无请求体 schema 验证
- `api_update_monitor_config(body: dict)` 同样无验证
- **建议**：使用 Pydantic 模型定义请求体 schema

### 4. 代码层面

**问题：`hermes_runtime.py` 单文件 1200 行，职责过重**
- 包含了调度、数据采集、Agent 通信、LLM 调用、规则化诊断、监控、后台循环
- **建议**：拆分为 `scheduler.py`、`agent_client.py`、`diagnosis.py`、`monitor.py` 等

**问题：`_rule_based_order_diagnosis` 和 `_rule_based_customer_diagnosis` 中的诊断阈值硬编码**
- pending > 40%、取消率 > 20%、客户集中度等阈值不可配置
- **建议**：将阈值移至配置或常量，方便业务调整

**问题：日志使用 `print`**
- 全部使用 `print()` 输出日志，无结构化日志
- **建议**：使用 Python `logging` 模块，支持日志级别和格式化

### 5. 测试层面

**问题：测试覆盖不完整**
- 仅 `test_hermes.py` 一个测试文件
- 缺少 MCP 工具的端到端测试
- 缺少 API 端点的集成测试
- **建议**：增加 FastAPI `TestClient` 测试、MCP 协议测试

### 6. 部署层面

**问题：缺少容器化和部署配置**
- 无 Dockerfile、docker-compose 或任何部署脚本
- **建议**：添加 Dockerfile，标准化部署流程

**问题：后台调度循环（`hermes_scheduler_loop`、`monitor_loop`）未在 `main.py` 中启动**
- 定义了调度循环函数但没有启动代码
- 需要外部调用者手动创建 asyncio task
- **建议**：在 FastAPI `lifespan` 中自动启动后台任务

---

## 五、总结

这是一个**架构设计优秀、演示效果完整**的 MCP + Agent 集成项目。其核心亮点在于三级降级策略（Agent → LLM → 规则化）和 Agent 自主调用 MCP 工具的设计模式。主要不足集中在生产就绪性方面：同步阻塞数据库、缺少认证、单文件过大、日志不规范等。作为一个 Demo 项目，它很好地展示了技术可行性；若要用于生产环境，需要在安全性、性能和可维护性上做进一步加固。
