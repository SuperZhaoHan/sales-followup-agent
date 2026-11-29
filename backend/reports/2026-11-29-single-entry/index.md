# 阶段 3 第二步：单入口分流（写动作转图）

日期：2026-11-29
commit：`538c9b8`（后端）+ 本轮前端/流式补充

## 一句话结论

聊天框**一个入口**进来了：判到有副作用就转图，图停在确认框上；人点确认才写库。
「直达」与「图」不再是两条并列的对外接口，而是一条入口里的两条分支。

## 改了哪几处

| 文件 | 改动 | 为什么 |
| ---- | ---- | ------ |
| `agent/runtime.py` | 新增 `StartOutcome` + `AgentRuntime.start()` | 图只有 `confirm()`（续跑），没有起跑。**内部方法，不新增对外路由** |
| `api/v1/chat.py` | 意图为 create/delete → `runtime.start()`，返回 `thread_id` + `confirm_question` | 入口只有 `POST /v1/chat`；对外仍是「一个发起 + 一个确认回调」 |
| `api/v1/chat.py` | `/v1/chat/stream` 同样转图，只发一帧 `awaiting_confirm` | 前端默认勾着流式；只改非流式等于线上没改 |
| `agent/customer_match.py` | 已知名字表子串匹配，最早出现者优先 | 图要 `{"task", "customer_name"}`，聊天框只有一句话，没人认出"张伟" |
| `domains/insurance/intents.yaml` | `create_task` 补「建个提醒 / 建提醒 / 加个提醒」 | 原词表只有「建个待办」，演示那句话压根不命中 |
| `api/v1/schemas.py` | `ChatRequest.thread_id`、`ChatResponse.status/thread_id/confirm_question` | 前端拿 `thread_id` 才能把两次请求接成一条会话 |
| `store/sqlite_store.py` | `list_contact_names()` | 认人需要「已知名字集合」 |
| `frontend/assets/app.js` | 收到 `awaiting_confirm` 画两个按钮，点完回 `/v1/tasks/confirm` | 演示要能在界面上点通，而不是 curl |

## 五个数字（`scripts/measure_chat_write.py`）

| 指标 | 值 | 口径 |
| ---- | -- | ---- |
| start 暂停耗时 | 中位 **2.24 ms** / 最大 5.54 ms | 20 次，InMemorySaver，假依赖不调模型 |
| 暂停时写库行数 | **0 行** | 「停住」的定义就是还没写 |
| confirm 落库耗时 | **1.13 ms** | 一次确认 |
| 重放后写库行数 | **1 行** | 连点两次确认不多写（幂等键生效） |
| 节点序列 | classify → fetch → retrieve → draft → await_confirm（停）→ commit | 同一条链，写只发生在最后一个节点 |

无库全量测试：**290 passed / 9 skipped**（新增 11 条：单测 6、集成 5）。

## 三条可失败用例

1. `test_start_stops_at_confirm_without_writing`：跑到 `awaiting_confirm` 时 `commits == []`。
   任何"边跑边写"的实现都会在这里挂。
2. `test_confirm_after_start_commits_once`：确认后只写一次；再确认不写第二次。
3. `test_stream_entry_also_routes_write_to_graph`：流式入口也必须是 `awaiting_confirm`，
   防止"改了非流式就算改完"。

## 接口现状（对外只有两个）

| 方法 | 路径 | 作用 |
| ---- | ---- | ---- |
| POST | `/v1/chat`（及 `/v1/chat/stream`） | **唯一发起入口**；读→直答/检索，写→转图并停在确认 |
| POST | `/v1/tasks/confirm` | **唯一续跑入口**；带 `thread_id` + `approved` |

业界对应物：LangGraph `Command(resume=…)`、Temporal `SignalWorkflowExecution`、
Step Functions `SendTaskSuccess`、OpenAI `submit_tool_outputs`——都是「另一个端点 + 带实例 id」。

## 已知局限（面试要主动说）

1. **认人只认已知名字**：库里没有的名字、代称（"我那个客户"）都认不出，会退回知识/闲聊路径。
2. **同句多个客户名只认最早出现的**，不做消歧（2.8 已拍板不做多候选）。
3. **重名**（两个"张伟"）会认错人，需要上层加校验。
4. **`thread_id` 由前端任意给**，可被猜到/复用；多租户隔离仍未做。
5. **确认只能 bool**，不能改参数再批（要改只能取消后重说）。
6. **没有 run 状态查询接口**：会话断开后只能靠 `thread_id` + 确认接口反查结果。
