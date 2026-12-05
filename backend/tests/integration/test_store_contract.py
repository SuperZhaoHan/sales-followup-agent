"""存储层契约：不管换到哪台 Postgres，这一层的行为都必须一样。

以前这里跑「SQLite vs Postgres 对照」，两种后端并存的代价是每个用例都要问「你现在是哪一种」。
删掉 SQLite 之后，剩下的仍然有意义的对照是**同一套断言对每一种连接方式成立**
（本地 schema、CI 的 service、生产托管实例），所以用例只保留一份，schema 由 conftest 注入。
"""

from __future__ import annotations

import uuid

import pytest

from app.store.customer_store import CustomerStore

SEED_DIR = "src/app/domains/insurance/seed"


def test_seed_load_masks_pii(store: CustomerStore) -> None:
    """灌种子：行数对得上，手机号与证件号落库前就被脱敏。"""

    contacts, assets = store.load_seed(SEED_DIR)

    assert contacts > 0 and assets > 0
    assert store.contact_count() == contacts
    phones = [row["phone"] for row in store.raw_rows("contacts")]
    assert all(not phone.isdigit() for phone in phones), "落库的不能是明文手机号"


def test_task_is_idempotent_and_soft_deleted(store: CustomerStore) -> None:
    """同一 dedupe_key 写两次只有一行；删除是改状态，不是删行。"""

    first = store.add_task(customer_name="契张伟", title="续保提醒", dedupe_key="contract-1")
    second = store.add_task(customer_name="契张伟", title="续保提醒", dedupe_key="contract-1")

    assert first.id == second.id
    assert store.count_tasks() == 1

    closed = store.close_task(first.id)
    assert closed is not None and closed.status == "deleted"
    assert store.count_tasks() == 0
    assert store.count_tasks(include_deleted=True) == 1
    assert store.close_task(first.id) is None, "重复删除必须幂等"


def test_decision_replay_keeps_first_result(store: CustomerStore) -> None:
    """幂等键写两次：第一次的结论不被覆盖，重放读到的就是原结果。"""

    store.save_decision(
        thread_id="contract-thread",
        idem_key="contract-idem-1",
        status="confirmed",
        result='{"task_id": "tk-first"}',
    )
    store.save_decision(
        thread_id="contract-thread",
        idem_key="contract-idem-1",
        status="confirmed",
        result='{"task_id": "tk-second"}',
    )

    decision = store.get_decision("contract-idem-1")
    assert decision is not None
    assert "tk-first" in str(decision["result"])
    assert "[tk-second]" not in str(decision["result"])


def test_message_seq_is_continuous_and_meta_roundtrips(store: CustomerStore) -> None:
    """对话流水：序号从 1 连续、只追加、meta 原样读回、租户跟着行。"""

    thread = f"contract-{uuid.uuid4().hex[:8]}"
    for index in range(3):
        store.append_message(
            thread_id=thread,
            role="user" if index % 2 == 0 else "assistant",
            content=f"第 {index} 条",
            meta={"index": index, "traceable": True},
            tenant_id="acme",
        )

    messages = store.list_messages(thread)
    assert [message.seq for message in messages] == [1, 2, 3]
    assert [message.role for message in messages] == ["user", "assistant", "user"]
    assert messages[1].meta == {"index": 1, "traceable": True}
    assert {message.tenant_id for message in messages} == {"acme"}


def test_run_rows_are_ordered_and_scoped_by_trace(store: CustomerStore) -> None:
    """轨迹行：同一 trace 只回自己的节点、顺序稳定、租户跟着行、增量可求和。"""

    trace = f"tr-{uuid.uuid4().hex[:8]}"
    other = f"tr-{uuid.uuid4().hex[:8]}"
    for index, node in enumerate(["classify_intent", "retrieve_knowledge", "answer"]):
        store.record_run(
            trace_id=trace,
            thread_id="contract-thread",
            node=node,
            tool="knowledge_search" if node == "retrieve_knowledge" else None,
            tokens=10 * index,
            cost_usd=0.001 * index,
            duration_ms=1.5 * index,
            tenant_id="acme",
        )
    store.record_run(trace_id=other, thread_id="contract-thread", node="answer")

    runs = store.runs_for(trace)
    assert [run.node for run in runs] == ["classify_intent", "retrieve_knowledge", "answer"]
    assert sum(run.tokens for run in runs) == 30
    assert runs[1].cost_usd == pytest.approx(0.001)
    assert runs[1].duration_ms == pytest.approx(1.5)
    assert {run.tenant_id for run in runs} == {"acme"}
    assert len(store.runs_for(other)) == 1, "别的轨迹的行不能串进来"

    # 业务待办维度：只有写了 task_id 的行才归到这条待办名下
    store.record_run(
        trace_id=other,
        thread_id="contract-thread",
        node="commit_order",
        tool="create_order",
        task_id="tk-contract-1",
    )
    task_rows = store.runs_for_task("tk-contract-1")
    assert [run.node for run in task_rows] == ["commit_order"]
    assert task_rows[0].trace_id == other
