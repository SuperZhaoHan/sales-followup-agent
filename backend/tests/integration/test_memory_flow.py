"""记忆压缩的集成验收：真的聊 6 轮，库里的水位线、原文、回答都要对得上。

这轮用 ``test`` 配置（fake 模型）——fake 模型不会返回合法 JSON，
所以这条用例同时验证「压缩失败退回规则抽取」不会把请求打挂。
"""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

TURNS: tuple[str, ...] = (
    "理赔需要准备哪些材料",
    "等待期一般是多久",
    "犹豫期内退保能全退吗",
    "免赔额是多少",
    "宽限期有多久",
    "保单贷款最多能贷多少",
    "复效需要什么条件",
)


def _ask(client: TestClient, text: str, thread_id: str) -> dict:
    response = client.post(
        "/v1/chat", json={"messages": [{"role": "user", "content": text}], "thread_id": thread_id}
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]


def test_long_thread_gets_compressed_without_losing_raw_text(
    client: TestClient, app: FastAPI
) -> None:
    thread = "t-memory-flow"
    for index, question in enumerate(TURNS, start=1):
        data = _ask(client, question, thread)
        assert data["status"] == "answered"

        store = app.state.store
        messages = store.list_messages(thread)
        assert len(messages) == index * 2, "一问一答两条，原文一条不能少"

    # 阈值是 5 轮：第 6 轮累积到 10 条刚好不够，第 7 轮才越过水位线压一次
    memory = app.state.store.get_thread_memory(thread)
    assert memory is not None
    assert memory.covered_seq > 0
    assert memory.chars_covered > 0

    # 压缩只前移水位线：原文仍然是 12 条
    assert len(app.state.store.list_messages(thread)) == len(TURNS) * 2


def test_short_thread_is_not_compressed(client: TestClient, app: FastAPI) -> None:
    thread = "t-memory-short"
    _ask(client, "理赔流程怎么算", thread)
    _ask(client, "那需要哪些材料", thread)
    assert app.state.store.get_thread_memory(thread) is None, "没到阈值不该产生压缩成本"
