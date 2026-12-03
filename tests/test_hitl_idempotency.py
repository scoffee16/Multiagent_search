"""Phase 3 单测：持久化状态机、并发幂等写回、可插拔动作、驳回记忆反哺与巡检闭环。"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
from fastapi import HTTPException

from agent.memory import MemoryStore
from api.patrol_routes import DecideRequest, decide_anomaly, get_anomaly_detail, list_anomalies
from engine.actions import ActionResult, register_action_handler
from engine.auditor import AnomalyDiagnosis
from engine.db import create_biz_engine, init_biz_schema
from engine.patrol import run_patrol_window, save_rejection_feedback_to_memory
from engine.store import (
    AnomalyTaskStore,
    InvalidStateTransitionError,
    TaskNotFoundError,
)
from sim.fault_injector import inject_window, seed_baseline_history


def _drive_coro_sync(coro: Any) -> Any:
    """同步推进纯内存异步协程（避免受限沙箱里 ProactorEventLoop socketpair 阻塞）。"""
    try:
        while True:
            coro.send(None)
    except StopIteration as exc:
        return exc.value


@pytest.fixture()
def phase3_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    biz_db = tmp_path / "biz.db"
    anomalies_db = tmp_path / "anomalies.db"
    mem_db = tmp_path / "memory.db"
    monkeypatch.setenv("DB_BACKEND", "sqlite")
    monkeypatch.setenv("BIZ_DB_PATH", str(biz_db))
    monkeypatch.setenv("ANOMALIES_DB_PATH", str(anomalies_db))
    monkeypatch.setenv("MEMORY_DB_PATH", str(mem_db))
    monkeypatch.delenv("BIZ_DATABASE_URL", raising=False)

    engine = create_biz_engine(f"sqlite:///{biz_db.as_posix()}", backend="sqlite")
    init_biz_schema(engine)
    store = AnomalyTaskStore(db_path=anomalies_db)
    mem_store = MemoryStore(db_path=mem_db)
    return engine, store, mem_store


def test_state_machine_illegal_transitions_and_not_found(phase3_env):
    _, store, _ = phase3_env
    with pytest.raises(TaskNotFoundError):
        store.get_task("ANM-DOES-NOT-EXIST")

    task = store.create_task(window_start="2026-11-12 10:00:00", window_end="2026-11-12 11:00:00")
    assert task["status"] == "PENDING"
    assert len(task["audit_logs"]) == 1

    # PENDING 不能直接跳 EXECUTED
    with pytest.raises(InvalidStateTransitionError):
        store.transition_task(task["task_id"], "EXECUTED", actor="test")

    store.transition_task(task["task_id"], "PRECHECK_FAILED", actor="rule_engine", comment="ETL延迟")
    # 终态 PRECHECK_FAILED 不允许人工审批
    with pytest.raises(InvalidStateTransitionError):
        store.decide_task(task["task_id"], decision="approve")


def test_decide_idempotency_under_concurrent_retries(phase3_env):
    _, store, _ = phase3_env
    exec_counter = {"count": 0}

    def custom_handler(task_id: str, params: dict[str, Any]) -> ActionResult:
        exec_counter["count"] += 1
        return ActionResult(
            action_type="CUSTOM_ERP_SYNC",
            status="executed",
            external_ref=f"ERP-{task_id[:6]}",
            message="自定义扩展动作执行成功",
            detail=params,
        )

    register_action_handler("CUSTOM_ERP_SYNC", custom_handler)

    task = store.create_task(window_start="2026-11-12 10:00:00", window_end="2026-11-12 11:00:00")
    store.transition_task(task["task_id"], "ANALYZING", actor="patrol_runner")
    store.transition_task(
        task["task_id"],
        "WAITING_APPROVAL",
        actor="auditor",
        confidence=0.91,
        recommended_action="CUSTOM_ERP_SYNC",
        action_params={"sku": "SKU-SHOE-002"},
    )

    idem_key = f"req-{task['task_id']}-001"
    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = [
            pool.submit(
                store.decide_task,
                task["task_id"],
                decision="approve",
                idempotency_key=idem_key,
                comment="并发审批测试",
            )
            for _ in range(6)
        ]
        results = [f.result() for f in futures]

    # 无论并发多少次重试，下游执行器严格只执行 1 次
    assert exec_counter["count"] == 1
    assert sum(1 for r in results if not r["idempotent_replay"]) == 1
    assert sum(1 for r in results if r["idempotent_replay"]) == 5
    for r in results:
        assert r["task"]["status"] == "EXECUTED"
        assert r["execution"]["response"]["external_ref"].startswith("ERP-")

    detail = store.get_task(task["task_id"])
    assert len(detail["executions"]) == 1
    assert [lg["to_status"] for lg in detail["audit_logs"]] == [
        "PENDING",
        "ANALYZING",
        "WAITING_APPROVAL",
        "APPROVED",
        "EXECUTED",
    ]


def test_patrol_end_to_end_and_rejection_feedback_to_memory(phase3_env, monkeypatch: pytest.MonkeyPatch):
    engine, store, mem_store = phase3_env
    seed_baseline_history(engine, "2026-11-12 10:00:00", days=5, orders_per_day=8)

    # 1. 正常窗口跳过（llm_invoked=False）
    inject_window(engine, "2026-11-12 10:00:00", "2026-11-12 11:00:00", "normal")
    res_norm = _drive_coro_sync(run_patrol_window(engine, "2026-11-12 10:00:00", "2026-11-12 11:00:00", store=store))
    assert res_norm["status"] == "NORMAL_SKIPPED"
    assert res_norm["llm_invoked"] is False
    assert res_norm["task"] is None

    # 2. ETL 延迟 -> PRECHECK_FAILED 落库告警
    inject_window(engine, "2026-11-12 11:00:00", "2026-11-12 12:00:00", "etl_delay")
    res_delay = _drive_coro_sync(run_patrol_window(engine, "2026-11-12 11:00:00", "2026-11-12 12:00:00", store=store))
    assert res_delay["status"] == "PRECHECK_FAILED"
    assert res_delay["task"]["status"] == "PRECHECK_FAILED"

    # 3. 错发退货异动 -> 触发归因 -> Auditor 放行至 WAITING_APPROVAL
    inject_window(engine, "2026-11-12 12:00:00", "2026-11-12 13:00:00", "warehouse_wrong_ship")

    def fake_runner(precheck, thread_id):
        diag = AnomalyDiagnosis(
            root_cause_type="WAREHOUSE_WRONG_SHIP",
            summary="WH-NORTH 仓错发 SKU-SHOE-002 导致退货飙升",
            confidence=0.89,
            evidence_orders=["ORD-202611121200-WS00", "ORD-202611121200-WS01"],
            evidence_skus=["SKU-SHOE-002"],
            estimated_impact_amount=1198.0,
            recommended_action="LOCK_WAREHOUSE_SKU",
            action_params={"warehouse_id": "WH-NORTH", "erp_sku": "SKU-SHOE-002"},
        )
        return diag, {"tripped": False, "total_tool_calls": 3, "trips": []}

    res_anom = _drive_coro_sync(
        run_patrol_window(
            engine,
            "2026-11-12 12:00:00",
            "2026-11-12 13:00:00",
            store=store,
            diagnosis_runner=fake_runner,
        )
    )
    assert res_anom["llm_invoked"] is True
    assert res_anom["status"] == "WAITING_APPROVAL"
    task_id = res_anom["task"]["task_id"]

    # 4. 路由查询 + 人工驳回 + 写入长期记忆闭环
    monkeypatch.setattr("api.patrol_routes.get_anomaly_store", lambda: store)
    monkeypatch.setattr("api.patrol_routes.get_memory_store", lambda: mem_store)

    listed = _drive_coro_sync(list_anomalies(status="WAITING_APPROVAL"))
    assert listed["count"] == 1
    detail = _drive_coro_sync(get_anomaly_detail(task_id))
    assert detail["task"]["task_id"] == task_id

    decide_res = _drive_coro_sync(
        decide_anomaly(
            task_id,
            DecideRequest(
                decision="reject",
                comment="经核实为抖音专场换码活动，WH-NORTH 无需锁仓",
                save_as_memory=True,
            ),
        )
    )
    assert decide_res["task"]["status"] == "REJECTED"
    assert len(decide_res["memory_written_ids"]) == 1

    # 再次对同一任务做冲突审批应返回 HTTP 409
    with pytest.raises(HTTPException) as exc_info:
        _drive_coro_sync(decide_anomaly(task_id, DecideRequest(decision="approve")))
    assert exc_info.value.status_code == 409

    # 长期记忆中应能检索到这条 constraint 纠偏规则
    recalled = mem_store.recent(limit=5, types=("constraint",))
    assert any("WH-NORTH 无需锁仓" in item.content for item in recalled)

    # 直接测试辅助函数空理由保护
    assert save_rejection_feedback_to_memory(mem_store, res_anom["task"], "   ") == []
