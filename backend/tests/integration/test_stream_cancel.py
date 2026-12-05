"""3.3 验收（集成）：客户端断连 → 本轮标 aborted，不再产生写操作。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

from fastapi.testclient import TestClient

from app.api.v1.chat import chat_stream
from app.api.v1.schemas import ChatMessage, ChatRequest
from app.core.config import AppConfig
from app.main import create_app


class GoneRequest:
    """一上来就断连：验证「先判断连、再等图」的顺序。"""

    client = SimpleNamespace(host="127.0.0.1")

    async def is_disconnected(self) -> bool:
        return True


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


def test_stream_abort_marks_stage_and_skips_writes(test_settings: AppConfig) -> None:
    app = create_app(test_settings)
    with TestClient(app):
        payload = ChatRequest(
            messages=[ChatMessage(role="user", content="张伟的续保提醒在哪？")],
            thread_id="t-abort",
            tenant_id="default",
        )

        async def go() -> str:
            response = await chat_stream(
                payload,
                GoneRequest(),  # type: ignore[arg-type]
                settings=app.state.settings,
                gateway=app.state.llm,
                domain=app.state.domain,
                store=app.state.store,
                runtime=app.state.agent,
                input_gate=app.state.input_gate,
            )
            chunks = [chunk async for chunk in response.body_iterator]
            return "".join(str(chunk) for chunk in chunks)

        body = _run(go())
        messages = app.state.store.list_messages("t-abort")

        assert "CLIENT_DISCONNECTED" in body
        meta = messages[-1].meta
        assert meta["status"] == "aborted"
        assert meta["task_stage"] == "aborted"
        assert messages[-1].content == ""
        # 写链路一条都不能落：没有 task、没有 commit 轨迹
        assert app.state.store.list_tasks() == ()
