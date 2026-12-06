"""额度管理：按自然日统计用户已消耗 token，超限拒绝。

用 Redis 做当日计数（INCRBY + EXPIRE 到当天结束），
比每次都去 SQL 聚合 usage_logs 快得多；Redis 丢了也只是计数偏小，
有 usage_logs 可以对账重建。
"""

from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import QuotaExceededError
from app.core.redis import get_redis
from app.models.usage import UsageLog


def _quota_key(user_id: int, now: datetime | None = None) -> str:
    now = now or datetime.now()
    return f"quota:{user_id}:{now.strftime('%Y%m%d')}"


def _seconds_until_midnight(now: datetime | None = None) -> int:
    now = now or datetime.now()
    tomorrow = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return max(1, int((tomorrow - now).total_seconds()))


async def get_used_today(user_id: int) -> int:
    redis = get_redis()
    raw = await redis.get(_quota_key(user_id))
    return int(raw) if raw else 0


async def check_quota(user_id: int, daily_limit: int, estimated_tokens: int) -> None:
    """预检：剩余额度不足以支付预估消耗时直接拒绝。

    预估只算 prompt 部分 —— 实际消耗在流结束后才确定，
    但宁可在入口拦下，也不要等生成完才发现超额。
    """
    used = await get_used_today(user_id)
    if used + estimated_tokens > daily_limit:
        raise QuotaExceededError(
            f"今日额度不足：已用 {used}/{daily_limit} tokens",
            details={"used": used, "limit": daily_limit, "estimated": estimated_tokens},
        )


async def record_usage(user_id: int, tokens: int) -> None:
    redis = get_redis()
    key = _quota_key(user_id)
    total = await redis.incrby(key, tokens)
    if total == tokens:  # 首次写入时设置过期时间
        await redis.expire(key, _seconds_until_midnight())


async def get_usage_stats(db: AsyncSession, user_id: int, days: int = 7) -> list[dict]:
    """从 usage_logs 聚合近 N 天的每日用量，供前端画趋势图。"""
    since = datetime.now() - timedelta(days=days)
    stmt = (
        select(
            func.date(UsageLog.created_at).label("date"),
            func.sum(UsageLog.total_tokens).label("tokens"),
            func.count(UsageLog.id).label("requests"),
            func.avg(UsageLog.ttft_ms).label("avg_ttft_ms"),
        )
        .where(UsageLog.user_id == user_id, UsageLog.created_at >= since)
        .group_by(func.date(UsageLog.created_at))
        .order_by(func.date(UsageLog.created_at))
    )
    rows = (await db.execute(stmt)).all()
    return [
        {
            "date": str(row.date),
            "tokens": int(row.tokens or 0),
            "requests": int(row.requests or 0),
            "avg_ttft_ms": round(float(row.avg_ttft_ms), 1) if row.avg_ttft_ms else None,
        }
        for row in rows
    ]
