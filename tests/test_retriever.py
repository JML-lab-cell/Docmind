"""检索层测试：用假向量库验证阈值过滤、用户隔离和上下文截断。

不加载真实 embedding 模型（要几十秒），而是在 fixture 里把
embedder 和 vector_store 换成内存实现，测试聚焦在检索逻辑本身。
"""

from dataclasses import dataclass, field

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.document import Chunk, Document, DocumentStatus
from app.schemas.chat import Citation
from app.services import retriever


@dataclass
class FakeStore:
    """内存版向量库：直接返回预设命中结果。"""

    hits: list[dict] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)

    async def search(self, user_id: int, embedding, top_k: int, where=None) -> list[dict]:
        return self.hits[:top_k]

    async def delete(self, user_id: int, ids: list[str]) -> None:
        self.deleted.extend(ids)


class FakeEmbedder:
    async def embed_query(self, text: str) -> list[float]:
        return [0.1, 0.2, 0.3]

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [[0.1, 0.2, 0.3] for _ in texts]


@pytest.fixture
def fake_store(monkeypatch: pytest.MonkeyPatch) -> FakeStore:
    store = FakeStore()
    monkeypatch.setattr(retriever, "get_vector_store", lambda: store)
    monkeypatch.setattr(retriever, "get_embedder", lambda: FakeEmbedder())
    return store


async def _seed(db: AsyncSession, user_id: int = 1) -> Document:
    doc = Document(
        user_id=user_id,
        filename="test.md",
        content_hash="a" * 64,
        file_size=100,
        storage_path="/tmp/test.md",
        status=DocumentStatus.READY.value,
        chunk_count=2,
    )
    db.add(doc)
    await db.flush()
    db.add_all(
        [
            Chunk(
                document_id=doc.id,
                seq=0,
                content="第一片内容，讲的是检索增强生成的基本概念。",
                vector_id=f"{doc.id}-0",
            ),
            Chunk(
                document_id=doc.id,
                seq=1,
                content="第二片内容，讲的是语义缓存如何降低成本。",
                vector_id=f"{doc.id}-1",
            ),
        ]
    )
    await db.commit()
    return doc


async def test_retrieve_returns_citations(db: AsyncSession, fake_store: FakeStore) -> None:
    doc = await _seed(db)
    fake_store.hits = [
        {"vector_id": f"{doc.id}-0", "score": 0.8, "metadata": {}},
        {"vector_id": f"{doc.id}-1", "score": 0.6, "metadata": {}},
    ]
    cites = await retriever.retrieve(db, 1, "什么是 RAG", top_k=2)
    assert len(cites) == 2
    assert cites[0].score == 0.8
    assert cites[0].filename == "test.md"
    # 结果按相似度从高到低
    assert cites[0].score >= cites[1].score


async def test_low_score_filtered(db: AsyncSession, fake_store: FakeStore) -> None:
    """低于阈值的片段必须丢弃 —— 这是抑制幻觉的关键防线。"""
    doc = await _seed(db)
    fake_store.hits = [{"vector_id": f"{doc.id}-0", "score": 0.1, "metadata": {}}]
    cites = await retriever.retrieve(db, 1, "无关问题", top_k=2)
    assert cites == []


async def test_other_users_chunks_invisible(db: AsyncSession, fake_store: FakeStore) -> None:
    """即使向量库返回了别人的 vector_id，SQL 层也要拦住。"""
    doc = await _seed(db, user_id=1)
    fake_store.hits = [{"vector_id": f"{doc.id}-0", "score": 0.9, "metadata": {}}]
    # 用 user_id=2 去查
    cites = await retriever.retrieve(db, 2, "什么是 RAG", top_k=2)
    assert cites == []


async def test_orphan_vector_id_skipped(db: AsyncSession, fake_store: FakeStore) -> None:
    """向量库有 id 但 SQL 里已删除（删除流程未完成）时跳过，不报错。"""
    doc = await _seed(db)
    fake_store.hits = [
        {"vector_id": "999999-0", "score": 0.9, "metadata": {}},
        {"vector_id": f"{doc.id}-0", "score": 0.7, "metadata": {}},
    ]
    cites = await retriever.retrieve(db, 1, "什么是 RAG", top_k=5)
    assert len(cites) == 1
    assert cites[0].seq == 0


async def test_top_k_respected(db: AsyncSession, fake_store: FakeStore) -> None:
    doc = await _seed(db)
    fake_store.hits = [
        {"vector_id": f"{doc.id}-0", "score": 0.9, "metadata": {}},
        {"vector_id": f"{doc.id}-1", "score": 0.8, "metadata": {}},
    ]
    cites = await retriever.retrieve(db, 1, "什么是 RAG", top_k=1)
    assert len(cites) == 1


async def test_load_chunk_contents_order(db: AsyncSession, fake_store: FakeStore) -> None:
    """取回的原文顺序必须与 citations 顺序一致，保证 prompt 里的编号稳定。"""
    doc = await _seed(db)
    fake_store.hits = [
        {"vector_id": f"{doc.id}-1", "score": 0.9, "metadata": {}},
        {"vector_id": f"{doc.id}-0", "score": 0.8, "metadata": {}},
    ]
    cites = await retriever.retrieve(db, 1, "语义缓存", top_k=2)
    contents = await retriever.load_chunk_contents(db, cites)
    assert len(contents) == 2
    assert "语义缓存" in contents[0]
    assert "检索增强生成" in contents[1]


async def test_empty_hits(db: AsyncSession, fake_store: FakeStore) -> None:
    await _seed(db)
    fake_store.hits = []
    assert await retriever.retrieve(db, 1, "问题", top_k=3) == []
    assert await retriever.load_chunk_contents(db, []) == []


def test_citation_snippet_truncated() -> None:
    """Citation.snippet 是截断版，用于前端展示。"""
    long_text = "内" * 500
    cite = Citation(
        document_id=1, filename="a.md", chunk_id=1, seq=0, score=0.9, snippet=long_text[:200] + "…"
    )
    assert cite.snippet.endswith("…")
    assert len(cite.snippet) == 201
