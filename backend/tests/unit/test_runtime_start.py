"""图的「发起」：从起点跑到暂停点，再由 confirm 接着写。

这是本轮最关键的一条可失败用例：如果 ``start`` 只是换了名字的空壳，
下面第一条断言（跑完仍是 0 次写库）就会在"提前写库"的实现上挂掉。
"""

from __future__ import annotations

from collections.abc import Mapping

from langgraph.checkpoint.memory import InMemorySaver

from app.agent.graph import GraphDeps, build_graph
from app.agent.knowledge_answer import KnowledgeAnswer
from app.agent.runtime import AgentRuntime
from app.store.customer_store import CustomerStore

TASK_CREATE = "帮张伟出一单续保"
# 这份词表与 insurance pack 同义：单测不读 pack 文件，就不该依赖 pack 的现状
INTENTS = {"create_order": ("出一单", "续保保单"), "delete_task": ("删了",)}
TASK_CHITCHAT = "你好，今天天气不错"


class RecordingDeps:
    def __init__(self) -> None:
        self.commits: list[Mapping[str, str]] = []

    async def lookup_customer(self, name: str) -> str:
        return "张伟，保单 2026-12-05 到期，状态 in_grace"

    async def retrieve_knowledge(self, query: str) -> str:
        return "续保核保期 15 天"

    async def answer_question(
        self,
        question: str,
        *,
        use_knowledge: bool,
        subject: object,
        history: object = (),
        memory: str = "",
        customer: str = "",
    ) -> KnowledgeAnswer:
        return KnowledgeAnswer(
            text="闲聊答复",
            hits=(),
            citations=(),
            traceable=None,
            refused=False,
            llm_called=False,
            dropped_labels=(),
        )

    async def propose_order(self, customer_name: str) -> dict[str, object]:
        return {
            "product": "平安福终身重疾险",
            "premium_cents": 1280000,
            "expires_at": "2027-03-01",
            "status": "待生效",
            "basis": "沿用待续保保单 a-2001，到期日 +1 年",
        }

    async def commit_order(self, payload: Mapping[str, str]) -> str:
        self.commits.append(dict(payload))
        return f"po-{len(self.commits)}"

    def deps(self) -> GraphDeps:
        return GraphDeps(
            lookup_customer=self.lookup_customer,
            retrieve_knowledge=self.retrieve_knowledge,
            commit_order=self.commit_order,
            propose_order=self.propose_order,
            answer_question=self.answer_question,
            intents=INTENTS,
        )


def make_runtime(recorder: RecordingDeps, store: CustomerStore) -> AgentRuntime:
    return AgentRuntime(
        graph=build_graph(recorder.deps(), checkpointer=InMemorySaver()),
        store=store,
        ttl_seconds=300,
        saver_kind="memory",
    )


async def test_start_stops_at_confirm_without_writing(store: CustomerStore) -> None:
    recorder = RecordingDeps()
    runtime = make_runtime(recorder, store)

    outcome = await runtime.start("t-31a", TASK_CREATE, "张伟")

    assert outcome.status == "awaiting_confirm"
    assert outcome.thread_id == "t-31a"
    assert "确认生成保单" in (outcome.question or "")
    assert "张伟" in (outcome.question or "")
    assert recorder.commits == [], "停下来的意思是：还没写库"


async def test_confirm_after_start_commits_once(store: CustomerStore) -> None:
    recorder = RecordingDeps()
    runtime = make_runtime(recorder, store)
    await runtime.start("t-31b", TASK_CREATE, "张伟")

    result = await runtime.confirm("t-31b", True)

    assert result.status == "confirmed"
    assert len(recorder.commits) == 1
    assert recorder.commits[0]["customer_name"] == "张伟"
    assert result.order_id == "po-1"


async def test_chitchat_start_completes_without_confirm(store: CustomerStore) -> None:
    """闲聊不该弹确认框：跑完即结束，不能停在 interrupt 上等一个没人要的点击。"""

    recorder = RecordingDeps()
    runtime = make_runtime(recorder, store)

    outcome = await runtime.start("t-31c", TASK_CHITCHAT)

    assert outcome.status == "completed"
    assert outcome.question is None
    assert recorder.commits == []
