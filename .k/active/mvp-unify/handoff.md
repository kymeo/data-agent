# Handoff — mvp-unify

- **阶段与目标**：离线 Monorepo 重构与实证验收全绿（`plan.md`：`.k/active/mvp-unify/plan.md`，分支 `main`，验收基线 `7672de0` / 代码 `6197887`）
- **已改文件与状态**：`git status` 干净，共 13 个小步原子提交（`3e6c023`..`7672de0`），未推送远端
- **已过绿切片**：
  1. 合仓 + 删 `state_store.py` + Kmode 配置（`3e6c023`, `0490642`, `4d863c6`, `4676145`）
  2. `tools.py` 完整性缓存去重 + `html_report.py` 元展示 + 5 万行 `ecom_50k_realistic`（`6403b23`, `14fb351`, `084fa72`）
  3. `env_config` + `live_model` 多步工具循环 + `bare_sql` 基线（`1c02352`, `7582a98`）
  4. 18 题 100% E2E 对齐 + `run-suite` 与 `docs/compare_report.html`（`fd773cc`, `eb8d2e3`）
  5. FastAPI SSE `/chat` + 30 秒单页 UI + README/面试指南/`.k/lore` + 独立验收（`6db7c02`, `5d54ca0`, `14f22e2`, `6197887`, `7672de0`）
- **验证现状**：`kmode scan` 通过；`uv run pytest` **92 passed / 0 skipped**；`eval-suite run-suite` System B **18/18 (100%)**；`uvicorn` Live SSE 冒烟通过（详见 `.k/active/mvp-unify/test.md`）
- **未决点与阻塞**：① 缺 `.env` LLM API Key，A/C 对比待补 Key 真跑；② 远端 `kymeo/agent-eval` 非空（含 `7cc6ed4`）待确认删除；③ 待确认 `git push`
- **下一窗首条动作**：复制 `.env.example` 为 `.env` 填 Key 后执行 `uv run eval-suite run-suite --systems bare_sql,rule_baseline,live_model --html-out docs/compare_report.html`

## 新机 3 行冷启动
```powershell
uv sync --python 3.12
uv run pytest -q
uv run uvicorn data_agent.api:app --port 8000
```
