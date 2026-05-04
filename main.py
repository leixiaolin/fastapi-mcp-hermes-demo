from typing import Optional

from fastapi import FastAPI, Query
from fastapi.responses import JSONResponse

from database import get_db_ctx, init_db
from mcp_server import mcp
from hermes_memory import HermesMemory
from hermes_runtime import HermesRuntime

# ── FastAPI 应用 ─────────────────────────────────────────────
# 获取 MCP 的 ASGI app，并将其 lifespan 传递给 FastAPI 以初始化 task group
mcp_app = mcp.http_app()
app = FastAPI(title="订单后台查询 Demo", version="1.0.0", lifespan=mcp_app.lifespan)

# Hermes 实例
_hermes_memory = HermesMemory()
_hermes_runtime = HermesRuntime(_hermes_memory)


# ── 订单 REST 接口 ──

@app.get("/orders")
def api_list_orders(
    status: Optional[str] = Query(None),
    customer: Optional[str] = Query(None),
):
    with get_db_ctx() as conn:
        sql = "SELECT * FROM orders WHERE 1=1"
        params: list = []
        if status:
            sql += " AND status = ?"
            params.append(status)
        if customer:
            sql += " AND customer = ?"
            params.append(customer)
        rows = conn.execute(sql, params).fetchall()
    return JSONResponse(content=[dict(r) for r in rows])


@app.get("/orders/{order_no}")
def api_get_order(order_no: str):
    with get_db_ctx() as conn:
        row = conn.execute(
            "SELECT * FROM orders WHERE order_no = ?", (order_no,)
        ).fetchone()
    if not row:
        return JSONResponse(content={"error": f"订单 {order_no} 不存在"})
    return JSONResponse(content=dict(row))


# ── Hermes API ──

@app.post("/hermes/tasks")
async def api_run_task(body: dict):
    """触发 Hermes 任务。body: {"task_type": "order_analysis|customer_insight|full_report"}"""
    task_type = body.get("task_type", "order_analysis")
    if task_type not in ("order_analysis", "customer_insight", "full_report"):
        return JSONResponse(status_code=400, content={"error": f"不支持的任务类型: {task_type}"})
    result = await _hermes_runtime.run_task(task_type, trigger=body.get("trigger", "manual"))
    return JSONResponse(content=result)


@app.get("/hermes/tasks")
def api_list_tasks(
    limit: int = Query(20, ge=1, le=100),
    task_type: Optional[str] = Query(None),
):
    tasks = _hermes_memory.get_recent_tasks(limit=limit, task_type=task_type)
    return JSONResponse(content=tasks)


@app.get("/hermes/tasks/{task_id}")
def api_get_task(task_id: int):
    task = _hermes_memory.get_task(task_id)
    if not task:
        return JSONResponse(status_code=404, content={"error": f"任务 {task_id} 不存在"})
    return JSONResponse(content=task)


@app.get("/hermes/tasks-stats")
def api_task_stats():
    return JSONResponse(content=_hermes_memory.get_task_stats())


@app.get("/hermes/status")
async def api_hermes_status():
    return JSONResponse(content=await _hermes_runtime.get_status_async())


@app.get("/hermes/monitor/messages")
def api_monitor_messages(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    today_only: bool = Query(True),
):
    messages, total = _hermes_memory.list_monitor_messages(limit=limit, offset=offset, today_only=today_only)
    return JSONResponse(content={"messages": messages, "total": total})


@app.post("/hermes/monitor/tick")
async def api_monitor_tick():
    result = await _hermes_runtime.run_monitor_tick(trigger="manual")
    return JSONResponse(content=result)


@app.get("/hermes/monitor/config")
def api_get_monitor_config():
    return JSONResponse(content=_hermes_memory.get_monitor_config())


@app.put("/hermes/monitor/config")
def api_update_monitor_config(body: dict):
    config = _hermes_memory.save_monitor_config(
        system_prompt=body.get("system_prompt"),
        interval_minutes=body.get("interval_minutes"),
        enabled=body.get("enabled"),
    )
    return JSONResponse(content=config)


@app.get("/hermes/snapshots")
def api_order_snapshots(limit: int = Query(20, ge=1, le=100)):
    return JSONResponse(content=_hermes_memory.get_order_snapshots(limit=limit))


# 将 MCP 服务挂载到 FastAPI
app.mount("/mcp-server", mcp_app)


# ── 启动入口 ─────────────────────────────────────────────────
if __name__ == "__main__":
    init_db()
    import uvicorn

    print("Order Query Service  http://127.0.0.1:8000")
    print("API Docs             http://127.0.0.1:8000/docs")
    print("MCP Endpoint         http://127.0.0.1:8000/mcp-server/mcp")
    uvicorn.run(app, host="0.0.0.0", port=8000)
