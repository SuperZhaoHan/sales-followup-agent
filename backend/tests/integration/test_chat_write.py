"""单入口：聊天框一句话进来，写动作转图，确认后落库。

这组用例守的是「入口不分家」：前端只调 ``/v1/chat``，
拿到 ``thread_id`` + ``confirm_question`` 再回 ``/v1/tasks/confirm``，
中间没有第二条发起路由。
"""

from __future__ import annotations

from fastapi.testclient import TestClient

OPERATOR = {"X-Actor-Id": "u-001", "X-Actor-Role": "operator"}


def _ask(client: TestClient, text: str, thread_id: str | None = None) -> dict:
    body: dict = {"messages": [{"role": "user", "content": text}]}
    if thread_id:
        body["thread_id"] = thread_id
    response = client.post("/v1/chat", json=body)
    assert response.status_code == 200, response.text
    return response.json()["data"]


def test_write_intent_goes_to_graph_and_asks_for_confirm(client: TestClient) -> None:
    data = _ask(client, "给张伟建个提醒，下周三续保")

    assert data["status"] == "awaiting_confirm"
    assert data["confirm_question"], "停机必须把确认框原样交回去"
    assert "张伟" in data["confirm_question"]
    assert data["llm_called"] is False, "写动作不该先让模型说一遍"
    assert data["thread_id"]


def test_confirm_with_same_thread_id_writes_the_task(client: TestClient) -> None:
    data = _ask(client, "给张伟建个提醒，下周三续保")

    confirmed = client.post(
        "/v1/tasks/confirm",
        json={"thread_id": data["thread_id"], "approved": True},
        headers=OPERATOR,
    )

    assert confirmed.status_code == 200, confirmed.text
    # 确认端点返回的是裸 ConfirmResponse，不带 data 信封：它不产内容，只报结果
    body = confirmed.json()
    assert body["status"] == "confirmed"
    assert body["task_id"].startswith("tk-")


def test_read_question_answers_without_confirm(client: TestClient) -> None:
    """读走的是同一个循环，但不该弹框；thread_id 照给，便于把后续追问接上去。"""

    data = _ask(client, "免赔额是什么意思")

    assert data["status"] == "answered"
    assert data["confirm_question"] is None
    assert data["thread_id"], "读也要有会话钥匙，否则下一句接不上"
    assert data["retrieved"] is not None, "知识类必须真的检索过"


def test_delete_after_create_goes_through_same_entry(client: TestClient) -> None:
    """同一条链走两次：建完紧接着删，删也必须先停在确认框上，不能直接删。"""

    created = _ask(client, "给张伟建个提醒，下周三续保")
    client.post(
        "/v1/tasks/confirm",
        json={"thread_id": created["thread_id"], "approved": True},
        headers=OPERATOR,
    )

    deletion = _ask(client, "把张伟那条待办删了")
    assert deletion["status"] == "awaiting_confirm", "删除必须走确认，不能一句话就删"
    assert "撤销任务" in deletion["confirm_question"]

    confirmed = client.post(
        "/v1/tasks/confirm",
        json={"thread_id": deletion["thread_id"], "approved": True},
        headers=OPERATOR,
    )
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["status"] == "confirmed"


def test_stream_entry_also_routes_write_to_graph(client: TestClient) -> None:
    """前端默认勾着「流式」，写动作在流式入口也必须转图，不能只改非流式。"""

    response = client.post(
        "/v1/chat/stream",
        json={"messages": [{"role": "user", "content": "给张伟建个提醒，下周三续保"}]},
    )

    assert response.status_code == 200
    text = response.text
    assert "awaiting_confirm" in text, text
    assert "thread_id" in text
