"""
模拟数仓核心指标 HTTP 服务入口 (Phase 1.2)

默认端口：8001
启动方式：
  uv run uvicorn mock_dw_api.main:app --host 127.0.0.1 --port 8001

支持的故障/慢查询注入 Header（供 Phase 2/5 测试 Partial Failure 局部超时降级）：
- X-Mock-Delay-Ms: <int>             给请求注入指定毫秒延迟（可配合 X-Mock-Target-Domain 限定接口域）
- X-Mock-Fail-Status: <int>          强制返回指定 HTTP 错误码（如 500/503）
- X-Mock-Target-Domain: finance|sales|ads|supply   仅对匹配路径域生效（不传则对全部接口生效）
"""

import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app.clients.mysql_client_manager import dw_mysql_client_manager
from mock_dw_api.routers.ads import router as ads_router
from mock_dw_api.routers.finance import router as finance_router
from mock_dw_api.routers.inventory import router as inventory_router
from mock_dw_api.routers.sales import router as sales_router


@asynccontextmanager
async def lifespan(_app: FastAPI):
    dw_mysql_client_manager.init()
    yield
    await dw_mysql_client_manager.close()


app = FastAPI(
    title="Crossborder Mock DW Metrics API",
    description="模拟数仓团队提供的 4 个异构核心指标 HTTP 接口（毛利/销售/广告/库存周转）",
    version="0.1.0",
    lifespan=lifespan,
)


@app.middleware("http")
async def fault_injection_middleware(request: Request, call_next):
    """通过 HTTP Header 注入可控慢查询或 5xx 故障，用于验证 MCP Gateway Partial Failure"""
    target_domain = request.headers.get("X-Mock-Target-Domain", "").strip().lower()
    path = request.url.path.lower()
    matched = (not target_domain) or (f"/api/dw/{target_domain}/" in path)

    if matched:
        delay_raw = request.headers.get("X-Mock-Delay-Ms")
        if delay_raw and delay_raw.isdigit():
            delay_ms = min(int(delay_raw), 30000)
            if delay_ms > 0:
                await asyncio.sleep(delay_ms / 1000.0)

        fail_raw = request.headers.get("X-Mock-Fail-Status")
        if fail_raw and fail_raw.isdigit():
            code = int(fail_raw)
            return JSONResponse(
                status_code=code,
                content={"error": "mock_injected_failure", "path": request.url.path, "status_code": code},
            )

    return await call_next(request)


@app.get("/health")
async def health():
    return {"status": "ok", "service": "mock_dw_api"}


app.include_router(finance_router)
app.include_router(sales_router)
app.include_router(ads_router)
app.include_router(inventory_router)
