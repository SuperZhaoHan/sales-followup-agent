"""把读路径也收进循环之后，代价是多少，用数字说话。

三个数：
1. 裸回答（不经过图）：answer_with_knowledge 本身的耗时；
2. 循环回答（经过图 + checkpoint）：runtime.ask 的耗时；
3. 差值 = 编排 + 存档的固定开销。这就是「一个循环」的票价。

写路径的数字沿用 measure_chat_write.py，不在这里重复。
"""

from __future__ import annotations

import asyncio
import statistics
import time
from typing import Any

from app.agent.knowledge_answer import answer_with_knowledge
from app.agent.runtime import build_agent_runtime
from app.llm.base import LLMResponse, LLMUsage
from app.retrieval.store import Chunk, Hit
from app.risk.models import RiskSubject

QUESTION = "百万医疗的免赔额是多少"
ROUNDS = 20


class StubGateway:
    """固定回答，不花一次 token：这一步测的是编排，不是模型。"""

    async def complete(self, request: Any, subject: Any) -> LLMResponse:
        return LLMResponse(
            text="免赔额 1 万元，见 [K1]。",
            model="stub",
            provider="stub",
            usage=LLMUsage(input_tokens=40, output_tokens=12, cost_usd=0.00001),
            stop_reason="stop",
        )


class StubRetriever:
    """固定命中一条，排除哈希检索的抖动。"""

    def search(
        self,
        query: str,
        *,
        top_k: int = 3,
        tenant_id: str = "default",
        min_score: float = 0.0,
    ) -> list[Hit]:
        return [
            Hit(
                chunk=Chunk(
                    id="ck-demo-1",
                    title="百万医疗免赔额",
                    text="年度免赔额 1 万元，超出部分按 100% 赔付。",
                ),
                score=0.82,
            )
        ]


def _median_ms(values: list[float]) -> float:
    return round(statistics.median(values), 2)


async def main() -> None:
    gateway = StubGateway()
    retriever = StubRetriever()  # type: ignore[arg-type]
    subject = RiskSubject(subject_id="bench")

    # ① 裸回答：不图、不存档
    bare: list[float] = []
    for _ in range(ROUNDS):
        started = time.perf_counter()
        await answer_with_knowledge(
            question=QUESTION,
            retriever=retriever,  # type: ignore[arg-type]
            gateway=gateway,  # type: ignore[arg-type]
            subject=subject,
            model="stub",
            max_tokens=64,
            min_score=0.35,
        )
        bare.append((time.perf_counter() - started) * 1000)

    # ② 循环回答：经过图 + 内存 saver
    runtime = await build_agent_runtime(
        store=None,  # type: ignore[arg-type]
        retriever=retriever,  # type: ignore[arg-type]
        gateway=gateway,  # type: ignore[arg-type]
        checkpoint_dsn=None,
        ttl_seconds=300,
        model="stub",
        max_tokens=64,
        min_score=0.35,
        intents={"ask_knowledge": ("免赔额",)},
    )
    loop: list[float] = []
    for index in range(ROUNDS):
        started = time.perf_counter()
        outcome = await runtime.ask(f"bench-{index}", QUESTION, subject)
        loop.append((time.perf_counter() - started) * 1000)
        assert outcome.text, "循环必须产出答复"

    print(f"裸回答耗时        中位 {_median_ms(bare)} ms（不含编排、不含存档）")
    print(f"循环回答耗时      中位 {_median_ms(loop)} ms（图 + 检索 + 模型 + 存档）")
    print(f"编排与存档开销    中位 {round(_median_ms(loop) - _median_ms(bare), 2)} ms")
    print(f"召回条数          {len(outcome.retrieved or ())} 条（固定命中 1 条）")
    print(f"存档后端          {runtime.saver_kind}")


if __name__ == "__main__":
    asyncio.run(main())
