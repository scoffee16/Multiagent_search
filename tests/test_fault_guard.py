"""Phase 2 单测：工具熔断器、SQL 自愈上限、客诉聚类、交叉核验与反幻觉路由。"""

from __future__ import annotations

import time
from pathlib import Path

import pytest
from langchain_core.tools import tool

from agent.guard import reset_execution_guard, start_execution_guard
from agent.tool_observer import instrument_tool
from engine.auditor import audit_diagnosis, parse_diagnosis_json
from engine.db import create_biz_engine, ensure_demo_orders, init_biz_schema
from sim.fault_injector import inject_window
from tools.db_tools import execute_sql_query, get_metric_definition
from tools.ticket_tools import cluster_ticket_issues, query_service_tickets


@pytest.fixture()
def biz_engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "phase2_biz.db"
    monkeypatch.setenv("DB_BACKEND", "sqlite")
    monkeypatch.setenv("BIZ_DB_PATH", str(db_file))
    monkeypatch.delenv("BIZ_DATABASE_URL", raising=False)
    engine = create_biz_engine(f"sqlite:///{db_file.as_posix()}", backend="sqlite")
    init_biz_schema(engine)
    ensure_demo_orders(engine)
    return engine


def test_tool_observer_repeat_call_and_max_calls_circuit_breaker():
    calls = {"count": 0}

    @tool
    def dummy_probe(q: str) -> str:
        """测试用只读工具。"""
        calls["count"] += 1
        return f"ok:{q}"

    wrapped = instrument_tool(dummy_probe)
    guard, token = start_execution_guard(max_tool_calls=5, max_repeat_same_call=2)
    try:
        assert wrapped.invoke({"q": "same"}) == "ok:same"
        assert wrapped.invoke({"q": "same"}) == "ok:same"
        # 第 3 次相同入参应直接熔断短路，不再调用底层函数
        tripped = wrapped.invoke({"q": "same"})
        assert "[GUARD_TRIPPED:REPEAT_CALL_TRIPPED]" in tripped
        assert calls["count"] == 2
        assert guard.tripped is True

        # 换不同参数继续消耗至 max_tool_calls=5 上限
        assert wrapped.invoke({"q": "d1"}) == "ok:d1"
        assert wrapped.invoke({"q": "d2"}) == "ok:d2"
        assert wrapped.invoke({"q": "d3"}) == "ok:d3"
        max_tripped = wrapped.invoke({"q": "d4"})
        assert "[GUARD_TRIPPED:MAX_TOOL_CALLS_TRIPPED]" in max_tripped
        assert calls["count"] == 5
    finally:
        reset_execution_guard(token)


def test_execution_guard_timeout_trip():
    @tool
    def slow_probe(x: str) -> str:
        """测试超时。"""
        return x

    wrapped = instrument_tool(slow_probe)
    guard, token = start_execution_guard(max_elapsed_sec=0.01)
    try:
        time.sleep(0.03)
        out = wrapped.invoke({"x": "1"})
        assert "[GUARD_TRIPPED:TIMEOUT_TRIPPED]" in out
        assert guard.tripped is True
    finally:
        reset_execution_guard(token)


def test_sql_self_healing_retries_and_degrades(biz_engine):
    metric_doc = get_metric_definition.invoke({"metric_name": "reconcile_diff_rate"})
    assert "reconcile_diff_rate" in metric_doc
    assert "settlements" in metric_doc

    guard, token = start_execution_guard(max_sql_retries=3)
    try:
        r1 = execute_sql_query.invoke("SELECT bad_col FROM orders")
        assert "[SQL_ERROR:UNKNOWN_COLUMN]" in r1
        assert "1/3" in r1

        r2 = execute_sql_query.invoke("SELECT * FROM missing_tbl")
        assert "[SQL_ERROR:NO_SUCH_TABLE]" in r2
        assert "2/3" in r2

        r3 = execute_sql_query.invoke("SELECT FROM orders")
        assert "[SQL_ERROR:SYNTAX_ERROR]" in r3
        assert "3/3" in r3

        # 第 4 次失败超过上限，应触发安全降级并附带兜底表概况
        r4 = execute_sql_query.invoke("SELECT still_bad FROM orders")
        assert "[SQL_DEGRADED:MAX_RETRIES_EXCEEDED]" in r4
        assert "兜底库表概况" in r4
        assert "orders=" in r4
        assert guard.tripped is True
    finally:
        reset_execution_guard(token)


def test_ticket_tools_cluster_wrong_shipment(biz_engine):
    inject_window(
        biz_engine,
        "2026-11-12 10:00:00",
        "2026-11-12 11:00:00",
        "warehouse_wrong_ship",
    )
    raw = query_service_tickets.invoke({"erp_sku": "SKU-SHOE-002"})
    assert "发错" in raw or "尺码" in raw

    clustered = cluster_ticket_issues.invoke({"erp_sku": "SKU-SHOE-002"})
    assert "发错货/发错尺码" in clustered
    assert "WS00" in clustered


def test_auditor_routes_valid_vs_hallucinated_vs_conflicting(biz_engine):
    inject_window(
        biz_engine,
        "2026-11-12 10:00:00",
        "2026-11-12 11:00:00",
        "warehouse_wrong_ship",
    )

    # 1) 真实存在的单号 + 高置信度 -> WAITING_APPROVAL
    valid_json = """```json
    {
      "root_cause_type": "WAREHOUSE_WRONG_SHIP",
      "summary": "WH-NORTH 仓 SKU-SHOE-002 错发尺码导致退货飙升",
      "confidence": 0.88,
      "evidence_orders": ["ORD-202611121000-WS00", "ORD-202611121000-WS01"],
      "evidence_skus": ["SKU-SHOE-002"],
      "estimated_impact_amount": 2995.0,
      "recommended_action": "LOCK_WAREHOUSE_SKU",
      "action_params": {"warehouse_id": "WH-NORTH", "erp_sku": "SKU-SHOE-002"}
    }
    ```"""
    diag_ok = parse_diagnosis_json(valid_json)
    assert diag_ok is not None
    res_ok = audit_diagnosis(biz_engine, diag_ok)
    assert res_ok.passed is True
    assert res_ok.route_status == "WAITING_APPROVAL"
    assert len(res_ok.verified_orders) == 2

    # 2) 幻觉编造不存在的订单号 -> 强制 NEEDS_HUMAN_REVIEW
    diag_halluc = diag_ok.model_copy(update={"evidence_orders": ["ORD-FAKE-9999"]})
    res_halluc = audit_diagnosis(biz_engine, diag_halluc)
    assert res_halluc.passed is False
    assert res_halluc.route_status == "NEEDS_HUMAN_REVIEW"
    assert "HALLUCINATED_EVIDENCE" in res_halluc.audit_flags
    assert "order:ORD-FAKE-9999" in res_halluc.hallucinated_entities

    # 3) 缺少实体证据 -> 强制 NEEDS_HUMAN_REVIEW
    diag_empty = diag_ok.model_copy(update={"evidence_orders": [], "evidence_skus": []})
    res_empty = audit_diagnosis(biz_engine, diag_empty)
    assert res_empty.route_status == "NEEDS_HUMAN_REVIEW"
    assert "MISSING_EVIDENCE" in res_empty.audit_flags

    # 4) 子智能体结论冲突 -> 强制 NEEDS_HUMAN_REVIEW
    conflict_json = """{
      "root_cause_type": "WAREHOUSE_WRONG_SHIP",
      "summary": "子结论存在分歧",
      "confidence": 0.90,
      "evidence_orders": ["ORD-202611121000-WS00"],
      "evidence_skus": ["SKU-SHOE-002"],
      "recommended_action": "LOCK_WAREHOUSE_SKU",
      "subagent_findings": [
        {"agent_name": "数据分析助手", "claimed_root_cause": "FAKE_ORDER_SPIKE", "confidence": 0.8},
        {"agent_name": "客诉分析助手", "claimed_root_cause": "WAREHOUSE_WRONG_SHIP", "confidence": 0.85}
      ]
    }"""
    res_conflict = audit_diagnosis(biz_engine, parse_diagnosis_json(conflict_json))
    assert res_conflict.route_status == "NEEDS_HUMAN_REVIEW"
    assert "CONFLICTING_SUBAGENT_FINDINGS" in res_conflict.audit_flags

    # 5) 前置规则有高危异常但 Agent 说 NO_ACTION -> 冲突拦截
    no_action_diag = diag_ok.model_copy(update={"recommended_action": "NO_ACTION", "confidence": 0.95})
    res_pre_conflict = audit_diagnosis(
        biz_engine,
        no_action_diag,
        precheck_signals=[{"rule_id": "RETURN_RATE_SPIKE", "severity": "high"}],
    )
    assert res_pre_conflict.route_status == "NEEDS_HUMAN_REVIEW"
    assert "PRECHECK_SIGNAL_CONFLICT" in res_pre_conflict.audit_flags

    # 6) 熔断触发或无法解析 JSON -> FALLBACK_MANUAL
    res_tripped = audit_diagnosis(
        biz_engine,
        diag_ok,
        guard_summary={"tripped": True, "trips": [{"code": "REPEAT_CALL_TRIPPED"}]},
    )
    assert res_tripped.route_status == "FALLBACK_MANUAL"
    assert audit_diagnosis(biz_engine, None).route_status == "FALLBACK_MANUAL"
