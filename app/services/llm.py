"""大模型调用：Prompt 组装 + 流式生成。

几个刻意的设计：
- 强制"只依据给定资料回答、资料没有就说没有"，这是抑制幻觉最有效的一句话。
- 上下文用编号标注，让模型能指出引用了第几条。
- 异步流式：不等整个响应生成完就往前端吐 token，首字延迟（TTFT）通常能从数秒降到几百毫秒。
- 客户端断开时通过 CancelledError 及时释放上游连接，避免烧 token。
"""

import asyncio
import logging
from collections.abc import AsyncIterator

from openai import AsyncOpenAI

from app.core.config import settings
from app.core.exceptions import UpstreamError
from app.schemas.chat import Citation, ConversationTurn

logger = logging.getLogger("docmind.llm")

# stub 模式下吐出的固定文本，模拟一段 200 字左右的回答
_STUB_ANSWER = (
    "根据参考资料，检索增强生成（RAG）是把外部知识库与大语言模型结合的架构。"
    "它先在离线阶段把文档解析、切片、向量化入库，再在在线阶段做向量检索、"
    "上下文组装和生成回答，从而解决大模型知识截止和私有领域知识缺失的问题。[1]"
)

SYSTEM_PROMPT = """你是一个严谨的知识库问答助手。请严格遵循以下规则：

1. 只能依据下方【参考资料】中的内容回答，不得使用资料之外的知识。
2. 如果参考资料中没有足够信息回答问题，必须明确回答："知识库中没有找到相关信息"，不要编造。
3. 引用资料时，在句末用 [编号] 标注来源，例如：[1]、[2]。
4. 回答要简洁准确，优先给结论，再给依据。
5. 使用与用户提问相同的语言回答。"""


def build_messages(
    question: str,
    contexts: list[str],
    citations: list[Citation],
    history: list[ConversationTurn] | None = None,
) -> list[dict]:
    """组装 chat completions 的 messages。"""
    if contexts:
        blocks = []
        for i, (content, cite) in enumerate(zip(contexts, citations, strict=False), start=1):
            blocks.append(f"[{i}] 文件：{cite.filename}\n{content}")
        context_text = "\n\n---\n\n".join(blocks)
    else:
        context_text = "（知识库中没有检索到与问题相关的内容）"

    messages: list[dict] = [{"role": "system", "content": SYSTEM_PROMPT}]

    # 多轮历史：只保留最近若干轮，防止 token 无限增长
    for turn in (history or [])[-6:]:
        messages.append({"role": turn.role, "content": turn.content})

    messages.append(
        {
            "role": "user",
            "content": f"【参考资料】\n{context_text}\n\n【用户问题】\n{question}",
        }
    )
    return messages


class LLMClient:
    """OpenAI 兼容接口的异步客户端。base_url 可换成任意兼容服务。"""

    def __init__(self) -> None:
        self._client: AsyncOpenAI | None = None

    @property
    def configured(self) -> bool:
        return bool(settings.llm_api_key) or self._stub_enabled

    @property
    def _stub_enabled(self) -> bool:
        """stub 只允许在非生产环境启用，避免生产环境悄悄"假装正常"。"""
        return settings.llm_stub and settings.env != "prod"

    def _get_client(self) -> AsyncOpenAI:
        if self._client is None:
            if not settings.llm_api_key:
                raise UpstreamError(
                    "未配置大模型 API Key，请在 .env 中设置 DOCMIND_LLM_API_KEY",
                    code="llm_not_configured",
                )
            self._client = AsyncOpenAI(
                base_url=settings.llm_base_url,
                api_key=settings.llm_api_key,
                timeout=settings.llm_timeout_seconds,
                max_retries=2,
            )
        return self._client

    async def _stream_stub(self) -> AsyncIterator[str]:
        """模拟上游逐 token 输出，延迟固定，用于压测框架自身的流式开销。"""
        delay = settings.llm_stub_delay_ms / 1000
        # 按 8 字一片切分，模拟真实 SSE 的分片粒度
        for i in range(0, len(_STUB_ANSWER), 8):
            if delay:
                await asyncio.sleep(delay)
            yield _STUB_ANSWER[i : i + 8]

    async def stream_chat(self, messages: list[dict]) -> AsyncIterator[str]:
        """逐 token 产出文本增量。"""
        if self._stub_enabled:
            async for piece in self._stream_stub():
                yield piece
            return

        client = self._get_client()
        try:
            stream = await client.chat.completions.create(
                model=settings.llm_model,
                messages=messages,
                temperature=settings.llm_temperature,
                max_tokens=settings.llm_max_tokens,
                stream=True,
                # 让上游在最后一个 chunk 里返回真实 token 用量，
                # 否则流式模式下拿不到计费数据
                stream_options={"include_usage": True},
            )
        except Exception as exc:
            logger.exception("调用大模型失败")
            raise UpstreamError(f"调用大模型失败: {exc}") from exc

        try:
            async for chunk in stream:
                if not chunk.choices:
                    continue
                delta = chunk.choices[0].delta
                if delta and delta.content:
                    yield delta.content
        except Exception as exc:
            # 流中途断开：已吐出的部分前端已经收到，这里只记录并抛出
            logger.warning("流式生成中断: %s", exc)
            raise UpstreamError(f"生成中断: {exc}") from exc
        finally:
            await stream.close()

    async def complete(self, messages: list[dict]) -> tuple[str, int, int]:
        """非流式：返回 (文本, prompt_tokens, completion_tokens)。"""
        if self._stub_enabled:
            from app.services.tokenizer import count_messages_tokens, count_tokens

            return (
                _STUB_ANSWER,
                count_messages_tokens(messages),
                count_tokens(_STUB_ANSWER),
            )

        client = self._get_client()
        try:
            resp = await client.chat.completions.create(
                model=settings.llm_model,
                messages=messages,
                temperature=settings.llm_temperature,
                max_tokens=settings.llm_max_tokens,
                stream=False,
            )
        except Exception as exc:
            logger.exception("调用大模型失败")
            raise UpstreamError(f"调用大模型失败: {exc}") from exc

        content = resp.choices[0].message.content or ""
        usage = resp.usage
        return (
            content,
            usage.prompt_tokens if usage else 0,
            usage.completion_tokens if usage else 0,
        )


_llm_client: LLMClient | None = None


def get_llm_client() -> LLMClient:
    global _llm_client
    if _llm_client is None:
        _llm_client = LLMClient()
    return _llm_client
