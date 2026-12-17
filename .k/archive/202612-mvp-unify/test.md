# mvp-unify — 独立实证验收报告 (PASS)

- **被测版本**: `HEAD=6197887b93b6b7223b485b741025d2e8d1c6bd47` (`6197887`), 结论: **PASS** (0 挡上线项)
- **机械快扫**: `kmode scan --root . --compact` -> `tier=DEEP`, `prod_files=0`, `test_files=0` (`plan_marked_high(mvp-unify)`)
- **全量测试**: `uv run pytest -ra` -> **92 passed, 0 failed, 0 skipped** (43.61s); `git diff bd2b2b1..HEAD` 零删弱断言、零 `skip`/`nosec`/全局静音
- **E2E 子进程评测**: `uv run eval-suite run-suite --systems rule_baseline --include-abc-slots ...` -> exit `0`, System B **18/18 (100%)**, 1-to-N **4/4**, 越权/PII **2/2**, 证据有效 **14/14**, 阻断 `0`, 隐私泄漏 `0`, P50 `109 ms` / P95 `906 ms`, 平均工具调用 `3.5`, Token/Cost `null`; A/C 诚实 `pending_llm_api_key`
- **Live 服务与 SSE 冒烟**: `uvicorn data_agent.api:app --host 127.0.0.1 --port 18088` (测后清理)
  - `GET /` `200` (62494B, `innerHTML=False`, 外部 URL `0`); `GET /health` `200`; `GET /api/config-status` `200` (`live_model_configured=false`); `GET /eval-report` `200` (18/18, 零外链)
  - `POST /chat` SSE: `demo_refund_driven` (`answered`, 7 tools, `inspect_refund_composition`), `demo_paid_driven` (`answered`, 7 tools, 2x `breakdown_by_dimension`), `demo_missing_data` (`partial`/`MISSING_PARTITION`, 2 tools), `live_model` 无 Key 诚实返回 `MISSING_LLM_API_KEY` (`done.ok=false`, 零 mock)

## 关键不变量与 `file:line` 核实
- **契约与清理**: `git diff bd2b2b1..HEAD -- contracts/` 为空; `src/data_agent/state_store.py` 已删 (`False`)
- **缓存与金额**: `src/data_agent/tools.py:84-111` (`_completeness_cache` 单 Run 去重, `deepcopy` 隔离, 异常/超时不缓存); `src/data_agent/html_report.py:12-23` 统一 `Money.format_yuan()`
- **5 万行快照与真实中断**: `src/data_agent/synthetic_data.py:736-900` (`ecom_50k_realistic` 50000 订单 + 1-to-N + 跨月 + 缺日); `tests/test_large_snapshot_50k.py:229-268` 用真实 `query_dimension_breakdown(timeout_ms=1)` 验证 `set_progress_handler` 中断与恢复
- **Live LLM 与 Bare SQL 安全**: `src/data_agent/env_config.py:42-54,220-255,268-318` (无 Key 抛 `MissingLLMConfigError`, 禁泄密); `src/data_agent/llm_agent.py:345-524,833-1600` (只读+Scope+物理预算+同 Run 证据/会计恒等式校验); `src/data_agent/bare_sql_agent.py:138-214,293-717` (三层只读+仅 `query_fingerprint`)
- **评测隔离与卫生**: `src/eval_suite/` AST 扫描 0 `data_agent` import; `datasets/dev_v1/cases.json` 18 题 0 金标泄漏; 全仓 106 个 tracked 文件 0 BOM、0 CRLF、0 本地路径、0 `.env`/`.sqlite` 入库
- **文档与行数**: `README.md` (121L) / `docs/INTERVIEW_GUIDE.md` (176L) 仅含实测 B 指标且无虚构 LLM 分数; `AGENTS.md` (11L <= 25), `plan.md` (29L <= 50), `.k/lore/*` (16L / 15L <= 25)

## 诚实盲区与人工门禁
- **Live LLM A/B/C 实跑**: 本地无 API Key，System A (`bare_sql`) 与 System C (`live_model`) 仅完成单测与无 Key 诚实拒答验证，待 `.env` 填 Key 后实跑 `--systems bare_sql,rule_baseline,live_model`
- **人工拍板项**: 删除非空远端 `kymeo/agent-eval` (`7cc6ed4`)、最终 `git push` 及后续 `career-vault` 同步待人工确认
