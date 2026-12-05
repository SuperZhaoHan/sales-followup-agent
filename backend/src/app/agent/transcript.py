"""对话流水：两条消息（问 + 答）落库，写失败不挡回答。

为什么 best-effort 而不是强一致：
存储故障时**回答仍然要给出去**——把聊天服务绑死在审计表上，
等于「审计做不了，业务也别做了」，这是最差的一种设计。

为什么失败要 exception 日志而不是静默：丢了哪一轮必须能查到，
否则「查不到」这件事本身也查不到。
"""

from __future__ import annotations

from typing import Any

import structlog

from app.store.customer_store import CustomerStore

logger = structlog.get_logger(__name__)


def record_turn(
    store: CustomerStore,
    *,
    thread_id: str,
    question: str,
    answer: str,
    meta: dict[str, Any] | None = None,
    tenant_id: str | None = None,
    extra: tuple[tuple[str, str], ...] = (),
) -> bool:
    """追加「用户问 + 助手答」两条，可选再追加 ``extra``（如系统提示）。

    返回 ``True`` 表示全部写成功；``False`` 表示至少一条没写进去（已记日志）。
    调用方**不该**因为 ``False`` 改变 HTTP 结果。
    """
    try:
        store.append_message(
            thread_id=thread_id, role="user", content=question, tenant_id=tenant_id
        )
        store.append_message(
            thread_id=thread_id,
            role="assistant",
            content=answer,
            meta=meta or {},
            tenant_id=tenant_id,
        )
        for role, content in extra:
            store.append_message(
                thread_id=thread_id, role=role, content=content, tenant_id=tenant_id
            )
    except Exception:
        logger.exception("messages_write_failed", thread_id=thread_id)
        return False
    return True
