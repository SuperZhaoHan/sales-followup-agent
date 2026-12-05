"""测试公共装置：**每个用例一个 Postgres schema**。

业务库只有 Postgres 之后，「跑测试」就等于「要有一个真库」。为了不让用例互相看见彼此的
数据（``张伟`` 在几十个用例里都出现过），也不去清空 public，这里给每个用例建一个临时
schema，用 ``search_path`` 把连接钉进去，用完 ``DROP SCHEMA ... CASCADE``。

连接串从 ``PG_TEST_DSN`` 读；不给就默认本地容器 sales-pg 的 5482 端口。
连不上直接报错——**不 skip**：跳过会让人以为测试全绿，其实一条都没跑。
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

from app.core.config import AppConfig, load_config
from app.main import create_app
from app.store.customer_store import CustomerStore
from tests.support import error_probe

PG_DSN = os.getenv("PG_TEST_DSN", "postgresql://postgres:postgres@localhost:5482/postgres")


def scoped_dsn(dsn: str, schema: str) -> str:
    """把连接钉在一个 schema 上：真库里不碰 public，也不留半张表。"""

    separator = "&" if "?" in dsn else "?"
    # 必须带 public：vector 扩展的类型建在 public 里，search_path 只有临时 schema 时
    # 连 "type vector does not exist" 都会报出来
    return f"{dsn}{separator}options=-c%20search_path%3D{schema}%2Cpublic"


def _admin_connect():
    import psycopg

    return psycopg.connect(PG_DSN, autocommit=True, connect_timeout=5)


@pytest.fixture(scope="session", autouse=True)
def _database_reachable() -> None:
    """没有库就别跑：给一句能照着做的提示，而不是每个用例一条 connection refused。"""

    try:
        with _admin_connect() as conn:
            conn.execute("SELECT 1")
    except Exception as exc:  # noqa: BLE001 - 这里要的就是「任何连接失败都翻译成人话」
        pytest.fail(
            "测试需要 Postgres：先起容器（docker start sales-pg，或 "
            "docker run -d --name sales-pg -e POSTGRES_PASSWORD=postgres -p 5482:5432 "
            "pgvector/pgvector:pg16），或设置 PG_TEST_DSN。原始错误：" + str(exc),
            pytrace=False,
        )


@pytest.fixture
def pg_schema(_database_reachable: None) -> Iterator[str]:
    """一个用完即删的 schema。名字带随机后缀，并发跑测试也不会撞。"""

    schema = f"t_{uuid.uuid4().hex[:10]}"
    with _admin_connect() as conn:
        conn.execute(f'CREATE SCHEMA "{schema}"')
    try:
        yield schema
    finally:
        with _admin_connect() as conn:
            conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')


@pytest.fixture
def store_dsn(pg_schema: str) -> str:
    return scoped_dsn(PG_DSN, pg_schema)


@pytest.fixture
def store(store_dsn: str) -> Iterator[CustomerStore]:
    """空库（已建表、未灌种子）。需要种子数据的用例自己调 ``load_seed``。"""

    customer_store = CustomerStore(store_dsn).open()
    try:
        yield customer_store
    finally:
        customer_store.close()


@pytest.fixture
def seeded_store(store: CustomerStore) -> CustomerStore:
    store.load_seed("src/app/domains/insurance/seed")
    return store


@pytest.fixture
def test_settings(store_dsn: str) -> AppConfig:
    settings = load_config("test")
    # 改副本而不是改原对象：配置在多个用例之间共享同一个实例会被串味
    return settings.model_copy(
        update={"app": settings.app.model_copy(update={"store_dsn": store_dsn})}
    )


@pytest.fixture
def app(test_settings: AppConfig):
    app = create_app(test_settings)
    # 错误探针只在测试里挂：生产代码不该为了「测异常」留四条没有业务含义的路径
    app.include_router(error_probe.router, prefix="/v1")
    return app


@pytest.fixture
def client(app) -> Iterator[TestClient]:
    with TestClient(app, raise_server_exceptions=False) as test_client:
        yield test_client


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Mark tests by directory so ``pytest -m unit`` and CI stages stay simple."""

    for item in items:
        path = str(item.fspath)
        if "/tests/unit/" in path:
            item.add_marker(pytest.mark.unit)
        elif "/tests/integration/" in path:
            item.add_marker(pytest.mark.integration)
        elif "/tests/e2e/" in path:
            item.add_marker(pytest.mark.e2e)
        elif "/tests/contract/" in path:
            item.add_marker(pytest.mark.contract)
