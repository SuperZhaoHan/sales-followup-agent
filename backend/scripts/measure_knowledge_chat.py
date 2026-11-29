"""测量：直答接检索之后，三种请求各花多少时间与 token。

口径：
- 用假模型（0 ms 返回），所以「知识」那条的时间是**检索 + 拼装的纯开销**，
  不含真实模型推理；真实模型耗时另有记录（1.8 实测中位 2381 ms）。
- token 用项目自己的 ``estimate_tokens``，和三处调用同一把尺子。
- 转账价格按 deepseek-chat 公布价（$0.28 / $0.42 每百万 input / output）折算，
  只作对比，不代表真实账单。
"""

from __future__ import annotations

import asyncio
import statistics
import time

from app.agent.knowledge_answer import answer_with_knowledge, build_knowledge_request
from app.domains import load_domain
from app.llm.base import LLMMessage, LLMRequest, estimate_tokens
from app.llm.fake import FakeLLMProvider
from app.risk.models import RiskSubject
from app.tools.bootstrap import build_retriever, min_score_from

SUBJECT = RiskSubject(subject_id="bench", tenant_id="default", ip=None)
PROMPT_INPUT_USD_PER_M = 0.28
PROMPT_OUTPUT_USD_PER_M = 0.42
ROUNDS = 20


class _Gateway:
    """只包一层：knowledge_answer 要 (request, subject)，provider 只要 request。"""

    def __init__(self) -> None:
        self.provider = FakeLLMProvider()

    async def complete(self, request, subject):  # type: ignore[no-untyped-def]
        return await self.provider.complete(request)


def _plain_request(question: str) -> LLMRequest:
    return LLMRequest(
        messages=(LLMMessage(role="user", content=question),),
        model="fake-model",
        max_tokens=512,
    )


def _cost_usd(input_tokens: int, output_tokens: int) -> float:
    return (
        input_tokens / 1e6 * PROMPT_INPUT_USD_PER_M + output_tokens / 1e6 * PROMPT_OUTPUT_USD_PER_M
    )


def _median_ms(fn, rounds: int = ROUNDS) -> float:
    samples = []
    for _ in range(rounds):
        started = time.perf_counter()
        fn()
        samples.append((time.perf_counter() - started) * 1000)
    return round(statistics.median(samples), 3)


async def main() -> None:
    pack = load_domain("insurance")
    retriever = build_retriever(pack.root / "corpus")
    min_score = min_score_from(pack, None)
    gateway = _Gateway()

    knowledge = "百万医疗的免赔额是多少"
    no_answer = "你们家去年理赔率是多少"

    hits = retriever.search(knowledge, top_k=3, min_score=min_score)
    assert hits, "语料没有命中，本测量无意义"

    # 1) 纯模型（接入检索前的形状）
    plain = _plain_request(knowledge)
    plain_in = estimate_tokens(plain.input_text())
    plain_out = estimate_tokens(f"[fake:fake-model] {knowledge}")

    # 2) 带资料块（知识类真实会发出去的形状）
    with_hits = build_knowledge_request(knowledge, hits, model="fake-model", max_tokens=512)
    with_hits_in = estimate_tokens(with_hits.input_text())

    # 3) 拒答：阈值拉到 0.99，一条也不给

    async def run_knowledge() -> object:
        return await answer_with_knowledge(
            question=knowledge,
            retriever=retriever,
            gateway=gateway,
            subject=SUBJECT,
            model="fake-model",
            max_tokens=512,
            min_score=min_score,
        )

    async def run_refusal() -> object:
        return await answer_with_knowledge(
            question=no_answer,
            retriever=retriever,
            gateway=gateway,
            subject=SUBJECT,
            model="fake-model",
            max_tokens=512,
            min_score=0.99,
        )

    async def timed(coro_factory) -> float:
        samples = []
        for _ in range(ROUNDS):
            started = time.perf_counter()
            await coro_factory()
            samples.append((time.perf_counter() - started) * 1000)
        return round(statistics.median(samples), 3)

    refusal_samples = []
    for _ in range(ROUNDS):
        started = time.perf_counter()
        result = await run_refusal()
        refusal_samples.append((time.perf_counter() - started) * 1000)
        assert result.refused is True and result.llm_called is False
    refusal_ms = round(statistics.median(refusal_samples), 3)

    knowledge_ms = await timed(run_knowledge)
    search_ms = _median_ms(
        lambda: retriever.search(knowledge, top_k=3, min_score=min_score), rounds=50
    )

    print(f"语料条数            {retriever.size}")
    print(f"召回条数            {len(hits)}（top1 {hits[0].score:.2f}）")
    print(f"纯模型 input tokens  {plain_in}")
    print(f"带资料 input tokens  {with_hits_in}（+{with_hits_in - plain_in}）")
    print(f"知识请求端到端       {knowledge_ms} ms（其中检索 {search_ms} ms）")
    print(f"拒答请求             {refusal_ms} ms（未调模型）")
    print(f"拒答省下             input {with_hits_in} / output ~{plain_out} tokens")
    print(
        f"拒答省下金额          ${_cost_usd(with_hits_in, plain_out):.6f}"
        f"（按 deepseek-chat 单价折算，仅供参考）"
    )
    print(f"折算单个知识请求     ${_cost_usd(with_hits_in, plain_out):.6f}")


if __name__ == "__main__":
    asyncio.run(main())
