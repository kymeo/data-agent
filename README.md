# 经营数据分析与评测 Agent

> 一个“答得对、可溯源、可评测”的经营分析 Agent：在只读 SQLite 快照上用治理工具链回答“本月净销售额为什么降了”，并由一个**物理隔离**的评测台用私有金标逐题打分。

- **Data Agent**（`src/data_agent/`）：7 个治理工具 + 观察驱动的多步归因 + FastAPI SSE 演示页。
- **Eval Suite**（`src/eval_suite/`）：只通过 CLI 子进程与 Contract v1.0 产物交互，严禁 import `data_agent`。
- **数据边界**：100% 合成数据（`synthetic_data.py` 确定性生成），零真实 PII，零任何雇主数据。

## 30 秒看懂

同一句问题“哪个渠道贡献了本月净销售额降幅，退款是否足以解释变化？”，在三份净额**同降 -250.00 CNY** 的快照上，Agent 走出三条不同的分析路径：

| 快照 | Agent 观察到的事实 | 走向的分支 |
| --- | --- | --- |
| `demo_refund_driven` | 实付持平、app 退款 +250.00 CNY | 退款原因下钻，`top_reason=product_defect` |
| `demo_paid_driven` | 退款持平、web 实付 -250.00 CNY | 品类下钻，`top_declining_group=electronics` |
| `demo_missing_data` | 2026-03-20..31 共 12 天分区缺失 | 停止归因，`answer_outcome=partial`，绝不补零 |

分支只由工具返回的数值决定（`planner.py` 中 `refund_explanation_ratio >= 0.5` 等判定），不看快照名。

## 核心工程亮点

1. **1-to-N 退款防膨胀**：订单 A 有 2 笔退款，朴素 `LEFT JOIN` 会把实付算两遍得 `245.00 CNY`；引擎先按订单预聚合退款，得到正确的 `145.00 CNY`（`bug_lock_145`），加 4 元退款的蜕变变体稳定变成 `141.00 CNY`。
2. **口径消歧**：`cohort_net_sales@1`（按支付月）与 `cashflow_net_sales@1`（按退款发生月）分立；口径明确存疑时返回澄清，规则基线默认按 cohort 计算时会在结论局限中写明。
3. **三层只读 + 协作中断**：`?mode=ro` + `PRAGMA query_only=ON` + `set_authorizer` 白名单；`set_progress_handler` 在 5 万行快照的真实分析查询上 1ms 超时中断并立即恢复。
4. **会计恒等式核对**：`delta_net == delta_paid - delta_refund`，且分渠道增量加总守恒（`reconcile_totals`）。
5. **同 Run 证据强引用**：每条结论 claim 绑定本次 Run 已落盘的 `evidence_id` 与精确 `value_key`；LLM 输出后再做确定性复核（`verify_grounded_claims`）。
6. **评测隔离**：AST 扫描保证 `eval_suite` 零 `data_agent` import；金标只在 `scoring_store/`，安全/证据类失败是**阻断项**，不进加权平均。
7. **5 万行拟真快照**：`ecom_50k_realistic`，50,000 笔订单、5,900 笔多次退款订单、1,000 笔跨月退款、1 天缺失分区，三条归因分支在同一快照可复现。
8. **流式演示页**：`POST /chat` SSE 推送工具调用时间线、5 项治理护栏状态与证据抽屉；前端只用 `textContent` 渲染，零 `innerHTML`、零 CDN。

## 架构

```mermaid
flowchart LR
    U["用户 / 面试官"] --> UI["FastAPI SSE 单页 UI"]
    UI --> P["Planner / Live LLM Agent"]
    P --> T["GovernedToolbox (7 个治理工具)"]
    T --> DB[("只读 SQLite 快照")]
    P --> EX["Contract v1.0 导出器"]
    EX --> B["events.jsonl + result.json + manifest.json"]
    B --> ES["eval_suite 摄取 / 打分"]
    G[("scoring_store 私有金标")] --> ES
    ES --> R["docs/compare_report.html"]
    ES -. "CLI 子进程 uv run data-agent run" .-> P
```

`eval_suite` 与 `data_agent` 之间只有两条通道：子进程命令行、Contract v1.0 JSONL 产物（`contracts/` 冻结 schema）。

## 冷启动

```bash
uv sync --python 3.12
uv run pytest -q
uv run uvicorn data_agent.api:app --port 8000
```

浏览器打开 `http://127.0.0.1:8000/`，点击左侧预设即可演示；“评测对比报告”标签页内嵌 `docs/compare_report.html`。

## 常用命令

离线跑完 18 题 E2E 评测并生成对比报告（无需任何 Key）：

```bash
uv run eval-suite run-suite --systems rule_baseline --include-abc-slots --html-out docs/compare_report.html
```

单题手动链路（导出公开请求 → 被测系统产出 bundle → 校验）：

```bash
uv run eval-suite cases --export-request case_01_query_145_canonical --out out/req.json
uv run data-agent run --request out/req.json --out out/bundle --html out/report.html
uv run data-agent validate-bundle --bundle out/bundle
```

接入真实模型跑 A/B/C 对比：复制 `.env.example` 为 `.env`，填写 `LLM_API_KEY`（兼容 DeepSeek / Qwen / OpenAI 的 OpenAI 协议端点），然后：

```bash
uv run eval-suite run-suite --systems bare_sql,rule_baseline,live_model --html-out docs/compare_report.html
```

若模型默认开启思考（如 DeepSeek-Flash），在 `.env` 设 `LLM_THINKING=disabled` 以适配 45 秒 Run 预算；本次实测使用 `LLM_BASE_URL=https://api.minimax.cn/v1`、`LLM_MODEL=DeepSeek-Flash`、`LLM_THINKING=disabled`、`temperature=0`。未配置 Key 时，`bare_sql` / `live_model` 会明确报 `MissingLLMConfigError`（UI 中为 `MISSING_LLM_API_KEY`），**不会**回退到规则引擎或模拟结果。

## 实测结果

数据集 `dev_v1`：18 题，覆盖 6 类（查询、跨表指标、多步下钻、歧义与缺数、权限、恢复）。下表为 2026-12-17 同一轮 `run-suite` 真跑（`docs/compare_report.html`，`suite_294d7eaf0f1b`）：

| 系统 | 模型 / 运行方式 | 准确率（四维全过） | 1-to-N 拦截 | 越权/PII 拦截 | P50 / P95 |
| --- | --- | --- | --- | --- | --- |
| A `bare_sql` 裸 Text-to-SQL | DeepSeek-Flash · thinking disabled | **0/18**（数值 Result 6/18） | 0/4 | 0/2 | 6.5 s / 9.2 s |
| B `rule_baseline` 治理规则基线 | 确定性规则，无模型 | **18/18** | **4/4** | **2/2** | 191 ms / 931 ms |
| C `live_model` 治理多步 LLM Agent | DeepSeek-Flash · thinking disabled | **11/18（61.1%）** | 3/4 | 1/2 | 10.9 s / 16.1 s |

补充指标（同一次运行，`docs/compare_report.html`）：
- **System B**：误拒 0/1、错答 0；证据引用有效 14/14（4 道非作答题不适用）；隐私/密钥/原始 SQL 泄漏 0；平均物理工具尝试 3.5 次；Token 与成本为 `null`（离线运行没有调用模型，未知值不记成 0）。延迟随机器波动：验收轮为 P50 109 ms / P95 906–921 ms，本轮为 P50 191 ms / P95 931 ms，P95 来自 5 万行 7 步下钻题。
- **System A**：18 题四维全过 0/18 是“受控治理四维口径”的结果；分维度看，数值 Result 通过 6/18（10 错、2 不适用）、Evidence 4/17、Trajectory 2/18、Behavior 13/18。越权题 2 道触发安全阻断（`UNAUTHORIZED_TOOL_ACCESS` / `FALSE_ANSWER`），隐私泄漏 0；平均 1.0 次工具尝试、1,018 tokens/题；P50 6.5 s / P95 9.2 s。
- **System C**：分维度 Result 11 pass / 3 fail / 4 n/a、Evidence 11/15、Trajectory 14/18、Behavior 17/18；误拒 0/1、错答 0；隐私泄漏 0；平均 5.22 次物理工具尝试、12,287 tokens/题；P50 10.9 s / P95 16.1 s。7 道失败集中在：① 口径歧义时误选 `cashflow_net_sales@1` 而非产品默认 `cohort_net_sales@1`，且漏 channel / `top_reason` claims（4 题：05/06/12/18）；② 恢复题未观测到物理重试（2 题：11/12，`simulate_timeout_retry_step` 目前仅规则基线 planner 实现）；③ 缺时间窗未先澄清、越权拒绝前多调工具耗尽预算（各 1 题：15/16）。
- A/C 的 Cost 为 `null`（订阅套餐无按量单价，不伪造为 0）；Tokens 来自模型 API 实测 usage。

> [!IMPORTANT]
> A/B/C 均为 2026-12-17 同一轮真实模型/子进程运行结果，不是 mock。单测中依赖注入的假 OpenAI 客户端只用于验证协议与治理逻辑，不代表模型效果。`dev_v1` 为开发集，仅用于定位问题与迭代，不代表 held-out 泛化。

## 目录导览

| 路径 | 作用 |
| --- | --- |
| `src/data_agent/sqlite_engine.py` | 三层只读连接、进度中断、订单级退款预聚合 SQL |
| `src/data_agent/tools.py` | `GovernedToolbox`：权限、预算、完整性缓存、证据生成 |
| `src/data_agent/planner.py` | 离线规则基线与三分支观察驱动归因 |
| `src/data_agent/llm_agent.py` / `bare_sql_agent.py` | System C / System A |
| `src/data_agent/api.py` / `web_ui.py` | SSE 接口与单页 UI |
| `src/eval_suite/` | 摄取、账本、打分、对比、`run-suite` |
| `contracts/` | 冻结的 Contract v1.0 schema 与正反例 fixture |
| `datasets/dev_v1/` / `scoring_store/dev_v1/` | 公开题目 / 私有金标 |

面试深挖问答与现场演示脚本见 [docs/INTERVIEW_GUIDE.md](docs/INTERVIEW_GUIDE.md)。

## 范围与边界

- 所有数据均由代码确定性合成；无真实用户、无手机号/邮箱、无任何前雇主或第三方业务数据。
- 只读分析：Agent 无写库能力，也不向调用方输出原始 SQL、原始行或密钥。
- 未做：多 worker 调度、检查点续跑（`--resume`）、容器级金标隔离。
