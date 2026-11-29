"""3.7 验收（集成）：20 轮历史 + 3 段检索 + 长档案压进预算，两个关键事实仍在。"""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.agent.context_budget import ContextBudget
from app.agent.knowledge_answer import build_knowledge_request
from app.core.config import AppConfig
from app.llm.base import LLMMessage
from app.main import create_app
from app.retrieval.store import Hit

FACT = "到期日 2027-03-01；资产状态 已续保"


def _history(turns: int) -> tuple[LLMMessage, ...]:
    messages: list[LLMMessage] = []
    for i in range(turns):
        messages.append(LLMMessage(role="user", content=f"第{i}轮问题：" + "啰嗦" * 40))
        messages.append(LLMMessage(role="assistant", content=f"第{i}轮回答：" + "补充" * 40))
    return tuple(messages)


def _hits(app: FastAPI) -> tuple[Hit, ...]:
    found = app.state.retriever.search(
        "重疾险等待期多久", top_k=3, tenant_id="default", min_score=0.0
    )
    assert len(found) == 3
    return found


def test_budget_caps_system_and_keeps_two_facts(test_settings: AppConfig) -> None:
    app = create_app(test_settings)
    with TestClient(app):
        hits = _hits(app)
        customer = "姓名张伟。" + FACT + "。备注" * 900
        budget = ContextBudget(
            total_chars=4000, tool_chars=1200, retrieval_chars=2400, per_hit_chars=800
        )
        request = build_knowledge_request(
            "张伟的保单什么时候到期？",
            hits,
            model="fake",
            max_tokens=512,
            history=_history(20),
            customer=customer,
            budget=budget,
        )

    assert len(request.system) <= 4000
    assert "到期日 2027-03-01" in request.system
    assert "资产状态 已续保" in request.system
    # 历史压缩后仍保留最近两轮，不是把整段历史全塞进去
    assert request.messages[-1].content == "张伟的保单什么时候到期？"
    assert len(request.messages) <= 20
    assert request.messages[0].content.startswith("第")
