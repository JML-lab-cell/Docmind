"""文档与切片模型。

设计要点：
- Document 记录文件元信息与处理状态，处理流程中任何一步失败都会落库为 failed + 错误原因，
  这样前端可以轮询状态，而不是请求一直挂着。
- Chunk 存文本内容和在 Chroma 里的 vector_id，二者用主键对齐，
  检索命中 vector_id 后回表取原文，避免把全文塞进向量库的 metadata。
"""

import enum
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Index, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base


class DocumentStatus(enum.StrEnum):
    """文档处理状态。

    用 StrEnum（Python 3.11+）而不是 (str, Enum)：
    值本身即字符串，写库、比较、序列化都不需要 .value，也不会有元类冲突。
    """

    PENDING = "pending"  # 已上传，等待处理
    PROCESSING = "processing"  # 解析/向量化进行中
    READY = "ready"  # 可检索
    FAILED = "failed"  # 处理失败，见 error_message


class Document(Base):
    __tablename__ = "documents"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False
    )
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    # 文件内容的 SHA-256：同一用户重复上传同一文件时直接复用，避免重复向量化
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    file_size: Mapped[int] = mapped_column(Integer, nullable=False)
    storage_path: Mapped[str] = mapped_column(String(512), nullable=False)

    status: Mapped[str] = mapped_column(
        String(20), default=DocumentStatus.PENDING.value, index=True, nullable=False
    )
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)

    chunk_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    char_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    chunks: Mapped[list["Chunk"]] = relationship(
        back_populates="document", cascade="all, delete-orphan", lazy="selectin"
    )

    __table_args__ = (
        # 同一用户 + 同一内容哈希 唯一：这是去重的并发安全保证，
        # 靠数据库唯一索引兜底，而不是应用层先查再插（会有竞态）
        Index("uq_user_content", "user_id", "content_hash", unique=True),
    )


class Chunk(Base):
    __tablename__ = "chunks"

    id: Mapped[int] = mapped_column(primary_key=True)
    document_id: Mapped[int] = mapped_column(
        ForeignKey("documents.id", ondelete="CASCADE"), index=True, nullable=False
    )
    seq: Mapped[int] = mapped_column(Integer, nullable=False)  # 在文档内的顺序号
    content: Mapped[str] = mapped_column(Text, nullable=False)
    token_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    # 对应 Chroma 里的 id，用 f"{document_id}-{seq}" 构造，便于反查
    vector_id: Mapped[str] = mapped_column(String(64), unique=True, index=True, nullable=False)

    document: Mapped["Document"] = relationship(back_populates="chunks")

    __table_args__ = (Index("ix_doc_seq", "document_id", "seq"),)
