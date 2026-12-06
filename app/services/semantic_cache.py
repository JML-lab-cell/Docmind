"""语义缓存：相似问题直接复用历史答案。

普通缓存只能用 key 精确匹配，用户换个说法就 miss。语义缓存把问题向量化，
在 Redis 里找余弦相似度足够高的历史问题，命中就直接返回缓存答案，
省掉一次大模型调用（这是 RAG 服务的成本大头）。

实现用 Redis 的向量检索能力（Redis Stack）会更快；这里为了零依赖，
采用"每用户一个固定容量的环形缓冲 + 逐条比对"的方案，
几百条规模的相似度计算在 Python 里也就毫秒级。
"""

import hashlib
import json
import logging
import math

from app.core.redis import get_redis
from app.services.vector_store import get_embedder

logger = logging.getLogger("docmind.cache")

CACHE_TTL_SECONDS = 3600
SIMILARITY_THRESHOLD = 0.93
MAX_ENTRIES_PER_USER = 200


def _cosine(a: list[float], b: list[float]) -> float:
    # 向量已归一化，点积即余弦相似度
    return sum(x * y for x, y in zip(a, b, strict=False))


def _entry_key(user_id: int, idx: int) -> str:
    return f"semcache:{user_id}:{idx}"


def _pointer_key(user_id: int) -> str:
    return f"semcache:{user_id}:next"


async def lookup(user_id: int, question: str, vector: list[float] | None = None) -> dict | None:
    """查找语义相近的历史问答。命中返回 {answer, citations, score}。

    vector 参数：调用方若已经算过问题的向量，直接传进来复用，
    避免同一个问题被向量化两遍（这是压测里发现的主要浪费点）。
    """
    redis = get_redis()
    if vector is None:
        try:
            vector = await get_embedder().embed_query(question)
        except Exception as exc:
            logger.warning("语义缓存查询失败，跳过缓存: %s", exc)
            return None

    question_vec = vector

    # 拉出该用户所有缓存条目的 key（数量有上限，不会打爆内存）
    keys = [k async for k in redis.scan_iter(match=f"semcache:{user_id}:*", count=100)]
    keys = [k for k in keys if not k.endswith(":next")]
    if not keys:
        return None

    try:
        raw_entries = await redis.mget(keys)
    except Exception as exc:
        logger.warning("读取缓存失败: %s", exc)
        return None

    best: dict | None = None
    best_score = 0.0
    for raw in raw_entries:
        if not raw:
            continue
        try:
            entry = json.loads(raw)
        except json.JSONDecodeError:
            continue
        score = _cosine(question_vec, entry.get("vector", []))
        if score > best_score:
            best_score, best = score, entry

    if best and best_score >= SIMILARITY_THRESHOLD:
        logger.info("语义缓存命中 score=%.3f", best_score)
        return {**best, "score": round(best_score, 4)}
    return None


async def store(
    user_id: int,
    question: str,
    answer: str,
    citations: list[dict],
    vector: list[float] | None = None,
) -> None:
    """把一次问答结果写入缓存。"""
    redis = get_redis()
    if vector is None:
        try:
            vector = await get_embedder().embed_query(question)
        except Exception as exc:
            logger.warning("写入缓存失败: %s", exc)
            return

    # 环形缓冲：用自增计数器对容量取模，满了自动覆盖最老的
    idx = await redis.incr(_pointer_key(user_id))
    slot = idx % MAX_ENTRIES_PER_USER
    payload = json.dumps(
        {
            "question": question,
            "answer": answer,
            "citations": citations,
            "vector": vector,
            # 只存哈希用于排查，不重复存原文
            "qhash": hashlib.sha256(question.encode()).hexdigest()[:16],
        },
        ensure_ascii=False,
    )
    try:
        await redis.set(_entry_key(user_id, slot), payload, ex=CACHE_TTL_SECONDS)
    except Exception as exc:
        logger.warning("写入缓存失败: %s", exc)


def vector_norm(v: list[float]) -> float:
    return math.sqrt(sum(x * x for x in v))
