"""文本切片：按语义边界优先切，超长再硬切。

朴素做法是"每 N 个字符切一刀"，会把句子甚至词语劈开，检索质量很差。
这里的策略是：优先在段落边界切，段落太长再在句末标点切，
只有实在找不到标点时才按字符硬切。

overlap 的作用是让相邻切片共享一部分上下文 —— 否则跨片的因果关系会断掉，
检索到后半句却看不到前半句的主语，模型就容易答错。
"""

import re

from app.core.config import settings

# 中英文句末标点
_SENTENCE_END = re.compile(r"(?<=[。！？.!?;；\n])")
# 硬切时优先避开的字符，避免把虚词放到片头
_BREAK_AVOID = set("的了是在和与及或，。、")


def _split_by_sentence(text: str) -> list[str]:
    return [p for p in _SENTENCE_END.split(text) if p]


def _tail(text: str, overlap: int) -> str:
    """取尾部 overlap 个字符作为下一片的开头。"""
    return text[-overlap:] if len(text) > overlap else text


def _join(tail: str, body: str, sep: str) -> str:
    return f"{tail}{sep}{body}" if tail else body


def chunk_text(
    text: str,
    chunk_size: int | None = None,
    chunk_overlap: int | None = None,
) -> list[str]:
    # 注意用 is None 判断：chunk_overlap=0 是"不要重叠"的合法取值，
    # 写成 `chunk_overlap or default` 会把它当成未传参而回退到默认值。
    size = settings.chunk_size if chunk_size is None else chunk_size
    overlap = settings.chunk_overlap if chunk_overlap is None else chunk_overlap
    if overlap >= size:
        overlap = size // 4

    # 统一换行，压掉连续空行，减少无效 token
    text = re.sub(r"\r\n?", "\n", text).strip()
    text = re.sub(r"\n{3,}", "\n\n", text)

    chunks: list[str] = []

    def emit(piece: str) -> str:
        """定稿一个切片，返回它的尾部供下一片做重叠。"""
        piece = piece.strip()
        if piece:
            chunks.append(piece)
        return _tail(piece, overlap)

    tail = ""  # 当前累积的 buffer（上一片的尾部 + 新内容）

    for paragraph in text.split("\n\n"):
        paragraph = paragraph.strip()
        if not paragraph:
            continue

        # 段落能放进当前 buffer 就先攒着，尽量让切片包含完整段落
        candidate = _join(tail, paragraph, "\n\n")
        if len(candidate) <= size:
            tail = candidate
            continue

        # 放不下：把 buffer 定稿
        if tail:
            tail = emit(tail)

        if len(paragraph) <= size:
            # 带上尾部重叠（如果放得下），保证跨片上下文连续
            tail = _join(tail, paragraph, "\n\n")
            if len(tail) > size:
                # 重叠 + 段落超长时，放弃重叠以免突破上限
                tail = paragraph
            continue

        # 段落本身超长：按句子切
        current = tail
        for sentence in _split_by_sentence(paragraph):
            if len(current) + len(sentence) <= size:
                current += sentence
                continue

            if current:
                current = emit(current)
            if len(sentence) <= size:
                current += sentence
            else:
                # 单句超长：按字符硬切，尽量避开虚词开头
                step = size - overlap
                for i in range(0, len(sentence), step):
                    start = i
                    end = i + size
                    if i > 0 and sentence[i] in _BREAK_AVOID:
                        # 往前挪 2 个字符，同时把终点也挪回去，保证片长不超上限
                        start = max(0, i - 2)
                        end = start + size
                    piece = sentence[start:end]
                    if piece.strip():
                        emit(piece)
                current = ""
        tail = current

    if tail.strip():
        emit(tail)

    # 过滤掉过短的碎片（通常是残留的标点或空行）
    filtered = [c for c in chunks if len(c) >= 20]
    return filtered or chunks
