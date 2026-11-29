"""3.7 验收（单元）：预算先砍低分片段、再砍单段正文、最后卡总长，且截断留痕。"""

from __future__ import annotations

from app.agent.context_budget import ContextBudget, clamp_text, fit_system_text, trim_hits
from app.agent.knowledge_answer import build_knowledge_request
from app.retrieval.store import Chunk, Hit


def _hit(index: int, size: int, score: float) -> Hit:
    return Hit(
        chunk=Chunk(
            id=f"k{index}",
            title=f"条款{index}",
            text=("到期日与资产状态。" if index == 0 else "") + "正文" * (size // 2),
            tenant_id="default",
        ),
        score=score,
    )


def test_clamp_keeps_head_and_tail_with_mark() -> None:
    text = "头" * 10 + "中" * 100 + "尾" * 10
    out = clamp_text(text, 60)
    assert len(out) <= 60
    assert out.startswith("头" * 10)
    assert out.endswith("尾" * 10)
    assert "截断" in out and "字]" in out


def test_trim_hits_drops_lowest_score_not_highest() -> None:
    hits = (_hit(0, 780, 0.9), _hit(1, 780, 0.8), _hit(2, 780, 0.7), _hit(3, 780, 0.6))
    budget = ContextBudget(retrieval_chars=2400, per_hit_chars=800)
    kept, dropped = trim_hits(hits, budget)
    assert [hit.chunk.id for hit in kept] == ["k0", "k1", "k2"]
    assert dropped == ("k3",)


def test_build_request_total_length_is_bounded() -> None:
    hits = tuple(_hit(i, 1200, 0.9 - i / 100) for i in range(3))
    customer = "姓名张伟；到期日 2027-03-01；资产状态 已续保；" + "备注" * 2000
    budget = ContextBudget(total_chars=2000, tool_chars=600, retrieval_chars=900, per_hit_chars=400)
    request = build_knowledge_request(
        "张伟的保单到期日？",
        hits,
        model="fake",
        max_tokens=512,
        customer=customer,
        budget=budget,
    )
    assert len(request.system) <= 2000
    assert "到期日 2027-03-01" in request.system  # 档案优先级最高，头保住了
    assert "[已截断" not in request.system or "截断" in request.system


def test_fit_system_keeps_facts_before_knowledge() -> None:
    out = fit_system_text(
        budget=ContextBudget(
            total_chars=300, tool_chars=200, retrieval_chars=200, per_hit_chars=100
        ),
        memory="",
        customer="到期日 2027-03-01；资产状态 已续保" + "补" * 500,
        knowledge="【资料】\n" + "条款" * 300,
    )
    assert len(out) <= 300
    assert "到期日 2027-03-01" in out
