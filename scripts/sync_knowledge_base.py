"""
Phase 1.3 元数据、跨境业务术语、SQL Few-shot 与历史复盘案例全量同步脚本

同步内容：
1. Meta MySQL + Qdrant(column_info_collection, metric_info_collection) + ES(value_index)
   —— 复用 MetaKnowledgeService，同步 5 张跨境数仓表字段、指标及枚举值（先清理旧数据确保幂等）；
2. Qdrant(terminology_collection)
   —— 写入 12 条跨境电商专属业务术语与官方财务/广告核算口径；
3. Qdrant(sql_fewshot_collection)
   —— 写入 15 条高质量跨境电商 SQL Few-shot 示例（覆盖汇率 Join、去取消单聚合、退款分析、低库存高广告排查等）；
4. Qdrant(anomaly_playbook_collection)
   —— 从 MySQL `kb_anomaly_playbook` 同步全部案例，payload 携带 `audit_status` 与 `marketplace`，供 Phase 4 严格过滤仅召回 `APPROVED` 且在授权站点内的案例。

用法：
  uv run python scripts/sync_knowledge_base.py
"""

import asyncio
import sys
import uuid
from pathlib import Path

from qdrant_client.models import Distance, PointStruct, VectorParams
from sqlalchemy import text

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.clients.embedding_client_manager import embedding_client_manager  # noqa: E402
from app.clients.es_client_manager import es_client_manager  # noqa: E402
from app.clients.mysql_client_manager import (  # noqa: E402
    dw_mysql_client_manager,
    meta_mysql_client_manager,
)
from app.clients.qdrant_client_manager import qdrant_client_manager  # noqa: E402
from app.conf.app_config import app_config  # noqa: E402
from app.repositories.es.value_es_repository import ValueESRepository  # noqa: E402
from app.repositories.mysql.dw.dw_mysql_repository import (  # noqa: E402
    DWMySQLRepository,
)
from app.repositories.mysql.meta.meta_mysql_repository import (  # noqa: E402
    MetaMySQLRepository,
)
from app.repositories.qdrant.column_qdrant_repository import (  # noqa: E402
    ColumnQdrantRepository,
)
from app.repositories.qdrant.metric_qdrant_repository import (  # noqa: E402
    MetricQdrantRepository,
)
from app.services.meta_knowledge_service import MetaKnowledgeService  # noqa: E402

TERMINOLOGY_COLLECTION = "terminology_collection"
SQL_FEWSHOT_COLLECTION = "sql_fewshot_collection"
ANOMALY_PLAYBOOK_COLLECTION = "anomaly_playbook_collection"

CROSSBORDER_TERMINOLOGIES: list[dict] = [
    {
        "term_id": "TERM-01",
        "term": "ACoS (Advertising Cost of Sales)",
        "aliases": ["ACoS", "广告销售成本比", "广告费比"],
        "definition": "ACoS = 广告花费 (ad_spend) / 广告归因销售额 (ad_sales)。注意：分母是广告带来的销售额，不是全店总销售额！",
        "formula": "SUM(ad_spend * fx.rate) / NULLIF(SUM(ad_sales * fx.rate), 0)",
        "pitfall": "切勿将全店总销售额作为 ACoS 分母（用全店销售额作分母的是 TACoS）。",
    },
    {
        "term_id": "TERM-02",
        "term": "ROAS (Return on Ad Spend)",
        "aliases": ["ROAS", "广告投资回报率", "投产比"],
        "definition": "ROAS = 广告归因销售额 (ad_sales) / 广告花费 (ad_spend)，与 ACoS 互为倒数（如 ACoS=20% 对应 ROAS=5.0）。",
        "formula": "SUM(ad_sales * fx.rate) / NULLIF(SUM(ad_spend * fx.rate), 0)",
        "pitfall": "ROAS 为倍数（如 5.0x），不是百分比。",
    },
    {
        "term_id": "TERM-03",
        "term": "TACoS (Total Advertising Cost of Sales)",
        "aliases": ["TACoS", "总广告销售比", "全店广告占比"],
        "definition": "TACoS = 广告花费 (ad_spend) / 全店净销售额 (net_sales)。用于衡量广告对包含自然流量在内的整体销售规模的撬动效率。",
        "formula": "SUM(ad_spend * fx.rate) / NULLIF(total_net_sales, 0)",
        "pitfall": "与 ACoS 区分：ACoS 分母是广告归因销售额，TACoS 分母是全店净销售额。",
    },
    {
        "term_id": "TERM-04",
        "term": "GMV 与净销售额 (Net Sales) 口径差异",
        "aliases": ["GMV", "净销售额", "Net Sales", "销售额口径", "取消单", "退款"],
        "definition": "GMV 为全部订单标价金额（item_price）之和，包含未付款取消单和退款单；净销售额（Net Sales）必须剔除 CANCELLED 取消单，并扣除折扣（discount_amount）与退款金额（refund_amount）。",
        "formula": "Net Sales = SUM(CASE WHEN order_status != 'CANCELLED' THEN (item_price - discount_amount - refund_amount) * fx.rate ELSE 0 END)",
        "pitfall": "取消单和退款单绝不可计入净销售额。",
    },
    {
        "term_id": "TERM-05",
        "term": "官方毛利与毛利率口径",
        "aliases": ["毛利", "毛利率", "净毛利", "gross_profit", "gross_margin_rate", "成本核算"],
        "definition": "企业官方毛利必须全链路扣减：毛利 = 净销售额 - 采购成本(CNY折算) - 头程运费(CNY折算) - 平台佣金 - FBA履约费 - 站内广告花费；毛利率 = 毛利 / 净销售额。采购与头程成本属于财务敏感字段，普通运营无权查询。",
        "formula": "(net_sales - cogs_cny_converted - commission - fba_fee - ad_spend) / NULLIF(net_sales, 0)",
        "pitfall": "仅用售价减采购成本属于非标准粗毛利，会严重高估跨境真实盈利水平。",
    },
    {
        "term_id": "TERM-06",
        "term": "多币种汇率折算原则",
        "aliases": ["汇率", "多币种", "跨站点汇总", "币种折算", "USD", "CNY", "EUR", "GBP", "JPY"],
        "definition": "US(USD)、DE(EUR)、UK(GBP)、JP(JPY) 订单和广告金额均按站点本币存储，严禁跨站点直接 SUM 原始金额！必须按日期关联 dim_exchange_rate（from_currency=原币种, to_currency=目标币种）折算为统一币种后再汇总。",
        "formula": "JOIN dim_exchange_rate fx ON o.order_date = fx.rate_date AND o.currency = fx.from_currency AND fx.to_currency = 'USD'",
        "pitfall": "直接加总美元、欧元、日元会导致完全错误的跨站点汇总数字。",
    },
    {
        "term_id": "TERM-07",
        "term": "跨月退款财务归属口径",
        "aliases": ["跨月退款", "退款归属", "退款日期", "refund_date"],
        "definition": "企业财务月报对跨月退款（如 10 月下单、11 月退款）采用“按退款发生日期（refund_date）冲减当期财务口径”；订单明细按 order_date 分析下单批次质量时可同时参照 order_date 追溯退货率。",
        "formula": "WHERE order_status = 'REFUNDED' AND refund_date BETWEEN '2026-11-01' AND '2026-11-30'",
        "pitfall": "混淆下单日期与退款发生日期会导致财务月结对账差异。",
    },
    {
        "term_id": "TERM-08",
        "term": "FBA 履约费与尺寸分段跳档",
        "aliases": ["FBA", "FBA费", "履约费", "尺寸分段", "跳档"],
        "definition": "FBA 履约配送费由亚马逊按商品包装尺寸分段和重量收取。若仓库复测包装尺寸压线升级（如标准件变大件），单件 fba_fee 会突然上涨 $3~$5，直接拉低毛利率。",
        "formula": "AVG(fba_fee) by week",
        "pitfall": "退款订单的 FBA 配送费通常不会退还卖家，因此计算毛利时仍需扣除。",
    },
    {
        "term_id": "TERM-09",
        "term": "头程物流成本 (First-leg Logistics Cost)",
        "aliases": ["头程", "头程运费", "first_leg_cost_cny", "海运", "空运"],
        "definition": "商品从国内工厂/仓库经海运或空运发往海外亚马逊 FBA 仓库的跨境干线物流与清关分摊成本，按人民币（CNY）计价存于 dim_store_sku.first_leg_cost_cny，属于财务敏感列。",
        "formula": "quantity * first_leg_cost_cny * fx_cny.rate",
        "pitfall": "普通运营角色禁止查询或导出该字段。",
    },
    {
        "term_id": "TERM-10",
        "term": "FBA 库存周转天数与断货预警",
        "aliases": ["库存周转", "周转天数", "可售天数", "断货风险", "stockout_risk_flag"],
        "definition": "可售库存周转天数 = FBA 当前可售库存件数 (fba_available_qty) / 近 30 天日均销量 (avg_daily_sales_30d)。周转天数低于 15 天标记为断货高风险 (stockout_risk_flag=1)，若仍在高额投放广告易造成断货断流与广告浪费。",
        "formula": "fba_available_qty / NULLIF(avg_daily_sales_30d, 0)",
        "pitfall": "查询当前库存需过滤最新快照日 snapshot_date = (SELECT MAX(snapshot_date) FROM dws_inventory_daily)，不可对多天快照求和。",
    },
    {
        "term_id": "TERM-11",
        "term": "SKU 与 ASIN 关系",
        "aliases": ["SKU", "ASIN", "商品编码"],
        "definition": "SKU 是企业内部库存与成本管理编码（如 SKU-A01），ASIN 是亚马逊前台商品标识（如 B0CB001001）。同一商品在不同店铺可能对应不同 store_id + sku 组合，关联维表时建议用 (store_id, sku) 联合主键。",
        "formula": "JOIN dim_store_sku d ON o.store_id = d.store_id AND o.sku = d.sku",
        "pitfall": "仅按 sku Join 可能在多店铺场景产生笛卡尔积。",
    },
    {
        "term_id": "TERM-12",
        "term": "站内广告类型 (SP/SB/SD) 与数据截止时间",
        "aliases": ["SP", "SB", "SD", "广告类型", "T-1", "data_as_of"],
        "definition": "SP=商品推广（Sponsored Products）、SB=品牌推广（Sponsored Brands）、SD=展示型推广（Sponsored Display）。离线数仓按 T-1 更新（当前数据截止日 data_as_of=2026-11-22），不含未来日期实际发生数据。",
        "formula": "MAX(stat_date) FROM dwd_ad_daily",
        "pitfall": "切勿将未来日期的预测值当作已发生事实输出。",
    },
]

SQL_FEWSHOT_EXAMPLES: list[dict] = [
    {
        "example_id": "SQL-01",
        "question": "按站点统计 2026-11-16 至 2026-11-22 的 GMV 和净销售额（统一折算 USD）",
        "sql": (
            "SELECT o.marketplace, "
            "ROUND(SUM(o.item_price * fx.rate), 2) AS gmv_usd, "
            "ROUND(SUM(CASE WHEN o.order_status != 'CANCELLED' THEN (o.item_price - o.discount_amount - o.refund_amount) * fx.rate ELSE 0 END), 2) AS net_sales_usd "
            "FROM dwd_order_item o "
            "JOIN dim_exchange_rate fx ON o.order_date = fx.rate_date AND o.currency = fx.from_currency AND fx.to_currency = 'USD' "
            "WHERE o.order_date BETWEEN '2026-11-16' AND '2026-11-22' "
            "GROUP BY o.marketplace ORDER BY net_sales_usd DESC LIMIT 200"
        ),
        "tags": ["currency_join", "gmv", "net_sales", "marketplace"],
    },
    {
        "example_id": "SQL-02",
        "question": "统计 11 月美区所有退款订单中，不同退款原因（refund_reason）的订单数和平均退款金额（USD）",
        "sql": (
            "SELECT o.refund_reason, COUNT(*) AS refund_order_cnt, "
            "ROUND(AVG(o.refund_amount * fx.rate), 2) AS avg_refund_usd, "
            "ROUND(SUM(o.refund_amount * fx.rate), 2) AS total_refund_usd "
            "FROM dwd_order_item o "
            "JOIN dim_exchange_rate fx ON o.order_date = fx.rate_date AND o.currency = fx.from_currency AND fx.to_currency = 'USD' "
            "WHERE o.marketplace = 'US' AND o.order_status = 'REFUNDED' "
            "AND o.order_date BETWEEN '2026-11-01' AND '2026-11-22' "
            "GROUP BY o.refund_reason ORDER BY refund_order_cnt DESC LIMIT 200"
        ),
        "tags": ["refund_reason", "ad_hoc", "currency_join"],
    },
    {
        "example_id": "SQL-03",
        "question": "按站点和店铺统计本周的订单退款率（排除取消单）",
        "sql": (
            "SELECT o.marketplace, o.store_id, "
            "SUM(CASE WHEN o.order_status = 'REFUNDED' THEN 1 ELSE 0 END) AS refunded_orders, "
            "SUM(CASE WHEN o.order_status != 'CANCELLED' THEN 1 ELSE 0 END) AS valid_orders, "
            "ROUND(SUM(CASE WHEN o.order_status = 'REFUNDED' THEN 1 ELSE 0 END) / NULLIF(SUM(CASE WHEN o.order_status != 'CANCELLED' THEN 1 ELSE 0 END), 0), 4) AS refund_rate "
            "FROM dwd_order_item o "
            "WHERE o.order_date BETWEEN '2026-11-16' AND '2026-11-22' "
            "GROUP BY o.marketplace, o.store_id ORDER BY refund_rate DESC LIMIT 200"
        ),
        "tags": ["refund_rate", "exclude_cancelled"],
    },
    {
        "example_id": "SQL-04",
        "question": "查询美区当前 FBA 库存周转天数低于 15 天且近 7 天广告花费大于 500 美元的 SKU",
        "sql": (
            "SELECT i.store_id, i.marketplace, i.sku, i.fba_available_qty, i.turnover_days, "
            "ROUND(SUM(a.ad_spend * fx.rate), 2) AS ad_spend_7d_usd "
            "FROM dws_inventory_daily i "
            "JOIN dwd_ad_daily a ON i.store_id = a.store_id AND i.sku = a.sku AND a.stat_date BETWEEN '2026-11-16' AND '2026-11-22' "
            "JOIN dim_exchange_rate fx ON a.stat_date = fx.rate_date AND a.currency = fx.from_currency AND fx.to_currency = 'USD' "
            "WHERE i.snapshot_date = (SELECT MAX(snapshot_date) FROM dws_inventory_daily) "
            "AND i.marketplace = 'US' AND i.turnover_days < 15 "
            "GROUP BY i.store_id, i.marketplace, i.sku, i.fba_available_qty, i.turnover_days "
            "HAVING SUM(a.ad_spend * fx.rate) > 500 ORDER BY i.turnover_days ASC LIMIT 200"
        ),
        "tags": ["inventory", "ads", "stockout_risk", "currency_join"],
    },
    {
        "example_id": "SQL-05",
        "question": "按商品类目统计 11 月第 3 周的广告花费、广告销售额、ACoS 与 ROAS（统一折算 USD）",
        "sql": (
            "SELECT d.category, "
            "ROUND(SUM(a.ad_spend * fx.rate), 2) AS ad_spend_usd, "
            "ROUND(SUM(a.ad_sales * fx.rate), 2) AS ad_sales_usd, "
            "ROUND(SUM(a.ad_spend * fx.rate) / NULLIF(SUM(a.ad_sales * fx.rate), 0), 4) AS acos, "
            "ROUND(SUM(a.ad_sales * fx.rate) / NULLIF(SUM(a.ad_spend * fx.rate), 0), 2) AS roas "
            "FROM dwd_ad_daily a "
            "JOIN dim_store_sku d ON a.store_id = d.store_id AND a.sku = d.sku "
            "JOIN dim_exchange_rate fx ON a.stat_date = fx.rate_date AND a.currency = fx.from_currency AND fx.to_currency = 'USD' "
            "WHERE a.stat_date BETWEEN '2026-11-16' AND '2026-11-22' "
            "GROUP BY d.category ORDER BY ad_spend_usd DESC LIMIT 200"
        ),
        "tags": ["ads", "acos", "roas", "category", "currency_join"],
    },
    {
        "example_id": "SQL-06",
        "question": "按站点计算本周全店 TACoS（总广告花费 / 全店净销售额，折算 USD）",
        "sql": (
            "WITH ord AS ("
            "  SELECT o.marketplace, SUM(CASE WHEN o.order_status != 'CANCELLED' THEN (o.item_price - o.discount_amount - o.refund_amount) * fx.rate ELSE 0 END) AS net_sales_usd "
            "  FROM dwd_order_item o JOIN dim_exchange_rate fx ON o.order_date = fx.rate_date AND o.currency = fx.from_currency AND fx.to_currency = 'USD' "
            "  WHERE o.order_date BETWEEN '2026-11-16' AND '2026-11-22' GROUP BY o.marketplace"
            "), ad AS ("
            "  SELECT a.marketplace, SUM(a.ad_spend * fx.rate) AS ad_spend_usd "
            "  FROM dwd_ad_daily a JOIN dim_exchange_rate fx ON a.stat_date = fx.rate_date AND a.currency = fx.from_currency AND fx.to_currency = 'USD' "
            "  WHERE a.stat_date BETWEEN '2026-11-16' AND '2026-11-22' GROUP BY a.marketplace"
            ") "
            "SELECT ord.marketplace, ROUND(ad.ad_spend_usd, 2) AS ad_spend_usd, ROUND(ord.net_sales_usd, 2) AS net_sales_usd, "
            "ROUND(ad.ad_spend_usd / NULLIF(ord.net_sales_usd, 0), 4) AS tacos "
            "FROM ord LEFT JOIN ad ON ord.marketplace = ad.marketplace ORDER BY tacos DESC LIMIT 200"
        ),
        "tags": ["tacos", "cte", "currency_join"],
    },
    {
        "example_id": "SQL-07",
        "question": "对比 SKU-A01 在 11 月第 3 周与 11 月第 2 周的单位 FBA 费用均值和平均折扣率",
        "sql": (
            "SELECT CASE WHEN o.order_date BETWEEN '2026-11-16' AND '2026-11-22' THEN 'W3_1116_1122' ELSE 'W2_1109_1115' END AS week_label, "
            "ROUND(AVG(o.fba_fee), 2) AS avg_fba_fee_usd, "
            "ROUND(SUM(o.discount_amount) / NULLIF(SUM(o.item_price), 0), 4) AS avg_discount_rate "
            "FROM dwd_order_item o "
            "WHERE o.sku = 'SKU-A01' AND o.order_status != 'CANCELLED' "
            "AND o.order_date BETWEEN '2026-11-09' AND '2026-11-22' "
            "GROUP BY week_label LIMIT 200"
        ),
        "tags": ["fba_fee", "discount", "attribution"],
    },
    {
        "example_id": "SQL-08",
        "question": "统计 10 月下单但在 11 月发生退款的跨月退款订单数量和退款总额（折算 USD）",
        "sql": (
            "SELECT o.marketplace, COUNT(*) AS cross_month_refund_orders, "
            "ROUND(SUM(o.refund_amount * fx.rate), 2) AS cross_month_refund_usd "
            "FROM dwd_order_item o "
            "JOIN dim_exchange_rate fx ON o.refund_date = fx.rate_date AND o.currency = fx.from_currency AND fx.to_currency = 'USD' "
            "WHERE o.order_status = 'REFUNDED' "
            "AND o.order_date BETWEEN '2026-10-01' AND '2026-10-31' "
            "AND o.refund_date BETWEEN '2026-11-01' AND '2026-11-30' "
            "GROUP BY o.marketplace ORDER BY cross_month_refund_usd DESC LIMIT 200"
        ),
        "tags": ["cross_month_refund", "refund_date", "currency_join"],
    },
    {
        "example_id": "SQL-09",
        "question": "按广告类型（SP/SB/SD）统计近 30 天各站点广告点击率 CTR 和广告转化率 CVR",
        "sql": (
            "SELECT a.marketplace, a.campaign_type, SUM(a.impressions) AS impressions, SUM(a.clicks) AS clicks, "
            "ROUND(SUM(a.clicks) / NULLIF(SUM(a.impressions), 0), 4) AS ctr, "
            "ROUND(SUM(a.ad_orders) / NULLIF(SUM(a.clicks), 0), 4) AS cvr "
            "FROM dwd_ad_daily a "
            "WHERE a.stat_date BETWEEN '2026-10-24' AND '2026-11-22' "
            "GROUP BY a.marketplace, a.campaign_type ORDER BY a.marketplace, a.campaign_type LIMIT 200"
        ),
        "tags": ["ads", "campaign_type", "ctr", "cvr"],
    },
    {
        "example_id": "SQL-10",
        "question": "按日查询美区近 7 天 GMV 与净销售额（折算人民币 CNY）",
        "sql": (
            "SELECT o.order_date, "
            "ROUND(SUM(o.item_price * fx.rate), 2) AS gmv_cny, "
            "ROUND(SUM(CASE WHEN o.order_status != 'CANCELLED' THEN (o.item_price - o.discount_amount - o.refund_amount) * fx.rate ELSE 0 END), 2) AS net_sales_cny "
            "FROM dwd_order_item o "
            "JOIN dim_exchange_rate fx ON o.order_date = fx.rate_date AND o.currency = fx.from_currency AND fx.to_currency = 'CNY' "
            "WHERE o.marketplace = 'US' AND o.order_date BETWEEN '2026-11-16' AND '2026-11-22' "
            "GROUP BY o.order_date ORDER BY o.order_date ASC LIMIT 200"
        ),
        "tags": ["daily_trend", "cny", "currency_join"],
    },
    {
        "example_id": "SQL-11",
        "question": "查询本周美区广告花费最高的 Top 5 SKU（USD）",
        "sql": (
            "SELECT a.store_id, a.sku, d.product_name, "
            "ROUND(SUM(a.ad_spend * fx.rate), 2) AS ad_spend_usd, "
            "ROUND(SUM(a.ad_spend * fx.rate) / NULLIF(SUM(a.ad_sales * fx.rate), 0), 4) AS acos "
            "FROM dwd_ad_daily a "
            "JOIN dim_store_sku d ON a.store_id = d.store_id AND a.sku = d.sku "
            "JOIN dim_exchange_rate fx ON a.stat_date = fx.rate_date AND a.currency = fx.from_currency AND fx.to_currency = 'USD' "
            "WHERE a.marketplace = 'US' AND a.stat_date BETWEEN '2026-11-16' AND '2026-11-22' "
            "GROUP BY a.store_id, a.sku, d.product_name ORDER BY ad_spend_usd DESC LIMIT 5"
        ),
        "tags": ["top_n", "ads", "sku"],
    },
    {
        "example_id": "SQL-12",
        "question": "按店铺汇总 11 月的取消单数量、取消金额（USD）和取消率",
        "sql": (
            "SELECT o.store_id, o.marketplace, "
            "COUNT(*) AS total_orders, "
            "SUM(CASE WHEN o.order_status = 'CANCELLED' THEN 1 ELSE 0 END) AS cancelled_orders, "
            "ROUND(SUM(CASE WHEN o.order_status = 'CANCELLED' THEN o.item_price * fx.rate ELSE 0 END), 2) AS cancelled_amt_usd, "
            "ROUND(SUM(CASE WHEN o.order_status = 'CANCELLED' THEN 1 ELSE 0 END) / NULLIF(COUNT(*), 0), 4) AS cancel_rate "
            "FROM dwd_order_item o "
            "JOIN dim_exchange_rate fx ON o.order_date = fx.rate_date AND o.currency = fx.from_currency AND fx.to_currency = 'USD' "
            "WHERE o.order_date BETWEEN '2026-11-01' AND '2026-11-22' "
            "GROUP BY o.store_id, o.marketplace ORDER BY cancel_rate DESC LIMIT 200"
        ),
        "tags": ["cancelled", "store_id", "currency_join"],
    },
    {
        "example_id": "SQL-13",
        "question": "统计 FBA 与 FBM 两种履约方式在 11 月的销量与净销售额（USD）",
        "sql": (
            "SELECT d.fulfillment_type, "
            "SUM(CASE WHEN o.order_status IN ('PAID','SHIPPED') THEN o.quantity ELSE 0 END) AS net_units, "
            "ROUND(SUM(CASE WHEN o.order_status != 'CANCELLED' THEN (o.item_price - o.discount_amount - o.refund_amount) * fx.rate ELSE 0 END), 2) AS net_sales_usd "
            "FROM dwd_order_item o "
            "JOIN dim_store_sku d ON o.store_id = d.store_id AND o.sku = d.sku "
            "JOIN dim_exchange_rate fx ON o.order_date = fx.rate_date AND o.currency = fx.from_currency AND fx.to_currency = 'USD' "
            "WHERE o.order_date BETWEEN '2026-11-01' AND '2026-11-22' "
            "GROUP BY d.fulfillment_type ORDER BY net_sales_usd DESC LIMIT 200"
        ),
        "tags": ["fulfillment_type", "fba", "fbm"],
    },
    {
        "example_id": "SQL-14",
        "question": "查询 2026 年 11 月新上架 SKU 的累计销量和净销售额（USD）",
        "sql": (
            "SELECT d.store_id, d.marketplace, d.sku, d.launch_date, "
            "COALESCE(SUM(CASE WHEN o.order_status IN ('PAID','SHIPPED') THEN o.quantity ELSE 0 END), 0) AS net_units, "
            "ROUND(COALESCE(SUM(CASE WHEN o.order_status != 'CANCELLED' THEN (o.item_price - o.discount_amount - o.refund_amount) * fx.rate ELSE 0 END), 0), 2) AS net_sales_usd "
            "FROM dim_store_sku d "
            "LEFT JOIN dwd_order_item o ON d.store_id = o.store_id AND d.sku = o.sku "
            "LEFT JOIN dim_exchange_rate fx ON o.order_date = fx.rate_date AND o.currency = fx.from_currency AND fx.to_currency = 'USD' "
            "WHERE d.launch_date >= '2026-11-01' "
            "GROUP BY d.store_id, d.marketplace, d.sku, d.launch_date ORDER BY net_sales_usd DESC LIMIT 200"
        ),
        "tags": ["new_sku", "launch_date", "left_join"],
    },
    {
        "example_id": "SQL-15",
        "question": "查询某退款率异常 SKU 的明细退款原因分布（按订单数降序）",
        "sql": (
            "SELECT o.sku, o.refund_reason, COUNT(*) AS refund_cnt, "
            "ROUND(SUM(o.refund_amount * fx.rate), 2) AS refund_usd "
            "FROM dwd_order_item o "
            "JOIN dim_exchange_rate fx ON o.order_date = fx.rate_date AND o.currency = fx.from_currency AND fx.to_currency = 'USD' "
            "WHERE o.sku = 'SKU-A01' AND o.order_status = 'REFUNDED' "
            "AND o.order_date BETWEEN '2026-11-01' AND '2026-11-22' "
            "GROUP BY o.sku, o.refund_reason ORDER BY refund_cnt DESC LIMIT 10"
        ),
        "tags": ["drilldown", "refund_reason", "sku"],
    },
]


async def recreate_collection(client, name: str):
    if await client.collection_exists(name):
        await client.delete_collection(name)
    await client.create_collection(
        collection_name=name,
        vectors_config=VectorParams(
            size=app_config.qdrant.embedding_size,
            distance=Distance.COSINE,
        ),
    )


async def sync_custom_collection(
    qdrant_client,
    embedding_client,
    collection_name: str,
    texts: list[str],
    payloads: list[dict],
):
    await recreate_collection(qdrant_client, collection_name)
    embeddings: list[list[float]] = []
    batch_size = 20
    for i in range(0, len(texts), batch_size):
        batch = texts[i : i + batch_size]
        embeddings.extend(await embedding_client.aembed_documents(batch))

    points = [
        PointStruct(id=str(uuid.uuid4()), vector=vec, payload=payload)
        for vec, payload in zip(embeddings, payloads)
    ]
    for i in range(0, len(points), 20):
        await qdrant_client.upsert(collection_name=collection_name, points=points[i : i + 20])
    print(f"  [OK] Qdrant '{collection_name}': upserted {len(points)} points")


async def main():
    meta_mysql_client_manager.init()
    dw_mysql_client_manager.init()
    qdrant_client_manager.init()
    embedding_client_manager.init()
    es_client_manager.init()

    try:
        qdrant = qdrant_client_manager.client
        es = es_client_manager.client
        emb = embedding_client_manager.client
        assert qdrant is not None and es is not None and emb is not None

        # 1. 清理旧索引/集合以保证脚本完全幂等
        print("1. Resetting stale metadata tables & Qdrant/ES indices for idempotent sync...")
        async with meta_mysql_client_manager.session_factory() as meta_session:
            async with meta_session.begin():
                for tbl in ("column_metric", "metric_info", "column_info", "table_info"):
                    await meta_session.execute(text(f"DELETE FROM {tbl}"))

        for col in (ColumnQdrantRepository.collection_name, MetricQdrantRepository.collection_name):
            if await qdrant.collection_exists(col):
                await qdrant.delete_collection(col)

        if await es.indices.exists(index=ValueESRepository.index_name):
            await es.indices.delete(index=ValueESRepository.index_name)

        # 2. 复用 MetaKnowledgeService 同步跨境表结构、指标、字段向量和 ES 枚举值
        print("2. Syncing cross-border tables, columns, metrics, and ES enum values...")
        async with (
            meta_mysql_client_manager.session_factory() as meta_session,
            dw_mysql_client_manager.session_factory() as dw_session,
        ):
            meta_service = MetaKnowledgeService(
                meta_mysql_repository=MetaMySQLRepository(meta_session),
                dw_mysql_repository=DWMySQLRepository(dw_session),
                column_qdrant_repository=ColumnQdrantRepository(qdrant),
                embedding_client=emb,
                value_es_repository=ValueESRepository(es),
                metric_qdrant_repository=MetricQdrantRepository(qdrant),
            )
            await meta_service.build(PROJECT_ROOT / "conf" / "meta_config.yaml")
        await es.indices.refresh(index=ValueESRepository.index_name)

        # 3. 同步跨境术语库 -> Qdrant(terminology_collection)
        print("3. Syncing cross-border terminology knowledge base...")
        term_texts = [
            f"{t['term']} | 别名: {', '.join(t['aliases'])} | 口径: {t['definition']} | 注意: {t['pitfall']}"
            for t in CROSSBORDER_TERMINOLOGIES
        ]
        await sync_custom_collection(qdrant, emb, TERMINOLOGY_COLLECTION, term_texts, CROSSBORDER_TERMINOLOGIES)

        # 4. 同步 15 条跨境 SQL Few-shot -> Qdrant(sql_fewshot_collection)
        print("4. Syncing 15 cross-border SQL Few-shot examples...")
        sql_texts = [
            f"{ex['question']} | tags: {', '.join(ex['tags'])}" for ex in SQL_FEWSHOT_EXAMPLES
        ]
        await sync_custom_collection(qdrant, emb, SQL_FEWSHOT_COLLECTION, sql_texts, SQL_FEWSHOT_EXAMPLES)

        # 5. 从 MySQL kb_anomaly_playbook 同步历史异动复盘案例 -> Qdrant(anomaly_playbook_collection)
        print("5. Syncing kb_anomaly_playbook cases (with audit_status & marketplace payload)...")
        async with dw_mysql_client_manager.session_factory() as dw_session:
            kb_rows = (
                await dw_session.execute(
                    text(
                        """
                        SELECT case_id, title, marketplace, metric_type, symptom,
                               root_cause, verification_steps, recommended_actions, audit_status
                        FROM kb_anomaly_playbook
                        ORDER BY case_id
                        """
                    )
                )
            ).mappings().all()

        kb_payloads = [dict(r) for r in kb_rows]
        kb_texts = [
            f"{r['case_id']} [{r['marketplace']}] {r['title']} | 指标: {r['metric_type']} | 表现: {r['symptom']} | 根因: {r['root_cause']}"
            for r in kb_payloads
        ]
        await sync_custom_collection(qdrant, emb, ANOMALY_PLAYBOOK_COLLECTION, kb_texts, kb_payloads)

        print("\n=== Knowledge Base Sync Complete ===")
        collections = await qdrant.get_collections()
        for c in collections.collections:
            info = await qdrant.get_collection(c.name)
            print(f"  Qdrant {c.name:28s} | points={info.points_count}")
        es_count = await es.count(index=ValueESRepository.index_name)
        print(f"  ES     {ValueESRepository.index_name:28s} | docs={es_count['count']}")
    finally:
        await meta_mysql_client_manager.close()
        await dw_mysql_client_manager.close()
        await qdrant_client_manager.close()
        await es_client_manager.close()


if __name__ == "__main__":
    asyncio.run(main())
