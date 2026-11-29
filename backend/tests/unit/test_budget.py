"""单任务预算的判定：先刹步数还是先刹金额，边界是 ``>=`` 还是 ``>``，都要可断言。"""

from __future__ import annotations

from app.agent.budget import (
    BUDGET_EXCEEDED,
    MAX_STEPS_EXCEEDED,
    TaskBudget,
    budget_message,
    stop_reason,
)


def test_steps_limit_is_checked_before_money() -> None:
    """两样都超时先报步数：步数是确定事实，金额可能只是某一轮贵。"""

    budget = TaskBudget(max_steps=2, max_cost_usd=0.001)
    assert stop_reason(budget, steps=2, spent_usd=0.01) == MAX_STEPS_EXCEEDED


def test_money_limit_counts_the_next_call_reserve() -> None:
    """第一笔调用前已花是 0，必须靠预留额拦住；否则预算只能事后统计。"""

    budget = TaskBudget(max_steps=6, max_cost_usd=0.01, assumed_call_cost_usd=0.002)
    assert stop_reason(budget, steps=0, spent_usd=0.0) is None
    assert stop_reason(budget, steps=1, spent_usd=0.0081) == BUDGET_EXCEEDED
    assert stop_reason(budget, steps=1, spent_usd=0.0079) is None


def test_none_cost_means_steps_only() -> None:
    budget = TaskBudget(max_steps=6, max_cost_usd=None, assumed_call_cost_usd=0.5)
    assert stop_reason(budget, steps=1, spent_usd=99.0) is None


def test_message_reports_spent_and_limit() -> None:
    text = budget_message(BUDGET_EXCEEDED, steps=1, spent_usd=0.0123, limit_usd=0.01)
    assert "$0.012300" in text and "$0.010000" in text
    step_text = budget_message(MAX_STEPS_EXCEEDED, steps=3, spent_usd=0.0, limit_usd=None)
    assert "3 步" in step_text and "$0.000000" in step_text
