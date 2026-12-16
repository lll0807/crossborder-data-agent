"""
广告投放效果数仓接口（故意采用广告团队异构命名 & 百分比字符串风格）

- 路由：POST /api/dw/ads/perf
- 入参风格：date_from / date_to / currency / dimensions / where
- 出参风格：ACoS / TACoS 返回带百分号的字符串（如 "55.00%"），ROAS 返回浮点数
"""

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from mock_dw_api.db import (
    ALLOWED_CURRENCIES,
    build_filter_clauses,
    build_group_by,
    get_dw_session,
)

router = APIRouter(prefix="/api/dw/ads", tags=["dw-ads"])


class AdsPerfRequest(BaseModel):
    date_from: str = Field(..., description="开始日期 YYYY-MM-DD")
    date_to: str = Field(..., description="结束日期 YYYY-MM-DD")
    currency: Literal["USD", "CNY", "EUR", "GBP", "JPY"] = "USD"
    dimensions: list[str] = Field(default_factory=list)
    where: dict[str, list[str]] = Field(default_factory=dict)


AD_DIM_MAP = {
    "marketplace": "a.marketplace",
    "store_id": "a.store_id",
    "sku": "a.sku",
    "asin": "a.asin",
    "category": "d.category",
    "date": "DATE_FORMAT(a.stat_date, '%Y-%m-%d')",
}

ORD_DIM_MAP = {
    "marketplace": "o.marketplace",
    "store_id": "o.store_id",
    "sku": "o.sku",
    "asin": "o.asin",
    "category": "d.category",
    "date": "DATE_FORMAT(o.order_date, '%Y-%m-%d')",
}


@router.post("/perf")
async def query_ads_performance(
    req: AdsPerfRequest,
    session: AsyncSession = Depends(get_dw_session),
):
    if req.currency not in ALLOWED_CURRENCIES:
        raise HTTPException(status_code=400, detail=f"Unsupported currency: {req.currency}")

    params: dict = {
        "date_from": req.date_from,
        "date_to": req.date_to,
        "currency": req.currency,
    }
    ad_select, ad_group, valid_dims = build_group_by(req.dimensions, AD_DIM_MAP)
    ord_select, ord_group, _ = build_group_by(req.dimensions, ORD_DIM_MAP)

    ad_filters = build_filter_clauses(req.where, AD_DIM_MAP, params, prefix="adf")
    ord_filters = build_filter_clauses(req.where, ORD_DIM_MAP, params, prefix="odf")

    ad_where = " AND ".join(["a.stat_date BETWEEN :date_from AND :date_to"] + ad_filters)
    ord_where = " AND ".join(["o.order_date BETWEEN :date_from AND :date_to"] + ord_filters)

    ad_select_prefix = (", ".join(ad_select) + ", ") if ad_select else ""
    ad_group_sql = ("GROUP BY " + ", ".join(ad_group)) if ad_group else ""

    ord_select_prefix = (", ".join(ord_select) + ", ") if ord_select else ""
    ord_group_sql = ("GROUP BY " + ", ".join(ord_group)) if ord_group else ""

    ad_sql = text(
        f"""
        SELECT
            {ad_select_prefix}
            COALESCE(SUM(a.impressions), 0) AS impressions,
            COALESCE(SUM(a.clicks), 0) AS clicks,
            COALESCE(SUM(a.ad_orders), 0) AS ad_orders,
            ROUND(COALESCE(SUM(a.ad_spend * fx.rate), 0), 2) AS ad_spend,
            ROUND(COALESCE(SUM(a.ad_sales * fx.rate), 0), 2) AS ad_sales
        FROM dwd_ad_daily a
        JOIN dim_store_sku d ON a.store_id = d.store_id AND a.sku = d.sku
        JOIN dim_exchange_rate fx
            ON a.stat_date = fx.rate_date AND a.currency = fx.from_currency AND fx.to_currency = :currency
        WHERE {ad_where}
        {ad_group_sql}
        """
    )

    ord_sql = text(
        f"""
        SELECT
            {ord_select_prefix}
            ROUND(COALESCE(SUM(CASE WHEN o.order_status != 'CANCELLED'
                THEN (o.item_price - o.discount_amount - o.refund_amount) * fx.rate ELSE 0 END), 0), 2) AS total_net_sales
        FROM dwd_order_item o
        JOIN dim_store_sku d ON o.store_id = d.store_id AND o.sku = d.sku
        JOIN dim_exchange_rate fx
            ON o.order_date = fx.rate_date AND o.currency = fx.from_currency AND fx.to_currency = :currency
        WHERE {ord_where}
        {ord_group_sql}
        """
    )

    ad_rows = (await session.execute(ad_sql, params)).mappings().all()
    ord_rows = (await session.execute(ord_sql, params)).mappings().all()
    as_of_row = (await session.execute(text("SELECT MAX(stat_date) AS dt FROM dwd_ad_daily"))).mappings().one()

    net_sales_map: dict[tuple, float] = {}
    for r in ord_rows:
        key = tuple(r[d] for d in valid_dims)
        net_sales_map[key] = float(r["total_net_sales"] or 0.0)

    data_list: list[dict] = []
    for r in ad_rows:
        key = tuple(r[d] for d in valid_dims)
        spend = float(r["ad_spend"] or 0.0)
        ad_sales = float(r["ad_sales"] or 0.0)
        total_net_sales = net_sales_map.get(key, 0.0)

        acos_pct = round((spend / ad_sales) * 100.0, 2) if ad_sales > 0 else None
        roas_x = round(ad_sales / spend, 2) if spend > 0 else None
        tacos_pct = round((spend / total_net_sales) * 100.0, 2) if total_net_sales > 0 else None

        row_dict = {d: r[d] for d in valid_dims}
        row_dict.update(
            {
                "impressions": int(r["impressions"] or 0),
                "clicks": int(r["clicks"] or 0),
                "ad_orders": int(r["ad_orders"] or 0),
                "spend": round(spend, 2),
                "attributed_sales": round(ad_sales, 2),
                "total_net_sales": round(total_net_sales, 2),
                # 广告接口故意返回百分比字符串（如 "55.00%"），由 Phase 2 MCP Adapter 归一化
                "acos_str": f"{acos_pct:.2f}%" if acos_pct is not None else None,
                "tacos_str": f"{tacos_pct:.2f}%" if tacos_pct is not None else None,
                "roas_x": roas_x,
            }
        )
        data_list.append(row_dict)

    return {
        "ok": True,
        "currency": req.currency,
        "window": {"from": req.date_from, "to": req.date_to},
        "snapshot_as_of": str(as_of_row["dt"]) if as_of_row["dt"] else None,
        "data": data_list,
    }
