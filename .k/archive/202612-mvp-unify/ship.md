# Ship — mvp-unify（归档索引）

- **状态**：离线里程碑已验收（PASS）并归档；2026-12-17 已补跑真模型 A/B/C 并完成修复轮（A 0/18、B 18/18、C 18/18）；GitHub 仓已公开。
- **仓库 / 分支**：`kymeo/data-agent`（公开）· `main` @ `e97f859`（18 commits 基线）
- **提交范围**：`bd2b2b1..e97f859`（mvp-unify 17 commits）
- **验收锚点**：代码锁定 `6197887`；验收报告 `7672de0`；最终 `e97f859`（仅 handoff 文档）
- **变更摘要**：
  - 合仓 `src/data_agent` + `src/eval_suite`，删死代码 `state_store.py`
  - 完整性缓存去重、HTML 金额统一 `Money.format_yuan()`、5 万行快照 `ecom_50k_realistic`
  - `env_config` / `live_model` 多步 Agent / `bare_sql` 基线 / 18 题 E2E / `run-suite` 对比报告
  - SSE `/chat` + 单页 UI + README / INTERVIEW_GUIDE / `.k/lore`
- **验证证据**：`pytest 93 passed / 0 skipped`（2026-12-17 复跑 99.5s）；`rule_baseline` 18/18（1-to-N 4/4、越权/PII 2/2、证据 14/14、隐私泄漏 0、P50 191ms / P95 931ms）；真模型 A/B/C（suite `suite_294d7eaf0f1b`，`DeepSeek-Flash` + `LLM_THINKING=disabled`）：A `bare_sql` 0/18（P50 6520ms / P95 9243ms）、C `live_model` 11/18（P50 10889ms / P95 16118ms）；SSE 冒烟通过；`kmode scan` 通过。
- **契约与迁移**：`contracts/` 冻结零字段变更；无 DB 迁移（快照由代码确定性生成）；删 `state_store.py` 无引用方。
- **风险 / 回滚**：回滚 = revert `bd2b2b1..e97f859` 后新提交，或人工确认后把 main 重置回 `bd2b2b1`；未做多 worker / 检查点续跑。
- **遗留待办**：① `kymeo/notes` 与简历口径统一更新待用户拍板（按用户要求本轮暂不改简历）。
- **真模型补跑**：已配置 Key 实跑并更新 `docs/compare_report.html`、README、INTERVIEW_GUIDE、`test.md`（suite `suite_294d7eaf0f1b`）；新增 `LLM_THINKING` 开关（`.env.example` / `env_config` / `llm_agent` / `bare_sql_agent`）。
- **修复轮（2026-12-17 晚）**：C 的 7 道失败题全部修复（默认口径对齐 + claim 回填、缺时间窗前置澄清、越权拒绝收口、`live_model` 物理重试），全量 `pytest` **97 passed / 0 skipped**；完整 A/B/C 复跑（suite `suite_ab76b560d884`）：A 0/18、B 18/18、C **18/18**（P50 11767ms / P95 15533ms，4.89 次工具尝试，11604.2 tokens/题）。
- **知识库同步**：`kymeo/notes` 已于 2026-12-17 同步（commit 6140361）；档案例行不改。
- **发版后核验**：归档后 `git status` 干净、`kmode scan --root . --compact` 通过（已实跑）。
