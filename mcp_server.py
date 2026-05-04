from typing import Optional

from fastmcp import FastMCP

from database import get_db_ctx

# ── FastMCP 服务定义 ──────────────────────────────────────────
mcp = FastMCP("订单查询服务")


@mcp.tool()
def query_order(order_no: str) -> str:
    """根据订单号查询订单详情。order_no: 订单号，如 ORD-001"""
    with get_db_ctx() as conn:
        row = conn.execute(
            "SELECT * FROM orders WHERE order_no = ?", (order_no,)
        ).fetchone()
    if not row:
        return f"未找到订单号 {order_no} 的订单"
    d = dict(row)
    return (
        f"订单号: {d['order_no']}\n"
        f"客户: {d['customer']}\n"
        f"商品: {d['product']}\n"
        f"数量: {d['quantity']}\n"
        f"单价: ¥{d['price']:.2f}\n"
        f"总价: ¥{d['quantity'] * d['price']:.2f}\n"
        f"状态: {d['status']}\n"
        f"创建时间: {d['created_at']}"
    )


@mcp.tool()
def list_orders(
    status: Optional[str] = None,
    customer: Optional[str] = None,
) -> str:
    """列出订单，可按状态或客户名筛选。status: 订单状态(pending/shipped/completed/cancelled)；customer: 客户姓名"""
    with get_db_ctx() as conn:
        sql = "SELECT * FROM orders WHERE 1=1"
        params: list = []
        if status:
            sql += " AND status = ?"
            params.append(status)
        if customer:
            sql += " AND customer = ?"
            params.append(customer)
        sql += " ORDER BY id"
        rows = conn.execute(sql, params).fetchall()
    if not rows:
        return "没有找到匹配的订单"
    lines = []
    for r in rows:
        d = dict(r)
        lines.append(
            f"{d['order_no']} | {d['customer']} | {d['product']} "
            f"x{d['quantity']} | ¥{d['quantity'] * d['price']:.2f} | {d['status']}"
        )
    return "\n".join(lines)


@mcp.tool()
def get_order_stats() -> str:
    """获取订单统计摘要：各状态订单数量与总金额"""
    with get_db_ctx() as conn:
        rows = conn.execute(
            "SELECT status, COUNT(*) as cnt, SUM(quantity * price) as total "
            "FROM orders GROUP BY status"
        ).fetchall()
    if not rows:
        return "暂无订单数据"
    lines = ["状态 | 数量 | 总金额"]
    lines.append("---- | ---- | ------")
    for r in rows:
        d = dict(r)
        lines.append(f"{d['status']} | {d['cnt']} | ¥{d['total']:.2f}")
    return "\n".join(lines)
