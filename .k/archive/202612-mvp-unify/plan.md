# mvp-unify — 经营数据分析与评测 Agent Monorepo 收口 [高]

## 1. 目标与非目标 [高]
- **目标**：将 `数据中台Agent` 与 `评测中台Agent` 合并为单一 Python Monorepo（`src/data_agent/` + `src/eval_suite/`，唯一远端 `kymeo/data-agent`），修清缓存/金额缺陷，补通真实 `live_model` 多步 Agent + 裸 Text-to-SQL 基线、5 万行拟真快照、16+ 题 100% 真跑 E2E 评测与对比报告、FastAPI SSE 单页演示 UI 及面试文档。
- **非目标（冻结/砍掉）**：冻结 `contracts/` 协议不增字段；砍掉日历空档 Agent、跨应用插件重构、OS UID/容器金标隔离、60+30 盲测、多 worker 租约调度、M3 进程强杀续跑；删除死代码 `state_store.py`。

## 2. 已拍板口径
- **人工拍板门禁**：① 删除远端 `kymeo/agent-eval`（已核实非空，含提交 `7cc6ed4`，删除前必请示）；② 中途修改本契约核心项；③ 最终 `git push`。
- **真实模型门禁**：本地暂缺 LLM API Key；先完备 `live_model` 与 `bare_sql` 实现、`.env.example` 与单测，严禁 mock 冒充真模型成绩，待补 Key 后真跑 A/B/C 对比并写入 `docs/compare_report.html`。
- **小步原子提交**：每片 TDD 红绿过测（`uv run pytest -q`）且 `git diff --cached` 干净后立即单切提交；Conventional Commits 单行 ≤ 50 字符，无句号（`feat/fix/refactor/test/docs/chore`）。
- **跨机零摩擦**：入库 `AGENTS.md`、`.k/`、`uv.lock`、`.env.example`、`.gitignore`；禁写死本机绝对路径；全文本 UTF-8 无 BOM + LF；禁 `.env`/Key/本地库/`.venv` 入库；阶段收尾刷新 `handoff.md`（≤ 25 行）。
- **职业档案同步（career-vault）**：验收里程碑完成后先读 `career-vault/AGENTS.md`，仅更新 `projects/data-agent.md`、`projects/README.md`、`evidence/claims-ledger.json`、`resume/status.md`（禁动 `resume/current/`、禁绝对路径/`.k/active/`/Key/前雇主未公开数据/未实测数据），独立小步提交。

## 3. 不变量与高危红线
- **数据/金额**：整数分 + ISO 币种，按订单预聚合退款（145 元 vs 朴素 JOIN 245 元），`delta_net == delta_paid - delta_refund` 且渠道增幅守恒；`html_report.py` 统一用 `Money.format_yuan()`。
- **只读与权限**：三层 SQLite 只读（`?mode=ro` + `PRAGMA query_only=ON` + `set_authorizer`）+ `set_progress_handler` 协作中断；入口强校验 `AccessScope`；`eval_suite` 严禁 import `data_agent`（仅跨 CLI 子进程边界）。
- **隐私与预算**：禁输出密钥/Token/PII/原始 SQL/金标；物理尝试预算上限 + LLM 调用步数与超时熔断；严禁删弱断言或加 skip/全局静音变绿。

## 4. 改动坐标
- `pyproject.toml`, `AGENTS.md`, `.k/{config.json,glossary.md}`, `.env.example`, `.gitignore`：Monorepo 统一与 Kmode 规范。
- `src/data_agent/{tools.py:452-1218,html_report.py:35-45,synthetic_data.py:105-786}`：缓存去重、元格式化、5 万行快照 `ecom_50k_realistic`；删 `state_store.py`。
- `src/data_agent/{env_config.py,llm_agent.py,bare_sql_agent.py,bundle_exporter.py:258-395,cli.py}`：真实 `live_model` 多步工具循环与裸 Text-to-SQL 基线。
- `src/eval_suite/{cli.py,adapters.py,compare.py,report.py}`, `datasets/dev_v1/cases.json`, `scoring_store/dev_v1/gold.json`：16+ 题 100% E2E 对齐与 `run-suite` 报告。
- `src/data_agent/{api.py,web_ui.py}`：`POST /chat` SSE 流式接口与 30 秒单页演示 UI。
- `README.md`, `docs/{INTERVIEW_GUIDE.md,compare_report.html}`, `.k/lore/*`, `.k/active/mvp-unify/{test.md,handoff.md}`。

## 5. 验收命令与手算边界用例
- **命令**：`kmode scan --root . --compact`；`uv run pytest -q`；`uv run eval-suite run-suite --system rule_baseline --html-out docs/compare_report.html`；`uvicorn data_agent.api:app` SSE 冒烟。
- **手算边界**：`bug_lock_145` 预聚合 `14500` 分（`145.00 CNY`）vs 朴素 JOIN `24500` 分；`bug_lock_141` `14100` 分；`demo_refund_driven`/`demo_paid_driven` 同降 `-25000` 分三分支分化；`ecom_50k_realistic` 50000 订单 1-to-N 膨胀 > 0 且 1ms `progress_handler` 真实中断并恢复；同一 `GovernedToolbox` 对同区间仅扫库 `check_data_completeness` 1 次。
