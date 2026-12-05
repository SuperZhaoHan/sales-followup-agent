"""恢复能力：确认框挂在库里，进程重启之后还能看见、还能接着点。

这组用例守的是「重启不是丢状态」：

1. 实例 A 跑到 ``await_confirm`` 停下，A 退出（内存里什么都没了）；
2. 实例 B 用同一个库起来，``GET /v1/tasks/pending`` 还能列出这条线程；
3. B 拿到同一条 ``thread_id`` 继续确认，任务照写，而且**只写一次**。

用两个 ``create_app`` 实例而不是「同一个 client 打两次」，是因为后者证明不了
「换进程还能活」——那只是同一个对象里的两次方法调用。
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

from app.core.config import AppConfig
from app.main import create_app
from app.store.customer_store import CustomerStore

OPERATOR = {"X-Actor-Id": "u-001", "X-Actor-Role": "operator"}
CREATE_ORDER = "帮张伟出一单续保"


def _ask(client: TestClient, text: str) -> dict:
    response = client.post("/v1/chat", json={"messages": [{"role": "user", "content": text}]})
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _pending(client: TestClient) -> list[dict]:
    response = client.get("/v1/tasks/pending")
    assert response.status_code == 200, response.text
    return response.json()["items"]


@pytest.fixture
def second_life(test_settings: AppConfig) -> Iterator[TestClient]:
    """同一个配置再起一次应用：等价于「重启之后」。"""

    with TestClient(create_app(test_settings), raise_server_exceptions=False) as client:
        yield client


def test_pending_thread_is_visible_after_restart(
    test_settings: AppConfig, second_life: TestClient, store_dsn: str
) -> None:
    """A 暂停后退出；B 起来还能列出这条，并且文案与暂停时一模一样。"""

    with TestClient(create_app(test_settings), raise_server_exceptions=False) as first:
        started = _ask(first, CREATE_ORDER)
        assert started["status"] == "awaiting_confirm"
        thread_id = started["thread_id"]
        assert [item["thread_id"] for item in _pending(first)] == [thread_id]

    # 第一个实例已经退出：saver、索引连接、内存里的图全没了
    items = _pending(second_life)
    assert [item["thread_id"] for item in items] == [thread_id]
    assert items[0]["customer_name"] == "张伟"
    assert items[0]["status"] == "awaiting_confirm"
    assert items[0]["last_node"] == "await_confirm"

    detail = second_life.get(f"/v1/tasks/pending/{thread_id}")
    assert detail.status_code == 200, detail.text
    body = detail.json()
    assert body["question"] == started["confirm_question"], "恢复出来的文案不许重写一遍"
    assert body["customer_name"] == "张伟"
    assert body["expires_in_seconds"] is not None
    assert body["expires_in_seconds"] > 0, "TTL 从暂停那一刻算，不是从这次查询算"

    store = CustomerStore(store_dsn).open()
    try:
        before = store.count_assets()
    finally:
        store.close()

    confirmed = second_life.post(
        "/v1/tasks/confirm",
        json={"thread_id": thread_id, "approved": True},
        headers=OPERATOR,
    )
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["status"] == "confirmed"

    # 保单落在业务库里，且正好多一张
    store = CustomerStore(store_dsn).open()
    try:
        assert store.count_assets() == before + 1
    finally:
        store.close()

    # 已经点过了，就不该再挂在「待确认」列表上
    assert _pending(second_life) == []


def test_rejected_thread_leaves_the_pending_list(
    test_settings: AppConfig, second_life: TestClient
) -> None:
    """拒绝也是一次确定的结局：线程退出待确认列表，保单一张都不写。"""

    with TestClient(create_app(test_settings), raise_server_exceptions=False) as first:
        thread_id = _ask(first, CREATE_ORDER)["thread_id"]

    rejected = second_life.post(
        "/v1/tasks/confirm",
        json={"thread_id": thread_id, "approved": False},
        headers=OPERATOR,
    )
    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["status"] == "rejected"
    assert _pending(second_life) == []


def test_unknown_thread_detail_is_404(second_life: TestClient) -> None:
    """没在等人的线程返回 404：客户端据此知道该刷新列表，而不是以为拿到了空确认框。"""

    response = second_life.get("/v1/tasks/pending/nope-not-exists")
    assert response.status_code == 404
    assert response.json()["error"]["details"]["code"] == "NO_PENDING"
