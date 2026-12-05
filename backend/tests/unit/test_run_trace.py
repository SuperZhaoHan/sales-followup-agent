"""3.1 验收：一条轨迹能串起这次请求走过的每个节点，且数字对得上。

四个断言点，对应四种会出错的方式：
1. 节点序列符合图的连边（不是随便几行）；
2. token 记的是**增量**（记累计会导致求和翻倍）；
3. 节点失败也留一行（否则「失败任务」和「任务不存在」在统计里长得一样）；
4. 记账失败不影响请求（观测性不能变成新的单点故障）。
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from langgraph.checkpoint.memory import InMemorySaver

from app.agent.graph import GraphDeps, build_graph, new_trace_id, resume, thread_config
from app.agent.knowledge_answer import KnowledgeAnswer
from app.llm.base import LLMResponse, LLMUsage

CREATE_ORDER = "帮张伟出一单续保"


@pytest.fixture
def rows() -> Iterator[list[dict[str, Any]]]:
    yield []


class Deps:
    """查档/检索/提交全是假的；只有记账是真的被调用。"""

    def __init__(self, *, fail_on_retrieve: bool = False) -> None:
        self.fail_on_retrieve = fail_on_retrieve

    async def lookup_customer(self, name: str) -> str:
        return "张伟，保单 2026-12-05 到期"

    async def retrieve_knowledge(self, query: str) -> str:
        if self.fail_on_retrieve:
            raise RuntimeError("检索服务不可用")
        return "[K1] 犹豫期内退保按现金价值计算"

    async def propose_order(self, customer_name: str) -> dict[str, Any]:
        return {
            "product": "平安福终身重疾险",
            "premium_cents": 1280000,
            "expires_at": "2027-03-01",
            "status": "待生效",
            "basis": "沿用待续保保单 a-2001，到期日 +1 年",
        }

    async def commit_order(self, payload: Any) -> str:
        return "po-unit-1"

    async def answer_question(self, question: str, **kwargs: Any) -> KnowledgeAnswer:
        usage = LLMUsage(input_tokens=30, output_tokens=20, cost_usd=0.002)
        return KnowledgeAnswer(
            text="免赔额是 1 万元 [K1]",
            hits=(),
            citations=(),
            traceable=1.0,
            refused=False,
            llm_called=True,
            dropped_labels=(),
            response=LLMResponse(
                text="免赔额是 1 万元 [K1]",
                model="fake",
                provider="fake",
                usage=usage,
                stop_reason="end_turn",
            ),
        )


def collect(rows: list[dict[str, Any]]) -> Any:
    def recorder(**kwargs: Any) -> None:
        rows.append(kwargs)

    return recorder


def make_graph(*, fail_on_retrieve: bool = False, recorder: Any = None) -> Any:
    deps = Deps(fail_on_retrieve=fail_on_retrieve)
    return build_graph(
        GraphDeps(
            lookup_customer=deps.lookup_customer,
            retrieve_knowledge=deps.retrieve_knowledge,
            commit_order=deps.commit_order,
            propose_order=deps.propose_order,
            answer_question=deps.answer_question,
        ),
        checkpointer=InMemorySaver(),
        recorder=recorder,
    )


async def test_read_path_records_nodes_in_graph_order(
    rows: list[dict[str, Any]],
) -> None:
    graph = make_graph(recorder=collect(rows))
    trace = new_trace_id()

    await graph.ainvoke({"task": "理赔流程怎么算"}, thread_config("t-trace-read", trace_id=trace))

    assert [row["node"] for row in rows] == ["classify_intent", "retrieve_knowledge", "answer"]
    assert {row["trace_id"] for row in rows} == {trace}
    assert {row["thread_id"] for row in rows} == {"t-trace-read"}
    assert [row["tool"] for row in rows] == [None, "knowledge_search", None]
    assert all(row["status"] == "ok" for row in rows)


async def test_answer_row_carries_delta_tokens_not_cumulative(
    rows: list[dict[str, Any]],
) -> None:
    """只有 answer 节点花了钱：它的 50 token 不能被前面的节点重复算一遍。"""

    graph = make_graph(recorder=collect(rows))
    await graph.ainvoke(
        {"task": "理赔流程怎么算"}, thread_config("t-trace-token", trace_id=new_trace_id())
    )

    by_node = {row["node"]: row for row in rows}
    assert by_node["answer"]["tokens"] == 50
    assert by_node["classify_intent"]["tokens"] == 0
    assert sum(row["tokens"] for row in rows) == 50, "累计记账会让这里变成 150"
    assert by_node["answer"]["cost_usd"] == pytest.approx(0.002)


async def test_write_path_records_tool_names(rows: list[dict[str, Any]]) -> None:
    """写路径要停在确认框之前：轨迹里必须能看到「草稿」与「等人确认」两步。"""

    graph = make_graph(recorder=collect(rows))
    await graph.ainvoke(
        {"task": CREATE_ORDER, "customer_name": "张伟"},
        thread_config("t-trace-write", trace_id=new_trace_id()),
    )

    assert [row["node"] for row in rows] == [
        "classify_intent",
        "fetch_customer",
        "retrieve_knowledge",
        "draft_advice",
        "await_confirm",
    ]
    assert rows[1]["tool"] == "customer_profile"


async def test_commit_row_names_the_tool_it_actually_ran(rows: list[dict[str, Any]]) -> None:
    graph = make_graph(recorder=collect(rows))
    config = thread_config("t-trace-commit", trace_id=new_trace_id())

    await graph.ainvoke({"task": CREATE_ORDER, "customer_name": "张伟"}, config)
    await graph.ainvoke(resume(True), config)

    commit_rows = [row for row in rows if row["node"] == "commit_order"]
    assert commit_rows and commit_rows[0]["tool"] == "create_order"
    # 落库那一步才带保单号；前面的节点还没有号
    assert commit_rows[0]["task_id"] == "po-unit-1"
    assert all(row["task_id"] is None for row in rows if row["node"] != "commit_order")
    # 恢复会**重跑**被 interrupt 打断的那个节点：confirm 这条轨迹的头一行是
    # await_confirm 的第二次执行，所以写 5 行 + 确认 2 行 = 7 行，不是 6 行。
    assert [row["node"] for row in rows] == [
        "classify_intent",
        "fetch_customer",
        "retrieve_knowledge",
        "draft_advice",
        "await_confirm",
        "await_confirm",
        "commit_order",
    ]


async def test_failed_node_is_recorded_and_error_still_propagates(
    rows: list[dict[str, Any]],
) -> None:
    """没跑成的节点也要留一行——否则成功率的分母会少掉一批失败请求。"""

    graph = make_graph(fail_on_retrieve=True, recorder=collect(rows))

    with pytest.raises(RuntimeError, match="检索服务不可用"):
        await graph.ainvoke(
            {"task": "理赔流程怎么算"}, thread_config("t-trace-fail", trace_id=new_trace_id())
        )

    failed = [row for row in rows if row["node"] == "retrieve_knowledge"]
    assert len(failed) == 1
    assert failed[0]["status"] == "error"
    assert failed[0]["duration_ms"] >= 0.0


async def test_recorder_failure_does_not_break_the_request() -> None:
    """记账挂了只告警：用户回答问题的路径不能因为观测受损而失败。"""

    def broken(**_kwargs: Any) -> None:
        raise RuntimeError("runs 表写不进去")

    graph = make_graph(recorder=broken)

    result = await graph.ainvoke(
        {"task": "理赔流程怎么算"}, thread_config("t-trace-broken", trace_id=new_trace_id())
    )
    assert result["answer"]


async def test_no_trace_id_writes_nothing(rows: list[dict[str, Any]]) -> None:
    """没接观测的调用（脚本、老用例）不应写出半条轨迹。"""

    graph = make_graph(recorder=collect(rows))
    await graph.ainvoke({"task": "理赔流程怎么算"}, thread_config("t-trace-none"))

    assert rows == []
