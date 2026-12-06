"""pytest 公共夹具：独立的测试数据库、异步客户端、已登录用户。"""

from collections.abc import AsyncGenerator

import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.database import Base, get_db
from app.core.redis import get_redis
from app.main import app
from app.models import *  # noqa: F401,F403  —— 注册所有表到 Base.metadata

# 测试用内存数据库：每个测试会话一份，跑完即弃，不污染开发数据
TEST_DB_URL = "sqlite+aiosqlite:///:memory:"

test_engine = create_async_engine(TEST_DB_URL, connect_args={"check_same_thread": False})
TestSessionLocal = async_sessionmaker(
    test_engine, class_=AsyncSession, expire_on_commit=False, autoflush=False
)


@pytest_asyncio.fixture(autouse=True)
async def _reset_redis() -> AsyncGenerator[None, None]:
    """每个测试前清空 Redis。

    限流、额度、分布式锁都存在同一个 fakeredis 实例里，
    不清空的话测试之间会互相污染（跑到第 30 个请求就全被限流）。
    """
    redis = get_redis()
    await redis.flushdb()
    yield
    await redis.flushdb()


@pytest_asyncio.fixture
async def db() -> AsyncGenerator[AsyncSession, None]:
    """每个测试一个全新的库结构，避免测试之间互相干扰。"""
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with TestSessionLocal() as session:
        yield session
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest_asyncio.fixture
async def client(db: AsyncSession) -> AsyncGenerator[AsyncClient, None]:
    """把 app 的 get_db 依赖换成测试库。"""

    async def _override_get_db() -> AsyncGenerator[AsyncSession, None]:
        yield db

    app.dependency_overrides[get_db] = _override_get_db
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


@pytest_asyncio.fixture
async def auth_client(client: AsyncClient) -> AsyncClient:
    """已注册并登录的客户端，自带 Authorization 头。"""
    await client.post(
        "/api/v1/auth/register",
        json={"email": "tester@example.com", "password": "test1234"},
    )
    resp = await client.post(
        "/api/v1/auth/login",
        json={"email": "tester@example.com", "password": "test1234"},
    )
    token = resp.json()["access_token"]
    client.headers["Authorization"] = f"Bearer {token}"
    return client
