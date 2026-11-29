"""流式断连守卫：客户端走了，图也得跟着停。

为什么不能只靠 ASGI 的取消：请求体被断开时，Starlette 不会主动取消 handler，
``await runtime.ask(...)`` 会继续跑完、继续记账、继续写库。等到第一个 yield 才发现
对方没了，那些副作用已经落地了。

所以做法是「边等边看」：把图调用包成 task，每 ``poll`` 秒问一次断连标记；
断了就 ``task.cancel()``，把取消异常吞掉，返回 ``None``。
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable

CLIENT_DISCONNECTED = "client_disconnected"


async def wait_or_cancel[T](
    task: asyncio.Task[T],
    is_disconnected: Callable[[], Awaitable[bool]],
    *,
    poll: float = 0.1,
) -> T | None:
    """等 ``task`` 完成；期间发现客户端断开就取消它并返回 ``None``。"""

    while True:
        if task.done():
            return task.result()
        if await is_disconnected():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
            return None
        done, _ = await asyncio.wait({task}, timeout=poll)
        if done:
            return task.result()
