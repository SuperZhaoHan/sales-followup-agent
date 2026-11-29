"""3.4 验收（集成）：超步数 / 超金额两种刹车都不再调模型，响应里如实带已花费用。

判定必须落在「模型没被调用」上：只断言 ``stop_reason`` 不够——
文案对了但模型还是跑了一遍，钱照样花了。
"""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.config import AppConfig
from app.main import create_app

READ_QUESTION = "理赔流程怎么算"


def _client_with(settings: AppConfig, **agent_overrides: object) -> tuple[TestClient, FastAPI]:
    overridden = settings.model_copy(
        update={"agent": settings.agent.model_copy(update=agent_overrides)}
    )
    app = create_app(overridden)
    return TestClient(app, raise_server_exceptions=False), app


def _ask(client: TestClient, text: str, thread_id: str) -> dict:
    response = client.post(
        "/v1/chat", json={"messages": [{"role": "user", "content": text}], "thread_id": thread_id}
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]


def test_steps_limit_stops_before_the_model_call(test_settings: AppConfig) -> None:
    client, app = _client_with(test_settings, max_steps=2)
    with client:
        data = _ask(client, READ_QUESTION, "t-budget-steps")
        runs = app.state.store.runs_for(data["trace_id"])

    assert data["stop_reason"] == "max_steps_exceeded"
    assert data["llm_called"] is False, "刹车之后又调了模型，等于没刹"
    assert "步数上限" in data["text"]
    assert data["spent_usd"] == 0.0
    assert [run.node for run in runs] == ["classify_intent", "retrieve_knowledge", "answer"]


def test_cost_limit_stops_before_the_model_call(test_settings: AppConfig) -> None:
    client, _ = _client_with(test_settings, max_cost_usd_per_task=0.0)
    with client:
        data = _ask(client, READ_QUESTION, "t-budget-cost")

    assert data["stop_reason"] == "budget_exceeded"
    assert data["llm_called"] is False
    assert "上限" in data["text"] and "$0.000000" in data["text"]
    assert data["spent_usd"] == 0.0


def test_default_limits_do_not_interfere(test_settings: AppConfig) -> None:
    """默认 6 步、无金额上限：正常读一轮必须照常答，不能因为装了刹车就答不了。"""

    client, _ = _client_with(test_settings)
    with client:
        data = _ask(client, "你好", "t-budget-normal")

    assert data["stop_reason"] not in {"budget_exceeded", "max_steps_exceeded"}
    assert data["llm_called"] is True
    assert data["spent_usd"] >= 0.0
    assert "spent_usd" in data
