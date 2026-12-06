"""token 计量：用 tiktoken 做本地估算，避免为了计数多打一次上游接口。"""

from functools import lru_cache

import tiktoken


@lru_cache
def _encoder(name: str = "cl100k_base"):
    return tiktoken.get_encoding(name)


def count_tokens(text: str) -> int:
    """估算文本 token 数。cl100k_base 对中文按字/词混合切分，误差在可接受范围。"""
    if not text:
        return 0
    return len(_encoder().encode(text, disallowed_special=()))


def count_messages_tokens(messages: list[dict]) -> int:
    """按 OpenAI 的消息格式开销估算：每条消息额外算 4 token，对话再算 3。"""
    total = 3
    for msg in messages:
        total += 4
        total += count_tokens(msg.get("content", ""))
        total += count_tokens(msg.get("role", ""))
    return total
