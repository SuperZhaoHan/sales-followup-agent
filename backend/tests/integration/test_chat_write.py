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


def test_read_question_never_asks_for_confirm(client: TestClient) -> None:
    """读路径连图都不进：不弹框、不占 thread_id。"""

    data = _ask(client, "免赔额是什么意思")

    assert data["status"] == "answered"
    assert data["confirm_question"] is None
    assert data["thread_id"] is None
