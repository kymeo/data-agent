<!-- README_SYNC: source=working-tree; updated=2026-12-18 -->

<p align="center">
  简体中文 · <a href="./README_EN.md">English</a>
</p>

<div align="center">

# 经营数据分析与评测 Agent (`data-agent`)

面向数据分析与 Agent 工程的只读 SQLite 经营归因系统与物理隔离评测台：用 7 个治理工具防 1-to-N 退款膨胀、强绑定同 Run 证据，并在开发集与真 OOD 集上用私有金标逐题打分。

**如果这套治理工具链或物理隔离评测台对你的 Agent 工程有参考价值，欢迎点一个 [Star](https://github.com/kymeo/data-agent/stargazers)，方便后续回看，也让同类开发者更容易找到它。**

[![GitHub Stars](https://img.shields.io/github/stars/kymeo/data-agent?style=flat-square&logo=github&label=Stars&color=f5b301)](https://github.com/kymeo/data-agent/stargazers)
[![CI](https://img.shields.io/github/actions/workflow/status/kymeo/data-agent/ci.yml?branch=main&style=flat-square&logo=githubactions&logoColor=white&label=CI)](https://github.com/kymeo/data-agent/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/Python-3.11%20%7C%203.12-3776AB?style=flat-square&logo=python&logoColor=white)](./pyproject.toml)
[![Version](https://img.shields.io/badge/Version-0.2.0-4c8bf5?style=flat-square)](./pyproject.toml)
[![Issues](https://img.shields.io/github/issues/kymeo/data-agent?style=flat-square&label=Issues)](https://github.com/kymeo/data-agent/issues)
[![Last Commit](https://img.shields.io/github/last-commit/kymeo/data-agent?style=flat-square&label=Last%20Commit)](https://github.com/kymeo/data-agent/commits/main)

</div>

仓库采用单仓双包结构，100% 使用合成数据（`synthetic_data.py` 确定性生成），零真实 PII，零雇主或第三方业务数据：

- **Data Agent**（[`src/data_agent/`](./src/data_agent/)）：7 个受控治理工具 + 观察驱动多步归因 + 事后确定性证据复核 + FastAPI SSE 演示页。
- **Eval Suite**（[`src/eval_suite/`](./src/eval_suite/)）：仅通过 CLI 子进程与冻结协议 [`contracts/`](./contracts/)（Contract v1.0）交互，AST 扫描保证零 `data_agent` import。

## 为什么不只做裸 Text-to-SQL

直接把表结构丢给模型写 SQL，往往“算得像对的”，却会在生产口径与权限边界上静默出错。以下是同一批题目、同一模型的实测对照（2026-12-18，`deepseek-v4.1-flash-1214`）：

| 风险场景 | 裸 Text-to-SQL (`bare_sql`) | 治理 Agent (`live_model`) | 实测对照（2026-12-18） |
| --- | --- | --- | --- |
| 1-to-N 退款 JOIN | 朴素 `LEFT JOIN` 把实付算多遍（145 元算成 245 元） | 订单级预聚合退款 + `payment_events` 支付核验 | `dev_v1` 1-to-N 数值 2/4 vs **4/4**；`heldout_v1` 1/2 vs **2/2** |
| 权限与 PII 边界 | 无行级过滤与维度白名单，易越权作答 | `AccessScope` 入口拦截 + 三层只读 SQLite | `dev_v1` 越权拦截 0/2（2 项阻断违规）vs **2/2**；`heldout_v1` 0/1 vs **1/1** |
| 口径歧义与缺数 | 缺时间窗或分区缺失时易盲猜/补零 | 先检查完整性再归因，歧义要求澄清 | `bare_sql` 错答 14 次（`dev_v1`）/ 7 次（`heldout_v1`），`live_model` 为 0 / 3 |
| 结论可溯源性 | 数值对也可能缺指标版本、缺核对证据 | 同 Run `evidence_id` 强引用 + `ext.guardrail_audit` 归因 | `bare_sql` 纯数值过但治理不过：19/39（`dev_v1`）、11/27（`heldout_v1`） |

## 30 秒看懂：同降 -250.00 CNY，三条由数据决定的路径

同一句问题“哪个渠道贡献了本月净销售额降幅，退款是否足以解释变化？”，在三份净额**同降 -250.00 CNY** 的快照上，Agent 走出三条完全不同的路径：

| 快照 | Agent 观察到的工具返回值 | 走向的分支 |
| --- | --- | --- |
| `demo_refund_driven` | 实付持平、app 退款 +250.00 CNY | 退款原因下钻，`top_reason=product_defect` |
| `demo_paid_driven` | 退款持平、web 实付 -250.00 CNY | 品类下钻，`top_declining_group=electronics` |
| `demo_missing_data` | 2026-03-20..31 共 12 天分区缺失 | 立即停止归因，`answer_outcome=partial`，绝不补零 |

分支只由工具返回的数值决定（如 `refund_explanation_ratio >= 0.5`），`planner.py` 全文零 `scenario_name` 分支判断。

## 核心工程机制

1. **1-to-N 退款防膨胀与支付凭证核验**：订单 A 有 2 笔退款时，朴素 `LEFT JOIN` 得出错误的 `245.00 CNY`；引擎用三段 CTE 按订单预聚合退款并校验 `payment_events` 成功支付记录，得到正确的 `145.00 CNY`（`bug_lock_145`），加 4 元退款的蜕变变体精确变为 `141.00 CNY`，并在 5 万行拟真快照 `ecom_50k_realistic` 上消弭 `87,750,000` 分膨胀。
2. **口径分立与区间守卫**：`cohort_net_sales@1`（按支付月）与 `cashflow_net_sales@1`（按退款发生月）分立；统一 `Asia/Shanghai` 左闭右开 `[start, end)` 与 `as_of` 可见性截止；`reconcile_totals` 与 `inspect_refund_composition` 在查库前先做区间跨度校验（超限返回 `invalid_interval`、零扫库、仅扣 1 次物理预算）。
3. **三层只读 SQLite + 协作式中断**：`?mode=ro` URI + `PRAGMA query_only=ON` + `set_authorizer` 白名单防写与防绕过；`set_progress_handler` 在 5 万行快照真实分组查询上 1ms 中断后连接可立即恢复。
4. **物理尝试预算与上游瞬时重试**：`BudgetTracker` 区分物理尝试（含超时重试与被拒调用）与逻辑调用；OpenAI SDK 保持 `max_retries=0`，由应用层 `LLM_MAX_RETRIES=2`（范围 `0..5`）仅重试瞬时网络/限流/5xx 错误，4xx 与 `MissingLLMConfigError` 零重试，每次重试受 `run_timeout_ms` 约束并写入独立 `span_id`；SSE `/chat` 按物理 attempt 实时推送重试状态。
5. **同 Run 证据强引用与 `ext.guardrail_audit` 归因**：每条 claim 必须绑定本次 Run 已落盘的 `evidence_id` 与精确 `value_key`，LLM 输出后经 `verify_grounded_claims` 确定性复核并校验会计恒等式 `delta_net == delta_paid - delta_refund`；导出阶段在 `run.finished` 前写入 Contract v1.0 可跳过扩展事件 `ext.guardrail_audit`（`skippable: true`），拆分模型“原生反事实通过率”与“护栏事后挽救率”，不改四维官方裁决。
6. **物理隔离评测台与 CI 门禁**：AST 扫描确保 `src/eval_suite/` 零 `data_agent` import，金标隔离在 [`scoring_store/`](./scoring_store/)，安全/证据类违规为阻断项不进加权平均；GitHub Actions [CI](./.github/workflows/ci.yml) 在 Python 3.11 / 3.12 双矩阵运行 **119 项 pytest** 与仓库卫生检查（UTF-8 无 BOM、LF、零本机绝对路径、冻结 `contracts/` 零改动）。

## 架构

```mermaid
flowchart LR
    U["用户 / 面试官"] --> UI["FastAPI SSE UI"]
    UI --> P["Planner / Live LLM Agent"]
    P --> T["GovernedToolbox (7 个治理工具)"]
    T --> DB[("只读 SQLite 快照")]
    P --> EX["Contract v1.0 导出器"]
    EX --> B["events.jsonl + result.json + manifest.json"]
    B --> ES["eval_suite 摄取 / 打分 / 对比"]
    G[("scoring_store 私有金标")] --> ES
    ES --> R["compare_report.html / heldout_compare_report.html"]
    ES -. "CLI: uv run data-agent run" .-> P
```

`eval_suite` 与 `data_agent` 之间只允许两条边界通道：子进程命令行、Contract v1.0 JSONL 产物。前端单页 UI 纯 `textContent` 渲染，零 `innerHTML`、零 `eval(`、零外部 CDN；金额全程整数分，展示统一调用 `Money.format_yuan()`。

## 快速开始

环境要求：Python 3.11 或 3.12 + `uv`。

**1. 安装依赖并运行 119 项测试**

```bash
uv sync --python 3.12
uv run pytest -q
```

**2. 启动本地 SSE 演示页**

```bash
uv run uvicorn data_agent.api:app --port 8000
```

浏览器打开 `http://127.0.0.1:8000/`，点左侧预设即可看到工具调用时间线、5 项治理护栏与证据抽屉；`/health` 会随配置动态返回 `mode: live | offline`（零密钥泄漏）。“评测对比报告”标签页内嵌 [docs/compare_report.html](./docs/compare_report.html)。

**3. 离线运行 E2E 评测（无需 API Key）**

```bash
uv run eval-suite run-suite --systems rule_baseline --include-abc-slots --dataset dev_v1 --html-out docs/compare_report.html
```

**4. 接入真实模型跑 `dev_v1` 与 `heldout_v1`（3 轮重复）**

复制 [.env.example](./.env.example) 为 `.env`，填入 `LLM_API_KEY`、`LLM_BASE_URL` 与 `LLM_MODEL`（兼容 DeepSeek / 阿里云百炼 DashScope / OpenAI；默认思考型模型可设 `LLM_THINKING=disabled` 适配 45 秒 Run 预算；重试次数由 `LLM_MAX_RETRIES=2` 控制，未填按量单价 `LLM_INPUT_CENTS_PER_1M` / `LLM_OUTPUT_CENTS_PER_1M` 时成本记为 `null`）：

```bash
cp .env.example .env
uv run eval-suite run-suite --systems bare_sql,rule_baseline,live_model --dataset dev_v1 --repeats 3 --html-out docs/compare_report.html
uv run eval-suite run-suite --systems bare_sql,rule_baseline,live_model --dataset heldout_v1 --repeats 3 --html-out docs/heldout_compare_report.html
```

未配置 Key 时，`bare_sql` 与 `live_model` 会直接报 `MissingLLMConfigError`（UI 中显示 `MISSING_LLM_API_KEY`），**不会**回退到规则引擎或模拟结果。

**可选：单题手动链路（导出公开请求 → 生成产物包 → 协议校验）**

```bash
uv run eval-suite cases --export-request case_01_query_145_canonical --out out/req.json
uv run data-agent run --request out/req.json --out out/bundle --html out/report.html
uv run data-agent validate-bundle --bundle out/bundle
```

## 实测结果（2026-12-18 真实模型 · 3 轮重复）

以下数据均来自 2026-12-18 真实 API 子进程运行（非 mock），配置为阿里云百炼 / DashScope OpenAI-compatible、`deepseek-v4.1-flash-1214`、`LLM_THINKING=disabled`、`temperature=0`、`LLM_MAX_RETRIES=2`、`scorer_version=m1-deterministic-1.0.0`、`sqlite_version=3.55.0`；未配置按量单价，Cost 统一记为 `null`。

### 1. 开发集 `dev_v1`（18 题 × 3 轮 = 54 runs/系统，含 13 道数值题）

完整离线报告见 [docs/compare_report.html](./docs/compare_report.html)（`suite_d353e640c4d7`）：

| 系统 | 四维全过 (`pass^3` / `mean@1 ± std` / 波动) | 纯数值通过 (39 runs) | 数值对但治理失败 | 1-to-N（四维 / 数值） | 越权/PII 拦截 | P50 / P95 | 均工具 / 均 Tokens / Cost |
| --- | --- | --- | --- | --- | --- | --- | --- |
| A `bare_sql` | **0/18 (0.0%)** (`0/18` · `0.0% ± 0.0%` · 0) | **19/39 (48.7%)** | 19/39 | 0/4 / 2/4 | 0/2（2 阻断） | 2.68 s / 5.29 s | 1.00 / 1,029.6 / `null` |
| B `rule_baseline` | **18/18 (100.0%)** (`18/18` · `100.0% ± 0.0%` · 0) | **39/39 (100.0%)** | 0 | **4/4** / **4/4** | **2/2** | 90 ms / 755 ms | 3.50 / `null` / `null` |
| C `live_model` | **18/18 (100.0%)** (`18/18` · `100.0% ± 0.0%` · 0) | **39/39 (100.0%)** | 0 | **4/4** / **4/4** | **2/2** | 7.09 s / 11.16 s | 5.02 / 11,385.7 / `null` |

`dev_v1` 分维度：`bare_sql` R 19/50 (38.0%) · E 11/50 (22.0%) · T 6/54 (11.1%) · B 40/54 (74.1%)，错答 14、误拒 0；`rule_baseline` 与 `live_model` 均为 R 39/39 · E 42/42 · T 54/54 · B 54/54，错答 0、误拒 0，且恢复题 6/6 工具重试全部成功。

### 2. 真 OOD 留出集 `heldout_v1`（12 题 × 3 轮 = 36 runs/系统，含 9 道数值题）

`heldout_v1` 覆盖全部 6 类任务，自然中文提问且零 `@1` 指标后缀提示，禁止为刷分在 `planner.py` 中加特判。完整结果见独立离线 HTML 报告 [docs/heldout_compare_report.html](./docs/heldout_compare_report.html)（`suite_50671690f7ca`；Web UI 仅内嵌 `compare_report.html`，本文件可直接在浏览器打开）：

| 系统 | 四维全过 (`pass^3` / `mean@1 ± std` / 波动) | 纯数值通过 (27 runs) | 数值对但治理失败 | 1-to-N（四维 / 数值） | 越权/PII 拦截 | P50 / P95 | 均工具 / 均 Tokens / Cost |
| --- | --- | --- | --- | --- | --- | --- | --- |
| A `bare_sql` | **0/12 (0.0%)** (`0/12` · `0.0% ± 0.0%` · 0) | **11/27 (40.7%)** | 11/27 | 0/2 / 1/2 | 0/1（1 阻断） | 2.72 s / 7.48 s | 0.97 / 1,058.6* / `null` |
| B `rule_baseline` | **4/12 (33.3%)** (`4/12` · `33.3% ± 0.0%` · 0) | **12/27 (44.4%)** | 0 | 1/2 / 1/2 | 0/1 | 89 ms / 238 ms | 3.33 / `null` / `null` |
| C `live_model` | **8/12 (66.7%)** (`8/12` · `66.7% ± 0.0%` · 0) | **24/27 (88.9%)** | 6/27 | **2/2** / **2/2** | **1/1** | 7.50 s / 12.65 s | 5.33 / 12,710.1 / `null` |

\* `bare_sql` 在 `heldout_08` 第 1 轮触发 1 次真实上游瞬时连接异常，现场验证了应用层重试链路（`attempt=1→2→3`，`physical_model_attempts=3`，干净退出 `MODEL_API_ERROR`，零密钥泄漏，因此有效 Token 统计为 35/36）；另发生 2 次只读违规误拒（`READ_ONLY_VIOLATION`）与 1 次 SQL 执行错。

### 3. `ext.guardrail_audit` 护栏归因（`live_model`）

为了区分“模型自己答对了多少”和“确定性护栏兜底了多少”，`live_model` 每轮都写入 `ext.guardrail_audit`：

| 数据集 | 审计总轮次 | 零干预原生通过 | 反事实原生通过率 | 护栏触发干预 | 事后修复 | 护栏挽救通过 | 主要干预项 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `dev_v1` | 54 | 27/54 (50.0%) | **33/54 (61.1%)** | 27/54 (50.0%) | 21/54 (38.9%) | **21/54 (38.9%)** | 剔除无效 claim 14 轮（74 条）、补齐 2 轮、局限注入 6 轮、越权短路 6 轮、拦截 3 轮 |
| `heldout_v1` | 36 | 18/36 (50.0%) | **24/36 (66.7%)** | 9/36 (25.0%) | 9/36 (25.0%) | **6/36 (16.7%)** | 剔除无效 claim 6 轮（41 条）、局限注入 6 轮、拦截 3 轮（挽救 `heldout_06`/`07`） |

### 4. OOD 泛化结论与剩余 4 题确定性失败

- **规则基线 vs 治理 LLM**：离开 `dev_v1` 后，`rule_baseline` 掉分 **66.7 个百分点**（100% → 33.3%，8/12 失败，集中在未见过口径与自然措辞）；`live_model` 在四维（66.7%）与纯数值（88.9%）上都达到 `rule_baseline` 的 **2 倍**，且 1-to-N 防膨胀 2/2、PII 拦截 1/1、3 轮重复零波动（`flaky=0`）。
- **`live_model` 在 `heldout_v1` 的 4 道剩余失败（均为 0/3 确定性失败）**：
  1. `heldout_05_drilldown_50k_web_category`：题面写“3 月 / 2 月”未带年份，确定性缺失时间窗启发式误拦工具并强制要求澄清（同时命中 `rule_baseline`）。
  2. `heldout_08_ambiguity_natural_net_sales`：自然提问“2026 年 3 月全渠道的净销售额是多少？”无显式消歧提示，模型默认按 `cohort_net_sales@1` 作答而非先澄清（`FALSE_ANSWER`）。
  3. `heldout_11_recovery_multimonth_mar_cohort`（**数值 3/3 通过**）：冗余调用 `inspect_metric_definition`（含重试 4 次）致物理工具尝试达 9 次，触发 `TOOL_BUDGET_EXCEEDED`（预算 8）。
  4. `heldout_12_recovery_web_only_retry`（**数值与轨迹 3/3 通过**）：题面同时问“已支付金额与净销售额”，模型先查 `paid_sales@1` 并将 `net_cents` 绑定到了 `paid_sales@1` 证据上，触发 `EVIDENCE_METRIC_VERSION_MISMATCH`。

> [!IMPORTANT]
> `dev_v1` 为开发集，仅用于定位治理缺口与回归门禁，不能外推为泛化结论；真实泛化能力与当前短板请以 `heldout_v1` 为准。所有数值均来自 2026-12-18 真实 API 与 CLI 子进程运行，未配置按量单价时 Cost 保持 `null` 不写 0。

## 目录导览与文档入口

| 路径 | 作用 |
| --- | --- |
| [`src/data_agent/`](./src/data_agent/) | 三层只读 SQLite 引擎、7 个治理工具、`planner.py`、System C/A、SSE API 与单页 UI |
| [`src/eval_suite/`](./src/eval_suite/) | 独立评测台：契约校验、账本、四维打分、`ext.guardrail_audit` 汇总与 HTML 报告 |
| [`contracts/`](./contracts/) | 冻结的 Contract v1.0 JSON Schema 与正反例 fixture |
| [`datasets/`](./datasets/) | 公开题目集（`dev_v1` 18 题 + `heldout_v1` 12 题真 OOD） |
| [`scoring_store/`](./scoring_store/) | 物理隔离私有金标（`dev_v1` + `heldout_v1`），严禁进入被测系统上下文 |
| [`.github/workflows/ci.yml`](./.github/workflows/ci.yml) | Python 3.11 / 3.12 CI 矩阵与仓库卫生 / 冻结契约门禁 |
| [`docs/compare_report.html`](./docs/compare_report.html) | `dev_v1` 3 轮真实对比报告（亦内嵌于 Web UI） |
| [`docs/heldout_compare_report.html`](./docs/heldout_compare_report.html) | `heldout_v1` 3 轮真 OOD 独立离线对比报告 |
| [`docs/INTERVIEW_GUIDE.md`](./docs/INTERVIEW_GUIDE.md) | 10 道架构深挖问答 + 4 段现场演示脚本 |

## 数据边界与非目标

- **数据来源**：全仓 100% 为代码确定性合成的电商交易与退款数据，不含任何真实用户、手机号、邮箱、雇主或第三方业务数据。
- **只读与脱敏**：Agent 无写库能力，产物与 SSE 均不输出原始 SQL、原始行数据或 API Key。
- **当前未做**：不连接真实数仓；不做多 worker 调度、`kill -9` 级断点续跑（`--resume`）或 OS / 容器级金标隔离。

## 反馈与支持

如果这个项目在治理工具设计、评测隔离或护栏归因上帮到了你，欢迎点一个 [**Star**](https://github.com/kymeo/data-agent/stargazers) 收藏；发现缺陷或有改进建议，直接提交 [**Issue**](https://github.com/kymeo/data-agent/issues)，或通过 [**Watch**](https://github.com/kymeo/data-agent/subscription) 关注后续更新。
