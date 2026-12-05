"""3.1 验收（集成）：真实接口跑一轮对话，轨迹要能被一句 ``WHERE trace_id`` 捞全。

三条断言：
1. 响应里的 ``trace_id`` 能查到这次请求走的每个节点，且序列符合图的连边；
2. 轨迹里 token 之和等于响应里的 usage 总数（增量记账对得上）；
3. 确认是一次独立请求：``commit_order`` 有自己的一行，且轨迹号与写请求不同。
"""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.store.customer_store import CustomerStore

OPERATOR = {"X-Actor-Id": "u-001", "X-Actor-Role": "operator"}
READ_QUESTION = "理赔流程怎么算"
WRITE_TEXT = "帮张伟出一单续保"


def _ask(client: TestClient, text: str, thread_id: str) -> dict:
    response = client.post(
        "/v1/chat", json={"messages": [{"role": "user", "content": text}], "thread_id": thread_id}
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]


def test_read_turn_trace_matches_the_graph(client: TestClient, app: FastAPI) -> None:
    data = _ask(client, READ_QUESTION, "t-run-read")
    trace_id = data["trace_id"]
    assert trace_id.startswith("tr-")

    runs = app.state.store.runs_for(trace_id)
    assert [run.node for run in runs] == ["classify_intent", "retrieve_knowledge", "answer"]
    assert [run.tool for run in runs] == [None, "knowledge_search", None]
    assert sum(run.tokens for run in runs) == data["usage"]["total_tokens"]
    assert all(run.status == "ok" for run in runs)


def test_messages_meta_carries_the_same_trace(client: TestClient, app: FastAPI) -> None:
    """同一轮对话，接口响应与库里留痕必须是同一个轨迹号，否则两边对不上账。"""

    data = _ask(client, READ_QUESTION, "t-run-meta")
    runs = app.state.store.runs_for(data["trace_id"])
    assert runs, "轨迹行没落库，meta 里的 trace_id 就成了死链"

    messages = app.state.store.list_messages("t-run-meta")
    assert messages[1].meta["trace_id"] == data["trace_id"]


def test_write_turn_stops_before_commit(client: TestClient, app: FastAPI) -> None:
    data = _ask(client, WRITE_TEXT, "t-run-write")
    assert data["status"] == "awaiting_confirm"

    runs = app.state.store.runs_for(data["trace_id"])
    assert [run.node for run in runs] == [
        "classify_intent",
        "fetch_customer",
        "retrieve_knowledge",
        "draft_advice",
        "await_confirm",
    ]
    assert runs[1].tool == "customer_profile"
    # 暂停不是失败：人工确认还没发生，这一行必须是 ok
    assert runs[-1].status == "ok"
    assert not [run for run in runs if run.node == "commit_order"], "确认前不许有落库节点"


def test_confirm_is_its_own_trace(client: TestClient, app: FastAPI) -> None:
    write = _ask(client, WRITE_TEXT, "t-run-confirm")
    confirmed = client.post(
        "/v1/tasks/confirm",
        json={"thread_id": "t-run-confirm", "approved": True},
        headers=OPERATOR,
    )
    assert confirmed.status_code == 200, confirmed.text

    runs = app.state.store.runs_for_thread("t-run-confirm")
    commit = [run for run in runs if run.node == "commit_order"]
    assert len(commit) == 1
    assert commit[0].tool == "create_order"
    assert commit[0].trace_id != write["trace_id"], "确认是独立请求，不该复用写请求的轨迹号"


def test_failed_node_is_visible_in_trace(client: TestClient, app: FastAPI) -> None:
    """删除路径没有可撤销的待办时会抛业务错，轨迹里该留一条 error 行。

    这类「操作直接失败」过去只有日志，事后查不到是哪一步挡住的。
    """

    response = client.post(
        "/v1/chat",
        json={
            "messages": [{"role": "user", "content": "把张伟的待办删了"}],
            "thread_id": "t-run-err",
        },
    )
    runs = app.state.store.runs_for_thread("t-run-err")

    assert [run.node for run in runs] == ["classify_intent", "resolve_target"]
    assert runs[-1].status == "error"
    assert response.status_code >= 400, "业务错要回给用户，不能假装成功"


def test_order_lifecycle_is_queryable_by_task_id(
    client: TestClient, app: FastAPI, store_dsn: str
) -> None:
    """出单与撤销两次请求，各自的轨迹能按单据号捞全，而且两条线互不串。

    出单的号是 ``po-``、撤销的号是 ``tk-``，两者都落在 ``runs.task_id`` 这一列
    （列名沿用历史叫法），所以这里分别按两个号各查一次。
    """

    _ask(client, WRITE_TEXT, "t-run-life")
    created = client.post(
        "/v1/tasks/confirm",
        json={"thread_id": "t-run-life", "approved": True},
        headers=OPERATOR,
    )
    assert created.status_code == 200, created.text
    order_id = created.json()["order_id"]
    assert order_id.startswith("po-")

    rows = app.state.store.runs_for_task(order_id)
    assert [run.tool for run in rows] == ["create_order"]

    # 撤销撤的是待办：出单不会顺手建任务，所以这里先灌一条
    store = CustomerStore(store_dsn).open()
    try:
        store.add_task(customer_name="张伟", title="续保回访", dedupe_key="runs-life-1")
    finally:
        store.close()

    _ask(client, "把张伟的待办删了", "t-run-life-del")
    deleted = client.post(
        "/v1/tasks/confirm",
        json={"thread_id": "t-run-life-del", "approved": True},
        headers=OPERATOR,
    )
    assert deleted.status_code == 200, deleted.text

    order_rows = app.state.store.runs_for_task(order_id)
    assert [run.tool for run in order_rows] == ["create_order"]
    deleted_task = deleted.json()["task_id"]
    assert deleted_task.startswith("tk-")
    task_rows = app.state.store.runs_for_task(deleted_task)
    # 撤销那一轮里，只有落库那步带工具名，其余节点 tool 为空
    assert [run.tool for run in task_rows if run.tool] == ["delete_task"]
    assert order_rows[0].trace_id != task_rows[0].trace_id, "出单与撤销是两次请求，轨迹号必须不同"
