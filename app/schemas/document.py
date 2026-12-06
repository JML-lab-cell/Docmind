"""文档相关的请求/响应模型。"""

from datetime import datetime

from pydantic import BaseModel, ConfigDict


class DocumentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    filename: str
    file_size: int
    status: str
    error_message: str | None = None
    chunk_count: int
    char_count: int
    created_at: datetime
    processed_at: datetime | None = None


class DocumentUploadResponse(BaseModel):
    document_id: int
    status: str
    # 命中内容去重时为 True，此时不再重复处理，直接返回已有记录
    deduplicated: bool = False
    message: str = "已提交处理"


class DocumentStatusOut(BaseModel):
    document_id: int
    status: str
    chunk_count: int
    error_message: str | None = None
