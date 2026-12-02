-- ============================================
-- MultiAgent-Search - B 端多源业务数据库初始化脚本 (MySQL 8.0)
-- 首次启动 MySQL 容器时自动执行
-- 说明：兼容原有 orders 演示表，并扩展财务结算、SKU映射、WMS物流、客服工单与ETL水位表
-- ============================================

CREATE DATABASE IF NOT EXISTS deep_search
    CHARACTER SET utf8mb4
    COLLATE utf8mb4_unicode_ci;

USE deep_search;

CREATE TABLE IF NOT EXISTS orders (
    id INT AUTO_INCREMENT PRIMARY KEY,
    tenant_id VARCHAR(64) NOT NULL DEFAULT 'default' COMMENT '租户/店铺ID（预留多租户扩展）',
    order_no VARCHAR(32) NOT NULL COMMENT '订单号',
    sku_code VARCHAR(64) NOT NULL DEFAULT '' COMMENT '内部ERP SKU编码',
    product_name VARCHAR(128) NOT NULL COMMENT '商品名称',
    category VARCHAR(64) COMMENT '品类',
    channel VARCHAR(32) NOT NULL DEFAULT 'taobao' COMMENT '平台渠道(taobao/douyin/jd)',
    price DECIMAL(10, 2) NOT NULL COMMENT '单价',
    quantity INT NOT NULL DEFAULT 1 COMMENT '数量',
    total_amount DECIMAL(10, 2) NOT NULL COMMENT '订单总金额',
    paid_amount DECIMAL(10, 2) NOT NULL DEFAULT 0 COMMENT '实付金额',
    customer_name VARCHAR(64) COMMENT '客户名称',
    warehouse_id VARCHAR(32) NOT NULL DEFAULT 'WH-EAST' COMMENT '发货仓库ID',
    status VARCHAR(16) DEFAULT 'completed' COMMENT '订单状态',
    is_test INT NOT NULL DEFAULT 0 COMMENT '是否内部测试单(0否/1是)',
    created_at VARCHAR(32) NOT NULL COMMENT '下单时间(ISO/YYYY-MM-DD HH:MM:SS)',
    updated_at VARCHAR(32) NOT NULL DEFAULT '' COMMENT '更新时间',
    INDEX idx_orders_tenant_created (tenant_id, created_at),
    INDEX idx_orders_order_no (order_no),
    INDEX idx_orders_sku (sku_code),
    INDEX idx_category (category)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='OMS订单表';

CREATE TABLE IF NOT EXISTS settlements (
    id INT AUTO_INCREMENT PRIMARY KEY,
    tenant_id VARCHAR(64) NOT NULL DEFAULT 'default',
    settle_id VARCHAR(64) NOT NULL COMMENT '结算流水号',
    order_no VARCHAR(32) NOT NULL COMMENT '关联订单号',
    platform_sku VARCHAR(64) NOT NULL DEFAULT '' COMMENT '平台侧SKU编码',
    channel VARCHAR(32) NOT NULL DEFAULT 'taobao',
    gross_amount DECIMAL(10, 2) NOT NULL DEFAULT 0 COMMENT '毛收入',
    platform_discount DECIMAL(10, 2) NOT NULL DEFAULT 0 COMMENT '平台满减分摊',
    refund_amount DECIMAL(10, 2) NOT NULL DEFAULT 0 COMMENT '退款金额',
    net_settle_amount DECIMAL(10, 2) NOT NULL DEFAULT 0 COMMENT '净结算金额',
    settle_month VARCHAR(16) NOT NULL DEFAULT '' COMMENT '结算账期(YYYY-MM)',
    status VARCHAR(24) NOT NULL DEFAULT 'matched' COMMENT '对账状态(matched/pending/disputed)',
    settled_at VARCHAR(32) NOT NULL COMMENT '结算时间',
    updated_at VARCHAR(32) NOT NULL DEFAULT '',
    INDEX idx_settle_tenant_at (tenant_id, settled_at),
    INDEX idx_settle_order_no (order_no)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='财务结算流水表';

CREATE TABLE IF NOT EXISTS sku_mapping (
    id INT AUTO_INCREMENT PRIMARY KEY,
    tenant_id VARCHAR(64) NOT NULL DEFAULT 'default',
    channel VARCHAR(32) NOT NULL,
    platform_sku VARCHAR(64) NOT NULL,
    erp_sku VARCHAR(64) NOT NULL,
    product_name VARCHAR(128) NOT NULL DEFAULT '',
    category VARCHAR(64) NOT NULL DEFAULT '',
    warehouse_id VARCHAR(32) NOT NULL DEFAULT 'WH-EAST',
    updated_at VARCHAR(32) NOT NULL DEFAULT '',
    INDEX idx_sku_map_lookup (tenant_id, channel, platform_sku)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='跨系统SKU映射表';

CREATE TABLE IF NOT EXISTS wms_logistics (
    id INT AUTO_INCREMENT PRIMARY KEY,
    tenant_id VARCHAR(64) NOT NULL DEFAULT 'default',
    warehouse_id VARCHAR(32) NOT NULL DEFAULT 'WH-EAST',
    erp_sku VARCHAR(64) NOT NULL DEFAULT '',
    order_no VARCHAR(32) NOT NULL DEFAULT '',
    stock_qty INT NOT NULL DEFAULT 0,
    locked_qty INT NOT NULL DEFAULT 0,
    ship_status VARCHAR(24) NOT NULL DEFAULT 'normal' COMMENT 'normal/delayed/wrong_sku/lost/none',
    tracking_no VARCHAR(64) NOT NULL DEFAULT '',
    updated_at VARCHAR(32) NOT NULL DEFAULT '',
    INDEX idx_wms_tenant_updated (tenant_id, updated_at),
    INDEX idx_wms_order_no (order_no)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='WMS库存与物流表';

CREATE TABLE IF NOT EXISTS service_tickets (
    id INT AUTO_INCREMENT PRIMARY KEY,
    tenant_id VARCHAR(64) NOT NULL DEFAULT 'default',
    ticket_id VARCHAR(64) NOT NULL,
    order_no VARCHAR(32) NOT NULL DEFAULT '',
    erp_sku VARCHAR(64) NOT NULL DEFAULT '',
    channel VARCHAR(32) NOT NULL DEFAULT 'taobao',
    category VARCHAR(64) NOT NULL DEFAULT '',
    issue_type VARCHAR(32) NOT NULL DEFAULT 'general',
    content TEXT NOT NULL,
    created_at VARCHAR(32) NOT NULL,
    updated_at VARCHAR(32) NOT NULL DEFAULT '',
    INDEX idx_tickets_tenant_created (tenant_id, created_at),
    INDEX idx_tickets_sku (erp_sku)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='客服工单与评价表';

CREATE TABLE IF NOT EXISTS etl_watermarks (
    id INT AUTO_INCREMENT PRIMARY KEY,
    tenant_id VARCHAR(64) NOT NULL DEFAULT 'default',
    table_name VARCHAR(64) NOT NULL,
    last_synced_at VARCHAR(32) NOT NULL,
    sync_status VARCHAR(24) NOT NULL DEFAULT 'ok',
    batch_rows INT NOT NULL DEFAULT 0,
    updated_at VARCHAR(32) NOT NULL DEFAULT '',
    INDEX idx_watermark_lookup (tenant_id, table_name)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='上游数据同步水位表';

-- 保留原有 8 条基础演示数据（兼容旧版对话与评测）
INSERT INTO orders (tenant_id, order_no, sku_code, product_name, category, channel, price, quantity, total_amount, paid_amount, customer_name, warehouse_id, status, is_test, created_at, updated_at) VALUES
('default', 'ORD2026001', 'SKU-3C-001', 'iPhone 16 Pro', '数码电子', 'taobao', 8999.00, 1, 8999.00, 8999.00, '张三', 'WH-EAST', 'completed', 0, '2026-01-15 10:30:00', '2026-01-15 10:30:00'),
('default', 'ORD2026002', 'SKU-3C-002', 'MacBook Air M4', '数码电子', 'jd', 10499.00, 1, 10499.00, 10499.00, '李四', 'WH-EAST', 'completed', 0, '2026-02-20 14:20:00', '2026-02-20 14:20:00'),
('default', 'ORD2026003', 'SKU-3C-003', 'AirPods Pro 3', '数码电子', 'douyin', 1799.00, 2, 3598.00, 3598.00, '王五', 'WH-SOUTH', 'completed', 0, '2026-03-10 09:15:00', '2026-03-10 09:15:00'),
('default', 'ORD2026004', 'SKU-SHOE-001', 'Nike Air Max', '运动鞋服', 'taobao', 899.00, 2, 1798.00, 1798.00, '赵六', 'WH-EAST', 'completed', 0, '2026-04-05 16:45:00', '2026-04-05 16:45:00'),
('default', 'ORD2026005', 'SKU-SHOE-002', 'Adidas Ultraboost', '运动鞋服', 'douyin', 1299.00, 1, 1299.00, 1299.00, '张三', 'WH-NORTH', 'completed', 0, '2026-05-12 11:00:00', '2026-05-12 11:00:00'),
('default', 'ORD2026006', 'SKU-HOME-001', '戴森吸尘器 V15', '生活家电', 'jd', 4990.00, 1, 4990.00, 4990.00, '李四', 'WH-EAST', 'completed', 0, '2026-06-18 13:30:00', '2026-06-18 13:30:00'),
('default', 'ORD2026007', 'SKU-BEAUTY-001', 'SK-II 神仙水', '美妆护肤', 'taobao', 1590.00, 1, 1590.00, 1590.00, '王五', 'WH-SOUTH', 'completed', 0, '2026-06-25 10:00:00', '2026-06-25 10:00:00'),
('default', 'ORD2026008', 'SKU-3C-004', 'iPad Pro M4', '数码电子', 'jd', 6799.00, 1, 6799.00, 6799.00, '赵六', 'WH-EAST', 'completed', 0, '2026-07-01 15:00:00', '2026-07-01 15:00:00');
