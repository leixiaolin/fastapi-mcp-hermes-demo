"""Hermes 运行时 — 订单分析 Agent 调度、LLM 调用、监控任务。

本模块实现了一个双模式的订单智能分析框架：

1. Agent 模式（优先）：当 Hermes Agent 服务可用时，通过 HTTP 接口发送任务描述，
   让 Agent 自主调用 MCP 工具（query_order / list_orders / get_order_stats 等）
   采集数据并完成分析。Agent 拥有领域知识和历史经验，能自主决策。

2. Fallback 降级模式：Agent 不可用时，由本模块内部采集 orders.db 数据，
   构造 prompt 调用 OpenAI 兼容 LLM API 进行分析。
   若 LLM 也不可用，则使用规则化诊断作为最终兜底。

架构概览：
    HermesRuntime（核心调度器）
    ├── 任务调度层：run_task → _dispatch → 具体任务方法
    │   ├── order_analysis（订单数据分析）
    │   ├── customer_insight（客户行为洞察）
    │   └── full_report（综合报告 = 订单分析 + 客户洞察）
    ├── 熔断器：防止连续失败的任务耗尽资源
    ├── 并发控制：Semaphore 限制同时运行的任务数
    ├── Agent 委托层：_delegate_to_hermes_agent
    ├── LLM 调用层：_call_llm（Fallback） / _call_monitor_llm（监控）
    ├── 智能监控：run_monitor_tick（定时采集 + 分析 + 存储消息）
    └── 后台调度循环：hermes_scheduler_loop / monitor_loop

依赖：
    - hermes_memory.HermesMemory：任务记录、监控配置、订单快照持久化
    - database.get_db_ctx：orders.db 数据库连接
"""
from __future__ import annotations

import asyncio
import os
import time
import traceback
from typing import Any

from hermes_memory import HermesMemory, now_cn
from database import get_db_ctx


# ── 全局常量 ──

# Agent 模式超时时间（秒），Agent 需要自主调用多个工具，给更长超时
_TASK_TIMEOUT = 180
# 最大并发任务数，防止资源耗尽
_MAX_CONCURRENT = 2
# 熔断触发阈值：连续失败 N 次后开启熔断
_CIRCUIT_BREAKER_THRESHOLD = 3
# 熔断冷却时间（秒）：开启后多久自动恢复
_CIRCUIT_BREAKER_COOLDOWN = 3600


class HermesRuntime:
    """Hermes 运行时核心类，负责任务调度、数据采集、LLM 调用和智能监控。

    典型用法：
        memory = HermesMemory()
        runtime = HermesRuntime(memory)
        result = await runtime.run_task("order_analysis", trigger="manual")
    """

    def __init__(self, memory: HermesMemory | None = None) -> None:
        """
        Args:
            memory: HermesMemory 实例，用于持久化任务记录和监控配置。
                    为 None 时自动创建默认实例（data/hermes.db）。
        """
        self.memory = memory or HermesMemory()
        # 异步信号量，控制同时运行的最大任务数
        self._sem = asyncio.Semaphore(_MAX_CONCURRENT)
        # 熔断器状态：{task_type: [失败时间戳列表]}
        self._failures: dict[str, list[float]] = {}
        # 当前是否有任务正在运行
        self._running = False

    # ── 数据采集工具 ──

    def _collect_order_stats(self) -> dict:
        """从 orders.db 采集订单统计数据，作为分析和监控的基础数据源。

        采集维度包括：
        - status_distribution: 按订单状态（pending/shipped/completed/cancelled）统计数量和金额
        - customer_ranking: 按客户分组统计订单数和消费总额，降序排列
        - product_ranking: 按商品分组统计订单数、销量和营收，降序排列
        - total_orders / total_revenue: 全局汇总
        - recent_orders: 最近 5 笔订单的基本信息

        Returns:
            包含上述所有维度的统计字典。
        """
        with get_db_ctx() as conn:
            # 各状态数量与金额
            status_rows = conn.execute(
                "SELECT status, COUNT(*) as cnt, COALESCE(SUM(quantity * price), 0) as total "
                "FROM orders GROUP BY status"
            ).fetchall()

            # 客户消费排名
            customer_rows = conn.execute(
                "SELECT customer, COUNT(*) as order_count, "
                "COALESCE(SUM(quantity * price), 0) as total_spent "
                "FROM orders GROUP BY customer ORDER BY total_spent DESC"
            ).fetchall()

            # 商品销量排名
            product_rows = conn.execute(
                "SELECT product, COUNT(*) as order_count, "
                "COALESCE(SUM(quantity), 0) as total_qty, "
                "COALESCE(SUM(quantity * price), 0) as revenue "
                "FROM orders GROUP BY product ORDER BY revenue DESC"
            ).fetchall()

            # 总览：全表订单数和总金额
            total_row = conn.execute(
                "SELECT COUNT(*) as total_orders, COALESCE(SUM(quantity * price), 0) as total_revenue "
                "FROM orders"
            ).fetchone()

            # 最近订单：取最新 5 笔用于趋势感知
            recent_rows = conn.execute(
                "SELECT order_no, customer, product, status, created_at "
                "FROM orders ORDER BY id DESC LIMIT 5"
            ).fetchall()

        return {
            "status_distribution": [dict(r) for r in status_rows],
            "customer_ranking": [dict(r) for r in customer_rows],
            "product_ranking": [dict(r) for r in product_rows],
            "total_orders": total_row["total_orders"],
            "total_revenue": round(total_row["total_revenue"], 2),
            "recent_orders": [dict(r) for r in recent_rows],
        }

    # ── 熔断检查 ──
    # 熔断器模式：当某个任务类型连续失败超过阈值时，暂时拒绝该类型的新任务，
    # 避免在下游服务故障时持续消耗资源。冷却期过后自动恢复。

    def _is_circuit_open(self, task_type: str) -> bool:
        """检查指定任务类型的熔断器是否已开启（即是否应拒绝新任务）。

        判定逻辑：失败次数 >= 阈值 且 最近一次失败距今 < 冷却时间。

        Args:
            task_type: 任务类型标识，如 "order_analysis"。

        Returns:
            True 表示熔断已开启，应拒绝该任务；False 表示允许执行。
        """
        failures = self._failures.get(task_type, [])
        if len(failures) < _CIRCUIT_BREAKER_THRESHOLD:
            return False
        return (time.time() - failures[-1]) < _CIRCUIT_BREAKER_COOLDOWN

    def _record_failure(self, task_type: str) -> None:
        """记录一次任务失败。保留最近 10 次失败时间戳，防止内存无限增长。"""
        self._failures.setdefault(task_type, [])
        self._failures[task_type].append(time.time())
        if len(self._failures[task_type]) > 10:
            self._failures[task_type] = self._failures[task_type][-10:]

    def _clear_failures(self, task_type: str) -> None:
        """任务成功后清除该类型的失败记录，重置熔断状态。"""
        self._failures.pop(task_type, None)

    # ── 核心调度 ──
    # 任务执行的主入口：熔断检查 → 并发控制 → 创建记录 → 分发执行 → 记录结果

    async def run_task(self, task_type: str, trigger: str = "manual", params: dict | None = None) -> dict:
        """执行一个 Hermes 任务（核心入口方法）。

        执行流程：
        1. 熔断检查：若该类型任务处于熔断状态，直接返回拒绝
        2. 获取信号量：等待并发槽位可用（最多 _MAX_CONCURRENT 个并行）
        3. 创建任务记录：在 HermesMemory 中写入 status=running 的记录
        4. 分发执行：调用 _dispatch 路由到具体的任务处理方法
        5. 记录结果：成功/超时/失败均更新任务记录和熔断状态

        Args:
            task_type: 任务类型，支持 "order_analysis" / "customer_insight" / "full_report"
            trigger: 触发来源，"manual"（手动）/ "scheduled"（定时）
            params: 可选的任务参数，传递给具体任务方法

        Returns:
            {"success": bool, "task_id": int, ...} 包含执行结果和任务 ID
        """
        # 1. 熔断检查
        if self._is_circuit_open(task_type):
            return {"success": False, "message": f"任务 {task_type} 处于熔断状态，请稍后重试"}

        # 2. 并发控制 + 执行
        async with self._sem:
            self._running = True
            task_id = self.memory.create_task(task_type, trigger, params)
            t0 = time.time()
            tool_calls: list[dict] = []  # 记录本次任务调用了哪些工具/步骤

            try:
                # 3. 分发执行，带超时保护
                result = await asyncio.wait_for(
                    self._dispatch(task_type, task_id, tool_calls, params or {}),
                    timeout=_TASK_TIMEOUT,
                )
                elapsed = int((time.time() - t0) * 1000)
                self.memory.finish_task(
                    task_id,
                    status="success",
                    output_summary=result.get("summary"),
                    observations=result.get("observations"),
                    tool_calls=tool_calls,
                    elapsed_ms=elapsed,
                )
                # 成功后清除该类型的失败记录
                self._clear_failures(task_type)
                return {"success": True, "task_id": task_id, **result}

            except asyncio.TimeoutError:
                # 超时：记录并累加失败计数
                elapsed = int((time.time() - t0) * 1000)
                self.memory.finish_task(task_id, status="timeout", error_message="任务超时", elapsed_ms=elapsed)
                self._record_failure(task_type)
                return {"success": False, "task_id": task_id, "message": "任务超时"}

            except Exception as exc:
                # 异常：记录错误详情并累加失败计数
                elapsed = int((time.time() - t0) * 1000)
                self.memory.finish_task(
                    task_id, status="failed", error_message=str(exc), elapsed_ms=elapsed
                )
                self._record_failure(task_type)
                print(f"[hermes] task {task_type} failed: {exc}\n{traceback.format_exc()}")
                return {"success": False, "task_id": task_id, "message": str(exc)}

            finally:
                self._running = False

    async def _dispatch(self, task_type: str, task_id: int, tool_calls: list, params: dict) -> dict:
        """任务路由器：根据 task_type 分发到对应的处理方法。

        Args:
            task_type: 任务类型标识
            task_id: 任务记录 ID（传给具体方法用于日志关联）
            tool_calls: 工具调用记录列表（具体方法会向其追加记录）
            params: 任务参数（预留扩展用）

        Returns:
            {"summary": dict, "observations": dict} 标准化的任务结果
        """
        if task_type == "order_analysis":
            return await self._do_order_analysis(task_id, tool_calls)
        if task_type == "customer_insight":
            return await self._do_customer_insight(task_id, tool_calls)
        if task_type == "full_report":
            return await self._do_full_report(task_id, tool_calls)
        return {"summary": {"message": f"未知任务类型: {task_type}"}, "observations": {}}

    async def _delegate_to_hermes_agent(self, task_description: str) -> dict | None:
        """向 Hermes Agent 发送任务描述，让其自主调用 MCP 工具进行诊断（Agent 模式核心方法）。

        工作原理：
        1. 构造 OpenAI 兼容的 chat/completions 请求
        2. system prompt 使用 _AGENT_SYSTEM_PROMPT（告诉 Agent 它的角色和约束）
        3. user message 包含具体的任务描述（要分析什么、输出什么格式）
        4. Agent 收到请求后，会自主决定调用哪些 MCP 工具、采集什么数据
        5. 最终返回结构化 JSON 结果

        JSON 解析容错：
        - 优先尝试直接 JSON 解析
        - 失败后从返回文本中提取第一个 {...} 块再解析（应对 markdown 包裹等情况）

        Args:
            task_description: 自然语言任务描述，包含数据采集要求和输出格式说明。

        Returns:
            解析后的 dict（Agent 的分析结果），或 None（请求失败/解析失败时）。
        """
        import httpx
        import json as _json

        # 使用 API_SERVER_KEY 而非 OPENAI_API_KEY（Agent 有独立的认证体系）
        api_key = os.environ.get("API_SERVER_KEY", "")
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        payload = {
            "model": "hermes-agent",
            "messages": [
                {"role": "system", "content": self._AGENT_SYSTEM_PROMPT},
                {"role": "user", "content": task_description},
            ],
            "temperature": 0.3,  # 低温度保证输出稳定性和 JSON 格式
        }

        try:
            async with httpx.AsyncClient(timeout=150) as client:
                resp = await client.post(
                    f"{self._HERMES_AGENT_BASE}/chat/completions",
                    headers=headers,
                    json=payload,
                )
                resp.raise_for_status()
                data = resp.json()
                content = data["choices"][0]["message"]["content"]
                return _json.loads(content)
        except _json.JSONDecodeError:
            # 容错：Agent 可能返回带 markdown 包裹的 JSON，提取其中 {...} 部分
            try:
                raw = data["choices"][0]["message"]["content"]
                start = raw.find("{")
                end = raw.rfind("}") + 1
                if start >= 0 and end > start:
                    return _json.loads(raw[start:end])
            except Exception:
                pass
            return None
        except Exception as e:
            print(f"[hermes] agent delegation failed: {e}")
            return None

    # ── order_analysis 订单分析 ──
    # 双模式架构：Agent 可用时走 Agent 自主分析，否则走内部采集 + LLM/规则化诊断

    async def _do_order_analysis(self, task_id: int, tool_calls: list) -> dict:
        """订单分析入口：检测 Agent 可用性 → 选择 Agent 或 Fallback 模式。

        Args:
            task_id: 任务记录 ID
            tool_calls: 工具调用记录列表（会传递给子方法追加记录）

        Returns:
            {"summary": {"task", "mode", "llm_used", "message"}, "observations": {...}}
        """
        hermes_available = await self._check_hermes_agent()

        if hermes_available:
            return await self._do_order_analysis_agent(task_id, tool_calls)
        return await self._do_order_analysis_fallback(task_id, tool_calls)

    async def _do_order_analysis_agent(self, task_id: int, tool_calls: list) -> dict:
        """Agent 模式：将订单分析任务委托给 Hermes Agent。

        流程：
        1. 构造包含数据采集指引和输出格式要求的任务描述
        2. 调用 _delegate_to_hermes_agent 发送给 Agent
        3. Agent 成功返回 → 包装结果（mode="agent"）
        4. Agent 返回 None → 降级到 _do_order_analysis_fallback
        """
        task_description = f"""## 任务：订单数据分析

                            请完成以下工作：

                            1. **数据采集**：调用 query_order / list_orders / get_order_stats 等 MCP 工具获取订单数据

                            2. **诊断分析**：
                            - 评估订单状态分布是否健康（pending 积压、cancelled 比例等）
                            - 分析商品销售趋势和客户消费行为
                            - 识别异常模式

                            3. **产出建议**：
                            - 如果发现问题，给出运营优化建议
                            - 仅返回诊断结论与建议

                            4. **返回总结**：输出以下 JSON 格式
                            ```json
                            {{
                            "summary": "一句话总结",
                            "diagnosis": [
                                {{"issue": "问题描述", "severity": "low/medium/high", "detail": "详细说明"}}
                            ],
                            "recommendations": ["建议 1", "建议 2"]
                            }}
                            ```

                            当前时间：{now_cn().isoformat()}
                            """
        tool_calls.append({"tool": "hermes_agent_delegate", "status": "started"})
        result = await self._delegate_to_hermes_agent(task_description)
        tool_calls.append({"tool": "hermes_agent_delegate", "status": "ok" if result else "failed"})

        if result:
            return {
                "summary": {
                    "task": "order_analysis",
                    "mode": "agent",
                    "llm_used": True,
                    "message": result.get("summary", "Agent 模式订单分析完成"),
                },
                "observations": {
                    "diagnosis": result.get("diagnosis", []),
                    "recommendations": result.get("recommendations", []),
                },
            }

        # Agent 失败，降级到 Fallback
        print("[hermes] agent delegation failed, falling back to legacy mode")
        return await self._do_order_analysis_fallback(task_id, tool_calls)

    async def _do_order_analysis_fallback(self, task_id: int, tool_calls: list) -> dict:
        """降级模式：内部采集 orders.db 数据 → 构造 prompt → 调 LLM → 规则化兜底。

        流程：
        1. 调用 _collect_order_stats 采集数据
        2. 保存快照到 HermesMemory（用于历史趋势对比）
        3. 构造包含真实数据的 prompt，调用 _call_llm
        4. LLM 不可用时，使用 _rule_based_order_diagnosis 规则化诊断

        Returns:
            mode="fallback" 的标准结果字典
        """
        # 步骤 1：采集数据
        tool_calls.append({"tool": "collect_order_stats", "status": "started"})
        try:
            stats = self._collect_order_stats()
            tool_calls.append({"tool": "collect_order_stats", "status": "ok"})
        except Exception as e:
            tool_calls.append({"tool": "collect_order_stats", "status": "error", "error": str(e)})
            return {
                "summary": {"task": "order_analysis", "message": f"数据采集失败: {e}"},
                "observations": {},
            }

        # 步骤 2：保存快照
        self.memory.save_order_snapshot(stats)
        tool_calls.append({"tool": "save_snapshot", "status": "ok"})

        # 步骤 3：构造 prompt 调 LLM
        user_prompt = f"""## 任务：订单数据分析

                        ### 订单总览
                        - 总订单数: {stats['total_orders']}
                        - 总收入: ¥{stats['total_revenue']:.2f}

                        ### 各状态分布
                        {_safe_json_str(stats['status_distribution'])}

                        ### 商品销量排名
                        {_safe_json_str(stats['product_ranking'])}

                        ### 最近5笔订单
                        {_safe_json_str(stats['recent_orders'])}

                        ### 请你完成：
                        1. 评估订单状态分布是否健康（pending 积压、cancelled 比例等）
                        2. 分析商品销售趋势
                        3. 给出运营建议

                        ### 输出 JSON 格式：
                        {{
                        "summary": "一句话总结",
                        "diagnosis": [
                            {{
                            "issue": "问题描述",
                            "severity": "low/medium/high",
                            "detail": "详细说明"
                            }}
                        ],
                        "recommendations": ["建议1", "建议2"]
                        }}"""

        llm_result = await self._call_llm(self._FALLBACK_SYSTEM_PROMPT, user_prompt)
        tool_calls.append({"tool": "llm_order_analysis", "status": "ok" if llm_result else "skipped"})

        # 步骤 4：LLM 不可用时使用规则化诊断
        if not llm_result:
            llm_result = self._rule_based_order_diagnosis(stats)

        return {
            "summary": {
                "task": "order_analysis",
                "mode": "fallback",
                "llm_used": llm_result is not None,
                "message": (llm_result or {}).get("summary", "订单分析完成"),
            },
            "observations": {
                **stats,
                "diagnosis": (llm_result or {}).get("diagnosis", []),
                "recommendations": (llm_result or {}).get("recommendations", []),
            },
        }

    # ── customer_insight 客户洞察 ──
    # 与 order_analysis 结构相同，聚焦客户维度分析

    async def _do_customer_insight(self, task_id: int, tool_calls: list) -> dict:
        """客户洞察入口：检测 Agent 可用性 → 选择 Agent 或 Fallback 模式。

        Args:
            task_id: 任务记录 ID
            tool_calls: 工具调用记录列表

        Returns:
            {"summary": {"task", "mode", "llm_used", "message"}, "observations": {...}}
        """
        hermes_available = await self._check_hermes_agent()

        if hermes_available:
            return await self._do_customer_insight_agent(task_id, tool_calls)
        return await self._do_customer_insight_fallback(task_id, tool_calls)

    async def _do_customer_insight_agent(self, task_id: int, tool_calls: list) -> dict:
        """Agent 模式：将客户洞察任务委托给 Hermes Agent。

        流程同 _do_order_analysis_agent，任务描述聚焦客户维度：
        客户消费行为、高价值客户识别、集中度风险、复购率分析。
        """
        task_description = f"""## 任务：客户行为洞察

                    请完成以下工作：

                    1. **数据采集**：调用 list_orders / get_order_stats 等 MCP 工具获取订单和客户数据

                    2. **诊断分析**：
                    - 分析客户消费行为（客单价、复购率、偏好品类）
                    - 识别高价值客户和潜在流失客户
                    - 检查客户集中度风险

                    3. **产出建议**：
                    - 如果发现客户运营问题，给出优化建议
                    - 仅返回诊断结论与建议

                    4. **返回总结**：输出以下 JSON 格式
                    ```json
                    {{
                    "summary": "一句话总结",
                    "diagnosis": [
                        {{"issue": "问题描述", "severity": "low/medium/high", "detail": "详细说明"}}
                    ],
                    "recommendations": ["建议 1", "建议 2"]
                    }}
                    ```

                    当前时间：{now_cn().isoformat()}
                    """
        tool_calls.append({"tool": "hermes_agent_delegate", "status": "started"})
        result = await self._delegate_to_hermes_agent(task_description)
        tool_calls.append({"tool": "hermes_agent_delegate", "status": "ok" if result else "failed"})

        if result:
            return {
                "summary": {
                    "task": "customer_insight",
                    "mode": "agent",
                    "llm_used": True,
                    "message": result.get("summary", "Agent 模式客户洞察完成"),
                },
                "observations": {
                    "diagnosis": result.get("diagnosis", []),
                    "recommendations": result.get("recommendations", []),
                },
            }

        print("[hermes] agent delegation failed, falling back to legacy mode")
        return await self._do_customer_insight_fallback(task_id, tool_calls)

    async def _do_customer_insight_fallback(self, task_id: int, tool_calls: list) -> dict:
        """降级模式：内部采集数据 → 调 LLM → 规则化诊断（客户维度）。

        与 _do_order_analysis_fallback 类似，但 prompt 和规则化诊断
        聚焦于客户行为分析（客单价、复购率、集中度）。
        """
        tool_calls.append({"tool": "collect_order_stats", "status": "started"})
        try:
            stats = self._collect_order_stats()
            tool_calls.append({"tool": "collect_order_stats", "status": "ok"})
        except Exception as e:
            tool_calls.append({"tool": "collect_order_stats", "status": "error", "error": str(e)})
            return {
                "summary": {"task": "customer_insight", "message": f"数据采集失败: {e}"},
                "observations": {},
            }

        user_prompt = f"""## 任务：客户行为洞察

                        ### 客户消费排名
                        {_safe_json_str(stats['customer_ranking'])}

                        ### 商品偏好
                        {_safe_json_str(stats['product_ranking'])}

                        ### 订单总览
                        - 总客户数: {len(stats['customer_ranking'])}
                        - 总订单数: {stats['total_orders']}
                        - 总收入: ¥{stats['total_revenue']:.2f}

                        ### 请你完成：
                        1. 分析客户消费行为（客单价、复购率、偏好品类）
                        2. 识别高价值客户和潜在流失客户
                        3. 给出客户运营建议

                        ### 输出 JSON 格式：
                        {{
                        "summary": "一句话总结",
                        "diagnosis": [
                            {{
                            "issue": "问题描述",
                            "severity": "low/medium/high",
                            "detail": "详细说明"
                            }}
                        ],
                        "recommendations": ["建议1", "建议2"]
                        }}"""

        llm_result = await self._call_llm(self._FALLBACK_SYSTEM_PROMPT, user_prompt)
        tool_calls.append({"tool": "llm_customer_insight", "status": "ok" if llm_result else "skipped"})

        # LLM 不可用时使用规则化客户诊断
        result_data = llm_result or self._rule_based_customer_diagnosis(stats)

        return {
            "summary": {
                "task": "customer_insight",
                "mode": "fallback",
                "llm_used": llm_result is not None,
                "message": result_data.get("summary", "客户洞察完成"),
            },
            "observations": {
                **stats,
                "diagnosis": result_data.get("diagnosis", []),
                "recommendations": result_data.get("recommendations", []),
            },
        }

    # ── full_report 综合报告 ──

    async def _do_full_report(self, task_id: int, tool_calls: list) -> dict:
        """综合报告：依次执行订单分析 + 客户洞察，合并结果。

        注意：两次分析共享同一个 tool_calls 列表，因此可以追踪完整的工具调用链。
        """
        order = await self._do_order_analysis(task_id, tool_calls)
        customer = await self._do_customer_insight(task_id, tool_calls)
        return {
            "summary": {
                "task": "full_report",
                "message": "综合报告完成",
                "order_analysis": order["summary"],
                "customer_insight": customer["summary"],
            },
            "observations": {
                "order": order.get("observations", {}),
                "customer": customer.get("observations", {}),
            },
        }

    # ── 规则化诊断（无 LLM 时使用的兜底逻辑）──
    # 基于固定阈值生成诊断结果，确保即使没有任何 LLM 可用也能产出有价值的分析。

    def _rule_based_order_diagnosis(self, stats: dict) -> dict:
        """基于规则的订单状态诊断（LLM 不可用时的兜底方案）。

        检查项：
        - 待处理订单占比 > 40% → 积压告警（severity: high）
        - 取消率 > 20% → 取消率偏高告警（severity: medium）
        - 在途订单金额统计（severity: low，仅记录）
        - 无异常时返回健康状态

        Args:
            stats: _collect_order_stats 返回的统计字典

        Returns:
            {"summary": str, "diagnosis": [...], "recommendations": [...]}
        """
        diagnosis = []
        recommendations = []

        dist = {d["status"]: d for d in stats["status_distribution"]}
        total = stats["total_orders"] or 1  # 防止除零

        pending_cnt = dist.get("pending", {}).get("cnt", 0)
        cancelled_cnt = dist.get("cancelled", {}).get("cnt", 0)
        shipped_cnt = dist.get("shipped", {}).get("cnt", 0)

        # 检查 1：待处理积压
        if pending_cnt > 0 and pending_cnt / total > 0.4:
            diagnosis.append({
                "issue": "待处理订单积压",
                "severity": "high",
                "detail": f"待处理订单 {pending_cnt} 笔，占比 {pending_cnt/total:.0%}",
            })
            recommendations.append("待处理订单占比过高，建议加快发货处理流程。")

        # 检查 2：取消率偏高
        if cancelled_cnt / total > 0.2:
            diagnosis.append({
                "issue": "取消率偏高",
                "severity": "medium",
                "detail": f"已取消 {cancelled_cnt} 笔，占比 {cancelled_cnt/total:.0%}",
            })
            recommendations.append("取消率偏高，建议排查取消原因（价格、物流、缺货等）。")

        # 检查 3：在途订单金额（仅信息性记录）
        if shipped_cnt > 0:
            shipped_revenue = dist.get("shipped", {}).get("total", 0)
            diagnosis.append({
                "issue": "在途订单金额",
                "severity": "low",
                "detail": f"已发货 {shipped_cnt} 笔，金额 ¥{shipped_revenue:.2f}",
            })

        # 无异常 → 健康状态
        if not diagnosis:
            diagnosis.append({
                "issue": "状态正常",
                "severity": "low",
                "detail": "订单状态分布健康，无明显异常",
            })

        return {"summary": "规则化订单诊断完成", "diagnosis": diagnosis, "recommendations": recommendations}

    def _rule_based_customer_diagnosis(self, stats: dict) -> dict:
        """基于规则的客户行为诊断（LLM 不可用时的兜底方案）。

        检查项：
        - 客户数 <= 1 → 集中度风险（severity: high）
        - 复购客户占比 < 30% → 复购率偏低（severity: medium）
        - 无异常时返回健康状态

        Args:
            stats: _collect_order_stats 返回的统计字典

        Returns:
            {"summary": str, "diagnosis": [...], "recommendations": [...]}
        """
        diagnosis = []
        recommendations = []
        customers = stats.get("customer_ranking", [])

        # 检查 1：客户集中度
        if len(customers) <= 1:
            diagnosis.append({
                "issue": "客户集中度过高",
                "severity": "high",
                "detail": f"仅有 {len(customers)} 个客户，营收依赖度过高",
            })
            recommendations.append("客户集中风险大，建议拓展新客户渠道。")

        # 检查 2：复购率
        repeat_customers = [c for c in customers if c["order_count"] > 1]
        if customers and len(repeat_customers) / len(customers) < 0.3:
            diagnosis.append({
                "issue": "复购率偏低",
                "severity": "medium",
                "detail": f"复购客户 {len(repeat_customers)}/{len(customers)}",
            })
            recommendations.append("复购率偏低，建议加强客户回访和忠诚度计划。")

        # 无异常 → 健康状态
        if not diagnosis:
            diagnosis.append({
                "issue": "客户结构正常",
                "severity": "low",
                "detail": "客户分布相对均匀",
            })

        return {"summary": "规则化客户诊断完成", "diagnosis": diagnosis, "recommendations": recommendations}

    # ── LLM 调用 ──

    # Hermes Agent 服务的 HTTP 基地址（兼容 OpenAI chat/completions 接口）
    _HERMES_AGENT_BASE = os.environ.get("HERMES_AGENT_URL", "http://127.0.0.1:8642/v1")

    async def _check_hermes_agent(self) -> bool:
        """检查 Hermes Agent 服务是否在线。

        通过 GET {base}/health 探测，3 秒超时。
        用于决定走 Agent 模式还是 Fallback 模式。

        Returns:
            True 表示 Agent 服务可用
        """
        import httpx
        health_url = self._HERMES_AGENT_BASE.replace("/v1", "/health")
        try:
            async with httpx.AsyncClient(timeout=3) as client:
                resp = await client.get(health_url)
                return resp.status_code == 200
        except Exception:
            return False

    async def _call_llm(self, system_prompt: str, user_prompt: str) -> dict | None:
        """降级模式下的 LLM 调用（用于任务分析，返回 JSON）。

        调用优先级：
        1. OpenAI 兼容 API（需 OPENAI_API_KEY 环境变量）→ 强制 JSON 输出
        2. Hermes Agent API（需 Agent 服务在线）→ 不强制 JSON（Agent 自行处理格式）
        3. 均不可用 → 返回 None（由调用方使用规则化诊断兜底）

        JSON 解析容错：同 _delegate_to_hermes_agent，支持从文本中提取 {...} 块。

        Args:
            system_prompt: 系统提示词（定义角色和约束）
            user_prompt: 用户提示词（包含具体数据和分析要求）

        Returns:
            解析后的 dict（LLM 的分析结果），或 None
        """
        import httpx
        import json as _json

        # 优先使用 OpenAI 兼容 API
        api_key = os.environ.get("OPENAI_API_KEY", "")
        if not api_key:
            # 尝试 Hermes Agent
            hermes_available = await self._check_hermes_agent()
            if hermes_available:
                api_key = os.environ.get("API_SERVER_KEY", "")
                base_url = self._HERMES_AGENT_BASE
                model = "hermes-agent"
                timeout = 90
                use_json = False
            else:
                return None
        else:
            model = os.environ.get("HERMES_MODEL", "gpt-4o-mini")
            base_url = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1")
            timeout = 30
            use_json = True

        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        payload: dict[str, Any] = {
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": 0.3,
        }
        # OpenAI 模式下强制 JSON 输出格式
        if use_json:
            payload["response_format"] = {"type": "json_object"}

        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                resp = await client.post(f"{base_url}/chat/completions", headers=headers, json=payload)
                resp.raise_for_status()
                data = resp.json()
                content = data["choices"][0]["message"]["content"]
                return _json.loads(content)
        except _json.JSONDecodeError:
            # 容错：提取文本中嵌入的 JSON
            try:
                raw = data["choices"][0]["message"]["content"]
                start = raw.find("{")
                end = raw.rfind("}") + 1
                if start >= 0 and end > start:
                    return _json.loads(raw[start:end])
            except Exception:
                pass
            return None
        except Exception as e:
            print(f"[hermes] LLM call failed: {e}")
            return None

    # ── System Prompts ──
    # 两套 prompt 分别用于 Agent 模式和 Fallback 模式

    _AGENT_SYSTEM_PROMPT = """你是 Hermes，订单管理系统的内嵌智能分析代理。

                你可以通过 MCP 工具直接访问订单系统的实时数据。请主动调用工具获取你需要的信息，
                不要等待数据被喂给你。

                ## 职责
                1. 主动调用工具观察订单数据（订单状态分布、客户消费排名、商品销量、收入趋势）
                2. 根据收集到的数据，诊断问题（订单积压、取消率偏高、客户流失、库存预警）
                3. 如果发现需要优化的地方，输出结构化建议和需要继续验证的方向

                ## 约束
                - 你只能建议，不能直接修改系统配置
                - 所有建议必须基于真实数据，包含理由和验证方向
                - 最终输出一个 JSON 对象作为任务总结

                ## 诊断参考
                - 待处理订单占比 > 40% 视为积压
                - 取消率 > 20% 需要关注
                - 单客户营收依赖 > 50% 视为集中度风险

                请用中文回答。"""

    _FALLBACK_SYSTEM_PROMPT = """你是 Hermes，订单管理系统的智能分析代理。

                你的职责是：
                1. 分析订单数据（状态分布、销售趋势、客户行为）
                2. 诊断问题（订单积压、取消率偏高、客户流失风险、库存预警）
                3. 产出结构化运营建议（流程优化、客户运营、商品策略）

                你的约束是：
                - 你只能建议，不能直接修改系统配置
                - 所有建议必须包含理由、证据和预期影响
                - 你的输出必须是严格的 JSON 格式

                请用中文回答。"""

    # ── 智能监控 ──
    # 与任务调度不同，监控产出的是自由格式文本报告（而非 JSON），适合人类阅读。
    # 通过定时循环调用 run_monitor_tick，持续采集数据并生成分析。

    _monitor_running = False  # 类级标志，防止并发执行监控

    async def run_monitor_tick(self, trigger: str = "scheduled") -> dict:
        """执行一次智能监控周期：采集数据 → 调 LLM → 存储报告。

        与 run_task 的区别：
        - 监控产出自由格式文本（非 JSON），适合人类阅读
        - 不经过任务调度层（无熔断/并发控制），但有自己的 _monitor_running 防重入
        - 结果存入 agent_monitor_messages 表，供前端展示

        Args:
            trigger: 触发来源，"scheduled"（定时）/ "manual"（手动）

        Returns:
            {"success": bool, "message_id": int, "content": str, "elapsed_ms": int}
        """
        # 防重入：上一次监控尚未完成时拒绝新请求
        if self._monitor_running:
            return {"success": False, "message": "监控任务正在执行中"}
        self._monitor_running = True
        t0 = time.time()
        try:
            # 读取用户自定义的监控 prompt（可通过 API 修改）
            config = self.memory.get_monitor_config()
            system_prompt = config.get("system_prompt") or self.memory._DEFAULT_MONITOR_PROMPT

            # 采集数据并保存快照
            stats = self._collect_order_stats()
            self.memory.save_order_snapshot(stats)

            n = now_cn()
            user_prompt = f"""## 订单系统监控（采样时间：{n.strftime('%H:%M')}）

                                ### 订单总览
                                - 总订单数: {stats['total_orders']}
                                - 总收入: ¥{stats['total_revenue']:.2f}

                                ### 状态分布
                                {_safe_json_str(stats['status_distribution'])}

                                ### 客户消费排名
                                {_safe_json_str(stats['customer_ranking'])}

                                ### 商品销量排名
                                {_safe_json_str(stats['product_ranking'])}

                                ### 最近订单
                                {_safe_json_str(stats['recent_orders'])}

                                请根据以上数据，输出本轮订单系统监控分析报告。"""

            content = await self._call_monitor_llm(system_prompt, user_prompt)

            # LLM 无结果时使用基本文本兜底
            if not content:
                content = (
                    f"[{n.strftime('%H:%M')}] 订单监控：LLM 未返回结果。\n\n"
                    f"当前状态：{stats['total_orders']} 笔订单，"
                    f"总收入 ¥{stats['total_revenue']:.2f}"
                )

            # 存储监控消息到数据库
            msg_id = self.memory.create_monitor_message(content, trigger)
            elapsed = int((time.time() - t0) * 1000)
            return {"success": True, "message_id": msg_id, "content": content, "elapsed_ms": elapsed}

        except Exception as exc:
            print(f"[hermes] monitor tick failed: {exc}\n{traceback.format_exc()}")
            return {"success": False, "message": str(exc)}
        finally:
            self._monitor_running = False

    async def _call_monitor_llm(self, system_prompt: str, user_prompt: str) -> str | None:
        """调用 LLM 生成监控报告（返回纯文本，不要求 JSON 格式）。

        与 _call_llm 的区别：
        - 返回原始文本字符串（非 JSON dict）
        - 不强制 response_format
        - 优先使用 Hermes Agent（给予更长超时）

        调用优先级：
        1. Hermes Agent（若在线）→ timeout 120s
        2. OpenAI 兼容 API（若有 API key）→ timeout 60s
        3. 均不可用 → None

        Args:
            system_prompt: 监控角色的系统提示词
            user_prompt: 包含实时数据的用户提示词

        Returns:
            LLM 生成的分析报告文本，或 None
        """
        import httpx

        api_key = os.environ.get("OPENAI_API_KEY", "")
        hermes_available = await self._check_hermes_agent()

        if hermes_available:
            api_key = os.environ.get("API_SERVER_KEY", "")
            base_url = self._HERMES_AGENT_BASE
            model = "hermes-agent"
            timeout = 120
        elif api_key:
            model = os.environ.get("HERMES_MODEL", "gpt-4o-mini")
            base_url = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1")
            timeout = 60
        else:
            return None

        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": 0.4,  # 监控报告稍高温度，允许更丰富的表达
        }

        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                resp = await client.post(f"{base_url}/chat/completions", headers=headers, json=payload)
                resp.raise_for_status()
                data = resp.json()
                return data["choices"][0]["message"]["content"]
        except Exception as e:
            print(f"[hermes] monitor LLM call failed: {e}")
            return None

    # ── 状态查询 ──

    async def get_status_async(self) -> dict:
        """获取运行时状态（异步版，会检测 Agent 服务是否在线）。

        Returns:
            {
                "running": bool,              # 当前是否有任务在执行
                "llm_available": bool,         # LLM 是否可用（Agent 或 OpenAI）
                "hermes_agent_available": bool, # Hermes Agent 是否在线
                "hermes_agent_url": str,        # Agent 服务地址
                "mode": "agent" | "fallback",   # 当前运行模式
                "last_run": dict | None,        # 最近一次任务信息
            }
        """
        last = self.memory.get_last_task()
        api_key = os.environ.get("OPENAI_API_KEY", "")
        hermes_ok = await self._check_hermes_agent()
        return {
            "running": self._running,
            "llm_available": hermes_ok or bool(api_key),
            "hermes_agent_available": hermes_ok,
            "hermes_agent_url": self._HERMES_AGENT_BASE,
            "mode": "agent" if hermes_ok else "fallback",
            "last_run": _format_last_run(last) if last else None,
        }

    def get_status(self) -> dict:
        """获取运行时状态（同步版，不检测 Agent 服务，仅根据环境变量判断）。

        适用于不需要实时 Agent 探测的场景（如快速状态轮询）。
        """
        last = self.memory.get_last_task()
        api_key = os.environ.get("OPENAI_API_KEY", "")
        return {
            "running": self._running,
            "llm_available": bool(api_key),
            "last_run": _format_last_run(last) if last else None,
        }


# ══════════════════════════════════════════════════════════════
# ── 定时调度循环（模块级函数，在后台 asyncio task 中运行）──
# ══════════════════════════════════════════════════════════════

async def hermes_scheduler_loop(runtime: HermesRuntime) -> None:
    """后台定时调度 Hermes 任务的无限循环。

    调度规则：
    - 每天 10:00 执行 order_analysis（订单分析）
    - 每天 18:00 执行 customer_insight（客户洞察）
    - 每种任务每天最多执行一次（通过检查 started_at 日期去重）

    循环间隔：300 秒（5 分钟）检查一次是否到调度时间。
    启动后延迟 30 秒开始（等待应用初始化完成）。
    """
    await asyncio.sleep(30)
    while True:
        try:
            n = now_cn()
            h, m = n.hour, n.minute

            # 订单分析 10:00
            if h == 10 and 0 <= m < 10:
                last = runtime.memory.get_last_task("order_analysis")
                if not last or last.get("started_at", "")[:10] != n.date().isoformat():
                    print("[hermes] scheduled order_analysis")
                    await runtime.run_task("order_analysis", trigger="scheduled")

            # 客户洞察 18:00
            if h == 18 and 0 <= m < 10:
                last = runtime.memory.get_last_task("customer_insight")
                if not last or last.get("started_at", "")[:10] != n.date().isoformat():
                    print("[hermes] scheduled customer_insight")
                    await runtime.run_task("customer_insight", trigger="scheduled")

        except Exception as e:
            print(f"[hermes] scheduler error: {e}")

        await asyncio.sleep(300)


async def monitor_loop(runtime: HermesRuntime, hub: Any = None) -> None:
    """智能监控定时循环（独立于 hermes_scheduler_loop 运行）。

    运行条件：
    - monitor 配置中 enabled == True
    - 当前处于工作时间（9:00-22:00）
    - 距上次监控 >= interval_minutes

    Args:
        runtime: HermesRuntime 实例
        hub: 可选的 WebSocket/事件中心，监控完成后通过 hub.broadcast
             推送实时更新给前端。需实现 async broadcast(event, data) 方法。
    """
    await asyncio.sleep(10)
    while True:
        try:
            config = runtime.memory.get_monitor_config()
            if config.get("enabled"):
                n = now_cn()
                h = n.hour
                # 工作时间 9:00-22:00
                if 9 <= h < 22:
                    last = runtime.memory.get_latest_monitor_message()
                    interval = max(config.get("interval_minutes", 10), 1)
                    should_run = True
                    if last and last.get("created_at"):
                        from datetime import datetime
                        try:
                            last_ts = datetime.fromisoformat(last["created_at"])
                            diff_min = (n - last_ts).total_seconds() / 60
                            should_run = diff_min >= interval
                        except Exception:
                            pass
                    if should_run:
                        print(f"[monitor] tick at {n.strftime('%H:%M')}")
                        result = await runtime.run_monitor_tick(trigger="scheduled")
                        # 推送给前端（如有 hub）
                        if result.get("success") and hub:
                            await hub.broadcast("monitor_update", {
                                "message_id": result["message_id"],
                                "content": result["content"],
                                "created_at": n.isoformat(),
                                "trigger": "scheduled",
                            })
        except Exception as e:
            print(f"[monitor] loop error: {e}")
        await asyncio.sleep(30)


# ── 模块级辅助函数 ──

def _safe_json_str(obj: Any, max_len: int = 2000) -> str:
    """将对象序列化为 JSON 字符串，用于嵌入 prompt。

    序列化失败时降级为 str()。超长内容截断并追加 "..."。

    Args:
        obj: 要序列化的对象
        max_len: 最大长度限制

    Returns:
        格式化的 JSON 字符串
    """
    import json
    try:
        s = json.dumps(obj, ensure_ascii=False, indent=2)
        return s[:max_len] + "..." if len(s) > max_len else s
    except Exception:
        return str(obj)[:max_len]


def _format_last_run(task: dict) -> dict:
    """格式化最近一次任务记录，用于状态 API 返回。

    Args:
        task: agent_tasks 表的记录字典

    Returns:
        包含 task_type / status / finished_at / elapsed_ms 的精简字典
    """
    return {
        "task_type": task.get("task_type"),
        "status": task.get("status"),
        "finished_at": task.get("finished_at"),
        "elapsed_ms": task.get("elapsed_ms"),
    }
