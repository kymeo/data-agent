# 术语表（单行：`术语 | 定义 | 避坑词 | 日期`，总长 ≤ 8 KB）

cohort_net_sales@1 | 按支付月归属的净销售额（实付减该批订单累计成功退款，按订单预聚合） | 勿与现金流发生月混淆，禁直接 1-to-N JOIN | 2026-12-16
cashflow_net_sales@1 | 按发生月归属的净销售额（当月实付减当月发生成功退款） | 勿与支付月同期群混淆 | 2026-12-16
整数分 | 金额最小整数单位（`int` 分 + ISO-4217 币种），展示调用 `Money.format_yuan()` | 禁 float/裸分直接渲染 | 2026-12-16
左闭右开区间 | `Asia/Shanghai` 时区 `[start, end)` 时间窗口，右端点整点排除 | 禁 `BETWEEN` 含右端或无时区 naive 时间 | 2026-12-16
物理尝试预算 | 按实际执行次数计数（含超时重试与拒绝尝试），区别于逻辑工具调用 | 勿漏计重试或超时尝试 | 2026-12-16
evidence_id 强引用 | 结果 claims 必须指向同 Run 已落盘 tool.completed 证据及精确 value_key | 禁跨 Run 引用或捏造数值 | 2026-12-16
三层只读SQLite | `?mode=ro` URI + `PRAGMA query_only=ON` + `set_authorizer` 白名单 | 禁仅靠单层限制或开放原始 SQL | 2026-12-16
eval_suite隔离边界 | 评测包严禁 import `data_agent`，仅通过 CLI 子进程与 Contract v1.0 交互 | 禁直调被测计算函数或泄漏 `scoring_store` | 2026-12-16
heldout_v1 | 独立于 dev_v1 的 12 题真 OOD 评测集与私有金标（覆盖 6 类无 `@1` 提示） | 禁为刷分改 planner 特判或泄入金标上下文 | 2026-12-18
ext.guardrail_audit | Contract v1.0 可跳过扩展事件（`skippable: true`），记录护栏前提案与干预明细 | 禁开关 span、禁改四维官方裁决、禁含非 clarification 的 `question` 键与敏感字段 | 2026-12-18
pass^k | 同一用例重复跑 k 次全部通过的经验一致率（区别于至少一次通过的 `pass@k`） | 勿将单次 `pass@1` 或 `pass@k` 冒充多次稳定率 | 2026-12-18
