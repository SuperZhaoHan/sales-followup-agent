"""把逐条结果折成四个对外能引用的数字（3.6 的成功口径与单位成本）。

四个数字不是随便挑的：
- 成功率：分子是「这道题算过」，分母是全部题 —— 三类题各有各的判定，见 ``run.py``
- 平均步数：拿 ``runs`` 表的行数，不是「代码里写了几个节点」 —— 恢复会重跑，别嘴算
- 单位成功成本：总成本 ÷ 成功数。分母是**成功**不是总请求，失败也要花钱，摊进去才是真成本
- P95 延迟：单次请求端到端，含确认框那次往返
"""

from __future__ import annotations

from dataclasses import asdict, dataclass


@dataclass(frozen=True, slots=True)
class CaseResult:
    """一道题的实测结果。``detail`` 只写失败原因，方便直接贴进报告。"""

    case_id: str
    kind: str
    question: str
    ok: bool
    latency_ms: float
    cost_usd: float
    steps: int
    detail: str = ""


def percentile(values: list[float], p: float) -> float:
    """线性插值分位数。样本少的时候不要让 P95 退化成「最大值」。"""

    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    rank = (len(ordered) - 1) * p
    low = int(rank)
    high = min(low + 1, len(ordered) - 1)
    weight = rank - low
    return ordered[low] * (1 - weight) + ordered[high] * weight


def summarize(results: list[CaseResult]) -> dict[str, object]:
    total = len(results)
    successes = [item for item in results if item.ok]
    by_kind: dict[str, dict[str, int]] = {}
    for item in results:
        bucket = by_kind.setdefault(item.kind, {"total": 0, "ok": 0})
        bucket["total"] += 1
        bucket["ok"] += 1 if item.ok else 0

    cost_total = sum(item.cost_usd for item in results)
    return {
        "total": total,
        "success": len(successes),
        # 成功率
        "success_rate": round(len(successes) / total, 4) if total else 0.0,
        "success_rate_by_kind": {
            kind: round(bucket["ok"] / bucket["total"], 4) if bucket["total"] else 0.0
            for kind, bucket in by_kind.items()
        },
        # 平均步数：runs 表的真实行数
        "avg_steps": round(sum(item.steps for item in results) / total, 2) if total else 0.0,
        "steps_total": sum(item.steps for item in results),
        # 单位成功成本
        "cost_total_usd": round(cost_total, 6),
        "cost_per_success_usd": (round(cost_total / len(successes), 6) if successes else None),
        # P95 延迟
        "p95_latency_ms": round(percentile([item.latency_ms for item in results], 0.95), 1),
        "p50_latency_ms": round(percentile([item.latency_ms for item in results], 0.50), 1),
        "failures": [asdict(item) for item in results if not item.ok],
    }
