"""用量统计接口。"""

from fastapi import APIRouter

from app.core.deps import DB, CurrentUser
from app.services import quota

router = APIRouter(prefix="/usage", tags=["用量"])


@router.get("/today")
async def today(db: DB, user: CurrentUser) -> dict:
    used = await quota.get_used_today(user.id)
    return {
        "used_tokens": used,
        "daily_limit": user.daily_token_quota,
        "remaining": max(0, user.daily_token_quota - used),
        "usage_ratio": round(used / user.daily_token_quota, 4) if user.daily_token_quota else 0,
    }


@router.get("/stats")
async def stats(db: DB, user: CurrentUser, days: int = 7) -> dict:
    return {
        "days": days,
        "daily": await quota.get_usage_stats(db, user.id, days=min(days, 90)),
    }
