"""文档解析：把 txt/md/pdf/docx 统一转成纯文本。

解析是 CPU 密集型，放到线程池里跑（run_in_executor），
避免阻塞事件循环 —— 这正是异步服务里最容易踩的坑：
一个同步的解析调用能把整个服务的并发打回单线程。
"""

import asyncio
from pathlib import Path

from app.core.config import settings
from app.core.exceptions import AppError


def _parse_txt(path: Path) -> str:
    # 先试 utf-8，失败再退到 gb18030（中文 Windows 常见编码）
    for enc in ("utf-8", "gb18030", "latin-1"):
        try:
            return path.read_text(encoding=enc)
        except UnicodeDecodeError:
            continue
    raise AppError("无法识别文件编码", code="parse_error")


def _parse_pdf(path: Path) -> str:
    from pypdf import PdfReader

    reader = PdfReader(str(path))
    pages = []
    for page in reader.pages:
        text = page.extract_text() or ""
        if text.strip():
            pages.append(text)
    # 保留页间分隔，方便切片时不要把两页内容硬拼在一起
    return "\n\n".join(pages)


def _parse_docx(path: Path) -> str:
    from docx import Document as DocxDocument

    doc = DocxDocument(str(path))
    parts = [p.text for p in doc.paragraphs if p.text.strip()]
    # 表格内容也抽出来，很多业务文档的关键信息在表格里
    for table in doc.tables:
        for row in table.rows:
            cells = [c.text.strip() for c in row.cells if c.text.strip()]
            if cells:
                parts.append(" | ".join(cells))
    return "\n\n".join(parts)


_PARSERS = {
    ".txt": _parse_txt,
    ".md": _parse_txt,
    ".pdf": _parse_pdf,
    ".docx": _parse_docx,
}


def _parse_sync(path: Path) -> str:
    ext = path.suffix.lower()
    parser = _PARSERS.get(ext)
    if parser is None:
        raise AppError(
            f"不支持的文件类型 {ext}",
            code="unsupported_type",
            details={"allowed": list(settings.allowed_extensions)},
        )
    try:
        text = parser(path)
    except AppError:
        raise
    except Exception as exc:
        raise AppError(f"解析失败: {exc}", code="parse_error") from exc

    if not text.strip():
        raise AppError("文件内容为空", code="empty_document")
    return text


async def parse_document(path: Path) -> str:
    """异步包装：把阻塞式解析丢进线程池。"""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, _parse_sync, path)
