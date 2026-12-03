"""客服工单与非结构化客诉分析工具（直连业务 DB，轻量高可控）。"""

from __future__ import annotations

from collections import Counter
from typing import Any

from langchain_core.tools import tool
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from api.monitor import monitor
from tools.db_tools import _get_active_engine

_ISSUE_THEME_KEYWORDS: dict[str, tuple[str, ...]] = {
    "发错货/发错尺码": ("发错", "尺码", "码数", "鞋盒", "条码", "颜色不对", "wrong"),
    "包装破损/物流异常": ("破损", "漏液", "压坏", "拦截", "丢件", "滞留", "超时"),
    "刷单/风控告警": ("刷单", "空包", "超低实付", "1元", "无真实物流"),
    "退款/对账争议": ("退款", "退货", "差价", "未结算", "少退"),
}


def _build_ticket_query(
    *,
    erp_sku: str,
    category: str,
    start_time: str,
    end_time: str,
    tenant_id: str,
) -> tuple[str, dict[str, Any]]:
    clauses = ["tenant_id = :tenant_id"]
    params: dict[str, Any] = {"tenant_id": tenant_id or "default"}
    if erp_sku.strip():
        clauses.append("erp_sku = :erp_sku")
        params["erp_sku"] = erp_sku.strip()
    if category.strip():
        clauses.append("category = :category")
        params["category"] = category.strip()
    if start_time.strip():
        clauses.append("created_at >= :start_time")
        params["start_time"] = start_time.strip()
    if end_time.strip():
        clauses.append("created_at <= :end_time")
        params["end_time"] = end_time.strip()
    where_sql = " AND ".join(clauses)
    return where_sql, params


@tool
def query_service_tickets(
    erp_sku: str = "",
    category: str = "",
    start_time: str = "",
    end_time: str = "",
    tenant_id: str = "default",
    limit: int = 30,
) -> str:
    """
    按 SKU、品类或时间范围检索客服工单原文（用于异常订单非结构化客诉取证）。
    :param erp_sku: 可选内部 ERP SKU（如 SKU-SHOE-002）
    :param category: 可选品类（如 运动鞋服）
    :param start_time: 可选起始时间（YYYY-MM-DD HH:MM:SS）
    :param end_time: 可选结束时间（YYYY-MM-DD HH:MM:SS）
    :param tenant_id: 租户 ID，默认 default
    :param limit: 返回条数上限，默认 30
    """
    monitor.report_tool(
        tool_name="客服工单查询工具：query_service_tickets",
        args={"erp_sku": erp_sku, "category": category, "start_time": start_time, "end_time": end_time},
    )
    try:
        safe_limit = max(1, min(int(limit), 100))
        where_sql, params = _build_ticket_query(
            erp_sku=erp_sku,
            category=category,
            start_time=start_time,
            end_time=end_time,
            tenant_id=tenant_id,
        )
        engine = _get_active_engine()
        with engine.connect() as conn:
            rows = (
                conn.execute(
                    text(
                        f"""
                    SELECT ticket_id, order_no, erp_sku, channel, issue_type, content, created_at
                    FROM service_tickets
                    WHERE {where_sql}
                    ORDER BY created_at DESC
                    LIMIT :lim
                    """
                    ),
                    {**params, "lim": safe_limit},
                )
                .mappings()
                .all()
            )
        if not rows:
            return "未查询到符合条件的客服工单记录。"
        lines = ["ticket_id,order_no,erp_sku,channel,issue_type,created_at,content"]
        for r in rows:
            clean_text = str(r["content"]).replace("\n", " ").replace(",", "，")
            lines.append(
                f"{r['ticket_id']},{r['order_no']},{r['erp_sku']},{r['channel']},"
                f"{r['issue_type']},{r['created_at']},{clean_text}"
            )
        return "\n".join(lines)
    except (SQLAlchemyError, ValueError) as exc:
        return f"查询客服工单异常：{exc}"


@tool
def cluster_ticket_issues(
    erp_sku: str = "",
    category: str = "",
    start_time: str = "",
    end_time: str = "",
    tenant_id: str = "default",
) -> str:
    """
    对符合条件的客服工单做确定性主题聚类统计，提炼主要客诉根因分布与关联订单号。
    """
    monitor.report_tool(
        tool_name="客服工单聚类工具：cluster_ticket_issues",
        args={"erp_sku": erp_sku, "category": category, "start_time": start_time, "end_time": end_time},
    )
    try:
        where_sql, params = _build_ticket_query(
            erp_sku=erp_sku,
            category=category,
            start_time=start_time,
            end_time=end_time,
            tenant_id=tenant_id,
        )
        engine = _get_active_engine()
        with engine.connect() as conn:
            rows = (
                conn.execute(
                    text(
                        f"""
                    SELECT ticket_id, order_no, erp_sku, issue_type, content
                    FROM service_tickets
                    WHERE {where_sql}
                    ORDER BY created_at DESC
                    LIMIT 200
                    """
                    ),
                    params,
                )
                .mappings()
                .all()
            )
        if not rows:
            return "当前筛选范围内无客服工单，无法归因客诉主题。"

        theme_counts: Counter[str] = Counter()
        theme_samples: dict[str, list[str]] = {}
        theme_orders: dict[str, list[str]] = {}
        sku_counts: Counter[str] = Counter()

        for r in rows:
            content = str(r["content"] or "")
            sku = str(r["erp_sku"] or "")
            if sku:
                sku_counts[sku] += 1
            matched_theme = "其他常规咨询"
            for theme, keywords in _ISSUE_THEME_KEYWORDS.items():
                if any(kw in content.lower() for kw in keywords):
                    matched_theme = theme
                    break
            theme_counts[matched_theme] += 1
            theme_samples.setdefault(matched_theme, [])
            if len(theme_samples[matched_theme]) < 3:
                theme_samples[matched_theme].append(content[:100])
            theme_orders.setdefault(matched_theme, [])
            ono = str(r["order_no"] or "").strip()
            if ono and ono not in theme_orders[matched_theme] and len(theme_orders[matched_theme]) < 5:
                theme_orders[matched_theme].append(ono)

        total = len(rows)
        lines = [f"共分析 {total} 条客服工单（涉及 SKU 分布：{dict(sku_counts.most_common(5))}）："]
        for theme, cnt in theme_counts.most_common():
            pct = round(cnt * 100.0 / total, 1)
            orders = ", ".join(theme_orders.get(theme, [])) or "无"
            samples = " | ".join(theme_samples.get(theme, []))
            lines.append(f"- 【{theme}】{cnt} 条（{pct}%），代表订单：{orders}，原声摘录：{samples}")
        return "\n".join(lines)
    except (SQLAlchemyError, ValueError) as exc:
        return f"聚类分析客服工单异常：{exc}"
