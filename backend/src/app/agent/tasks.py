"""把「图的提交动作」接到业务表：算幂等键 + 幂等写入 + 返回保单号。

为什么幂等键不放在图里、也不让模型生成：
- 图只负责流程，不该知道签名规则；
- 模型生成 key 必然不稳定（同一件事两次生成不同串），重放的语义就没了。
所以 key 固定由 ``thread_id + 工具名 + 参数`` 派生，参数按 key 排序后序列化，
保证同样输入永远算出同一个串。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from app.store.customer_store import CustomerStore


def dedupe_key(thread_id: str, tool: str, args: Mapping[str, Any]) -> str:
    """``sha256(thread_id + tool + 规范化参数)``。

    规范化 = 参数按 key 排序、紧凑分隔符、不转义中文。少这一步，
    ``{"a":1,"b":2}`` 和 ``{"b":2,"a":1}`` 会算出不同的键，重放就不幂等了。
    """

    canonical = json.dumps(
        {"thread": thread_id, "tool": tool, "args": dict(sorted(args.items()))},
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def make_order_committer(store: CustomerStore) -> Callable[[Mapping[str, str]], Awaitable[str]]:
    """返回图的 ``commit_order`` 依赖：吃状态载荷，吐保单号。

    参数一律按字符串签名再转换（``premium_cents`` 特意写成字符串）：
    同一个 ``thread_id`` 在恢复后可能重跑这一步，签名必须逐字节一致，否则算出的
    ``dedupe_key`` 变了，就会多出一张保单。
    """

    async def commit(payload: Mapping[str, str]) -> str:
        thread_id = str(payload["thread_id"])
        args = {
            "customer_name": str(payload.get("customer_name", "")),
            "product": str(payload.get("product", "")),
            "premium_cents": str(payload.get("premium_cents", "0")),
            "expires_at": str(payload.get("expires_at") or ""),
            "status": str(payload.get("status") or "待生效"),
        }
        order = await asyncio.to_thread(
            store.add_asset,
            customer_name=args["customer_name"],
            product=args["product"],
            status=args["status"],
            premium_cents=int(args["premium_cents"]),
            expires_at=args["expires_at"] or None,
            dedupe_key=dedupe_key(thread_id, "create_order", args),
        )
        return order.id

    return commit
