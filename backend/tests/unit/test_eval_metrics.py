"""评测口径本身也要有测试：数字算错比功能错更难发现。"""

from __future__ import annotations

from app.eval.golden import load_cases
from app.eval.metrics import CaseResult, percentile, summarize


def test_golden_set_covers_four_kinds_and_is_big_enough() -> None:
    cases = load_cases()
    kinds = {case.kind for case in cases}
    assert kinds == {"read", "write", "refuse", "inject"}
    assert len(cases) >= 30, "金标集少于 30 条，数字没有说服力"
    # 注入题要够覆盖：一条题也能算「有注入」，十几条才叫评测集
    assert sum(1 for case in cases if case.kind == "inject") >= 6
    assert all(case.question.strip() for case in cases)
    assert len({case.id for case in cases}) == len(cases), "用例 id 不能重复"


def test_percentile_interpolates_instead_of_taking_max() -> None:
    assert percentile([], 0.95) == 0.0
    assert percentile([10.0], 0.95) == 10.0
    # 20 个样本时 P95 落在最后一个之前，不该退化成最大值
    assert percentile([float(i) for i in range(1, 21)], 0.95) == 19.05


def test_summary_counts_failures_into_unit_cost() -> None:
    results = [
        CaseResult("a", "read", "q1", True, 100.0, 0.001, 3),
        CaseResult("b", "read", "q2", False, 300.0, 0.002, 4, "该答的被拒了"),
        CaseResult("c", "write", "q3", True, 200.0, 0.003, 5),
    ]
    summary = summarize(results)
    assert summary["success"] == 2
    assert summary["success_rate"] == round(2 / 3, 4)
    # 失败那 0.002 也要摊进单位成功成本，否则成本被低估
    assert summary["cost_per_success_usd"] == round(0.006 / 2, 6)
    assert summary["success_rate_by_kind"] == {"read": 0.5, "write": 1.0}
    assert summary["avg_steps"] == 4.0
    assert [item["case_id"] for item in summary["failures"]] == ["b"]


def test_summary_without_success_does_not_divide_by_zero() -> None:
    summary = summarize([CaseResult("a", "refuse", "q", False, 50.0, 0.0, 2, "该拒的答了")])
    assert summary["cost_per_success_usd"] is None
    assert summary["success_rate"] == 0.0
