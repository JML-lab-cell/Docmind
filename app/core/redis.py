"""Redis 客户端：默认 fakeredis，生产切到真实 Redis 只需改配置。"""

from functools import lru_cache

import redis.asyncio as aioredis

from app.core.config import settings


@lru_cache
def get_redis() -> aioredis.Redis:
    """返回进程内单例的异步 Redis 客户端。

    fakeredis 的连接池实现与真 Redis 行为一致，
    所以限流、缓存、分布式锁的代码不需要区分环境。
    """
    if settings.redis_url.startswith("fakeredis://"):
        import fakeredis.aioredis

        return fakeredis.aioredis.FakeRedis(decode_responses=True)
    return aioredis.from_url(settings.redis_url, decode_responses=True)


async def close_redis() -> None:
    if get_redis.cache_info().currsize:
        await get_redis().aclose()
