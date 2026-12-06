"""异步数据库层：engine、session factory、声明式基类。"""

from collections.abc import AsyncGenerator

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from app.core.config import settings


class Base(DeclarativeBase):
    """所有 ORM 模型的基类。"""


def apply_sqlite_pragmas(sync_engine) -> None:
    """给 SQLite engine 挂上 PRAGMA。

    抽成函数是因为有两个 engine 需要它：应用运行时 engine，以及 Alembic 迁移用的 engine。
    只在 SQLite 下调用，其他方言不支持这些 PRAGMA。

    - journal_mode=WAL：读写不互相阻塞。默认模式下多进程并发写会直接抛
      "database is locked"（压测 4 进程时实测复现），WAL 消除这个问题
    - busy_timeout=10000：拿不到锁时等待 10 秒而不是立刻报错
    - synchronous=NORMAL：WAL 模式下足够安全，减少 fsync 次数
    - foreign_keys=ON：SQLite 默认**不执行**外键约束，ondelete=CASCADE 是空话。
      迁移时必须打开，否则删用户不会级联删除其文档和切片
    """

    @event.listens_for(sync_engine, "connect")
    def _set_pragma(dbapi_conn, _connection_record) -> None:
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA busy_timeout=10000")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()


# SQLite 需要 check_same_thread=False；其他方言不接受这个参数，所以按 URL 判断
_connect_args = {"check_same_thread": False} if settings.database_url.startswith("sqlite") else {}

engine = create_async_engine(
    settings.database_url,
    echo=settings.debug and settings.env == "dev",
    pool_pre_ping=True,
    connect_args=_connect_args,
)

if settings.database_url.startswith("sqlite"):
    apply_sqlite_pragmas(engine.sync_engine)


AsyncSessionLocal = async_sessionmaker(
    engine,
    class_=AsyncSession,
    expire_on_commit=False,  # 避免 commit 后访问属性触发二次查询（异步下会报错）
    autoflush=False,
)


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """FastAPI 依赖注入用：每个请求一个 session，退出时自动关闭。

    不在这里统一 commit —— 写操作由 service 层显式提交，
    这样业务代码的事务边界清晰，也方便测试里回滚。
    """
    async with AsyncSessionLocal() as session:
        yield session
