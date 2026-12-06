"""限流中间件测试。

重点覆盖两个曾经踩过的坑：
1. fakeredis 不支持 evalsha —— 最初用 Lua 脚本的实现会静默降级成"不限流"；
2. 被拒绝的请求不应写入窗口 —— 否则持续被限流的客户端会被永久封禁。
"""

import time

import pytest
from httpx import AsyncClient

from app.core.redis import get_redis
from app.middleware.rate_limit import RateLimitMiddleware


@pytest.fixture
async def clean_redis():
    redis = get_redis()
    await redis.flushdb()
    yield redis
    await redis.flushdb()


async def test_allows_within_limit(clean_redis) -> None:
    mw = RateLimitMiddleware(app=None, limit_per_minute=3)
    now = int(time.time() * 1000)
    for i in range(3):
        assert await mw._count_and_add("k1", now + i) < 3


async def test_rejects_over_limit(clean_redis) -> None:
    mw = RateLimitMiddleware(app=None, limit_per_minute=3)
    now = int(time.time() * 1000)
    for i in range(3):
        await mw._count_and_add("k2", now + i)
    assert await mw._count_and_add("k2", now + 3) >= 3


async def test_rejected_requests_not_recorded(clean_redis) -> None:
    """被拒绝的请求不能进窗口，否则持续被限流的客户端会被永久封禁。"""
    mw = RateLimitMiddleware(app=None, limit_per_minute=3)
    now = int(time.time() * 1000)
    for i in range(10):
        await mw._count_and_add("k3", now + i)
    assert await clean_redis.zcard("k3") == 3


async def test_window_slides(clean_redis) -> None:
    """窗口外的旧记录应被清理，配额自动恢复。"""
    mw = RateLimitMiddleware(app=None, limit_per_minute=3)
    now = int(time.time() * 1000)
    for i in range(5):
        await mw._count_and_add("k4", now + i)
    assert await mw._count_and_add("k4", now + 61_000) == 0


async def test_keys_isolated(clean_redis) -> None:
    """不同来源的限流互不影响。"""
    mw = RateLimitMiddleware(app=None, limit_per_minute=2)
    now = int(time.time() * 1000)
    for i in range(2):
        await mw._count_and_add("ip:1.1.1.1", now + i)
    assert await mw._count_and_add("ip:1.1.1.1", now + 2) >= 2
    assert await mw._count_and_add("ip:2.2.2.2", now + 2) == 0


async def test_health_not_rate_limited(client: AsyncClient) -> None:
    """健康检查必须豁免，否则负载均衡探活会被限流误判为服务不可用。"""
    for _ in range(40):
        r = await client.get("/health")
        assert r.status_code == 200


async def test_rate_limit_enforced_on_api(client: AsyncClient) -> None:
    """真实请求路径上也要生效 —— 这是最初失效的那个场景。"""
    from app.middleware import rate_limit as rl_module

    original = rl_module.settings.rate_limit_per_minute
    rl_module.settings.rate_limit_per_minute = 5
    try:
        statuses = []
        for _ in range(12):
            # 用任意非豁免路径；中间件在路由之前执行，所以 405 也会被计数
            r = await client.get("/api/v1/documents")
            statuses.append(r.status_code)
        assert 429 in statuses, f"限流未生效，状态码: {statuses}"
        assert statuses.count(429) == 7, f"应放行 5 次拒绝 7 次，实际: {statuses}"
    finally:
        rl_module.settings.rate_limit_per_minute = original
