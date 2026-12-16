"""
财务毛利指标数仓接口（故意采用财务团队异构命名风格）

- 路由：POST /api/dw/finance/gross-margin
- 入参风格：begin_dt / end_dt / target_ccy / dims / cond
- 出参风格：毛利率返回浮点小数（如 0.1426），字段采用财务缩写（net_rev / cogs_amt / gp_amt / gm_ratio）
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

router = APIRouter(prefix="/api/dw/finance", tags=["dw-finance"])


class GrossMarginRequest(BaseModel):
    begin_dt: str = Field(..., description="起始日期 YYYY-MM-DD")
    end_dt: str = Field(..., description="结束日期 YYYY-MM-DD")
    target_ccy: Literal["USD", "CNY", "EUR", "GBP", "JPY"] = "USD"
    dims: list[str] = Field(default_factory=list, description="分组维度：marketplace/store_id/sku/asin/category/date")
    cond: dict[str, list[str]] = Field(default_factory=dict, description="过滤条件，如 {'marketplace': ['US']}")


ORD_DIM_MAP = {
    "marketplace": "o.marketplace",
    "store_id": "o.store_id",
    "sku": "o.sku",
    "asin": "o.asin",
    "category": "d.category",
    "date": "DATE_FORMAT(o.order_date, '%Y-%m-%d')",
}

AD_DIM_MAP = {
    "marketplace": "a.marketplace",
    "store_id": "a.store_id",
    "sku": "a.sku",
    "asin": "a.asin",
    "category": "d.category",
    "date": "DATE_FORMAT(a.stat_date, '%Y-%m-%d')",
}


@router.post("/gross-margin")
async def query_gross_margin(
    req: GrossMarginRequest,
    session: AsyncSession = Depends(get_dw_session),
):
    if req.target_ccy not in ALLOWED_CURRENCIES:
        raise HTTPException(status_code=400, detail=f"Unsupported currency: {req.target_ccy}")

    params: dict = {
        "begin_dt": req.begin_dt,
        "end_dt": req.end_dt,
        "target_ccy": req.target_ccy,
    }

    ord_select, ord_group, valid_dims = build_group_by(req.dims, ORD_DIM_MAP)
    ad_select, ad_group, _ = build_group_by(req.dims, AD_DIM_MAP)

    ord_filters = build_filter_clauses(req.cond, ORD_DIM_MAP, params, prefix="of")
    ad_filters = build_filter_clauses(req.cond, AD_DIM_MAP, params, prefix="af")

    ord_where = " AND ".join(["o.order_date BETWEEN :begin_dt AND :end_dt"] + ord_filters)
    ad_where = " AND ".join(["a.stat_date BETWEEN :begin_dt AND :end_dt"] + ad_filters)

    ord_select_prefix = (", ".join(ord_select) + ", ") if ord_select else ""
    ord_group_sql = ("GROUP BY " + ", ".join(ord_group)) if ord_group else ""

    ad_select_prefix = (", ".join(ad_select) + ", ") if ad_select else ""
    ad_group_sql = ("GROUP BY " + ", ".join(ad_group)) if ad_group else ""

    ord_sql = text(
        f"""
        SELECT
            {ord_select_prefix}
            ROUND(COALESCE(SUM(CASE WHEN o.order_status != 'CANCELLED'
                THEN (o.item_price - o.discount_amount - o.refund_amount) * fx.rate ELSE 0 END), 0), 2) AS net_rev,
            ROUND(COALESCE(SUM(CASE WHEN o.order_status IN ('PAID', 'SHIPPED')
                THEN o.quantity * (d.purchase_cost_cny + d.first_leg_cost_cny) * fx_cny.rate ELSE 0 END), 0), 2) AS cogs_amt,
            ROUND(COALESCE(SUM(CASE WHEN o.order_status != 'CANCELLED'
                THEN o.platform_commission * fx.rate ELSE 0 END), 0), 2) AS commission_amt,
            ROUND(COALESCE(SUM(CASE WHEN o.order_status != 'CANCELLED'
                THEN o.fba_fee * fx.rate ELSE 0 END), 0), 2) AS fba_fee_amt,
            ROUND(COALESCE(SUM(CASE WHEN o.order_status != 'CANCELLED'
                THEN o.discount_amount * fx.rate ELSE 0 END), 0), 2) AS discount_amt
        FROM dwd_order_item o
        JOIN dim_store_sku d ON o.store_id = d.store_id AND o.sku = d.sku
        JOIN dim_exchange_rate fx
            ON o.order_date = fx.rate_date AND o.currency = fx.from_currency AND fx.to_currency = :target_ccy
        JOIN dim_exchange_rate fx_cny
            ON o.order_date = fx_cny.rate_date AND fx_cny.from_currency = 'CNY' AND fx_cny.to_currency = :target_ccy
        WHERE {ord_where}
        {ord_group_sql}
        """
    )

    ad_sql = text(
        f"""
        SELECT
            {ad_select_prefix}
            ROUND(COALESCE(SUM(a.ad_spend * fx.rate), 0), 2) AS ad_cost_amt
        FROM dwd_ad_daily a
        JOIN dim_store_sku d ON a.store_id = d.store_id AND a.sku = d.sku
        JOIN dim_exchange_rate fx
            ON a.stat_date = fx.rate_date AND a.currency = fx.from_currency AND fx.to_currency = :target_ccy
        WHERE {ad_where}
        {ad_group_sql}
        """
    )

    ord_rows = (await session.execute(ord_sql, params)).mappings().all()
    ad_rows = (await session.execute(ad_sql, params)).mappings().all()
    as_of_row = (await session.execute(text("SELECT MAX(order_date) AS dt FROM dwd_order_item"))).mappings().one()

    ad_map: dict[tuple, float] = {}
    for row in ad_rows:
        key = tuple(row[d] for d in valid_dims)
        ad_map[key] = float(row["ad_cost_amt"] or 0.0)

    records: list[dict] = []
    for row in ord_rows:
        key = tuple(row[d] for d in valid_dims)
        net_rev = float(row["net_rev"] or 0.0)
        cogs_amt = float(row["cogs_amt"] or 0.0)
        comm_amt = float(row["commission_amt"] or 0.0)
        fba_amt = float(row["fba_fee_amt"] or 0.0)
        discount_amt = float(row["discount_amt"] or 0.0)
        ad_cost = ad_map.get(key, 0.0)

        gp_amt = round(net_rev - cogs_amt - comm_amt - fba_amt - ad_cost, 2)
        gm_ratio = round(gp_amt / net_rev, 4) if net_rev > 0 else None

        item = {d: row[d] for d in valid_dims}
        item.update(
            {
                "net_rev": round(net_rev, 2),
                "cogs_amt": round(cogs_amt, 2),
                "commission_amt": round(comm_amt, 2),
                "fba_fee_amt": round(fba_amt, 2),
                "discount_amt": round(discount_amt, 2),
                "ad_cost_amt": round(ad_cost, 2),
                "gp_amt": gp_amt,
                "gm_ratio": gm_ratio,  # 财务接口故意返回小数（如 0.1426）
            }
        )
        records.append(item)

    records.sort(key=lambda r: (r["gm_ratio"] is None, r["gm_ratio"] if r["gm_ratio"] is not None else 0.0))

    return {
        "code": 0,
        "ccy": req.target_ccy,
        "period": {"begin_dt": req.begin_dt, "end_dt": req.end_dt},
        "data_as_of": str(as_of_row["dt"]) if as_of_row["dt"] else None,
        "formula": "gp_amt = net_rev - cogs_amt - commission_amt - fba_fee_amt - ad_cost_amt",
        "records": records,
    }
