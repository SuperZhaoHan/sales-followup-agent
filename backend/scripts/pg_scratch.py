"""脚本专用的一次性业务库：临时 schema，跑完连 schema 一起删。

业务库只剩 Postgres 之后，脚本不能再拿 ``:memory:`` 糊过去；直接连 public 又会把本地数据写脏。
这里给每个脚本开一个 ``scratch_<tag>_<pid>_<ms>`` 的 schema，DSN 用 ``search_path`` 钉过去：

    from pg_scratch import open_scratch, scratch_store

    store = open_scratch("permission")      # atexit 时自动 DROP SCHEMA
    with scratch_store("confirm") as store: # 退出 with 立刻 DROP
        ...
"""

from __future__ import annotations

import atexit
import contextlib
import os
import time
from collections.abc import Iterator

import psycopg
from psycopg import sql

from app.store.customer_store import CustomerStore

DEFAULT_DSN = "postgresql://postgres:postgres@localhost:5482/postgres"

#: (管理连接, schema 名)；atexit / with 退出时统一清理
_PENDING: list[tuple[psycopg.Connection, str]] = []


def base_dsn() -> str:
    """业务库 DSN：脚本默认打本地 5482 的 sales-pg 容器。"""

    return os.getenv("PG_TEST_DSN", DEFAULT_DSN)


def _scoped_dsn(dsn: str, schema: str) -> str:
    separator = "&" if "?" in dsn else "?"
    # 带 public：pgvector 的 vector 类型建在 public 里
    return f"{dsn}{separator}options=-c%20search_path%3D{schema}%2Cpublic"


def _drop(admin: psycopg.Connection, schema: str) -> None:
    if admin.closed:
        return
    admin.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))
    admin.close()


def open_scratch(tag: str) -> CustomerStore:
    """开一个空库（临时 schema），进程退出时自动删。"""

    dsn = base_dsn()
    admin = psycopg.connect(dsn, autocommit=True)
    schema = f"scratch_{tag}_{os.getpid()}_{int(time.time() * 1000)}"
    admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    _PENDING.append((admin, schema))
    return CustomerStore(_scoped_dsn(dsn, schema)).open()


@contextlib.contextmanager
def scratch_store(tag: str) -> Iterator[CustomerStore]:
    """with 版本：块结束就关连接、删 schema。"""

    store = open_scratch(tag)
    try:
        yield store
    finally:
        store.close()
        admin, schema = _PENDING.pop()
        _drop(admin, schema)


@atexit.register
def _cleanup() -> None:
    while _PENDING:
        admin, schema = _PENDING.pop()
        with contextlib.suppress(Exception):
            _drop(admin, schema)
