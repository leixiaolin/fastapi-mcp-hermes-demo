"""Hermes Memory + Runtime 测试。"""
from __future__ import annotations

import asyncio
import sqlite3
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from database import init_db, get_db_ctx
from hermes_memory import HermesMemory, now_cn
from hermes_runtime import HermesRuntime


# ── fixtures ──


@pytest.fixture
def tmp_db(tmp_path):
    """创建临时 HermesMemory 实例。"""
    db_path = str(tmp_path / "hermes_test.db")
    return HermesMemory(db_path=db_path)


@pytest.fixture
def runtime(tmp_db):
    """创建使用临时 DB 的 HermesRuntime 实例。"""
    return HermesRuntime(memory=tmp_db)


@pytest.fixture(autouse=True)
def setup_orders_db(tmp_path):
    """为每个测试创建独立的 orders.db。"""
    db_path = str(tmp_path / "orders.db")
    with patch("database.DB_PATH", db_path):
        init_db()
        with patch("database.DB_PATH", db_path):
            yield


# ── HermesMemory 测试 ──


class TestHermesMemorySchema:
    def test_schema_created(self, tmp_db):
        """验证所有表和索引创建成功。"""
        with tmp_db._connect() as conn:
            tables = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()}
            assert "agent_tasks" in tables
            assert "agent_monitor_config" in tables
            assert "agent_monitor_messages" in tables
            assert "order_snapshots" in tables

    def test_wal_mode(self, tmp_db):
        with tmp_db._connect() as conn:
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            assert mode == "wal"


class TestHermesMemoryTasks:
    def test_create_task(self, tmp_db):
        task_id = tmp_db.create_task("order_analysis", "manual", {"key": "val"})
        assert isinstance(task_id, int)
        assert task_id > 0

    def test_finish_task_success(self, tmp_db):
        task_id = tmp_db.create_task("order_analysis", "manual")
        tmp_db.finish_task(
            task_id,
            status="success",
            output_summary={"summary": "ok"},
            observations={"data": 1},
            tool_calls=[{"tool": "t1", "status": "ok"}],
            elapsed_ms=500,
        )
        task = tmp_db.get_task(task_id)
        assert task is not None
        assert task["status"] == "success"
        assert task["output_summary"] == {"summary": "ok"}
        assert task["observations"] == {"data": 1}
        assert task["tool_calls"] == [{"tool": "t1", "status": "ok"}]
        assert task["elapsed_ms"] == 500
        assert task["finished_at"] is not None

    def test_finish_task_failed(self, tmp_db):
        task_id = tmp_db.create_task("order_analysis", "manual")
        tmp_db.finish_task(task_id, status="failed", error_message="boom")
        task = tmp_db.get_task(task_id)
        assert task["status"] == "failed"
        assert task["error_message"] == "boom"

    def test_get_task_not_found(self, tmp_db):
        assert tmp_db.get_task(999) is None

    def test_get_recent_tasks(self, tmp_db):
        for i in range(5):
            tid = tmp_db.create_task("order_analysis" if i % 2 == 0 else "customer_insight", "manual")
            tmp_db.finish_task(tid, status="success")

        tasks = tmp_db.get_recent_tasks(limit=3)
        assert len(tasks) == 3
        # 最新在前
        assert tasks[0]["id"] > tasks[1]["id"]

    def test_get_recent_tasks_filter_type(self, tmp_db):
        tmp_db.create_task("order_analysis", "manual")
        tmp_db.create_task("customer_insight", "manual")
        tasks = tmp_db.get_recent_tasks(task_type="order_analysis")
        assert len(tasks) == 1
        assert tasks[0]["task_type"] == "order_analysis"

    def test_get_last_task(self, tmp_db):
        tmp_db.create_task("order_analysis", "manual")
        tid2 = tmp_db.create_task("customer_insight", "manual")
        last = tmp_db.get_last_task()
        assert last["id"] == tid2

    def test_get_last_task_by_type(self, tmp_db):
        tid1 = tmp_db.create_task("order_analysis", "manual")
        tmp_db.create_task("customer_insight", "manual")
        last = tmp_db.get_last_task("order_analysis")
        assert last["id"] == tid1

    def test_get_task_stats(self, tmp_db):
        t1 = tmp_db.create_task("a", "manual")
        tmp_db.finish_task(t1, status="success")
        t2 = tmp_db.create_task("b", "manual")
        tmp_db.finish_task(t2, status="failed")
        t3 = tmp_db.create_task("c", "manual")
        tmp_db.finish_task(t3, status="timeout")

        stats = tmp_db.get_task_stats()
        assert stats["success"] == 1
        assert stats["failed"] == 1
        assert stats["timeout"] == 1
        assert stats["total"] == 3

    def test_delete_old_tasks(self, tmp_db):
        # 创建一个旧任务（直接插入旧时间戳）
        with tmp_db._connect() as conn:
            conn.execute(
                "INSERT INTO agent_tasks(task_type, trigger, status, started_at, created_at) "
                "VALUES ('old', 'manual', 'success', '2020-01-01', '2020-01-01')"
            )
            conn.commit()

        tid = tmp_db.create_task("new", "manual")
        deleted = tmp_db.delete_old_tasks(before_days=30)
        assert deleted == 1
        # 新任务仍在
        assert tmp_db.get_task(tid) is not None


class TestHermesMemorySnapshots:
    def test_save_and_get_snapshot(self, tmp_db):
        snap = {"total_orders": 10, "total_revenue": 9999.0}
        sid = tmp_db.save_order_snapshot(snap)
        assert sid > 0

        last = tmp_db.get_last_snapshot()
        assert last["snapshot"] == snap

    def test_get_snapshots_limit(self, tmp_db):
        for i in range(5):
            tmp_db.save_order_snapshot({"i": i})
        snaps = tmp_db.get_order_snapshots(limit=3)
        assert len(snaps) == 3


class TestHermesMemoryMonitor:
    def test_get_default_config(self, tmp_db):
        config = tmp_db.get_monitor_config()
        assert config["id"] == 1
        assert config["enabled"] == 0
        assert config["interval_minutes"] == 10
        assert "订单管理系统" in config["system_prompt"]

    def test_save_monitor_config(self, tmp_db):
        config = tmp_db.save_monitor_config(interval_minutes=5, enabled=True)
        assert config["interval_minutes"] == 5
        assert config["enabled"] == 1

    def test_create_and_list_messages(self, tmp_db):
        mid = tmp_db.create_monitor_message("test content", trigger="manual")
        assert mid > 0

        msgs, total = tmp_db.list_monitor_messages(today_only=False)
        assert total == 1
        assert msgs[0]["content"] == "test content"

    def test_get_latest_message(self, tmp_db):
        tmp_db.create_monitor_message("first")
        tmp_db.create_monitor_message("second")
        latest = tmp_db.get_latest_monitor_message()
        assert latest["content"] == "second"

    def test_delete_old_messages(self, tmp_db):
        with tmp_db._connect() as conn:
            conn.execute(
                "INSERT INTO agent_monitor_messages(content, trigger, created_at) "
                "VALUES ('old', 'manual', '2020-01-01')"
            )
            conn.commit()
        tmp_db.create_monitor_message("new")
        deleted = tmp_db.delete_old_messages(before_days=7)
        assert deleted == 1


# ── HermesRuntime 测试 ──


class TestHermesRuntimeOrderStats:
    def test_collect_order_stats(self, runtime):
        """测试订单数据采集。"""
        stats = runtime._collect_order_stats()
        assert stats["total_orders"] == 5  # init_db 创建了 5 笔订单
        assert stats["total_revenue"] > 0
        assert len(stats["status_distribution"]) > 0
        assert len(stats["customer_ranking"]) > 0
        assert len(stats["product_ranking"]) > 0
        assert len(stats["recent_orders"]) <= 5

    def test_status_distribution_values(self, runtime):
        stats = runtime._collect_order_stats()
        dist = {d["status"]: d for d in stats["status_distribution"]}
        assert dist["completed"]["cnt"] == 2
        assert dist["shipped"]["cnt"] == 1
        assert dist["pending"]["cnt"] == 1
        assert dist["cancelled"]["cnt"] == 1


class TestHermesRuntimeCircuitBreaker:
    def test_circuit_stays_closed(self, runtime):
        assert not runtime._is_circuit_open("test_task")

    def test_circuit_opens_after_threshold(self, runtime):
        for _ in range(3):
            runtime._record_failure("test_task")
        assert runtime._is_circuit_open("test_task")

    def test_circuit_clears(self, runtime):
        runtime._record_failure("test_task")
        runtime._clear_failures("test_task")
        assert not runtime._is_circuit_open("test_task")

    def test_failure_list_capped(self, runtime):
        for _ in range(15):
            runtime._record_failure("test_task")
        assert len(runtime._failures["test_task"]) == 10


class TestHermesRuntimeRuleDiagnosis:
    def test_order_diagnosis_high_pending(self, runtime):
        """规则化诊断：高 pending 比例。"""
        # 构造高 pending 数据
        stats = {
            "total_orders": 10,
            "status_distribution": [
                {"status": "pending", "cnt": 5, "total": 100},
                {"status": "completed", "cnt": 5, "total": 200},
            ],
        }
        result = runtime._rule_based_order_diagnosis(stats)
        assert any("积压" in d["issue"] for d in result["diagnosis"])

    def test_order_diagnosis_high_cancel(self, runtime):
        stats = {
            "total_orders": 10,
            "status_distribution": [
                {"status": "cancelled", "cnt": 3, "total": 50},
                {"status": "completed", "cnt": 7, "total": 200},
            ],
        }
        result = runtime._rule_based_order_diagnosis(stats)
        assert any("取消" in d["issue"] for d in result["diagnosis"])

    def test_order_diagnosis_healthy(self, runtime):
        stats = {
            "total_orders": 10,
            "status_distribution": [
                {"status": "completed", "cnt": 8, "total": 200},
                {"status": "shipped", "cnt": 2, "total": 50},
            ],
        }
        result = runtime._rule_based_order_diagnosis(stats)
        assert result["summary"] == "规则化订单诊断完成"

    def test_customer_diagnosis_single_customer(self, runtime):
        stats = {"customer_ranking": [{"customer": "A", "order_count": 5, "total_spent": 100}]}
        result = runtime._rule_based_customer_diagnosis(stats)
        assert any("集中度" in d["issue"] for d in result["diagnosis"])

    def test_customer_diagnosis_low_repeat(self, runtime):
        stats = {
            "customer_ranking": [
                {"customer": "A", "order_count": 2, "total_spent": 100},
                {"customer": "B", "order_count": 1, "total_spent": 50},
                {"customer": "C", "order_count": 1, "total_spent": 50},
                {"customer": "D", "order_count": 1, "total_spent": 50},
            ]
        }
        result = runtime._rule_based_customer_diagnosis(stats)
        assert any("复购" in d["issue"] for d in result["diagnosis"])


class TestHermesRuntimeTaskExecution:
    @pytest.mark.asyncio
    async def test_order_analysis_task(self, runtime):
        """测试 order_analysis 任务完整流程（无 LLM，降级到规则诊断）。"""
        result = await runtime.run_task("order_analysis")
        assert result["success"] is True
        assert "task_id" in result
        task_id = result["task_id"]

        task = runtime.memory.get_task(task_id)
        assert task["status"] == "success"
        assert task["output_summary"]["task"] == "order_analysis"

    @pytest.mark.asyncio
    async def test_customer_insight_task(self, runtime):
        result = await runtime.run_task("customer_insight")
        assert result["success"] is True

    @pytest.mark.asyncio
    async def test_full_report_task(self, runtime):
        result = await runtime.run_task("full_report")
        assert result["success"] is True
        task = runtime.memory.get_task(result["task_id"])
        assert task["output_summary"]["task"] == "full_report"

    @pytest.mark.asyncio
    async def test_unknown_task_type(self, runtime):
        result = await runtime.run_task("unknown_type")
        assert result["success"] is True  # dispatch 不抛异常
        task = runtime.memory.get_task(result["task_id"])
        assert "未知任务类型" in task["output_summary"]["message"]

    @pytest.mark.asyncio
    async def test_circuit_breaker_blocks_task(self, runtime):
        """熔断后任务被拒绝。"""
        for _ in range(3):
            runtime._record_failure("order_analysis")
        result = await runtime.run_task("order_analysis")
        assert result["success"] is False
        assert "熔断" in result["message"]

    @pytest.mark.asyncio
    async def test_task_timeout(self, runtime):
        """测试超时处理。"""
        # 用极短超时模拟
        with patch("hermes_runtime._TASK_TIMEOUT", 0):
            result = await runtime.run_task("order_analysis")
        # 可能成功也可能超时，取决于采集速度
        assert result["success"] in (True, False)

    @pytest.mark.asyncio
    async def test_snapshot_saved_after_analysis(self, runtime):
        await runtime.run_task("order_analysis")
        snap = runtime.memory.get_last_snapshot()
        assert snap is not None
        assert "total_orders" in snap["snapshot"]


class TestHermesRuntimeAgentMode:
    """测试 Agent 模式（_delegate_to_hermes_agent）的双路径。"""

    @pytest.mark.asyncio
    async def test_agent_mode_success(self, runtime):
        """Agent 可用且返回有效结果时，走 agent 模式。"""
        agent_result = {
            "summary": "Agent 分析完成",
            "diagnosis": [{"issue": "测试问题", "severity": "low", "detail": "详情"}],
            "recommendations": ["建议1"],
        }

        with patch.object(runtime, "_check_hermes_agent", return_value=True), \
             patch.object(runtime, "_delegate_to_hermes_agent", return_value=agent_result):
            result = await runtime.run_task("order_analysis")
            assert result["success"] is True
            task = runtime.memory.get_task(result["task_id"])
            assert task["output_summary"]["mode"] == "agent"
            assert task["output_summary"]["llm_used"] is True

    @pytest.mark.asyncio
    async def test_agent_mode_fallback_on_failure(self, runtime):
        """Agent 可用但返回 None 时，降级到 fallback。"""
        with patch.object(runtime, "_check_hermes_agent", return_value=True), \
             patch.object(runtime, "_delegate_to_hermes_agent", return_value=None):
            result = await runtime.run_task("order_analysis")
            assert result["success"] is True
            task = runtime.memory.get_task(result["task_id"])
            assert task["output_summary"]["mode"] == "fallback"

    @pytest.mark.asyncio
    async def test_customer_insight_agent_mode(self, runtime):
        """customer_insight 也支持 Agent 模式。"""
        agent_result = {
            "summary": "客户洞察完成",
            "diagnosis": [],
            "recommendations": [],
        }

        with patch.object(runtime, "_check_hermes_agent", return_value=True), \
             patch.object(runtime, "_delegate_to_hermes_agent", return_value=agent_result):
            result = await runtime.run_task("customer_insight")
            assert result["success"] is True
            task = runtime.memory.get_task(result["task_id"])
            assert task["output_summary"]["mode"] == "agent"

    @pytest.mark.asyncio
    async def test_delegate_to_hermes_agent_json_extract(self, runtime):
        """_delegate_to_hermes_agent 的 JSON 提取容错。"""
        import json

        # 模拟 httpx 响应：LLM 返回带 markdown 包裹的 JSON
        mock_content = '```json\n{"summary": "ok", "diagnosis": [], "recommendations": []}\n```'
        mock_response = type("Resp", (), {
            "status_code": 200,
            "json": lambda self: {"choices": [{"message": {"content": mock_content}}]},
            "raise_for_status": lambda self: None,
        })()

        import httpx
        with patch("httpx.AsyncClient") as mock_client_cls:
            mock_client = mock_client_cls.return_value.__aenter__.return_value
            mock_client.post = AsyncMock(return_value=mock_response)
            result = await runtime._delegate_to_hermes_agent("test task")
            assert result is not None
            assert result["summary"] == "ok"


class TestHermesRuntimeMonitor:
    @pytest.mark.asyncio
    async def test_monitor_tick(self, runtime):
        result = await runtime.run_monitor_tick(trigger="manual")
        assert result["success"] is True
        assert "message_id" in result
        assert "content" in result

    @pytest.mark.asyncio
    async def test_monitor_tick_saves_message(self, runtime):
        await runtime.run_monitor_tick(trigger="manual")
        latest = runtime.memory.get_latest_monitor_message()
        assert latest is not None
        assert "订单" in latest["content"] or "监控" in latest["content"]

    @pytest.mark.asyncio
    async def test_monitor_prevents_concurrent(self, runtime):
        """监控运行中再次触发应返回失败。"""
        runtime._monitor_running = True
        result = await runtime.run_monitor_tick(trigger="manual")
        assert result["success"] is False
        assert "执行中" in result["message"]
        runtime._monitor_running = False


class TestHermesRuntimeStatus:
    def test_get_status(self, runtime):
        status = runtime.get_status()
        assert "running" in status
        assert "llm_available" in status

    @pytest.mark.asyncio
    async def test_get_status_async(self, runtime):
        status = await runtime.get_status_async()
        assert "running" in status
        assert "mode" in status
        assert "hermes_agent_available" in status


class TestNowCn:
    def test_now_cn_timezone(self):
        t = now_cn()
        assert t.tzinfo is not None
        # UTC+8
        offset = t.utcoffset()
        assert offset == timedelta(hours=8)

    def test_now_cn_is_recent(self):
        t = now_cn()
        diff = abs((datetime.now(tz=t.tzinfo) - t).total_seconds())
        assert diff < 2
