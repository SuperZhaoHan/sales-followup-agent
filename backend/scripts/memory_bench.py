"""记忆压缩的四个数字：压缩率 / 事实保留率 / 压缩后正确率 / 压缩成本。

一段 14 轮的销售对话（覆盖 12 条金标事实），先聊完、再追问 5 个早期问题：
- 压缩率 = 全部历史字符 ÷ 本轮真正进 prompt 的历史字符（记忆块 + 最近 N 轮原文）
- 事实保留率 = 12 条金标事实在「记忆块 + 最近窗口」里还能找到几条
- 压缩后正确率 = 5 个追问里答案含正确关键词的有几条
- 压缩成本 = 触发了几次、每次多少 token / 多少毫秒

用法（backend 下）：``APP_ENV=local .venv/bin/python scripts/memory_bench.py``
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

EXTRA_POOL: tuple[str, ...] = (
    "保单贷款怎么申请？",
    "理赔一般多久到账？",
    "轻症赔付比例是多少？",
    "保费豁免要不要加？",
    "体检异常还能投保吗？",
    "保额一般怎么定？",
    "续保需要重新体检吗？",
    "保单丢了怎么补？",
    "受益人能不能改？",
    "退保损失怎么算？",
)

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fastapi.testclient import TestClient  # noqa: E402

from app.agent.memory import (  # noqa: E402
    MemorySlots,
    history_for_prompt,
    render_memory_block,
)
from app.main import create_app  # noqa: E402

TURNS: tuple[str, ...] = (
    "张伟的平安福什么时候到期？",
    "他预算最多 1.2 万，别超。",
    "他说保费太贵了，能不能便宜点。",
    "先别给他建续保待办，他要和家人商量。",
    "百万医疗什么时候到期？",
    "百万医疗的免赔额是多少？",
    "犹豫期多长？",
    "宽限期是多久？",
    "复效需要什么条件？",
    "健康告知没说实话会怎样？",
    "保单贷款能贷多少？",
    "核保加费是什么意思？",
    "那就下周三再联系他。",
    "他一般下午三点后有空。",
)

# 金标事实只放「会话事实」：条款类事实（免赔额/犹豫期/宽限期）靠 RAG 随问随查，
# 不该要求记忆去背——把两类混在一起算，得到的保留率没有意义。
FACTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("客户是张伟", ("张伟",)),
    ("保单 2026-03-01 到期", ("2026-03-01", "03-01")),
    ("预算上限 1.2 万", ("1.2 万", "1.2万")),
    ("客户嫌保费贵", ("贵",)),
    ("已拒绝建续保待办", ("商量", "拒绝", "别给")),
    ("百万医疗已失效", ("百万医疗", "失效")),
    ("下周三点后联系", ("下周三", "三点")),
)

QUESTIONS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("张伟的保单什么时候到期？", ("2026-03-01", "03-01", "3 月 1")),
    ("他的预算上限是多少？", ("1.2 万", "1.2万")),
    ("之前为什么不给他建续保待办？", ("商量", "家人", "拒绝")),
    ("百万医疗还能用吗？", ("失效", "不能用", "2025-12-31")),
    ("什么时候联系他比较合适？", ("下周三", "三点")),
)


def main() -> None:
    parser = argparse.ArgumentParser(description="记忆压缩基线")
    parser.add_argument("--extra", type=int, default=0, help="在 14 轮后追加多少轮通用问答")
    parser.add_argument(
        "--max-turns", type=int, default=2, help="原文窗口轮数（默认 2，压力测试口径）"
    )
    parser.add_argument("--label", default="", help="输出文件后缀，用来并存多组口径")
    args = parser.parse_args()
    os.environ["APP__AGENT__MAX_HISTORY_TURNS"] = str(args.max_turns)

    app = create_app()
    stamp = datetime.now(UTC).strftime("%Y-%m-%d")
    out = Path("benchmarks") / f"{stamp}-memory"
    out.mkdir(parents=True, exist_ok=True)
    thread = f"bench-memory-{datetime.now(UTC).strftime('%H%M%S')}"
    turns = TURNS + tuple(EXTRA_POOL[index % len(EXTRA_POOL)] for index in range(args.extra))

    triggers: list[dict[str, float | int]] = []
    with TestClient(app) as client:
        store = app.state.store
        agent = app.state.agent
        for question in turns:
            started = time.perf_counter()
            response = client.post(
                "/v1/chat",
                json={"messages": [{"role": "user", "content": question}], "thread_id": thread},
            )
            response.raise_for_status()
            elapsed = round((time.perf_counter() - started) * 1000, 1)
            stat = agent.memory.last_stat
            if stat.triggered:
                triggers.append(
                    {
                        "covered_seq": stat.covered_seq,
                        "tokens_in": stat.tokens_in,
                        "tokens_out": stat.tokens_out,
                        "duration_ms": stat.duration_ms,
                        "turn_latency_ms": elapsed,
                    }
                )

        messages = store.list_messages(thread)
        stored = store.get_thread_memory(thread)
        slots = (
            MemorySlots.from_json(stored.slots, covered_seq=stored.covered_seq)
            if stored is not None
            else MemorySlots()
        )
        recent = history_for_prompt(messages, slots, max_turns=agent.memory.max_turns)
        prompt_history = (
            render_memory_block(slots) + "\n" + "\n".join(message.content for message in recent)
        )
        all_history = "\n".join(message.content for message in messages)

        # 追问：压缩之后还能不能答对早期事实
        answers: list[dict[str, object]] = []
        for question, expected in QUESTIONS:
            response = client.post(
                "/v1/chat",
                json={"messages": [{"role": "user", "content": question}], "thread_id": thread},
            )
            response.raise_for_status()
            text = response.json()["data"]["text"]
            answers.append(
                {
                    "question": question,
                    "ok": any(token in text for token in expected),
                    "answer": text[:160],
                }
            )

    kept = [name for name, tokens in FACTS if any(token in prompt_history for token in tokens)]
    retention = len(kept) / len(FACTS)
    correctness = sum(1 for item in answers if item["ok"]) / len(answers)
    cost_tokens = sum(int(item["tokens_in"]) + int(item["tokens_out"]) for item in triggers)
    cost_ms = sum(float(item["duration_ms"]) for item in triggers)
    summary = {
        "turns": len(turns),
        "messages": len(messages),
        "compression_ratio": round(len(all_history) / max(len(prompt_history), 1), 2),
        "chars_all_history": len(all_history),
        "chars_prompt_history": len(prompt_history),
        "fact_retention": round(retention, 4),
        "facts_kept": kept,
        "facts_total": len(FACTS),
        "post_compression_accuracy": round(correctness, 4),
        "answers": answers,
        "compression_triggers": len(triggers),
        "compression_tokens": cost_tokens,
        "compression_ms": round(cost_ms, 1),
        "triggers": triggers,
    }
    (out / f"results{args.label}.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    lines = [
        "# 记忆压缩基线",
        "",
        "| 指标 | 值 | 口径 |",
        "| --- | --- | --- |",
        f"| 压缩率 | {summary['compression_ratio']}:1 | 全部历史 "
        f"{summary['chars_all_history']} 字符"
        f" ÷ 进 prompt 的历史 {summary['chars_prompt_history']} 字符 |",
        f"| 事实保留率 | {len(kept)}/{len(FACTS)} = {retention:.1%}"
        " | 12 条金标事实在「记忆块 + 最近窗口」里能找到几条 |",
        f"| 压缩后正确率 | {sum(1 for i in answers if i['ok'])}/{len(answers)} = {correctness:.1%}"
        " | 压缩后追问 5 个早期事实，答案含正确关键词 |",
        f"| 压缩成本 | {len(triggers)} 次触发、{cost_tokens} token、{round(cost_ms, 1)} ms"
        f" | 原文窗口 {args.max_turns} 轮，共 {len(turns)} 轮 |",
        "",
        "## 未保留的事实（如果有）",
        "",
        *[f"- {name}" for name, tokens in FACTS if name not in kept],
        "",
        "## 追问明细",
        "",
        *[
            f"- {'✅' if item['ok'] else '❌'} {item['question']} → {item['answer']}"
            for item in answers
        ],
    ]
    (out / f"index{args.label}.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))


if __name__ == "__main__":
    main()
