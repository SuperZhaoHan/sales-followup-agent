"""2.3 验收：写工具只在确认后落库，重放只落一行。

写路径落的是 ``assets``（保单），不是 ``tasks``：线索本来就带任务，
真正需要人拍板的副作用是出单。

关键时刻只有两个：
1. 暂停时库里必须是原样（确认前不能写）；
2. 同一幂等键重放 N 次，库里必须还是 1（幂等不是「尽量」，是硬保证）。
"""

from __future__ import annotations

from collections.abc import Mapping

from langgraph.checkpoint.memory import InMemorySaver

from app.agent.graph import GraphDeps, build_graph, resume, thread_config
from app.agent.tasks import dedupe_key, make_order_committer
from app.store.customer_store import CustomerStore
from app.tools.create_order import build_create_order_tool
from app.tools.registry import (
    execute,
    non_idempotent_writes,
    register,
    requires_confirmation,
    reset_registry,
)

ASK = "帮张伟出一单续保"
PROPOSAL = {
    "product": "平安福终身重疾险",
    "premium_cents": 1280000,
    "expires_at": "2027-03-01",
    "status": "待生效",
    "basis": "续保 a-2001",
}


def _asset_count(store: CustomerStore) -> int:
    contact = store.find_contact("张伟")
    assert contact is not None
    return len(store.list_assets(contact.id))


class Deps:
    """图依赖：查档与检索是假的，出单走真实的库写入。"""

    def __init__(self, store: CustomerStore) -> None:
        self._store = store

    async def lookup_customer(self, name: str) -> str:
        return "张伟，保单 2026-03-01 到期，状态 待续保"

    async def retrieve_knowledge(self, query: str) -> str:
        return "犹豫期内退保按现金价值计算，需在 15 天内提出"

    async def propose_order(self, name: str) -> Mapping[str, object]:
        return PROPOSAL

    def build(self) -> GraphDeps:
        return GraphDeps(
            lookup_customer=self.lookup_customer,
            retrieve_knowledge=self.retrieve_knowledge,
            commit_order=make_order_committer(self._store),
            propose_order=self.propose_order,
        )


async def test_no_order_before_confirm(seeded_store: CustomerStore) -> None:
    graph = build_graph(Deps(seeded_store).build(), checkpointer=InMemorySaver())
    before = _asset_count(seeded_store)

    paused = await graph.ainvoke(
        {"task": ASK, "customer_name": "张伟"}, thread_config("t-23-pause")
    )

    assert "__interrupt__" in paused
    assert _asset_count(seeded_store) == before, "确认前一张保单都不许落"


async def test_confirm_writes_exactly_one_order(seeded_store: CustomerStore) -> None:
    graph = build_graph(Deps(seeded_store).build(), checkpointer=InMemorySaver())
    config = thread_config("t-23-confirm")
    before = _asset_count(seeded_store)

    paused = await graph.ainvoke({"task": ASK, "customer_name": "张伟"}, config)
    question = paused["__interrupt__"][0].value["question"]
    assert "生成保单" in question
    assert "平安福终身重疾险" in question

    final = await graph.ainvoke(resume(True), config)

    assert final["stage"] == "committed"
    assert _asset_count(seeded_store) == before + 1
    order = seeded_store.get_asset(final["order_id"])
    assert order is not None
    assert order.product == PROPOSAL["product"]
    assert order.premium_cents == PROPOSAL["premium_cents"]
    assert order.status == "待生效"


async def test_reject_writes_nothing(seeded_store: CustomerStore) -> None:
    graph = build_graph(Deps(seeded_store).build(), checkpointer=InMemorySaver())
    config = thread_config("t-23-reject")
    before = _asset_count(seeded_store)

    await graph.ainvoke({"task": ASK, "customer_name": "张伟"}, config)
    final = await graph.ainvoke(resume(False), config)

    assert final["stage"] == "aborted"
    assert _asset_count(seeded_store) == before


async def test_replay_three_times_keeps_one_row(seeded_store: CustomerStore) -> None:
    """模拟确认请求重放：同一线程、同一参数算三次，只落一行、返回同一个号。"""

    commit = make_order_committer(seeded_store)
    before = _asset_count(seeded_store)
    payload: Mapping[str, str] = {
        "thread_id": "t-23-replay",
        "customer_name": "张伟",
        "product": PROPOSAL["product"],
        "premium_cents": str(PROPOSAL["premium_cents"]),
        "expires_at": PROPOSAL["expires_at"],
        "status": PROPOSAL["status"],
    }

    ids = [await commit(payload) for _ in range(3)]

    assert len(set(ids)) == 1, "三次必须返回同一个保单号"
    assert ids[0].startswith("po-")
    assert _asset_count(seeded_store) == before + 1


async def test_same_content_different_thread_creates_two_rows(
    seeded_store: CustomerStore,
) -> None:
    """不同线程是不同的一次出单，允许各落一张——幂等键里必须带 thread_id。"""

    commit = make_order_committer(seeded_store)
    before = _asset_count(seeded_store)
    base = {
        "customer_name": "张伟",
        "product": PROPOSAL["product"],
        "premium_cents": str(PROPOSAL["premium_cents"]),
        "expires_at": PROPOSAL["expires_at"],
        "status": PROPOSAL["status"],
    }
    first = await commit({"thread_id": "t-23-a", **base})
    second = await commit({"thread_id": "t-23-b", **base})

    assert first != second
    assert _asset_count(seeded_store) == before + 2


def test_dedupe_key_ignores_argument_order() -> None:
    left = dedupe_key("t-1", "create_order", {"product": "续保", "customer_name": "张伟"})
    right = dedupe_key("t-1", "create_order", {"customer_name": "张伟", "product": "续保"})
    assert left == right


async def test_create_order_tool_is_write_and_idempotent(seeded_store: CustomerStore) -> None:
    """工具层：登记成写工具、需要确认；同一 dedupe_key 调两次只落一行。"""

    reset_registry()
    register(build_create_order_tool(seeded_store))
    before = _asset_count(seeded_store)
    try:
        assert requires_confirmation("create_order") is True
        assert non_idempotent_writes() == ()

        args = {
            "customer_name": "张伟",
            "product": "平安福终身重疾险",
            "premium_cents": 1280000,
            "expires_at": "2027-03-01",
            "dedupe_key": dedupe_key("t-23-tool", "create_order", {"product": "续保保单"}),
        }
        first = await execute("create_order", args)
        second = await execute("create_order", args)

        assert first == second
        assert "po-" in first
        assert _asset_count(seeded_store) == before + 1
    finally:
        reset_registry()
