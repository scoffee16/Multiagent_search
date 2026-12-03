"""双后端业务数据库适配层（SQLite 默认轻量模式 + MySQL 生产模式）。

设计目标：
1. 零外置依赖可运行：未配置 MySQL 时默认使用本地 SQLite（data/sim_biz.db），
   配置了 MySQL 环境变量且 DB_BACKEND!=sqlite 时无缝切换到 MySQL；
2. 保留扩展位：全部业务表预留 tenant_id（多租户/多店铺）与 channel（多渠道），
   后续扩展 PostgreSQL/ClickHouse 只需在 build_db_url 中增加方言映射；
3. 兼容原有 orders 演示表字段，确保旧版查库对话链路持续可用。
"""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import find_dotenv, load_dotenv
from sqlalchemy import Engine, create_engine, inspect, text
from sqlalchemy.engine import URL
from sqlalchemy.pool import NullPool

load_dotenv(find_dotenv())

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SQLITE_PATH = PROJECT_ROOT / "data" / "sim_biz.db"

BIZ_TABLES: tuple[str, ...] = (
    "orders",
    "settlements",
    "sku_mapping",
    "wms_logistics",
    "service_tickets",
    "etl_watermarks",
)


def get_db_backend() -> str:
    """解析当前激活的数据库后端：'sqlite' 或 'mysql'。"""
    explicit = (os.getenv("DB_BACKEND") or "").strip().lower()
    if explicit in {"sqlite", "mysql"}:
        return explicit

    has_mysql = all(os.getenv(k) for k in ("MYSQL_USER", "MYSQL_PASSWORD", "MYSQL_DATABASE"))
    return "mysql" if has_mysql else "sqlite"


def get_sqlite_path() -> Path:
    """获取业务 SQLite 文件路径（支持 BIZ_DB_PATH 覆盖）。"""
    env_path = (os.getenv("BIZ_DB_PATH") or "").strip()
    path = Path(env_path) if env_path else DEFAULT_SQLITE_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def build_db_url(backend: str | None = None) -> str | URL:
    """构建 SQLAlchemy 连接 URL。"""
    explicit_url = (os.getenv("BIZ_DATABASE_URL") or "").strip()
    if explicit_url and backend is None:
        return explicit_url

    chosen = backend or get_db_backend()
    if chosen == "sqlite":
        sqlite_path = get_sqlite_path()
        return f"sqlite:///{sqlite_path.as_posix()}"

    if chosen == "mysql":
        user = os.getenv("MYSQL_USER")
        password = os.getenv("MYSQL_PASSWORD")
        database = os.getenv("MYSQL_DATABASE")
        if not all([user, password, database]):
            missing = [k for k in ("MYSQL_USER", "MYSQL_PASSWORD", "MYSQL_DATABASE") if not os.getenv(k)]
            raise ValueError(f"缺失数据库核心配置：{', '.join(missing)}")
        return URL.create(
            drivername="mysql+mysqlconnector",
            username=user,
            password=password,
            host=os.getenv("MYSQL_HOST", "localhost"),
            port=int(os.getenv("MYSQL_PORT", "3306")),
            database=database,
            query={"charset": os.getenv("MYSQL_CHARSET", "utf8mb4")},
        )

    raise ValueError(f"不支持的数据库后端：{chosen}")


def create_biz_engine(db_url: str | URL | None = None, *, backend: str | None = None) -> Engine:
    """创建 SQLAlchemy Engine（针对 SQLite 与 MySQL 设置合理连接参数）。"""
    url = db_url or build_db_url(backend=backend)
    url_str = str(url)
    if url_str.startswith("sqlite"):
        return create_engine(
            url,
            poolclass=NullPool,
            connect_args={"check_same_thread": False, "timeout": 10},
            future=True,
        )
    timeout = int(os.getenv("MYSQL_TIMEOUT", "10"))
    return create_engine(
        url,
        pool_pre_ping=True,
        connect_args={"connection_timeout": timeout},
        future=True,
    )


def _ddl_statements(dialect_name: str) -> list[str]:
    """生成跨 SQLite / MySQL 的建表 DDL。"""
    if dialect_name == "sqlite":
        pk = "INTEGER PRIMARY KEY AUTOINCREMENT"
        suffix = ""
    else:
        pk = "INT AUTO_INCREMENT PRIMARY KEY"
        suffix = " ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"

    return [
        f"""
        CREATE TABLE IF NOT EXISTS orders (
            id {pk},
            tenant_id VARCHAR(64) NOT NULL DEFAULT 'default',
            order_no VARCHAR(32) NOT NULL,
            sku_code VARCHAR(64) NOT NULL DEFAULT '',
            product_name VARCHAR(128) NOT NULL,
            category VARCHAR(64),
            channel VARCHAR(32) NOT NULL DEFAULT 'taobao',
            price DECIMAL(10, 2) NOT NULL,
            quantity INT NOT NULL DEFAULT 1,
            total_amount DECIMAL(10, 2) NOT NULL,
            paid_amount DECIMAL(10, 2) NOT NULL DEFAULT 0,
            customer_name VARCHAR(64),
            warehouse_id VARCHAR(32) NOT NULL DEFAULT 'WH-EAST',
            status VARCHAR(16) DEFAULT 'completed',
            is_test INT NOT NULL DEFAULT 0,
            created_at VARCHAR(32) NOT NULL,
            updated_at VARCHAR(32) NOT NULL DEFAULT ''
        ){suffix}
        """,
        "CREATE INDEX IF NOT EXISTS idx_orders_tenant_created ON orders(tenant_id, created_at)",
        "CREATE INDEX IF NOT EXISTS idx_orders_order_no ON orders(order_no)",
        "CREATE INDEX IF NOT EXISTS idx_orders_sku ON orders(sku_code)",
        f"""
        CREATE TABLE IF NOT EXISTS settlements (
            id {pk},
            tenant_id VARCHAR(64) NOT NULL DEFAULT 'default',
            settle_id VARCHAR(64) NOT NULL,
            order_no VARCHAR(32) NOT NULL,
            platform_sku VARCHAR(64) NOT NULL DEFAULT '',
            channel VARCHAR(32) NOT NULL DEFAULT 'taobao',
            gross_amount DECIMAL(10, 2) NOT NULL DEFAULT 0,
            platform_discount DECIMAL(10, 2) NOT NULL DEFAULT 0,
            refund_amount DECIMAL(10, 2) NOT NULL DEFAULT 0,
            net_settle_amount DECIMAL(10, 2) NOT NULL DEFAULT 0,
            settle_month VARCHAR(16) NOT NULL DEFAULT '',
            status VARCHAR(24) NOT NULL DEFAULT 'matched',
            settled_at VARCHAR(32) NOT NULL,
            updated_at VARCHAR(32) NOT NULL DEFAULT ''
        ){suffix}
        """,
        "CREATE INDEX IF NOT EXISTS idx_settle_tenant_at ON settlements(tenant_id, settled_at)",
        "CREATE INDEX IF NOT EXISTS idx_settle_order_no ON settlements(order_no)",
        f"""
        CREATE TABLE IF NOT EXISTS sku_mapping (
            id {pk},
            tenant_id VARCHAR(64) NOT NULL DEFAULT 'default',
            channel VARCHAR(32) NOT NULL,
            platform_sku VARCHAR(64) NOT NULL,
            erp_sku VARCHAR(64) NOT NULL,
            product_name VARCHAR(128) NOT NULL DEFAULT '',
            category VARCHAR(64) NOT NULL DEFAULT '',
            warehouse_id VARCHAR(32) NOT NULL DEFAULT 'WH-EAST',
            updated_at VARCHAR(32) NOT NULL DEFAULT ''
        ){suffix}
        """,
        "CREATE INDEX IF NOT EXISTS idx_sku_map_lookup ON sku_mapping(tenant_id, channel, platform_sku)",
        f"""
        CREATE TABLE IF NOT EXISTS wms_logistics (
            id {pk},
            tenant_id VARCHAR(64) NOT NULL DEFAULT 'default',
            warehouse_id VARCHAR(32) NOT NULL DEFAULT 'WH-EAST',
            erp_sku VARCHAR(64) NOT NULL DEFAULT '',
            order_no VARCHAR(32) NOT NULL DEFAULT '',
            stock_qty INT NOT NULL DEFAULT 0,
            locked_qty INT NOT NULL DEFAULT 0,
            ship_status VARCHAR(24) NOT NULL DEFAULT 'normal',
            tracking_no VARCHAR(64) NOT NULL DEFAULT '',
            updated_at VARCHAR(32) NOT NULL DEFAULT ''
        ){suffix}
        """,
        "CREATE INDEX IF NOT EXISTS idx_wms_tenant_updated ON wms_logistics(tenant_id, updated_at)",
        "CREATE INDEX IF NOT EXISTS idx_wms_order_no ON wms_logistics(order_no)",
        f"""
        CREATE TABLE IF NOT EXISTS service_tickets (
            id {pk},
            tenant_id VARCHAR(64) NOT NULL DEFAULT 'default',
            ticket_id VARCHAR(64) NOT NULL,
            order_no VARCHAR(32) NOT NULL DEFAULT '',
            erp_sku VARCHAR(64) NOT NULL DEFAULT '',
            channel VARCHAR(32) NOT NULL DEFAULT 'taobao',
            category VARCHAR(64) NOT NULL DEFAULT '',
            issue_type VARCHAR(32) NOT NULL DEFAULT 'general',
            content TEXT NOT NULL,
            created_at VARCHAR(32) NOT NULL,
            updated_at VARCHAR(32) NOT NULL DEFAULT ''
        ){suffix}
        """,
        "CREATE INDEX IF NOT EXISTS idx_tickets_tenant_created ON service_tickets(tenant_id, created_at)",
        "CREATE INDEX IF NOT EXISTS idx_tickets_sku ON service_tickets(erp_sku)",
        f"""
        CREATE TABLE IF NOT EXISTS etl_watermarks (
            id {pk},
            tenant_id VARCHAR(64) NOT NULL DEFAULT 'default',
            table_name VARCHAR(64) NOT NULL,
            last_synced_at VARCHAR(32) NOT NULL,
            sync_status VARCHAR(24) NOT NULL DEFAULT 'ok',
            batch_rows INT NOT NULL DEFAULT 0,
            updated_at VARCHAR(32) NOT NULL DEFAULT ''
        ){suffix}
        """,
        "CREATE INDEX IF NOT EXISTS idx_watermark_lookup ON etl_watermarks(tenant_id, table_name)",
    ]


_ORDERS_MIGRATION_COLUMNS: tuple[tuple[str, str], ...] = (
    ("tenant_id", "VARCHAR(64) NOT NULL DEFAULT 'default'"),
    ("sku_code", "VARCHAR(64) NOT NULL DEFAULT ''"),
    ("channel", "VARCHAR(32) NOT NULL DEFAULT 'taobao'"),
    ("paid_amount", "DECIMAL(10, 2) NOT NULL DEFAULT 0"),
    ("warehouse_id", "VARCHAR(32) NOT NULL DEFAULT 'WH-EAST'"),
    ("is_test", "INT NOT NULL DEFAULT 0"),
    ("updated_at", "VARCHAR(32) NOT NULL DEFAULT ''"),
)


def init_biz_schema(engine: Engine) -> None:
    """幂等初始化 B 端多源业务表结构（含旧版 orders 表的增量列迁移）。"""
    dialect = engine.dialect.name
    with engine.begin() as conn:
        for stmt in _ddl_statements(dialect):
            sql = stmt.strip()
            if dialect != "sqlite" and sql.startswith("CREATE INDEX IF NOT EXISTS"):
                # MySQL 8.0 不支持 CREATE INDEX IF NOT EXISTS 语法，初始化时忽略已存在索引
                try:
                    conn.execute(text(sql.replace("IF NOT EXISTS ", "")))
                except Exception:
                    pass
            else:
                conn.execute(text(sql))

        existing_cols = {col["name"] for col in inspect(conn).get_columns("orders")}
        for col_name, col_def in _ORDERS_MIGRATION_COLUMNS:
            if col_name not in existing_cols:
                conn.execute(text(f"ALTER TABLE orders ADD COLUMN {col_name} {col_def}"))


_DEMO_ORDERS = [
    (
        "ORD2026001",
        "SKU-3C-001",
        "iPhone 16 Pro",
        "数码电子",
        "taobao",
        8999.00,
        1,
        8999.00,
        8999.00,
        "张三",
        "WH-EAST",
        "completed",
        "2026-01-15 10:30:00",
    ),
    (
        "ORD2026002",
        "SKU-3C-002",
        "MacBook Air M4",
        "数码电子",
        "jd",
        10499.00,
        1,
        10499.00,
        10499.00,
        "李四",
        "WH-EAST",
        "completed",
        "2026-02-20 14:20:00",
    ),
    (
        "ORD2026003",
        "SKU-3C-003",
        "AirPods Pro 3",
        "数码电子",
        "douyin",
        1799.00,
        2,
        3598.00,
        3598.00,
        "王五",
        "WH-SOUTH",
        "completed",
        "2026-03-10 09:15:00",
    ),
    (
        "ORD2026004",
        "SKU-SHOE-001",
        "Nike Air Max",
        "运动鞋服",
        "taobao",
        899.00,
        2,
        1798.00,
        1798.00,
        "赵六",
        "WH-EAST",
        "completed",
        "2026-04-05 16:45:00",
    ),
    (
        "ORD2026005",
        "SKU-SHOE-002",
        "Adidas Ultraboost",
        "运动鞋服",
        "douyin",
        1299.00,
        1,
        1299.00,
        1299.00,
        "张三",
        "WH-NORTH",
        "completed",
        "2026-05-12 11:00:00",
    ),
    (
        "ORD2026006",
        "SKU-HOME-001",
        "戴森吸尘器 V15",
        "生活家电",
        "jd",
        4990.00,
        1,
        4990.00,
        4990.00,
        "李四",
        "WH-EAST",
        "completed",
        "2026-06-18 13:30:00",
    ),
    (
        "ORD2026007",
        "SKU-BEAUTY-001",
        "SK-II 神仙水",
        "美妆护肤",
        "taobao",
        1590.00,
        1,
        1590.00,
        1590.00,
        "王五",
        "WH-SOUTH",
        "completed",
        "2026-06-25 10:00:00",
    ),
    (
        "ORD2026008",
        "SKU-3C-004",
        "iPad Pro M4",
        "数码电子",
        "jd",
        6799.00,
        1,
        6799.00,
        6799.00,
        "赵六",
        "WH-EAST",
        "completed",
        "2026-07-01 15:00:00",
    ),
]


def ensure_demo_orders(engine: Engine) -> int:
    """若 orders 为空则写入兼容旧版评测的 8 条演示订单，返回插入行数。"""
    init_biz_schema(engine)
    with engine.begin() as conn:
        count = conn.execute(text("SELECT COUNT(*) FROM orders")).scalar_one()
        if int(count or 0) > 0:
            return 0
        for row in _DEMO_ORDERS:
            conn.execute(
                text(
                    """
                    INSERT INTO orders (
                        tenant_id, order_no, sku_code, product_name, category, channel,
                        price, quantity, total_amount, paid_amount, customer_name,
                        warehouse_id, status, is_test, created_at, updated_at
                    ) VALUES (
                        'default', :order_no, :sku_code, :product_name, :category, :channel,
                        :price, :quantity, :total_amount, :paid_amount, :customer_name,
                        :warehouse_id, :status, 0, :created_at, :created_at
                    )
                    """
                ),
                {
                    "order_no": row[0],
                    "sku_code": row[1],
                    "product_name": row[2],
                    "category": row[3],
                    "channel": row[4],
                    "price": row[5],
                    "quantity": row[6],
                    "total_amount": row[7],
                    "paid_amount": row[8],
                    "customer_name": row[9],
                    "warehouse_id": row[10],
                    "status": row[11],
                    "created_at": row[12],
                },
            )
    return len(_DEMO_ORDERS)
