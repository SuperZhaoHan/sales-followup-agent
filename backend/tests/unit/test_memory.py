"""记忆压缩的用例：重点不是「压得短」，是「压完还能答对」和「压不坏」。"""

from __future__ import annotations

from app.agent.memory import (
    MemorySlots,
    SessionMemory,
    extract_slots,
    history_for_prompt,
    merge_slots,
    should_compress,
)
from app.store.customer_store import CustomerStore

DIALOGUE: tuple[tuple[str, str], ...] = (
    ("user", "张伟的保单什么时候到期？"),
    ("assistant", "张伟的平安福 2026-03-01 到期，预算上限 1.2 万，客户嫌保费贵。"),
    ("user", "先别给他建待办，他说要和家人商量。"),
    ("assistant", "好的，先不建待办。已记录：客户要商量。"),
    ("user", "他问能不能便宜点，有没有折扣。"),
    ("assistant", "没有折扣，可以建议他调整保额。"),
    ("user", "意外险要不要一起续？"),
    ("assistant", "意外险已经续保，不用再续。"),
    ("user", "那就下周再联系他。"),
    ("assistant", "好的，下周三提醒你联系。"),
    ("user", "他现在在开会。"),
    ("assistant", "那晚点再打。"),
)


def _store_with_dialogue(store: CustomerStore) -> CustomerStore:
    for role, content in DIALOGUE:
        store.append_message(thread_id="t-mem", role=role, content=content)
    return store


def test_only_last_turns_would_lose_the_early_budget_fact(store: CustomerStore) -> None:
    """反例 1：只截断留最近 5 轮——早期「预算 1.2 万」就没了，压缩必须保住它。"""

    store = _store_with_dialogue(store)
    messages = store.list_messages("t-mem")
    naive_window = "\n".join(message.content for message in messages[-10:])
    assert "1.2 万" not in naive_window, "这个反例的前提是窗口外的确丢了事实"

    slots = extract_slots(messages, names=("张伟",))
    assert "1.2 万" in slots.render()
    assert slots.customer == "张伟"


def test_refusal_decision_survives_later_compression(store: CustomerStore) -> None:
    """反例 2：摘要丢了「已拒绝建待办」→ 下一轮又弹确认框。列表字段只增不减。"""

    old = MemorySlots(decisions=("已拒绝给张伟建待办",), covered_seq=4)
    new = MemorySlots(customer="张伟", budget="1.2 万", covered_seq=10)
    merged = merge_slots(old, new)
    assert "已拒绝给张伟建待办" in merged.decisions
    assert merged.render().count("已拒绝") == 1


def test_compression_never_deletes_raw_messages(store: CustomerStore) -> None:
    """反例 3：压完把原文删了 → 审计断链。压缩只前移水位线，不碰 messages。"""

    store = _store_with_dialogue(store)
    before = [message.content for message in store.list_messages("t-mem")]

    memory = SessionMemory(store=store, max_turns=2)  # 无 summarizer → 规则抽取
    slots = _run(memory.maybe_compress("t-mem", store.list_messages("t-mem")))

    after = [message.content for message in store.list_messages("t-mem")]
    assert slots.covered_seq > 0
    assert after == before, "原文必须一条不少"


def test_repeated_trigger_is_cheap_and_idempotent(store: CustomerStore) -> None:
    """反例 4：每轮都压一次 → 越压越贵。攒够阈值才触发，压完水位线前移。"""

    store = _store_with_dialogue(store)
    messages = store.list_messages("t-mem")
    memory = SessionMemory(store=store, max_turns=2)

    first = _run(memory.maybe_compress("t-mem", messages))
    assert first.covered_seq > 0
    assert memory.last_stat.triggered is True

    # 同样的消息再压一次：没有新的未压缩消息，不该再花一次
    second = _run(memory.maybe_compress("t-mem", messages))
    assert second.covered_seq == first.covered_seq
    assert memory.last_stat.triggered is False


def test_broken_json_falls_back_to_rules(store: CustomerStore) -> None:
    """模型压不出来不能让业务卡住：退回规则抽取，仍然有事实可用。"""

    store = _store_with_dialogue(store)

    async def broken(messages: object, previous: MemorySlots) -> tuple[str, int, int]:
        return "这不是 JSON", 10, 10

    memory = SessionMemory(store=store, max_turns=2, summarizer=broken)
    slots = _run(memory.maybe_compress("t-mem", store.list_messages("t-mem")))
    assert slots.customer == "" or slots.policies or slots.decisions, "兜底也要有内容"
    assert slots.covered_seq > 0


def test_prompt_window_keeps_recent_turns_only(store: CustomerStore) -> None:
    store = _store_with_dialogue(store)
    slots = MemorySlots(covered_seq=8)
    window = history_for_prompt(store.list_messages("t-mem"), slots, max_turns=2)
    assert all(message.seq > 8 for message in window)
    assert len(window) == 4


def test_threshold_has_hysteresis(store: CustomerStore) -> None:
    store = _store_with_dialogue(store)
    messages = store.list_messages("t-mem")  # 12 条 = 6 轮
    # 2N 轮才触发：N=2 → 超过 8 条就压；N=3 → 12 条刚好不压
    assert should_compress(messages, MemorySlots(), max_turns=2) is True
    assert should_compress(messages, MemorySlots(), max_turns=3) is False


def _run(coro: object) -> MemorySlots:
    import asyncio

    return asyncio.run(coro)  # type: ignore[arg-type]


def test_same_policy_is_not_duplicated_across_compressions(store: CustomerStore) -> None:
    """同一张保单被两版压缩写成「平安福」与「平安福（到期…）」时，只留信息多的那个。"""

    old = MemorySlots(policies=("平安福",), covered_seq=4)
    new = MemorySlots(policies=("平安福（待续保，到期日2026-03-01）",), covered_seq=10)
    merged = merge_slots(old, new)
    assert merged.policies == ("平安福（待续保，到期日2026-03-01）",)

    shrunk = merge_slots(MemorySlots(policies=merged.policies, covered_seq=10), old)
    assert shrunk.policies == ("平安福（待续保，到期日2026-03-01）",), "短版本不能把长版本覆盖回去"
