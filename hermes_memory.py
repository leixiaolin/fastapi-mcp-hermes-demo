"""Hermes 记忆层 — agent_tasks / monitor / order_snapshots 持久化。"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any


# 中国标准时间 UTC+8
_CST = timezone(timedelta(hours=8))


def now_cn() -> datetime:
    """返回当前中国标准时间（带时区信息）。"""
    return datetime.now(_CST)


class HermesMemory:
    def __init__(self, db_path: str = "data/hermes.db") -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._ensure_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def _ensure_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS agent_tasks (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_type       TEXT NOT NULL,
                    trigger         TEXT NOT NULL,
                    status          TEXT NOT NULL,
                    input_summary   TEXT,
                    output_summary  TEXT,
                    observations    TEXT,
                    tool_calls      TEXT,
                    error_message   TEXT,
                    started_at      TEXT NOT NULL,
                    finished_at     TEXT,
                    elapsed_ms      INTEGER,
                    created_at      TEXT NOT NULL DEFAULT (datetime('now','localtime'))
                );
                CREATE INDEX IF NOT EXISTS idx_agent_tasks_type ON agent_tasks(task_type);
                CREATE INDEX IF NOT EXISTS idx_agent_tasks_status ON agent_tasks(status);
                CREATE INDEX IF NOT EXISTS idx_agent_tasks_created ON agent_tasks(created_at);

                CREATE TABLE IF NOT EXISTS agent_monitor_config (
                    id                INTEGER PRIMARY KEY CHECK (id = 1),
                    system_prompt     TEXT NOT NULL,
                    interval_minutes  INTEGER NOT NULL DEFAULT 10,
                    enabled           INTEGER NOT NULL DEFAULT 0,
                    updated_at        TEXT NOT NULL DEFAULT (datetime('now','localtime'))
                );

                CREATE TABLE IF NOT EXISTS agent_monitor_messages (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    content     TEXT NOT NULL,
                    trigger     TEXT NOT NULL DEFAULT 'scheduled',
                    created_at  TEXT NOT NULL DEFAULT (datetime('now','localtime'))
                );
                CREATE INDEX IF NOT EXISTS idx_monitor_messages_created ON agent_monitor_messages(created_at);

                CREATE TABLE IF NOT EXISTS order_snapshots (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    snapshot    TEXT NOT NULL,
                    created_at  TEXT NOT NULL DEFAULT (datetime('now','localtime'))
                );
                CREATE INDEX IF NOT EXISTS idx_order_snapshots_created ON order_snapshots(created_at);
                """
            )

    # ── agent_tasks ──

    def create_task(self, task_type: str, trigger: str, input_summary: dict | None = None) -> int:
        ts = now_cn().isoformat()
        with self._connect() as conn:
            cur = conn.execute(
                """INSERT INTO agent_tasks(task_type, trigger, status, input_summary, started_at, created_at)
                   VALUES (?, ?, 'running', ?, ?, ?)""",
                (task_type, trigger, _dumps(input_summary), ts, ts),
            )
            conn.commit()
            return cur.lastrowid  # type: ignore[return-value]

    def finish_task(
        self,
        task_id: int,
        *,
        status: str,
        output_summary: dict | None = None,
        observations: dict | None = None,
        tool_calls: list | None = None,
        error_message: str | None = None,
        elapsed_ms: int | None = None,
    ) -> None:
        ts = now_cn().isoformat()
        with self._connect() as conn:
            conn.execute(
                """UPDATE agent_tasks
                   SET status=?, output_summary=?, observations=?, tool_calls=?,
                       error_message=?, finished_at=?, elapsed_ms=?
                   WHERE id=?""",
                (status, _dumps(output_summary), _dumps(observations), _dumps(tool_calls),
                 error_message, ts, elapsed_ms, task_id),
            )
            conn.commit()

    def get_task(self, task_id: int) -> dict | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
            return _row_to_dict(row) if row else None

    def get_recent_tasks(self, limit: int = 10, task_type: str | None = None) -> list[dict]:
        with self._connect() as conn:
            if task_type:
                rows = conn.execute(
                    "SELECT * FROM agent_tasks WHERE task_type=? ORDER BY id DESC LIMIT ?",
                    (task_type, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM agent_tasks ORDER BY id DESC LIMIT ?", (limit,)
                ).fetchall()
            return [_row_to_dict(r) for r in rows]

    def get_last_task(self, task_type: str | None = None) -> dict | None:
        with self._connect() as conn:
            if task_type:
                row = conn.execute(
                    "SELECT * FROM agent_tasks WHERE task_type=? ORDER BY id DESC LIMIT 1",
                    (task_type,),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM agent_tasks ORDER BY id DESC LIMIT 1"
                ).fetchone()
            return _row_to_dict(row) if row else None

    def get_task_stats(self) -> dict:
        """返回任务统计（按状态分组计数）。"""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT status, COUNT(*) as cnt FROM agent_tasks GROUP BY status"
            ).fetchall()
            stats = {r["status"]: r["cnt"] for r in rows}
            return {
                "success": stats.get("success", 0),
                "failed": stats.get("failed", 0),
                "timeout": stats.get("timeout", 0),
                "running": stats.get("running", 0),
                "total": sum(stats.values()),
            }

    def delete_old_tasks(self, before_days: int = 30) -> int:
        """删除超过 before_days 天的已完成任务，返回删除行数。"""
        cutoff = (now_cn() - timedelta(days=before_days)).isoformat()
        with self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM agent_tasks WHERE status != 'running' AND created_at < ?",
                (cutoff,),
            )
            conn.commit()
            return cur.rowcount

    # ── order_snapshots ──

    def save_order_snapshot(self, snapshot: dict) -> int:
        ts = now_cn().isoformat()
        with self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO order_snapshots(snapshot, created_at) VALUES (?, ?)",
                (_dumps(snapshot), ts),
            )
            conn.commit()
            return cur.lastrowid  # type: ignore[return-value]

    def get_order_snapshots(self, limit: int = 20) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM order_snapshots ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
            return [_row_to_dict(r) for r in rows]

    def get_last_snapshot(self) -> dict | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM order_snapshots ORDER BY id DESC LIMIT 1"
            ).fetchone()
            return _row_to_dict(row) if row else None

    # ── agent_monitor_config ──

    _DEFAULT_MONITOR_PROMPT = """你是订单管理系统的智能监控助手。根据实时订单数据输出简洁的分析报告。

## 格式要求
最多3条分析主线，按重要程度排序。每条格式：

【等级】主线N：标题（一句话概括）

2) 核心发现
- 一句话描述关键发现

3) 建议操作
- 具体建议（最多3条）

4) 风险提示
- 一句话风险预警

## 约束
- 等级用【高】【中】【低】
- 每条主线控制在8行以内，整体不超过40行
- 末尾附「执行摘要」（3行以内）
- 基于真实数据，不要编造数值"""

    def get_monitor_config(self) -> dict:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM agent_monitor_config WHERE id=1").fetchone()
            if row:
                return dict(row)
            return {
                "id": 1,
                "system_prompt": self._DEFAULT_MONITOR_PROMPT,
                "interval_minutes": 10,
                "enabled": 0,
                "updated_at": None,
            }

    def save_monitor_config(
        self,
        system_prompt: str | None = None,
        interval_minutes: int | None = None,
        enabled: bool | None = None,
    ) -> dict:
        current = self.get_monitor_config()
        prompt = system_prompt if system_prompt is not None else current["system_prompt"]
        interval = interval_minutes if interval_minutes is not None else current["interval_minutes"]
        ena = (1 if enabled else 0) if enabled is not None else current["enabled"]
        ts = now_cn().isoformat()
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO agent_monitor_config(id, system_prompt, interval_minutes, enabled, updated_at)
                   VALUES (1, ?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET
                     system_prompt=excluded.system_prompt,
                     interval_minutes=excluded.interval_minutes,
                     enabled=excluded.enabled,
                     updated_at=excluded.updated_at""",
                (prompt, interval, ena, ts),
            )
            conn.commit()
        return self.get_monitor_config()

    # ── agent_monitor_messages ──

    def create_monitor_message(self, content: str, trigger: str = "scheduled") -> int:
        ts = now_cn().isoformat()
        with self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO agent_monitor_messages(content, trigger, created_at) VALUES (?, ?, ?)",
                (content, trigger, ts),
            )
            conn.commit()
            return cur.lastrowid  # type: ignore[return-value]

    def list_monitor_messages(self, limit: int = 50, offset: int = 0, today_only: bool = True) -> tuple[list[dict], int]:
        where = ""
        params: list[Any] = []
        if today_only:
            today = now_cn().date().isoformat()
            where = "WHERE created_at >= ?"
            params.append(today)
        with self._connect() as conn:
            total = conn.execute(f"SELECT COUNT(*) FROM agent_monitor_messages {where}", params).fetchone()[0]
            rows = conn.execute(
                f"SELECT * FROM agent_monitor_messages {where} ORDER BY id DESC LIMIT ? OFFSET ?",
                params + [limit, offset],
            ).fetchall()
            return [dict(r) for r in rows], total

    def get_latest_monitor_message(self) -> dict | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM agent_monitor_messages ORDER BY id DESC LIMIT 1"
            ).fetchone()
            return dict(row) if row else None

    def delete_old_messages(self, before_days: int = 7) -> int:
        """删除超过 before_days 天的监控消息，返回删除行数。"""
        cutoff = (now_cn() - timedelta(days=before_days)).isoformat()
        with self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM agent_monitor_messages WHERE created_at < ?", (cutoff,)
            )
            conn.commit()
            return cur.rowcount


# ── helpers ──

def _dumps(value: Any) -> str | None:
    if value is None:
        return None
    return json.dumps(value, ensure_ascii=False)


def _row_to_dict(row: sqlite3.Row) -> dict:
    d = dict(row)
    for key in ("input_summary", "output_summary", "observations", "tool_calls", "snapshot"):
        if key in d and isinstance(d[key], str):
            try:
                d[key] = json.loads(d[key])
            except Exception:
                pass
    return d
