"""上下文预算：三样东西抢同一个额度，先把「保谁」写死，再谈截断。

谁先保：客户档案（事实）> 召回片段（依据）> 历史对话（过程）。
理由是「丢了事实会答错，丢了过程最多答得没那么顺」。

两条硬规则：
1. 截断必须留痕：被切的文字加 ``…[截断 N 字]``，别让模型以为原文就这么短；
2. 预算按字符算、不按 token 算：token 要模型分词器，字符是本地能断言的量；
   转 token 的换算留给网关的 ``max_input_chars`` 兜底。
"""

from __future__ import annotations

from dataclasses import dataclass

from app.llm.base import LLMMessage
from app.retrieval.store import Hit

TRUNCATION_MARK = "…[截断 {} 字]"


@dataclass(frozen=True, slots=True)
class ContextBudget:
    """一次请求的字符额度。默认值对应「约 8k 字符 ≈ 4k token」的中文场景。"""

    total_chars: int = 8000
    tool_chars: int = 1200
    retrieval_chars: int = 2400
    per_hit_chars: int = 800
    history_chars: int = 1600


def clamp_text(text: str, limit: int) -> str:
    """超限就保留头尾：头是结论、尾常是例外条款，中间过程最不值钱。"""

    if limit <= 0 or len(text) <= limit:
        return text
    # 先给标记留位置，再分头尾：否则「截到 60 字」实际会吐 70 字
    room = max(limit - len(TRUNCATION_MARK.format(len(text))), limit * 3 // 4)
    head = room * 2 // 3
    tail = room - head
    removed = len(text) - head - tail
    out = text[:head] + TRUNCATION_MARK.format(removed) + text[-tail:]
    return out[:limit]


def trim_hits(
    hits: tuple[Hit, ...], budget: ContextBudget
) -> tuple[tuple[Hit, ...], tuple[str, ...]]:
    """按分数从高到低装，装不下就丢，返回（留下的 hits，丢掉的 chunk id）。

    不按「平均分配」：低分片段本来就是噪音，砍它比砍高分片段更划算。
    """

    kept: list[Hit] = []
    used = 0
    dropped: list[str] = []
    for hit in hits:
        size = min(len(hit.chunk.text), budget.per_hit_chars)
        if kept and used + size > budget.retrieval_chars:
            dropped.append(hit.chunk.id)
            continue
        kept.append(hit)
        used += size
    return tuple(kept), tuple(dropped)


def fit_system_text(*, budget: ContextBudget, memory: str, customer: str, knowledge: str) -> str:
    """按优先级拼 system：记忆（已压缩过，通常最短）→ 档案 → 资料，最后卡总长度。"""

    parts: list[str] = []
    if memory:
        parts.append(memory)
    if customer:
        parts.append("【客户档案】\n" + clamp_text(customer, budget.tool_chars))
    if knowledge:
        parts.append(knowledge)
    return clamp_text("\n\n".join(parts), budget.total_chars)


def trim_history(history: tuple[LLMMessage, ...], limit: int) -> tuple[LLMMessage, ...]:
    """从最近往前装，装不下就丢更早的：保留「刚才聊了什么」，牺牲开场白。"""

    if limit <= 0 or not history:
        return history
    kept: list[LLMMessage] = []
    used = 0
    for message in reversed(history):
        size = len(message.content)
        if kept and used + size > limit:
            break
        kept.append(message)
        used += size
    return tuple(reversed(kept))
