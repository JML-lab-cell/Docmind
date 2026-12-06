"""认证与权限测试。"""

import pytest
from httpx import AsyncClient


async def test_register_and_login(client: AsyncClient) -> None:
    r = await client.post(
        "/api/v1/auth/register", json={"email": "a@example.com", "password": "test1234"}
    )
    assert r.status_code == 201
    assert r.json()["email"] == "a@example.com"
    assert "hashed_password" not in r.json(), "响应里不能泄露密码哈希"

    r = await client.post(
        "/api/v1/auth/login", json={"email": "a@example.com", "password": "test1234"}
    )
    assert r.status_code == 200
    assert r.json()["token_type"] == "bearer"
    assert r.json()["access_token"]


async def test_duplicate_email_rejected(client: AsyncClient) -> None:
    payload = {"email": "dup@example.com", "password": "test1234"}
    assert (await client.post("/api/v1/auth/register", json=payload)).status_code == 201
    r = await client.post("/api/v1/auth/register", json=payload)
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "email_taken"


@pytest.mark.parametrize("password", ["12345678", "abcdefgh", "short1"])
async def test_weak_password_rejected(client: AsyncClient, password: str) -> None:
    """密码必须至少 8 位且同时含字母和数字。"""
    r = await client.post(
        "/api/v1/auth/register", json={"email": "b@example.com", "password": password}
    )
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "validation_error"


async def test_wrong_password(client: AsyncClient) -> None:
    await client.post(
        "/api/v1/auth/register", json={"email": "c@example.com", "password": "test1234"}
    )
    r = await client.post(
        "/api/v1/auth/login", json={"email": "c@example.com", "password": "wrongpass1"}
    )
    assert r.status_code == 401


async def test_login_nonexistent_user_same_message(client: AsyncClient) -> None:
    """用户不存在和密码错误必须返回同样的提示，避免接口被用来枚举邮箱。"""
    r = await client.post(
        "/api/v1/auth/login", json={"email": "ghost@example.com", "password": "test1234"}
    )
    assert r.status_code == 401
    assert r.json()["error"]["message"] == "邮箱或密码错误"


async def test_protected_endpoint_requires_token(client: AsyncClient) -> None:
    r = await client.get("/api/v1/documents")
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "unauthorized"


async def test_invalid_token_rejected(client: AsyncClient) -> None:
    r = await client.get("/api/v1/documents", headers={"Authorization": "Bearer garbage"})
    assert r.status_code == 401


async def test_me_returns_current_user(auth_client: AsyncClient) -> None:
    r = await auth_client.get("/api/v1/auth/me")
    assert r.status_code == 200
    assert r.json()["email"] == "tester@example.com"
