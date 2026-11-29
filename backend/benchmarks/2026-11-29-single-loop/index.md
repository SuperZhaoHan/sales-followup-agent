# 阶段 3 第三步：读也收进同一条循环（唯一出口）

日期：2026-11-29
commit：`67153df`

## 一句话结论

聊天框**只有一个出口**了：`/v1/chat`（含 stream）的所有请求都进同一条循环。
读走完直接答，写停在确认框上。之前的「直达」降级为循环内的一个 callable，
不再是一条独立的对外路径。

## 改了什么

| 文件 | 改动 | 为什么 |
| --- | ---- | ------ |
| `agent/graph.py` | 新增 `answer` 节点 + `route_after_retrieve` | 读路径的产出（答复/召回/引用）也归循环管 |
| `agent/graph.py` | `thread_config(thread_id, subject)` | 身份是请求上下文，挂 config 不进 state |
| `agent/knowledge_answer.py` | 新增 `answer_plain` | 闲聊与「不检索」用同一个返回类型，下游不必写两套分支 |
| `agent/runtime.py` | 新增 `AskOutcome` / `AgentRuntime.ask()` | 读的唯一入口，与 `start`/`confirm` 共用 `thread_id` |
| `api/v1/chat.py` | 全部请求走 `runtime.ask()` / `runtime.start()` | 不再有第二套编排 |
| `api/v1/chat.py` | `/chat/stream` 读分支改为跑循环后整段吐出 | 前端默认勾流式，必须能通 |
| `main.py` | 运行时注入 `gateway` + `model` + pack 阈值 | 读的回答是依赖，不是 handler 的事 |

## 数字（`scripts/measure_single_loop.py`，20 次取中位）

| 指标 | 值 | 说明 |
| --- | --- | --- |
| 裸回答（不经过图） | **0.01 ms** | 检索 + 模型都是桩，只为量编排差 |
| 循环回答（图 + 存档） | **4.11 ms** | 同一条链，多了编排与 checkpoint |
| 编排与存档开销 | **4.1 ms** | 这就是「一个循环」的票价 |
| 写路径暂停 / 确认 | 2.24 ms / 1.13 ms | 沿用 `measure_chat_write.py` |
| PG 存档器额外开销 | +16.7 ms | 2.2 实测：内存 5.7 ms vs PG 22.4 ms |

**结论**：循环本身不贵（毫秒级）；贵的是把 checkpoint 换成 Postgres。所以
「一个循环」在内存/CI 里没有成本，在生产里要为每条只读问答多写一次存档。

## 三条可失败用例

1. `test_same_input_twice_same_node_sequence`：节点序列变成
   `classify → fetch → retrieve → answer`，两次跑必须逐字一致。
2. `test_chitchat_skips_every_lookup`：闲聊走 `answer` 且 `use_knowledge=False`，
   查档与检索都必须为 0 次。
3. `test_read_question_answers_without_confirm`：读必须返回 `status=answered`、
   `confirm_question=None`，但**要有 `thread_id`**，否则下一句追问接不上。

## 现在的对外形状（仍然两个）

| 方法 | 路径 | 作用 |
| ---- | ---- | ---- |
| POST | `/v1/chat`（含 stream） | 唯一入口：所有请求进循环；写会停在确认框 |
| POST | `/v1/tasks/confirm` | 唯一续跑：带 `thread_id` + `approved` |

## 已知局限（主动说，不藏）

1. **循环是显式状态机，不是「模型每步自选工具」**。节点顺序由代码固定，
   模型只决定「怎么答」，不决定「下一步调哪个工具」。要真到 agent 档，
   得给网关加 tool-calling，再把路由交给模型——这是下一步升级，不是现在。
2. **流式是伪流式**：读分支跑完循环后整段吐出。真逐字要 `answer` 节点支持 stream。
3. **模板模式仍是直连模型**（`template_name` 有值时不进循环），这是显式调试开关，
   演示不使用；但它确实是第二套路径，面试被问要承认。
4. **每个只读问答都写一条 checkpoint**，PG 下是真实的存储增长，
   需要跟 `messages`（留痕）一起定保留策略。
5. **认人仍只认已知名字**（沿用上一步的局限）。
