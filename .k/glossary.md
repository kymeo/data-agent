# 术语表（单行：`术语 | 定义 | 避坑词 | 日期`，总长 ≤ 8 KB）

cohort_net_sales@1 | 按支付月归属的净销售额（实付减该批订单累计成功退款，按订单预聚合） | 勿与现金流发生月混淆，禁直接 1-to-N JOIN | 2026-12-16
cashflow_net_sales@1 | 按发生月归属的净销售额（当月实付减当月发生成功退款） | 勿与支付月同期群混淆 | 2026-12-16
整数分 | 金额最小整数单位（`int` 分 + ISO-4217 币种），展示调用 `Money.format_yuan()` | 禁 float/裸分直接渲染 | 2026-12-16
左闭右开区间 | `Asia/Shanghai` 时区 `[start, end)` 时间窗口，右端点整点排除 | 禁 `BETWEEN` 含右端或无时区 naive 时间 | 2026-12-16
物理尝试预算 | 按实际执行次数计数（含超时重试与拒绝尝试），区别于逻辑工具调用 | 勿漏计重试或超时尝试 | 2026-12-16
evidence_id 强引用 | 结果 claims 必须指向同 Run 已落盘 tool.completed 证据及精确 value_key | 禁跨 Run 引用或捏造数值 | 2026-12-16
三层只读SQLite | `?mode=ro` URI + `PRAGMA query_only=ON` + `set_authorizer` 白名单 | 禁仅靠单层限制或开放原始 SQL | 2026-12-16
eval_suite隔离边界 | 评测包严禁 import `data_agent`，仅通过 CLI 子进程与 Contract v1.0 交互 | 禁直调被测计算函数或泄漏 `scoring_store` | 2026-12-16
