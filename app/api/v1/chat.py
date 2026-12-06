"""问答接口：检索 → 组装 Prompt → SSE 流式生成。

SSE 事件协议（每帧形如 `event: <类型>\\ndata: <json>\\n\\n`）：
- meta   : 首帧，返回引用来源和模型信息，前端可以立刻渲染来源列表
- token  : 文本增量
- done   : 结束帧，携带 token 用量与耗时
- error  : 中途出错，携带错误信息

先发 meta 再发 token 是刻意的：用户不用等生成完才知道答案依据是什么。
"""

import json
import logging
import time
from collections.abc import AsyncIterator

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import select

from app.core.config import settings
from app.core.deps import DB, CurrentUser
from app.core.exceptions import AppError, UpstreamError
from app.models.document import Chunk
from app.models.usage import UsageLog
from app.schemas.chat import QueryRequest, QueryResponse
from app.services import quota, semantic_cache
from app.services.llm import build_messages, get_llm_client
from app.services.retriever import load_chunk_contents, retrieve
from app.services.tokenizer import count_messages_tokens, count_tokens
from app.services.vector_store import get_embedder

logger = logging.getLogger("docmind.chat")

router = APIRouter(prefix="/chat", tags=["问答"])


def _sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


@router.post("/query")
async def query(
    payload: QueryRequest,
    request: Request,
    db: DB,
    user: CurrentUser,
):
    """知识库问答。stream=true 时返回 SSE 流，否则返回完整 JSON。"""
    start = time.perf_counter()

    # 0. 问题只向量化一次，语义缓存和向量检索共用。
    #    压测发现原先这两处各算一遍，在并发下 embedding 会被全局锁串行化，
    #    重复计算直接把检索延迟翻倍。
    query_vector = await get_embedder().embed_query(payload.question)

    # 1. 语义缓存：相似问题直接复用答案，省掉大模型调用
    cached = None
    if settings.semantic_cache_enabled:
        cached = await semantic_cache.lookup(user.id, payload.question, vector=query_vector)

    # 2. 检索
    citations = await retrieve(
        db,
        user.id,
        payload.question,
        top_k=payload.top_k,
        document_ids=payload.document_ids,
        query_vector=query_vector,
    )

    if cached is not None:
        # 缓存命中：直接回放。引用来源用本次实时检索的结果（更准确）
        return await _respond_cached(cached, citations, payload, db, user, start)

    contexts = await load_chunk_contents(db, citations)
    messages = build_messages(payload.question, contexts, citations, payload.history)

    # 3. 额度预检：prompt 部分的 token 是确定要花的
    prompt_tokens = count_messages_tokens(messages)
    await quota.check_quota(user.id, user.daily_token_quota, prompt_tokens)

    if payload.stream:
        generator = _stream_generator(
            request,
            db,
            user,
            payload,
            citations,
            messages,
            prompt_tokens,
            start,
            query_vector,
        )
        return StreamingResponse(
            generator,
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                # 关掉 nginx 缓冲，否则流式会被攒成整块才发出去
                "X-Accel-Buffering": "no",
            },
        )

    # 非流式：一次拿完整答案
    answer, usage_prompt, usage_completion = await get_llm_client().complete(messages)
    latency_ms = int((time.perf_counter() - start) * 1000)
    total = usage_prompt + usage_completion

    await _record(
        db, user.id, usage_prompt, usage_completion, latency_ms, ttft_ms=None, cache_hit=None
    )
    await quota.record_usage(user.id, total)
    if settings.semantic_cache_enabled:
        await semantic_cache.store(
            user.id,
            payload.question,
            answer,
            [c.model_dump() for c in citations],
            vector=query_vector,
        )

    return QueryResponse(
        answer=answer,
        citations=citations,
        prompt_tokens=usage_prompt,
        completion_tokens=usage_completion,
        total_tokens=total,
        latency_ms=latency_ms,
    )


async def _stream_generator(
    request: Request,
    db,
    user,
    payload: QueryRequest,
    citations,
    messages: list[dict],
    prompt_tokens: int,
    start: float,
    query_vector: list[float] | None = None,
) -> AsyncIterator[str]:
    """SSE 生成器。

    注意：生成器一旦开始执行，HTTP 状态码就已经发出去了，
    所以这里出错的处理方式只能是发一个 error 事件，而不是抛异常。
    """
    llm = get_llm_client()
    ttft_ms: int | None = None
    answer_parts: list[str] = []

    # 首帧：先给来源
    yield _sse(
        "meta",
        {
            "citations": [c.model_dump() for c in citations],
            "model": settings.llm_model,
            "cached": False,
            "prompt_tokens": prompt_tokens,
        },
    )

    try:
        async for piece in llm.stream_chat(messages):
            # 客户端断开就立刻停止，别继续烧 token
            if await request.is_disconnected():
                logger.info("客户端断开，中止生成")
                break

            if ttft_ms is None:
                ttft_ms = int((time.perf_counter() - start) * 1000)
            answer_parts.append(piece)
            yield _sse("token", {"content": piece})
    except AppError as exc:
        yield _sse("error", {"code": exc.code, "message": exc.message})
        return
    except Exception as exc:
        logger.exception("流式生成异常")
        yield _sse("error", {"code": "internal_error", "message": str(exc)})
        return

    answer = "".join(answer_parts)
    completion_tokens = count_tokens(answer)
    latency_ms = int((time.perf_counter() - start) * 1000)
    total = prompt_tokens + completion_tokens

    # 收尾：写用量、更新额度、存缓存
    try:
        await _record(db, user.id, prompt_tokens, completion_tokens, latency_ms, ttft_ms, None)
        await quota.record_usage(user.id, total)
        if settings.semantic_cache_enabled:
            await semantic_cache.store(
                user.id,
                payload.question,
                answer,
                [c.model_dump() for c in citations],
                vector=query_vector,
            )
    except Exception:
        # 记账失败不能让用户看到错误 —— 答案已经完整返回了
        logger.exception("记录用量失败")

    yield _sse(
        "done",
        {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": total,
            "ttft_ms": ttft_ms,
            "latency_ms": latency_ms,
        },
    )


async def _respond_cached(cached, citations, payload, db, user, start):
    """缓存命中时的响应。流式模式下按 chunk 回放，让前端逻辑统一。"""
    answer = cached.get("answer", "")
    latency_ms = int((time.perf_counter() - start) * 1000)

    if not payload.stream:
        return QueryResponse(
            answer=answer,
            citations=citations,
            prompt_tokens=0,
            completion_tokens=0,
            total_tokens=0,
            latency_ms=latency_ms,
            cached=True,
        )

    async def replay() -> AsyncIterator[str]:
        yield _sse(
            "meta",
            {
                "citations": [c.model_dump() for c in citations],
                "model": settings.llm_model,
                "cached": True,
                "similarity": cached.get("score"),
            },
        )
        # 分片回放，让前端的打字机效果与真实流式一致
        for i in range(0, len(answer), 20):
            yield _sse("token", {"content": answer[i : i + 20]})
        yield _sse(
            "done",
            {
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "total_tokens": 0,
                "ttft_ms": latency_ms,
                "latency_ms": latency_ms,
                "cached": True,
            },
        )

    return StreamingResponse(
        replay(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


async def _record(
    db,
    user_id: int,
    prompt_tokens: int,
    completion_tokens: int,
    latency_ms: int,
    ttft_ms: int | None,
    cache_hit: str | None,
) -> None:
    db.add(
        UsageLog(
            user_id=user_id,
            model=settings.llm_model,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=prompt_tokens + completion_tokens,
            ttft_ms=ttft_ms,
            latency_ms=latency_ms,
            cache_hit=cache_hit,
        )
    )
    await db.commit()


@router.get("/chunks/{chunk_id}")
async def get_chunk(chunk_id: int, db: DB, user: CurrentUser) -> dict:
    """按引用查原文片段，前端做高亮溯源时用。"""
    stmt = select(Chunk).join(Chunk.document).where(Chunk.id == chunk_id)
    chunk = (await db.execute(stmt)).scalar_one_or_none()
    if chunk is None or chunk.document.user_id != user.id:
        raise UpstreamError("片段不存在", code="not_found")
    return {
        "chunk_id": chunk.id,
        "document_id": chunk.document_id,
        "filename": chunk.document.filename,
        "seq": chunk.seq,
        "content": chunk.content,
        "token_count": chunk.token_count,
    }
