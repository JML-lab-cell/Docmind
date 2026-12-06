"""Alembic 运行环境：把迁移接到项目的配置与模型上。

三个关键设计：

1. **数据库 URL 从 settings 读，不从 alembic.ini 读**
   避免 alembic.ini 和 .env 两处配置不一致 —— 这是迁移跑错库最常见的原因。

2. **用异步 engine**
   项目用的是 SQLAlchemy 2.0 async，迁移保持同一种连接方式，
   这样 URL 里的 `sqlite+aiosqlite://` 不用为迁移单独准备一份同步 URL。

3. **render_as_batch=True**
   SQLite 不支持 ALTER COLUMN / DROP COLUMN 之类的操作。
   开了 batch 模式后 Alembic 会自动用「建新表 → 拷数据 → 删旧表 → 改名」的方式模拟，
   否则以后加个字段长度限制就会直接报错。
"""

import asyncio
from logging.config import fileConfig

from alembic import context
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

from app.core.config import settings
from app.core.database import Base, apply_sqlite_pragmas
from app.models import *  # noqa: F401,F403  —— 必须导入，target_metadata 才知道有哪些表

# alembic.ini 对象
config = context.config

# 配日志（只配 alembic.ini 里声明的 logger，不影响应用自身的日志配置）。
# disable_existing_loggers 必须为 False，否则会把应用已经在用的 logger 全部禁用。
# 另外允许通过 config.attributes["skip_logging_config"] 完全跳过：
# 应用内调用迁移时（见 app/core/migrations.py）跳过，否则 fileConfig 会重置 root logger
# 的 handlers，把 pytest caplog 之类的外部 handler 冲掉。
if config.config_file_name is not None and not config.attributes.get("skip_logging_config"):
    fileConfig(config.config_file_name, disable_existing_loggers=False)

# autogenerate 靠它比对「模型定义」和「数据库实际结构」的差异
target_metadata = Base.metadata


def get_url() -> str:
    """迁移用的数据库 URL。

    优先级：alembic.ini 里的 sqlalchemy.url（非空时）> settings（即 .env）。

    平时 alembic.ini 那一行是空的，所以实际取值来自 .env —— 保持单一配置来源。
    留这个覆盖口是为了让测试和特殊脚本能把迁移指向临时库，
    否则 env.py 死读 settings 的话，测试里的迁移会直接改到开发数据库上。
    """
    configured = config.get_main_option("sqlalchemy.url")
    if configured:
        return configured
    return settings.database_url


def run_migrations_offline() -> None:
    """离线模式：不连数据库，只把迁移翻译成 SQL 打印出来。

    用途：审查某个迁移到底会执行什么 SQL，或者在没有数据库的环境里生成 DDL。
        alembic upgrade head --sql
    """
    context.configure(
        url=get_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        render_as_batch=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    """在同步连接上执行迁移（由 run_sync 从异步连接切过来）。"""
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        render_as_batch=True,
    )
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    connectable = async_engine_from_config(
        {"sqlalchemy.url": get_url()},
        prefix="sqlalchemy.",
        # 迁移是一次性操作，不需要连接池
        poolclass=pool.NullPool,
    )
    if get_url().startswith("sqlite"):
        apply_sqlite_pragmas(connectable.sync_engine)

    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)

    await connectable.dispose()


def run_migrations_online() -> None:
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
