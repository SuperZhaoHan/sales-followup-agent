"""存储层契约：SQLite 与 Postgres 必须给出同一套行为。

这三条只在「装了 psycopg + 有可用库」时跑；CI 里由 ``test (postgres)`` 这个 job 提供库。
本地跑法：
    docker run -d --name sales-pg -e POSTGRES_PASSWORD=postgres -p 5482:5432 pgvector/pgvector:pg16
    PG_TEST_DSN=postgresql://postgres:postgres@localhost:5482/postgres \
        pytest tests/integration/test_store_contract.py
"""

from __future__ import annotations

import os
import uuid

import pytest

pytest.importorskip("psycopg", reason="Postgres 后端需要 psycopg（pip install 'psycopg[binary]'）")

from app.store.sqlite_store import CustomerStore  # noqa: E402

SEED_DIR = "src/app/domains/insurance/seed"
DSN = os.getenv("PG_TEST_DSN", "")
pytestmark = pytest.mark.skipif(not DSN, reason="未设置 PG_TEST_DSN，跳过真库用例")


def _scoped_dsn(dsn: str, schema: str) -> str:
    """把连接串钉在一个独立的 schema 上：真库里不碰 public，也不留半张表。"""

    joiner = "&" if "?" in dsn else "?"
    return f"{dsn}{joiner}options=-c%20search_path%3D{schema}"


@pytest.fixture(scope="module")
def pg_store():
    import psycopg
    from psycopg.rows import dict_row

    schema = f"store_parity_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(DSN, autocommit=True) as admin:
        admin.execute(f"CREATE SCHEMA {schema}")

    store = CustomerStore(dsn=_scoped_dsn(DSN, schema)).open()
    yield store
    store.close()
    with psycopg.connect(DSN, autocommit=True, row_factory=dict_row) as admin:
        admin.execute(f"DROP SCHEMA {schema} CASCADE")


@pytest.fixture(scope="module")
def sqlite_store():
    store = CustomerStore(":memory:").open()
    yield store
    store.close()


@pytest.fixture(params=["sqlite", "postgres"])
def store(request, sqlite_store, pg_store) -> CustomerStore:
    return sqlite_store if request.param == "sqlite" else pg_store


def test_seed_load_masks_pii(store: CustomerStore) -> None:
    """灌种子两边一样：行数一致，手机号与证件号落库前就被脱敏。"""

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
        node="commit_task",
        tool="create_task",
        task_id="tk-contract-1",
    )
    task_rows = store.runs_for_task("tk-contract-1")
    assert [run.node for run in task_rows] == ["commit_task"]
    assert task_rows[0].trace_id == other
