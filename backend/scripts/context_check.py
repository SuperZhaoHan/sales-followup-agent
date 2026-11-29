"""3.3 + 3.7 证据脚本：断连取消不落写、预算裁剪后关键事实仍在。

两组对照：
- 预算开（8000 字符） vs 预算关（10 万字符）：同一段 20 轮历史 + 同一个查档问题，
  比较 input_tokens、耗时，并检查答案里「到期日 / 资产状态」是否还在；
- 断连：handler 一进来就判断，量「多久返回、库里多了几行写」。
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fastapi.testclient import TestClient  # noqa: E402

from app.api.v1.chat import chat_stream  # noqa: E402
from app.api.v1.schemas import ChatMessage, ChatRequest  # noqa: E402
from app.core.config import AppConfig, load_config  # noqa: E402
from app.main import create_app  # noqa: E402

QUESTION = "张伟的保单什么时候到期？现在是什么状态？"
HISTORY_TURNS = 20


class GoneRequest:
    client = SimpleNamespace(host="127.0.0.1")

    async def is_disconnected(self) -> bool:
        return True


def _seed_history(app, thread_id: str) -> int:
    total = 0
    for i in range(HISTORY_TURNS):
        app.state.store.append_message(
            thread_id=thread_id,
            role="user",
            content=f"第{i}轮：客户问续保材料要哪些，" + "细节" * 50,
        )
        app.state.store.append_message(
            thread_id=thread_id, role="assistant", content=f"第{i}轮：答复材料清单，" + "说明" * 50
        )
        total += 2
    return total


def _ask(settings: AppConfig, thread_id: str) -> dict[str, object]:
    app = create_app(settings)
    with TestClient(app) as client:
        seeded = _seed_history(app, thread_id)
        started = time.perf_counter()
        response = client.post(
            "/v1/chat",
            json={"messages": [{"role": "user", "content": QUESTION}], "thread_id": thread_id},
        )
        elapsed = round((time.perf_counter() - started) * 1000, 2)
        data = response.json()["data"]
        answer = data.get("text") or ""
        return {
            "seeded_messages": seeded,
            "status": response.status_code,
            "latency_ms": elapsed,
            "input_tokens": data.get("usage", {}).get("input_tokens"),
            "output_tokens": data.get("usage", {}).get("output_tokens"),
            "cost_usd": data.get("spent_usd"),
            "has_due_date": "2026-03-01" in answer,
            "has_status": "待续保" in answer,
            "answer": answer[:120],
            "runs": len(app.state.store.runs_for(data["trace_id"])) if data.get("trace_id") else 0,
        }


def _abort(settings: AppConfig, thread_id: str) -> dict[str, object]:
    app = create_app(settings)
    with TestClient(app):
        tasks_before = len(app.state.store.list_tasks())
        actions_before = len(app.state.store.list_actions())
        payload = ChatRequest(
            messages=[ChatMessage(role="user", content=QUESTION)], thread_id=thread_id
        )

        async def go() -> tuple[str, float]:
            started = time.perf_counter()
            response = await chat_stream(
                payload,
                GoneRequest(),  # type: ignore[arg-type]
                settings=app.state.settings,
                gateway=app.state.llm,
                domain=app.state.domain,
                store=app.state.store,
                runtime=app.state.agent,
            )
            body = "".join([str(chunk) async for chunk in response.body_iterator])
            return body, round((time.perf_counter() - started) * 1000, 2)

        body, elapsed = asyncio.run(go())
        messages = app.state.store.list_messages(thread_id)
        return {
            "latency_ms": elapsed,
            "stage": messages[-1].meta.get("status") if messages else None,
            "tasks_delta": len(app.state.store.list_tasks()) - tasks_before,
            "actions_delta": len(app.state.store.list_actions()) - actions_before,
            "has_error_event": "CLIENT_DISCONNECTED" in body,
        }


def _facts(run: dict[str, object], label: str) -> str:
    due = "在" if run["has_due_date"] else "丢"
    status = "在" if run["has_status"] else "丢"
    return (
        f"- {label}：input {run['input_tokens']} token / {run['latency_ms']} ms / "
        f"到期日 {due} / 资产状态 {status}"
    )


def main() -> None:
    base = load_config("local")
    out = Path("benchmarks") / f"{datetime.now(UTC).strftime('%Y-%m-%d')}-context"
    out.mkdir(parents=True, exist_ok=True)

    # 两组都把「最近几轮原文」放到 20 轮，让差异只来自上下文预算本身
    wide = base.model_copy(
        update={"agent": base.agent.model_copy(update={"max_history_turns": 20})}
    )
    tight = _ask(wide, "bench-ctx-tight")
    loose = _ask(
        wide.model_copy(
            update={
                "agent": wide.agent.model_copy(
                    update={
                        "context_budget_chars": 100_000,
                        "tool_output_chars": 20_000,
                        "retrieval_context_chars": 50_000,
                        "per_hit_chars": 20_000,
                        "history_context_chars": 50_000,
                    }
                )
            }
        ),
        "bench-ctx-loose",
    )
    aborted = _abort(base, "bench-ctx-abort")

    result = {"tight": tight, "loose": loose, "aborted": aborted}
    (out / "results.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), "utf-8")

    def delta() -> str:
        a, b = loose["input_tokens"] or 0, tight["input_tokens"] or 0
        saved = 100 * (a - b) / a if a else 0.0
        return f"{a} -> {b} token（少 {saved:.1f}%）"

    lines = [
        "# 3.3 / 3.7 证据（真模型 + 真业务库）",
        "",
        f"- 历史：同一 thread 预置 {HISTORY_TURNS} 轮（{tight['seeded_messages']} 条消息）",
        _facts(tight, "预算开"),
        _facts(loose, "预算关"),
        f"- token 差：{delta()}",
        "",
        "## 断连",
        "",
        f"- 返回耗时 {aborted['latency_ms']} ms，"
        f"SSE 带 `CLIENT_DISCONNECTED`：{aborted['has_error_event']}",
        f"- 本轮阶段 `{aborted['stage']}`；新增任务 {aborted['tasks_delta']} 条；"
        f"动作新增 {aborted['actions_delta']} 条",
        "",
        "## 答案片段（预算开）",
        "",
        f"> {tight['answer']}",
    ]
    (out / "index.md").write_text("\n".join(lines) + "\n", "utf-8")
    print("\n".join(lines))


if __name__ == "__main__":
    main()
