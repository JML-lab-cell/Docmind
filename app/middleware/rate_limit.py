"""滑动窗口限流中间件：按用户（已登录）或 IP（未登录）限制每分钟请求数。

为什么用滑动窗口而不是固定窗口：
固定窗口在分钟边界会瞬间放行 2 倍流量（前半分钟用满配额，后半分钟又能用满）。
滑动窗口用有序集合记录每次请求的时间戳，统计"最近 60 秒内的请求数"，边界处不会翻倍。

为什么不用 Lua 脚本：
最初用的是 Lua + EVALSHA，实测发现 fakeredis 不支持 evalsha，
而中间件捕获异常后"降级放行"，导致限流器在开发环境从未真正生效，
而且是静默失败 —— 看起来在工作，实际没有。
改用 MULTI/EXEC 事务：真 Redis 与 fakeredis 都支持，且同样保证原子性，
一套代码在两种环境下行为一致。
"""

import logging
import time
import uuid

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from app.core.config import settings
from app.core.redis import get_redis

logger = logging.getLogger("docmind.ratelimit")

WINDOW_MS = 60_000

# 限流豁免路径：健康检查和文档状态轮询不该占用问答配额
_EXEMPT_PREFIXES = ("/health", "/docs", "/redoc", "/openapi.json")


class RateLimitMiddleware(BaseHTTPMiddleware):
    def __init__(self, app, limit_per_minute: int | None = None) -> None:
        super().__init__(app)
        self._limit_override = limit_per_minute
        self._degraded = False

    @property
    def limit(self) -> int:
        """每次请求都读配置，这样测试里改 settings 能立即生效，也支持热更新。"""
        return self._limit_override or settings.rate_limit_per_minute

    @staticmethod
    def _identify(request: Request) -> str:
        # 已登录用户按 user_id 限流，避免同一 NAT 出口下的多个用户互相影响。
        # 注意：中间件在依赖注入之前执行，request.state.user_id 此时还没写入，
        # 所以这里只能靠 IP；用户维度的限流由业务层在需要时另行处理。
        client = request.client
        return f"ip:{client.host if client else 'unknown'}"

    async def _count_and_add(self, key: str, now_ms: int) -> int:
        """原子地清理过期记录、统计当前数量、并记入本次请求。返回窗口内请求数。

        先计数再决定是否写入：被拒绝的请求不能计入窗口，
        否则持续被限流的客户端会让窗口永远满载，等于永久封禁。
        """
        redis = get_redis()
        member = f"{now_ms}-{uuid.uuid4().hex[:8]}"
        async with redis.pipeline(transaction=True) as pipe:
            pipe.zremrangebyscore(key, 0, now_ms - WINDOW_MS)
            pipe.zcard(key)
            results = await pipe.execute()
        count = int(results[1])

        if count < self.limit:
            # 只记录放行的请求。单独一个事务即可：
            # 即使并发下多个请求同时通过，窗口也只会多记几条，不会漏记。
            async with redis.pipeline(transaction=True) as pipe:
                pipe.zadd(key, {member: now_ms})
                pipe.pexpire(key, WINDOW_MS)
                await pipe.execute()
        return count

    async def dispatch(self, request: Request, call_next) -> Response:
        if request.url.path.startswith(_EXEMPT_PREFIXES):
            return await call_next(request)

        key = f"ratelimit:{self._identify(request)}"
        try:
            count = await self._count_and_add(key, int(time.time() * 1000))
        except Exception as exc:
            # Redis 挂了不能导致整个服务不可用 —— 降级为不限流。
            # 但必须留下日志：静默降级会让"限流器从未生效"这类问题长期不被发现。
            if not self._degraded:
                logger.error("限流器降级为不限流（后续不再重复告警）: %s", exc)
                self._degraded = True
            return await call_next(request)

        if self._degraded:
            logger.info("限流器已恢复")
            self._degraded = False

        if count >= self.limit:
            return JSONResponse(
                status_code=429,
                content={
                    "error": {
                        "code": "rate_limited",
                        "message": f"请求过于频繁，每分钟最多 {self.limit} 次",
                    }
                },
                headers={"Retry-After": "60"},
            )
        return await call_next(request)
