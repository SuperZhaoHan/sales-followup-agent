# 直答接检索（阶段 3 第一步）

日期：2026-11-29 · 基线：`1e54ada`

## 为什么做这一步

聊天框是项目里唯一能打字的地方，但它走的 `/v1/chat` 是纯模型直调（`retriev`、`knowledge` 各 0 次命中）。
RAG 只活在 `knowledge_search` 工具里，而工具只在图里被调用，图又没有发起入口——等于**线上没有任何 RAG 入口**。
用户问"去年理赔率"，裸模型会编一个数字；拒答逻辑在工具里，聊天框走不到。

## 改了什么

- 新增 `src/app/agent/knowledge_answer.py`：`answer_with_knowledge`（检索 → 生成 → 引用校验），
  空召回直接回拒答、**不调模型**。
- `api/v1/chat.py`：没指定模板且意图是 `ask_knowledge` 时走上面这条；其余保持原逻辑。
- `api/v1/schemas.py`：`ChatResponse` 增加 `retrieved / traceable / refused / llm_called` 四个可选字段。
- `api/deps.py`：新增 `get_retriever`。
- `domains/insurance/intents.yaml`：`ask_knowledge` 补 6 个词（免赔额/等待期/报销/保额/保费/能赔）。
- 新增 `scripts/measure_knowledge_chat.py`、`tests/unit/test_knowledge_answer.py`(5)、
  `tests/integration/test_chat_knowledge.py`(3)。

## 数字（哈希 256 维 / 内存后端，假模型）

| 指标 | 值 |
| --- | --- |
| 语料条数 / 召回条数 | 30 / 1（top1 0.44） |
| 检索耗时 | 0.335 ms（中位，50 次） |
| 知识请求端到端（含检索+拼装+假模型） | 0.34 ms |
| 拒答请求（不调模型） | 0.319 ms |
| input tokens：纯模型 → 带资料块 | 2 → 68（+66） |
| 拒答省下 | 68 input / ~7 output tokens，折算 $0.000022（deepseek-chat 单价） |

真模型口径（1.x 实测，bge-m3 远程 embedding）：单次查询 248 ms——**耗时在"算向量"这一步，不在检索**。
内存后端 0.335 ms 与它差三个数量级，原因就是 embedding 走 HTTP。

## 三条验收用例

1. 知识类问题 → `retrieved` 非空、`llm_called=True`；
2. 闲聊 → `retrieved=None`（不是 `[]`，两者语义不同：没走检索 vs 走了没召回）；
3. 知识库没有（"去年理赔率"）→ `refused=True`、`llm_called=False`、usage 全 0。

## 已知局限（写清，不藏）

1. **只接了非流式** `/v1/chat`；`/v1/chat/stream` 仍是纯模型，前端默认走 stream 时感受不到这一步。
2. **给了模板就不接检索**：模板等于调用方接管提示词，两套约束会打架。
3. **多轮指代查不准**：只用最后一句用户话当 query，"那它多少钱"这类会走拒答兜底（宁可拒，不编）。
4. 召回 1 条是哈希基线的正常水平；换 bge-m3 后同题应召回更多条。
5. `estimate_tokens` 对中文偏保守（2 tokens 对应 11 个字），所以 token 绝对值只能同尺子比较，不能当账单。

## 下一步

`messages` 表 + 两条路径共用 `thread_id`（留痕），再给图加内部 `start()`（发起能力）。
