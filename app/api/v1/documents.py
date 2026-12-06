"""文档接口：上传、列表、状态查询、删除。"""

import logging
import uuid
from pathlib import Path

from fastapi import APIRouter, BackgroundTasks, File, UploadFile, status
from sqlalchemy import select

from app.core.config import settings
from app.core.deps import DB, CurrentUser
from app.core.exceptions import AppError, NotFoundError
from app.models.document import Document, DocumentStatus
from app.schemas.document import DocumentOut, DocumentStatusOut, DocumentUploadResponse
from app.services.ingest import compute_hash, delete_document_fully, process_document

logger = logging.getLogger("docmind.documents")

router = APIRouter(prefix="/documents", tags=["文档"])


@router.post(
    "",
    response_model=DocumentUploadResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="上传文档",
    description="上传后立即返回，后台异步解析与向量化。用 GET /documents/{id}/status 轮询进度。",
)
async def upload(
    db: DB,
    user: CurrentUser,
    background: BackgroundTasks,
    file: UploadFile = File(...),
) -> DocumentUploadResponse:
    filename = Path(file.filename or "untitled").name  # 去掉可能的路径穿越部分
    ext = Path(filename).suffix.lower()
    if ext not in settings.allowed_extensions:
        raise AppError(
            f"不支持的文件类型 {ext}",
            code="unsupported_type",
            details={"allowed": list(settings.allowed_extensions)},
        )

    # 分块读取并累计大小，超限立即中断，避免大文件把内存撑爆
    chunks: list[bytes] = []
    size = 0
    while chunk := await file.read(1024 * 1024):
        size += len(chunk)
        if size > settings.max_upload_bytes:
            raise AppError(
                f"文件超过 {settings.max_upload_mb}MB 上限",
                code="file_too_large",
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            )
        chunks.append(chunk)
    content = b"".join(chunks)

    if not content:
        raise AppError("文件内容为空", code="empty_file")

    content_hash = compute_hash(content)

    # 内容级去重：同一用户上传相同内容的文件，直接复用已有记录
    existing = (
        await db.execute(
            select(Document).where(
                Document.user_id == user.id, Document.content_hash == content_hash
            )
        )
    ).scalar_one_or_none()
    if existing:
        return DocumentUploadResponse(
            document_id=existing.id,
            status=existing.status,
            deduplicated=True,
            message="检测到相同内容，已复用已有文档",
        )

    # 按用户+哈希分目录，避免文件名冲突
    storage_dir = settings.upload_dir / str(user.id) / content_hash[:2]
    storage_dir.mkdir(parents=True, exist_ok=True)
    storage_path = storage_dir / f"{uuid.uuid4().hex[:8]}{ext}"
    storage_path.write_bytes(content)

    document = Document(
        user_id=user.id,
        filename=filename,
        content_hash=content_hash,
        file_size=size,
        storage_path=str(storage_path),
        status=DocumentStatus.PENDING.value,
    )
    db.add(document)
    try:
        await db.commit()
    except Exception:
        # 并发上传同一文件时唯一索引会拦住，删除已写的临时文件后回退到复用逻辑
        await db.rollback()
        storage_path.unlink(missing_ok=True)
        existing = (
            await db.execute(
                select(Document).where(
                    Document.user_id == user.id, Document.content_hash == content_hash
                )
            )
        ).scalar_one_or_none()
        if existing:
            return DocumentUploadResponse(
                document_id=existing.id, status=existing.status, deduplicated=True
            )
        raise
    await db.refresh(document)

    # 交给后台任务处理，接口立刻返回
    background.add_task(process_document, document.id)
    logger.info("用户 %s 上传文档 %s (%d 字节)", user.id, filename, size)

    return DocumentUploadResponse(document_id=document.id, status=document.status)


@router.get("", response_model=list[DocumentOut])
async def list_documents(
    db: DB, user: CurrentUser, limit: int = 50, offset: int = 0
) -> list[Document]:
    stmt = (
        select(Document)
        .where(Document.user_id == user.id)
        .order_by(Document.created_at.desc())
        .limit(min(limit, 100))
        .offset(offset)
    )
    return list((await db.execute(stmt)).scalars().all())


@router.get("/{document_id}", response_model=DocumentOut)
async def get_document(document_id: int, db: DB, user: CurrentUser) -> Document:
    document = await db.get(Document, document_id)
    # 查不到和查到但不属于该用户都返回 404，不泄露"这个 id 存在"
    if document is None or document.user_id != user.id:
        raise NotFoundError("文档不存在")
    return document


@router.get("/{document_id}/status", response_model=DocumentStatusOut)
async def get_status(document_id: int, db: DB, user: CurrentUser) -> DocumentStatusOut:
    document = await db.get(Document, document_id)
    if document is None or document.user_id != user.id:
        raise NotFoundError("文档不存在")
    return DocumentStatusOut(
        document_id=document.id,
        status=document.status,
        chunk_count=document.chunk_count,
        error_message=document.error_message,
    )


@router.delete("/{document_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_document(document_id: int, db: DB, user: CurrentUser) -> None:
    document = await db.get(Document, document_id)
    if document is None or document.user_id != user.id:
        raise NotFoundError("文档不存在")
    await delete_document_fully(db, document)
