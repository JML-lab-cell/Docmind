"""文档入库流水线：解析 → 切片 → 向量化 → 写向量库 + 落库。

流水线被拆成"上传接口立即返回 + 后台任务处理"两步，原因：
- 大文件处理要几秒到几十秒，同步返回会让请求超时、连接堆积
- 后台处理期间前端可以轮询状态，体验更好

并发控制：进程级信号量限制同时入库的任务数（默认 2），
避免多个大文件同时向量化把 CPU 和内存打满。Redis 分布式锁保证
多实例部署时同一个文档不会被重复处理。
"""

import asyncio
import hashlib
import logging
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.core.redis import get_redis
from app.models.document import Chunk, Document, DocumentStatus
from app.services.chunker import chunk_text
from app.services.parser import parse_document
from app.services.tokenizer import count_tokens
from app.services.vector_store import get_embedder, get_vector_store

logger = logging.getLogger("docmind.ingest")

# 进程内并发闸门
_ingest_semaphore = asyncio.Semaphore(settings.ingest_concurrency)

LOCK_TTL_SECONDS = 600


def compute_hash(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


async def _acquire_lock(document_id: int) -> bool:
    """Redis 分布式锁：SET NX EX。返回是否抢到。"""
    redis = get_redis()
    return bool(await redis.set(f"ingest:lock:{document_id}", "1", nx=True, ex=LOCK_TTL_SECONDS))


async def _release_lock(document_id: int) -> None:
    await get_redis().delete(f"ingest:lock:{document_id}")


async def _set_status(
    db: AsyncSession,
    document: Document,
    status: DocumentStatus,
    *,
    error: str | None = None,
    chunk_count: int | None = None,
    char_count: int | None = None,
) -> None:
    document.status = status.value
    if error is not None:
        document.error_message = error[:1000]
    if chunk_count is not None:
        document.chunk_count = chunk_count
    if char_count is not None:
        document.char_count = char_count
    if status is DocumentStatus.READY:
        document.processed_at = datetime.now(UTC)
    await db.commit()


async def process_document(document_id: int) -> None:
    """后台任务入口：失败也不会向外抛，避免进程被打挂。"""
    async with _ingest_semaphore:
        if not await _acquire_lock(document_id):
            logger.info("文档 %s 正被其他实例处理，跳过", document_id)
            return

        try:
            async with AsyncSessionLocal() as db:
                document = await db.get(Document, document_id)
                if document is None:
                    logger.warning("文档 %s 不存在", document_id)
                    return
                if document.status == DocumentStatus.READY.value:
                    logger.info("文档 %s 已处理完成，跳过", document_id)
                    return
                await _run_pipeline(db, document)
        except Exception as exc:
            logger.exception("文档 %s 处理失败", document_id)
            try:
                async with AsyncSessionLocal() as db:
                    document = await db.get(Document, document_id)
                    if document:
                        await _set_status(db, document, DocumentStatus.FAILED, error=str(exc))
            except Exception:
                logger.exception("回写失败状态时又出错了")
        finally:
            await _release_lock(document_id)


async def _run_pipeline(db: AsyncSession, document: Document) -> None:
    await _set_status(db, document, DocumentStatus.PROCESSING)

    # 1. 解析（线程池里跑，不阻塞事件循环）
    path = Path(document.storage_path)
    if not path.exists():
        raise FileNotFoundError(f"文件不存在: {path}")
    text = await parse_document(path)
    logger.info("文档 %s 解析完成，%d 字符", document.id, len(text))

    # 2. 切片
    pieces = chunk_text(text)
    if not pieces:
        raise ValueError("切片结果为空")
    logger.info("文档 %s 切成 %d 片", document.id, len(pieces))

    # 3. 向量化（同样在线程池里）
    embedder = get_embedder()
    vectors = await embedder.embed_documents(pieces)

    # 4. 先清理旧数据：重复处理时避免残留切片
    old_vector_ids = (
        (await db.execute(select(Chunk.vector_id).where(Chunk.document_id == document.id)))
        .scalars()
        .all()
    )
    if old_vector_ids:
        await get_vector_store().delete(document.user_id, list(old_vector_ids))
        await db.execute(delete(Chunk).where(Chunk.document_id == document.id))

    # 5. 写 SQL
    chunks = [
        Chunk(
            document_id=document.id,
            seq=seq,
            content=piece,
            token_count=count_tokens(piece),
            vector_id=f"{document.id}-{seq}",
        )
        for seq, piece in enumerate(pieces)
    ]
    db.add_all(chunks)

    # 6. 写向量库
    await get_vector_store().upsert(
        user_id=document.user_id,
        ids=[c.vector_id for c in chunks],
        embeddings=vectors,
        documents=pieces,
        metadatas=[{"document_id": document.id, "seq": c.seq} for c in chunks],
    )

    await _set_status(
        db,
        document,
        DocumentStatus.READY,
        chunk_count=len(chunks),
        char_count=len(text),
    )
    logger.info("文档 %s 入库完成", document.id)


async def delete_document_fully(db: AsyncSession, document: Document) -> None:
    """删除文档：先删向量，再删文件和 SQL 记录。

    顺序很重要 —— 先删向量再删 SQL。反过来的话，一旦中间失败，
    就会出现"SQL 里没了但向量还在"的孤儿数据，检索时会命中已删除内容。
    """
    vector_ids = (
        (await db.execute(select(Chunk.vector_id).where(Chunk.document_id == document.id)))
        .scalars()
        .all()
    )
    if vector_ids:
        await get_vector_store().delete(document.user_id, list(vector_ids))

    path = Path(document.storage_path)
    if path.exists():
        try:
            path.unlink()
        except OSError as exc:
            logger.warning("删除文件失败 %s: %s", path, exc)

    await db.delete(document)
    await db.commit()
