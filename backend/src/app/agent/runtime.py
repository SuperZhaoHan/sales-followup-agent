"""把图、持久化、业务库装成一个「可以直接被接口调用」的运行时。

为什么单独一层：``create_app`` 只该决定「启动顺序」，不该知道图依赖长什么样。
图依赖（查档/检索/提交）在真实环境里是三件不同的事，这里统一适配。
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal

import structlog

from app.agent.confirm import ConfirmOutcome, confirm_task
from app.agent.graph import GraphDeps, build_graph, thread_config
from app.agent.persistence import open_checkpointer
from app.agent.tasks import make_committer
from app.retrieval.retriever import Retriever
from app.store.sqlite_store import CustomerStore

logger = structlog.get_logger(__name__)

CHECKPOINT_MAX_ROWS = 3


StartStatus = Literal["awaiting_confirm", "completed"]


@dataclass(frozen=True, slots=True)
class StartOutcome:
    """一次「从起点跑到停」的结果。

    ``awaiting_confirm`` = 停在确认框上等人；``completed`` = 跑完了（含闲聊直接结束）。
    ``question`` 直接来自 ``interrupt`` 载荷，前端照着弹框，不用自己拼文案。
    """

    status: StartStatus
    thread_id: str
    question: str | None = None
    advice: str | None = None
    task_id: str | None = None
    stage: str | None = None
    intent: str | None = None


@dataclass(slots=True)
class AgentRuntime:
    """接口层只碰这几样：``start``、``confirm``、``ttl_seconds``、``saver_kind``。"""

    graph: Any
    store: CustomerStore
    ttl_seconds: int
    saver_kind: str
    _closer: Callable[[], Awaitable[None]] | None = field(default=None, repr=False)

    async def start(
        self, thread_id: str, task: str, customer_name: str | None = None
    ) -> StartOutcome:
        """从起点跑一次图。**这是内部方法，不对外开路由**。

        和 ``confirm`` 的关系：``start`` 负责跑到暂停点，``confirm`` 负责从暂停点继续。
        两者共用同一个 ``thread_id``——前端拿着它就能把两次请求接成一条会话。
        """
        payload: dict[str, Any] = {"task": task}
        if customer_name:
            payload["customer_name"] = customer_name
        result = await self.graph.ainvoke(payload, thread_config(thread_id))
        # 暂停信息只在 snapshot 上：values 里不会有 await_confirm 还没 return 的字段
        snapshot = await self.graph.aget_state(thread_config(thread_id))
        if snapshot.interrupts:
            value = snapshot.interrupts[0].value
            values = snapshot.values or {}
            return StartOutcome(
                status="awaiting_confirm",
                thread_id=thread_id,
                question=str(value.get("question", "")),
                advice=str(value.get("advice", "")),
                stage=values.get("stage"),
                intent=values.get("intent"),
            )
        values = dict(result or {})
        return StartOutcome(
            status="completed",
            thread_id=thread_id,
            task_id=values.get("task_id"),
            stage=values.get("stage"),
            intent=values.get("intent"),
        )

    async def confirm(self, thread_id: str, approved: bool) -> ConfirmOutcome:
        return await confirm_task(
            self.graph,
            self.store,
            thread_id,
            approved,
            ttl_seconds=self.ttl_seconds,
        )

    async def aclose(self) -> None:
        if self._closer is not None:
            await self._closer()
            self._closer = None


def _customer_text(contact: Any) -> str:
    return (
        f"{contact.name}｜顾问 {contact.advisor}｜"
        f"最近互动 {contact.last_interaction_at or '无记录'}"
    )


async def build_agent_runtime(
    *,
    store: CustomerStore,
    retriever: Retriever,
    checkpoint_dsn: str | None,
    ttl_seconds: int,
    min_score: float = 0.0,
    intents: dict[str, tuple[str, ...]] | None = None,
) -> AgentRuntime:
    """装配运行时。``checkpoint_dsn`` 为空时退回内存 saver，并在日志里明说。"""

    closer: Callable[[], Awaitable[None]] | None = None
    saver_kind = "memory"
    saver: Any

    if checkpoint_dsn:
        pg_saver, pool = await open_checkpointer(checkpoint_dsn, max_size=CHECKPOINT_MAX_ROWS)
        saver = pg_saver
        closer = pool.close
        saver_kind = "postgres"
    else:
        # [TUTOR-WHY] 内存 saver 只适合本地/CI：进程一重启，所有待确认线程就消失了。
        # 这不是「简化版」，是「另一种故障边界」，必须在启动日志里说清楚。
        from langgraph.checkpoint.memory import InMemorySaver

        saver = InMemorySaver()
        logger.warning(
            "agent_checkpointer_memory", hint="未配置 agent.checkpoint_dsn，重启会丢线程"
        )

    async def lookup_customer(name: str) -> str:
        contact = await asyncio.to_thread(store.find_contact, name)
        if contact is None:
            return f"未查到客户：{name}"
        return _customer_text(contact)

    async def retrieve_knowledge(query: str) -> str:
        hits = await asyncio.to_thread(retriever.search, query, top_k=3, min_score=min_score)
        if not hits:
            return "无相关条款"
        return "\n".join(
            f"[K{index}] {hit.chunk.title}：{hit.chunk.text}" for index, hit in enumerate(hits, 1)
        )

    async def find_task(customer_name: str) -> str | None:
        task = await asyncio.to_thread(store.find_open_task, customer_name)
        return task.id if task is not None else None

    async def delete_task(task_id: str) -> None:
        # 逻辑删除在存储层；这里只负责"把删除这件事执行掉"，不判断该不该删
        task = await asyncio.to_thread(store.close_task, task_id)
        if task is None:
            logger.info("agent_delete_skipped", task_id=task_id, reason="已删除或不存在")

    deps = GraphDeps(
        lookup_customer=lookup_customer,
        retrieve_knowledge=retrieve_knowledge,
        commit_task=make_committer(store),
        find_task=find_task,
        delete_task=delete_task,
        intents=intents,
    )
    return AgentRuntime(
        graph=build_graph(deps, checkpointer=saver),
        store=store,
        ttl_seconds=ttl_seconds,
        saver_kind=saver_kind,
        _closer=closer,
    )
