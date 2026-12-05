"""2.1 状态图：把「while True 里各模块自己决定下一步」换成显式节点 + 条件边。

为什么现在做：从 2.2 起，每一条能力都要求「可停、可重入、可恢复」——
人工确认要能停在半路等人，进程崩了要能从断点接着跑。
隐式循环做不到「停在第几步」，只有显式状态机做得到。

六节点主线：

    classify_intent → fetch_customer → retrieve_knowledge → draft_advice
                   ↘（闲聊/没给客户名）              ↓
                                              await_confirm → commit_order

这一节只搭骨架：依赖全是注入的 callable，不调模型、不碰网络，
所以「同输入两次节点序列一致」可以在毫秒级断言。
"""

from __future__ import annotations

import asyncio
import inspect
import operator
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Annotated, Any, TypedDict
from uuid import uuid4

import structlog
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.errors import GraphInterrupt
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from app.agent.budget import TaskBudget, budget_message, stop_reason
from app.agent.intent import classify_intent
from app.agent.knowledge_answer import KnowledgeAnswer
from app.agent.state import Intent, TaskStage
from app.core.errors import BusinessRuleError, InternalError
from app.llm.base import LLMUsage
from app.risk.models import RiskSubject

logger = structlog.get_logger(__name__)


class GraphState(TypedDict, total=False):
    """图里流动的状态。``total=False`` 表示每个键都可以暂时缺席。

    ``task`` 是唯一的必填输入；其余都由节点逐步填上——这就是「状态随流程长出来」。
    """

    task: str
    customer_name: str
    intent: str
    stage: str
    customer: str
    knowledge: str
    advice: str
    order_title: str
    # 出单草稿：由 propose_order 从客户已有保单推出来，确认前后是同一组参数
    order_product: str
    order_premium_cents: int
    order_expires_at: str
    order_status: str
    order_basis: str
    target_task_id: str
    confirmed: bool
    order_id: str
    # 读路径的产出：故意只放基本类型，dataclass 进 state 会在存档时炸
    answer: str
    retrieval_ran: bool
    retrieved: list[dict[str, Any]]
    traceable: float | None
    refused: bool
    llm_called: bool
    model: str
    provider: str
    stop_reason: str
    usage_input: int
    usage_output: int
    usage_cost: float
    trace: Annotated[list[str], operator.add]


@dataclass(frozen=True)
class GraphDeps:
    """图的三个外部依赖。全都是 async callable，测试里换成记账用的假函数即可。

    为什么不在节点里直接 import 工具：节点一旦自己去拿依赖，
    「只跑图不连库」这件事就做不到，测试会退化成集成测试。
    """

    lookup_customer: Callable[[str], Awaitable[str]]
    retrieve_knowledge: Callable[[str], Awaitable[str]]
    # 出单：先把草稿算出来给人看，确认后按同一组参数落库
    commit_order: Callable[[Mapping[str, str]], Awaitable[str]]
    propose_order: Callable[[str], Awaitable[Mapping[str, Any]]] | None = None
    # 走到删除路径时直接报 InternalError，而不是悄悄什么都不做。
    find_task: Callable[[str], Awaitable[str | None]] | None = None
    delete_task: Callable[[str], Awaitable[None]] | None = None
    # 读路径的「回答」也是依赖：图不认识模型，只认识这个 callable
    answer_question: Callable[..., Awaitable[KnowledgeAnswer]] | None = None
    intents: Mapping[str, tuple[str, ...]] | None = None
    # 单任务刹车：读「本轨迹已落几行、已花多少」，决定要不要开这一次模型调用
    budget_usage: Callable[[str], Awaitable[tuple[int, float]]] | None = None
    task_budget: TaskBudget | None = None


NODE_NAMES: tuple[str, ...] = (
    "classify_intent",
    "fetch_customer",
    "retrieve_knowledge",
    "answer",
    "draft_advice",
    "await_confirm",
    "commit_order",
)

# 只有这两个意图会改数据：判据是「有没有副作用」，不是「句子像不像问句」
WRITE_INTENTS: tuple[str, ...] = (Intent.CREATE_ORDER.value, Intent.DELETE_TASK.value)

# 节点之间传「这次请求是谁发的、叫哪条轨迹」，都走 configurable，不进 state。
# 理由：它们是请求上下文，存档下来既没用又会让 checkpoint 变胖。
RunRecorder = Callable[..., Any]
ToolName = str | Callable[[GraphState], str | None] | None


def new_trace_id() -> str:
    """一次请求的身份证。与 ``tk-``（业务待办）刻意分开命名，避免两种「任务号」串味。"""

    return "tr-" + uuid4().hex[:12]


def thread_config(
    thread_id: str, *, subject: RiskSubject | None = None, trace_id: str | None = None
) -> dict[str, Any]:
    """LangGraph 的「会话钥匙」。同一个 thread_id + 同一个 saver 才能续上状态。

    ``subject`` 是「这次请求是谁发的」、``trace_id`` 是「这次请求叫什么」，
    两者都挂进 configurable 而不是 state：请求上下文不该被存档、也不该影响节点路由。

    两个参数都强制关键字传：位置传错时（把 subject 当 trace_id）不会报错，
    只会静默地不记账——这种错最难发现。
    """

    configurable: dict[str, Any] = {"thread_id": thread_id}
    if subject is not None:
        configurable["subject"] = subject
    if trace_id is not None:
        configurable["trace_id"] = trace_id
    return {"configurable": configurable}


def _usage_of(state: Mapping[str, Any]) -> tuple[int, float]:
    """从状态里读「到目前为止花了多少」。返回值是累计量，节点行要的是增量。"""

    tokens = int(state.get("usage_input", 0)) + int(state.get("usage_output", 0))
    return tokens, float(state.get("usage_cost", 0.0))


def _traced_node(
    name: str,
    fn: Callable[..., Awaitable[dict[str, Any]]],
    *,
    tool: ToolName,
    recorder: RunRecorder | None,
) -> Callable[..., Awaitable[dict[str, Any]]]:
    """给节点套一层计时与记账，节点本身一行不改。

    为什么在这里包、不在每个节点里各写一遍：记账是横切关注点（cross-cutting），
    写进业务节点之后，加一个节点就会漏记一次。包在 ``add_node`` 这一处，漏不掉。

    三个必须成立的性质：
    - **增量而不是累计**：进出各读一次 usage，差值是这一节点花的；直接记累计会重复求和。
    - **失败也留一行**：异常时照样写 ``status=error``，否则「失败任务一步都没走」
      在统计里会和「任务不存在」长得一样，成功率的分母就错了。
    - **记账失败不拖垮对话**：写库挂了只告警，用户照常拿到回答。
    """

    takes_config = len(inspect.signature(fn).parameters) > 1

    # 注解必须是 ``RunnableConfig``（不带 ``| None``）：LangGraph 按注解判断
    # 「要不要把 config 传给这个节点」，写成 Optional 它会认为不要，于是 trace_id 永远拿不到。
    async def traced(state: GraphState, config: RunnableConfig) -> dict[str, Any]:
        configurable: Mapping[str, Any] = dict((config or {}).get("configurable") or {})
        trace_id = str(configurable.get("trace_id") or "")
        thread_id = str(configurable.get("thread_id") or "")
        subject = configurable.get("subject")
        tenant_id = getattr(subject, "tenant_id", None) if subject is not None else None

        before_tokens, before_cost = _usage_of(state)
        started = time.perf_counter()
        out: dict[str, Any] | None = None
        status = "ok"
        try:
            out = await (fn(state, config) if takes_config else fn(state))
            return out
        except GraphInterrupt:
            # 暂停是正常流程（await_confirm 就该停在这），不是失败；标成 error 会让
            # 成功率统计把「等人确认」算成「跑挂了」。
            raise
        except BaseException:
            status = "error"
            raise
        finally:
            # trace 为空 = 这条链路没接观测（老测试、脚本），直接不写，别造半条轨迹
            if trace_id and recorder is not None:
                merged: Mapping[str, Any] = {**state, **(out or {})}
                after_tokens, after_cost = _usage_of(merged)
                tool_name = tool(state) if callable(tool) else tool
                try:
                    await asyncio.to_thread(
                        recorder,
                        trace_id=trace_id,
                        thread_id=thread_id,
                        node=name,
                        tool=tool_name,
                        # 只有真正落库/删库的步骤才有单据号：起草轮还没有。
                        # 出单是 po-、撤销是 tk-，两者都进这一列（列名沿用历史）。
                        task_id=merged.get("order_id") or merged.get("target_task_id"),
                        tokens=max(after_tokens - before_tokens, 0),
                        cost_usd=max(after_cost - before_cost, 0.0),
                        duration_ms=(time.perf_counter() - started) * 1000,
                        status=status,
                        tenant_id=tenant_id,
                    )
                except Exception as exc:  # noqa: BLE001 - 记账失败不能变成请求失败
                    logger.warning("agent_run_record_failed", node=name, error=str(exc))

    return traced


def build_graph(
    deps: GraphDeps,
    *,
    checkpointer: BaseCheckpointSaver | None = None,
    recorder: RunRecorder | None = None,
) -> Any:
    """编译出可执行的图。``checkpointer`` 决定「暂停后还能不能接着跑」。

    2.1 用 ``InMemorySaver``；2.2 换成 Postgres，节点代码一行都不改。
    ``recorder`` 是节点记账的落库函数，为空时不记——单测只关心路由，不需要库。
    """

    async def classify_intent_node(state: GraphState) -> dict[str, Any]:
        intent = classify_intent(state["task"], deps.intents)
        return {
            "intent": intent.value,
            "stage": TaskStage.DRAFT.value,
            "trace": ["classify_intent"],
        }

    async def fetch_customer_node(state: GraphState) -> dict[str, Any]:
        text = await deps.lookup_customer(state["customer_name"])
        return {"customer": text, "trace": ["fetch_customer"]}

    async def retrieve_knowledge_node(state: GraphState) -> dict[str, Any]:
        text = await deps.retrieve_knowledge(state["task"])
        return {"knowledge": text, "trace": ["retrieve_knowledge"]}

    async def resolve_target_node(state: GraphState) -> dict[str, Any]:
        # 删除类指令只说了「把待办删了」，没给任务号——先替用户认出要删哪条。
        if deps.find_task is None:
            raise InternalError("删除能力未装配（缺少 find_task 依赖）")
        name = state.get("customer_name") or ""
        task_id = await deps.find_task(name)
        if task_id is None:
            # 找不到就别往下走：确认框里写不出去"删哪条"，弹给用户也没法点
            raise BusinessRuleError(
                "该客户没有可撤销的待办",
                details={"customer_name": name, "code": "NO_OPEN_TASK"},
            )
        return {"target_task_id": task_id, "trace": ["resolve_target"]}

    async def answer_node(state: GraphState, config: RunnableConfig) -> dict[str, Any]:
        """读路径的收尾：检索、调模型、校验引用，全部发生在注入的 callable 里。

        图只决定「什么时候该问」，不决定「怎么答」——所以换模型/换检索器不用动图。
        """
        if deps.answer_question is None:
            raise InternalError("读路径未装配（缺少 answer_question 依赖）")
        configurable = config.get("configurable") or {}
        trace_id = str(configurable.get("trace_id") or "")
        if deps.task_budget is not None and deps.budget_usage is not None and trace_id:
            # 刹车放在调模型之前：超了就一分钱不再花，回复里如实带已花金额
            steps, spent = await deps.budget_usage(trace_id)
            # 把「下一步最多可能花多少」算进判断：没这笔预留，第一笔调用永远拦不住
            reason = stop_reason(deps.task_budget, steps=steps, spent_usd=spent)
            if reason:
                return {
                    "answer": budget_message(
                        reason,
                        steps=steps,
                        spent_usd=spent,
                        limit_usd=deps.task_budget.max_cost_usd,
                    ),
                    "retrieval_ran": False,
                    "retrieved": [],
                    "traceable": None,
                    "refused": False,
                    "llm_called": False,
                    "model": "",
                    "provider": "internal",
                    "stop_reason": reason,
                    "usage_input": 0,
                    "usage_output": 0,
                    "usage_cost": 0.0,
                    "trace": ["answer"],
                }
        subject = configurable.get("subject")
        if not isinstance(subject, RiskSubject):
            # 没有身份也要能答，但不能冒用别人：换成匿名主体
            subject = RiskSubject(subject_id="anonymous")
        # 闲聊不检索：问了也召不回东西，白花一次检索
        use_knowledge = state["intent"] != Intent.CHITCHAT.value
        # 会话记忆走 configurable：state 会被 checkpoint 存档，历史每轮都变，存进去只会变胖
        history = configurable.get("history") or ()
        memory = str(configurable.get("memory") or "")
        customer = str(state.get("customer") or "")
        result = await deps.answer_question(
            state["task"],
            use_knowledge=use_knowledge,
            subject=subject,
            history=history,
            memory=memory,
            customer=customer,
        )
        usage = result.response.usage if result.response else LLMUsage()
        return {
            "answer": result.text,
            "retrieval_ran": use_knowledge,
            "retrieved": [
                {
                    "label": f"K{index}",
                    "chunk_id": hit.chunk.id,
                    "title": hit.chunk.title,
                    "score": round(hit.score, 4),
                }
                for index, hit in enumerate(result.hits, start=1)
            ],
            "traceable": result.traceable,
            "refused": result.refused,
            "llm_called": result.llm_called,
            "model": result.response.model if result.response else "",
            "provider": result.response.provider if result.response else "internal",
            "stop_reason": (result.response.stop_reason or "") if result.response else "refused",
            "usage_input": usage.input_tokens,
            "usage_output": usage.output_tokens,
            "usage_cost": usage.cost_usd,
            "trace": ["answer"],
        }

    async def draft_advice_node(state: GraphState) -> dict[str, Any]:
        # 草稿仍是模板拼的：产品与保费由 ``propose_order`` 从客户已有保单推出来，
        # 不让模型自由发挥——出单是写操作，参数必须可复现，否则同一次确认两次得到两张不一样的单。
        name = state.get("customer_name") or "该客户"
        draft: dict[str, Any] = {}
        if state["intent"] == Intent.CREATE_ORDER.value:
            if deps.propose_order is None:
                raise InternalError("出单能力未装配（缺少 propose_order 依赖）")
            proposal = await deps.propose_order(name)
            product = str(proposal.get("product", ""))
            premium = int(proposal.get("premium_cents", 0))
            expires = str(proposal.get("expires_at", ""))
            title = f"{product}｜保费 {premium / 100:.2f} 元｜到期 {expires or '待定'}（{name}）"
            draft = {
                "order_product": product,
                "order_premium_cents": premium,
                "order_expires_at": expires,
                "order_status": str(proposal.get("status", "待生效")),
                "order_basis": str(proposal.get("basis", "")),
            }
        elif state["intent"] == Intent.DELETE_TASK.value:
            title = f"撤销{name}的待办 {state.get('target_task_id', '')}"
        else:
            title = f"整理{name}的答复"
        lines = [f"跟进建议（{name}）：", f"- 下一步：{title}"]
        if draft.get("order_basis"):
            lines.append(f"- 出单依据：{draft['order_basis']}")
        if state.get("customer"):
            lines.append(f"- 客户现状：{state['customer']}")
        if state.get("knowledge"):
            lines.append(f"- 政策依据：{state['knowledge']}")
        return {
            "advice": "\n".join(lines),
            "order_title": title,
            **draft,
            "trace": ["draft_advice"],
        }

    async def await_confirm_node(state: GraphState) -> dict[str, Any]:
        # 文案按「人要做的那件事」写：出单说保单，撤销说待办，不用一个笼统的「确认操作」
        action = "撤销待办" if state["intent"] == Intent.DELETE_TASK.value else "生成保单"
        decision = interrupt(
            {"question": f"确认{action}「{state['order_title']}」？", "advice": state["advice"]}
        )
        return {
            "confirmed": bool(decision),
            "stage": TaskStage.AWAITING_CONFIRM.value,
            "trace": ["await_confirm"],
        }

    async def commit_order_node(state: GraphState, config: RunnableConfig) -> dict[str, Any]:
        # 「落实决定」：confirmed 才写，拒绝也走这个节点，好处是「终态只有一处写」。
        if not state.get("confirmed", False):
            return {"stage": TaskStage.ABORTED.value, "trace": ["commit_order"]}
        thread_id = str((config.get("configurable") or {}).get("thread_id", ""))
        if state["intent"] == Intent.DELETE_TASK.value:
            if deps.delete_task is None:
                raise InternalError("删除能力未装配（缺少 delete_task 依赖）")
            deleted = state["target_task_id"]
            await deps.delete_task(deleted)
            return {
                "stage": TaskStage.COMMITTED.value,
                "trace": ["commit_order"],
            }
        order_id = await deps.commit_order(
            {
                "thread_id": thread_id,
                "customer_name": state.get("customer_name", ""),
                "product": state.get("order_product", ""),
                "premium_cents": str(state.get("order_premium_cents", 0)),
                "expires_at": state.get("order_expires_at", ""),
                "status": state.get("order_status", "待生效"),
            }
        )
        return {"order_id": order_id, "stage": TaskStage.COMMITTED.value, "trace": ["commit_order"]}

    def route_after_classify(state: GraphState) -> str:
        # 返回的是「边上的标签」，不是节点名；映射表在 add_conditional_edges 里。
        if state["intent"] == Intent.CHITCHAT.value:
            return "answer"
        if state["intent"] == Intent.DELETE_TASK.value:
            return "target"
        if state.get("customer_name"):
            return "customer"
        return "knowledge"

    def route_after_retrieve(state: GraphState) -> str:
        """同一个节点之后按「有没有副作用」分岔：读直接答，写先出草稿再等人确认。"""
        if state["intent"] in WRITE_INTENTS:
            return "draft"
        return "answer"

    def route_after_draft(state: GraphState) -> str:
        # 只有「建任务」需要人工确认；纯问答问完就答，不打扰用户。
        # 新增写意图只改这里一处，而不是到处补 if。
        if state["intent"] in WRITE_INTENTS:
            return "confirm"
        return "done"

    builder: StateGraph = StateGraph(GraphState)

    def add(name: str, node: Callable[..., Any], tool: ToolName = None) -> None:
        """唯一的节点注册口：包裹与工具标注都在这里，节点函数体保持纯业务。

        ``tool`` 只填**注册表里真实存在的工具名**。``answer`` 走的是注入的 callable、
        ``classify_intent`` 是本地规则，都不虚报一个工具名——观测数据不能为了让表好看而编。
        """

        builder.add_node(name, _traced_node(name, node, tool=tool, recorder=recorder))

    add("classify_intent", classify_intent_node)
    add("fetch_customer", fetch_customer_node, "customer_profile")
    add("retrieve_knowledge", retrieve_knowledge_node, "knowledge_search")
    add("answer", answer_node)
    add("resolve_target", resolve_target_node)
    add("draft_advice", draft_advice_node)
    add("await_confirm", await_confirm_node)
    add(
        "commit_order",
        commit_order_node,
        lambda state: (
            "delete_task" if state["intent"] == Intent.DELETE_TASK.value else "create_order"
        ),
    )

    builder.add_edge(START, "classify_intent")
    builder.add_conditional_edges(
        "classify_intent",
        route_after_classify,
        {
            "customer": "fetch_customer",
            "target": "resolve_target",
            "knowledge": "retrieve_knowledge",
            "answer": "answer",
        },
    )
    # 知识检索是公共步骤：有客户档案也照样要查政策，两条路径在这里汇合。
    builder.add_edge("resolve_target", "draft_advice")
    builder.add_edge("fetch_customer", "retrieve_knowledge")
    builder.add_conditional_edges(
        "retrieve_knowledge", route_after_retrieve, {"draft": "draft_advice", "answer": "answer"}
    )
    builder.add_edge("answer", END)
    builder.add_conditional_edges(
        "draft_advice", route_after_draft, {"confirm": "await_confirm", "done": END}
    )
    builder.add_edge("await_confirm", "commit_order")
    builder.add_edge("commit_order", END)

    return builder.compile(checkpointer=checkpointer)


def resume(value: object) -> Command:
    """恢复一次暂停。``value`` 就是 ``interrupt()`` 的返回值。"""

    return Command(resume=value)
