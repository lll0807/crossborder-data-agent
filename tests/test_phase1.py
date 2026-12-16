"""
Phase 1 端到端验收测试：
1. mock_dw_api 4 个异构核心指标接口（含多币种汇率折算、3 大预埋异动剧本真值、故障注入 Header）；
2. Qdrant 5 个向量集合（字段/指标/跨境术语/15条SQL Few-shot/历史复盘案例含 APPROVED 权限过滤）与 ES 全文检索。

运行方式：
  uv run pytest tests/test_phase1.py -v
"""

import asyncio

import httpx
import pytest
from qdrant_client.models import FieldCondition, Filter, MatchValue

from app.clients.embedding_client_manager import embedding_client_manager
from app.clients.es_client_manager import es_client_manager
from app.clients.mysql_client_manager import dw_mysql_client_manager
from app.clients.qdrant_client_manager import qdrant_client_manager
from app.repositories.es.value_es_repository import ValueESRepository
from app.repositories.qdrant.column_qdrant_repository import ColumnQdrantRepository
from mock_dw_api.main import app as mock_dw_app


@pytest.mark.asyncio
async def test_mock_dw_api_four_heterogeneous_endpoints():
    dw_mysql_client_manager.init()
    transport = httpx.ASGITransport(app=mock_dw_app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # 1. Finance: SKU-A01 常规周 (~28%) vs 异动周 (~14.26%) + 币种折算
            resp_w2 = await client.post(
                "/api/dw/finance/gross-margin",
                json={
                    "begin_dt": "2026-11-09",
                    "end_dt": "2026-11-15",
                    "target_ccy": "USD",
                    "dims": ["sku"],
                    "cond": {"sku": ["SKU-A01"]},
                },
            )
            assert resp_w2.status_code == 200
            gm_w2 = resp_w2.json()["records"][0]["gm_ratio"]
            assert 0.27 <= gm_w2 <= 0.29, f"Expected ~0.28, got {gm_w2}"

            resp_w3 = await client.post(
                "/api/dw/finance/gross-margin",
                json={
                    "begin_dt": "2026-11-16",
                    "end_dt": "2026-11-22",
                    "target_ccy": "USD",
                    "dims": ["sku"],
                    "cond": {"sku": ["SKU-A01"]},
                },
            )
            assert resp_w3.status_code == 200
            w3_rec = resp_w3.json()["records"][0]
            assert 0.138 <= w3_rec["gm_ratio"] <= 0.148, f"Expected ~0.1426, got {w3_rec}"
            assert resp_w3.json()["data_as_of"] == "2026-11-22"

            # 折算 CNY 一致性校验（毛利率应与 USD 一致）
            resp_w3_cny = await client.post(
                "/api/dw/finance/gross-margin",
                json={
                    "begin_dt": "2026-11-16",
                    "end_dt": "2026-11-22",
                    "target_ccy": "CNY",
                    "dims": ["sku"],
                    "cond": {"sku": ["SKU-A01"]},
                },
            )
            assert resp_w3_cny.status_code == 200
            cny_rec = resp_w3_cny.json()["records"][0]
            assert abs(cny_rec["gm_ratio"] - w3_rec["gm_ratio"]) < 0.002
            assert cny_rec["net_rev"] > w3_rec["net_rev"] * 7.0

            # 2. Sales: GMV vs Net Sales & Refund Rate
            resp_sales = await client.get(
                "/api/dw/sales/gmv-net",
                params={
                    "start_date": "2026-11-16",
                    "end_date": "2026-11-22",
                    "currency": "USD",
                    "group_by": "marketplace",
                    "marketplace": "US,DE",
                },
            )
            assert resp_sales.status_code == 200
            sales_items = {x["marketplace"]: x for x in resp_sales.json()["items"]}
            assert set(sales_items.keys()) == {"US", "DE"}
            assert sales_items["US"]["gmv"] > sales_items["US"]["net_sales"] > 0
            assert sales_items["US"]["cancelled_orders"] > 0
            assert sales_items["US"]["refund_rate"] > 0

            # 3. Ads: SKU-B02 异动周 ACoS == "55.00%"（异构百分比字符串）
            resp_ads = await client.post(
                "/api/dw/ads/perf",
                json={
                    "date_from": "2026-11-16",
                    "date_to": "2026-11-22",
                    "currency": "USD",
                    "dimensions": ["sku"],
                    "where": {"sku": ["SKU-B02"]},
                },
            )
            assert resp_ads.status_code == 200
            ads_row = resp_ads.json()["data"][0]
            assert ads_row["acos_str"] == "55.00%"
            assert ads_row["roas_x"] == pytest.approx(1.82, abs=0.02)

            # 4. Supply: SKU-C03 (<10 天) & SKU-A04 (<15 天)
            resp_inv = await client.get(
                "/api/dw/supply/turnover",
                params={"group_by": "marketplace,sku", "only_risk": "true"},
            )
            assert resp_inv.status_code == 200
            inv_map = {r["sku"]: r for r in resp_inv.json()["rows"]}
            assert "SKU-C03" in inv_map and inv_map["SKU-C03"]["turnover_days"] == 8.0
            assert "SKU-A04" in inv_map and inv_map["SKU-A04"]["turnover_days"] == 12.0

            # 5. Fault Injection: 仅拦截 finance 域返回 503，sales 域仍 200
            resp_fail = await client.post(
                "/api/dw/finance/gross-margin",
                headers={"X-Mock-Target-Domain": "finance", "X-Mock-Fail-Status": "503"},
                json={"begin_dt": "2026-11-16", "end_dt": "2026-11-22", "target_ccy": "USD"},
            )
            assert resp_fail.status_code == 503

            resp_pass = await client.get(
                "/api/dw/sales/gmv-net",
                headers={"X-Mock-Target-Domain": "finance", "X-Mock-Fail-Status": "503"},
                params={"start_date": "2026-11-16", "end_date": "2026-11-22"},
            )
            assert resp_pass.status_code == 200
    finally:
        await dw_mysql_client_manager.close()


@pytest.mark.asyncio
async def test_knowledge_base_qdrant_and_es_retrieval():
    qdrant_client_manager.init()
    embedding_client_manager.init()
    es_client_manager.init()

    try:
        qdrant = qdrant_client_manager.client
        emb = embedding_client_manager.client
        es = es_client_manager.client
        assert qdrant is not None and emb is not None and es is not None

        # 1. 跨境术语召回：ACoS vs TACoS
        q_vec = await emb.aembed_query("ACoS 和 TACoS 广告销售比有什么区别")
        term_hits = await qdrant.query_points(
            collection_name="terminology_collection", query=q_vec, limit=3
        )
        term_ids = {p.payload["term_id"] for p in term_hits.points}
        assert "TERM-01" in term_ids or "TERM-03" in term_ids

        # 2. SQL Few-shot 召回：退款原因分布
        sql_vec = await emb.aembed_query("统计美区不同退款原因的订单数和平均退款金额")
        sql_hits = await qdrant.query_points(
            collection_name="sql_fewshot_collection", query=sql_vec, limit=3
        )
        sql_ids = {p.payload["example_id"] for p in sql_hits.points}
        assert "SQL-02" in sql_ids or "SQL-15" in sql_ids

        # 3. 字段向量召回：头程物流成本
        col_repo = ColumnQdrantRepository(qdrant)
        col_vec = await emb.aembed_query("头程物流成本")
        cols = await col_repo.search(col_vec, score_threshold=0.5, limit=5)
        assert any(c.id == "dim_store_sku.first_leg_cost_cny" for c in cols)

        # 4. 历史复盘案例召回（服务端强制 audit_status='APPROVED' + marketplace='US'）
        case_vec = await emb.aembed_query("美区 FBA 费率跳档和折扣叠加导致毛利率骤降")
        approved_filter = Filter(
            must=[
                FieldCondition(key="audit_status", match=MatchValue(value="APPROVED")),
                FieldCondition(key="marketplace", match=MatchValue(value="US")),
            ]
        )
        case_hits = await qdrant.query_points(
            collection_name="anomaly_playbook_collection",
            query=case_vec,
            query_filter=approved_filter,
            limit=5,
        )
        case_ids = {p.payload["case_id"] for p in case_hits.points}
        assert {"CB-01", "CB-02"}.issubset(case_ids)
        assert "CB-04" not in case_ids and "CB-05" not in case_ids

        # 5. 日本站 APPROVED 过滤 -> 必须零命中（CB-05 是 DRAFT）
        jp_filter = Filter(
            must=[
                FieldCondition(key="audit_status", match=MatchValue(value="APPROVED")),
                FieldCondition(key="marketplace", match=MatchValue(value="JP")),
            ]
        )
        jp_hits = await qdrant.query_points(
            collection_name="anomaly_playbook_collection",
            query=case_vec,
            query_filter=jp_filter,
            limit=5,
        )
        assert len(jp_hits.points) == 0

        # 6. ES 枚举值全文检索
        es_repo = ValueESRepository(es)
        sku_vals = await es_repo.search("SKU-A01", score_threshold=0.1, limit=5)
        assert any(v.value == "SKU-A01" for v in sku_vals)

        reason_vals = await es_repo.search("包装破损", score_threshold=0.1, limit=5)
        assert any(v.column_id == "dwd_order_item.refund_reason" for v in reason_vals)
    finally:
        await qdrant_client_manager.close()
        await es_client_manager.close()


if __name__ == "__main__":
    asyncio.run(test_mock_dw_api_four_heterogeneous_endpoints())
    asyncio.run(test_knowledge_base_qdrant_and_es_retrieval())
    print("All Phase 1 assertions passed!")
