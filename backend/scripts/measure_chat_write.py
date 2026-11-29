"""阶段 3 第二步的数字：一句话进来 → 图停住 → 确认 → 落库。

测的是三件事，面试时都要能说数：
1. 「停住」有多快（用户等待的是这个，不是模型）
2. 「停住」时库确实没写（假成功的反证）
3. 确认之后写了几行（幂等：重放不再多写）

用 InMemorySaver 而不是 Postgres：这一步测的是图的调度成本，
落盘的固定开销属于 2.2 已测过的 22.4 ms，不重复算进来混淆归因。
"""

from __future__ import annotations

import asyncio
import statistics
import time
from collections.abc import Mapping

from langgraph.checkpoint.memory import InMemorySaver

from app.agent.graph import GraphDeps, build_graph
from app.agent.runtime import AgentRuntime
from app.store.sqlite_store import CustomerStore

TASK = "给张伟建个提醒，下周三续保"
CUSTOMER = "张伟"
INTENTS = {"create_task": ("建个提醒", "提醒我"), "delete_task": ("删了",)}
ROUNDS = 20


class Deps:
    def __init__(self) -> None:
        self.commits: list[Mapping[str, str]] = []

    async def lookup_customer(self, name: str) -> str:
        return "张伟，保单 2026-12-05 到期，状态 in_grace"

    async def retrieve_knowledge(self, query: str) -> str:
        return "续保核保期 15 天，到期前 30 天可发起"

    async def commit_task(self, payload: Mapping[str, str]) -> str:
        self.commits.append(dict(payload))
        return f"tk-{len(self.commits)}"

    def graph_deps(self) -> GraphDeps:
        return GraphDeps(
            lookup_customer=self.lookup_customer,
            retrieve_knowledge=self.retrieve_knowledge,
            commit_task=self.commit_task,
            intents=INTENTS,
        )


def _ms(started: float) -> float:
    return round((time.perf_counter() - started) * 1000, 2)


async def main() -> None:
    deps = Deps()
    graph = build_graph(deps.graph_deps(), checkpointer=InMemorySaver())
    runtime = AgentRuntime(
        graph=graph,
        store=CustomerStore(":memory:").open(),
        ttl_seconds=300,
        saver_kind="memory",
    )

    start_times: list[float] = []
    for index in range(ROUNDS):
        started = time.perf_counter()
        outcome = await runtime.start(f"m-start-{index}", TASK, CUSTOMER)
        start_times.append(_ms(started))
        assert outcome.status == "awaiting_confirm", outcome.status

    # 停住之后库必须是空的：这就是「没提前写」的可失败断言
    assert deps.commits == [], "暂停前不应有任何写入"

    started = time.perf_counter()
    confirmed = await runtime.confirm("m-start-0", True)
    confirm_ms = _ms(started)
    assert confirmed.status == "confirmed", confirmed.status

    # 重放同一次确认：幂等，不该多写第二行
    replay = await runtime.confirm("m-start-0", True)
    writes_after_replay = len(deps.commits)

    median = statistics.median(start_times)
    top = max(start_times)

    print(f"语料条数          1 条（{TASK}）")
    print(f"start 暂停耗时    中位 {median} ms / 最大 {top} ms（{ROUNDS} 次，内存 saver）")
    print(f"暂停时写库行数    {0} 行（停住 = 没写）")
    print(f"confirm 落库耗时  {confirm_ms} ms")
    print(f"重放后写库行数    {writes_after_replay} 行（重放 status={replay.status}）")
    print(
        "节点序列          classify_intent → fetch_customer → retrieve_knowledge"
        " → draft_advice → await_confirm（停）→ commit_task"
    )


if __name__ == "__main__":
    asyncio.run(main())
