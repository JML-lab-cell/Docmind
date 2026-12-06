"""检索：把向量命中结果回表成带出处的片段。

两处值得说的设计：
1. 向量库只存 id + 少量元数据，原文回 SQL 取 —— 向量库的 metadata 不适合存大文本。
2. 相似度阈值过滤：低于阈值的片段直接丢弃，宁可让模型回答"知识库里没有"
   也不要拿无关上下文硬凑答案（这是 RAG 幻觉的主要来源）。
"""

import logging

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.document import Chunk, Document
from app.schemas.chat import Citation
from app.services.vector_store import get_embedder, get_vector_store

logger = logging.getLogger("docmind.retriever")

# 低于这个相似度的片段不进 prompt
SIMILARITY_THRESHOLD = 0.35
# 喂给模型的上下文总字符上限，防止 prompt 爆炸
MAX_CONTEXT_CHARS = 6000


async def retrieve(
    db: AsyncSession,
    user_id: int,
    question: str,
    top_k: int | None = None,
    document_ids: list[int] | None = None,
    query_vector: list[float] | None = None,
) -> list[Citation]:
    top_k = top_k or settings.top_k
    embedder = get_embedder()
    store = get_vector_store()

    # 允许调用方传入已算好的向量复用，避免重复 embedding
    query_vec = query_vector if query_vector is not None else await embedder.embed_query(question)

    # Chroma 的 where 语法要求 $in 至少有一个元素
    where = {"document_id": {"$in": document_ids}} if document_ids else None
    hits = await store.search(user_id, query_vec, top_k=top_k * 2, where=where)

    if not hits:
        return []

    # 回表：一次 IN 查询取回所有命中片段的原文和文件名
    vector_ids = [h["vector_id"] for h in hits]
    stmt = (
        select(Chunk, Document.filename)
        .join(Document, Chunk.document_id == Document.id)
        .where(Chunk.vector_id.in_(vector_ids))
        # 关键：再加一层 user_id 过滤。即使向量库的 collection 隔离逻辑出问题，
        # 也拿不到别人的文档内容（纵深防御）
        .where(Document.user_id == user_id)
    )
    rows = {row[0].vector_id: (row[0], row[1]) for row in (await db.execute(stmt)).all()}
    if not rows:
        return []

    citations: list[Citation] = []
    seen_chunk_ids: set[int] = set()
    total_chars = 0

    for hit in hits:
        if hit["score"] < SIMILARITY_THRESHOLD:
            continue
        record = rows.get(hit["vector_id"])
        if record is None:
            # 向量库有 id 但 SQL 里已删除（删除流程还没跑完），跳过
            continue
        chunk, filename = record
        if chunk.id in seen_chunk_ids:
            continue

        # 控制上下文总长度，超出就停止追加（保持相似度从高到低的顺序）
        if total_chars + len(chunk.content) > MAX_CONTEXT_CHARS and citations:
            break

        seen_chunk_ids.add(chunk.id)
        total_chars += len(chunk.content)
        citations.append(
            Citation(
                document_id=chunk.document_id,
                filename=filename,
                chunk_id=chunk.id,
                seq=chunk.seq,
                score=hit["score"],
                snippet=chunk.content[:200] + ("…" if len(chunk.content) > 200 else ""),
            )
        )
        if len(citations) >= top_k:
            break

    logger.info("检索完成: 命中 %d 条 (阈值 %.2f)", len(citations), SIMILARITY_THRESHOLD)
    return citations


async def load_chunk_contents(db: AsyncSession, citations: list[Citation]) -> list[str]:
    """按引用取完整片段文本，用于拼 prompt（Citation.snippet 是截断版）。"""
    if not citations:
        return []
    chunk_ids = [c.chunk_id for c in citations]
    # 必须连 id 一起查出来再按 id 建映射。
    # 直接 zip(chunk_ids, 结果) 是错的 —— 数据库不保证 IN 查询的返回顺序，
    # 那样会让 prompt 里的引用编号 [1][2] 与实际内容错配。
    stmt = select(Chunk.id, Chunk.content).where(Chunk.id.in_(chunk_ids))
    rows = (await db.execute(stmt)).all()
    contents = dict(rows)
    return [contents.get(cid, "") for cid in chunk_ids]
