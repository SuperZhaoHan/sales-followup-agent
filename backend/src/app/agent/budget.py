"""单任务预算刹车：在调模型之前先问「这活还该干吗」。

为什么不在调用之后扣费：钱已经花了，刹车要刹在花钱之前。检查点放在读路径的
``answer`` 节点，也就是唯一一次模型调用之前。

为什么不能只看「已花多少」：第一次调用前已花永远是 0，再紧的预算也拦不住第一笔，
预算就退化成事后统计。所以每次判断都加上一笔 ``assumed_call_cost_usd``——
按真实调用均价留的预留额，宁可早停一次，也不先花完再报超。
"""

from __future__ import annotations

from dataclasses import dataclass

MAX_STEPS_EXCEEDED = "max_steps_exceeded"
BUDGET_EXCEEDED = "budget_exceeded"


@dataclass(frozen=True, slots=True)
class TaskBudget:
    """一次任务的上限。``max_cost_usd=None`` 表示不设金额上限，只限步数。

    ``assumed_call_cost_usd`` 是下一次模型调用的预留额（默认取真机实测均价尺度），
    只在设了金额上限时参与判断。
    """

    max_steps: int = 6
    max_cost_usd: float | None = None
    assumed_call_cost_usd: float = 0.0002


def stop_reason(budget: TaskBudget, *, steps: int, spent_usd: float) -> str | None:
    """返回该停的原因；不该停返回 ``None``。

    ``steps`` 是本节点执行前**已落库**的节点行数：正在跑的这一步还没记账，
    所以用 ``>=`` 判断——剩最后一步额度时就不该再开一次模型调用。
    金额同理：已花 + 本次预留 ≥ 上限就停。
    """

    if budget.max_steps >= 1 and steps >= budget.max_steps:
        return MAX_STEPS_EXCEEDED
    if budget.max_cost_usd is not None:
        projected = spent_usd + budget.assumed_call_cost_usd
        if projected >= budget.max_cost_usd:
            return BUDGET_EXCEEDED
    return None


def budget_message(reason: str, *, steps: int, spent_usd: float, limit_usd: float | None) -> str:
    """给用户的一句实话：停在哪、已经花了多少、上限是多少。不编「稍后再试」。"""

    spent = f"${spent_usd:.6f}"
    if reason == BUDGET_EXCEEDED:
        limit = "未设置" if limit_usd is None else f"${limit_usd:.6f}"
        return (
            f"这次任务的花费已达到单任务上限（已花 {spent}，上限 {limit}），我先停下，不再调模型。"
        )
    return f"这次任务已走 {steps} 步，达到步数上限，我先停下；目前花费 {spent}。"
