"""异动巡检状态机编排器：规则前置 → 多 Agent 归因 → 交叉核验 → 持久化状态落库。"""

from __future__ import annotations

import inspect
import json
import os
from collections.abc import Awaitable, Callable
from typing import Any

from sqlalchemy import Engine

from engine.actions import BaseNotifier
from engine.auditor import AnomalyDiagnosis, audit_diagnosis, parse_diagnosis_json
from engine.config_loader import render_metrics_summary
from engine.precheck import PrecheckResult, run_precheck
from engine.store import AnomalyTaskStore, get_anomaly_store

DiagnosisRunner = Callable[
    [PrecheckResult, str],
    tuple[AnomalyDiagnosis | str | None, dict[str, Any]]
    | Awaitable[tuple[AnomalyDiagnosis | str | None, dict[str, Any]]],
]


def build_patrol_prompt(precheck: PrecheckResult, memory_block: str = "") -> str:
    """构建触发多 Agent 归因的结构化提示词。"""
    signals_json = json.dumps(precheck.to_dict()["triggered_signals"], ensure_ascii=False, indent=2)
    metrics_json = json.dumps(precheck.metrics, ensure_ascii=False)
    cleaning_json = json.dumps(precheck.to_dict()["cleaning"], ensure_ascii=False)
    mem_section = f"\n{memory_block}\n" if memory_block.strip() else ""

    return f"""你正在执行 B2B 电商经营异动自动巡检任务，请协调子智能体完成跨源取证并输出严格 JSON 诊断结论。

### 巡检时间窗与租户
- tenant_id: {precheck.tenant_id}
- window_start: {precheck.window_start}
- window_end: {precheck.window_end}

### 确定性前置引擎已触发信号
{signals_json}

### 清洗统计与当前窗口指标
- 清洗统计: {cleaning_json}
- 指标摘要: {metrics_json}
- 基线参考: {json.dumps(precheck.baseline, ensure_ascii=False)}
{mem_section}
{render_metrics_summary()}

### 取证与核验要求
1. 调用「数据分析助手」核对 orders / settlements / sku_mapping / wms_logistics 关联明细，获取真实 order_no 与 sku_code；
2. 若涉及退货飙升、错发或刷单告警，必须调用「客诉分析助手」聚类分析对应 SKU/时间段的 service_tickets 原声；
3. 严格依据工具返回的真实单号与 SKU 作答，严禁编造任何未见过的单号；
4. 最终只输出一个 JSON 代码块，字段必须符合 AnomalyDiagnosis Schema：
```json
{{
  "root_cause_type": "SKU_MAPPING_GAP | WAREHOUSE_WRONG_SHIP | FAKE_ORDER_SPIKE | RECONCILE_DISCREPANCY | GMV_DROP | MIXED | UNKNOWN",
  "summary": "简明根因结论（含差异金额或影响范围）",
  "confidence": 0.85,
  "evidence_orders": ["真实订单号1", "真实订单号2"],
  "evidence_skus": ["真实SKU编码"],
  "estimated_impact_amount": 0.0,
  "recommended_action": "CREATE_RECONCILE_ADJUSTMENT | LOCK_WAREHOUSE_SKU | PAUSE_AD_CAMPAIGN | FLAG_FAKE_ORDERS | NO_ACTION | MANUAL_INVESTIGATION",
  "action_params": {{}},
  "subagent_findings": [
    {{"agent_name": "数据分析助手", "claimed_root_cause": "...", "confidence": 0.85, "evidence_orders": [], "evidence_skus": []}}
  ]
}}
```"""


async def run_agent_diagnosis_live(
    precheck: PrecheckResult,
    thread_id: str,
) -> tuple[AnomalyDiagnosis | str | None, dict[str, Any]]:
    """调用真实多 Agent 引擎完成异动取证，返回 (原始输出, ExecutionGuard 摘要)。"""
    from agent.guard import reset_execution_guard, start_execution_guard
    from agent.main_agent import _message_text, get_main_agent
    from agent.memory import get_memory_store
    from agent.timing import reset_timer, start_timer

    memory_store = get_memory_store()
    signal_query = " ".join(s.summary for s in precheck.triggered_signals)
    memories = memory_store.search(signal_query or "巡检纠偏", top_k=3)
    constraints = memory_store.recent(limit=2, types=("constraint",))
    seen_ids = {m.id for m in memories}
    for c in constraints:
        if c.id not in seen_ids:
            memories.append(c)
            seen_ids.add(c.id)
    memory_block = memory_store.render_for_prompt(memories[:5]) if memories else ""

    prompt = build_patrol_prompt(precheck, memory_block=memory_block)
    start_timer(thread_id, query=f"[patrol] {precheck.window_start}~{precheck.window_end}")
    guard, guard_token = start_execution_guard()
    try:
        agent = await get_main_agent()
        recursion_limit = max(10, int(os.getenv("AGENT_RECURSION_LIMIT", "25")))
        state = await agent.ainvoke(
            {"messages": [{"role": "user", "content": prompt}]},
            config={"configurable": {"thread_id": thread_id}, "recursion_limit": recursion_limit},
        )
        messages = (state or {}).get("messages") or []
        raw_text = ""
        for msg in reversed(messages):
            if getattr(msg, "type", None) == "ai" and not getattr(msg, "tool_calls", None):
                raw_text = _message_text(msg)
                if raw_text:
                    break
        return raw_text, guard.summary()
    finally:
        reset_execution_guard(guard_token)
        reset_timer()


async def run_patrol_window(
    biz_engine: Engine,
    window_start: str,
    window_end: str,
    *,
    store: AnomalyTaskStore | None = None,
    tenant_id: str = "default",
    trigger_type: str = "patrol",
    diagnosis_runner: DiagnosisRunner | None = None,
    notifier: BaseNotifier | None = None,
) -> dict[str, Any]:
    """执行单时间窗巡检闭环：前置检查 →（按需）Agent 归因 → 核验 → 状态落库。"""
    task_store = store or get_anomaly_store()
    precheck = run_precheck(biz_engine, window_start, window_end, tenant_id=tenant_id)

    if precheck.decision == "NORMAL_SKIPPED":
        return {
            "status": "NORMAL_SKIPPED",
            "reason": precheck.reason,
            "llm_invoked": False,
            "precheck": precheck.to_dict(),
            "task": None,
        }

    if precheck.decision == "PRECHECK_FAILED":
        task = task_store.create_task(
            window_start=window_start,
            window_end=window_end,
            tenant_id=tenant_id,
            trigger_type=trigger_type,
            precheck=precheck.to_dict(),
        )
        task = task_store.transition_task(
            task["task_id"],
            "PRECHECK_FAILED",
            actor="rule_engine",
            comment=f"前置健康检查未通过：{precheck.reason}",
            detail=precheck.health,
        )
        if notifier is not None:
            notifier.notify("patrol.precheck_failed", {"task_id": task["task_id"], "reason": precheck.reason})
        return {
            "status": "PRECHECK_FAILED",
            "reason": precheck.reason,
            "llm_invoked": False,
            "precheck": precheck.to_dict(),
            "task": task,
        }

    # TRIGGER_AGENT 分支
    task = task_store.create_task(
        window_start=window_start,
        window_end=window_end,
        tenant_id=tenant_id,
        trigger_type=trigger_type,
        precheck=precheck.to_dict(),
    )
    task = task_store.transition_task(
        task["task_id"],
        "ANALYZING",
        actor="patrol_runner",
        comment=f"触发多 Agent 归因（{len(precheck.triggered_signals)} 条异动信号）",
    )

    runner = diagnosis_runner or run_agent_diagnosis_live
    raw_or_diag, guard_summary = (None, {})
    try:
        maybe_coro = runner(precheck, task["thread_id"])
        raw_or_diag, guard_summary = await maybe_coro if inspect.isawaitable(maybe_coro) else maybe_coro
    except Exception as exc:
        guard_summary = {
            "tripped": True,
            "trips": [{"code": "RUNNER_EXCEPTION", "tool_name": "patrol_runner", "reason": str(exc)}],
        }

    diagnosis = (
        raw_or_diag if isinstance(raw_or_diag, AnomalyDiagnosis) else parse_diagnosis_json(str(raw_or_diag or ""))
    )

    audit = audit_diagnosis(
        biz_engine,
        diagnosis,
        precheck_signals=precheck.to_dict()["triggered_signals"],
        guard_summary=guard_summary,
        tenant_id=tenant_id,
    )

    diag_dict = diagnosis.model_dump() if diagnosis is not None else {"raw_output": str(raw_or_diag or "")[:2000]}
    rec_action = diagnosis.recommended_action if diagnosis is not None else "MANUAL_INVESTIGATION"
    action_params = diagnosis.action_params if diagnosis is not None else {}

    task = task_store.transition_task(
        task["task_id"],
        audit.route_status,
        actor="auditor",
        comment="; ".join(audit.notes) if audit.notes else "证据链与置信度核验通过",
        diagnosis=diag_dict,
        audit=audit.to_dict(),
        confidence=audit.adjusted_confidence,
        recommended_action=rec_action,
        action_params=action_params,
        detail={"guard": guard_summary, "flags": audit.audit_flags},
    )

    if notifier is not None:
        notifier.notify(
            f"patrol.{audit.route_status.lower()}",
            {
                "task_id": task["task_id"],
                "status": task["status"],
                "confidence": task["confidence"],
                "recommended_action": task["recommended_action"],
            },
        )

    return {
        "status": task["status"],
        "reason": precheck.reason,
        "llm_invoked": True,
        "precheck": precheck.to_dict(),
        "task": task,
    }


def save_rejection_feedback_to_memory(
    memory_store: Any,
    task: dict[str, Any],
    comment: str,
) -> list[int]:
    """HITL 驳回反馈闭环：把人工纠偏理由写入长期记忆约束（type=constraint）。"""
    from agent.memory import MemoryCandidate

    clean_comment = (comment or "").strip()
    if not clean_comment or memory_store is None:
        return []
    diagnosis = task.get("diagnosis") or {}
    root_cause = str(diagnosis.get("root_cause_type") or "PATROL")
    content = f"巡检纠偏约束（{root_cause} / 窗口 {task.get('window_start', '')}）：{clean_comment}"
    source = f"hitl_reject:{task.get('task_id', '')}"
    candidate = MemoryCandidate(
        type="constraint",
        content=content,
        confidence=0.95,
        source=source,
    )
    return memory_store.add_candidates(
        task.get("thread_id") or task.get("task_id") or "hitl",
        [candidate],
        source=source,
    )
