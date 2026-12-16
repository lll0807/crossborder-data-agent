"""
销售与退款指标数仓接口（GET + 逗号分隔查询参数风格）

- 路由：GET /api/dw/sales/gmv-net
- 入参风格：start_date / end_date / currency / group_by(逗号分隔) / marketplace / store_id / sku / asin / category
- 出参风格：包含 GMV、取消单、退款额、净销售额与退款率（小数）
"""

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from mock_dw_api.db import (
    ALLOWED_CURRENCIES,
    build_filter_clauses,
    build_group_by,
    get_dw_session,
)

router = APIRouter(prefix="/api/dw/sales", tags=["dw-sales"])

SALES_DIM_MAP = {
    "marketplace": "o.marketplace",
    "store_id": "o.store_id",
    "sku": "o.sku",
    "asin": "o.asin",
    "category": "d.category",
    "date": "DATE_FORMAT(o.order_date, '%Y-%m-%d')",
}


def _split_csv(raw: str | None) -> list[str]:
    if not raw:
        return []
    return [x.strip() for x in raw.split(",") if x.strip()]


@router.get("/gmv-net")
async def query_gmv_and_net_sales(
    start_date: str = Query(..., description="起始日期 YYYY-MM-DD"),
    end_date: str = Query(..., description="结束日期 YYYY-MM-DD"),
    currency: Literal["USD", "CNY", "EUR", "GBP", "JPY"] = Query("USD"),
    group_by: str | None = Query(None, description="逗号分隔维度，如 marketplace,store_id"),
    marketplace: str | None = Query(None, description="逗号分隔站点过滤，如 US,DE"),
    store_id: str | None = Query(None, description="逗号分隔店铺过滤，如 ST-US-01"),
    sku: str | None = Query(None, description="逗号分隔 SKU 过滤"),
    asin: str | None = Query(None, description="逗号分隔 ASIN 过滤"),
    category: str | None = Query(None, description="逗号分隔类目过滤"),
    session: AsyncSession = Depends(get_dw_session),
):
    if currency not in ALLOWED_CURRENCIES:
        raise HTTPException(status_code=400, detail=f"Unsupported currency: {currency}")

    dims = _split_csv(group_by)
    filters = {
        "marketplace": _split_csv(marketplace),
        "store_id": _split_csv(store_id),
        "sku": _split_csv(sku),
        "asin": _split_csv(asin),
        "category": _split_csv(category),
    }

    params: dict = {
        "start_date": start_date,
        "end_date": end_date,
        "currency": currency,
    }
    select_exprs, group_exprs, valid_dims = build_group_by(dims, SALES_DIM_MAP)
    filter_clauses = build_filter_clauses(filters, SALES_DIM_MAP, params, prefix="sf")

    where_sql = " AND ".join(["o.order_date BETWEEN :start_date AND :end_date"] + filter_clauses)
    select_prefix = (", ".join(select_exprs) + ", ") if select_exprs else ""
    group_sql = ("GROUP BY " + ", ".join(group_exprs)) if group_exprs else ""

    sql = text(
        f"""
        SELECT
            {select_prefix}
            COUNT(*) AS total_orders,
            SUM(CASE WHEN o.order_status = 'CANCELLED' THEN 1 ELSE 0 END) AS cancelled_orders,
            SUM(CASE WHEN o.order_status = 'REFUNDED' THEN 1 ELSE 0 END) AS refunded_orders,
            SUM(CASE WHEN o.order_status != 'CANCELLED' THEN 1 ELSE 0 END) AS valid_orders,
            ROUND(COALESCE(SUM(o.item_price * fx.rate), 0), 2) AS gmv,
            ROUND(COALESCE(SUM(CASE WHEN o.order_status = 'CANCELLED' THEN o.item_price * fx.rate ELSE 0 END), 0), 2) AS cancelled_amount,
            ROUND(COALESCE(SUM(CASE WHEN o.order_status != 'CANCELLED' THEN o.discount_amount * fx.rate ELSE 0 END), 0), 2) AS discount_amount,
            ROUND(COALESCE(SUM(CASE WHEN o.order_status = 'REFUNDED' THEN o.refund_amount * fx.rate ELSE 0 END), 0), 2) AS refund_amount,
            ROUND(COALESCE(SUM(CASE WHEN o.order_status != 'CANCELLED'
                THEN (o.item_price - o.discount_amount - o.refund_amount) * fx.rate ELSE 0 END), 0), 2) AS net_sales
        FROM dwd_order_item o
        JOIN dim_store_sku d ON o.store_id = d.store_id AND o.sku = d.sku
        JOIN dim_exchange_rate fx
            ON o.order_date = fx.rate_date AND o.currency = fx.from_currency AND fx.to_currency = :currency
        WHERE {where_sql}
        {group_sql}
        """
    )

    rows = (await session.execute(sql, params)).mappings().all()
    as_of_row = (await session.execute(text("SELECT MAX(order_date) AS dt FROM dwd_order_item"))).mappings().one()

    items: list[dict] = []
    for r in rows:
        valid_orders = int(r["valid_orders"] or 0)
        refunded_orders = int(r["refunded_orders"] or 0)
        refund_rate = round(refunded_orders / valid_orders, 4) if valid_orders > 0 else 0.0
        entry = {d: r[d] for d in valid_dims}
        entry.update(
            {
                "total_orders": int(r["total_orders"] or 0),
                "cancelled_orders": int(r["cancelled_orders"] or 0),
                "refunded_orders": refunded_orders,
                "valid_orders": valid_orders,
                "gmv": float(r["gmv"] or 0.0),
                "cancelled_amount": float(r["cancelled_amount"] or 0.0),
                "discount_amount": float(r["discount_amount"] or 0.0),
                "refund_amount": float(r["refund_amount"] or 0.0),
                "net_sales": float(r["net_sales"] or 0.0),
                "refund_rate": refund_rate,
            }
        )
        items.append(entry)

    return {
        "status": "ok",
        "currency": currency,
        "date_range": [start_date, end_date],
        "data_as_of": str(as_of_row["dt"]) if as_of_row["dt"] else None,
        "items": items,
    }
