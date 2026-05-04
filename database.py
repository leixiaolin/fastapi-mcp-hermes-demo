import sqlite3
from contextlib import contextmanager

DB_PATH = "orders.db"


def get_db():
    """获取数据库连接"""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


@contextmanager
def get_db_ctx():
    """上下文管理器方式的数据库连接"""
    conn = get_db()
    try:
        yield conn
    finally:
        conn.close()


def init_db():
    """初始化数据库 & 插入示例数据"""
    with get_db_ctx() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS orders (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                order_no    TEXT    NOT NULL UNIQUE,
                customer    TEXT    NOT NULL,
                product     TEXT    NOT NULL,
                quantity    INTEGER NOT NULL DEFAULT 1,
                price       REAL    NOT NULL,
                status      TEXT    NOT NULL DEFAULT 'pending',
                created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        count = conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
        if count == 0:
            conn.executemany(
                "INSERT INTO orders (order_no, customer, product, quantity, price, status) VALUES (?,?,?,?,?,?)",
                [
                    ("ORD-001", "张三", "MacBook Pro 16寸", 1, 19999.0, "completed"),
                    ("ORD-002", "李四", "iPhone 16 Pro", 2, 8999.0, "shipped"),
                    ("ORD-003", "王五", "AirPods Pro", 3, 1899.0, "pending"),
                    ("ORD-004", "赵六", "iPad Air", 1, 4799.0, "completed"),
                    ("ORD-005", "张三", "Apple Watch Ultra", 1, 6499.0, "cancelled"),
                ],
            )
            conn.commit()
