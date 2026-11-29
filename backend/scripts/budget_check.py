"""3.4 证据脚本：三层刹车各跑一遍真模型/真接口。

- 单任务金额：上限 0.0001，低于单次预留 0.0002 → 第一笔就不该发出去；
- 单任务步数：上限 2 → 读到第 3 步前停下；
- 全局日预算：llm.daily_budget_usd = 0 → 请求层就拒，进不了图。
"""

from __future__ import annotations

import json
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fastapi.testclient import TestClient  # noqa: E402

from app.core.config import load_config  # noqa: E402
from app.main import create_app  # noqa: E402

QUESTIONS = ("重疾险的等待期一般多久？", "百万医疗的免赔额是多少？", "轻症一般赔保额的多少？")


def _run(settings, thread: str) -> dict[str, object]:
    app = create_app(settings)
    results = []
    with TestClient(app) as client:
        for index, question in enumerate(QUESTIONS):
            started = time.perf_counter()
            response = client.post(
                "/v1/chat",
                json={
                    "messages": [{"role": "user", "content": question}],
                    "thread_id": f"{thread}-{index}",
                },
            )
            results.append(
                {
                    "question": question,
                    "status": response.status_code,
                    "latency_ms": round((time.perf_counter() - started) * 1000, 2),
                    "body": response.json(),
                }
            )
    return {"results": results}


def main() -> None:
    base = load_config("local")
    out = Path("benchmarks") / f"{datetime.now(UTC).strftime('%Y-%m-%d')}-budget"
    out.mkdir(parents=True, exist_ok=True)

    normal = _run(base, "bench-budget-normal")

    cost_limited = _run(
        base.model_copy(
            update={
                "agent": base.agent.model_copy(update={"max_cost_usd_per_task": 0.0001}),
            }
        ),
        "bench-budget-cost",
    )

    step_limited = _run(
        base.model_copy(
            update={"agent": base.agent.model_copy(update={"max_steps": 2})},
        ),
        "bench-budget-steps",
    )

    global_limited = _run(
        base.model_copy(update={"llm": base.llm.model_copy(update={"daily_budget_usd": 0.0})}),
        "bench-budget-global",
    )

    def summarize(label: str, run: dict[str, object]) -> list[str]:
        rows = []
        for item in run["results"]:
            body = item["body"]
            data = body.get("data", body)
            rows.append(
                "| {} | {} | {} | {} | {} | {} |".format(
                    item["question"],
                    item["status"],
                    data.get("stop_reason"),
                    data.get("llm_called"),
                    data.get("spent_usd"),
                    item["latency_ms"],
                )
            )
        return [
            f"### {label}",
            "",
            "| 问题 | HTTP | stop_reason | llm_called | spent_usd | 耗时 ms |",
            "| --- | --- | --- | --- | --- | --- |",
            *rows,
            "",
        ]

    lines = [
        "# 单任务预算基线",
        "",
        f"- 单次预留额 `assumed_call_cost_usd` = {base.agent.assumed_call_cost_usd}",
        "- 单任务金额上限（拦截组）= 0.0001，单任务步数上限（拦截组）= 2",
        "",
        *summarize("默认配置（对照组）", normal),
        *summarize("单任务金额超限", cost_limited),
        *summarize("单任务步数超限", step_limited),
        *summarize("全局日预算 = 0（risk 层）", global_limited),
        "判定：拦截组的 `llm_called` 必须是 false；对照组必须 true。",
    ]
    text = "\n".join(lines)
    (out / "index.md").write_text(text + "\n", encoding="utf-8")
    (out / "results.json").write_text(
        json.dumps(
            {
                "normal": normal,
                "cost_limited": cost_limited,
                "step_limited": step_limited,
                "global_limited": global_limited,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    print(text)


if __name__ == "__main__":
    main()
