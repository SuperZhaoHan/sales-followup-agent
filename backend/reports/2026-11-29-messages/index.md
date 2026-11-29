# 阶段 3 · 第四步：对话流水落库（`messages`）

日期：2026-11-29 · 提交 `87667ae` · CI run `46226061520`（success）

## 一句话

直答和写动作现在共用同一个 `thread_id`，说的话和「凭什么这么答」都落进 `messages`，
但**写失败不挡回答**——留痕是旁路，不是业务的前置条件。

## 三张表各管一件事

| 表 | 记什么 | 一行代表 | 会不会丢 |
| --- | --- | --- | --- |
| 请求日志（structlog） | 谁问、问什么、答什么、模型、token、成本、延迟 | 一次请求 | 会，按文件轮转 |
| `messages` | 会话里每一句话 + 证据 | 一条消息 | 不丢，append-only |
| `actions` | 谁动了什么、结果、幂等键 | 一次写操作 | 不丢 |

`actions` 只记「改数据的动作」，直答往那里写等于往操作账本塞垃圾——
所以「对话本身」的账需要单独一本，这就是 `messages` 的唯一理由。

## 表结构

```
id TEXT PRIMARY KEY           -- msg- + sha256(thread_id|seq|role)[:12]
thread_id TEXT NOT NULL       -- 读和写共用同一个
seq INTEGER NOT NULL          -- 会话内自增，锁内算
role TEXT NOT NULL            -- user / assistant / system
content TEXT NOT NULL         -- 原文，不截断
meta TEXT NOT NULL DEFAULT '{}'  -- 证据：model/tokens/cost/latency/retrieved/traceable/refused...
tenant_id TEXT
created_at TEXT NOT NULL
UNIQUE(thread_id, seq)
INDEX idx_messages_thread(thread_id, seq)
```

`seq` 不交给数据库自增：要的是「会话内连续、没有洞」，`MAX(seq)+1` 在写锁里算，重复就撞唯一索引。

## 四个写入点

1. `/v1/chat` 读分支：`user` 原文 + `assistant` 回答，meta 带召回 `chunk_id`、`traceable`、`refused`、`llm_called`。
2. `/v1/chat` 写分支：`user` 原文 + `assistant` 的 `confirm_question`，meta 带 `intent`、`customer_name`、`status=awaiting_confirm`。
3. `/chat/stream` 的同两条分支：同上，meta 补 `channel="stream"`。
4. `/v1/tasks/confirm`：追加 `role="system"`，`已执行：tk-xxx` 或 `确认结果：declined`。

## 一个数字（`scripts/measure_messages.py`）

| 指标 | 数值 |
| --- | --- |
| 写一轮（问 + 答两条） | **0.846 ms**（中位，100 轮） |
| 读一整轮（含 meta 反序列化） | **0.049 ms** |
| 20 轮会话正文 + 证据 | 7 960 字节 / 40 条 |
| 平均一条（含行开销估算） | **228 字节** |
| 10 万条磁盘占用 | **21.7 MB** |

所以保留策略的算术很干脆：原文留 90 天，10 万条也就 20 MB 级；
过 90 天删正文、只留统计行，表不会无限长。

## 四条用例（`tests/integration/test_messages.py`）

| 用例 | 锁的是哪条口径 |
| --- | --- |
| `test_read_turn_keeps_evidence_in_meta` | 直答也留痕，且 meta 里有 `retrieved`——答错能复现 |
| `test_one_thread_links_read_then_write_then_confirm` | 问 → 答 → 建任务 → 确认，`seq` 1..5 连续，五种角色 |
| `test_long_question_is_not_truncated` | 200+ 字原文一字不少；截断等于把证据改成摘要 |
| `test_message_write_failure_does_not_break_answer` | `append_message` 抛异常，HTTP 仍是 `answered` |

最后一条是这节的「可失败用例」：把存储打坏，业务必须照常。

## 已知代价（不藏）

- 每个读请求多两次写入；流式分支也是（回答完才写，不阻塞首帧）。
- `tenant_id` 目前由请求带入，进程层没做隔离——多租户仍是欠账。
- SQLite 单文件；搬 Postgres 时 `seq` 的算法要换成 `ON CONFLICT`/序列，行锁语义不同。
- 90 天保留策略**还只是口径，没写清理任务**。
