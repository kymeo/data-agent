# Lore — 评测边界隔离、跨仓漂移与诚实 Live LLM 门禁

- **日期 / 范围**：`2026-12-16` · `src/eval_suite/`、`src/data_agent/{env_config,llm_agent,bare_sql_agent}.py`、`.gitignore`
- **现象 1（9/12 评测题跨仓漂移）**：拆仓演进时 `datasets/dev_v1/cases.json` 的 12 题中有 9 题（`case_03..06, 08..12`）与 `data_agent` 失步：快照名、月份、`scope_ref`、重试参数和未实现的 `--resume` 均已对不上。
- **根因 1**：被测引擎与评测数据集分属两个仓库，缺少统一 CI 真跑 `data-agent run` 校验。
- **防线 1**：合并为单一 Monorepo，但通过 `test_strict_isolation_no_data_agent_imports` AST 扫描禁止 `src/eval_suite/` import `data_agent`，仅跨 `uv run data-agent run` 子进程 + Contract v1.0 边界交互，金标留在 `scoring_store/` 并由 `test_public_cases_and_exported_requests_contain_zero_gold_leakage` 守卫。
- **现象 2（`.gitignore` 误吞示例配置）**：只写 `.env.*` 会把模板 `.env.example` 一并忽略，跨机冷启动缺少配置入口。
- **根因 2**：通配规则未配反选例外。
- **防线 2**：`.gitignore` 成对写 `.env`、`.env.*`、`!.env.example`；任何真实 Key 禁入库、禁写 `.k/` 或日志。
- **现象 3（无 Key 时用 Mock 冒充真模型）**：缺少 API Key 时若静默回退规则引擎或填假 Token=0，会污染评测报告。
- **防线 3**：未配置 Key 时 `load_llm_config()` 显式抛 `MissingLLMConfigError`，`run-suite` 标 `pending_llm_api_key`（退出码 2），离线/未知 Token 与成本保持 `null`；单测注入假客户端仅验协议，禁作模型成绩。
- **核验命令**：
  - `uv run pytest -q tests/eval_suite/test_isolation_and_cases.py tests/eval_suite/test_e2e_real_data_agent.py`
  - `uv run pytest -q tests/test_live_model_agent.py`
- **来源**：`4d863c6`、`1c02352`、`fd773cc`、`eb8d2e3` | 2026-12-16
