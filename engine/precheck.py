"""确定性规则前置引擎（纯 Python + SQL，零 LLM 调用）。

职责：
1. 数据健康检查（Schema Drift + 上游 ETL 水位延迟识别，区分“真 0 单”与“假空表”）；
2. 确定性脏数据清洗（按 order_no 去重、剔除测试单与负金额脏行，记录清洗明细）；
3. 指标计算与阈值初筛（正常窗口与纯规则可清洗窗口直接拦截跳过，仅复杂异动触发 Agent）。
"""

from __future__ import annotations

from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import Engine, inspect, text

from engine.config_loader import PatrolRulesConfig, load_patrol_rules


@dataclass
class CleaningReport:
    raw_orders: int = 0
    clean_orders: int = 0
    duplicate_orders_removed: int = 0
    test_orders_removed: int = 0
    invalid_amount_removed: int = 0
    null_category_flagged: int = 0


@dataclass
class TriggeredSignal:
    rule_id: str
    severity: str
    metric_name: str
    actual_value: float
    threshold: float
    summary: str
    affected_entities: dict[str, Any] = field(default_factory=dict)


@dataclass
class PrecheckResult:
    decision: str  # PRECHECK_FAILED | NORMAL_SKIPPED | TRIGGER_AGENT
    reason: str
    llm_required: bool
    tenant_id: str
    window_start: str
    window_end: str
    health: dict[str, Any] = field(default_factory=dict)
    cleaning: CleaningReport = field(default_factory=CleaningReport)
    metrics: dict[str, Any] = field(default_factory=dict)
    baseline: dict[str, Any] = field(default_factory=dict)
    triggered_signals: list[TriggeredSignal] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "decision": self.decision,
            "reason": self.reason,
            "llm_required": self.llm_required,
            "tenant_id": self.tenant_id,
            "window_start": self.window_start,
            "window_end": self.window_end,
            "health": self.health,
            "cleaning": asdict(self.cleaning),
            "metrics": self.metrics,
            "baseline": self.baseline,
            "triggered_signals": [asdict(s) for s in self.triggered_signals],
        }


def _parse_ts(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace(" ", "T"))


def _check_schema_and_watermarks(
    engine: Engine,
    *,
    tenant_id: str,
    window_end: str,
    rules: PatrolRulesConfig,
) -> tuple[bool, str, dict[str, Any]]:
    """检查必填表字段（Schema Drift）与上游 ETL 水位延迟。"""
    insp = inspect(engine)
    existing_tables = set(insp.get_table_names())
    missing_tables: list[str] = []
    missing_columns: dict[str, list[str]] = {}

    for tbl, req_cols in rules.health_check.required_columns.items():
        if tbl not in existing_tables:
            missing_tables.append(tbl)
            continue
        actual_cols = {col["name"] for col in insp.get_columns(tbl)}
        diff = [c for c in req_cols if c not in actual_cols]
        if diff:
            missing_columns[tbl] = diff

    if missing_tables or missing_columns:
        return (
            False,
            "SCHEMA_DRIFT",
            {"missing_tables": missing_tables, "missing_columns": missing_columns},
        )

    w_end_dt = _parse_ts(window_end)
    max_lag = timedelta(minutes=rules.health_check.max_etl_lag_minutes)
    lag_details: dict[str, Any] = {}

    with engine.connect() as conn:
        for tbl in rules.health_check.watermark_tables:
            row = (
                conn.execute(
                    text(
                        """
                    SELECT last_synced_at, sync_status, batch_rows
                    FROM etl_watermarks
                    WHERE tenant_id = :t AND table_name = :tbl
                    ORDER BY id DESC LIMIT 1
                    """
                    ),
                    {"t": tenant_id, "tbl": tbl},
                )
                .mappings()
                .first()
            )

            if row is None:
                lag_details[tbl] = {"status": "missing_watermark"}
                continue
            synced_dt = _parse_ts(str(row["last_synced_at"]))
            lag_minutes = round((w_end_dt - synced_dt).total_seconds() / 60.0, 1)
            if str(row["sync_status"]).lower() != "ok" or (w_end_dt - synced_dt) > max_lag:
                lag_details[tbl] = {
                    "last_synced_at": row["last_synced_at"],
                    "sync_status": row["sync_status"],
                    "lag_minutes": lag_minutes,
                }

    if lag_details:
        return False, "ETL_DELAY", {"watermarks": lag_details}

    return True, "HEALTH_OK", {"schema": "ok", "watermarks": "ok"}


def _clean_window_orders(
    raw_rows: list[dict[str, Any]],
    rules: PatrolRulesConfig,
) -> tuple[list[dict[str, Any]], CleaningReport]:
    """按配置规则做确定性去重、测试单剔除与脏金额过滤。"""
    report = CleaningReport(raw_orders=len(raw_rows))
    seen_order_nos: set[str] = set()
    clean_rows: list[dict[str, Any]] = []

    for row in raw_rows:
        order_no = str(row.get("order_no") or "").strip()
        if rules.cleaning.exclude_is_test and int(row.get("is_test") or 0) == 1:
            report.test_orders_removed += 1
            continue

        total_amount = row.get("total_amount")
        paid_amount = row.get("paid_amount")
        if rules.cleaning.reject_negative_amount and (
            total_amount is None or float(total_amount) < 0 or (paid_amount is not None and float(paid_amount) < 0)
        ):
            report.invalid_amount_removed += 1
            continue

        if rules.cleaning.require_non_null_category and not str(row.get("category") or "").strip():
            report.null_category_flagged += 1

        if order_no and order_no in seen_order_nos:
            report.duplicate_orders_removed += 1
            continue
        if order_no:
            seen_order_nos.add(order_no)

        clean_rows.append(row)

    report.clean_orders = len(clean_rows)
    return clean_rows, report


def _compute_baseline_stats(
    engine: Engine,
    *,
    tenant_id: str,
    window_start: str,
) -> dict[str, Any]:
    """计算过去 7 天各活跃日（日/批）的平均订单数与 GMV 作为基线。"""
    start_dt = _parse_ts(window_start)
    lookback_start = (start_dt - timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")
    with engine.connect() as conn:
        rows = (
            conn.execute(
                text(
                    """
                SELECT order_no, total_amount, created_at
                FROM orders
                WHERE tenant_id = :t
                  AND is_test = 0
                  AND total_amount >= 0
                  AND status NOT IN ('cancelled')
                  AND created_at >= :lb
                  AND created_at < :ws
                """
                ),
                {"t": tenant_id, "lb": lookback_start, "ws": window_start},
            )
            .mappings()
            .all()
        )

    seen: set[str] = set()
    per_day_orders: Counter[str] = Counter()
    per_day_gmv: Counter[str] = Counter()
    for r in rows:
        ono = str(r["order_no"])
        if ono in seen:
            continue
        seen.add(ono)
        day_key = str(r["created_at"])[:10]
        per_day_orders[day_key] += 1
        per_day_gmv[day_key] += float(r["total_amount"] or 0.0)

    active_days = len(per_day_orders)
    if active_days == 0:
        return {"active_days": 0, "avg_orders": 0.0, "avg_gmv": 0.0}

    return {
        "active_days": active_days,
        "avg_orders": round(sum(per_day_orders.values()) / active_days, 2),
        "avg_gmv": round(sum(per_day_gmv.values()) / active_days, 2),
    }


def run_precheck(
    engine: Engine,
    window_start: str,
    window_end: str,
    *,
    tenant_id: str = "default",
    rules: PatrolRulesConfig | None = None,
) -> PrecheckResult:
    """执行完整确定性前置巡检，决定跳过、预检失败告警或唤醒多 Agent 归因。"""
    cfg = rules or load_patrol_rules()

    # 1. 健康度检查（Schema Drift + ETL 水位）
    healthy, health_reason, health_detail = _check_schema_and_watermarks(
        engine,
        tenant_id=tenant_id,
        window_end=window_end,
        rules=cfg,
    )
    if not healthy:
        return PrecheckResult(
            decision="PRECHECK_FAILED",
            reason=health_reason,
            llm_required=False,
            tenant_id=tenant_id,
            window_start=window_start,
            window_end=window_end,
            health=health_detail,
        )

    # 2. 拉取窗口原始订单并做确定性清洗
    with engine.connect() as conn:
        raw_orders = [
            dict(r)
            for r in conn.execute(
                text(
                    """
                    SELECT * FROM orders
                    WHERE tenant_id = :t AND created_at >= :ws AND created_at <= :we
                    ORDER BY id ASC
                    """
                ),
                {"t": tenant_id, "ws": window_start, "we": window_end},
            )
            .mappings()
            .all()
        ]

    clean_orders, cleaning = _clean_window_orders(raw_orders, cfg)
    if not clean_orders:
        return PrecheckResult(
            decision="NORMAL_SKIPPED",
            reason="TRUE_ZERO_ORDERS",
            llm_required=False,
            tenant_id=tenant_id,
            window_start=window_start,
            window_end=window_end,
            health=health_detail,
            cleaning=cleaning,
            metrics={"order_count": 0, "gmv": 0.0, "net_sales": 0.0},
        )

    # 3. 关联结算、SKU 映射、WMS 物流计算确定性指标
    order_nos = [str(r["order_no"]) for r in clean_orders]
    valid_orders = [r for r in clean_orders if str(r.get("status") or "") != "cancelled"]
    order_count = len(valid_orders)
    gmv = round(sum(float(r["total_amount"] or 0.0) for r in valid_orders), 2)
    net_sales = round(
        sum(float(r["paid_amount"] or 0.0) for r in valid_orders if r.get("status") in {"completed", "paid"}),
        2,
    )
    refunded_orders = [r for r in valid_orders if r.get("status") == "refunded"]
    return_rate = round(len(refunded_orders) / order_count, 4) if order_count else 0.0

    with engine.connect() as conn:
        settle_rows = [
            dict(r)
            for r in conn.execute(
                text(
                    """
                    SELECT * FROM settlements
                    WHERE tenant_id = :t AND settled_at >= :ws AND settled_at <= :we
                    """
                ),
                {"t": tenant_id, "ws": window_start, "we": window_end},
            )
            .mappings()
            .all()
        ]
        mapping_rows = conn.execute(
            text("SELECT channel, platform_sku FROM sku_mapping WHERE tenant_id = :t"),
            {"t": tenant_id},
        ).all()
        wms_rows = [
            dict(r)
            for r in conn.execute(
                text(
                    """
                    SELECT * FROM wms_logistics
                    WHERE tenant_id = :t AND updated_at >= :ws AND updated_at <= :we
                    """
                ),
                {"t": tenant_id, "ws": window_start, "we": window_end},
            )
            .mappings()
            .all()
        ]

    # 按洁净订单号过滤结算（去重，防止重复推送订单放大差异）
    order_no_set = set(order_nos)
    seen_settle_orders: set[str] = set()
    clean_settles: list[dict[str, Any]] = []
    for s in settle_rows:
        ono = str(s.get("order_no") or "")
        if ono not in order_no_set or ono in seen_settle_orders:
            continue
        seen_settle_orders.add(ono)
        clean_settles.append(s)

    expected_paid = sum(float(r.get("paid_amount") or 0.0) for r in valid_orders)
    settled_sum = sum(
        float(s.get("net_settle_amount") or 0.0)
        + float(s.get("refund_amount") or 0.0)
        + float(s.get("platform_discount") or 0.0)
        for s in clean_settles
    )
    reconcile_diff_rate = round(abs(expected_paid - settled_sum) / expected_paid, 4) if expected_paid > 0 else 0.0

    mapped_pairs = {(str(r[0]), str(r[1])) for r in mapping_rows}
    unmapped_skus = sorted(
        {
            f"{s['channel']}:{s['platform_sku']}"
            for s in clean_settles
            if s.get("platform_sku") and (str(s["channel"]), str(s["platform_sku"])) not in mapped_pairs
        }
    )

    seen_wms_orders: set[str] = set()
    clean_wms: list[dict[str, Any]] = []
    for w in wms_rows:
        ono = str(w.get("order_no") or "")
        if ono and ono not in order_no_set:
            continue
        if ono and ono in seen_wms_orders:
            continue
        if ono:
            seen_wms_orders.add(ono)
        clean_wms.append(w)

    abnormal_wms = [w for w in clean_wms if w.get("ship_status") in {"wrong_sku", "lost", "delayed"}]
    wms_abnormal_rate = round(len(abnormal_wms) / len(clean_wms), 4) if clean_wms else 0.0
    no_logistics_wms = [
        w for w in clean_wms if w.get("ship_status") == "none" or not str(w.get("tracking_no") or "").strip()
    ]
    no_logistics_ratio = round(len(no_logistics_wms) / len(clean_wms), 4) if clean_wms else 0.0

    th = cfg.anomaly_thresholds
    low_paid_orders = [
        r
        for r in valid_orders
        if float(r.get("total_amount") or 0.0) > 0
        and (float(r.get("paid_amount") or 0.0) / float(r["total_amount"])) <= th.low_paid_discount_threshold
    ]
    low_paid_ratio = round(len(low_paid_orders) / order_count, 4) if order_count else 0.0

    baseline = _compute_baseline_stats(engine, tenant_id=tenant_id, window_start=window_start)
    volume_mult = round(order_count / baseline["avg_orders"], 2) if baseline["avg_orders"] > 0 else 1.0
    gmv_change_pct = round((gmv - baseline["avg_gmv"]) / baseline["avg_gmv"], 4) if baseline["avg_gmv"] > 0 else 0.0

    metrics = {
        "order_count": order_count,
        "gmv": gmv,
        "net_sales": net_sales,
        "return_rate": return_rate,
        "reconcile_diff_rate": reconcile_diff_rate,
        "unmapped_sku_count": len(unmapped_skus),
        "wms_abnormal_rate": wms_abnormal_rate,
        "no_logistics_ratio": no_logistics_ratio,
        "low_paid_ratio": low_paid_ratio,
        "volume_multiplier": volume_mult,
        "gmv_change_pct": gmv_change_pct,
    }

    # 4. 阈值规则评估
    signals: list[TriggeredSignal] = []

    if baseline["avg_orders"] >= th.min_baseline_orders and gmv_change_pct <= th.gmv_drop_pct:
        signals.append(
            TriggeredSignal(
                rule_id="GMV_DROP",
                severity="high",
                metric_name="gmv_change_pct",
                actual_value=gmv_change_pct,
                threshold=th.gmv_drop_pct,
                summary=f"GMV 环比基线下跌 {abs(gmv_change_pct) * 100:.1f}%（当前 {gmv}，基线均值 {baseline['avg_gmv']}）",
            )
        )

    if order_count >= th.min_window_orders_for_rate and return_rate >= th.return_rate_spike:
        sku_counter = Counter(str(r.get("sku_code") or "") for r in refunded_orders)
        wh_counter = Counter(str(r.get("warehouse_id") or "") for r in refunded_orders)
        signals.append(
            TriggeredSignal(
                rule_id="RETURN_RATE_SPIKE",
                severity="high",
                metric_name="return_rate",
                actual_value=return_rate,
                threshold=th.return_rate_spike,
                summary=f"退货率飙升至 {return_rate * 100:.1f}%（阈值 {th.return_rate_spike * 100:.1f}%）",
                affected_entities={
                    "top_skus": [k for k, _ in sku_counter.most_common(3)],
                    "top_warehouses": [k for k, _ in wh_counter.most_common(3)],
                    "sample_orders": [r["order_no"] for r in refunded_orders[:5]],
                },
            )
        )

    if reconcile_diff_rate >= th.reconcile_diff_rate:
        signals.append(
            TriggeredSignal(
                rule_id="RECONCILE_MISMATCH",
                severity="high",
                metric_name="reconcile_diff_rate",
                actual_value=reconcile_diff_rate,
                threshold=th.reconcile_diff_rate,
                summary=f"三方对账差异率 {reconcile_diff_rate * 100:.2f}% 超阈值（订单实付 {expected_paid:.2f} vs 结算 {settled_sum:.2f}）",
            )
        )

    if len(unmapped_skus) >= th.sku_mapping_missing_count:
        signals.append(
            TriggeredSignal(
                rule_id="SKU_MAPPING_MISSING",
                severity="medium",
                metric_name="unmapped_sku_count",
                actual_value=float(len(unmapped_skus)),
                threshold=float(th.sku_mapping_missing_count),
                summary=f"发现 {len(unmapped_skus)} 个平台 SKU 缺失 ERP 映射：{', '.join(unmapped_skus[:5])}",
                affected_entities={"unmapped_skus": unmapped_skus},
            )
        )

    if wms_abnormal_rate >= th.wms_abnormal_ship_rate:
        wh_sku = Counter(f"{w['warehouse_id']}:{w['erp_sku']}:{w['ship_status']}" for w in abnormal_wms)
        signals.append(
            TriggeredSignal(
                rule_id="WMS_ABNORMAL_SHIP",
                severity="high",
                metric_name="wms_abnormal_ship_rate",
                actual_value=wms_abnormal_rate,
                threshold=th.wms_abnormal_ship_rate,
                summary=f"WMS 异常履约占比达 {wms_abnormal_rate * 100:.1f}%",
                affected_entities={"top_warehouse_sku": [k for k, _ in wh_sku.most_common(3)]},
            )
        )

    if (
        baseline["avg_orders"] >= th.min_baseline_orders
        and volume_mult >= th.fake_order_volume_multiplier
        and (low_paid_ratio >= th.fake_order_low_paid_ratio or no_logistics_ratio >= th.fake_order_no_logistics_ratio)
    ):
        signals.append(
            TriggeredSignal(
                rule_id="FAKE_ORDER_SPIKE",
                severity="high",
                metric_name="volume_multiplier",
                actual_value=volume_mult,
                threshold=th.fake_order_volume_multiplier,
                summary=(
                    f"疑似刷单脉冲：单量暴增 {volume_mult}x，"
                    f"低实付占比 {low_paid_ratio * 100:.1f}%，无物流占比 {no_logistics_ratio * 100:.1f}%"
                ),
                affected_entities={"sample_orders": [r["order_no"] for r in low_paid_orders[:5]]},
            )
        )

    if not signals:
        reason = (
            "CLEANED_NO_ANOMALY"
            if (cleaning.duplicate_orders_removed or cleaning.test_orders_removed or cleaning.invalid_amount_removed)
            else "WITHIN_NORMAL_THRESHOLD"
        )
        return PrecheckResult(
            decision="NORMAL_SKIPPED",
            reason=reason,
            llm_required=False,
            tenant_id=tenant_id,
            window_start=window_start,
            window_end=window_end,
            health=health_detail,
            cleaning=cleaning,
            metrics=metrics,
            baseline=baseline,
        )

    return PrecheckResult(
        decision="TRIGGER_AGENT",
        reason="ANOMALY_DETECTED",
        llm_required=True,
        tenant_id=tenant_id,
        window_start=window_start,
        window_end=window_end,
        health=health_detail,
        cleaning=cleaning,
        metrics=metrics,
        baseline=baseline,
        triggered_signals=signals,
    )
