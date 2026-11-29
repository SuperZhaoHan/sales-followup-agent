"""对话流水的三个数：写一条多快、读一整条会话多快、一年要占多少空间。

测的是 SQLite 本地库（与 ``backend/data/app.db`` 同一条实现），
不测 Postgres——迁移前先把单价说清楚，迁移后只需换 DSN 重跑。
"""

from __future__ import annotations

import json
import statistics
import tempfile
import time
from pathlib import Path

from app.store.sqlite_store import CustomerStore

QUESTION = "给张伟建个提醒，下周三续保"
ANSWER = "确认创建任务「为张伟确认续保」？"
META = {
    "status": "awaiting_confirm",
    "intent": "create_task",
    "customer_name": "张伟",
    "model": "deepseek-chat",
    "provider": "deepseek",
    "input_tokens": 68,
    "output_tokens": 12,
    "cost_usd": 0.000022,
    "latency_ms": 2381.5,
    "retrieved": ["ck-1001", "ck-1002"],
    "traceable": 1.0,
    "refused": False,
    "llm_called": True,
}
TURNS = 100
CONCURRENCY_TURNS = 200


def _median(values: list[float]) -> float:
    return round(statistics.median(values), 3)


def main() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "app.db"
        store = CustomerStore(path).open()

        write_ms: list[float] = []
        for turn in range(TURNS):
            started = time.perf_counter()
            store.append_message(
                thread_id=f"t-{turn}", role="user", content=QUESTION, tenant_id="default"
            )
            store.append_message(
                thread_id=f"t-{turn}",
                role="assistant",
                content=ANSWER,
                meta=META,
                tenant_id="default",
            )
            write_ms.append((time.perf_counter() - started) * 1000)

        read_ms: list[float] = []
        for turn in range(TURNS):
            started = time.perf_counter()
            store.list_messages(f"t-{turn}")
            read_ms.append((time.perf_counter() - started) * 1000)

        # 一条 20 轮的会话：看真实长度，不是拍脑袋估
        long_thread = "t-long"
        for _turn in range(20):
            store.append_message(
                thread_id=long_thread, role="user", content=QUESTION, tenant_id="default"
            )
            store.append_message(
                thread_id=long_thread,
                role="assistant",
                content=ANSWER,
                meta=META,
                tenant_id="default",
            )
        messages = store.list_messages(long_thread)
        session_bytes = sum(
            len(message.content.encode())
            + len(json.dumps(message.meta, ensure_ascii=False).encode())
            for message in messages
        )

        total_bytes = int(
            store.conn.execute(
                "SELECT COALESCE(SUM(LENGTH(content) + LENGTH(meta) + 60), 0) FROM messages"
            ).fetchone()[0]
        )
        rows = int(store.conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0])

        print(f"写一轮（问+答两条）  中位 {_median(write_ms)} ms（{TURNS} 轮）")
        print(f"读一整轮             中位 {_median(read_ms)} ms（含 meta 反序列化）")
        print(f"20 轮会话正文+证据    {session_bytes} 字节 / {len(messages)} 条")
        print(f"平均一条              {round(total_bytes / max(rows, 1))} 字节（含行开销估算）")
        per_row = total_bytes / max(rows, 1)
        print(f"10 万条约             {round(per_row * 100_000 / 1024 / 1024, 1)} MB")
        print(f"单表 200 轮           已写 {rows} 条，未分表")


if __name__ == "__main__":
    main()
