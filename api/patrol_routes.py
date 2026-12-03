"""巡检触发与 HITL 人工审批接口路由（挂载到 /api）。"""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from engine.actions import WebhookNotifier
from engine.db import create_biz_engine, ensure_demo_orders, init_biz_schema
from engine.patrol import run_patrol_window, save_rejection_feedback_to_memory
from engine.store import InvalidStateTransitionError, TaskNotFoundError, get_anomaly_store
from sim.fault_injector import inject_window, list_scenarios, seed_baseline_history

patrol_router = APIRouter(prefix="/api", tags=["patrol"])


class PatrolRunRequest(BaseModel):
    window_start: str
    window_end: str
    tenant_id: str = "default"
    inject_scenario: str | None = None
    seed_baseline: bool = False


class DecideRequest(BaseModel):
    decision: Literal["approve", "reject"]
    comment: str = ""
    idempotency_key: str | None = None
    save_as_memory: bool = False
    actor: str = "human_reviewer"


@patrol_router.get("/patrol/scenarios")
async def get_patrol_scenarios():
    """列出内置故障注入剧本（供调试/演示面板使用）。"""
    return {"scenarios": list_scenarios()}


@patrol_router.post("/patrol/run")
async def trigger_patrol(req: PatrolRunRequest):
    """触发一次指定时间窗的 B2B 异动巡检闭环。"""
    biz_engine = create_biz_engine()
    init_biz_schema(biz_engine)
    ensure_demo_orders(biz_engine)

    if req.seed_baseline:
        seed_baseline_history(biz_engine, req.window_start, days=5, orders_per_day=8, tenant_id=req.tenant_id)

    if req.inject_scenario:
        if req.inject_scenario not in list_scenarios():
            raise HTTPException(status_code=400, detail=f"未知故障剧本：{req.inject_scenario}")
        inject_window(
            biz_engine,
            req.window_start,
            req.window_end,
            req.inject_scenario,
            tenant_id=req.tenant_id,
        )

    notifier = WebhookNotifier()
    return await run_patrol_window(
        biz_engine,
        req.window_start,
        req.window_end,
        store=get_anomaly_store(),
        tenant_id=req.tenant_id,
        trigger_type="manual_patrol",
        notifier=notifier,
    )


@patrol_router.get("/anomalies")
async def list_anomalies(status: str | None = None, tenant_id: str | None = None, limit: int = 50):
    """列出异常巡检任务。"""
    tasks = get_anomaly_store().list_tasks(status=status, tenant_id=tenant_id, limit=limit)
    return {"tasks": tasks, "count": len(tasks)}


@patrol_router.get("/anomalies/{task_id}")
async def get_anomaly_detail(task_id: str):
    """查询单个异常任务详情、幂等执行记录与完整审计日志。"""
    try:
        return {"task": get_anomaly_store().get_task(task_id)}
    except TaskNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@patrol_router.post("/anomalies/{task_id}/decide")
async def decide_anomaly(task_id: str, req: DecideRequest):
    """人工审批（批准触发幂等写回 / 驳回可选沉淀长期记忆）。"""
    store = get_anomaly_store()
    try:
        result = store.decide_task(
            task_id,
            decision=req.decision,
            actor=req.actor,
            comment=req.comment,
            idempotency_key=req.idempotency_key,
        )
    except TaskNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except InvalidStateTransitionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    memory_ids: list[int] = []
    if req.decision == "reject" and req.save_as_memory and req.comment.strip():
        from agent.main_agent import get_memory_store

        memory_ids = save_rejection_feedback_to_memory(get_memory_store(), result["task"], req.comment)

    result["memory_written_ids"] = memory_ids
    return result
