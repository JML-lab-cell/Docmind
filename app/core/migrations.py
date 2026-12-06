"""启动时处理数据库迁移。

为什么需要这个模块：

以前 main.py 在 dev 环境直接 `Base.metadata.create_all()`，有四个问题：
1. **只建不改**：模型加了字段后，已有数据库不会跟着变，查询直接报错
2. **不可复现**：每台机器的库结构取决于「什么时候建的表」，无法对齐
3. **无历史**：没人知道某个字段是哪次改的、为什么加
4. **生产不敢用**：create_all 不会做任何破坏性变更以外的迁移，也无法回滚

改成 Alembic 后，表结构由 migrations/versions/ 下的版本文件管理。
但这带来一个新问题：clone 下来的人如果不跑 `alembic upgrade head`，
应用启动后每个接口都会报 "no such table"。

所以这里做两件事：
- dev 环境自动迁移（auto_migrate），保证开箱即用
- 任何环境都校验版本，落后时打 WARNING 而不是静默出错
"""

import asyncio
import logging
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.config import settings

logger = logging.getLogger("docmind.migrations")

# 项目根目录（app/core/ 的上两级），用绝对路径避免依赖当前工作目录
BASE_DIR = Path(__file__).resolve().parent.parent.parent
ALEMBIC_INI = BASE_DIR / "alembic.ini"
MIGRATIONS_DIR = BASE_DIR / "migrations"


def _alembic_config(url: str | None = None):
    """构造 Alembic Config，脚本目录用绝对路径。

    alembic.ini 里写的是相对路径 "migrations"，Alembic 会相对当前工作目录解析。
    如果 uvicorn 不是从项目根目录启动的（比如 systemd 里配了别的 WorkingDirectory），
    相对路径就会失效。显式覆盖成绝对路径更稳。

    参数 url：显式指定数据库 URL。env.py 优先读 alembic.ini 里的 sqlalchemy.url，
    所以这里设上就能让迁移指向指定库（而不是 .env 里的开发库）。测试靠这个隔离。

    skip_logging_config：应用内调用迁移时跳过 alembic.ini 的日志配置。
    否则 fileConfig 会重置 root logger 的 handlers，把应用自己的日志配置冲掉。
    """
    from alembic.config import Config

    cfg = Config(str(ALEMBIC_INI))
    cfg.set_main_option("script_location", str(MIGRATIONS_DIR))
    cfg.attributes["skip_logging_config"] = True
    if url:
        # configparser 会把 % 当成插值语法（ValueError: invalid interpolation syntax）。
        # Windows 路径经 URL 编码后含 %3A 之类的序列，必须转义成 %% 才能写入。
        cfg.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    return cfg


def get_head_revision() -> str | None:
    """读迁移脚本目录里最新的版本号。纯读文件，不连数据库。"""
    try:
        from alembic.script import ScriptDirectory

        return ScriptDirectory.from_config(_alembic_config()).get_current_head()
    except Exception as exc:
        logger.debug("读取迁移脚本目录失败: %s", exc)
        return None


async def get_current_revision(engine: AsyncEngine) -> str | None:
    """读数据库里记录的版本号。表不存在（全新库）返回 None。"""
    async with engine.connect() as conn:
        try:
            result = await conn.execute(text("SELECT version_num FROM alembic_version"))
            return result.scalar()
        except Exception:
            # 全新库还没有 alembic_version 表
            return None


def _upgrade_sync(url: str | None = None) -> None:
    """在独立线程里执行 alembic upgrade head。

    Alembic 的异步 env.py 内部用 asyncio.run()，而应用启动时已经在事件循环里，
    直接调用会抛 "asyncio.run() cannot be called from a running event loop"。
    放进线程执行就没有这个问题 —— 新线程里没有事件循环，asyncio.run 可以正常建循环。
    """
    from alembic import command

    command.upgrade(_alembic_config(url), "head")


async def run_migrations_if_needed(engine: AsyncEngine) -> None:
    """启动时调用：按配置迁移，并校验版本。

    迁移目标取自传入 engine 的 URL，而不是 settings —— 调用方给哪个库就迁哪个库。
    这样测试传入临时库的 engine 时不会误改开发数据库。
    """
    head = get_head_revision()
    if head is None:
        logger.warning(
            "未找到迁移脚本目录（%s），跳过迁移检查。如果这是生产部署，请确认代码包完整。",
            MIGRATIONS_DIR,
        )
        return

    current = await get_current_revision(engine)

    if current == head:
        logger.info("数据库迁移版本 %s（最新）", head)
        return

    if settings.auto_migrate and settings.env != "prod":
        logger.info("数据库迁移版本 %s → %s，正在自动升级…", current or "无", head)
        # hide_password=False：否则 URL 里的密码会被替换成 ***，迁移连不上
        url = engine.url.render_as_string(hide_password=False)
        try:
            # to_thread 让同步的 alembic 命令在独立线程里跑，不阻塞事件循环
            await asyncio.to_thread(_upgrade_sync, url)
            logger.info("数据库迁移完成，当前版本 %s", head)
        except Exception as exc:
            logger.error("自动迁移失败: %s。请手动执行: alembic upgrade head", exc, exc_info=True)
        return

    # 生产环境（或关闭了 auto_migrate）：只告警，绝不动结构
    if current is None:
        logger.warning(
            "数据库缺少 alembic_version 表，尚未执行任何迁移。请先运行: alembic upgrade head"
        )
    else:
        logger.warning(
            "数据库迁移版本落后：当前 %s，最新 %s。请运行: alembic upgrade head",
            current,
            head,
        )
