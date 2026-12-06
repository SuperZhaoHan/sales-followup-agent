"""把图、持久化、业务库装成一个「可以直接被接口调用」的运行时。

为什么单独一层：``create_app`` 只该决定「启动顺序」，不该知道图依赖长什么样。
图依赖（查档/检索/提交）在真实环境里是三件不同的事，这里统一适配。
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import structlog
from psycopg import AsyncConnection

from app.agent.budget import TaskBudget
from app.agent.confirm import ConfirmOutcome, confirm_task
from app.agent.context_budget import ContextBudget
from app.agent.customer_match import resolve_customer
from app.agent.graph import GraphDeps, build_graph, new_trace_id, thread_config
from app.agent.knowledge_answer import answer_plain, answer_with_knowledge
from app.agent.memory import (
    MemorySlots,
    SessionMemory,
    history_for_prompt,
    render_memory_block,
)
from app.agent.persistence import ThreadIndex, last_node_from_state, open_checkpointer
from app.agent.tasks import make_order_committer
from app.core.errors import BusinessRuleError
from app.llm.base import LLMMessage, LLMRequest
from app.llm.gateway import LLMGateway
from app.retrieval.retriever import Retriever
from app.risk.models import RiskSubject
from app.store.customer_store import CustomerStore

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
    # 这次请求的轨迹号。对外返回它是为了让「答了些什么」能对上「内部走了哪几步」
    trace_id: str = ""
    question: str | None = None
    advice: str | None = None
    # 出单成功给保单号（po-），撤销成功给待办号（tk-）；两者互斥
    order_id: str | None = None
    task_id: str | None = None
    stage: str | None = None
    intent: str | None = None


@dataclass(frozen=True, slots=True)
class AskOutcome:
    """读路径的产出。与 ``StartOutcome`` 分开：一个是「答完」，一个是「等到人」。"""

    status: str
    thread_id: str
    text: str
    trace_id: str = ""
    # None = 这一轮根本没检索（闲聊）；() = 检索了但一条没召回
    retrieved: tuple[dict[str, Any], ...] | None = None
    traceable: float | None = None
    refused: bool = False
    llm_called: bool = False
    model: str = ""
    provider: str = "internal"
    stop_reason: str = ""
    usage_input: int = 0
    usage_output: int = 0
    usage_cost: float = 0.0
    # 这条轨迹已经落库的累计花费：单任务预算的「已花金额」对外如实返回
    spent_usd: float = 0.0


@dataclass(slots=True)
class AgentRuntime:
    """接口层只碰这几样：``start``、``confirm``、``ttl_seconds``、``saver_kind``。"""

    graph: Any
    store: CustomerStore
    ttl_seconds: int
    saver_kind: str
    memory: SessionMemory | None = None
    # 挂起线程的索引：重启后「还有哪些确认框没点」靠它回答
    index: ThreadIndex | None = None
    _closer: Callable[[], Awaitable[None]] | None = field(default=None, repr=False)

    async def start(
        self,
        thread_id: str,
        task: str,
        customer_name: str | None = None,
        subject: RiskSubject | None = None,
    ) -> StartOutcome:
        """从起点跑一次图。**这是内部方法，不对外开路由**。

        和 ``confirm`` 的关系：``start`` 负责跑到暂停点，``confirm`` 负责从暂停点继续。
        两者共用同一个 ``thread_id``——前端拿着它就能把两次请求接成一条会话。
        """
        payload: dict[str, Any] = {"task": task}
        if customer_name:
            payload["customer_name"] = customer_name
        trace_id = new_trace_id()
        result = await self.graph.ainvoke(
            payload, thread_config(thread_id, subject=subject, trace_id=trace_id)
        )
        # 暂停信息只在 snapshot 上：values 里不会有 await_confirm 还没 return 的字段
        snapshot = await self.graph.aget_state(thread_config(thread_id))
        if snapshot.interrupts:
            value = snapshot.interrupts[0].value
            values = snapshot.values or {}
            await self._remember(
                thread_id,
                customer_name=customer_name or str(values.get("customer_name", "")),
                status="awaiting_confirm",
                last_node="await_confirm",
            )
            return StartOutcome(
                status="awaiting_confirm",
                thread_id=thread_id,
                trace_id=trace_id,
                question=str(value.get("question", "")),
                advice=str(value.get("advice", "")),
                stage=values.get("stage"),
                intent=values.get("intent"),
            )
        values = dict(result or {})
        await self._remember(
            thread_id,
            customer_name=customer_name or str(values.get("customer_name", "")),
            status=str(values.get("stage") or "completed"),
            last_node=last_node_from_state(values) or "commit_order",
        )
        return StartOutcome(
            status="completed",
            thread_id=thread_id,
            trace_id=trace_id,
            order_id=values.get("order_id"),
            task_id=values.get("target_task_id") if values.get("order_id") is None else None,
            stage=values.get("stage"),
            intent=values.get("intent"),
        )

    async def ask(
        self, thread_id: str, question: str, subject: RiskSubject | None = None
    ) -> AskOutcome:
        """读路径的唯一入口：跑图到 END，把答案原样交回去。

        读请求也会写一条 checkpoint（这是「一个循环」的代价），换来的是：
        读和写共用一条轨迹、同一份 thread_id、同一套留痕。
        """
        trace_id = new_trace_id()
        history, memory_text = await self._load_memory(thread_id)
        config = thread_config(thread_id, subject=subject, trace_id=trace_id)
        configurable = config.setdefault("configurable", {})
        configurable["history"] = history
        configurable["memory"] = memory_text
        payload: dict[str, Any] = {"task": question}
        # 读路径也要认人：「张伟的保单什么时候到期」不认人，就去不了查档节点。
        # 与写路径同一把尺子：全名优先，其次「姓 + 称谓」（姓必须唯一）——
        # 「张总」读得到写不到，是不该存在的差异。
        names = await asyncio.to_thread(self.store.list_contact_names)
        matched = resolve_customer(question, names)
        if matched:
            payload["customer_name"] = matched
        result = await self.graph.ainvoke(payload, config)
        values = dict(result or {})
        return AskOutcome(
            status="completed",
            thread_id=thread_id,
            trace_id=trace_id,
            text=str(values.get("answer", "")),
            retrieved=(
                tuple(values.get("retrieved") or ()) if values.get("retrieval_ran", False) else None
            ),
            traceable=values.get("traceable"),
            refused=bool(values.get("refused", False)),
            llm_called=bool(values.get("llm_called", False)),
            model=str(values.get("model", "")),
            provider=str(values.get("provider", "internal")),
            stop_reason=str(values.get("stop_reason", "")),
            usage_input=int(values.get("usage_input", 0)),
            usage_output=int(values.get("usage_output", 0)),
            usage_cost=float(values.get("usage_cost", 0.0)),
            spent_usd=await self._spent(trace_id),
        )

    async def _spent(self, trace_id: str) -> float:
        """这条轨迹已落库的累计花费。读不到就返回 0，不让统计拖垮回答。"""

        try:
            rows = await asyncio.to_thread(self.store.runs_for, trace_id)
        except Exception:  # noqa: BLE001 - 记账是旁路，失败不该影响这一轮
            return 0.0
        return sum(float(run.cost_usd) for run in rows)

    async def _load_memory(self, thread_id: str) -> tuple[tuple[LLMMessage, ...], str]:
        """读历史 → 该压就压 → 返回「最近 N 轮原文 + 记忆块」。

        压缩失败只会少一点上下文，不会让这一轮答不出来：``maybe_compress`` 内部已兜底。
        """
        if self.memory is None:
            return (), ""
        messages = await asyncio.to_thread(self.store.list_messages, thread_id)
        slots = await self.memory.maybe_compress(thread_id, messages)
        recent = history_for_prompt(messages, slots, max_turns=self.memory.max_turns)
        history = tuple(
            LLMMessage(
                role="user" if message.role == "user" else "assistant", content=message.content
            )
            for message in recent
            if message.role in ("user", "assistant")
        )
        return history, render_memory_block(slots)

    async def confirm(self, thread_id: str, approved: bool) -> ConfirmOutcome:
        outcome = await confirm_task(
            self.graph,
            self.store,
            thread_id,
            approved,
            ttl_seconds=self.ttl_seconds,
            trace_id=new_trace_id(),
        )
        if outcome.http_status == 200:
            await self._remember(
                thread_id,
                customer_name=await self._customer_of(thread_id),
                status=outcome.status,
                last_node="commit_order" if outcome.status == "confirmed" else "await_confirm",
                ttl_seconds=None,
            )
        return outcome

    async def pending(self, *, limit: int = 20) -> list[dict[str, Any]]:
        """「还没点的确认框」列表。数据来自索引表，读一次就返回。"""
        if self.index is None:
            return []
        return await self.index.list_pending(limit=limit)

    async def pending_detail(self, thread_id: str) -> dict[str, Any] | None:
        """单条挂起线程：确认框要显示的文案来自 checkpoint 里的 interrupt 载荷。

        返回 ``None`` 表示「这条线程现在没在等人」——可能是已经确认、也可能是过期被清。
        """
        snapshot = await self.graph.aget_state(thread_config(thread_id))
        if not snapshot.interrupts:
            return None
        value = snapshot.interrupts[0].value or {}
        values = snapshot.values or {}
        created_at = getattr(snapshot, "created_at", None)
        expires_at = None
        expires_in: float | None = None
        if created_at is not None:
            paused_at = datetime.fromisoformat(str(created_at))
            expires_at = paused_at + timedelta(seconds=self.ttl_seconds)
            expires_in = (expires_at - datetime.now(UTC)).total_seconds()
        return {
            "thread_id": thread_id,
            "question": str(value.get("question", "")),
            "advice": str(value.get("advice", "")),
            "customer_name": str(values.get("customer_name", "")),
            "stage": values.get("stage"),
            "intent": values.get("intent"),
            "last_node": "await_confirm",
            "expires_at": expires_at,
            "expires_in_seconds": expires_in,
        }

    async def _remember(
        self,
        thread_id: str,
        *,
        customer_name: str,
        status: str,
        last_node: str,
        ttl_seconds: int | None | Literal[False] = False,
    ) -> None:
        """写索引。索引是旁路：写失败只记日志，不能让已经跑完的一轮变成 500。"""

        if self.index is None:
            return
        try:
            await self.index.remember(
                thread_id,
                status=status,
                last_node=last_node,
                customer_name=customer_name,
                ttl_seconds=self.ttl_seconds if ttl_seconds is False else ttl_seconds,
            )
        except Exception:  # noqa: BLE001 - 索引坏了不影响业务结论
            logger.exception("agent_thread_index_failed", thread_id=thread_id)

    async def _customer_of(self, thread_id: str) -> str:
        """确认阶段不带客户名，从 checkpoint 的 values 里取回来。"""

        try:
            snapshot = await self.graph.aget_state(thread_config(thread_id))
        except Exception:  # noqa: BLE001 - 取不到就留空，索引不该拦住确认
            return ""
        return str((snapshot.values or {}).get("customer_name", ""))

    async def aclose(self) -> None:
        if self._closer is not None:
            await self._closer()
            self._closer = None


def customer_text(contact: Any, assets: Any = (), tasks: Any = ()) -> str:
    """查档输出：联系人 + 待办 + 持有资产。

    三段都是销售打开客户先看的：今天要做什么（待办）、手上有什么（保单）、人是谁。
    到期日在这里、不在知识库——少了这段，问「保单到期」只能拒答。
    """

    last = contact.last_interaction_at or "无记录"
    lines = [f"{contact.name}｜顾问 {contact.advisor}｜最近互动 {last}"]
    if not tasks:
        lines.append("待办：无")
    else:
        lines.append(f"待办 {len(tasks)} 条：")
        for task in tasks:
            lines.append(f"- {task.title}｜截止 {task.due_at or '未定'}｜{task.status}")
    for asset in assets:
        lines.append(
            f"- {asset.product}｜{asset.status}｜到期 {asset.expires_at}"
            f"｜年缴 {asset.premium_cents / 100:.0f} 元"
        )
    return "\n".join(lines)


async def build_agent_runtime(
    *,
    store: CustomerStore,
    retriever: Retriever,
    gateway: LLMGateway,
    checkpoint_dsn: str | None,
    ttl_seconds: int,
    model: str,
    max_tokens: int,
    min_score: float = 0.0,
    intents: dict[str, tuple[str, ...]] | None = None,
    max_history_turns: int = 5,
    max_steps: int = 6,
    max_cost_usd_per_task: float | None = None,
    assumed_call_cost_usd: float = 0.0002,
    context_budget: ContextBudget | None = None,
) -> AgentRuntime:
    """装配运行时。

    checkpoint 存哪：``checkpoint_dsn`` 为空就**跟随业务库**（同一个 DSN、另一套表）。
    单独配一个库没有额外收益，反而多一处要备份的东西；而「默认内存」的代价是
    重启后所有确认框凭空消失，所以内存 saver 只能由调用方显式点名 ``":memory:"``。
    """

    closer: Callable[[], Awaitable[None]] | None = None
    saver_kind = "memory"
    saver: Any
    index: ThreadIndex | None = None

    effective_dsn = checkpoint_dsn if checkpoint_dsn is not None else store.dsn
    if effective_dsn and effective_dsn != ":memory:":
        pg_saver, pool = await open_checkpointer(effective_dsn, max_size=CHECKPOINT_MAX_ROWS)
        saver = pg_saver
        saver_kind = "postgres"
        # 索引单独一条连接：它只写几行小记录，不该和 checkpoint 抢同一个池
        index_conn = await AsyncConnection.connect(effective_dsn, autocommit=True)
        index = ThreadIndex(index_conn)
        await index.ensure_schema()

        async def _close_all() -> None:
            await index_conn.close()
            await pool.close()

        closer = _close_all
    else:
        # 显式选内存：只给测试和本地一次性脚本用，重启即丢。
        from langgraph.checkpoint.memory import InMemorySaver

        saver = InMemorySaver()
        logger.warning("agent_checkpointer_memory", hint="checkpoint_dsn=':memory:'，重启会丢线程")

    async def lookup_customer(name: str) -> str:
        contact = await asyncio.to_thread(store.find_contact, name)
        if contact is None:
            return f"未查到客户：{name}"
        assets = await asyncio.to_thread(store.list_assets, contact.id)
        tasks = await asyncio.to_thread(store.list_tasks, contact.name)
        return customer_text(contact, assets, tasks)

    async def retrieve_knowledge(query: str) -> str:
        hits = await asyncio.to_thread(retriever.search, query, top_k=3, min_score=min_score)
        if not hits:
            return "无相关条款"
        return "\n".join(
            f"[K{index}] {hit.chunk.title}：{hit.chunk.text}" for index, hit in enumerate(hits, 1)
        )

    async def answer_question(
        question: str,
        *,
        use_knowledge: bool,
        subject: RiskSubject,
        history: tuple[LLMMessage, ...] = (),
        memory: str = "",
        customer: str = "",
    ) -> Any:
        """读路径的全部业务决定都在这里：查不查、查不到说什么、引用怎么校验。"""
        if not use_knowledge:
            return await answer_plain(
                question=question,
                gateway=gateway,
                subject=subject,
                model=model,
                max_tokens=max_tokens,
                history=history,
                memory=memory,
            )
        return await answer_with_knowledge(
            question=question,
            retriever=retriever,
            gateway=gateway,
            subject=subject,
            model=model,
            max_tokens=max_tokens,
            min_score=min_score,
            tenant_id=subject.tenant_id or "default",
            history=history,
            memory=memory,
            budget=context_budget,
            customer=customer,
        )

    async def summarize_history(
        messages: tuple[Any, ...], previous: MemorySlots
    ) -> tuple[str, int, int]:
        """把旧对话压成槽位 JSON。**只输出 JSON**：解析失败会退回规则抽取。"""
        transcript = "\n".join(
            f"{'客户' if message.role == 'user' else '助手'}：{message.content}"
            for message in messages
        )
        prompt = (
            "把下面这段销售对话压成结构化槽位，只输出 JSON：\n"
            '{"customer": "", "policies": [], "budget": "", "objections": [], '
            '"decisions": [], "next_step": ""}\n'
            "规则：只保留对话里明确出现过的事实，不推断、不补全；"
            "对话里出现过的日期、金额、比例必须原样保留（含年份）；"
            "policies 每项写成「产品（状态，到期日）」，状态与到期日不知道就省略；"
            "decisions 每条写成「动作：原因」——只写「已拒绝」等于把原因丢了；"
            "next_step 写接下来要做什么，多个要点用分号隔开；"
            "没提到的字段留空字符串或空数组。\n\n"
            f"已知槽位（可延续）：{previous.to_json()}\n\n对话：\n{transcript}"
        )
        request = LLMRequest(
            messages=(LLMMessage(role="user", content=prompt),),
            model=model,
            max_tokens=400,
            temperature=0.0,
            system="你是会话压缩器，只输出紧凑 JSON，不要解释。",
        )
        response = await gateway.complete(request, RiskSubject(subject_id="memory-compressor"))
        return response.text, response.usage.input_tokens, response.usage.output_tokens

    async def find_task(customer_name: str) -> str | None:
        task = await asyncio.to_thread(store.find_open_task, customer_name)
        return task.id if task is not None else None

    async def delete_task(task_id: str) -> None:
        # 逻辑删除在存储层；这里只负责"把删除这件事执行掉"，不判断该不该删
        task = await asyncio.to_thread(store.close_task, task_id)
        if task is None:
            logger.info("agent_delete_skipped", task_id=task_id, reason="已删除或不存在")

    async def propose_order(customer_name: str) -> Mapping[str, Any]:
        """出单草稿：拿客户手上最快到期的那张保单，按同产品同保费续一年。

        为什么不让模型编「产品/保费」：写操作要能复核，而且要能重放。
        从库里已有的保单推，是唯一「同一句话说两次、算出同一张单」的做法；
        真业务里这里会换成报价引擎，接口形状不用变。
        """

        contact = await asyncio.to_thread(store.find_contact, customer_name)
        if contact is None:
            raise BusinessRuleError(
                "查不到客户，不能出单",
                details={"customer_name": customer_name, "code": "NO_SUCH_CUSTOMER"},
            )
        assets = await asyncio.to_thread(store.list_assets, contact.id)
        if not assets:
            raise BusinessRuleError(
                "该客户名下没有可续保的保单",
                details={"customer_name": customer_name, "code": "NO_ASSET_TO_RENEW"},
            )
        # 优先续「待续保」的那张，其次按到期日最早；已失效的排在最后
        source = sorted(
            assets,
            key=lambda item: (0 if item.status == "待续保" else 1, item.expires_at or "9999"),
        )[0]
        return {
            "product": source.product,
            "premium_cents": source.premium_cents,
            "expires_at": _one_year_after(source.expires_at),
            "status": "待生效",
            "basis": (
                f"续保 {source.id}（{source.product}，原到期 {source.expires_at or '无记录'}）"
            ),
            "source_asset_id": source.id,
        }

    async def budget_usage(trace_id: str) -> tuple[int, float]:
        """「本轨迹已走几步、已花多少」——预算刹车只认这两个已发生的事实。"""

        rows = await asyncio.to_thread(store.runs_for, trace_id)
        return len(rows), sum(float(run.cost_usd) for run in rows)

    deps = GraphDeps(
        lookup_customer=lookup_customer,
        retrieve_knowledge=retrieve_knowledge,
        commit_order=make_order_committer(store),
        propose_order=propose_order,
        find_task=find_task,
        delete_task=delete_task,
        answer_question=answer_question,
        intents=intents,
        budget_usage=budget_usage,
        task_budget=TaskBudget(
            max_steps=max_steps,
            max_cost_usd=max_cost_usd_per_task,
            assumed_call_cost_usd=assumed_call_cost_usd,
        ),
    )
    names = await asyncio.to_thread(store.list_contact_names)
    memory = SessionMemory(
        store=store,
        max_turns=max_history_turns,
        summarizer=summarize_history,
        names=names,
    )
    return AgentRuntime(
        graph=build_graph(deps, checkpointer=saver, recorder=store.record_run),
        store=store,
        ttl_seconds=ttl_seconds,
        saver_kind=saver_kind,
        memory=memory,
        index=index,
        _closer=closer,
    )


def _one_year_after(iso_date: str) -> str:
    """到期日 + 1 年；解析不了就按今天 + 365 天，绝不让出单因为脏数据卡住。"""

    try:
        base = datetime.fromisoformat(iso_date).date()
    except (TypeError, ValueError):
        base = datetime.now(UTC).date()
        return (base + timedelta(days=365)).isoformat()
    try:
        return base.replace(year=base.year + 1).isoformat()
    except ValueError:
        # 2 月 29 日加一年落到非闰年：退一天，保日期合法
        return (base + timedelta(days=365)).isoformat()
