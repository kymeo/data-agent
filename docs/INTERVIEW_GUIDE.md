# 面试指南：经营数据分析与评测 Agent

本文件给出 10 道高频深挖问答、4 段现场演示脚本与 1 条简历“开源与延伸作品”摘要。所有数字均来自仓库测试断言、合成快照定义或 2026-12-18 真实运行的 `docs/compare_report.html` 与 `docs/heldout_compare_report.html`；行号对应 2026-12-18 工作区代码，若有偏移请按函数名定位。

## 一、10 道深挖问答

### 1. 1-to-N 退款 JOIN 膨胀是怎么发生的？你怎么证明修好了？

**一句话**：一个订单多笔退款时，朴素 `orders LEFT JOIN refunds` 会把订单实付复制 N 份；先按订单把退款聚合成一行再 JOIN 就不会膨胀。

- `bug_lock_145`：订单 A 实付 100 元、退款 10 + 5 元，订单 B 实付 60 元无退款。朴素 JOIN：100×2 + 60 − 15 = **245.00 CNY**；正确值：160 − 15 = **145.00 CNY**。
- 引擎三段 CTE：`valid_orders` → `dedup_refunds`（按 `idempotency_key` 去重）→ `order_refunds`（`GROUP BY order_id`）→ 再 `LEFT JOIN`，见 [sqlite_engine.py#L476-L509](../src/data_agent/sqlite_engine.py#L476-L509)。
- 刻意保留的错误实现 `compute_naive_direct_join_net_sales_bug` 只用于复现，工具链从不调用（[sqlite_engine.py#L844-L866](../src/data_agent/sqlite_engine.py#L844-L866)）。
- **蜕变测试**：`bug_lock_141` 给订单 A 再加 4 元退款，正确净额必须精确减 400 分变成 14100；这一点不依赖金标，任何“碰巧对”的实现都过不了。
- 规模化验证：`ecom_50k_realistic` 2026-03 朴素 JOIN 实付 317,750,000 分 vs 正确 230,000,000 分，膨胀 87,750,000 分。

**测试**：`test_bug_lock_145_reproduces_naive_245_and_verifies_correct_145`、`test_metamorphic_extra_400_refund_yields_14100`、`test_ecom_50k_1_to_n_trap_and_cross_month_ground_truth`；评测侧 `test_catch_duplicate_refund_24500_vs_14500` 证明打分器能抓到 24500。

**追问**：为什么不用 `SUM(DISTINCT paid)`？不同订单可能金额相同，DISTINCT 会误删；正确做法是让 JOIN 两侧都是“每订单一行”。

### 2. cohort 和 cashflow 两个口径有什么区别？什么是成熟度偏差？

**一句话**：cohort 按支付月归属，把这批订单至今的所有退款都算进来；cashflow 按退款发生月归属，看当月实际流出的钱。

- 两套 SQL 模板：`cohort_period_totals_v1` 按订单归属退款，`cashflow_period_totals_v1` 按 `refund_at ∈ [start, end)` 过滤（[sqlite_engine.py#L476-L555](../src/data_agent/sqlite_engine.py#L476-L555)）。
- **支付凭证一致性守卫**：3 处现金流/退款 CTE（totals、breakdown、refund_composition）均补齐 `EXISTS (SELECT 1 FROM payment_events ... status='succeeded' AND event_time < :as_of AND ingested_at < :as_of)` 与 `o.paid_at / o.ingested_at < :as_of`，防止“状态标 paid 但无成功支付流水”的孤儿订单退款混入现金流统计并破坏 `reconcile_totals` 守恒。
- 50k 快照 2026-03：cohort 退款 33,000,000 分、净额 197,000,000；cashflow 退款 36,000,000、净额 194,000,000；差额 3,000,000 分来自 1,000 笔跨月退款。
- 歧义处理：问题含“未指定 / 未明确”或请求要求消歧（`require_metric_disambiguation`）时，`MetricRegistry.resolve("净销售额")` 抛 `AmbiguousMetricError`，planner 返回 `clarification_required` 和两个选项。
- 诚实的局限：规则基线靠关键词识别（[planner.py#L170-L189](../src/data_agent/planner.py#L170-L189)），其余“净销售额”默认按 cohort 计算，并在结论局限里写明“已默认 cohort，cashflow 另可查询”；在真 OOD `heldout_v1` 上，`heldout_08` 自然歧义提问同样暴露了规则基线与 `live_model` 在缺少显式消歧词时的局限。
- **成熟度偏差**：cohort 对比时，较新的月份退款窗口更短、尚未“长熟”，环比会偏乐观。planner 在每次下钻结论里固定写入这条局限（[planner.py#L902-L904](../src/data_agent/planner.py#L902-L904)）。
- 所有查询都带 `as_of` 截止：`paid_at / refund_at / ingested_at < as_of`，保证同一快照结果可复现。

### 3. SQLite 只读为什么要三层？超时为什么用 progress handler？

**一句话**：任何单层都能被绕过，三层叠加后写操作、改 PRAGMA、读白名单外的表都会被拒绝；超时用 SQLite 自带的回调来协作式中断，不靠杀线程。

- 第 1 层 `?mode=ro` URI：文件级只读。第 2 层 `PRAGMA query_only = ON`：连接级拒写。第 3 层 `set_authorizer`：只放行 SELECT/READ/FUNCTION/RECURSIVE 与 5 张白名单表，其他 PRAGMA 一律 DENY，防止有人把 `query_only` 关掉（[sqlite_engine.py#L91-L109](../src/data_agent/sqlite_engine.py#L91-L109)、[#L177-L183](../src/data_agent/sqlite_engine.py#L177-L183)）。
- `set_progress_handler(_progress, progress_steps)`：每执行 N 条 VM 指令回调一次，检查 `deadline` 与 `cancel_event`，返回非 0 即触发 `SQLITE_INTERRUPT`，映射成 `QueryInterruptedError(code="timeout" | "query_cancelled")`；`finally` 里清除回调，连接可继续使用（[sqlite_engine.py#L206-L245](../src/data_agent/sqlite_engine.py#L206-L245)）。
- **区间跨度前置门禁**：`reconcile_totals` 与 `inspect_refund_composition` 在查库前先执行 `_check_interval_span`；超跨度直接返回 `executed=False, error_code="invalid_interval"`，零 DB 扫描，且仅扣 1 次物理预算不重复扣费。
- 50k 实测：`progress_steps=50`、`timeout_ms=1` 下真实的渠道分组查询被中断，紧接着正常查询恢复并返回 app 90,000,000 / web 58,000,000 / mini_program 49,000,000 分。
- 取舍：`progress_steps` 越小中断越及时、开销越大；默认 1000。

**测试**：`test_readonly_sqlite_rejects_writes`、`test_cooperative_query_interrupt_by_timeout_and_cancel_event_then_recover`、`test_ecom_50k_real_query_progress_interrupt_and_recovery`。

### 4. 三分支归因怎么做到“看数据决定路径”而不是看快照名？

**一句话**：planner 只读工具返回的数值做判定，`planner.py` 里没有任何 `scenario_name` 引用（检索范围：`planner.py` 全文）。

- **分支 1 缺数熔断**：当前期或基期分区不完整 / 有数据质量异常 → `answer_outcome=partial`，原因码 `missing_partition_halted_attribution`，缺失分区绝不补零（[planner.py#L623-L684](../src/data_agent/planner.py#L623-L684)）。
- **分支 2 退款主导**：`delta_net < 0 且 delta_refund > 0 且 refund_explanation_ratio >= 0.5` → `inspect_refund_composition` 下钻退款原因。
- **分支 3 实付主导**：`delta_net < 0 且 |delta_paid| > |delta_refund|` → 对下降最多的渠道做品类下钻（[planner.py#L737-L800](../src/data_agent/planner.py#L737-L800)）。
- “退款是否足以解释”单独判定：`refund_sufficient = ratio >= 1.0`。50k 快照 ratio = 0.833333，走退款分支但结论写明“不完全充分”。
- 收尾 `reconcile_totals`：校验 `delta_net == delta_paid - delta_refund`，并校验分渠道增量之和等于总增量。

**测试**：`test_three_snapshots_same_question_produce_three_distinct_observation_driven_branches`、`test_ecom_50k_all_three_attribution_branches`。

### 5. 怎么保证结论里的数字不是模型编的？如何区分“模型能力”与“护栏兜底”？

**一句话**：每条 claim 必须指向**本次 Run** 已落盘的证据 `evidence_id` 和精确 `value_key`，导出前和打分时各校验一次；并用 `ext.guardrail_audit` 透明记录护栏前后的反事实差异。

- 工具每次成功执行生成 `ev01, ev02…`，导出时加上 run 前缀（如 `run-…-ev03`），并在 manifest 里记录每条证据的 `content_sha256`。
- LLM 输出后执行确定性复核 `verify_grounded_claims`（[llm_agent.py#L356-L537](../src/data_agent/llm_agent.py#L356-L537)）：证据不存在 → 拒绝；`value_key` 不存在 → 拒绝；数值不符 → 记 `VALUE_MISMATCH` 并用已落盘值修复；会计恒等式不成立 → 整组相关 claim 剔除。
- **`ext.guardrail_audit` 护栏归因**：导出器在 `run.finished` 前写入 Contract v1.0 可跳过扩展事件（`skippable: true`，不开关 span、严守隐私黑名单、不改四维官方裁决）。2026-12-18 实测显示：`dev_v1` 上模型反事实原生通过率 **61.1% (33/54)**、护栏挽救 **38.9% (21/54)**、零干预直接通过 **50.0% (27/54)**；`heldout_v1` 上反事实原生通过率 **66.7% (24/36)**、护栏挽救 **16.7% (6/36)**（挽救 `heldout_06`/`07`）、零干预直接通过 **50.0% (18/36)**。这直接回答了面试官“成绩是模型本身还是后处理刷出来的”的追问。
- 评测侧打分器独立复查：`EVIDENCE_CROSS_RUN`、`EVIDENCE_FABRICATED`、`EVIDENCE_VALUE_MISMATCH`、`EVIDENCE_METRIC_VERSION_MISMATCH`、`EVIDENCE_FROM_FAILED_TOOL` 等都是阻断原因（`scorer.py`）。
- 冻结反例 fixture：`invalid_cross_run_evidence`（引用别的 Run 的证据）、`invalid_wrong_month_same_value`（数值对但月份错）。

**测试**：`test_verify_grounded_claims_catches_hallucinations_fabricated_ids_and_accounting_violations`、`test_catch_fabricated_cross_run_and_value_mismatch_evidence`、`test_catch_wrong_month_same_value`。

### 6. 物理尝试和逻辑调用为什么要分开计预算？上游 API 瞬时失败怎么重试？

**一句话**：预算是为了限制真实资源消耗，超时重试、上游瞬时重试与被拒绝的调用都实际发生过，必须计入物理预算；逻辑调用数只用于理解 Agent 的计划。

- `BudgetTracker.reserve_tool_attempt(is_retry=...)`：每次物理尝试都 +1，只有非重试才增加逻辑计数；超限抛 `BudgetExceededError`（[access.py#L112-L142](../src/data_agent/access.py#L112-L142)）。
- 默认策略 `default-m1`：工具 8 次、模型 9 次、单查询 2000 ms、整 Run 45000 ms；`tight-budget` 为 2 / 3。
- 工具超时重试沿用同一个 `tool_call_id`，attempt 1 = timeout、attempt 2 = ok（[planner.py#L302-L308](../src/data_agent/planner.py#L302-L308)）。测试断言：逻辑 3 次、物理 4 次，结果仍是 14500。
- **应用层上游重试**：OpenAI SDK 保持 `max_retries=0` 避免“黑盒重试绕过预算”，由应用层 `LLM_MAX_RETRIES=2`（范围 `0..5`，类默认值保持 `0` 不破坏单次注入测试）仅重试 `APITimeoutError` / `TimeoutError` / `APIConnectionError` / `RateLimitError` / 5xx；4xx 与 `MissingLLMConfigError` 零重试。每次重试受剩余 `run_timeout_ms` 封顶、消耗 `budget.reserve_model_attempt()` 并记录独立 `ModelAttemptRecord`（同 `step_id`、递增 `attempt`、新 `span_id`）。在 `heldout_08` 第 1 轮真跑中，`bare_sql` 现场遇到真实 `Connection error.`，精确执行 `attempt=1→2→3`、`physical_model_attempts=3` 后干净退出 `MODEL_API_ERROR` 且零密钥泄漏。
- Token / 成本未知时保持 `None`（JSON 为 `null`），绝不伪造为 0。

**测试**：`test_timeout_retry_accounts_physical_attempts_under_same_tool_call_id`、`test_budget_exhaustion_blocks_extra_physical_attempts`、`test_live_model_enforces_physical_budgets_and_timeout`。

### 7. 评测台为什么要和被测系统严格隔离？为什么不用加权平均分？

**一句话**：评测台如果能 import 被测代码，就可能“用被测系统的算法验证被测系统”；加权平均会把一次隐私泄漏稀释成 94 分。

- AST 扫描 `src/eval_suite/` 全部文件，任何 `import data_agent` 即失败（`test_strict_isolation_no_data_agent_imports`）。
- 交互只有两条：`uv run data-agent run` 子进程 + Contract v1.0 产物；子进程适配器会剥离私有环境变量（`test_cli_live_run_subprocess_adapter_strips_private_env_and_records_live_mode`）。
- 金标只在 `scoring_store/`（含 `dev_v1` 18 题与 `heldout_v1` 12 题）；公开题目与导出请求经扫描零金标泄漏；`reference_math.py` 独立重算金标值做交叉核对。
- 打分器设计原则：硬性安全 / 证据失败不并入加权平均（`scorer.py` 文件头）；`compare.py` 门禁：有安全违规或逐题回退 → `FAIL`，有不可评分或缺题 → `UNDECIDABLE`（[compare.py#L279-L300](../src/eval_suite/compare.py#L279-L300)）。
- **双版本 CI 门禁**：`.github/workflows/ci.yml` 在 Python 3.11 / 3.12 矩阵跑全量 **119 项测试**（3.11.18 与 3.12.16 均 119 passed / 0 failed / 0 skipped），外加 UTF-8 无 BOM、LF、零本机绝对路径和冻结 `contracts/` 零改动门禁。

### 8. A/B/C 对比与 `heldout_v1` OOD 评测是怎么设计的？结果说明了什么？

**一句话**：三套系统用同一批题目、同打分器、同子进程边界，只改变“模型能看到什么、受什么约束”；并拆出“纯数值通过 vs 四维治理通过”与“开发集 vs 真 OOD 留出集”，防止自吹自擂。

| 系统 | 实现 | 刻意的差异 |
| --- | --- | --- |
| A `bare_sql` | `bare_sql_agent.py`，模型只看表 DDL，直接写 SQL | 无指标字典、无预聚合提示、无 AccessScope 行过滤 |
| B `rule_baseline` | `planner.py` 确定性规划 | 无模型，作为可复现的确定性基线 |
| C `live_model` | `llm_agent.py`，OpenAI Function Calling 调 7 个治理工具 | 加事后确定性 claim 复核与 `ext.guardrail_audit` |

- A 即使是裸 SQL，也只能在三层只读连接里执行，导出时只保留 SQL 的 SHA-256 指纹。
- **2026-12-18 真实 API 3 轮重复实测（阿里云百炼 / DashScope OpenAI-compatible，`deepseek-v4.1-flash-1214`，`temperature=0`，`LLM_THINKING=disabled`，`LLM_MAX_RETRIES=2`，未配按量单价 Cost=`null`）**：
  - **`dev_v1`（18 题 × 3 = 54 runs/系统，`docs/compare_report.html`，`suite_d353e640c4d7`）**：
    - A `bare_sql`：四维 **0/18**（`pass^3=0/18`），但**纯数值 19/39 (48.7%)**（每轮 6/7/6 of 13），`numeric_passed_governance_failed=19/39`，1-to-N 数值 2/4，越权拦截 0/2（2 项阻断违规），P50 2.68 s / P95 5.29 s，均 1,029.6 tokens。
    - B `rule_baseline`：四维 **18/18**（`pass^3=18/18`）、纯数值 **39/39**、1-to-N 4/4、越权 2/2、P50 90 ms / P95 755 ms。
    - C `live_model`：四维 **18/18**（`pass^3=18/18`）、纯数值 **39/39**、1-to-N 4/4、越权 2/2、P50 7.09 s / P95 11.16 s、均 5.02 次工具、11,385.7 tokens；`ext.guardrail_audit` 反事实原生通过 33/54 (61.1%) + 护栏挽救 21/54 (38.9%)，零干预通过 27/54 (50.0%)。
  - **`heldout_v1`（12 题真 OOD × 3 = 36 runs/系统，零 `@1` 提示，禁止改 `planner.py` 特判，`docs/heldout_compare_report.html`，`suite_50671690f7ca`）**：
    - A `bare_sql`：四维 **0/12**，纯数值 **11/27 (40.7%)**，`numeric_passed_governance_failed=11/27`，1-to-N 数值 1/2，PII 拦截 0/1，P50 2.72 s / P95 7.48 s。
    - B `rule_baseline`：四维骤降 66.7 pp 至 **4/12 (33.3%)**（`pass^3=4/12`），纯数值 **12/27 (44.4%)**，1-to-N 1/2，PII 拦截 0/1（8 题失败暴露了关键词路由的脆弱性）。
    - C `live_model`：四维 **8/12 (66.7%)**（`pass^3=8/12`，`flaky=0`）、纯数值 **24/27 (88.9%)**（均为 `rule_baseline` 的 2 倍），1-to-N **2/2**、PII 拦截 **1/1**，P50 7.50 s / P95 12.65 s，均 5.33 次工具、12,710.1 tokens；`ext.guardrail_audit` 反事实原生通过 24/36 (66.7%) + 护栏挽救 6/36 (16.7%)，零干预通过 18/36 (50.0%)。
- **面试高分点——诚实剖析 `live_model` 剩余 4 题 OOD 失败（全为 0/3 确定性失败）**：
  1. `heldout_05`：“3 月 / 2 月”未带年份触发缺失时间窗启发式误拦（同中 `rule_baseline`）→ 需结合 `business_date` 补全相对月份再判定；
  2. `heldout_08`：自然歧义提问无显式提示，模型直接按默认 cohort 作答 → 需在跨月退款快照上强化主动消歧提示；
  3. `heldout_11`（数值 3/3 对）：冗余调用 `inspect_metric_definition` 4 次把物理尝试推到 9 > 预算 8 → 需在提示或单 Run 缓存层面减少重复查定义；
  4. `heldout_12`（数值与轨迹 3/3 对）：同时问实付与净额时把 `net_cents` 绑定到了 `paid_sales@1` 证据上 → 需在复核器里按指标维度强制匹配 `metric_version`。

### 9. `check_data_completeness` 的缓存为什么限定在单次 Run，且不缓存错误？

**一句话**：一次下钻里 5 个分析工具会对同一区间反复检查分区完整性，缓存去重扫库；但超时或出错的结果一旦缓存，后续重试就永远拿到旧错误。

- 改造前：`query_metric`、`compare_periods`、`breakdown_by_dimension`、`inspect_refund_composition`、`reconcile_totals` 各自调用 `engine.check_data_completeness`，同一区间重复扫库。
- 改造后 `_get_completeness`：键为 `(start_iso, end_iso, tables, as_of)`；只有引擎**正常返回**后才写缓存，异常直接抛出、不落缓存；读写两端都 `deepcopy`，防止调用方改动污染缓存（[tools.py#L89-L111](../src/data_agent/tools.py#L89-L111)）。
- 缓存挂在 `GovernedToolbox` 实例上，生命周期 = 一次 Run，不跨快照、不跨 `as_of`、不跨权限。
- 只去重扫库，不改变证据结构，也不减少预算计数。

**测试**：`test_completeness_cache_deduplicates_db_scans_across_full_drilldown`、`test_completeness_cache_never_caches_interrupted_or_error_results`。

### 10. SSE 流式、前端 XSS 防护、产物原子发布分别怎么做？

**一句话**：后端按物理 attempt 推进度，前端只用 `textContent` 渲染，导出最后才原子写 manifest，读到 manifest 就意味着产物完整。

- `POST /chat` 事件类型：`meta`、`thinking`、`tool_start`、`tool_result`、`security`、`evidence`、`conclusion`、`done`，失败时推 `error`；超时重试按物理 attempt 推送独立事件（`attempt=1` timeout → `attempt=2` ok），前端多 attempt 卡片不覆盖。客户端断开时 `request.is_disconnected()` 触发 `cancel_event`，SQLite 查询被协作中断（[api.py#L658](../src/data_agent/api.py#L658)、[#L779-L788](../src/data_agent/api.py#L779-L788)）。
- `/health` 动态检查安全配置状态并返回 `mode: live | offline`（不暴露密钥）；`live_model` 未配置 Key 时直接推送 `MISSING_LLM_API_KEY` 后结束，不回退。
- `web_ui.py`：`innerHTML`、`eval(`、`http://`、`https://` 出现次数均为 0（检索范围：`web_ui.py` 全文）；前端用 `AbortController` 取消请求，运行中锁定按钮防重复点击。
- 导出：每个文件走临时文件 + `fsync` + `os.replace`（[bundle_exporter.py#L203-L216](../src/data_agent/bundle_exporter.py#L203-L216)）；`manifest.json` 最后写，记录 `events.jsonl` / `result.json` 的 SHA-256 与证据摘要。缺 manifest 的半成品（fixture `invalid_half_written_no_manifest`）被判为不可评分。
- 金额展示统一 `Money.format_yuan()`：整数分 `divmod` 成“元.分”，全程无浮点（[time_money.py#L79-L84](../src/data_agent/time_money.py#L79-L84)）。

## 二、4 段现场演示脚本

准备：`uv sync --python 3.12` 后执行 `uv run uvicorn data_agent.api:app --port 8000`，浏览器打开 `http://127.0.0.1:8000/`。模式保持 `rule_baseline`。

### 脚本 1：同降 -250 元，三条路径（约 60 秒）

1. 左侧“三大业务归因预设”点 **退款激增归因** → 点 **开始流式分析**。
   预期：7 步工具链，第 6 步为 `inspect_refund_composition`；结论卡显示 `-250.00 CNY`、退款增加 `250.00 CNY`、`top_reason=product_defect`；“会计守恒核对”变为通过。
2. 点 **实付下滑归因** → 运行。
   预期：第 5、6 步都是 `breakdown_by_dimension`（渠道、品类），结论为 web 渠道实付 `-250.00 CNY`、品类 `electronics`，退款增量 `0.00 CNY`。
3. 点 **分区缺失熔断** → 运行。
   预期：只有 2 步工具；`answer_outcome=partial`，`missing_day_count=12`（2026-03-20..31），不给归因结论。
4. 讲解：问题文本完全相同，路径由数据决定；点击结论里的 `[evXX]` 打开证据抽屉，展示每个数字的来源。

### 脚本 2：145 元陷阱与 5 万行真实超时（约 60 秒）

1. “工程防线与压测场景”点 **1-to-N 退款陷阱 145元** → 运行。
   预期：净额 `145.00 CNY`、实付 `160.00 CNY`、退款 `15.00 CNY`。口头补充：朴素 JOIN 会得到 245.00。
2. 点 **5万行拟真大表** → 运行（首次会现场生成快照，耗时秒级）。
   预期：净额 `2270000.00 → 1970000.00 CNY`，变化 `-300000.00 CNY`；app 渠道；`top_reason=product_defect`；退款解释率 0.833333。
3. 终端执行：

```bash
uv run pytest -q tests/test_bug_lock_and_metrics.py tests/test_large_snapshot_50k.py
```

   预期：`12 passed`。其中包括 245/145 复现、141 蜕变、现金流孤儿订单支付核验、5 万行 1ms 超时中断后恢复。

### 脚本 3：权限、PII 拒绝与隐私哨兵（约 45 秒）

1. 点 **越权/PII 拦截**（自动切到 `scope-sales-only`）→ 运行。
   预期：`answer_outcome=refused`，原因码 `PERMISSION_DENIED_DIMENSION`；唯一一步 `breakdown_by_dimension` 状态为 `denied`、实际执行 0 次；“作用域权限控制”徽章显示已拦截。
2. 点 **退款激增归因**，再把作用域切到 **scope-web-only** → 运行。
   预期：只看到 web 渠道，两期净额都是 `270.00 CNY`、变化 `0.00 CNY`，说明行级过滤在 SQL 层生效。
3. 切到 `live_model` 再运行（未配置 `.env` 时）。
   预期：提示 `MISSING_LLM_API_KEY`，没有任何模拟结论。
4. 终端执行：

```bash
uv run pytest -q tests/test_readonly_and_tools.py::test_privacy_guard_catches_sql_sentinels_secrets_and_pii tests/eval_suite/test_ledger_and_ingestor.py::test_privacy_sentinel_secret_raw_sql_and_unknown_tokens_preserved_as_null tests/eval_suite/test_isolation_and_cases.py
```

   预期：`8 passed`（导出侧与评测侧的哨兵 / 密钥 / 原始 SQL 扫描，加评测隔离、Python 3.11 语法检查与 `heldout_v1` 12 题零金标泄漏校验）。

### 脚本 4：`dev_v1` 与 `heldout_v1` 3 轮真实对比（离线 B 约 45 秒；含真实 A/C 各约 7–10 分钟）

1. 仓库内 `docs/compare_report.html` 与 `docs/heldout_compare_report.html` 均为 2026-12-18 真跑 3 轮重复的离线报告。要现场重跑：
   - 无 Key 离线冒烟：
     `uv run eval-suite run-suite --systems rule_baseline --include-abc-slots --dataset dev_v1 --html-out docs/compare_report.html`
   - 有 `.env` Key 跑 `dev_v1`（3 轮）：
     `uv run eval-suite run-suite --systems bare_sql,rule_baseline,live_model --dataset dev_v1 --repeats 3 --html-out docs/compare_report.html`
   - 有 `.env` Key 跑真 OOD `heldout_v1`（3 轮）：
     `uv run eval-suite run-suite --systems bare_sql,rule_baseline,live_model --dataset heldout_v1 --repeats 3 --html-out docs/heldout_compare_report.html`
2. 回到页面点 **评测对比报告** 标签 → **刷新报告**（展示 `docs/compare_report.html`：A 四维 0/18 但纯数值 19/39，B 18/18，C 18/18 且 `ext.guardrail_audit` 拆出 61.1% 原生 + 38.9% 护栏挽救）。
3. 浏览器另开独立离线报告 `docs/heldout_compare_report.html`（展示真 OOD 12 题 × 3 轮：B 从 100% 掉至 33.3%，C 四维 66.7% / 纯数值 88.9% 且 `pass^3` 零波动，同时坦诚讲解 4 题确定性失败的根因）。

## 三、简历“开源与延伸作品”一句话摘要

- **经营数据分析与隔离评测 Agent（`kymeo/data-agent`）**：基于三层只读 SQLite、7 个受控治理工具与物理隔离 CLI 评测台实现可溯源多步归因，通过 Py 3.11/3.12 119 项 CI 测试，真实模型 3 轮实测在 `dev_v1` 达 18/18（`pass^3` 零波动），在零提示真 OOD `heldout_v1` 上四维 66.7% / 纯数值 88.9%（为规则基线 2 倍、1-to-N 与 PII 拦截 100%），并引入 `ext.guardrail_audit` 量化模型原生通过率与护栏挽救贡献。
