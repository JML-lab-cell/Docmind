"""FastAPI 依赖注入：数据库会话、当前用户、Redis。"""

from typing import Annotated

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.exceptions import AuthError, ForbiddenError
from app.core.security import decode_access_token
from app.models.user import User

# auto_error=False：自己抛 AuthError，保证错误体格式统一
_bearer = HTTPBearer(auto_error=False)

DB = Annotated[AsyncSession, Depends(get_db)]


async def get_current_user(
    request: Request,
    db: DB,
    creds: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)] = None,
) -> User:
    if creds is None or not creds.credentials:
        raise AuthError("缺少访问令牌")

    payload = decode_access_token(creds.credentials)
    try:
        user_id = int(payload["sub"])
    except (KeyError, TypeError, ValueError) as exc:
        raise AuthError("令牌载荷异常") from exc

    user = await db.get(User, user_id)
    if user is None:
        raise AuthError("用户不存在")
    if not user.is_active:
        raise ForbiddenError("账号已被禁用")

    # 写进 request.state，供限流中间件按用户维度计数
    request.state.user_id = user.id
    return user


CurrentUser = Annotated[User, Depends(get_current_user)]


async def get_admin_user(user: CurrentUser) -> User:
    if user.role != "admin":
        raise ForbiddenError("需要管理员权限")
    return user


AdminUser = Annotated[User, Depends(get_admin_user)]


async def get_user_by_email(db: AsyncSession, email: str) -> User | None:
    result = await db.execute(select(User).where(User.email == email.lower()))
    return result.scalar_one_or_none()
