-- 跨境电商智能问数与经营分析 Agent —— 模拟数仓建表脚本 (Phase 1.1)
-- 数据库：dw（与 conf/app_config.yaml 中 db_dw.database 保持一致）

SET NAMES utf8mb4;
CREATE DATABASE IF NOT EXISTS dw DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_general_ci;
USE dw;

DROP TABLE IF EXISTS dwd_order_item;
DROP TABLE IF EXISTS dwd_ad_daily;
DROP TABLE IF EXISTS dws_inventory_daily;
DROP TABLE IF EXISTS dim_exchange_rate;
DROP TABLE IF EXISTS dim_store_sku;
DROP TABLE IF EXISTS kb_anomaly_playbook;

-- 1. 店铺与商品维表（含敏感成本列：purchase_cost_cny / first_leg_cost_cny）
CREATE TABLE dim_store_sku (
    store_id           VARCHAR(32)    NOT NULL COMMENT '店铺编号，如 ST-US-01',
    marketplace        VARCHAR(16)    NOT NULL COMMENT '站点代码：US/DE/UK/JP',
    team_id            VARCHAR(32)    NOT NULL COMMENT '所属运营团队编号',
    sku                VARCHAR(32)    NOT NULL COMMENT '商品 SKU 编码',
    asin               VARCHAR(32)    NOT NULL COMMENT '亚马逊 ASIN 编码',
    product_name       VARCHAR(128)   NOT NULL COMMENT '商品名称',
    category           VARCHAR(64)    NOT NULL COMMENT '商品类目',
    purchase_cost_cny  DECIMAL(12, 2) NOT NULL COMMENT '[敏感列] 单位采购成本（人民币 CNY）',
    first_leg_cost_cny DECIMAL(12, 2) NOT NULL COMMENT '[敏感列] 单位头程物流成本（人民币 CNY）',
    fulfillment_type   VARCHAR(16)    NOT NULL COMMENT '履约方式：FBA/FBM',
    list_price_local   DECIMAL(12, 2) NOT NULL COMMENT '站点本币标价',
    local_currency     VARCHAR(8)     NOT NULL COMMENT '站点本币币种：USD/EUR/GBP/JPY',
    launch_date        DATE           NOT NULL COMMENT '商品上架日期',
    PRIMARY KEY (store_id, sku),
    KEY idx_marketplace_sku (marketplace, sku),
    KEY idx_category (category)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='跨境电商店铺与商品维表';

-- 2. 每日汇率维表（支持 USD/EUR/GBP/JPY/CNY 任意两两精准折算）
CREATE TABLE dim_exchange_rate (
    rate_date     DATE           NOT NULL COMMENT '汇率生效日期',
    from_currency VARCHAR(8)     NOT NULL COMMENT '源币种：USD/EUR/GBP/JPY/CNY',
    to_currency   VARCHAR(8)     NOT NULL COMMENT '目标币种：USD/EUR/GBP/JPY/CNY',
    rate          DECIMAL(14, 6) NOT NULL COMMENT '1 单位源币种可兑换的目标币种金额',
    PRIMARY KEY (rate_date, from_currency, to_currency),
    KEY idx_from_to_date (from_currency, to_currency, rate_date)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='每日多币种汇率表';

-- 3. 跨境订单明细事实表（本币计价，需关联 dim_exchange_rate 折算后汇总）
CREATE TABLE dwd_order_item (
    order_id            VARCHAR(64)    NOT NULL COMMENT '订单行唯一编号',
    order_date          DATE           NOT NULL COMMENT '下单日期',
    store_id            VARCHAR(32)    NOT NULL COMMENT '店铺编号',
    marketplace         VARCHAR(16)    NOT NULL COMMENT '站点代码：US/DE/UK/JP',
    sku                 VARCHAR(32)    NOT NULL COMMENT '商品 SKU 编码',
    asin                VARCHAR(32)    NOT NULL COMMENT '商品 ASIN 编码',
    quantity            INT            NOT NULL DEFAULT 1 COMMENT '购买件数',
    order_status        VARCHAR(16)    NOT NULL COMMENT '订单状态：PAID/SHIPPED/CANCELLED/REFUNDED',
    currency            VARCHAR(8)     NOT NULL COMMENT '订单原币种：USD/EUR/GBP/JPY',
    item_price          DECIMAL(12, 2) NOT NULL COMMENT '商品标价小计（原币种，含折扣前金额）',
    discount_amount     DECIMAL(12, 2) NOT NULL DEFAULT 0.00 COMMENT '折扣优惠金额（原币种）',
    platform_commission DECIMAL(12, 2) NOT NULL DEFAULT 0.00 COMMENT '平台佣金（原币种）',
    fba_fee             DECIMAL(12, 2) NOT NULL DEFAULT 0.00 COMMENT 'FBA 履约配送费（原币种）',
    refund_amount       DECIMAL(12, 2) NOT NULL DEFAULT 0.00 COMMENT '退款金额（原币种）',
    refund_date         DATE           NULL COMMENT '退款发生日期（跨月退款按此日期冲减当期）',
    refund_reason       VARCHAR(255)   NULL COMMENT '退款原因（仅 REFUNDED 订单有值）',
    PRIMARY KEY (order_id),
    KEY idx_order_date_mkt_store (order_date, marketplace, store_id),
    KEY idx_sku_date (sku, order_date),
    KEY idx_status_date (order_status, order_date),
    KEY idx_refund_date (refund_date)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='跨境电商订单明细表';

-- 4. 站内广告日汇总表
CREATE TABLE dwd_ad_daily (
    id            BIGINT         NOT NULL AUTO_INCREMENT COMMENT '自增主键',
    stat_date     DATE           NOT NULL COMMENT '广告统计日期',
    store_id      VARCHAR(32)    NOT NULL COMMENT '店铺编号',
    marketplace   VARCHAR(16)    NOT NULL COMMENT '站点代码：US/DE/UK/JP',
    sku           VARCHAR(32)    NOT NULL COMMENT '推广 SKU',
    asin          VARCHAR(32)    NOT NULL COMMENT '推广 ASIN',
    campaign_type VARCHAR(16)    NOT NULL COMMENT '广告类型：SP/SB/SD',
    impressions   INT            NOT NULL DEFAULT 0 COMMENT '曝光量',
    clicks        INT            NOT NULL DEFAULT 0 COMMENT '点击量',
    ad_spend      DECIMAL(12, 2) NOT NULL DEFAULT 0.00 COMMENT '广告花费（原币种）',
    ad_sales      DECIMAL(12, 2) NOT NULL DEFAULT 0.00 COMMENT '广告归因销售额（原币种）',
    ad_orders     INT            NOT NULL DEFAULT 0 COMMENT '广告归因订单数',
    currency      VARCHAR(8)     NOT NULL COMMENT '原币种：USD/EUR/GBP/JPY',
    PRIMARY KEY (id),
    UNIQUE KEY uk_ad_daily (stat_date, store_id, sku, campaign_type),
    KEY idx_ad_date_mkt_store (stat_date, marketplace, store_id),
    KEY idx_ad_sku_date (sku, stat_date)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='站内广告日汇总表';

-- 5. FBA 库存与在途快照表
CREATE TABLE dws_inventory_daily (
    snapshot_date      DATE           NOT NULL COMMENT '库存快照日期',
    store_id           VARCHAR(32)    NOT NULL COMMENT '店铺编号',
    marketplace        VARCHAR(16)    NOT NULL COMMENT '站点代码：US/DE/UK/JP',
    sku                VARCHAR(32)    NOT NULL COMMENT '商品 SKU 编码',
    asin               VARCHAR(32)    NOT NULL COMMENT '商品 ASIN 编码',
    fba_available_qty  INT            NOT NULL DEFAULT 0 COMMENT 'FBA 可售库存件数',
    fba_inbound_qty    INT            NOT NULL DEFAULT 0 COMMENT 'FBA 在途库存件数',
    avg_daily_sales_30d DECIMAL(10, 2) NOT NULL DEFAULT 0.00 COMMENT '近 30 天日均销量',
    turnover_days      DECIMAL(10, 2) NOT NULL DEFAULT 0.00 COMMENT '可售库存周转天数（可售量 / 近30天日均销量）',
    stockout_risk_flag TINYINT(1)     NOT NULL DEFAULT 0 COMMENT '断货高风险标记（1=周转<15天, 0=正常）',
    PRIMARY KEY (snapshot_date, store_id, sku),
    KEY idx_inv_date_mkt (snapshot_date, marketplace, store_id),
    KEY idx_inv_risk (snapshot_date, stockout_risk_flag)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='FBA 库存与在途日快照表';

-- 6. 历史经营异动复盘案例库（支持 audit_status 审批状态隔离）
CREATE TABLE kb_anomaly_playbook (
    case_id             VARCHAR(32)  NOT NULL COMMENT '案例编号，如 CB-01',
    title               VARCHAR(128) NOT NULL COMMENT '案例标题',
    marketplace         VARCHAR(16)  NOT NULL COMMENT '适用站点：US/DE/UK/JP/ALL',
    metric_type         VARCHAR(32)  NOT NULL COMMENT '关联指标：gross_margin_rate/acos/refund_rate/inventory_turnover_days',
    symptom             TEXT         NOT NULL COMMENT '异常表现描述',
    root_cause          TEXT         NOT NULL COMMENT '历史复盘根因',
    verification_steps  TEXT         NOT NULL COMMENT '建议排查核验步骤',
    recommended_actions TEXT         NOT NULL COMMENT '建议运营动作',
    audit_status        VARCHAR(16)  NOT NULL DEFAULT 'DRAFT' COMMENT '审核状态：APPROVED/DRAFT（仅 APPROVED 允许 RAG 召回）',
    created_at          TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
    PRIMARY KEY (case_id),
    KEY idx_kb_status_mkt (audit_status, marketplace)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='跨境电商历史经营异动复盘案例库';
