"""问答相关的请求/响应模型。"""

from pydantic import BaseModel, Field


class ConversationTurn(BaseModel):
    """多轮对话的历史消息。"""

    role: str = Field(..., pattern="^(user|assistant)$")
    content: str = Field(..., min_length=1, max_length=8000)


class QueryRequest(BaseModel):
    question: str = Field(..., min_length=1, max_length=2000)
    # 限定检索范围；不传则在该用户全部文档里检索
    document_ids: list[int] | None = None
    top_k: int | None = Field(default=None, ge=1, le=20)
    history: list[ConversationTurn] = Field(default_factory=list, max_length=20)
    stream: bool = Field(default=True, description="是否使用 SSE 流式返回")


class Citation(BaseModel):
    """回答引用的原文片段，前端据此做高亮和溯源。"""

    document_id: int
    filename: str
    chunk_id: int
    seq: int
    score: float = Field(..., description="相似度得分，越大越相关")
    snippet: str


class QueryResponse(BaseModel):
    """非流式问答的完整响应。"""

    answer: str
    citations: list[Citation]
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    latency_ms: int
    cached: bool = False


class QueryStreamMeta(BaseModel):
    """SSE 流的第一帧：先给出引用来源，再开始吐 token。

    客户端可以立刻渲染来源列表，而不是等全部生成完才知道依据是什么。
    """

    citations: list[Citation]
    model: str
    cached: bool = False
