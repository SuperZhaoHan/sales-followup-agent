"""SQLite 后端的兼容入口。

实现已经搬到 ``app.store.customer_store``：一套接口、两种后端，差别只在占位符
与 upsert 语法。这里保留原来的名字，是为了不动三十处 ``from app.store.sqlite_store
import CustomerStore`` —— 换后端不该让调用方跟着改名。
"""

from __future__ import annotations

from app.store.customer_store import (  # noqa: F401 - 对外保持原有导出面
    SCHEMA,
    Asset,
    Contact,
    CustomerStore,
    Message,
    Task,
    Vendor,
)

__all__ = ["Asset", "Contact", "CustomerStore", "Message", "SCHEMA", "Task", "Vendor"]
