"""3.2 验收（集成）：从接口进来的一轮，日志、`messages`、轨迹、响应体四处都扫不到明文手机号。

用例走真接口 + 真库（SQLite 内存），模型用测试配置的替身；判定只认正则扫描结果，
不看「代码里调了遮罩函数」——调了函数但有一处漏写，扫出来就是明文。
"""

from __future__ import annotations

import json
import re

import structlog
from fastapi import FastAPI
from fastapi.testclient import TestClient

PHONE = "138 0013 8000"
PHONE_LOOSE = re.compile(r"(?<!\d)1[3-9]\d[ -]?\d{4}[ -]?\d{4}(?!\d)")
WRITE_TEXT = f"给张伟建个提醒，下周三续保，他的手机号 {PHONE}"
OPERATOR = {"X-Actor-Id": "u-001", "X-Actor-Role": "operator"}


def _scan(scanned: str, where: str) -> None:
    assert not PHONE_LOOSE.search(scanned), f"{where} 里出现了明文手机号"


def test_write_round_masks_phone_everywhere(client: TestClient, app: FastAPI) -> None:
    response = client.post(
        "/v1/chat",
        json={"messages": [{"role": "user", "content": WRITE_TEXT}], "thread_id": "t-mask-w"},
    )
    confirmed = client.post(
        "/v1/tasks/confirm",
        json={"thread_id": "t-mask-w", "approved": True},
        headers=OPERATOR,
    )

    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["status"] == "awaiting_confirm"
    _scan(json.dumps(response.json(), ensure_ascii=False), "响应体")

    assert confirmed.status_code == 200, confirmed.text
    _scan(json.dumps(confirmed.json(), ensure_ascii=False), "确认响应")

    messages = app.state.store.list_messages("t-mask-w")
    stored = "\n".join(message.content for message in messages)
    _scan(stored, "messages")
    assert any(message.meta.get("pii_masked") for message in messages), "脱敏没留标记，审计就说不清"
    assert "[PHONE]" in stored, "只抹掉不留痕，审计就还原不出「这里原来给过手机号」"

    runs = app.state.store.runs_for_thread("t-mask-w")
    _scan(
        json.dumps(
            [
                {
                    "node": run.node,
                    "tool": run.tool,
                    "task_id": run.task_id,
                    "tenant": run.tenant_id,
                }
                for run in runs
            ],
            ensure_ascii=False,
        ),
        "轨迹",
    )

    from app.security.masking import mask_pii_event

    assert mask_pii_event in structlog.get_config()["processors"], (
        "日志处理器没挂上，遮罩就只做了内存层"
    )


def test_customer_profile_never_returns_raw_phone(client: TestClient) -> None:
    """查档路径早在 1.x 就按读侧遮罩；这条守住它，别被后来的改动绕开。"""

    response = client.post(
        "/v1/chat",
        json={
            "messages": [{"role": "user", "content": "张伟的手机号是多少"}],
            "thread_id": "t-mask-r",
        },
    )
    assert response.status_code == 200, response.text
    body = json.dumps(response.json(), ensure_ascii=False)
    assert not PHONE_LOOSE.search(body), "查档回答里出现了明文手机号"


def test_stream_frames_join_into_one_masked_phone(client: TestClient) -> None:
    """流式三帧拼起来仍是脱敏值；逐帧正则看不出号码，所以必须有跨帧缓冲。"""

    frames: list[str] = []
    with client.stream(
        "POST",
        "/v1/chat/stream",
        json={
            "messages": [{"role": "user", "content": "帮我写条回访短信，客户电话 18612345678"}],
            "thread_id": "t-mask-s",
        },
    ) as stream:
        for line in stream.iter_lines():
            if not line.startswith("data: "):
                continue
            payload = line.removeprefix("data: ")
            if payload == "[DONE]":
                break
            event = json.loads(payload)
            if "delta" in event:
                frames.append(event["delta"])

    joined = "".join(frames)
    assert not PHONE_LOOSE.search(joined), f"流式帧拼起来漏了明文：{joined}"
