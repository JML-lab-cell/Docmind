"""迁移版本校验测试。

核心价值：锁住「模型定义」和「迁移脚本」的一致性。
改了 app/models/ 却忘了跑 `alembic revision --autogenerate`，
这个测试会直接失败 —— 否则这个疏漏要等到部署时才暴露成 "no such table"。
"""

from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.database import Base
from app.core.migrations import (
    ALEMBIC_INI,
    BASE_DIR,
    MIGRATIONS_DIR,
    get_current_revision,
    get_head_revision,
    run_migrations_if_needed,
)
from app.models import *  # noqa: F401,F403


def _config(url: str | None = None) -> Config:
    """构造 Alembic Config。

    必须设 skip_logging_config：否则 env.py 里的 fileConfig 会重置 root logger 的
    handlers，把 pytest 的 caplog handler 冲掉，导致告警断言抓不到日志。
    """
    cfg = Config(str(ALEMBIC_INI))
    cfg.set_main_option("script_location", str(MIGRATIONS_DIR))
    cfg.attributes["skip_logging_config"] = True
    if url:
        # % 必须转义，否则 configparser 把它当插值语法报错
        cfg.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    return cfg


def test_migration_files_exist() -> None:
    """迁移目录结构必须完整，缺了会让启动时的迁移检查静默跳过。"""
    assert ALEMBIC_INI.exists(), f"缺少 {ALEMBIC_INI}"
    assert (MIGRATIONS_DIR / "env.py").exists(), "缺少 migrations/env.py"
    assert (MIGRATIONS_DIR / "script.py.mako").exists(), "缺少 script.py.mako"
    versions = list((MIGRATIONS_DIR / "versions").glob("*.py"))
    assert versions, "migrations/versions/ 下没有任何迁移脚本"


def test_single_head_revision() -> None:
    """迁移链必须只有一个 head。

    出现多个 head 说明有人在两个分支上各生成了一个迁移，
    `alembic upgrade head` 会报错要求先 merge —— 这在部署时才炸就太晚了。
    """
    script = ScriptDirectory.from_config(_config())
    heads = script.get_heads()
    assert len(heads) == 1, f"迁移链有多个 head：{heads}，需要执行 alembic merge"


def test_head_revision_readable() -> None:
    """启动时的版本校验依赖这个函数，它不能返回 None。"""
    assert get_head_revision() is not None


def test_models_match_migrations(tmp_path: Path) -> None:
    """模型定义与迁移脚本必须一致。

    在临时库上跑完所有迁移，再用 autogenerate 对比「库结构」与「模型」，
    应当检测不到任何差异。有差异就说明模型改了但没生成迁移。
    """
    db_path = tmp_path / "check.db"
    cfg = _config(f"sqlite+aiosqlite:///{db_path}")
    command.upgrade(cfg, "head")

    # 用同步引擎反射库结构，与 Base.metadata 对比
    from sqlalchemy import create_engine

    sync_engine = create_engine(f"sqlite:///{db_path}")
    try:
        from alembic.autogenerate import compare_metadata
        from alembic.migration import MigrationContext

        with sync_engine.connect() as conn:
            ctx = MigrationContext.configure(conn)
            diff = compare_metadata(ctx, Base.metadata)
    finally:
        sync_engine.dispose()

    assert diff == [], (
        "模型与迁移不一致，改了 app/models/ 后需要执行：\n"
        "  alembic revision --autogenerate -m '描述改动'\n"
        f"检测到的差异：{diff}"
    )


@pytest.mark.asyncio
async def test_auto_migrate_creates_tables(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """全新库在 dev 环境应自动迁移出所有表。"""
    db_path = tmp_path / "fresh.db"
    url = f"sqlite+aiosqlite:///{db_path}"
    monkeypatch.setattr("app.core.migrations.settings.auto_migrate", True)
    monkeypatch.setattr("app.core.migrations.settings.env", "dev")

    engine = create_async_engine(url)
    try:
        await run_migrations_if_needed(engine)
        async with engine.connect() as conn:
            rows = await conn.execute(
                text("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
            )
            tables = [r[0] for r in rows]
        assert "users" in tables
        assert "documents" in tables
        assert "chunks" in tables
        assert "usage_logs" in tables
        assert "alembic_version" in tables
        # 版本号应与 head 一致
        assert await get_current_revision(engine) == get_head_revision()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_prod_never_auto_migrates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """生产环境绝不能自动改结构，即使 auto_migrate 被误设为 True。"""
    db_path = tmp_path / "prod.db"
    url = f"sqlite+aiosqlite:///{db_path}"
    monkeypatch.setattr("app.core.migrations.settings.auto_migrate", True)
    monkeypatch.setattr("app.core.migrations.settings.env", "prod")

    engine = create_async_engine(url)
    try:
        with caplog.at_level("WARNING", logger="docmind.migrations"):
            await run_migrations_if_needed(engine)

        async with engine.connect() as conn:
            rows = await conn.execute(text("SELECT name FROM sqlite_master WHERE type='table'"))
            tables = [r[0] for r in rows]
        # 只允许有 alembic_version 之外的空库：业务表一个都不该建
        assert "users" not in tables, "生产环境不应自动迁移"
        # 且必须给出告警，不能静默
        assert any("alembic upgrade head" in r.message for r in caplog.records), "缺少迁移告警"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_migration_is_idempotent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """已是最新版本时重复调用不应再执行迁移。"""
    db_path = tmp_path / "idem.db"
    url = f"sqlite+aiosqlite:///{db_path}"
    monkeypatch.setattr("app.core.migrations.settings.auto_migrate", True)
    monkeypatch.setattr("app.core.migrations.settings.env", "dev")

    engine = create_async_engine(url)
    try:
        await run_migrations_if_needed(engine)
        first = await get_current_revision(engine)
        # 第二次调用：版本不变、不报错
        await run_migrations_if_needed(engine)
        assert await get_current_revision(engine) == first
    finally:
        await engine.dispose()


def test_base_dir_points_to_project_root() -> None:
    """迁移路径用绝对路径解析，不依赖当前工作目录。"""
    assert (BASE_DIR / "app").is_dir()
    assert (BASE_DIR / "pyproject.toml").exists()
