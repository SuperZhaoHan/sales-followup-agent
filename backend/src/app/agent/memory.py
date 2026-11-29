"""会话语义压缩：保住事实、丢掉过程。

为什么不是「把对话写成一段摘要」：摘要不可断言。压完之后能不能答对原来的问题，
只有把事实落成固定槽位才判得出来。所以这里的产物是 ``MemorySlots`` 六个字段，
摘要文本只是它的渲染结果。

三条硬规矩：
1. 原文永不删——``messages`` 一条不动，压缩只是让旧消息不再进 prompt；
2. 水位线 ``covered_seq`` 决定「哪些消息已经被压过」，重复压缩是幂等的；
3. 模型压不出来（返回不是合法 JSON）就退回规则抽取，**不能因为压缩失败把业务卡住**。
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field, replace

import structlog

from app.store.customer_store import CustomerStore, Message

logger = structlog.get_logger(__name__)

# 一段记忆渲染出来的上限。超过这个长度，压缩就失去意义了（还不如直接带原文）
MAX_RENDER_CHARS = 1200
MAX_LIST_ITEMS = 5
MAX_ITEM_CHARS = 60

# 规则抽取的线索词。故意写得保守：宁可漏，不可编——编出来的事实会被当成真的写进 prompt
_OBJECTION_CUES = ("贵", "考虑", "商量", "没钱", "再想想", "不需要", "没兴趣", "太贵")
_DECISION_CUES = ("已建", "已经建", "建好了", "确认", "不用了", "拒绝", "撤了", "删了", "办好了")
_TIME_CUES = ("下周", "下个月", "明天", "后天", "月底", "月初", "周五", "周一", "到期前")


@dataclass(frozen=True, slots=True)
class MemorySlots:
    """压缩后的会话事实。字段空着表示「这段对话没提到」，不是「没有」。"""

    customer: str = ""
    policies: tuple[str, ...] = ()
    budget: str = ""
    objections: tuple[str, ...] = ()
    decisions: tuple[str, ...] = ()
    next_step: str = ""
    covered_seq: int = 0

    def is_empty(self) -> bool:
        fields = (
            self.customer,
            self.policies,
            self.budget,
            self.objections,
            self.decisions,
            self.next_step,
        )
        return not any(fields)

    def to_json(self) -> str:
        return json.dumps(
            {
                "customer": self.customer,
                "policies": list(self.policies),
                "budget": self.budget,
                "objections": list(self.objections),
                "decisions": list(self.decisions),
                "next_step": self.next_step,
            },
            ensure_ascii=False,
        )

    @classmethod
    def from_json(cls, raw: str, *, covered_seq: int = 0) -> MemorySlots:
        """解析槽位 JSON；脏数据一律报错，由调用方决定退回规则抽取。"""

        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("槽位必须是 JSON 对象")
        return cls(
            customer=_clean_text(data.get("customer"), 40),
            policies=_clean_list(data.get("policies")),
            budget=_clean_text(data.get("budget"), 40),
            objections=_clean_list(data.get("objections")),
            decisions=_clean_list(data.get("decisions")),
            next_step=_clean_text(data.get("next_step"), 80),
            covered_seq=covered_seq,
        )

    def render(self) -> str:
        """给 prompt 看的那段。空字段直接不出现，省 token 也省注意力。"""

        lines: list[str] = []
        if self.customer:
            lines.append(f"客户：{self.customer}")
        if self.policies:
            lines.append("保单：" + "、".join(self.policies))
        if self.budget:
            lines.append(f"预算：{self.budget}")
        if self.objections:
            lines.append("异议：" + "；".join(self.objections))
        if self.decisions:
            lines.append("已做决定：" + "；".join(self.decisions))
        if self.next_step:
            lines.append(f"下一步：{self.next_step}")
        text = "\n".join(lines)
        return text[:MAX_RENDER_CHARS]


@dataclass(frozen=True, slots=True)
class CompressionStat:
    """一次压缩的账：给「压缩成本」这个数字用。"""

    triggered: bool = False
    covered_seq: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0
    duration_ms: float = 0.0
    fallback: bool = False


Summarizer = Callable[[tuple[Message, ...], MemorySlots], Awaitable[tuple[str, int, int]]]


def _clean_text(value: object, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip()[:limit]


def _clean_list(value: object) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    items = [str(item).strip()[:MAX_ITEM_CHARS] for item in value if str(item).strip()]
    # 去重但保序：槽位是要给人看的，顺序变了读起来就不顺
    unique: list[str] = []
    for item in items:
        if item not in unique:
            unique.append(item)
    return tuple(unique[:MAX_LIST_ITEMS])


def _clauses(text: str) -> list[str]:
    return [part.strip() for part in re.split(r"[。！？；\n]", text) if part.strip()]


def extract_slots(
    messages: Sequence[Message],
    *,
    names: Sequence[str] = (),
    covered_seq: int = 0,
    previous: MemorySlots | None = None,
) -> MemorySlots:
    """规则抽取：不调模型，确定、零成本，作为压缩失败时的兜底。

    口径是「宁可漏，不可编」：只认线索词所在的整句，不做改写、不做推断。
    """

    base = previous or MemorySlots()
    joined = "\n".join(message.content for message in messages)
    customer = base.customer
    if names:
        # 长名优先：「张伟民」不会因为「张伟」先匹配而被截断
        for name in sorted(names, key=len, reverse=True):
            if name in joined:
                customer = name
                break

    policies: list[str] = list(base.policies)
    objections: list[str] = list(base.objections)
    decisions: list[str] = list(base.decisions)
    budget = base.budget
    next_step = base.next_step

    for message in messages:
        for clause in _clauses(message.content):
            if "险" in clause and len(clause) <= MAX_ITEM_CHARS and clause not in policies:
                policies.append(clause)
            if any(cue in clause for cue in _OBJECTION_CUES) and clause not in objections:
                objections.append(clause)
            if any(cue in clause for cue in _DECISION_CUES) and clause not in decisions:
                decisions.append(clause)
            if "预算" in clause and not budget:
                budget = clause[:40]
            if any(cue in clause for cue in _TIME_CUES) and not next_step:
                next_step = clause[:80]

    return MemorySlots(
        customer=customer,
        policies=tuple(policies[:MAX_LIST_ITEMS]),
        budget=budget,
        objections=tuple(objections[:MAX_LIST_ITEMS]),
        decisions=tuple(decisions[:MAX_LIST_ITEMS]),
        next_step=next_step,
        covered_seq=covered_seq,
    )


def merge_slots(old: MemorySlots, new: MemorySlots) -> MemorySlots:
    """合并两版记忆：列表型字段只增不减（「已拒绝建待办」不能被下一版压没）。"""

    def _union(left: tuple[str, ...], right: tuple[str, ...]) -> tuple[str, ...]:
        """合并列表，并按前缀去重：同一张保单被两版压缩写成「平安福」与「平安福（到期…）」时，
        只留信息更多的那个，别让记忆越压越长。"""

        merged = list(left)
        for item in right:
            duplicate = next(
                (
                    index
                    for index, existing in enumerate(merged)
                    if existing == item or existing.startswith(item) or item.startswith(existing)
                ),
                None,
            )
            if duplicate is None:
                merged.append(item)
            elif len(item) > len(merged[duplicate]):
                merged[duplicate] = item
        return tuple(merged[:MAX_LIST_ITEMS])

    return MemorySlots(
        customer=new.customer or old.customer,
        policies=_union(old.policies, new.policies),
        budget=new.budget or old.budget,
        objections=_union(old.objections, new.objections),
        decisions=_union(old.decisions, new.decisions),
        next_step=new.next_step or old.next_step,
        covered_seq=max(old.covered_seq, new.covered_seq),
    )


def pending_messages(messages: Sequence[Message], slots: MemorySlots) -> tuple[Message, ...]:
    return tuple(message for message in messages if message.seq > slots.covered_seq)


def should_compress(messages: Sequence[Message], slots: MemorySlots, *, max_turns: int) -> bool:
    """按「轮」算阈值，并且**留出滞回空间**：攒到 2N 轮才压，压回 N 轮。

    为什么不是「一超过 N 轮就压」：那样每来一轮都要压一次，压的量只有两条消息，
    单位成本反而更高（越压越贵）。滞回让压缩按「每 N 轮一次」摊开。

    阈值判在**未压缩**的消息上（``seq > covered_seq``），所以压完不会再触发。
    """

    return len(pending_messages(messages, slots)) > max_turns * 4


def history_for_prompt(
    messages: Sequence[Message], slots: MemorySlots, *, max_turns: int
) -> tuple[Message, ...]:
    """prompt 里带的原文：只取水位线之后、最近 N 轮。"""

    pending = pending_messages(messages, slots)
    return pending[-max_turns * 2 :]


def render_memory_block(slots: MemorySlots) -> str:
    """记忆块。带上「原文仍在库里」，是为了让模型知道细节可以问、而不是硬编。"""

    if slots.is_empty():
        return ""
    return f"【会话记忆：第 {slots.covered_seq} 条之前的对话已压缩，原文仍可查】\n{slots.render()}"


@dataclass
class SessionMemory:
    """一段会话的记忆读写门面：读库 → 判阈值 → 压缩 → 落库。"""

    store: CustomerStore
    max_turns: int = 5
    summarizer: Summarizer | None = None
    names: tuple[str, ...] = ()
    _last_stat: CompressionStat = field(default_factory=CompressionStat, init=False)

    async def load(self, thread_id: str) -> MemorySlots:
        stored = self.store.get_thread_memory(thread_id)
        if stored is None:
            return MemorySlots()
        try:
            return MemorySlots.from_json(stored.slots, covered_seq=stored.covered_seq)
        except ValueError:
            # 库里的旧版槽位坏了：当没有记忆处理，别让一条脏 JSON 挡住所有请求
            logger.warning("thread_memory_corrupt", thread_id=thread_id)
            return MemorySlots(covered_seq=stored.covered_seq)

    async def maybe_compress(self, thread_id: str, messages: Sequence[Message]) -> MemorySlots:
        slots = await self.load(thread_id)
        self._last_stat = CompressionStat(covered_seq=slots.covered_seq)
        if not should_compress(messages, slots, max_turns=self.max_turns):
            return slots

        pending = pending_messages(messages, slots)
        # 最后 max_turns 轮留原文，只压更早的
        keep = self.max_turns * 2
        older = pending[:-keep] if len(pending) > keep else ()
        if not older:
            return slots

        started = time.perf_counter()
        new_slots, tokens = await self._summarize(older, slots)
        merged = merge_slots(slots, replace(new_slots, covered_seq=older[-1].seq))
        self.store.save_thread_memory(
            thread_id=thread_id,
            slots=merged.to_json(),
            covered_seq=merged.covered_seq,
            chars_covered=sum(len(message.content) for message in older),
        )
        stat = CompressionStat(
            triggered=True,
            covered_seq=merged.covered_seq,
            tokens_in=tokens[0] if tokens else 0,
            tokens_out=tokens[1] if tokens else 0,
            fallback=tokens is None and self.summarizer is None,
            duration_ms=round((time.perf_counter() - started) * 1000, 2),
        )
        self._last_stat = stat
        return merged

    async def _summarize(
        self, messages: tuple[Message, ...], previous: MemorySlots
    ) -> tuple[MemorySlots, tuple[int, int] | None]:
        if self.summarizer is None:
            return extract_slots(messages, names=self.names, previous=previous), None
        try:
            raw, tokens_in, tokens_out = await self.summarizer(messages, previous)
            return MemorySlots.from_json(raw), (tokens_in, tokens_out)
        except Exception as exc:  # noqa: BLE001 - 压缩失败不能影响这一轮回答
            logger.warning("thread_memory_compress_failed", error=str(exc))
            return extract_slots(messages, names=self.names, previous=previous), None

    @property
    def last_stat(self) -> CompressionStat:
        return self._last_stat
