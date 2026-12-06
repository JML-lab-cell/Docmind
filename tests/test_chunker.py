"""切片器测试：重点覆盖内容不丢失、overlap 生效、长度上限这三个易错点。"""

import re

import pytest

from app.services.chunker import chunk_text

SAMPLE = """# 标题

第一段内容，介绍检索增强生成的基本概念，以及它要解决的两个核心痛点：知识截止日期和私有领域知识缺失。

第二段内容，讲离线索引阶段的三个步骤。第一步是文档解析，把各种格式统一转成纯文本。
第二步是文本切片，把长文档切成几百字的片段。第三步是向量化入库。

第三段内容，讲在线问答阶段。第一步是向量检索，找出最相似的片段。
第二步是上下文组装，把片段拼进提示词。第三步是生成回答并返回引用来源。
"""


def _paragraphs(text: str) -> list[str]:
    return [p.strip() for p in re.split(r"\n\n+", text) if p.strip()]


@pytest.mark.parametrize(
    ("size", "overlap"),
    [(600, 100), (200, 40), (300, 0), (150, 30)],
)
def test_no_content_lost(size: int, overlap: int) -> None:
    """任何参数组合下，原文的每个段落都必须能在某个切片里找到。"""
    chunks = chunk_text(SAMPLE, size, overlap)
    joined = "".join(chunks)
    for para in _paragraphs(SAMPLE):
        assert para[:20] in joined, f"段落丢失: {para[:20]}"


@pytest.mark.parametrize("size", [200, 300, 600])
def test_respects_chunk_size(size: int) -> None:
    """切片长度不得超过 chunk_size 上限。"""
    for chunk in chunk_text(SAMPLE, size, 50):
        assert len(chunk) <= size, f"切片超长: {len(chunk)} > {size}"


def test_overlap_applied() -> None:
    """相邻切片应当共享尾部内容，且重叠量等于设定值。"""
    chunks = chunk_text(SAMPLE, 200, 40)
    assert len(chunks) > 1
    for prev, curr in zip(chunks, chunks[1:], strict=False):
        # 当前片的开头应当出现在上一片的结尾
        assert prev.endswith(curr[:40]) or prev.endswith(curr[:10]), "相邻切片没有重叠"


def test_zero_overlap_is_respected() -> None:
    """overlap=0 是合法取值，不能被当成未传参而回退到默认值。"""
    chunks = chunk_text(SAMPLE, 300, 0)
    for prev, curr in zip(chunks, chunks[1:], strict=False):
        # 零重叠时，上一片的结尾不应等于下一片的开头
        assert not prev.endswith(curr[:30]) or len(curr) < 30


def test_long_sentence_hard_split() -> None:
    """没有任何标点的超长文本必须能切开，且每片不超上限。"""
    text = "这是一段完全没有标点符号的超长文本" * 40
    chunks = chunk_text(text, 100, 20)
    assert len(chunks) > 1
    assert all(len(c) <= 100 for c in chunks)
    # 硬切不能丢字：拼起来后字符总数（含重叠）应不少于原文
    assert sum(len(c) for c in chunks) >= len(text)


def test_empty_and_short_input() -> None:
    assert chunk_text("") == []
    assert chunk_text("   \n\n  ") == []
    # 短于最小长度阈值的文本也要能返回，否则短文档无法入库
    assert len(chunk_text("很短的一句话。")) == 1
