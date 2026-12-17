# Ship — mvp-unify（归档索引）

- **状态**：离线里程碑已验收（PASS）并归档；唯一未决 = A/C 真模型对比待 LLM Key。
- **仓库 / 分支**：`kymeo/data-agent`（私有）· `main` @ `e97f859`（18 commits）
- **提交范围**：`bd2b2b1..e97f859`（mvp-unify 17 commits）
- **验收锚点**：代码锁定 `6197887`；验收报告 `7672de0`；最终 `e97f859`（仅 handoff 文档）
- **变更摘要**：
  - 合仓 `src/data_agent` + `src/eval_suite`，删死代码 `state_store.py`
  - 完整性缓存去重、HTML 金额统一 `Money.format_yuan()`、5 万行快照 `ecom_50k_realistic`
  - `env_config` / `live_model` 多步 Agent / `bare_sql` 基线 / 18 题 E2E / `run-suite` 对比报告
  - SSE `/chat` + 单页 UI + README / INTERVIEW_GUIDE / `.k/lore`
- **验证证据**：`pytest 92 passed / 0 skipped`（2026-12-17 复跑 103.02s）；`rule_baseline` 18/18（1-to-N 4/4、越权/PII 2/2、证据 14/14、隐私泄漏 0、P50 109ms / P95 906–921ms）；SSE 冒烟通过；`kmode scan` 通过。
- **契约与迁移**：`contracts/` 冻结零字段变更；无 DB 迁移（快照由代码确定性生成）；删 `state_store.py` 无引用方。
- **风险 / 回滚**：回滚 = revert `bd2b2b1..e97f859` 后新提交，或人工确认后把 main 重置回 `bd2b2b1`；未做多 worker / 检查点续跑。
- **遗留待办**：① 配置 `LLM_API_KEY`（`.env` 或环境变量）后跑 `bare_sql,rule_baseline,live_model`，更新 `docs/compare_report.html`、README、INTERVIEW_GUIDE、test.md；② 是否公开仓库待定。
- **知识库同步**：`kymeo/notes` 已于 2026-12-17 同步（commit 6140361）；档案例行不改。
- **发版后核验**：归档后 `git status` 干净、`kmode scan --root . --compact` 通过（已实跑）。
