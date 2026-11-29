"""3.2 证据脚本：真模型一轮带手机号的对话，扫四处边界 + 量一次遮罩开销。

判定只有一条——扫描命中数必须是 0；命中数只要不是 0，说「已经遮罩了」就是假的。
"""

from __future__ import annotations

import json
import re
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fastapi.testclient import TestClient  # noqa: E402

from app.main import create_app  # noqa: E402
from app.security.masking import mask_pii  # noqa: E402

PHONE = "138 0013 8000"
PHONE_LOOSE = re.compile(r"(?<!\d)1[3-9]\d[ -]?\d{4}[ -]?\d{4}(?!\d)")
WRITE_TEXT = f"给张伟建个提醒，下周三续保，他手机号 {PHONE}，先记着"
OPERATOR = {"X-Actor-Id": "u-001", "X-Actor-Role": "operator"}
SAMPLE = f"客户回电 {PHONE}，邮箱 zhangwei@example.com，身份证 110105199003071234"


def main() -> None:
    app = create_app()
    out = Path("benchmarks") / f"{datetime.now(UTC).strftime('%Y-%m-%d')}-masking"
    out.mkdir(parents=True, exist_ok=True)
    thread = f"bench-mask-{datetime.now(UTC).strftime('%H%M%S')}"

    scanned: dict[str, int] = {}
    hits: dict[str, int] = {}
    with TestClient(app) as client:
        store = app.state.store
        response = client.post(
            "/v1/chat",
            json={"messages": [{"role": "user", "content": WRITE_TEXT}], "thread_id": thread},
        )
        confirmed = client.post(
            "/v1/tasks/confirm",
            json={"thread_id": thread, "approved": True},
            headers=OPERATOR,
        )

        bodies = {
            "响应体": json.dumps(response.json(), ensure_ascii=False),
            "确认响应": json.dumps(confirmed.json(), ensure_ascii=False),
            "messages": "\n".join(m.content for m in store.list_messages(thread)),
            "轨迹": json.dumps(
                [
                    {"node": r.node, "tool": r.tool, "task": r.task_id}
                    for r in store.runs_for_thread(thread)
                ],
                ensure_ascii=False,
            ),
        }
        for where, text in bodies.items():
            scanned[where] = len(text)
            hits[where] = len(PHONE_LOOSE.findall(text))

        stored_user = next(m.content for m in store.list_messages(thread) if m.role == "user")

    rounds = 2000
    started = time.perf_counter()
    for _ in range(rounds):
        mask_pii(SAMPLE)
    mask_ms = (time.perf_counter() - started) * 1000 / rounds

    lines = [
        "# 敏感字段遮罩基线",
        "",
        f"真模型一轮：`{WRITE_TEXT}`",
        "",
        "| 边界 | 扫描字符 | 明文手机号命中 |",
        "| --- | --- | --- |",
        *[f"| {where} | {scanned[where]} | {hits[where]} |" for where in scanned],
        "",
        f"- 遮罩单次耗时（{rounds} 轮取均值）：**{mask_ms:.4f} ms**",
        f"- 落库的用户原文：`{stored_user}`",
        "- 原始证据：`results.json`",
        "",
        "命中数就是判定标准：只要有一处不是 0，这条能力就不算做完。",
    ]
    text = "\n".join(lines)
    (out / "index.md").write_text(text + "\n", encoding="utf-8")
    (out / "results.json").write_text(
        json.dumps(
            {
                "thread_id": thread,
                "scanned_chars": scanned,
                "phone_hits": hits,
                "mask_ms_per_call": mask_ms,
                "stored_user_text": stored_user,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    print(text)


if __name__ == "__main__":
    main()
