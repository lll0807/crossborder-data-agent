"""
Phase 0 基础设施与依赖连通性自检脚本

用法：
  uv run python scripts/check_env.py          # 检查中间件、核心依赖，以及已配置的 LLM/Embedding API
  uv run python scripts/check_env.py --strict # 严格模式：要求 LLM 与 Embedding API 也必须通过
"""

import argparse
import asyncio
import sys
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import text

# 确保从任意目录执行脚本都能导入 app.*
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
from app.clients.redis_client_manager import redis_client_manager  # noqa: E402
from app.conf.app_config import app_config  # noqa: E402


@dataclass
class CheckResult:
    name: str
    status: str  # PASS | FAIL | SKIP
    detail: str


def _is_placeholder_key(api_key: str | None) -> bool:
    if not api_key:
        return True
    cleaned = api_key.strip()
    return cleaned == "" or cleaned == "your_api_key_here"


async def check_core_libs() -> CheckResult:
    try:
        from importlib.metadata import version

        import fastapi
        import fastmcp
        import httpx
        import langfuse
        import langgraph
        import redis
        import sqlglot

        assert langfuse and langgraph
        parsed = sqlglot.parse_one(
            "SELECT store_id, SUM(gmv) FROM dwd_order_item GROUP BY 1", read="mysql"
        )
        assert parsed is not None
        return CheckResult(
            name="Core Python Libs",
            status="PASS",
            detail=(
                f"fastapi={fastapi.__version__}, fastmcp={fastmcp.__version__}, "
                f"sqlglot={sqlglot.__version__}, httpx={httpx.__version__}, "
                f"redis={redis.__version__}, langgraph={version('langgraph')}, "
                f"langfuse={version('langfuse')}"
            ),
        )
    except Exception as e:
        return CheckResult(name="Core Python Libs", status="FAIL", detail=str(e))


async def check_mysql(label: str, manager) -> CheckResult:
    manager.init()
    try:
        async with manager.session_factory() as session:
            row = (await session.execute(text("SELECT VERSION(), DATABASE()"))).one()
            return CheckResult(
                name=f"MySQL ({label})",
                status="PASS",
                detail=f"version={row[0]}, database={row[1]}",
            )
    except Exception as e:
        return CheckResult(name=f"MySQL ({label})", status="FAIL", detail=str(e))
    finally:
        await manager.close()


async def check_qdrant() -> CheckResult:
    qdrant_client_manager.init()
    try:
        assert qdrant_client_manager.client is not None
        collections = await qdrant_client_manager.client.get_collections()
        names = [c.name for c in collections.collections]
        return CheckResult(
            name="Qdrant",
            status="PASS",
            detail=f"{app_config.qdrant.host}:{app_config.qdrant.port}, collections={names}",
        )
    except Exception as e:
        return CheckResult(name="Qdrant", status="FAIL", detail=str(e))
    finally:
        await qdrant_client_manager.close()


async def check_elasticsearch() -> CheckResult:
    es_client_manager.init()
    try:
        assert es_client_manager.client is not None
        info = await es_client_manager.client.info()
        health = await es_client_manager.client.cluster.health()
        version = info["version"]["number"]
        status = health["status"]
        return CheckResult(
            name="Elasticsearch",
            status="PASS",
            detail=f"version={version}, cluster_status={status}",
        )
    except Exception as e:
        return CheckResult(name="Elasticsearch", status="FAIL", detail=str(e))
    finally:
        await es_client_manager.close()


async def check_redis() -> CheckResult:
    redis_client_manager.init()
    try:
        assert redis_client_manager.client is not None
        pong = await redis_client_manager.client.ping()
        await redis_client_manager.client.set("phase0:healthcheck", "ok", ex=30)
        val = await redis_client_manager.client.get("phase0:healthcheck")
        await redis_client_manager.client.delete("phase0:healthcheck")
        return CheckResult(
            name="Redis",
            status="PASS",
            detail=f"{app_config.redis.host}:{app_config.redis.port}, ping={pong}, rw={val}",
        )
    except Exception as e:
        return CheckResult(name="Redis", status="FAIL", detail=str(e))
    finally:
        await redis_client_manager.close()


async def check_llm() -> CheckResult:
    if _is_placeholder_key(app_config.llm.api_key):
        return CheckResult(
            name="LLM API",
            status="SKIP",
            detail="未检测到有效 LLM_API_KEY（请复制 .env.example 为 .env 并填入真实 Key）",
        )
    try:
        from langchain.chat_models import init_chat_model

        llm = init_chat_model(
            model=app_config.llm.model_name,
            model_provider="openai",
            base_url=app_config.llm.base_url,
            api_key=app_config.llm.api_key,
            temperature=0,
            max_tokens=16,
            timeout=20,
        )
        resp = await llm.ainvoke("只回复 OK")
        content = str(resp.content).strip()
        return CheckResult(
            name="LLM API",
            status="PASS",
            detail=f"model={app_config.llm.model_name}, reply={content!r}",
        )
    except Exception as e:
        return CheckResult(name="LLM API", status="FAIL", detail=str(e))


async def check_embedding() -> CheckResult:
    provider = app_config.embedding.provider
    if provider == "openai" and _is_placeholder_key(app_config.embedding.api_key):
        return CheckResult(
            name=f"Embedding ({provider})",
            status="SKIP",
            detail="未检测到有效 EMBEDDING_API_KEY / LLM_API_KEY（请在 .env 中配置）",
        )
    try:
        embedding_client_manager.init()
        assert embedding_client_manager.client is not None
        vec = await embedding_client_manager.client.aembed_query("跨境电商毛利率分析")
        expected_dim = app_config.qdrant.embedding_size
        if len(vec) != expected_dim:
            return CheckResult(
                name=f"Embedding ({provider})",
                status="FAIL",
                detail=f"维度不匹配: actual={len(vec)}, expected={expected_dim}",
            )
        return CheckResult(
            name=f"Embedding ({provider})",
            status="PASS",
            detail=f"model={app_config.embedding.model}, dim={len(vec)}",
        )
    except Exception as e:
        return CheckResult(name=f"Embedding ({provider})", status="FAIL", detail=str(e))


async def main(strict: bool) -> int:
    results = [
        await check_core_libs(),
        await check_mysql("meta", meta_mysql_client_manager),
        await check_mysql("dw", dw_mysql_client_manager),
        await check_qdrant(),
        await check_elasticsearch(),
        await check_redis(),
        await check_llm(),
        await check_embedding(),
    ]

    print("\n=== Crossborder Data Agent — Phase 0 环境自检结果 ===")
    for item in results:
        print(f"[{item.status:4s}] {item.name:20s} | {item.detail}")

    has_fail = any(r.status == "FAIL" for r in results)
    has_skip = any(r.status == "SKIP" for r in results)
    if has_fail or (strict and has_skip):
        print("\n状态：未完全通过（存在 FAIL，或 --strict 模式下存在 SKIP）。")
        return 1

    if has_skip:
        print("\n状态：本地中间件与 Python 依赖全部通过；填入 .env 后可运行 `--strict` 验收 LLM/Embedding。")
    else:
        print("\n状态：全部检查项 PASS，Phase 0 验收达标！")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Phase 0 环境连通性自检")
    parser.add_argument("--strict", action="store_true", help="将 SKIP 视为失败（要求 LLM/Embedding 也必须连通）")
    args = parser.parse_args()
    raise SystemExit(asyncio.run(main(strict=args.strict)))
