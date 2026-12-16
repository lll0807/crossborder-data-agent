"""
供应链 FBA 库存与周转天数数仓接口（GET 风格，返回最新快照日库存周转指标）

- 路由：GET /api/dw/supply/turnover
- 入参风格：as_of_date(可选，默认最新快照日) / group_by / marketplace / store_id / sku / asin / category / only_risk
"""

from fastapi import APIRouter, Depends, Query
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from mock_dw_api.db import build_filter_clauses, build_group_by, get_dw_session

router = APIRouter(prefix="/api/dw/supply", tags=["dw-supply"])

INV_DIM_MAP = {
    "marketplace": "i.marketplace",
    "store_id": "i.store_id",
    "sku": "i.sku",
    "asin": "i.asin",
    "category": "d.category",
    "date": "DATE_FORMAT(i.snapshot_date, '%Y-%m-%d')",
}


def _split_csv(raw: str | None) -> list[str]:
    if not raw:
        return []
    return [x.strip() for x in raw.split(",") if x.strip()]


@router.get("/turnover")
async def query_inventory_turnover(
    as_of_date: str | None = Query(None, description="快照日期 YYYY-MM-DD，留空则取最新快照日"),
    group_by: str | None = Query(None, description="逗号分隔维度，如 marketplace,sku"),
    marketplace: str | None = Query(None),
    store_id: str | None = Query(None),
    sku: str | None = Query(None),
    asin: str | None = Query(None),
    category: str | None = Query(None),
    only_risk: bool = Query(False, description="是否仅返回断货高风险 SKU（turnover_days < 15）"),
    session: AsyncSession = Depends(get_dw_session),
):
    latest_row = (
        await session.execute(text("SELECT MAX(snapshot_date) AS dt FROM dws_inventory_daily"))
    ).mappings().one()
    latest_dt = str(latest_row["dt"]) if latest_row["dt"] else None
    target_dt = as_of_date or latest_dt

    dims = _split_csv(group_by)
    filters = {
        "marketplace": _split_csv(marketplace),
        "store_id": _split_csv(store_id),
        "sku": _split_csv(sku),
        "asin": _split_csv(asin),
        "category": _split_csv(category),
    }

    params: dict = {"snapshot_date": target_dt}
    select_exprs, group_exprs, valid_dims = build_group_by(dims, INV_DIM_MAP)
    filter_clauses = build_filter_clauses(filters, INV_DIM_MAP, params, prefix="invf")
    if only_risk:
        filter_clauses.append("i.stockout_risk_flag = 1")

    where_sql = " AND ".join(["i.snapshot_date = :snapshot_date"] + filter_clauses)
    select_prefix = (", ".join(select_exprs) + ", ") if select_exprs else ""
    group_sql = ("GROUP BY " + ", ".join(group_exprs)) if group_exprs else ""

    sql = text(
        f"""
        SELECT
            {select_prefix}
            COALESCE(SUM(i.fba_available_qty), 0) AS available_qty,
            COALESCE(SUM(i.fba_inbound_qty), 0) AS inbound_qty,
            ROUND(COALESCE(SUM(i.avg_daily_sales_30d), 0), 2) AS avg_daily_sales_30d,
            SUM(i.stockout_risk_flag) AS risk_sku_count
        FROM dws_inventory_daily i
        JOIN dim_store_sku d ON i.store_id = d.store_id AND i.sku = d.sku
        WHERE {where_sql}
        {group_sql}
        """
    )

    rows = (await session.execute(sql, params)).mappings().all()

    rows_out: list[dict] = []
    for r in rows:
        avail = int(r["available_qty"] or 0)
        inbound = int(r["inbound_qty"] or 0)
        avg_daily = float(r["avg_daily_sales_30d"] or 0.0)
        turnover_days = round(avail / avg_daily, 2) if avg_daily > 0 else None

        entry = {d: r[d] for d in valid_dims}
        entry.update(
            {
                "available_qty": avail,
                "inbound_qty": inbound,
                "avg_daily_sales_30d": avg_daily,
                "turnover_days": turnover_days,
                "stockout_risk_flag": 1 if (turnover_days is not None and turnover_days < 15.0) else 0,
                "risk_sku_count": int(r["risk_sku_count"] or 0),
            }
        )
        rows_out.append(entry)

    rows_out.sort(key=lambda x: (x["turnover_days"] is None, x["turnover_days"] or 0.0))

    return {
        "snapshot_date": target_dt,
        "data_as_of": latest_dt,
        "rows": rows_out,
    }
