"""FastAPI 应用入口：装配中间件、路由、生命周期钩子。"""

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.v1 import api_router
from app.core.config import settings
from app.core.database import engine
from app.core.exceptions import register_exception_handlers
from app.core.logging import setup_logging
from app.core.migrations import run_migrations_if_needed
from app.core.redis import close_redis
from app.middleware import RateLimitMiddleware, RequestContextMiddleware
from app.models import *  # noqa: F401,F403  —— 必须导入，Base 才能感知到所有表

logger = logging.getLogger("docmind.main")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """应用启动/关闭时的钩子。"""
    setup_logging("DEBUG" if settings.debug else "INFO")
    logger.info("启动 %s (env=%s)", settings.app_name, settings.env)

    # 表结构由 Alembic 管理（migrations/versions/）。
    # dev 环境会自动升级到最新版本；生产环境只校验、不改动结构。
    await run_migrations_if_needed(engine)

    yield

    logger.info("关闭应用，释放连接")
    await close_redis()
    await engine.dispose()


def create_app() -> FastAPI:
    app = FastAPI(
        title=f"{settings.app_name} API",
        description=(
            "基于 FastAPI 的 RAG 知识库问答服务：文档解析与切片、向量检索、"
            "SSE 流式生成、语义缓存、token 计费与限流。"
        ),
        version="0.1.0",
        lifespan=lifespan,
        docs_url="/docs",
        # 生产环境关掉交互式文档，避免暴露接口结构
        openapi_url="/openapi.json" if settings.env != "prod" else None,
    )

    # 中间件顺序：后注册的在最外层。请求上下文要最外层，
    # 这样限流拒绝的请求也会带上 request_id 便于排查。
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"] if settings.env == "dev" else [],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.add_middleware(RateLimitMiddleware)
    app.add_middleware(RequestContextMiddleware)

    register_exception_handlers(app)
    app.include_router(api_router, prefix=settings.api_prefix)

    @app.get("/health", tags=["系统"], summary="健康检查")
    async def health() -> dict:
        """供负载均衡和容器编排探活。刻意做成同步函数，不触碰任何外部依赖。"""
        return {"status": "ok", "app": settings.app_name, "env": settings.env}

    return app


app = create_app()
