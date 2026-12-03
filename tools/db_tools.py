# --- 允许直接运行本文件（python tools/db_tools.py）：把项目根目录加入 sys.path ---
if __name__ == "__main__" and __package__ in (None, ""):
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import os
import re

from dotenv import load_dotenv
from langchain_core.tools import tool
from sqlalchemy import inspect, text
from sqlalchemy.exc import SQLAlchemyError

from agent.guard import get_execution_guard
from api.monitor import monitor
from engine.config_loader import load_metrics_registry, render_metrics_summary
from engine.db import build_db_url, create_biz_engine, ensure_demo_orders, get_db_backend, init_biz_schema

load_dotenv()

MAX_QUERY_ROWS = 100
_SAFE_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_mysql_schema_ready = False


def get_db_config():
    """获取当前数据库配置（兼容 SQLite 与 MySQL）。"""
    backend = get_db_backend()
    if backend == "sqlite":
        return {"backend": "sqlite", "url": str(build_db_url("sqlite"))}

    config = {
        "backend": "mysql",
        "host": os.getenv("MYSQL_HOST", "localhost"),
        "port": int(os.getenv("MYSQL_PORT", "3306")),
        "user": os.getenv("MYSQL_USER"),
        "password": os.getenv("MYSQL_PASSWORD"),
        "database": os.getenv("MYSQL_DATABASE"),
        "charset": os.getenv("MYSQL_CHARSET", "utf8mb4"),
        "collation": os.getenv("MYSQL_COLLATION", "utf8mb4_unicode_ci"),
        "autocommit": True,
        "connection_timeout": int(os.getenv("MYSQL_TIMEOUT", "10")),
        "sql_mode": os.getenv("MYSQL_SQL_MODE", "TRADITIONAL"),
    }
    config = {k: v for k, v in config.items() if v is not None}

    required_keys = ["user", "password", "database"]
    missing_keys = [k for k in required_keys if k not in config]
    if missing_keys:
        raise ValueError(f"缺失数据库核心配置：{', '.join(missing_keys)}")

    return config


def _get_active_engine():
    """根据当前配置创建业务数据库 Engine，并按需幂等初始化演示库与多源表。"""
    global _mysql_schema_ready
    cfg = get_db_config()
    if cfg.get("backend") == "sqlite":
        engine = create_biz_engine(cfg["url"], backend="sqlite")
        ensure_demo_orders(engine)
        return engine
    engine = create_biz_engine(backend="mysql")
    if not _mysql_schema_ready:
        init_biz_schema(engine)
        _mysql_schema_ready = True
    return engine


# ======================== SQL 只读守卫 ========================
# SQL 由模型自己拼，prompt 里的“只许查询”约束靠不住，这里做一层硬拦截：
#   1) 只放行 SELECT / WITH / SHOW / DESC(RIBE) / EXPLAIN
#   2) 禁止多语句（分号拼接）
#   3) 剥离字符串字面量与注释后再查写操作关键字，避免 'update' 出现在数据里被误杀
_ALLOWED_SQL_PREFIXES = ("select", "with", "show", "desc", "describe", "explain")
_FORBIDDEN_SQL_KEYWORDS = (
    "insert", "update", "delete", "drop", "alter", "truncate", "create",
    "replace", "rename", "grant", "revoke", "call", "lock", "unlock",
    "load", "outfile", "dumpfile",
)


def _strip_sql_literals(sql: str) -> str:
    """把字符串字面量、反引号标识符、注释替换成空格，返回仅含代码骨架的 SQL。"""
    out: list[str] = []
    i, n = 0, len(sql)
    while i < n:
        ch = sql[i]
        if ch in ("'", '"', "`"):
            quote = ch
            i += 1
            while i < n:
                if sql[i] == "\\" and i + 1 < n:
                    i += 2
                    continue
                if sql[i] == quote:
                    if i + 1 < n and sql[i + 1] == quote:  # '' / "" 转义
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            out.append(" ")
        elif sql.startswith("--", i) or ch == "#":
            nl = sql.find("\n", i)
            i = n if nl == -1 else nl
            out.append(" ")
        elif sql.startswith("/*", i):
            end = sql.find("*/", i + 2)
            i = n if end == -1 else end + 2
            out.append(" ")
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def assert_read_only_sql(query: str) -> str:
    """校验 SQL 为单条只读语句；不合法抛 ValueError，合法返回去掉尾部空语句的 SQL。"""
    if not isinstance(query, str) or not query.strip():
        raise ValueError("SQL 不能为空")

    sql = query.strip()
    while sql.endswith(";"):
        sql = sql[:-1].strip()
    if not sql:
        raise ValueError("SQL 不能为空")

    bare = _strip_sql_literals(sql)
    if ";" in bare:
        raise ValueError("只允许执行单条 SQL（检测到多条语句）")

    head = bare.strip().lstrip("(").strip().lower()
    if not head.startswith(_ALLOWED_SQL_PREFIXES):
        raise ValueError(
            "只允许只读查询（SELECT/WITH/SHOW/DESC/EXPLAIN），当前语句："
            f"{sql[:40]}"
        )

    lowered = bare.lower()
    for keyword in _FORBIDDEN_SQL_KEYWORDS:
        if re.search(rf"\b{keyword}\b", lowered):
            raise ValueError(f"只允许只读查询，语句里出现了写操作关键字：{keyword.upper()}")

    return sql


def validate_table_name(table_name: str, existing_tables: list[str]) -> str:
    """校验表名是否为合法标识符且在现有表清单中，防止 SQL 注入。"""
    if not isinstance(table_name, str):
        raise ValueError("表名必须为字符串")
    cleaned = table_name.strip().strip("`")
    if not _SAFE_IDENTIFIER_RE.match(cleaned):
        raise ValueError(f"非法表名：{table_name}")
    lookup = {t.lower(): t for t in existing_tables}
    if cleaned.lower() not in lookup:
        raise ValueError(f"表不存在：{cleaned}（可用表：{', '.join(existing_tables) or '无'}）")
    return lookup[cleaned.lower()]


def _translate_sqlite_compat(sql: str, existing_tables: list[str]) -> str:
    """将常见 MySQL 元数据命令（SHOW TABLES / DESC tbl）平滑翻译为 SQLite 方言。"""
    lowered = sql.strip().lower()
    if lowered == "show tables":
        return (
            "SELECT name AS table_name FROM sqlite_master "
            "WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )
    match = re.match(r"^(?:desc|describe)\s+(`?[A-Za-z_][A-Za-z0-9_]*`?)$", sql.strip(), flags=re.IGNORECASE)
    if match:
        safe_table = validate_table_name(match.group(1), existing_tables)
        return f"PRAGMA table_info({safe_table})"
    return sql


def _format_rows_as_csv(columns: list[str], rows: list[tuple]) -> str:
    header_str = ",".join(str(col) for col in columns)
    limited = rows[:MAX_QUERY_ROWS]
    results = [",".join("" if val is None else str(val) for val in row) for row in limited]
    body = "\n".join(results)
    if len(rows) > MAX_QUERY_ROWS:
        return f"{header_str}\n{body}\n...[共 {len(rows)} 行，已截断至前 {MAX_QUERY_ROWS} 行]"
    return f"{header_str}\n{body}" if body else header_str


@tool
def list_sql_tables() -> str:
    """
    查询当前库中所有可用的表！
    作用：为了模型识别有哪些可用的表！方便进行后续的自定义sql查询
    :return: 有表： 可用的表有：表1,表2,表3....  没有表: 没有可用的表   出现异常：查询出现异常：异常信息
    """
    monitor.report_tool(tool_name="数据库表名查询工具：list_sql_tables", args={})
    try:
        engine = _get_active_engine()
        tables = sorted(inspect(engine).get_table_names())
        if not tables:
            return "没有可用的表"
        return f"可用的表有：{', '.join(tables)}"
    except (SQLAlchemyError, ValueError, Exception) as e:
        return f"查询出现异常：{str(e)}"


@tool
def get_table_data(table_name: str) -> str:
    """
    查询指定表名的数据！当前工具调用之前，必须先调用list_sql_tables完成表名的校验！
    此工具的作用：1.可以完成单表数据的查询 2. 可以为多表查询提供表结果信息（列名&数据格式）
    :param table_name: 表名
    :return: csv格式的数据（至多查询100条）
    """
    monitor.report_tool(tool_name="数据库表数据查询工具：get_table_data", args={"table_name": table_name})
    try:
        engine = _get_active_engine()
        existing = inspect(engine).get_table_names()
        safe_table = validate_table_name(table_name, existing)
        with engine.connect() as conn:
            result = conn.execute(text(f"SELECT * FROM {safe_table} LIMIT {MAX_QUERY_ROWS}"))
            columns = list(result.keys())
            rows = result.fetchall()
        if not columns or not rows:
            return f"数据表：{safe_table}为空没有数据！"
        return _format_rows_as_csv(columns, rows)
    except (SQLAlchemyError, ValueError) as e:
        return f"查询出现异常：{str(e)}"


def _classify_sql_error(message: str) -> str:
    low = (message or "").lower()
    if "只读" in message or "单条 sql" in low or "不能为空" in message:
        return "READ_ONLY_VIOLATION"
    if "no such column" in low or "unknown column" in low:
        return "UNKNOWN_COLUMN"
    if "no such table" in low or "doesn't exist" in low or "表不存在" in message:
        return "NO_SUCH_TABLE"
    if "timeout" in low or "timed out" in low or "lock wait" in low:
        return "QUERY_TIMEOUT"
    if "syntax error" in low or "near " in low:
        return "SYNTAX_ERROR"
    return "OTHER_DB_ERROR"


def _fallback_safe_summary(engine) -> str:
    """SQL 自愈超限时触发的预设兜底安全汇总，避免继续盲目重试。"""
    try:
        tables = sorted(inspect(engine).get_table_names())
        parts: list[str] = []
        with engine.connect() as conn:
            for tbl in tables:
                if not _SAFE_IDENTIFIER_RE.match(tbl):
                    continue
                cnt = conn.execute(text(f"SELECT COUNT(*) FROM {tbl}")).scalar_one()
                parts.append(f"{tbl}={cnt}行")
        return "兜底库表概况：" + "，".join(parts)
    except Exception:
        return "兜底库表概况不可用，请转人工核查。"


@tool
def get_metric_definition(metric_name: str = "") -> str:
    """
    查询指标语义层口径定义（GMV、净销售额、退款率、对账差异率等）。
    编写统计类 SQL 前应先查询本工具确认口径、关联表和过滤条件，禁止自行猜测字段。
    :param metric_name: 可选指标英文名（如 gmv / net_sales / refund_rate / reconcile_diff_rate）；留空返回全部指标列表。
    """
    monitor.report_tool(tool_name="指标语义层查询工具：get_metric_definition", args={"metric_name": metric_name})
    registry = load_metrics_registry()
    key = (metric_name or "").strip().lower()
    if not key:
        return render_metrics_summary(registry)
    metric = registry.metrics.get(key)
    if metric is None:
        avail = ", ".join(sorted(registry.metrics.keys()))
        return f"未找到指标 '{metric_name}'，当前语义层已定义指标：{avail}"
    joins = ", ".join(metric.join_keys) if metric.join_keys else "单表"
    filters = " AND ".join(metric.filters) if metric.filters else "无"
    return (
        f"指标 {key}（{metric.zh_name}，单位：{metric.unit}）\n"
        f"- 说明：{metric.description}\n"
        f"- 依赖表：{', '.join(metric.tables)} | 时间字段：{metric.time_column or '无'}\n"
        f"- 关联键：{joins}\n"
        f"- 计算公式：{metric.formula_sql}\n"
        f"- 强制过滤：{filters}\n"
        f"- 最小样本：{metric.min_samples} | 禁用条件：{metric.forbidden_when or '无'}"
    )


@tool
def execute_sql_query(query: str) -> str:
    """
    执行自定义查询sql语句！切记：执行之前，需要通过执行 list_sql_tables明确表名！执行get_table_data
    明确表结构和数据格式！
    :param query: 要执行的自定义sql语句
    :return: csv格式的数据（至多返回100条）
    """
    monitor.report_tool(tool_name="数据库表数据查询工具：execute_sql_query", args={"query": query})
    engine = None
    try:
        # 只读守卫：必须在连库之前，拒掉写操作/多语句（ValueError 由下面统一兜住返回给模型）
        query = assert_read_only_sql(query)
        engine = _get_active_engine()
        if engine.dialect.name == "sqlite":
            existing = inspect(engine).get_table_names()
            query = _translate_sqlite_compat(query, existing)
        with engine.connect() as conn:
            result = conn.execute(text(query))
            if not result.returns_rows:
                return f"执行自定义SQL语句查询没有结果，sql为：{query}！"
            columns = list(result.keys())
            rows = result.fetchall()
        if not rows:
            return f"执行自定义SQL语句查询没有结果，sql为：{query}！"
        return _format_rows_as_csv(columns, rows)
    except (SQLAlchemyError, ValueError) as e:
        err_msg = str(e)
        err_type = _classify_sql_error(err_msg)
        guard = get_execution_guard()
        if guard is not None and err_type != "READ_ONLY_VIOLATION":
            count, exceeded = guard.record_sql_error(err_type, str(query), err_msg)
            if exceeded:
                fallback = _fallback_safe_summary(engine) if engine is not None else ""
                return (
                    f"查询出现异常：[SQL_DEGRADED:MAX_RETRIES_EXCEEDED] "
                    f"SQL 自愈失败次数已达上限（{count}/{guard.max_sql_retries}），"
                    f"错误类型={err_type}，原因：{err_msg}。请停止重试 SQL 并降级转人工复核。{fallback}"
                )
            return (
                f"查询出现异常：[SQL_ERROR:{err_type}][自愈重试 {count}/{guard.max_sql_retries}] "
                f"{err_msg}。请先调用 get_metric_definition 或 list_sql_tables/get_table_data 核对表名与字段后再修正 SQL。"
            )
        return f"查询出现异常：[{err_type}] {err_msg}"


if __name__ == "__main__":
    print(execute_sql_query.invoke("SELECT * FROM orders WHERE category = '数码电子'"))
