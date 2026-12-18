# v1-hardening — 工程缺陷收口、CI 矩阵与评测可信度加固 [高]

## 目标与非目标
- **目标**：① 修齐 Python 3.11 兼容与 4 处运行态缺陷（SSE 重试 attempt、区间跨度门禁、`/health` 状态、cashflow/refund CTE 的 `payment_events` EXISTS）；② 落地应用层上游重试与 GitHub Actions 3.11/3.12 CI [高]；③ 补齐评测透明度拆分（`bare_sql` 纯数值 vs 四维治理、`ext.guardrail_audit` 原始 vs 护栏修复、`--repeats k` `pass^k`）及 12 题真 OOD `heldout_v1` [高]。
- **非目标**：不破坏冻结 `contracts/`；不接真实数仓；不做 `kill -9` `--resume` 断点续跑、多 worker 调度或 OS/容器隔离；不改 `.k/archive/`。
- **环境前置**：本机当前仅系统 Python 3.9.6 且缺 `uv`/Py3.11+；进入 `/k-build` 跑测前需先安装 `uv` 与 Python 3.11/3.12。

## 已拍板口径
- **1a 真 OOD `heldout_v1`**：新建 `datasets/heldout_v1/` + `scoring_store/heldout_v1/` 12 题覆盖 6 类（无 `@1` 提示，覆盖未测快照/权限/`as_of`/50k 现金流与缺分区），禁止为刷分改 `planner.py` 特判；CI 100% 门禁留在 `dev_v1`，如实报告 `rule_baseline` 掉分与 `live_model` 泛化。
- **2a 应用层上游重试 [高]**：SDK 保持 `max_retries=0`；`env_config.py`/`.env.example` 新增 `LLM_MAX_RETRIES`（默认 `2`，范围 `0..5`，`LLMConfig.max_retries` 类默认值保持 `0` 防打断单次注入测试）；仅重试瞬时错误（`APITimeoutError`/`TimeoutError`/`APIConnectionError`/`RateLimitError`/5xx），不重试 `MissingLLMConfigError`/4xx；每次重试受剩余 `run_timeout_ms` 约束、消耗 `budget.reserve_model_attempt()` 并记录独立 `ModelAttemptRecord`（同 `step_id`、递增 `attempt`、新 `span_id`）。
- **3a CI 矩阵**：新增 `.github/workflows/ci.yml`，`astral-sh/setup-uv` 跑 Python `["3.11", "3.12"]` 矩阵：`uv sync --python ${{ matrix.python-version }} --frozen`、`uv run pytest -ra` 及 UTF-8 无 BOM / LF / 零本机绝对路径卫生检查（CI 不依赖本地 `kmode`）。
- **4a 护栏归因审计 [高]**：`llm_agent.py` 捕获护栏前提案并修 `L1688` 覆盖 `verification` 缺陷；`bundle_exporter.py` 在 `run.finished` 前写 Contract v1.0 可跳过 `ext.guardrail_audit`（`{"skippable": true, ...}`，严守隐私黑名单）；`eval_suite` 读取该事件输出干预率与反事实原始通过率，不改四维官方裁决。
- **工程与评测细项**：`report.py:134,232` 消除 3.12 f-string；`tools.py` `reconcile_totals` 补双区间 `_check_interval_span` + `except ValueError` 防重复扣预算，`inspect_refund_composition:1059` 提前至查库前并统一 `invalid_interval`；`sqlite_engine.py` 3 处现金流/退款 CTE 补 `payment_events` EXISTS 与 `o.paid_at/o.ingested_at < :as_of`；`llm_agent.py` 按物理 attempt 推 SSE + `api.py` `/health` 动态映射配置（测试隔绝 `.env`）；`bare_sql` 拆 13 题纯数值 vs 18 题四维治理 + 修 `bare_sql_agent.py:264` 丢 SQL `NULL` claim；`run-suite` 增 `--dataset` 与 `--repeats k` 输出 `mean@1±std`/`pass^k`/`pass@k`/flaky。

## 不变量与高危红线
- **契约冻结**：`git diff -- contracts/` 必须为空；`ext.guardrail_audit` 仅用既有 `ext.*` 扩展，不开关 span、不改官方评分，单行 <= 64 KiB、深度 <= 16，禁非 `.clarification` 的 `"question"` 键及 SQL/PII/密钥/金标字段。
- **隔离与诚实**：`src/eval_suite/` AST 零 `data_agent` import，`scoring_store/` 零泄入被测上下文；无 Key 必抛 `MissingLLMConfigError`、禁 mock、未知成本保持 `null`、禁外推 18 题开发集结论；`dev_v1` 18 题及既有断言不删弱。
- **预算与数据**：物理尝试预算含全部模型与工具重试并受 `run_timeout_ms` 封顶；金额一律整数分 + `Money.format_yuan()`；三层只读 SQLite + `AccessScope` 入口强校验。
- **卫生与门禁**：全仓 UTF-8 无 BOM + LF、零绝对路径/密钥入库；禁改 `.k/archive/`；`git push` 及同步 `kymeo/notes` 必须先人工确认。

## 改动坐标
- **Py3.11 & 引擎缺陷**：`src/eval_suite/report.py:134,232`；`src/data_agent/tools.py:1035-1096,1166-1306`；`src/data_agent/sqlite_engine.py:525-535,671-680,767-787`；`src/data_agent/api.py:601-604,810-867,1035-1110`；`src/data_agent/web_ui.py:1688-1698`；`src/data_agent/llm_agent.py:917-922,1243-1363,1444-1538,1582-1732`。
- **上游重试与配置**：`src/data_agent/env_config.py:220-313`；`src/data_agent/bare_sql_agent.py:264,309-314,384-464`；`.env.example`。
- **CI 工作流**：新增 `.github/workflows/ci.yml`。
- **护栏审计与导出**：`src/data_agent/llm_agent.py:278-301,1582-1732`；`src/data_agent/bundle_exporter.py:580-910`。
- **评测拆分与重复统计**：`src/eval_suite/scorer.py:150-154,297-308,614-620`；`src/eval_suite/models.py:408-429`；`src/eval_suite/compare.py:30-122,273-286`；`src/eval_suite/suite_runner.py:110-149,226-377,403-668`；`src/eval_suite/cli.py:365-391`；`src/eval_suite/report.py:491-566`；`src/eval_suite/cases.py:34-119`。
- **Held-out 与测试**：新增 `datasets/heldout_v1/cases.json`、`scoring_store/heldout_v1/gold.json`；更新/新增 `tests/test_{bug_lock_and_metrics,readonly_and_tools,contract_bundle_and_cli,web_ui_sse,live_model_agent}.py`（含 `test_contract_bundle_and_cli.py:272-274`、`test_web_ui_sse.py:57-60`、`test_live_model_agent.py:471-485,785` 适配）及 `tests/eval_suite/test_{isolation_and_cases,run_suite,all_categories_and_api}.py`。

## 验收命令与手算边界用例
- **验收命令**：
  - `uv run pytest -ra`（0 failed / 0 skipped；含 3.11/3.12 语法及 AST 隔离测试）
  - `kmode scan --root . --compact`（无误报/无 CRLF/无空 catch）
  - `git diff -- contracts/`（必须为空）与 `uv run eval-suite run-suite --systems rule_baseline --dataset dev_v1`（18/18）及 `--dataset heldout_v1 --repeats 1` 冒烟
- **既有手算基线**：
  - 145/141 预聚合防膨胀：`tests/test_bug_lock_and_metrics.py:76-114`（`14500` vs 朴素 `24500`、`14100` vs `34100`）与 `:117-180`（跨月/零基期/`as_of`）
  - 同降 `-25000` 三分支分化：`tests/test_readonly_and_tools.py:115-169`、`tests/test_planner_behavior.py:16-89`、`tests/test_large_snapshot_50k.py:144-226`
  - 50k 快照与 1ms 真实中断：`tests/test_large_snapshot_50k.py:28-141,229-268`（+87,750,000 膨胀、3,000,000 跨月差、1ms 中断恢复 197M）
  - 完整性单 Run 缓存：`tests/test_readonly_and_tools.py:196-339`（同区间 1 次扫库、取消/异常不缓存）
- **新增边界用例**：
  - Python 3.11 AST 解析全仓 `src/` + `tests/`（0 语法错）
  - `reconcile_totals` / `inspect_refund_composition` 超跨度区间（`executed=False`, `invalid_interval`, 仅扣 1 次物理预算，0 DB 扫描）
  - 无成功 `payment_events` 的 `status='paid'` 订单 + 成功退款：cashflow totals/breakdown/refund_composition 均排除且 `reconcile_totals` 守恒通过，145/141 与 9 快照数值不变
  - `live_model` `simulate_timeout_retry_step` SSE 回调发射 `attempt=1` timeout + `attempt=2` ok；`/health` 在无 Key（隔离 `.env`）返回 `offline`、有 Key 返回 `live` 且零密钥泄漏
  - 上游瞬时超时/5xx 重试消耗 `physical_model_attempts` 并生成独立 `span_id`，4xx/`MissingLLMConfigError` 零重试；`bare_sql` SQL `NULL` claim + 13/18 拆分；`ext.guardrail_audit` 原始 vs 修复反事实统计 + `--repeats 3` `pass^3`/`pass@3` 汇总；`heldout_v1` 12 题零金标泄漏与跨 6 类覆盖校验
