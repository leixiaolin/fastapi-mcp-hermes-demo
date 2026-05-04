# 订单后台查询 Demo

基于 FastAPI + FastMCP + SQLite 的最小订单查询服务，同时提供 REST API 和 MCP 服务。

## 项目结构

```
fastapi-mcp-demo/
├── main.py          # FastAPI 应用、REST 接口、启动入口
├── mcp_server.py    # FastMCP 工具定义
├── database.py      # SQLite 连接、建表、示例数据
├── requirements.txt # Python 依赖
└── venv/            # 虚拟环境（需自行创建）
```

## 快速开始

### 1. 创建虚拟环境 & 安装依赖

```bash
python -m venv venv

# Windows
venv\Scripts\activate

# Linux / macOS
source venv/bin/activate

pip install -r requirements.txt
```

### 2. 启动服务

```bash
python main.py
```

首次启动会自动创建 `orders.db` 并插入 5 条示例订单。

服务启动后：

| 服务 | 地址 |
|------|------|
| REST API | http://127.0.0.1:8000 |
| API 文档 (Swagger) | http://127.0.0.1:8000/docs |
| MCP 端点 | http://127.0.0.1:8000/mcp-server/mcp |

## REST API 测试

**列出所有订单**

```bash
curl http://127.0.0.1:8000/orders
```

**按状态筛选**

```bash
curl "http://127.0.0.1:8000/orders?status=completed"
```

**按客户筛选**

```bash
curl "http://127.0.0.1:8000/orders?customer=张三"
```

**查询单个订单**

```bash
curl http://127.0.0.1:8000/orders/ORD-001
```

也可以直接浏览器打开 http://127.0.0.1:8000/docs 使用 Swagger UI 交互测试。

## MCP 服务测试

MCP 端点采用 Streamable HTTP 协议，需要通过 MCP 客户端连接。以下为手动测试流程。

> **注意**：以下 curl 命令为单行格式，兼容 Windows cmd / PowerShell / Git Bash。

### 1. 初始化会话（获取 Session ID）

```bash
curl -i -X POST http://127.0.0.1:8000/mcp-server/mcp -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" -d "{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"initialize\",\"params\":{\"protocolVersion\":\"2025-03-26\",\"capabilities\":{},\"clientInfo\":{\"name\":\"test\",\"version\":\"1.0\"}}}"
```

响应头中的 `mcp-session-id` 即为后续请求所需的 Session ID。

### 2. 列出可用工具

```bash
curl -X POST http://127.0.0.1:8000/mcp-server/mcp -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" -H "mcp-session-id: <你的SessionID>" -d "{\"jsonrpc\":\"2.0\",\"id\":2,\"method\":\"tools/list\",\"params\":{}}"
```

### 3. 调用工具

**查询订单详情**

```bash
curl -X POST http://127.0.0.1:8000/mcp-server/mcp -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" -H "mcp-session-id: <你的SessionID>" -d "{\"jsonrpc\":\"2.0\",\"id\":3,\"method\":\"tools/call\",\"params\":{\"name\":\"query_order\",\"arguments\":{\"order_no\":\"ORD-001\"}}}"
```

**按条件筛选订单**

```bash
curl -X POST http://127.0.0.1:8000/mcp-server/mcp -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" -H "mcp-session-id: <你的SessionID>" -d "{\"jsonrpc\":\"2.0\",\"id\":4,\"method\":\"tools/call\",\"params\":{\"name\":\"list_orders\",\"arguments\":{\"status\":\"completed\"}}}"
```

**获取订单统计**

```bash
curl -X POST http://127.0.0.1:8000/mcp-server/mcp -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" -H "mcp-session-id: <你的SessionID>" -d "{\"jsonrpc\":\"2.0\",\"id\":5,\"method\":\"tools/call\",\"params\":{\"name\":\"get_order_stats\",\"arguments\":{}}}"
```

## MCP 工具列表

| 工具名 | 说明 | 参数 |
|--------|------|------|
| `query_order` | 按订单号查询详情 | `order_no` (必填) |
| `list_orders` | 列出订单，支持筛选 | `status` (可选), `customer` (可选) |
| `get_order_stats` | 各状态订单数量与金额统计 | 无 |

## 在 Claude Code / Cursor 中使用

将以下配置添加到 MCP 客户端的配置文件中：

```json
{
  "mcpServers": {
    "order-query": {
      "url": "http://127.0.0.1:8000/mcp-server/mcp",
      "transport": "streamable-http"
    }
  }
}
```

配置完成后，即可在对话中让 LLM 直接调用订单查询工具。

## 示例数据

| 订单号 | 客户 | 商品 | 数量 | 单价 | 状态 |
|--------|------|------|------|------|------|
| ORD-001 | 张三 | MacBook Pro 16寸 | 1 | 19999 | completed |
| ORD-002 | 李四 | iPhone 16 Pro | 2 | 8999 | shipped |
| ORD-003 | 王五 | AirPods Pro | 3 | 1899 | pending |
| ORD-004 | 赵六 | iPad Air | 1 | 4799 | completed |
| ORD-005 | 张三 | Apple Watch Ultra | 1 | 6499 | cancelled |
