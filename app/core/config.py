"""全局配置：所有可调参数集中在这里，通过环境变量或 .env 覆盖。"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parent.parent.parent

# 国内网络直连 huggingface.co 会被拦截，默认走镜像站。
# 必须在导入 sentence_transformers / huggingface_hub 之前设置才生效。
os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")
os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_prefix="DOCMIND_",
        extra="ignore",
    )

    # ---- 基础 ----
    app_name: str = "DocMind"
    env: str = "dev"
    debug: bool = True
    api_prefix: str = "/api/v1"

    # ---- 数据库 ----
    # 默认 SQLite 便于零配置启动；生产用 PostgreSQL 时改这一行即可，
    # 因为全链路都走 SQLAlchemy async，不依赖具体方言。
    database_url: str = f"sqlite+aiosqlite:///{BASE_DIR / 'data' / 'docmind.db'}"
    # 启动时是否自动执行 Alembic 迁移。
    # dev 默认开启：clone 下来直接 `uvicorn app.main:app` 就能跑，不用先敲迁移命令。
    # 生产必须关闭（.env 里设 DOCMIND_AUTO_MIGRATE=false）：多实例同时启动会并发改结构，
    # 而且「应用自己改数据库」在生产是危险行为，迁移应该由发布流程显式执行。
    auto_migrate: bool = True

    # ---- 缓存 / 限流 ----
    # 默认用 fakeredis，无需外部依赖；生产改成 redis://localhost:6379/0
    redis_url: str = "fakeredis://"

    # ---- 鉴权 ----
    jwt_secret: str = "change-me-in-production"
    jwt_algorithm: str = "HS256"
    access_token_expire_minutes: int = 60 * 24

    # ---- 文件上传 ----
    upload_dir: Path = BASE_DIR / "data" / "uploads"
    max_upload_mb: int = 20
    allowed_extensions: tuple[str, ...] = (".txt", ".md", ".pdf", ".docx")

    # ---- 向量库 ----
    chroma_dir: Path = BASE_DIR / "data" / "chroma"
    # 设置了 host 就走 Chroma Server（HttpClient），否则用嵌入式 PersistentClient。
    # 多进程部署必须用 Server 模式：嵌入式的底层是 SQLite，
    # 多个进程并发读写同一个目录会报 "Could not connect to tenant default_tenant"。
    chroma_host: str = ""
    chroma_port: int = 8000
    embedding_model: str = "BAAI/bge-small-zh-v1.5"
    chunk_size: int = 600
    chunk_overlap: int = 100
    top_k: int = 4
    # PyTorch 默认吃满所有核。多进程部署时每个进程都开满线程会严重过度订阅
    # （16 核机器上 4 个 worker = 64 线程抢 16 核），实测直接把吞吐打崩。
    # 单进程建议留一半核给事件循环；多进程时按 核数/进程数 设置。
    embed_threads: int = 8

    # ---- 大模型 ----
    llm_base_url: str = "https://api.openai.com/v1"
    llm_api_key: str = ""
    llm_model: str = "gpt-4o-mini"
    llm_timeout_seconds: float = 60.0
    llm_max_tokens: int = 1200
    llm_temperature: float = 0.2
    # 压测/测试用：开启后不真的调用上游，而是吐固定文本。
    # 只在非生产环境生效，用于在没有 API key 时测量框架自身开销。
    llm_stub: bool = False
    llm_stub_delay_ms: int = 15

    # ---- 配额与限流 ----
    rate_limit_per_minute: int = 30
    daily_token_quota: int = 200_000
    # 语义缓存开关。压测时关闭它才能测出真实的检索链路开销 ——
    # 重复提问会让缓存命中率极高，把 QPS 数字虚高好几倍。
    semantic_cache_enabled: bool = True

    # ---- 并发控制 ----
    # 解析/向量化是 CPU 密集，用信号量限制同时处理的任务数，避免打满事件循环
    ingest_concurrency: int = 2
    max_workers: int = 4

    @property
    def max_upload_bytes(self) -> int:
        return self.max_upload_mb * 1024 * 1024


@lru_cache
def get_settings() -> Settings:
    settings = Settings()
    # 幂等地建好运行期需要的目录，避免启动后第一次写文件才报错
    for path in (settings.upload_dir, settings.chroma_dir, BASE_DIR / "data"):
        path.mkdir(parents=True, exist_ok=True)
    return settings


settings = get_settings()
