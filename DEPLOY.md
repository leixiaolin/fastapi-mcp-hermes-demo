# Ubuntu 部署指南 — FastAPI MCP Demo + Hermes Agent 联调

## 架构概览

```
┌──────────────────────────────────────────────────┐
│  Ubuntu Server (例: 192.168.1.100)               │
│                                                  │
│  ┌──────────────────────────────────────────┐    │
│  │  fastapi-mcp-demo  :8000                 │    │
│  │  ├─ /orders          REST 订单查询       │    │
│  │  ├─ /hermes/tasks    Hermes 任务调度     │    │
│  │  ├─ /hermes/monitor  智能监控            │    │
│  │  └─ /mcp-server/mcp  MCP 工具端点        │    │
│  └───────────────┬──────────────────────────┘    │
│                  │ HTTP (Agent 模式)               │
│                  ▼                               │
│  ┌──────────────────────────────────────────┐    │
│  │  Hermes Agent      :8642                 │    │
│  │  └─ /v1/chat/completions (OpenAI 兼容)   │    │
│  │  └─ /health                             │    │
│  │  → 通过 MCP 协议回调 :8000 获取订单数据  │    │
│  └──────────────────────────────────────────┘    │
└──────────────────────────────────────────────────┘
```

联调关键点：fastapi-mcp-demo 通过 `HERMES_AGENT_URL` 调用 Hermes Agent 的 OpenAI 兼容 API；Hermes Agent 通过 MCP 协议回调 `http://<host>:8000/mcp-server/mcp` 获取订单数据。

---

## 1. 服务器准备

```bash
# 更新系统
sudo apt update && sudo apt upgrade -y

# 安装 Python 3.11+ 和 venv
sudo apt install -y python3 python3-venv python3-pip git curl

# 确认版本
python3 --version   # 建议 >= 3.11
```

## 2. 部署项目代码

```bash
# 方式 A: git clone（推荐）
cd /opt
sudo git clone <你的仓库地址> fastapi-mcp-demo
sudo chown -R $USER:$USER /opt/fastapi-mcp-demo

# 方式 B: scp 上传
# 本地执行:
# scp -r /path/to/fastapi-mcp-demo user@server:/opt/
```

## 3. 创建虚拟环境 & 安装依赖

```bash
cd /opt/fastapi-mcp-demo

python3 -m venv venv
source venv/bin/activate

# 安装项目依赖
pip install -r requirements.txt

## 4. 初始化数据库

```bash
cd /opt/fastapi-mcp-demo
source venv/bin/activate

python -c "from database import init_db; init_db()"
# 这会创建 orders.db 并插入示例数据
```

## 5. 配置环境变量

创建环境配置文件：

```bash
cat > /opt/fastapi-mcp-demo/.env << 'EOF'
# ── Hermes Agent 连接 ──
# Hermes Agent 服务的地址（OpenAI 兼容 API 的 base_url）
# 同机部署用 127.0.0.1，跨机用实际 IP
HERMES_AGENT_URL=http://127.0.0.1:8642/v1

# Agent 认证密钥（如果 Hermes Agent 配置了鉴权）
API_SERVER_KEY=

# ── LLM 降级配置（可选，Agent 不可用时使用）──
# OPENAI_API_KEY=sk-xxx
# OPENAI_BASE_URL=https://api.openai.com/v1
# HERMES_MODEL=gpt-4o-mini

# ── MCP 端点（告诉 Hermes Agent 去哪里调工具）──
# 这个 URL 需要从 Hermes Agent 侧可访问
# 如果 Hermes Agent 在同机，用 127.0.0.1
# 如果 Hermes Agent 在另一台机器，用本机实际 IP
EOF
```

## 6. 配置 Systemd 服务

### 6.1 fastapi-mcp-demo 服务

```bash
sudo tee /etc/systemd/system/fastapi-mcp.service << 'EOF'
[Unit]
Description=FastAPI MCP Demo - Order Query Service
After=network.target

[Service]
Type=simple
User=www-data
Group=www-data
WorkingDirectory=/opt/fastapi-mcp-demo
EnvironmentFile=/opt/fastapi-mcp-demo/.env
ExecStart=/opt/fastapi-mcp-demo/venv/bin/python -m uvicorn main:app --host 0.0.0.0 --port 8000
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

# 授权
sudo chown -R www-data:www-data /opt/fastapi-mcp-demo
sudo chmod -R 775 /opt/fastapi-mcp-demo/data

# 启动
sudo systemctl daemon-reload
sudo systemctl enable fastapi-mcp
sudo systemctl start fastapi-mcp

# 检查状态
sudo systemctl status fastapi-mcp
```

### 6.2 验证服务

```bash
# 查看日志
sudo journalctl -u fastapi-mcp -f

# 测试 REST 接口
curl http://127.0.0.1:8000/orders
curl http://127.0.0.1:8000/orders/ORD-001

# 测试 MCP 端点（应返回 MCP 协议响应）
curl -X POST http://127.0.0.1:8000/mcp-server/mcp \
  -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","method":"tools/list","id":1}'

# 测试 Hermes 状态接口
curl http://127.0.0.1:8000/hermes/status
```

## 7. 部署 Hermes Agent

> 以下为通用步骤，具体以 Hermes Agent 项目的文档为准。

```bash
# 假设 Hermes Agent 也部署在本机
cd /opt
sudo git clone <hermes-agent-repo> hermes-agent
sudo chown -R $USER:$USER /opt/hermes-agent

cd /opt/hermes-agent
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

### 配置 Hermes Agent 的 MCP 连接

Hermes Agent 作为 LLM Agent，需要通过 MCP 协议回调 fastapi-mcp-demo 提供的工具端点来获取订单数据。
以下是完整的 MCP 配置步骤：

#### 7.1 理解 MCP 调用链路

```
fastapi-mcp-demo (:8000)                      Hermes Agent (:8642)
        │                                              │
        │  POST /v1/chat/completions                   │
        │  (发送任务描述) ──────────────────────────▶  │
        │                                              │
        │            ◀──────────────────────────────── │
        │  MCP Streamable HTTP                         │
        │  POST /mcp-server/mcp                        │
        │  (调用 query_order / list_orders 等工具)     │
        │                                              │
        │  返回工具执行结果 ──────────────────────────▶ │
        │                                              │
        │  ◀────────────────────────────────────────   │
        │  返回分析结果 (JSON)                          │
```

关键：Hermes Agent 需要配置 MCP Server URL，指向 fastapi-mcp-demo 的 `/mcp-server/mcp` 端点。

#### 7.2 MCP 端点信息

fastapi-mcp-demo 暴露的 MCP 端点详情：

| 项目 | 值 |
|------|-----|
| **端点 URL** | `http://<host>:8000/mcp-server/mcp` |
| **传输协议** | Streamable HTTP（MCP 标准协议） |
| **服务名称** | `订单查询服务` |
| **认证方式** | 当前无认证（Bearer Token 预留） |

提供以下 3 个 MCP 工具：

| 工具名 | 功能 | 参数 |
|--------|------|------|
| `query_order` | 根据订单号查询详情 | `order_no`（必填）：订单号，如 `ORD-001` |
| `list_orders` | 列出订单，可筛选 | `status`（可选）：pending/shipped/completed/cancelled |
|  |  | `customer`（可选）：客户姓名 |
| `get_order_stats` | 获取订单统计摘要 | 无参数 |

#### 7.3 手动测试 MCP 端点

在配置 Hermes Agent 之前，先确认 MCP 端点正常工作：

```bash
# 测试 1: 列出可用工具（tools/list）
curl -X POST http://127.0.0.1:8000/mcp-server/mcp \
  -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","method":"tools/list","id":1}'

# 期望返回: 包含 query_order / list_orders / get_order_stats 三个工具的列表

# 测试 2: 调用 query_order 工具
curl -X POST http://127.0.0.1:8000/mcp-server/mcp \
  -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","method":"tools/call","params":{"name":"query_order","arguments":{"order_no":"ORD-001"}},"id":2}'

# 期望返回: 订单 ORD-001 的详情（客户、商品、数量、金额、状态等）

# 测试 3: 调用 list_orders 工具（按状态筛选）
curl -X POST http://127.0.0.1:8000/mcp-server/mcp \
  -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","method":"tools/call","params":{"name":"list_orders","arguments":{"status":"pending"}},"id":3}'

# 期望返回: 所有 pending 状态的订单列表

# 测试 4: 调用 get_order_stats 工具
curl -X POST http://127.0.0.1:8000/mcp-server/mcp \
  -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","method":"tools/call","params":{"name":"get_order_stats","arguments":{}},"id":4}'

# 期望返回: 各状态订单数量与总金额的统计表
```

#### 7.4 在 Hermes Agent 中配置 MCP Server

Hermes Agent 的 MCP 配置方式取决于其具体实现。以下是常见的几种配置方式：

**方式 A: 环境变量配置**

在 Hermes Agent 的 `.env` 文件中添加：

```bash
cat >> /opt/hermes-agent/.env << 'EOF'

# ── MCP Server 连接配置 ──
# MCP 工具端点地址（指向 fastapi-mcp-demo 的 MCP 端点）
# 同机部署用 127.0.0.1，跨机用 fastapi-mcp-demo 的实际 IP
MCP_SERVER_URL=http://127.0.0.1:8000/mcp-server/mcp

# MCP 传输协议类型
MCP_TRANSPORT=streamable-http
EOF
```

**方式 B: YAML/JSON 配置文件**

部分 Agent 框架使用配置文件注册 MCP Server，示例：

```yaml
# /opt/hermes-agent/config.yaml 或类似配置文件
mcp_servers:
  - name: "订单查询服务"
    url: "http://127.0.0.1:8000/mcp-server/mcp"
    transport: "streamable-http"
    # 如果 fastapi-mcp-demo 配置了认证，需要添加:
    # headers:
    #   Authorization: "Bearer <token>"
```

**方式 C: 在 Agent 代码中直接注册**

如果 Hermes Agent 使用 Python MCP SDK，可在代码中注册：

```python
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

async def connect_mcp():
    """连接到 fastapi-mcp-demo 的 MCP 端点"""
    async with streamablehttp_client("http://127.0.0.1:8000/mcp-server/mcp") as (read, write, _):
        async with ClientSession(read, write) as session:
            # 初始化连接
            await session.initialize()

            # 列出可用工具
            tools = await session.list_tools()
            # 返回: [query_order, list_orders, get_order_stats]

            # 调用工具示例
            result = await session.call_tool("query_order", {"order_no": "ORD-001"})
            return result
```

#### 7.5 跨机部署时的 MCP 地址

如果 Hermes Agent 和 fastapi-mcp-demo 部署在**不同机器**，需要修改 MCP Server URL：

```bash
# Hermes Agent 侧 .env 中，将 127.0.0.1 替换为 fastapi-mcp-demo 的实际 IP
MCP_SERVER_URL=http://192.168.1.100:8000/mcp-server/mcp
```

同时确保防火墙放行了 8000 端口（参见第 9 节）。

#### 7.6 验证 MCP 连通性

配置完成后，通过 Hermes Agent 的健康检查接口确认 MCP 已正确注册：

```bash
# 检查 Hermes Agent 是否识别到 MCP 工具
curl http://127.0.0.1:8642/health

# 触发一次任务，观察 Hermes Agent 日志中是否有 MCP 工具调用
sudo journalctl -u hermes-agent -f
# 日志中应能看到类似 "calling tool: query_order" 或 "MCP request to /mcp-server/mcp" 的记录
```

### 启动 Hermes Agent API Server

Hermes Agent 提供兼容 OpenAI 的 `/v1/chat/completions` 接口，供 fastapi-mcp-demo 调用。

#### 7.7 开发模式（手动启动）

```bash
cd /opt/hermes-agent
source venv/bin/activate

# 方式 1: 直接用 uvicorn 启动（推荐）
uvicorn main:app --host 0.0.0.0 --port 8642

# 方式 2: 开发时开启热重载（修改代码自动重启）
uvicorn main:app --host 0.0.0.0 --port 8642 --reload

# 方式 3: 如果 Hermes Agent 入口是 python 脚本
python main.py
# 或
python -m hermes_agent
```

启动后应看到类似输出：

```
INFO:     Uvicorn running on http://0.0.0.0:8642 (Press CTRL+C to quit)
INFO:     Started reloader process [xxxxx]
INFO:     Started server process [xxxxx]
INFO:     Waiting for application startup.
INFO:     Application startup complete.
```

#### 7.8 验证 Hermes Agent API Server

```bash
# 健康检查
curl http://127.0.0.1:8642/health
# 期望: 200 OK

# 检查 OpenAI 兼容接口是否可用（models 列表）
curl http://127.0.0.1:8642/v1/models
# 期望: 返回可用模型列表（应包含 "hermes-agent"）

# 检查 chat/completions 端点（空请求测试连通性）
curl -X POST http://127.0.0.1:8642/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{"model":"hermes-agent","messages":[{"role":"user","content":"hello"}]}'
# 期望: 返回 OpenAI 格式的 chat completion 响应
```

#### 7.9 生产模式（Systemd 服务）

使用 Systemd 管理 Hermes Agent 进程，实现开机自启和自动重启：

```bash
sudo tee /etc/systemd/system/hermes-agent.service << 'EOF'
[Unit]
Description=Hermes Agent Service
After=network.target fastapi-mcp.service

[Service]
Type=simple
User=www-data
Group=www-data
WorkingDirectory=/opt/hermes-agent
EnvironmentFile=/opt/hermes-agent/.env
ExecStart=/opt/hermes-agent/venv/bin/python -m uvicorn main:app --host 0.0.0.0 --port 8642
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

# 授权
sudo chown -R www-data:www-data /opt/hermes-agent

# 启动并设为开机自启
sudo systemctl daemon-reload
sudo systemctl enable hermes-agent
sudo systemctl start hermes-agent
sudo systemctl status hermes-agent
```

管理命令：

```bash
# 启动 / 停止 / 重启
sudo systemctl start hermes-agent
sudo systemctl stop hermes-agent
sudo systemctl restart hermes-agent

# 查看实时日志
sudo journalctl -u hermes-agent -f

# 查看最近 100 行日志
sudo journalctl -u hermes-agent -n 100
```

## 8. 联调验证

### 8.1 检查双方服务状态

```bash
# fastapi-mcp-demo 状态
curl http://127.0.0.1:8000/hermes/status
# 期望返回: {"hermes_agent_url": "http://127.0.0.1:8642/v1", "agent_available": true, ...}

# Hermes Agent 健康检查
curl http://127.0.0.1:8642/health
# 期望返回: 200 OK
```

### 8.2 触发 Hermes 任务（Agent 模式）

```bash
# 触发订单分析任务
curl -X POST http://127.0.0.1:8000/hermes/tasks \
  -H "Content-Type: application/json" \
  -d '{"task_type": "order_analysis", "trigger": "manual"}'

# 查看任务列表
curl http://127.0.0.1:8000/hermes/tasks

# 查看具体任务结果（用返回的 task_id）
curl http://127.0.0.1:8000/hermes/tasks/1
```

### 8.3 验证完整调用链路

正常流程：

1. `POST /hermes/tasks` → fastapi-mcp-demo 创建任务
2. fastapi-mcp-demo 检测 Hermes Agent 可用（`GET /health`）
3. fastapi-mcp-demo 通过 `POST /v1/chat/completions` 将任务发给 Hermes Agent
4. Hermes Agent 解析任务，通过 MCP 协议调用 `http://127.0.0.1:8000/mcp-server/mcp` 上的工具
5. Hermes Agent 将分析结果返回给 fastapi-mcp-demo
6. fastapi-mcp-demo 存储结果并返回

```bash
# 查看日志确认调用链路
sudo journalctl -u fastapi-mcp -f
sudo journalctl -u hermes-agent -f
```

## 9. 跨机部署注意事项

如果 fastapi-mcp-demo 和 Hermes Agent 部署在**不同机器**上：

### fastapi-mcp-demo 侧 (.env)

```bash
# 指向 Hermes Agent 的实际地址
HERMES_AGENT_URL=http://192.168.1.101:8642/v1
```

### Hermes Agent 侧

```bash
# MCP endpoint 指向 fastapi-mcp-demo 的实际地址
MCP_SERVER_URL=http://192.168.1.100:8000/mcp-server/mcp
```

### 防火墙

```bash
# fastapi-mcp-demo 所在机器，放行 8000 端口
sudo ufw allow 8000/tcp

# Hermes Agent 所在机器，放行 8642 端口
sudo ufw allow 8642/tcp
```

## 10. 可选：Nginx 反向代理

如果需要域名访问或 HTTPS：

```bash
sudo apt install -y nginx

sudo tee /etc/nginx/sites-available/fastapi-mcp << 'EOF'
server {
    listen 80;
    server_name your-domain.com;

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;

        # MCP SSE 需要长连接和缓冲关闭
        proxy_http_version 1.1;
        proxy_set_header Connection "";
        proxy_buffering off;
        proxy_read_timeout 300s;
    }
}
EOF

sudo ln -sf /etc/nginx/sites-available/fastapi-mcp /etc/nginx/sites-enabled/
sudo nginx -t && sudo systemctl reload nginx
```

## 11. 常用运维命令

```bash
# 重启服务
sudo systemctl restart fastapi-mcp
sudo systemctl restart hermes-agent

# 查看实时日志
sudo journalctl -u fastapi-mcp -f
sudo journalctl -u hermes-agent -f

# 查看服务状态
sudo systemctl status fastapi-mcp
sudo systemctl status hermes-agent

# 数据库位置
ls -la /opt/fastapi-mcp-demo/orders.db      # 订单数据
ls -la /opt/fastapi-mcp-demo/data/hermes.db  # Hermes 任务记录

# 手动触发监控
curl -X POST http://127.0.0.1:8000/hermes/monitor/tick

# 查看 API 文档
# 浏览器访问 http://<server-ip>:8000/docs
```

## 12. 故障排查

| 现象                                               | 排查方向                                                                        |
| -------------------------------------------------- | ------------------------------------------------------------------------------- |
| `/hermes/status` 显示 `agent_available: false` | 检查 Hermes Agent 是否启动、`HERMES_AGENT_URL` 是否正确、`/health` 是否可达 |
| 任务结果中 `mode: "fallback"`                    | Agent 不可用，走了降级路径。检查 Hermes Agent 日志                              |
| Agent 调用 MCP 工具失败                            | 检查 MCP endpoint URL 是否从 Agent 侧可达、端口是否放行                         |
| 任务超时                                           | `_TASK_TIMEOUT=180s`，复杂分析可能超时。检查 Agent 日志是否有卡住             |
| JSON 解析失败                                      | hermes_runtime 有容错逻辑，会尝试从文本中提取 JSON。检查 Agent 返回格式         |
