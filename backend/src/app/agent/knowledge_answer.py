"""直答接检索：问一句 → 查资料 → 用资料答 → 核对出处。

为什么单独一层，而不是塞进 ``chat`` 的 handler：
- 端点只负责 HTTP 编解码；「查不查、查不到说什么、引用对不对」是业务决定，要能单测；
- 这一层以后会被图的 ``ask_knowledge`` 分支复用，塞进 handler 就得复制一份。

三条硬规则：
1. 召回为空 → **不调模型**，直接回拒答。省一次调用，也不给模型编的机会。
2. 编号由后端发（``[K1]``…），模型只能引用已有编号。
3. 答案里出现目录外的编号 → 剥掉，并记一笔；不剥就等于给人看假出处。
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol

from app.agent.citation import CITATION_PATTERN, Citation, build_catalog, resolve_citations
from app.agent.context_budget import (
    ContextBudget,
    clamp_text,
    fit_system_text,
    trim_history,
    trim_hits,
)
from app.llm.base import LLMMessage, LLMRequest, LLMResponse
from app.retrieval.retriever import Retriever
from app.retrieval.store import Hit
from app.risk.models import RiskSubject


class Completer(Protocol):
    """只要「能完成一次请求」就够了。

    不写成 ``LLMGateway``：这一层关心的是拿回一段文本，不是限流/熔断/成本；
    把具体网关写进签名，单测就得连熔断器一起搭起来。
    """

    async def complete(self, request: LLMRequest, subject: RiskSubject) -> LLMResponse: ...


# 给模型看的系统提示：约束比模板简单，因为这里只有一个任务——用资料答题。
SYSTEM_INSTRUCTION = """你是保险私域坐席的内部助手，只回答资料范围内的问题。

规则：
1. 只能使用【资料】里的内容回答，不许用常识补充，不许编数字。
2. 每句有依据的结论后面标上编号，例如 [K1]；没有依据的话不要写编号。
3. 【资料】里没有答案时，直接说"资料里没有"，不要猜。
4. 回答不超过 5 句：先给结论，再给依据。
"""

# 兜底拒答话术：面向用户，不是给模型看的指令。
# pack 里的 refusal.text 是指令体（"请如实告知需要人工确认"），直接回用户会怪，
# 所以这里单独一份；pack 想改口味时再通过参数传进来。
DEFAULT_ANSWER_REFUSAL = "知识库里没有查到与这个问题直接相关的内容，需要人工确认，我不凭常识作答。"


@dataclass(frozen=True, slots=True)
class KnowledgeAnswer:
    """一次「带资料的回答」的全部产出。``response`` 为空 = 没调模型。"""

    text: str
    hits: tuple[Hit, ...]
    citations: tuple[Citation, ...]
    traceable: float | None
    refused: bool
    llm_called: bool
    dropped_labels: tuple[str, ...]
    response: LLMResponse | None = None


PLAIN_SYSTEM = "你是保险坐席的助手。只回答用户问的事，不要编数字；不知道就直说不知道。"


async def answer_plain(
    *,
    question: str,
    gateway: Completer,
    subject: RiskSubject,
    model: str,
    max_tokens: int,
    temperature: float | None = None,
    system: str | None = None,
    history: tuple[LLMMessage, ...] = (),
    memory: str = "",
) -> KnowledgeAnswer:
    """不检索的直答：闲聊与「问能力边界」这类问题用它。

    它和 ``answer_with_knowledge`` 返回同一个类型：图里只认一种产出，
    否则「有没有检索」会变成两种返回形状，下游要写两套分支。
    """
    system_text = system or PLAIN_SYSTEM
    if memory:
        # 记忆块放在最前面：模型先知道「之前发生了什么」，再看这一句
        system_text = memory + "\n\n" + system_text
    request = LLMRequest(
        messages=history + (LLMMessage(role="user", content=question),),
        model=model,
        max_tokens=max_tokens,
        temperature=temperature,
        system=system_text,
    )
    response = await gateway.complete(request, subject)
    return KnowledgeAnswer(
        text=response.text,
        hits=(),
        citations=(),
        traceable=None,
        refused=False,
        llm_called=True,
        dropped_labels=(),
        response=response,
    )


def render_customer_block(text: str) -> str:
    """客户档案块。查档路径的「依据」在这里，不在知识库。"""

    return "【客户档案】\n" + text


def render_knowledge_block(hits: tuple[Hit, ...]) -> str:
    """把召回片段渲染成编号资料块。编号顺序 = ``build_catalog`` 的顺序，必须一致。"""
    lines = ["【资料】"]
    for index, hit in enumerate(hits, start=1):
        lines.append(f"[K{index}] {hit.chunk.id}｜{hit.chunk.title}｜相关度 {hit.score:.2f}")
        lines.append(hit.chunk.text)
    return "\n".join(lines)


def build_knowledge_request(
    question: str,
    hits: tuple[Hit, ...],
    *,
    model: str,
    max_tokens: int,
    temperature: float | None = None,
    history: tuple[LLMMessage, ...] = (),
    memory: str = "",
    customer: str = "",
    budget: ContextBudget | None = None,
) -> LLMRequest:
    """装配请求。``hits`` 为空但 ``customer`` 非空时也能装配：查档问题靠档案作答。

    ``budget`` 非空时：先按分数裁片段（保高分）、再按字符裁单段、最后卡 system 总长。
    """

    if budget is not None:
        hits, _ = trim_hits(hits, budget)
        knowledge = (
            "\n".join(
                [
                    "【资料】",
                    *[
                        line
                        for index, hit in enumerate(hits, start=1)
                        for line in (
                            f"[K{index}] {hit.chunk.id}｜{hit.chunk.title}｜相关度 {hit.score:.2f}",
                            clamp_text(hit.chunk.text, budget.per_hit_chars),
                        )
                    ],
                ]
            )
            if hits
            else ""
        )
        system_text = (
            SYSTEM_INSTRUCTION
            + "\n"
            + fit_system_text(budget=budget, memory=memory, customer=customer, knowledge=knowledge)
        )
    else:
        system_text = SYSTEM_INSTRUCTION
        if memory:
            system_text = memory + "\n\n" + system_text
        if customer:
            system_text = system_text + "\n" + render_customer_block(customer)
        if hits:
            system_text = system_text + "\n" + render_knowledge_block(hits)
    if budget is not None:
        history = trim_history(history, budget.history_chars)
    return LLMRequest(
        messages=history + (LLMMessage(role="user", content=question),),
        model=model,
        system=system_text,
        max_tokens=max_tokens,
        temperature=temperature,
        # 审计里能还原「这条回答当时看到的是哪几个 chunk、最高分多少」
        metadata={
            "retrieval": {
                "hits": [{"chunk_id": hit.chunk.id, "score": round(hit.score, 4)} for hit in hits],
                "top_score": round(hits[0].score, 4) if hits else 0.0,
            }
        },
    )


def drop_unresolved(
    answer: str, catalog: Mapping[str, tuple[str, str, str]]
) -> tuple[str, tuple[str, ...]]:
    """剥掉目录外的编号（模型编的）。返回（清理后的文本，被剥掉的编号）。

    只剥编号、不动正文：正文里那句话可能仍有价值（比如"资料里没有"），
    删掉整句等于替模型改答案；剥掉假出处才是我们该做的。
    """
    dropped: list[str] = []

    def _sub(match: re.Match[str]) -> str:
        label = match.group(1) + match.group(2)
        if label in catalog:
            return match.group(0)
        dropped.append(label)
        return ""

    cleaned = CITATION_PATTERN.sub(_sub, answer)
    return cleaned, tuple(dict.fromkeys(dropped))


async def answer_with_knowledge(
    *,
    question: str,
    retriever: Retriever,
    gateway: Completer,
    subject: RiskSubject,
    model: str,
    max_tokens: int,
    temperature: float | None = None,
    min_score: float = 0.35,
    top_k: int = 3,
    tenant_id: str = "default",
    refusal_text: str | None = None,
    history: tuple[LLMMessage, ...] = (),
    memory: str = "",
    customer: str = "",
    budget: ContextBudget | None = None,
) -> KnowledgeAnswer:
    """一次完整的「检索 → 生成 → 校验」。空召回是一等公民，不是异常。

    唯一的例外：查档路径（``customer`` 非空）——依据在档案里，不在知识库，
    这时空召回不该拒答，否则「问客户保单」永远答不出来。
    """
    hits = retriever.search(question, top_k=top_k, tenant_id=tenant_id, min_score=min_score)
    if budget is not None and hits:
        # 先裁再建目录：被预算丢掉的片段不能留在引用目录里，否则模型能引用「没给它的资料」
        hits, _ = trim_hits(hits, budget)
    if not hits and not customer:
        text = (refusal_text or DEFAULT_ANSWER_REFUSAL).format(query=question, min_score=min_score)
        return KnowledgeAnswer(
            text=text.strip(),
            hits=(),
            citations=(),
            traceable=None,
            refused=True,
            llm_called=False,
            dropped_labels=(),
        )

    catalog = build_catalog((), tuple((hit.chunk.id, hit.chunk.text) for hit in hits))
    request = build_knowledge_request(
        question,
        hits,
        model=model,
        max_tokens=max_tokens,
        temperature=temperature,
        history=history,
        memory=memory,
        customer=customer,
        budget=budget,
    )
    response = await gateway.complete(request, subject)
    cleaned, dropped = drop_unresolved(response.text, catalog)
    citations, traceable = resolve_citations(cleaned, catalog)
    return KnowledgeAnswer(
        text=cleaned.strip(),
        hits=hits,
        citations=citations,
        traceable=traceable,
        refused=False,
        llm_called=True,
        dropped_labels=dropped,
        response=response,
    )
