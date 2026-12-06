"""认证相关的请求/响应模型。"""

import re

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator

# 密码复杂度：至少 8 位，含字母和数字
_PASSWORD_RE = re.compile(r"^(?=.*[A-Za-z])(?=.*\d).{8,72}$")


class RegisterRequest(BaseModel):
    email: EmailStr
    password: str = Field(..., min_length=8, max_length=72)

    @field_validator("password")
    @classmethod
    def check_complexity(cls, v: str) -> str:
        if not _PASSWORD_RE.match(v):
            raise ValueError("密码需至少 8 位，且同时包含字母和数字")
        return v


class LoginRequest(BaseModel):
    email: EmailStr
    password: str = Field(..., min_length=1, max_length=72)


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int = Field(..., description="令牌有效期（秒）")


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    email: str
    role: str
    daily_token_quota: int
    is_active: bool
