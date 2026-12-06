from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator
from uuid import uuid4

import structlog
from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse

from app.agent.customer_match import resolve_customer
from app.agent.intent import classify_intent
from app.agent.runtime import AgentRuntime, AskOutcome, StartOutcome, customer_text
from app.agent.state import Intent
from app.agent.transcript import record_turn
from app.api.deps import (
    get_agent_runtime,
    get_domain,
    get_input_gate,
    get_llm_gateway,
    get_retriever,
    get_settings,
    get_store,
)
from app.api.v1.schemas import (
    ChatEnvelope,
    ChatRequest,
    ChatResponse,
    RetrievedChunk,
    UsageResponse,
)
from app.api.v1.stream_guard import CLIENT_DISCONNECTED, wait_or_cancel
from app.core.config import AppConfig
from app.core.errors import AppError, InternalError
from app.domains.registry import DomainPack
from app.llm.base import LLMMessage, LLMRequest
from app.llm.gateway import LLMGateway
from app.llm.prompts import PromptTemplate, get_template
from app.retrieval.retriever import Retriever
from app.risk.input_gate import InputGate
from app.risk.models import RiskSubject
from app.security.masking import StreamMasker, mask_pii
from app.store.customer_store import CustomerStore

logger = structlog.get_logger(__name__)
router = APIRouter(prefix="/chat", tags=["chat"])

# 有副作用的意图：不交给模型直答，转图（图里才有确认与写库）
WRITE_INTENTS = (Intent.CREATE_ORDER, Intent.DELETE_TASK)

# 「新增/新投保」这类说法不是续保，走进出单链路会生成一张产品不对的单
NEW_POLICY_HINTS = ("新增", "新投保", "新买", "再买一份", "加保")


def _resolve_template(payload: ChatRequest) -> PromptTemplate | None:
    """按请求里的 template_name 取四段式模板；未指定则不使用模板。"""
    if not payload.template_name:
        return None
    return get_template(payload.template_name, payload.template_version)


def _new_policy_note(text: str) -> str | None:
    """「新增一张保单」不是续保，不能拿旧单去续。

    库里的出单只有一条路：从客户名下「待续保」的保单推产品、保费、新的到期日。
    用户要新投保一款产品时，硬走进来会生成一张产品不对、保费不对的单——
    比直接说「不支持」更糟。所以这里先拦下来，把边界讲清楚。
    """

    if any(hint in text for hint in NEW_POLICY_HINTS):
        return (
            "现在只支持续保出单：从客户名下「待续保」的保单推产品、保费和新的到期日。"
            "新增投保要走核保，健康告知必须客户本人如实填写，这条链路还没接。"
        )
    return None


def _need_customer_text(store: CustomerStore) -> str:
    names = store.list_contact_names()[:6]
    who = " / ".join(names) if names else "库里还没有客户"
    return f"要给哪位客户办理？我这边只认库里已有的客户：{who}。"


def _note_envelope(
    text: str, settings: AppConfig, latency_ms: float, *, status: str
) -> ChatEnvelope:
    """不调模型、也不动库的一句话回复：用量全 0，免得账上凭空多一笔。"""

    return ChatEnvelope(
        data=ChatResponse(
            text=text,
            model=settings.llm.model,
            provider="internal",
            usage=UsageResponse(input_tokens=0, output_tokens=0, total_tokens=0, cost_usd=0.0),
            stop_reason=status,
            latency_ms=latency_ms,
            llm_called=False,
            status=status,
        )
    )


def _usable_template(
    payload: ChatRequest, question: str, domain: DomainPack, store: CustomerStore
) -> tuple[PromptTemplate | None, dict[str, str] | None]:
    """决定这一轮到底用不用模板，以及模板变量。

    模板只服务一种活：拿客户档案出跟进建议。三种情况必须让它让路——
    1. 写动作：模板分支不进图，会变成「模型口头答应、库一行没动」的假成功；
    2. 条款题（保障范围、免赔额、能不能赔）：答案在条款库里，拿客户档案去答是答非所问；
    3. 认不出客户：模板要 {profile}，硬套只会抛「缺变量」，用户看到的是 400。

    让路 = 返回 None，调用方自然走 agent（读库 + 检索 + 能拒答）。
    """

    template = _resolve_template(payload)
    if template is None:
        return None, None
    intent = classify_intent(question, domain.intents)
    if intent in WRITE_INTENTS or intent is Intent.ASK_KNOWLEDGE:
        return None, None
    variables = _template_vars(payload, question, store)
    if not variables.get("profile"):
        return None, None
    return template, variables


def _build_request(
    payload: ChatRequest,
    settings: AppConfig,
    template: PromptTemplate | None = None,
    variables: dict[str, str] | None = None,
) -> LLMRequest:
    chosen = variables if variables is not None else payload.template_vars
    system = template.render(chosen) if template else None
    metadata = dict(payload.metadata)
    if template is not None:
        # 把模板身份写进 metadata：审计日志里能还原「这条回答是哪版提示词产出的」。
        metadata["prompt_template"] = template.fingerprint()
    return LLMRequest(
        messages=tuple(
            LLMMessage(role=message.role, content=message.content) for message in payload.messages
        ),
        model=payload.model or settings.llm.model,
        system=system,
        max_tokens=payload.max_tokens or settings.llm.max_tokens,
        temperature=payload.temperature,
        metadata=metadata,
    )


def _template_vars(payload: ChatRequest, question: str, store: CustomerStore) -> dict[str, str]:
    """模板变量：传了就用传的；没传 profile 就按客户名去库里取。

    为什么要有这一步：模板分支不进图，模型只看得到传进来的那两段文字。
    如果「他有保单吗」靠人手填资料回答，那这个功能就没读库——
    库里明明有保单，答出来却是「资料中没有保单信息」。

    认不出人时原样返回，让模板继续抛「缺变量」——不猜、不编一份假档案。
    """

    variables = dict(payload.template_vars)
    if variables.get("profile"):
        return variables
    name = resolve_customer(question, store.list_contact_names())
    contact = store.find_contact(name) if name else None
    if contact is None:
        return variables
    variables["profile"] = customer_text(
        contact,
        store.list_assets(contact.id),
        store.list_tasks(contact.name),
    )
    # history 库里只有「最近互动时间」，没有互动内容：写清楚来源，别让模型以为看到了聊天记录
    last = contact.last_interaction_at or "无"
    variables.setdefault("history", f"无互动记录文本，最近一次互动：{last}")
    return variables


def _subject(payload: ChatRequest, request: Request) -> RiskSubject:
    return RiskSubject(
        subject_id=payload.subject_id,
        tenant_id=payload.tenant_id,
        ip=request.client.host if request.client else None,
    )


def _last_user_text(payload: ChatRequest) -> str:
    """取最后一句用户消息当检索问题。

    多轮里「那它多少钱」这种指代句会查得很差，但先用最简单口径：
    宁可查不准（拒答兜底），也不把整段历史拼成一个 query 去蒙。
    """
    for message in reversed(payload.messages):
        if message.role == "user":
            return message.content
    return payload.messages[-1].content


def _answer_envelope(outcome: AskOutcome, settings: AppConfig, latency_ms: float) -> ChatEnvelope:
    """把「循环跑完」的结果翻译成对外结构。拒答与正常回答共用一条返回形状。"""
    return ChatEnvelope(
        data=ChatResponse(
            text=mask_pii(outcome.text),
            # 没调模型时没有 provider 可报，用 internal 表示「这个回答是本地决定的」
            model=outcome.model or settings.llm.model,
            provider=outcome.provider,
            usage=UsageResponse(
                input_tokens=outcome.usage_input,
                output_tokens=outcome.usage_output,
                total_tokens=outcome.usage_input + outcome.usage_output,
                cost_usd=outcome.usage_cost,
            ),
            stop_reason=outcome.stop_reason or "end_turn",
            latency_ms=latency_ms,
            retrieved=(
                [
                    RetrievedChunk(
                        label=str(chunk.get("label", "")),
                        chunk_id=str(chunk.get("chunk_id", "")),
                        title=str(chunk.get("title", "")),
                        score=float(chunk.get("score", 0.0)),
                    )
                    for chunk in outcome.retrieved
                ]
                if outcome.retrieved is not None
                else None
            ),
            traceable=outcome.traceable,
            refused=outcome.refused,
            llm_called=outcome.llm_called,
            status="answered",
            thread_id=outcome.thread_id,
            trace_id=outcome.trace_id,
            spent_usd=outcome.spent_usd,
        )
    )


def _write_envelope(outcome: StartOutcome, settings: AppConfig, latency_ms: float) -> ChatEnvelope:
    """「转图」的对外形状：不编话术，直接把图停下来的确认框原样交回去。

    为什么 text 里不写"已为你创建"：这时库还没写，说"已经做了"就是假成功。
    """
    text = mask_pii(outcome.question or "这条指令我先记下了，但没有触发需要确认的动作。")
    question = mask_pii(outcome.question) if outcome.question else None
    return ChatEnvelope(
        data=ChatResponse(
            text=text,
            model=settings.llm.model,
            provider="agent_graph",
            usage=UsageResponse(input_tokens=0, output_tokens=0, total_tokens=0, cost_usd=0.0),
            stop_reason="awaiting_confirm" if outcome.status == "awaiting_confirm" else "completed",
            latency_ms=latency_ms,
            llm_called=False,
            status=outcome.status,
            thread_id=outcome.thread_id,
            trace_id=outcome.trace_id,
            confirm_question=question if outcome.status == "awaiting_confirm" else None,
        )
    )


@router.post("", response_model=ChatEnvelope)
async def chat(
    payload: ChatRequest,
    request: Request,
    settings: AppConfig = Depends(get_settings),
    gateway: LLMGateway = Depends(get_llm_gateway),
    domain: DomainPack = Depends(get_domain),
    retriever: Retriever = Depends(get_retriever),
    store: CustomerStore = Depends(get_store),
    runtime: AgentRuntime = Depends(get_agent_runtime),
    input_gate: InputGate = Depends(get_input_gate),
) -> ChatEnvelope:
    started = time.perf_counter()
    question = _last_user_text(payload)
    # 进图之前先过内容规则：注入/超长在这里就 403，不花一次检索、不落任何一行
    await input_gate.check(question, _subject(payload, request))
    template, variables = _usable_template(payload, question, domain, store)

    if template is None:
        intent = classify_intent(question, domain.intents)

        # ① 有副作用 → 转图。判据是「这一轮会不会改库」，不是「句子像不像提问」。
        # 判错的代价不对称：读判成写只是多问一句；写判成读就是"假成功"，库没动还告诉人做了。
        if intent in WRITE_INTENTS:
            if intent is Intent.CREATE_ORDER:
                note = _new_policy_note(question)
                if note:
                    return _note_envelope(
                        note,
                        settings,
                        round((time.perf_counter() - started) * 1000, 2),
                        status="unsupported",
                    )
            # 写路径也认「张总」这种称呼：确认框里会带全名，人一眼能看出认错没有；
            # 认不出来就直接问，别把「该客户」这种占位符送进出单逻辑换成 422。
            customer_name = resolve_customer(question, store.list_contact_names())
            if customer_name is None:
                return _note_envelope(
                    _need_customer_text(store),
                    settings,
                    round((time.perf_counter() - started) * 1000, 2),
                    status="need_customer",
                )
            thread_id = payload.thread_id or f"chat-{uuid4().hex}"
            outcome = await runtime.start(
                thread_id, question, customer_name, _subject(payload, request)
            )
            latency = round((time.perf_counter() - started) * 1000, 2)
            record_turn(
                store,
                thread_id=thread_id,
                question=question,
                answer=outcome.question or "",
                meta={
                    "trace_id": outcome.trace_id,
                    "status": outcome.status,
                    "intent": outcome.intent,
                    "customer_name": customer_name,
                    "latency_ms": latency,
                    "llm_called": False,
                },
                tenant_id=payload.tenant_id,
            )
            return _write_envelope(outcome, settings, latency)

        # ② 其余全部走同一个循环：读不弹确认，写才停
        thread_id = payload.thread_id or f"chat-{uuid4().hex}"
        answered = await runtime.ask(thread_id, question, _subject(payload, request))
        latency = round((time.perf_counter() - started) * 1000, 2)
        record_turn(
            store,
            thread_id=thread_id,
            question=question,
            answer=answered.text,
            meta={
                "trace_id": answered.trace_id,
                "status": "answered",
                # 与对外响应同一个口径：没调模型时用配置值，避免库里是空串、接口是另一个值
                "model": answered.model or settings.llm.model,
                "provider": answered.provider,
                "input_tokens": answered.usage_input,
                "output_tokens": answered.usage_output,
                "cost_usd": answered.usage_cost,
                "latency_ms": latency,
                # 答案的依据：哪几个块、引用校验过没过、有没有拒答
                "retrieved": [chunk.get("chunk_id") for chunk in (answered.retrieved or ())],
                "traceable": answered.traceable,
                "refused": answered.refused,
                "llm_called": answered.llm_called,
            },
            tenant_id=payload.tenant_id,
        )
        return _answer_envelope(answered, settings, latency)

    response = await gateway.complete(
        _build_request(payload, settings, template, variables),
        _subject(payload, request),
    )
    latency_ms = round((time.perf_counter() - started) * 1000, 2)
    return ChatEnvelope(
        data=ChatResponse(
            text=response.text,
            model=response.model,
            provider=response.provider,
            usage=UsageResponse(
                input_tokens=response.usage.input_tokens,
                output_tokens=response.usage.output_tokens,
                total_tokens=response.usage.total_tokens,
                cost_usd=response.usage.cost_usd,
            ),
            stop_reason=response.stop_reason,
            latency_ms=latency_ms,
            prompt_template=template.fingerprint() if template else None,
        )
    )


@router.post("/stream", response_model=None)
async def chat_stream(
    payload: ChatRequest,
    request: Request,
    settings: AppConfig = Depends(get_settings),
    gateway: LLMGateway = Depends(get_llm_gateway),
    domain: DomainPack = Depends(get_domain),
    store: CustomerStore = Depends(get_store),
    runtime: AgentRuntime = Depends(get_agent_runtime),
    input_gate: InputGate = Depends(get_input_gate),
) -> StreamingResponse | ChatEnvelope:
    # 返回 JSON 的那几条（认不出客户 / 不支持新投保）不是流，直接整段回一句话
    # 流式入口同样先过闸：被拦时返回 403，不建立 SSE 连接
    question = _last_user_text(payload)
    await input_gate.check(question, _subject(payload, request))
    template, variables = _usable_template(payload, question, domain, store)

    # 写动作在流式入口也必须转图：否则前端默认勾着「流式」，
    # 演示时打个"建个提醒"会被模型口头答应，库一行不动（假成功）。
    # 流式这里只发一帧事件，不逐字吐：确认框是结构，不是文本。
    stream_intent = classify_intent(question, domain.intents)
    if template is None and stream_intent in WRITE_INTENTS:
        started = time.perf_counter()
        if stream_intent is Intent.CREATE_ORDER:
            note = _new_policy_note(question)
            if note:
                return _note_envelope(
                    note,
                    settings,
                    round((time.perf_counter() - started) * 1000, 2),
                    status="unsupported",
                )
        customer_name = resolve_customer(question, store.list_contact_names())
        if customer_name is None:
            return _note_envelope(
                _need_customer_text(store),
                settings,
                round((time.perf_counter() - started) * 1000, 2),
                status="need_customer",
            )
        thread_id = payload.thread_id or f"chat-{uuid4().hex}"
        outcome = await runtime.start(
            thread_id, question, customer_name, _subject(payload, request)
        )
        record_turn(
            store,
            thread_id=thread_id,
            question=question,
            answer=outcome.question or "",
            meta={
                "trace_id": outcome.trace_id,
                "status": outcome.status,
                "intent": outcome.intent,
                "customer_name": customer_name,
                "llm_called": False,
                "channel": "stream",
            },
            tenant_id=payload.tenant_id,
        )

        async def confirm_stream() -> AsyncIterator[str]:
            yield (
                "data: "
                + json.dumps(
                    {
                        "awaiting_confirm": {
                            "thread_id": outcome.thread_id,
                            "question": mask_pii(outcome.question or ""),
                            "status": outcome.status,
                        }
                    },
                    ensure_ascii=False,
                )
                + "\n\n"
            )
            yield "data: [DONE]\n\n"

        return StreamingResponse(
            confirm_stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    llm_request = _build_request(payload, settings, template, variables)
    subject = _subject(payload, request)
    template_fingerprint = template.fingerprint() if template else None

    # 读分支也走同一个循环；真逐字流式要 answer 节点支持 stream，这一步先给整段
    thread_id = payload.thread_id or f"chat-{uuid4().hex}"
    asked = None
    if template is None:
        # 图调用包成 task：客户端中途断连就取消，不让图跑完再写库/记账
        asked = await wait_or_cancel(
            asyncio.create_task(runtime.ask(thread_id, question, subject)),
            request.is_disconnected,
        )
        if asked is None:
            record_turn(
                store,
                thread_id=thread_id,
                question=question,
                answer="",
                meta={
                    "status": "aborted",
                    "task_stage": "aborted",
                    "error": CLIENT_DISCONNECTED,
                    "llm_called": False,
                    "channel": "stream",
                },
                tenant_id=payload.tenant_id,
            )
            logger.info(
                "chat_stream_aborted",
                extra={"thread_id": thread_id, "tenant_id": payload.tenant_id},
            )

            async def aborted_stream() -> AsyncIterator[str]:
                yield (
                    "data: "
                    + json.dumps(
                        {"error": {"code": "CLIENT_DISCONNECTED", "message": "客户端已断开"}},
                        ensure_ascii=False,
                    )
                    + "\n\n"
                )
                yield "data: [DONE]\n\n"

            return StreamingResponse(
                aborted_stream(),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            )
    if asked is not None:
        record_turn(
            store,
            thread_id=thread_id,
            question=question,
            answer=asked.text,
            meta={
                "trace_id": asked.trace_id,
                "status": "answered",
                "model": asked.model or settings.llm.model,
                "provider": asked.provider,
                "input_tokens": asked.usage_input,
                "output_tokens": asked.usage_output,
                "cost_usd": asked.usage_cost,
                "retrieved": [chunk.get("chunk_id") for chunk in (asked.retrieved or ())],
                "traceable": asked.traceable,
                "refused": asked.refused,
                "llm_called": asked.llm_called,
                "channel": "stream",
            },
            tenant_id=payload.tenant_id,
        )

    async def event_stream() -> AsyncIterator[str]:
        started = time.perf_counter()
        stream_masker = StreamMasker()
        if asked is not None:
            masked_text = stream_masker.feed(asked.text) + stream_masker.flush()
            yield ("data: " + json.dumps({"delta": masked_text}, ensure_ascii=False) + "\n\n")
            yield (
                "data: "
                + json.dumps(
                    {
                        "done": True,
                        "usage": {
                            "input_tokens": asked.usage_input,
                            "output_tokens": asked.usage_output,
                            "total_tokens": asked.usage_input + asked.usage_output,
                            "cost_usd": asked.usage_cost,
                        },
                        "latency_ms": round((time.perf_counter() - started) * 1000, 2),
                        "thread_id": asked.thread_id,
                    },
                    ensure_ascii=False,
                )
                + "\n\n"
            )
            yield "data: [DONE]\n\n"
            return
        try:
            async for chunk in gateway.stream(llm_request, subject):
                if await request.is_disconnected():
                    logger.info("chat_stream_client_gone", extra={"thread_id": thread_id})
                    return
                if chunk.delta:
                    visible = stream_masker.feed(chunk.delta)
                    if visible:
                        yield (
                            "data: " + json.dumps({"delta": visible}, ensure_ascii=False) + "\n\n"
                        )
                if chunk.done and chunk.usage is not None:
                    tail = stream_masker.flush()
                    if tail:
                        yield "data: " + json.dumps({"delta": tail}, ensure_ascii=False) + "\n\n"
                    yield (
                        "data: "
                        + json.dumps(
                            {
                                "done": True,
                                "usage": {
                                    "input_tokens": chunk.usage.input_tokens,
                                    "output_tokens": chunk.usage.output_tokens,
                                    "total_tokens": chunk.usage.total_tokens,
                                    "cost_usd": chunk.usage.cost_usd,
                                },
                                "latency_ms": round((time.perf_counter() - started) * 1000, 2),
                                "prompt_template": template_fingerprint,
                            },
                            ensure_ascii=False,
                        )
                        + "\n\n"
                    )
            yield "data: [DONE]\n\n"
        except AppError as exc:
            yield (
                "data: " + json.dumps({"error": exc.to_public_dict()}, ensure_ascii=False) + "\n\n"
            )
        except Exception:
            logger.exception("chat_stream_failed")
            yield (
                "data: "
                + json.dumps({"error": InternalError().to_public_dict()}, ensure_ascii=False)
                + "\n\n"
            )

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
