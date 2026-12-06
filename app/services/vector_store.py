"""向量化与向量存储。

选型说明：
- embedding 用 sentence-transformers 加载本地模型（默认 BAAI/bge-small-zh-v1.5），
  中文效果好、CPU 就能跑、离线可用，避免把文档内容发到外部 API。
- 向量库存 ChromaDB 持久化模式，数据落盘到 data/chroma。
- 模型推理是 CPU 密集，同步调用包在 run_in_executor 里。

单例 + 懒加载：模型加载要几秒，只在第一次真正需要时初始化，
这样健康检查、注册登录这些接口不会被拖慢。
"""

import asyncio
import logging
from functools import lru_cache

from app.core.config import settings
from app.core.exceptions import AppError

logger = logging.getLogger("docmind.embedder")

# 进程内限制并发推理数为 1：同一模型多线程推理会互相抢 CPU，
# 而且 PyTorch 内部已经用满多核，再并发只会增加调度开销
_embed_lock = asyncio.Lock()


class Embedder:
    """本地 embedding 模型的薄封装。"""

    def __init__(self) -> None:
        self._model = None

    def _load(self):
        if self._model is None:
            try:
                from sentence_transformers import SentenceTransformer
            except ImportError as exc:  # pragma: no cover
                raise AppError(
                    "未安装 sentence-transformers，请执行 pip install sentence-transformers",
                    code="embedder_missing",
                ) from exc

            # 限制推理线程数：多进程部署时每个进程都吃满核会严重过度订阅，
            # 实测 16 核机器上 4 worker 各自开 16 线程会让吞吐崩掉。
            try:
                import torch

                torch.set_num_threads(settings.embed_threads)
            except ImportError:
                pass

            logger.info(
                "加载 embedding 模型: %s (threads=%d)",
                settings.embedding_model,
                settings.embed_threads,
            )
            self._model = SentenceTransformer(settings.embedding_model)
            logger.info("embedding 模型就绪")
        return self._model

    def _encode_sync(self, texts: list[str], normalize: bool = True) -> list[list[float]]:
        model = self._load()
        vectors = model.encode(
            texts,
            batch_size=16,
            normalize_embeddings=normalize,  # 归一化后可用点积代替余弦相似度
            show_progress_bar=False,
        )
        return vectors.tolist()

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        async with _embed_lock:
            loop = asyncio.get_running_loop()
            return await loop.run_in_executor(None, self._encode_sync, texts)

    async def embed_query(self, text: str) -> list[float]:
        vectors = await self.embed_documents([text])
        return vectors[0]


@lru_cache
def get_embedder() -> Embedder:
    return Embedder()


class VectorStore:
    """ChromaDB 封装。每个用户一个 collection，天然实现数据隔离。"""

    def __init__(self) -> None:
        self._client = None

    def _get_client(self):
        if self._client is None:
            import chromadb
            from chromadb.config import Settings as ChromaSettings

            if settings.chroma_host:
                # Server 模式：多进程/多实例部署必须用这个。
                # 嵌入式 PersistentClient 底层是 SQLite，多进程并发读写同一目录会失败。
                self._client = chromadb.HttpClient(
                    host=settings.chroma_host,
                    port=settings.chroma_port,
                    settings=ChromaSettings(anonymized_telemetry=False),
                )
                logger.info("连接 Chroma Server %s:%d", settings.chroma_host, settings.chroma_port)
            else:
                self._client = chromadb.PersistentClient(
                    path=str(settings.chroma_dir),
                    # 关闭匿名遥测，避免开发环境弹日志
                    settings=ChromaSettings(anonymized_telemetry=False),
                )
                logger.info("使用嵌入式 Chroma: %s", settings.chroma_dir)
        return self._client

    @staticmethod
    def collection_name(user_id: int) -> str:
        # Chroma 的 collection 名有长度和字符限制，用户维度用纯数字最稳
        return f"user_{user_id}"

    def _collection(self, user_id: int):
        # get_or_create 保证并发写入时不会因"已存在"报错
        return self._get_client().get_or_create_collection(
            name=self.collection_name(user_id),
            metadata={"hnsw:space": "cosine"},
        )

    def upsert_sync(
        self,
        user_id: int,
        ids: list[str],
        embeddings: list[list[float]],
        documents: list[str],
        metadatas: list[dict],
    ) -> None:
        self._collection(user_id).upsert(
            ids=ids, embeddings=embeddings, documents=documents, metadatas=metadatas
        )

    async def upsert(self, *args, **kwargs) -> None:
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, lambda: self.upsert_sync(*args, **kwargs))

    def search_sync(
        self, user_id: int, embedding: list[float], top_k: int, where: dict | None = None
    ) -> list[dict]:
        collection = self._collection(user_id)
        try:
            result = collection.query(
                query_embeddings=[embedding],
                n_results=top_k,
                where=where or None,
                include=["metadatas", "distances"],
            )
        except Exception as exc:
            # collection 为空时 Chroma 会抛异常，属于正常情况
            logger.warning("向量检索失败: %s", exc)
            return []

        hits: list[dict] = []
        ids = (result.get("ids") or [[]])[0]
        dists = (result.get("distances") or [[]])[0]
        metas = (result.get("metadatas") or [[]])[0]
        for vid, dist, meta in zip(ids, dists, metas, strict=False):
            # Chroma 的 cosine distance = 1 - similarity，这里换算回相似度
            hits.append(
                {
                    "vector_id": vid,
                    "score": round(1.0 - float(dist), 4),
                    "metadata": meta or {},
                }
            )
        return hits

    async def search(self, *args, **kwargs) -> list[dict]:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, lambda: self.search_sync(*args, **kwargs))

    def delete_sync(self, user_id: int, ids: list[str]) -> None:
        if not ids:
            return
        try:
            self._collection(user_id).delete(ids=ids)
        except Exception as exc:
            logger.warning("删除向量失败: %s", exc)

    async def delete(self, *args, **kwargs) -> None:
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, lambda: self.delete_sync(*args, **kwargs))


@lru_cache
def get_vector_store() -> VectorStore:
    return VectorStore()
