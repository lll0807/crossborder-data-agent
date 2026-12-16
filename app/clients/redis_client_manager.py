"""
Redis 客户端管理器

统一创建和管理 Redis 异步客户端，
主要服务于 Metrics Gateway T-1 指标缓存、限流熔断状态与多轮对话状态存储
"""

import asyncio
from typing import Optional

from redis.asyncio import Redis

from app.conf.app_config import RedisConfig, app_config


class RedisClientManager:
    """管理 Redis 异步客户端的初始化与关闭"""

    def __init__(self, redis_config: RedisConfig):
        self.redis_config = redis_config
        self.client: Optional[Redis] = None

    def init(self):
        """显式初始化异步 Redis 客户端"""
        self.client = Redis(
            host=self.redis_config.host,
            port=self.redis_config.port,
            db=self.redis_config.db,
            password=self.redis_config.password or None,
            decode_responses=True,
        )

    async def close(self):
        """关闭 Redis 客户端连接"""
        if self.client is not None:
            await self.client.aclose()


redis_client_manager = RedisClientManager(app_config.redis)


if __name__ == "__main__":
    redis_client_manager.init()

    async def test():
        assert redis_client_manager.client is not None
        try:
            pong = await redis_client_manager.client.ping()
            print(f"Redis ping: {pong}")
        finally:
            await redis_client_manager.close()

    asyncio.run(test())
