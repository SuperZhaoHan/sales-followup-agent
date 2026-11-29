# 单任务预算基线

- 单次预留额 `assumed_call_cost_usd` = 0.0002
- 单任务金额上限（拦截组）= 0.0001，单任务步数上限（拦截组）= 2

### 默认配置（对照组）

| 问题 | HTTP | stop_reason | llm_called | spent_usd | 耗时 ms |
| --- | --- | --- | --- | --- | --- |
| 重疾险的等待期一般多久？ | 200 | stop | True | 0.000168 | 1488.72 |
| 百万医疗的免赔额是多少？ | 200 | stop | True | 0.0001434 | 1014.38 |
| 轻症一般赔保额的多少？ | 200 | stop | True | 0.0001698 | 1359.0 |

### 单任务金额超限

| 问题 | HTTP | stop_reason | llm_called | spent_usd | 耗时 ms |
| --- | --- | --- | --- | --- | --- |
| 重疾险的等待期一般多久？ | 200 | budget_exceeded | False | 0.0 | 324.61 |
| 百万医疗的免赔额是多少？ | 200 | budget_exceeded | False | 0.0 | 179.89 |
| 轻症一般赔保额的多少？ | 200 | budget_exceeded | False | 0.0 | 232.1 |

### 单任务步数超限

| 问题 | HTTP | stop_reason | llm_called | spent_usd | 耗时 ms |
| --- | --- | --- | --- | --- | --- |
| 重疾险的等待期一般多久？ | 200 | max_steps_exceeded | False | 0.0 | 591.57 |
| 百万医疗的免赔额是多少？ | 200 | max_steps_exceeded | False | 0.0 | 187.56 |
| 轻症一般赔保额的多少？ | 200 | max_steps_exceeded | False | 0.0 | 189.78 |

### 全局日预算 = 0（risk 层）

| 问题 | HTTP | stop_reason | llm_called | spent_usd | 耗时 ms |
| --- | --- | --- | --- | --- | --- |
| 重疾险的等待期一般多久？ | 429 | None | None | None | 518.51 |
| 百万医疗的免赔额是多少？ | 429 | None | None | None | 487.38 |
| 轻症一般赔保额的多少？ | 429 | None | None | None | 372.28 |

判定：拦截组的 `llm_called` 必须是 false；对照组必须 true。
