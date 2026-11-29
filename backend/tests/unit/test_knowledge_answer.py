"""直答接检索（阶段 3 第一步）：查到了怎么拼、查不到怎么不调模型、编的编号怎么剥。

四条用例对应四个必须守住的点：
1. 资料块必须带后端发的 [K1] 编号，且编号与 catalog 顺序一致；
2. 召回为空时 llm_called=False（拒答的真凭据是"没花钱"）；
3. 模型编的编号要被剥掉，不能出现在返回文本里；
4. 真引用要能反查，可追溯率算得出来。
"""

from __future__ import annotations

from app.agent.citation import build_catalog
from app.agent.knowledge_answer import (
    DEFAULT_ANSWER_REFUSAL,
    answer_with_knowledge,
    build_knowledge_request,
    drop_unresolved,
)
from app.domains import load_domain
from app.llm.base import LLMResponse, LLMUsage
from app.risk.models import RiskSubject
from app.tools.bootstrap import build_retriever

SUBJECT = RiskSubject(subject_id="test", tenant_id="default", ip=None)


class _FakeCompleter:
    """只实现 complete：这一层不需要限流/熔断，签名里也就没写网关。"""

    def __init__(self, text: str) -> None:
        self._text = text
        self.calls = 0

    async def complete(self, request, subject) -> LLMResponse:  # type: ignore[no-untyped-def]
        self.calls += 1
        return LLMResponse(
            text=self._text,
            model=request.model,
            provider="fake",
            usage=LLMUsage(input_tokens=10, output_tokens=5),
        )


def _retriever():
    pack = load_domain("insurance")
    return build_retriever(pack.root / "corpus")


def test_knowledge_request_carries_numbered_block() -> None:
    retriever = _retriever()
    hits = retriever.search("百万医疗的免赔额是多少", top_k=3, min_score=0.35)
    assert hits, "语料里应该有免赔额这条，否则这个用例测不到东西"
    request = build_knowledge_request(
        "百万医疗的免赔额是多少", hits, model="fake-model", max_tokens=256
    )
    assert request.system is not None
    # 编号由后端发，模型只能引用已有编号
    assert "[K1]" in request.system
    assert hits[0].chunk.id in request.system
    # 裸编号 [1] 不再出现：模板要求 [K<n>]，两套编号并存会让模型不知道照哪套写
    assert "[1]" not in request.system
    assert request.metadata["retrieval"]["top_score"] > 0.35


async def test_empty_recall_does_not_call_model() -> None:
    retriever = _retriever()
    completer = _FakeCompleter("不该被调用")
    # 阈值拉到 0.99：故意制造"一条都召回不到"
    answer = await answer_with_knowledge(
        question="百万医疗的免赔额是多少",
        retriever=retriever,
        gateway=completer,
        subject=SUBJECT,
        model="fake-model",
        max_tokens=256,
        min_score=0.99,
    )
    assert answer.refused is True
    assert answer.llm_called is False
    assert completer.calls == 0
    assert answer.response is None
    assert DEFAULT_ANSWER_REFUSAL in answer.text
    # 一条引用都没有 → 可追溯率是 None，不是 100%
    assert answer.traceable is None


async def test_answer_resolves_real_citation() -> None:
    retriever = _retriever()
    hits = retriever.search("百万医疗的免赔额是多少", top_k=3, min_score=0.35)
    answer = await answer_with_knowledge(
        question="百万医疗的免赔额是多少",
        retriever=retriever,
        gateway=_FakeCompleter("免赔额是每年 1 万元 [K1]。"),
        subject=SUBJECT,
        model="fake-model",
        max_tokens=256,
        min_score=0.35,
    )
    assert answer.llm_called is True
    assert answer.traceable == 1.0
    assert answer.citations[0].resolved is True
    assert answer.citations[0].ref_id == hits[0].chunk.id


async def test_fabricated_label_is_dropped() -> None:
    # 不预先 search：answer_with_knowledge 自己会查，这里只验「编的编号被剥」
    retriever = _retriever()
    answer = await answer_with_knowledge(
        question="百万医疗的免赔额是多少",
        retriever=retriever,
        gateway=_FakeCompleter("免赔额 1 万 [K1]，另外还有 [K9]。"),
        subject=SUBJECT,
        model="fake-model",
        max_tokens=256,
        min_score=0.35,
    )
    # [K9] 是编的：正文保留，假出处剥掉，并记下剥了哪个
    assert "[K9]" not in answer.text
    assert answer.dropped_labels == ("K9",)
    assert answer.traceable == 1.0


def test_drop_unresolved_keeps_text_and_strips_only_label() -> None:
    catalog = build_catalog((), (("kb-001", "正文"),))
    cleaned, dropped = drop_unresolved("结论 [K1]。补充 [K2]。", catalog)
    assert "[K1]" in cleaned
    assert "[K2]" not in cleaned
    assert dropped == ("K2",)
    # 只剥编号，不动正文
    assert "结论" in cleaned and "补充" in cleaned
