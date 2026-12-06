# 销售跟进 Agent

给一线销售用的客户跟进助手，接入渠道以企业微信为例。业务域固定为**保险续保**（`domains/insurance`），
外壳可换行业：换一份 domain pack 就换一套话术、规则与知识库。

技术栈：Python 3.12+ / FastAPI / Pydantic v2 / LangGraph / PostgreSQL 16（pgvector）/ SSE / nginx / Docker Compose / k8s / GitHub Actions。

## 一条链，六个动作

演示路径固定为一条会话、一条链路：

```
「查一下张伟」        → 查客户资料（只读 contacts）
「他有什么产品」      → 查持有资产（只读 assets）
「他手上还有什么待办」→ 查跟进任务（只读 tasks）
「帮他出一单续保」    → 生成保单草稿（写，先暂停等确认）
「确认执行」          → 落 assets 一行 + 审计 + 留痕（写）
「把那条待办删了」    → 逻辑删除（写，同样要确认）
```

写的是**保单**不是待办：出单参数（产品、保费、到期日）由 `propose_order` 从客户已有保单推——
优先「待续保」、其次到期最早，产品保费沿用、到期日 +1 年——不让模型现编，同一句话说两次要算出同一张单。
出单返回 `order_id`（`po-`），撤销待办返回 `task_id`（`tk-`）。

读请求直接返回；写请求停下来等人点，确认后继续跑同一个图。
对外四个接口：`POST /v1/chat` 起一轮、`POST /v1/chat/stream` 流式起一轮、`POST /v1/tasks/confirm` 接着跑完挂起的那一步、`GET /v1/tasks/pending`（含 `/{thread_id}` 单条）在进程重启后把「还没点的确认」重新列出来。

## 能力与状态

| 模块 | 状态 | 证据 |
|---|---|---|
| 一条链路两条分支：读走 `判意图 → 查档案 → 检索 → 答`，写再走 `出草稿 → 暂停 → 确认后落库`，共用一张图 | 已实现 | `benchmarks/2026-11-29-single-loop/` |
| 写动作暂停 + 确认回调 + TTL + 幂等重放 | 已实现 | `benchmarks/2026-11-28-confirm-*` |
| 出单落 `assets`：参数从已有保单推、`dedupe_key` 幂等、重放三次同号只多一张 | 已实现 | `tests/unit/test_create_order.py`、`tests/integration/test_chat_write.py` |
| RAG：30 条知识、双后端（hash-256 / bge-m3 1024 维）、无召回不调模型、引用编号校验 | 已实现 | hit@3 17/17、拒答 7/7、`benchmarks/2026-11-26-bge-m3/` |
| 对话流水 `messages`：原文 + 证据（模型/token/费用/召回 id/引用率），读写共用 `thread_id` | 已实现 | `benchmarks/2026-11-29-messages/` |
| 会话记忆：按水位线把早期对话压成结构化槽位（客户/保单/预算/异议/决定/下一步），原文只追加不删，压不坏就退回规则抽取 | 已实现 | 60 轮 8.48:1、会话事实 7/7、追问 5/5；`benchmarks/2026-11-29-memory/` |
| 敏感字段遮罩：写库、日志、响应、流式四个边界都过一遍，手机号/证件号/卡号/邮箱不落明文 | 已实现 | 真模型一轮四处扫描命中 0；单次 0.005 ms；`benchmarks/2026-11-29-masking/` |
| 预算刹车：单任务按「已落轨迹行数 + 已花金额（含本次预留）」在调模型前停，全局日预算在网关拦 | 已实现 | 3 条题超限组 `llm_called=False`、耗时 180–325 ms；对照组 1014–1489 ms、$0.000143–0.000170；`benchmarks/2026-11-29-budget/` |
| 流式断连取消：客户端断开时取消正在跑的图，本轮标 `aborted`，不再产生写操作 | 已实现 | 断连 1.82 ms 返回、`CLIENT_DISCONNECTED`、新增任务/动作均 0；`benchmarks/2026-11-29-context/` |
| 上下文预算：档案 > 召回片段 > 历史，按分数裁片段、按字符裁单段、卡 system 总长，截断留痕 | 已实现 | 20 轮历史同题：input 2747 → 1136 token（少 58.6%），到期日/资产状态仍在；`benchmarks/2026-11-29-context/` |
| 操作审计 `actions`：一次写操作一行，幂等键 + 部分唯一索引 | 已实现 | `benchmarks/2026-11-28-idempotent-replay/` |
| 状态持久化：`AsyncPostgresSaver` 默认（`checkpoint_dsn` 留空即跟随业务库），`:memory:` 需显式指定 | 已实现 | `benchmarks/2026-11-28-checkpointer/` |
| 重启恢复：挂起线程写进 `agent_threads` 索引，换一个进程仍能列出、取出文案、接着确认 | 已实现 | `tests/integration/test_recovery.py`（两个 `create_app` 实例） |
| 一条轨迹两种视角：`runs` 表按 `trace_id` 串起一次请求的每个节点，落库节点另带 `task_id`，出单（`po-`）与撤待办（`tk-`）各能按号串起来 | 已实现 | `tests/integration/test_runs.py` |
| 业务库只有 Postgres：单一 store 实现，测试按「每用例一个临时 schema」隔离 | 已实现 | `tests/integration/test_store_contract.py` |
| 评测：39 条金标（读 17 / 写 7 / 拒答 7 / 注入 8），一条命令出成功率、平均步数、单位成功成本、P95 延迟 | 已实现 | 31 条版基线 28/31 = 90.3%，3.74 步，$0.000094/次成功，P95 1890.9 ms；`benchmarks/2026-11-29-eval/` |
| 入口闸：注入 / 超长 / 黑名单词在**进图之前**拦，命中 403 `RISK_4004` 且三张表零新增 | 已实现 | `tests/unit/test_input_gate.py`、`tests/integration/test_input_guard.py` |
| 风控链：限流 / 配额 / 预算 / 注入检测 / 模型白名单 / 熔断（纯内容规则前移到入口闸，带状态的仍留网关） | 已实现 | — |
| 观测：首字延迟、token、费用、往返耗时写日志与指标 | 已实现 | — |
| 前端控制台：流式渲染、确认按钮、调用详情 | 已实现 | `frontend/assets/app.js` |
| 多租户隔离 | **未实现**：`tenant_id` 由请求带入，进程层未校验 | — |
| 真逐 token 流式 | **未实现**：按 SSE 帧下发，但模型输出整段到达 | — |

测试：`377 passed / 1 skipped`（唯一跳过项是没装 `anthropic` 的适配器用例）。
测试需要 Postgres：默认连本地容器 `sales-pg`（`0.0.0.0:5482`），可用 `PG_TEST_DSN` 覆盖；连不上直接失败，不静默跳过。
CI：lint / format / test（三个 Python 版本，每个 job 带一个 pgvector service）/ mypy / bandit / pip-audit / 密钥扫描。

## 一次请求经过什么

```
POST /v1/chat
 ├─ 参数校验        Pydantic，extra="forbid"
 ├─ 风控链          限流 → 配额 → 预算 → 注入检测 → 模型白名单（fail_closed）
 ├─ 意图判定        classify_intent（规则），判「会不会改库」而不是「像不像提问」
 ├─ 读路径          查档案 → 检索 → 答：召回为空直接拒答，不花模型钱；引用编号校验后剥掉编造的
 ├─ 写路径          查档案 → 检索 → 出草稿（出单参数从已有保单推）→ 暂停：返回 thread_id + confirm_question
 ├─ 确认回调        /v1/tasks/confirm：验权限 → 验 TTL → 幂等键去重 → 执行 → 审计
 └─ 留痕            messages（一条消息一行）+ actions（一次操作一行）+ structlog（一次请求一行）
```

## 关键取舍

- **读写都走一张图**：读是「循环跑一轮」的退化情形。分开读能省到 0.01 ms，但检索、留痕、
  错误处理要维护两份，且真的漏过一处（流式读分支）；合流后读 4.11 ms，换一份留痕、一处判定。
  翻案条件是读 QPS 上千或 P99 进 1 ms。完整记录见项目目录下的决策文档 D-1。
- **写判错的代价不对称**：读判成写只是多问一句；写判成读就是「假成功」——库没动还告诉人做了。
  所以判据取「这一轮会不会改库」。
- **无召回不交给模型**：本地判空直接拒答，编造编号在渲染前剥掉，不靠提示词约束。

## 端口与启动

| 服务 | 宿主机 | 容器内 |
|---|---|---|
| 前端 | 3000 | 80 |
| 后端 | 8080 | 8000 |
| Postgres（pgvector） | 5482 | 5432 |
| Redis（可选） | 6379 | 6379 |

```bash
cd deploy && docker compose up --build
# 前端 http://localhost:3000
# 后端 http://localhost:8080/health/ready
```

后端默认 `LLM_PROVIDER=fake`，不配密钥即可跑通全链路。接真模型改
`backend/config/local.yaml` 的 `llm.provider`，密钥用 `secret://` 引用挂载。

业务库只有 Postgres 一种后端，配置项就一条（`app.store_dsn`，必填，空值启动即失败）：

```yaml
app:
  store_dsn: postgresql://postgres:postgres@localhost:5482/postgres
```

本地跑（compose 里已经有 `postgres` 服务，容器内连 `postgres:5432`；只想跑后端时用宿主机端口）：

```bash
docker run -d --name sales-pg -e POSTGRES_PASSWORD=postgres \
  -p 5482:5432 pgvector/pgvector:pg16
cd backend && .venv/bin/python -m pytest -q       # 每个用例自动建/删一个 schema
```

`agent.checkpoint_dsn` 留空即跟随 `store_dsn`：同一个库、另外三张 `checkpoint*` 表加一张
`agent_threads` 索引表。这样重启（或换副本）之后，挂起的确认框还在，`GET /v1/tasks/pending` 列得出来。
真正要一个独立库时才填这个字段；写 `:memory:` 是显式的「重启即丢」，只给一次性脚本用。

## 目录

```
.
├── backend/
│   ├── src/app/        # api / agent（graph·runtime·confirm·tasks）/ store / llm / security / retrieval
│   ├── tests/          # unit / integration / e2e / contract
│   ├── config/         # base + local/test/staging/prod
│   ├── benchmarks/     # 每次改动的数字与原始证据，按日期归档
│   ├── scripts/        # eval.sh 等可复现的测量与评测入口
│   └── Dockerfile
├── frontend/           # 静态页面 + nginx（无 npm 构建）
├── deploy/             # docker compose + k8s 清单
└── .github/workflows/  # 前后端分别跑
```

## 已知边界

- 业务库只有 Postgres 一种后端：代价是「克隆下来先得起一个库」（`docker run` 一行），换来的是
  `seq` 靠唯一索引冲突重试、行级权限、备份/PITR 都变成库的事，不用再维护两套占位符与两套 DDL；
- 业务库、向量库、checkpoint 现在**共用一个实例**（不同表），彼此仍不共享事务：确认写业务表与写
  checkpoint 是两次提交，中间失败会留下「保单写了、checkpoint 没更新」这种半格状态，靠幂等键重放收口；
- `agent_threads` 是派生索引，不是状态：索引坏了 `scripts/rebuild_threads.py` 能从 checkpoint 重建；
  索引过期只让列表页不显示，不影响 `confirm`（TTL 判的是 checkpoint 里的暂停时间）；
- `GET /v1/tasks/pending` 只列 `awaiting_confirm`，且默认上限 20 条；没在等人的线程单条查询返回 404 `NO_PENDING`；
- 没有「确认框自动清理」任务：过期线程只是不再出现在列表里，checkpoint 行仍在增长，需与 `messages` 一起做保留策略；
- `messages` 原文保留 90 天的策略已定口径，**清理任务未实现**；
- 轨迹的节点顺序靠进程内 `seq`；改一行代码不改契约，但多副本部署下**不能**用它排跨进程的先后，
  真要多机串行得换统一序列或按 `created_at + 插入序` 在库侧定序；
- 出单只覆盖「续保」这一种：客户名下没有可续保保单时直接 422 `NO_ASSET_TO_RENEW`，不会凭空造一张；到期日固定 +1 年（2/29 退 365 天），没有退单、批改、一单多保单；
- 写动作落的是 `assets`（保单表），没有单独的 `orders` 表：交易态与资产态挤在同一个 `status` 列，将来接保司核心或支持退单要拆表，理由与翻案条件见决策记录 D-10；
- 恢复会重跑被 `interrupt` 打断的那个节点，所以确认轨迹的第一行是 `await_confirm` 的第二次执行；
  这是真实执行次数，不是重复记账；
- 拒答闸只装在**知识检索**路径上：业务外的问题若被判成闲聊，会走直答、不带引用（评测里 3/7 就是这么漏的），
  补法是在闲聊前加一道业务边界闸，未做；
- 记忆压缩只覆盖**读**路径：写路径仍走「档案 + 草稿 + 确认」，不带历史；水位线（`covered_seq`）只前移，
  要回滚只能手工清 `thread_memory` 那一行；
- 槽位抽取「宁可漏，不可编」：规则抽不到的字段就留空，靠原文兜底；模型压缩失败或返回非法 JSON 时退回规则，
  只影响这一轮上下文丰度，不挡请求；
- 压缩率的收益随轮数增长，短会话（十几轮）压不出倍数，只压出「进 prompt 的部分不再线性涨」；
- 遮罩是**正则基线**，不是合规保证：手机号写成少见格式（全角、带括号）仍可能漏，要按行业语料补 pattern；
- `messages` 落库是**脱敏后**的文本（`meta.pii_masked` 留痕），明文不可回查；业务确需回查要单独加密列并控权限；
- 流式遮罩会把「疑似号码开头」的尾巴扣住，最多让结尾一串数字延迟一帧输出；异常中断时这段尾巴不会补发；
- 单任务预算只在**读路径**的模型调用前判断：写路径的草稿目前是模板拼的、没有模型花费，
  接模型时必须复用同一个 `TaskBudget` 判断；
- 金额判断带一笔固定预留（`agent.assumed_call_cost_usd`，默认 0.0002 美元），不是精确计费：
  它买的是「第一笔调用前也能拦住」，代价是极小额上限会偏早停；
- 全局日预算在网关生效，拦的是**模型调用**，不是请求本身——纯拒答/不调模型的请求仍会正常返回；
- 断连取消只覆盖**读路径**：写路径在确认前本来就不写库，断开只是没人确认；模板直连模型的流式分支按块检查断连，
  已发出的块不撤回；
- 取消读取会留下「已经跑过的那几个节点」的轨迹行（真实执行过，不做补删），但不会落下业务写操作；
- 上下文预算按**字符**算，不按 token：中文场景按「约 2 字符 ≈ 1 token」估，精确 token 仍由网关 `max_input_chars` 兜底；
- 裁剪优先级是硬的：档案 > 召回片段 > 历史；档案被截时保头保尾，中间的补充说明会丢，
  极端长档案下「尾部才写的例外条款」也可能只留一半；
- 预算只在装配 prompt 时生效；单条问题本身超长（比如贴了一整段合同）不属于这层能救的范围，靠输入侧长度规则拦；
  超了返回 `429 RISK_4006 budget_exceeded`；
- 确认只支持「同意 / 拒绝」，不支持改参数后再批；
- 认人靠已知姓名表做子串匹配，同句多名只取最早出现，重名会认错；
- 每个只读问答也写一条 checkpoint，PG 下是真实增长，需与 `messages` 一并做保留策略；
- 前端无登录，`subject_id` 固定传 `web-console`；接真实鉴权必须由后端从令牌取。

## License

MIT，见 [LICENSE](LICENSE)。
