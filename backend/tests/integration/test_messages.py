"""对话流水（messages）：直答与写动作必须落在同一条会话里，且写失败不挡回答。"""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient

OPERATOR = {"X-Actor-Id": "u-001", "X-Actor-Role": "operator"}


def _ask(client: TestClient, text: str, thread_id: str | None = None) -> dict:
    body: dict = {"messages": [{"role": "user", "content": text}]}
    if thread_id:
        body["thread_id"] = thread_id
    response = client.post("/v1/chat", json=body)
    assert response.status_code == 200, response.text
    return response.json()["data"]


def test_read_turn_keeps_evidence_in_meta(app: FastAPI, client: TestClient) -> None:
    """直答也要留痕，而且 meta 里要能回答「它凭什么这么答」。"""

    data = _ask(client, "百万医疗的免赔额是多少", "t-msg-read")
    store = app.state.store

    messages = store.list_messages("t-msg-read")
    assert [message.role for message in messages] == ["user", "assistant"]
    assert messages[0].content == "百万医疗的免赔额是多少"
    assert messages[1].content == data["text"]

    meta = messages[1].meta
    assert "retrieved" in meta, "召回证据必须留，否则答错无法复现"
    assert meta["model"] and meta["latency_ms"] is not None
    assert meta["refused"] is data["refused"]
    assert meta["llm_called"] is data["llm_called"]


def test_one_thread_links_read_then_write_then_confirm(app: FastAPI, client: TestClient) -> None:
    """同一个 thread_id：问 → 答 → 让它建任务 → 确认，五条消息要能串成一条线。"""

    _ask(client, "免赔额是什么意思", "t-msg-chain")
    write = _ask(client, "给张伟建个提醒，下周三续保", "t-msg-chain")
    confirmed = client.post(
        "/v1/tasks/confirm",
        json={"thread_id": "t-msg-chain", "approved": True},
        headers=OPERATOR,
    )
    assert confirmed.status_code == 200, confirmed.text

    messages = app.state.store.list_messages("t-msg-chain")
    assert [message.seq for message in messages] == [1, 2, 3, 4, 5], "序号必须连续"
    assert [message.role for message in messages] == [
        "user",
        "assistant",
        "user",
        "assistant",
        "system",
    ]
    assert messages[3].content == write["confirm_question"]
    assert messages[4].content.startswith("已执行：tk-")


def test_long_question_is_not_truncated(app: FastAPI, client: TestClient) -> None:
    """原文不截断：截断就等于把审计证据改成摘要。"""

    long_question = "我想问一下关于百万医疗险的免赔额" + "，还有等待期" * 40 + "。"
    _ask(client, long_question, "t-msg-long")

    messages = app.state.store.list_messages("t-msg-long")
    assert messages[0].content == long_question
    assert len(messages[0].content) > 200


def test_stream_read_also_records(app: FastAPI, client: TestClient) -> None:
    """流式和普通请求是两条代码分支，漏一个就有一条会话查不到。"""

    response = client.post(
        "/v1/chat/stream",
        json={
            "thread_id": "t-msg-stream",
            "messages": [{"role": "user", "content": "百万医疗的免赔额是多少"}],
        },
    )
    assert response.status_code == 200

    messages = app.state.store.list_messages("t-msg-stream")
    assert [message.role for message in messages] == ["user", "assistant"]
    assert messages[1].meta["channel"] == "stream"


def test_stream_write_also_records(app: FastAPI, client: TestClient) -> None:
    """写动作在流式里只发一帧 awaiting_confirm，但会话里必须留两条。"""

    client.post(
        "/v1/chat/stream",
        json={
            "thread_id": "t-msg-stream-write",
            "messages": [{"role": "user", "content": "给张伟建个提醒，下周三续保"}],
        },
    )

    messages = app.state.store.list_messages("t-msg-stream-write")
    assert [message.role for message in messages] == ["user", "assistant"]
    assert messages[1].meta["status"] == "awaiting_confirm"
    assert messages[1].meta["channel"] == "stream"


def test_message_write_failure_does_not_break_answer(
    app: FastAPI, client: TestClient, monkeypatch: Any
) -> None:
    """存储故障时回答照给：审计做不了，不能让业务也做不了。"""

    store = app.state.store

    def boom(**_: object) -> str:
        raise RuntimeError("disk full")

    monkeypatch.setattr(store, "append_message", boom)

    data = _ask(client, "免赔额是什么意思", "t-msg-fail")

    assert data["status"] == "answered", "留痕失败不该改变 HTTP 结果"
    assert data["text"]


def test_confirm_message_keeps_tenant(app: FastAPI, client: TestClient) -> None:
    """同一会话的三次落库要属于同一个租户，尤其是确认回调那一条。"""

    created = client.post(
        "/v1/chat",
        json={
            "messages": [{"role": "user", "content": "给张伟建个提醒，下周三续保"}],
            "thread_id": "t-msg-tenant",
            "tenant_id": "acme",
        },
    )
    assert created.status_code == 200, created.text

    confirmed = client.post(
        "/v1/tasks/confirm",
        json={"thread_id": "t-msg-tenant", "approved": True, "tenant_id": "acme"},
        headers=OPERATOR,
    )
    assert confirmed.status_code == 200, confirmed.text

    messages = app.state.store.list_messages("t-msg-tenant")
    assert messages[-1].role == "system"
    assert {message.tenant_id for message in messages} == {"acme"}, "确认那条不能丢租户"
