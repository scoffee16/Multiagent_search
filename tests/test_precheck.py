"""Phase 1 单测：双后端 db_tools、YAML 语义配置、故障注入与确定性前置引擎。"""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import text

from engine.config_loader import load_metrics_registry, load_patrol_rules, render_metrics_summary
from engine.db import create_biz_engine, ensure_demo_orders, init_biz_schema
from engine.precheck import run_precheck
from sim.fault_injector import inject_window, list_scenarios, seed_baseline_history
from tools.db_tools import execute_sql_query, get_table_data, list_sql_tables, validate_table_name


@pytest.fixture()
def isolated_sqlite_engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "test_biz.db"
    monkeypatch.setenv("DB_BACKEND", "sqlite")
    monkeypatch.setenv("BIZ_DB_PATH", str(db_file))
    monkeypatch.delenv("BIZ_DATABASE_URL", raising=False)
    engine = create_biz_engine(f"sqlite:///{db_file.as_posix()}", backend="sqlite")
    init_biz_schema(engine)
    return engine


def test_db_tools_sqlite_compat_and_table_guard(isolated_sqlite_engine):
    ensure_demo_orders(isolated_sqlite_engine)

    tables_out = list_sql_tables.invoke({})
    assert "orders" in tables_out
    assert "settlements" in tables_out

    sample_out = get_table_data.invoke("orders")
    assert "ORD2026001" in sample_out

    show_out = execute_sql_query.invoke("SHOW TABLES")
    assert "orders" in show_out

    desc_out = execute_sql_query.invoke("DESC orders")
    assert "order_no" in desc_out

    bad_table_out = get_table_data.invoke("orders; DROP TABLE orders")
    assert "查询出现异常" in bad_table_out
    assert "非法表名" in bad_table_out

    with pytest.raises(ValueError):
        validate_table_name("nonexistent_table", ["orders"])


def test_yaml_configs_load_and_render():
    metrics = load_metrics_registry()
    rules = load_patrol_rules()
    assert "gmv" in metrics.metrics
    assert "reconcile_diff_rate" in metrics.metrics
    assert rules.health_check.max_etl_lag_minutes > 0
    summary = render_metrics_summary(metrics)
    assert "reconcile_diff_rate" in summary
    assert "净销售额" in summary


def test_precheck_distinguishes_true_zero_and_etl_delay(isolated_sqlite_engine):
    anchor = "2026-11-10 10:00:00"
    seed_baseline_history(isolated_sqlite_engine, anchor, days=5, orders_per_day=8)

    # 1) 真 0 单：水位已同步至窗口结束，无数据写入
    inject_window(
        isolated_sqlite_engine,
        "2026-11-10 10:00:00",
        "2026-11-10 11:00:00",
        "true_zero",
    )
    res_zero = run_precheck(isolated_sqlite_engine, "2026-11-10 10:00:00", "2026-11-10 11:00:00")
    assert res_zero.decision == "NORMAL_SKIPPED"
    assert res_zero.reason == "TRUE_ZERO_ORDERS"
    assert res_zero.llm_required is False

    # 2) 上游 ETL 延迟（假空表）：水位滞后
    inject_window(
        isolated_sqlite_engine,
        "2026-11-10 11:00:00",
        "2026-11-10 12:00:00",
        "etl_delay",
    )
    res_delay = run_precheck(isolated_sqlite_engine, "2026-11-10 11:00:00", "2026-11-10 12:00:00")
    assert res_delay.decision == "PRECHECK_FAILED"
    assert res_delay.reason == "ETL_DELAY"
    assert res_delay.llm_required is False


def test_precheck_detects_schema_drift(tmp_path: Path):
    drift_db = tmp_path / "drift.db"
    engine = create_biz_engine(f"sqlite:///{drift_db.as_posix()}", backend="sqlite")
    with engine.begin() as conn:
        # 故意缺少 paid_amount / is_test 等必需字段
        conn.execute(text("CREATE TABLE orders (id INTEGER PRIMARY KEY, order_no TEXT)"))
    res = run_precheck(engine, "2026-11-10 10:00:00", "2026-11-10 11:00:00")
    assert res.decision == "PRECHECK_FAILED"
    assert res.reason == "SCHEMA_DRIFT"
    assert "orders" in res.health["missing_columns"]


def test_precheck_filters_normal_and_cleans_dirty_records(isolated_sqlite_engine):
    anchor = "2026-11-10 10:00:00"
    seed_baseline_history(isolated_sqlite_engine, anchor, days=5, orders_per_day=8)

    # 正常窗口直接跳过，不唤醒 LLM
    inject_window(isolated_sqlite_engine, "2026-11-10 10:00:00", "2026-11-10 11:00:00", "normal")
    res_normal = run_precheck(isolated_sqlite_engine, "2026-11-10 10:00:00", "2026-11-10 11:00:00")
    assert res_normal.decision == "NORMAL_SKIPPED"
    assert res_normal.llm_required is False

    # 纯脏数据（重复单 + 测试单 + 负金额）被确定性清洗后正常跳过，零 LLM 消耗
    inject_window(isolated_sqlite_engine, "2026-11-10 12:00:00", "2026-11-10 13:00:00", "dirty_records")
    res_dirty = run_precheck(isolated_sqlite_engine, "2026-11-10 12:00:00", "2026-11-10 13:00:00")
    assert res_dirty.decision == "NORMAL_SKIPPED"
    assert res_dirty.reason == "CLEANED_NO_ANOMALY"
    assert res_dirty.cleaning.duplicate_orders_removed == 1
    assert res_dirty.cleaning.test_orders_removed == 1
    assert res_dirty.cleaning.invalid_amount_removed == 1
    assert res_dirty.llm_required is False


@pytest.mark.parametrize(
    ("scenario", "expected_rule"),
    [
        ("sku_mapping_gap", "SKU_MAPPING_MISSING"),
        ("warehouse_wrong_ship", "RETURN_RATE_SPIKE"),
        ("fake_order_spike", "FAKE_ORDER_SPIKE"),
    ],
)
def test_precheck_triggers_agent_on_complex_anomalies(isolated_sqlite_engine, scenario: str, expected_rule: str):
    assert scenario in list_scenarios()
    anchor = "2026-11-10 10:00:00"
    seed_baseline_history(isolated_sqlite_engine, anchor, days=5, orders_per_day=8)

    inject_window(isolated_sqlite_engine, "2026-11-10 14:00:00", "2026-11-10 15:00:00", scenario)
    res = run_precheck(isolated_sqlite_engine, "2026-11-10 14:00:00", "2026-11-10 15:00:00")
    assert res.decision == "TRIGGER_AGENT"
    assert res.llm_required is True
    rule_ids = {s.rule_id for s in res.triggered_signals}
    assert expected_rule in rule_ids
