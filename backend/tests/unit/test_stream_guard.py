"""3.3 验收（单元）：断连先取消再返回，绝不「先跑完再发现人走了」。"""

from __future__ import annotations

import asyncio

from app.api.v1.stream_guard import wait_or_cancel


async def test_cancels_task_once_client_is_gone() -> None:
    wrote: list[str] = []

    async def work() -> str:
        await asyncio.sleep(5)
        wrote.append("commit")  # 断连后这行绝不能执行
        return "done"

    task = asyncio.create_task(work())
    out = await wait_or_cancel(task, lambda: _true(), poll=0.01)
    assert out is None
    assert task.cancelled()
    assert wrote == []


async def test_returns_result_when_task_wins() -> None:
    task = asyncio.create_task(asyncio.sleep(0, result="ok"))
    out = await wait_or_cancel(task, lambda: _false(), poll=0.01)
    assert out == "ok"
    assert not task.cancelled()


async def _true() -> bool:
    return True


async def _false() -> bool:
    return False
