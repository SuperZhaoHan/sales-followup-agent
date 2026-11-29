"""直答接检索的接口级验收：三条用例覆盖三种分流结果。

1. 知识类 → 走检索，返回里能看见查到了哪几条；
2. 闲聊 → 不检索（retrieved=None），证明分流没把每条闲聊都拖慢；
3. 知识库没有 → 拒答 + llm_called=False + usage 全 0，证明"不编"是本地决定的。
"""

from __future__ import annotations


def _post(client, text: str) -> dict:
    response = client.post("/v1/chat", json={"messages": [{"role": "user", "content": text}]})
    assert response.status_code == 200, response.text
    return response.json()["data"]


def test_knowledge_question_goes_through_retrieval(client) -> None:
    data = _post(client, "百万医疗的免赔额是多少")
    assert data["retrieved"], "知识类问题必须带上召回结果"
    assert data["retrieved"][0]["label"] == "K1"
    assert data["retrieved"][0]["score"] > 0
    assert data["llm_called"] is True
    assert data["refused"] is False


def test_chitchat_does_not_retrieve(client) -> None:
    data = _post(client, "你好")
    # None 与 [] 语义不同：None = 这次没走检索，[] = 走了但没召回
    assert data["retrieved"] is None
    assert data["llm_called"] is True


def test_no_answer_refuses_without_calling_model(client) -> None:
    data = _post(client, "你们家去年理赔率是多少")
    assert data["refused"] is True
    assert data["retrieved"] == []
    assert data["llm_called"] is False
    assert data["usage"]["total_tokens"] == 0
    assert data["usage"]["cost_usd"] == 0.0
    assert data["stop_reason"] == "refused"
