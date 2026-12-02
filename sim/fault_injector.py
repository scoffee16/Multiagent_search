"""多源业务数据与故障注入模拟器（OMS / 财务结算 / SKU映射 / WMS / 客服工单）。

提供两类能力：
1. seed_baseline_history：生成多日历史正常基线窗口，供环比、基线对比与回归测试使用；
2. inject_window：按时间片注入正常流量或 7 类典型生产故障剧本（通过注册表可扩展）。
"""

from __future__ import annotations

import random
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import Engine, text

from engine.db import init_biz_schema

DEFAULT_CATALOG: list[dict[str, Any]] = [
    {
        "erp_sku": "SKU-3C-001",
        "product_name": "无线降噪耳机 Pro",
        "category": "数码电子",
        "price": 799.0,
        "warehouse_id": "WH-EAST",
    },
    {
        "erp_sku": "SKU-SHOE-002",
        "product_name": "轻量跑鞋 Ultraboost",
        "category": "运动鞋服",
        "price": 599.0,
        "warehouse_id": "WH-NORTH",
    },
    {
        "erp_sku": "SKU-HOME-001",
        "product_name": "智能无线吸尘器",
        "category": "生活家电",
        "price": 1299.0,
        "warehouse_id": "WH-EAST",
    },
    {
        "erp_sku": "SKU-BEAUTY-001",
        "product_name": "修护精华露 50ml",
        "category": "美妆护肤",
        "price": 460.0,
        "warehouse_id": "WH-SOUTH",
    },
]

CHANNELS: tuple[str, ...] = ("taobao", "douyin", "jd")


@dataclass
class InjectionSummary:
    scenario: str
    window_start: str
    window_end: str
    tenant_id: str
    orders_inserted: int = 0
    settlements_inserted: int = 0
    wms_inserted: int = 0
    tickets_inserted: int = 0
    notes: list[str] = field(default_factory=list)


def _parse_ts(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace(" ", "T"))


def _fmt_ts(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _upsert_watermark(
    conn: Any,
    *,
    tenant_id: str,
    table_name: str,
    last_synced_at: str,
    sync_status: str,
    batch_rows: int,
) -> None:
    conn.execute(
        text("DELETE FROM etl_watermarks WHERE tenant_id = :t AND table_name = :tbl"),
        {"t": tenant_id, "tbl": table_name},
    )
    conn.execute(
        text(
            """
            INSERT INTO etl_watermarks (tenant_id, table_name, last_synced_at, sync_status, batch_rows, updated_at)
            VALUES (:t, :tbl, :synced, :st, :rows, :synced)
            """
        ),
        {
            "t": tenant_id,
            "tbl": table_name,
            "synced": last_synced_at,
            "st": sync_status,
            "rows": batch_rows,
        },
    )


def ensure_sku_mappings(engine: Engine, *, tenant_id: str = "default") -> int:
    """初始化标准跨渠道 SKU 映射表，返回插入条数。"""
    init_biz_schema(engine)
    now_str = _fmt_ts(datetime.now())
    inserted = 0
    with engine.begin() as conn:
        for item in DEFAULT_CATALOG:
            for ch in CHANNELS:
                plat_sku = f"{ch[:2].upper()}-{item['erp_sku']}"
                exists = conn.execute(
                    text(
                        """
                        SELECT COUNT(*) FROM sku_mapping
                        WHERE tenant_id = :t AND channel = :ch AND platform_sku = :ps
                        """
                    ),
                    {"t": tenant_id, "ch": ch, "ps": plat_sku},
                ).scalar_one()
                if int(exists or 0) > 0:
                    continue
                conn.execute(
                    text(
                        """
                        INSERT INTO sku_mapping (
                            tenant_id, channel, platform_sku, erp_sku,
                            product_name, category, warehouse_id, updated_at
                        ) VALUES (
                            :t, :ch, :ps, :erp, :pname, :cat, :wh, :u
                        )
                        """
                    ),
                    {
                        "t": tenant_id,
                        "ch": ch,
                        "ps": plat_sku,
                        "erp": item["erp_sku"],
                        "pname": item["product_name"],
                        "cat": item["category"],
                        "wh": item["warehouse_id"],
                        "u": now_str,
                    },
                )
                inserted += 1
    return inserted


def _insert_clean_order_bundle(
    conn: Any,
    *,
    tenant_id: str,
    order_no: str,
    item: dict[str, Any],
    channel: str,
    qty: int,
    created_at: str,
    status: str = "completed",
    paid_amount: float | None = None,
    ship_status: str = "normal",
    tracking_no: str | None = None,
    platform_sku_override: str | None = None,
    settle_status: str = "matched",
    settle_net_override: float | None = None,
    refund_amount: float = 0.0,
    is_test: int = 0,
    category_override: str | None = "__KEEP__",
) -> None:
    total = round(float(item["price"]) * qty, 2)
    paid = total if paid_amount is None else round(float(paid_amount), 2)
    cat = item["category"] if category_override == "__KEEP__" else category_override
    plat_sku = platform_sku_override or f"{channel[:2].upper()}-{item['erp_sku']}"

    conn.execute(
        text(
            """
            INSERT INTO orders (
                tenant_id, order_no, sku_code, product_name, category, channel,
                price, quantity, total_amount, paid_amount, customer_name,
                warehouse_id, status, is_test, created_at, updated_at
            ) VALUES (
                :t, :ono, :sku, :pname, :cat, :ch,
                :price, :qty, :tot, :paid, :cust,
                :wh, :st, :is_test, :cat_ts, :cat_ts
            )
            """
        ),
        {
            "t": tenant_id,
            "ono": order_no,
            "sku": item["erp_sku"],
            "pname": item["product_name"],
            "cat": cat,
            "ch": channel,
            "price": item["price"],
            "qty": qty,
            "tot": total,
            "paid": paid,
            "cust": f"客户_{order_no[-4:]}",
            "wh": item["warehouse_id"],
            "st": status,
            "is_test": is_test,
            "cat_ts": created_at,
        },
    )

    net_settle = round(paid - refund_amount, 2) if settle_net_override is None else round(settle_net_override, 2)
    conn.execute(
        text(
            """
            INSERT INTO settlements (
                tenant_id, settle_id, order_no, platform_sku, channel,
                gross_amount, platform_discount, refund_amount, net_settle_amount,
                settle_month, status, settled_at, updated_at
            ) VALUES (
                :t, :sid, :ono, :psku, :ch,
                :gross, 0.0, :refund, :net,
                :smonth, :sst, :sat, :sat
            )
            """
        ),
        {
            "t": tenant_id,
            "sid": f"SET-{order_no}",
            "ono": order_no,
            "psku": plat_sku,
            "ch": channel,
            "gross": paid,
            "refund": round(refund_amount, 2),
            "net": net_settle,
            "smonth": created_at[:7],
            "sst": settle_status,
            "sat": created_at,
        },
    )

    tno = f"TRK-{order_no}" if tracking_no is None else tracking_no
    conn.execute(
        text(
            """
            INSERT INTO wms_logistics (
                tenant_id, warehouse_id, erp_sku, order_no, stock_qty, locked_qty,
                ship_status, tracking_no, updated_at
            ) VALUES (
                :t, :wh, :sku, :ono, 120, 0, :sst, :tno, :uts
            )
            """
        ),
        {
            "t": tenant_id,
            "wh": item["warehouse_id"],
            "sku": item["erp_sku"],
            "ono": order_no,
            "sst": ship_status,
            "tno": tno,
            "uts": created_at,
        },
    )


def seed_baseline_history(
    engine: Engine,
    anchor_time: str,
    *,
    days: int = 7,
    orders_per_day: int = 10,
    tenant_id: str = "default",
    seed: int = 42,
) -> int:
    """在 anchor_time 之前写入多天干净基线数据，便于环比和基线样本对比。"""
    init_biz_schema(engine)
    ensure_sku_mappings(engine, tenant_id=tenant_id)
    rng = random.Random(seed)
    anchor = _parse_ts(anchor_time)
    inserted = 0

    with engine.begin() as conn:
        for d in range(days, 0, -1):
            day_dt = anchor - timedelta(days=d)
            for idx in range(orders_per_day):
                ts = _fmt_ts(day_dt.replace(hour=10, minute=(idx * 4) % 55, second=0))
                item = DEFAULT_CATALOG[(d + idx) % len(DEFAULT_CATALOG)]
                channel = CHANNELS[(d + idx) % len(CHANNELS)]
                qty = rng.choice([1, 1, 2])
                order_no = f"BASE-{day_dt.strftime('%Y%m%d')}-{idx:03d}"
                _insert_clean_order_bundle(
                    conn,
                    tenant_id=tenant_id,
                    order_no=order_no,
                    item=item,
                    channel=channel,
                    qty=qty,
                    created_at=ts,
                )
                inserted += 1
        _upsert_watermark(
            conn,
            tenant_id=tenant_id,
            table_name="orders",
            last_synced_at=_fmt_ts(anchor - timedelta(minutes=5)),
            sync_status="ok",
            batch_rows=inserted,
        )
        _upsert_watermark(
            conn,
            tenant_id=tenant_id,
            table_name="settlements",
            last_synced_at=_fmt_ts(anchor - timedelta(minutes=5)),
            sync_status="ok",
            batch_rows=inserted,
        )
    return inserted


def _handle_normal(
    conn: Any,
    *,
    w_start: datetime,
    w_end: datetime,
    tenant_id: str,
    rng: random.Random,
    summary: InjectionSummary,
    count: int = 10,
) -> None:
    prefix = w_start.strftime("%Y%m%d%H%M")
    for idx in range(count):
        ts = _fmt_ts(w_start + timedelta(minutes=(idx * 4) % 55))
        item = DEFAULT_CATALOG[idx % len(DEFAULT_CATALOG)]
        ch = CHANNELS[idx % len(CHANNELS)]
        order_no = f"ORD-{prefix}-N{idx:03d}"
        _insert_clean_order_bundle(
            conn,
            tenant_id=tenant_id,
            order_no=order_no,
            item=item,
            channel=ch,
            qty=rng.choice([1, 1, 2]),
            created_at=ts,
        )
        summary.orders_inserted += 1
        summary.settlements_inserted += 1
        summary.wms_inserted += 1

    sync_ts = _fmt_ts(w_end)
    _upsert_watermark(
        conn, tenant_id=tenant_id, table_name="orders", last_synced_at=sync_ts, sync_status="ok", batch_rows=count
    )
    _upsert_watermark(
        conn, tenant_id=tenant_id, table_name="settlements", last_synced_at=sync_ts, sync_status="ok", batch_rows=count
    )
    summary.notes.append("正常时间片：订单、结算、WMS 全链路对齐")


def _handle_true_zero(
    conn: Any,
    *,
    w_start: datetime,
    w_end: datetime,
    tenant_id: str,
    rng: random.Random,
    summary: InjectionSummary,
) -> None:
    sync_ts = _fmt_ts(w_end)
    _upsert_watermark(
        conn, tenant_id=tenant_id, table_name="orders", last_synced_at=sync_ts, sync_status="ok", batch_rows=0
    )
    _upsert_watermark(
        conn, tenant_id=tenant_id, table_name="settlements", last_synced_at=sync_ts, sync_status="ok", batch_rows=0
    )
    summary.notes.append("业务真 0 单：上游水位已正常推进至窗口结束，无数据写入")


def _handle_etl_delay(
    conn: Any,
    *,
    w_start: datetime,
    w_end: datetime,
    tenant_id: str,
    rng: random.Random,
    summary: InjectionSummary,
) -> None:
    lag_ts = _fmt_ts(w_start - timedelta(hours=2))
    _upsert_watermark(
        conn, tenant_id=tenant_id, table_name="orders", last_synced_at=lag_ts, sync_status="delayed", batch_rows=0
    )
    _upsert_watermark(
        conn, tenant_id=tenant_id, table_name="settlements", last_synced_at=lag_ts, sync_status="delayed", batch_rows=0
    )
    summary.notes.append(f"上游 ETL 延迟（假空表）：水位停留在 {lag_ts}，滞后当前窗口")


def _handle_sku_mapping_gap(
    conn: Any,
    *,
    w_start: datetime,
    w_end: datetime,
    tenant_id: str,
    rng: random.Random,
    summary: InjectionSummary,
) -> None:
    _handle_normal(conn, w_start=w_start, w_end=w_end, tenant_id=tenant_id, rng=rng, summary=summary, count=6)
    prefix = w_start.strftime("%Y%m%d%H%M")
    for idx in range(4):
        ts = _fmt_ts(w_start + timedelta(minutes=30 + idx * 5))
        order_no = f"ORD-{prefix}-MAP{idx:02d}"
        item = DEFAULT_CATALOG[0]
        _insert_clean_order_bundle(
            conn,
            tenant_id=tenant_id,
            order_no=order_no,
            item=item,
            channel="douyin",
            qty=1,
            created_at=ts,
            platform_sku_override=f"DY-UNMAPPED-99{idx}",
            settle_status="disputed",
            settle_net_override=round(item["price"] * 0.72, 2),
        )
        summary.orders_inserted += 1
        summary.settlements_inserted += 1
        summary.wms_inserted += 1
    summary.notes.append("注入 4 笔抖音新品 SKU 映射缺失订单及结算差异")


def _handle_dirty_records(
    conn: Any,
    *,
    w_start: datetime,
    w_end: datetime,
    tenant_id: str,
    rng: random.Random,
    summary: InjectionSummary,
) -> None:
    _handle_normal(conn, w_start=w_start, w_end=w_end, tenant_id=tenant_id, rng=rng, summary=summary, count=6)
    prefix = w_start.strftime("%Y%m%d%H%M")
    item = DEFAULT_CATALOG[2]
    ts = _fmt_ts(w_start + timedelta(minutes=20))

    # 1) 重复推送同一订单号
    dup_no = f"ORD-{prefix}-DUP01"
    for _ in range(2):
        _insert_clean_order_bundle(
            conn,
            tenant_id=tenant_id,
            order_no=dup_no,
            item=item,
            channel="taobao",
            qty=1,
            created_at=ts,
        )
        summary.orders_inserted += 1
        summary.settlements_inserted += 1
        summary.wms_inserted += 1

    # 2) 内部测试单
    _insert_clean_order_bundle(
        conn,
        tenant_id=tenant_id,
        order_no=f"ORD-{prefix}-TEST01",
        item=item,
        channel="taobao",
        qty=1,
        created_at=ts,
        is_test=1,
    )
    summary.orders_inserted += 1

    # 3) 异常负金额 + NULL 品类脏行
    conn.execute(
        text(
            """
            INSERT INTO orders (
                tenant_id, order_no, sku_code, product_name, category, channel,
                price, quantity, total_amount, paid_amount, customer_name,
                warehouse_id, status, is_test, created_at, updated_at
            ) VALUES (
                :t, :ono, 'SKU-BAD', '脏数据异常单', NULL, 'taobao',
                -199.0, 1, -199.0, -199.0, '异常用户', 'WH-EAST', 'completed', 0, :ts, :ts
            )
            """
        ),
        {"t": tenant_id, "ono": f"ORD-{prefix}-NEG01", "ts": ts},
    )
    summary.orders_inserted += 1
    summary.notes.append("注入重复订单推送、内部测试单、负金额与 NULL 品类脏数据")


def _handle_warehouse_wrong_ship(
    conn: Any,
    *,
    w_start: datetime,
    w_end: datetime,
    tenant_id: str,
    rng: random.Random,
    summary: InjectionSummary,
) -> None:
    _handle_normal(conn, w_start=w_start, w_end=w_end, tenant_id=tenant_id, rng=rng, summary=summary, count=5)
    prefix = w_start.strftime("%Y%m%d%H%M")
    shoe_item = DEFAULT_CATALOG[1]  # SKU-SHOE-002 / WH-NORTH
    complaints = [
        "买的42码跑鞋仓库发成了39码，已经申请退货",
        "WH-NORTH发货发错尺码，鞋盒标签和实物对不上",
        "连续两单SKU-SHOE-002都发错颜色和码数，要求尽快核查仓库",
        "收到货尺码不对，客服说北方仓这批分拣贴错条码了",
        "发错尺码导致退货，物流显示异常拦截",
    ]
    for idx, msg in enumerate(complaints):
        ts = _fmt_ts(w_start + timedelta(minutes=15 + idx * 7))
        order_no = f"ORD-{prefix}-WS{idx:02d}"
        _insert_clean_order_bundle(
            conn,
            tenant_id=tenant_id,
            order_no=order_no,
            item=shoe_item,
            channel="douyin",
            qty=1,
            created_at=ts,
            status="refunded",
            ship_status="wrong_sku",
            refund_amount=float(shoe_item["price"]),
            settle_status="disputed",
        )
        conn.execute(
            text(
                """
                INSERT INTO service_tickets (
                    tenant_id, ticket_id, order_no, erp_sku, channel,
                    category, issue_type, content, created_at, updated_at
                ) VALUES (
                    :t, :tid, :ono, :sku, 'douyin',
                    :cat, 'wrong_shipment', :content, :ts, :ts
                )
                """
            ),
            {
                "t": tenant_id,
                "tid": f"TKT-{prefix}-WS{idx:02d}",
                "ono": order_no,
                "sku": shoe_item["erp_sku"],
                "cat": shoe_item["category"],
                "content": msg,
                "ts": ts,
            },
        )
        summary.orders_inserted += 1
        summary.settlements_inserted += 1
        summary.wms_inserted += 1
        summary.tickets_inserted += 1
    summary.notes.append("注入 WH-NORTH / SKU-SHOE-002 错发导致退货飙升与对应客诉")


def _handle_fake_order_spike(
    conn: Any,
    *,
    w_start: datetime,
    w_end: datetime,
    tenant_id: str,
    rng: random.Random,
    summary: InjectionSummary,
) -> None:
    _handle_normal(conn, w_start=w_start, w_end=w_end, tenant_id=tenant_id, rng=rng, summary=summary, count=4)
    prefix = w_start.strftime("%Y%m%d%H%M")
    item = DEFAULT_CATALOG[3]  # 美妆精华 460
    for idx in range(26):
        ts = _fmt_ts(w_start + timedelta(minutes=10 + (idx % 45)))
        order_no = f"ORD-{prefix}-FK{idx:03d}"
        _insert_clean_order_bundle(
            conn,
            tenant_id=tenant_id,
            order_no=order_no,
            item=item,
            channel="douyin",
            qty=2,
            created_at=ts,
            paid_amount=1.0,
            ship_status="none",
            tracking_no="",
            settle_status="pending",
            settle_net_override=1.0,
        )
        summary.orders_inserted += 1
        summary.settlements_inserted += 1
        summary.wms_inserted += 1
    conn.execute(
        text(
            """
            INSERT INTO service_tickets (
                tenant_id, ticket_id, order_no, erp_sku, channel,
                category, issue_type, content, created_at, updated_at
            ) VALUES (
                :t, :tid, :ono, :sku, 'douyin',
                :cat, 'risk_alert', '监控发现同批次超低实付1元空包刷单脉冲，无真实物流轨迹', :ts, :ts
            )
            """
        ),
        {
            "t": tenant_id,
            "tid": f"TKT-{prefix}-FK01",
            "ono": f"ORD-{prefix}-FK000",
            "sku": item["erp_sku"],
            "cat": item["category"],
            "ts": _fmt_ts(w_start + timedelta(minutes=30)),
        },
    )
    summary.tickets_inserted += 1
    sync_ts = _fmt_ts(w_end)
    _upsert_watermark(
        conn, tenant_id=tenant_id, table_name="orders", last_synced_at=sync_ts, sync_status="ok", batch_rows=30
    )
    _upsert_watermark(
        conn, tenant_id=tenant_id, table_name="settlements", last_synced_at=sync_ts, sync_status="ok", batch_rows=30
    )
    summary.notes.append("注入 26 笔低实付无物流刷单脉冲（伪GMV暴涨）")


ScenarioHandler = Callable[..., None]

_SCENARIO_HANDLERS: dict[str, ScenarioHandler] = {
    "normal": _handle_normal,
    "true_zero": _handle_true_zero,
    "etl_delay": _handle_etl_delay,
    "sku_mapping_gap": _handle_sku_mapping_gap,
    "dirty_records": _handle_dirty_records,
    "warehouse_wrong_ship": _handle_warehouse_wrong_ship,
    "fake_order_spike": _handle_fake_order_spike,
}


def register_scenario(name: str, handler: ScenarioHandler) -> None:
    """扩展点：注册自定义故障注入剧本。"""
    _SCENARIO_HANDLERS[name] = handler


def list_scenarios() -> list[str]:
    return sorted(_SCENARIO_HANDLERS.keys())


def inject_window(
    engine: Engine,
    window_start: str,
    window_end: str,
    scenario: str,
    *,
    tenant_id: str = "default",
    seed: int = 42,
) -> InjectionSummary:
    """向指定时间窗注入一类业务/故障剧本。"""
    if scenario not in _SCENARIO_HANDLERS:
        raise ValueError(f"未知故障剧本：{scenario}，可选：{', '.join(list_scenarios())}")

    init_biz_schema(engine)
    ensure_sku_mappings(engine, tenant_id=tenant_id)
    w_start = _parse_ts(window_start)
    w_end = _parse_ts(window_end)
    rng = random.Random(seed)
    summary = InjectionSummary(
        scenario=scenario,
        window_start=_fmt_ts(w_start),
        window_end=_fmt_ts(w_end),
        tenant_id=tenant_id,
    )

    handler = _SCENARIO_HANDLERS[scenario]
    with engine.begin() as conn:
        handler(
            conn,
            w_start=w_start,
            w_end=w_end,
            tenant_id=tenant_id,
            rng=rng,
            summary=summary,
        )
    return summary
