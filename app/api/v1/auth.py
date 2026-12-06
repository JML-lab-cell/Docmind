"""认证接口：注册、登录、查看当前用户。"""

from fastapi import APIRouter, status
from sqlalchemy.exc import IntegrityError

from app.core.config import settings
from app.core.deps import DB, CurrentUser, get_user_by_email
from app.core.exceptions import AuthError
from app.core.security import create_access_token, hash_password, verify_password
from app.models.user import User
from app.schemas.auth import LoginRequest, RegisterRequest, TokenResponse, UserOut

router = APIRouter(prefix="/auth", tags=["认证"])


@router.post("/register", response_model=UserOut, status_code=status.HTTP_201_CREATED)
async def register(payload: RegisterRequest, db: DB) -> User:
    email = payload.email.lower()
    if await get_user_by_email(db, email):
        raise AuthError("该邮箱已注册", code="email_taken")

    user = User(
        email=email,
        hashed_password=hash_password(payload.password),
        daily_token_quota=settings.daily_token_quota,
    )
    db.add(user)
    try:
        await db.commit()
    except IntegrityError:
        # 两个并发注册同一邮箱时，唯一索引会拦住第二个
        await db.rollback()
        raise AuthError("该邮箱已注册", code="email_taken") from None
    await db.refresh(user)
    return user


@router.post("/login", response_model=TokenResponse)
async def login(payload: LoginRequest, db: DB) -> TokenResponse:
    user = await get_user_by_email(db, payload.email.lower())
    # 用户不存在和密码错误返回同一句话，避免接口被用来枚举邮箱
    if user is None or not verify_password(payload.password, user.hashed_password):
        raise AuthError("邮箱或密码错误")
    if not user.is_active:
        raise AuthError("账号已被禁用")

    return TokenResponse(
        access_token=create_access_token(str(user.id), {"role": user.role}),
        expires_in=settings.access_token_expire_minutes * 60,
    )


@router.get("/me", response_model=UserOut)
async def me(user: CurrentUser) -> User:
    return user
