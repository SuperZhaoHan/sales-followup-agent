"""意图识别：先规则，后模型。

当前用关键词规则做第一层判断，因为它确定、可测、零成本；
接真模型后加一层兜底，规则命不中才调模型——顺序不能反，
反了就会变成「每句话都花一次 token 去判断意图」。

规则的顺序有意义：一条消息里同时出现「建个待办」和「这个客户」时，
应按创建任务处理，所以 ``create_task`` 排在最前面。

关键词支持 ``建+保单`` 这种**共现写法**：``+`` 两侧都要出现才算命中。
纯子串写法在中间插词时会失效——「建**张**续保保单」不含「建保单」，
但含「建」也含「保单」，共现写法能命中；反过来「张伟的保单在哪」
只有「保单」没有「建」，不会被写意图抓走。
"""

from __future__ import annotations

from collections.abc import Mapping

from app.agent.state import Intent
from app.core.errors import ValidationError

INTENT_KEYWORDS: dict[Intent, tuple[str, ...]] = {
    # 「不用提醒我了」里含「提醒我」，所以删除类必须排在创建前面
    Intent.DELETE_TASK: (
        "删了",
        "撤了",
        "删掉",
        "删除",
        "撤销",
        "撤掉",
        "撤回",
        "作废",
        "取消待办",
        "不用提醒",
    ),
    # 写动作是「出单」：线索本来就有跟进任务，再建一条待办等于原地打转
    Intent.CREATE_ORDER: (
        "出单",
        "出一单",
        "出个单",
        "开单",
        "下单",
        "生成保单",
        "建保单",
        "加保单",
        "建+保单",
        "加+保单",
        "新增+保单",
        "新投保",
        "加保",
    ),
    # 「保单」「资产」不裸放：会把「保单现金价值怎么算」这种条款题抢成查客户。
    # 共现只管「谁、有几张、到没到期」。词表真源是 domain pack 的 intents.yaml，这份是兜底。
    Intent.ASK_CUSTOMER: (
        "客户",
        "线索",
        "什么阶段",
        "到期",
        "保单+哪",
        "保单+到期",
        "保单+有",
        "保单+几张",
        "保单+状态",
        "名下+保单",
        "资产+多少",
        "跟进到哪",
    ),
    Intent.ASK_KNOWLEDGE: (
        "条款",
        "理赔",
        "怎么算",
        "知识",
        "流程",
        "话术",
        "什么意思",
        "赔不赔",
        "健康告知",
        "豁免",
        "退保",
        "后果",
        "差在哪",
        "区别",
        "需要哪些",
        "材料",
        "保障范围",
        "保障什么",
        "保什么",
        "现金价值",
        "除外责任",
        "责任",
        "赔付比例",
    ),
}


def _match(keyword: str, text: str) -> bool:
    """``a+b`` 表示 a、b 都要出现；不含 ``+`` 时就是普通子串匹配。"""

    if "+" in keyword:
        return all(part in text for part in keyword.split("+") if part)
    return keyword in text


_QUESTION_MARKERS = ("为什么", "怎么", "是不是", "能不能", "吗", "?", "？")
_IMPERATIVES = ("帮我", "给我", "出单", "投保", "下单", "生成", "建个", "删了", "删掉")
_WRITE_INTENTS = ("create_order", "delete_task")


def _is_pure_question(text: str) -> bool:
    """疑问句且没有祈使词：问「为什么不建」不等于「去建」。

    为什么需要这条：``建+待办`` 这种共现写法会把「为什么不给他建续保待办」抓成写意图，
    结果用户只是追问，系统却弹确认框。写意图必须带祈使，问句默认不算。
    """

    return any(marker in text for marker in _QUESTION_MARKERS) and not any(
        word in text for word in _IMPERATIVES
    )


def classify_intent(
    text: str,
    intents: Mapping[str, tuple[str, ...]] | None = None,
) -> Intent:
    """返回意图；空文本直接报错，不返回 ``chitchat``。

    空消息如果归成闲聊，会静默消耗一次模型调用，而且日志里看不出异常。

    ``intents`` 传 domain pack 的词表（``pack.intents``）；
    不传时用下面这份保险默认词表，只为兼容老调用方与单测。
    运行时必须传 pack 的——换行业零代码，靠的就是这一层注入。
    """

    normalized = text.strip()
    if not normalized:
        raise ValidationError("任务描述不能为空", details={"field": "task"})

    table = intents if intents is not None else INTENT_KEYWORDS
    skip_write = _is_pure_question(normalized)
    for name, keywords in table.items():
        if skip_write and name in _WRITE_INTENTS:
            continue
        if any(_match(keyword, normalized) for keyword in keywords):
            return Intent(name)
    return Intent.CHITCHAT
