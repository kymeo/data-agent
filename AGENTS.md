# 经营数据分析与评测 Agent — 项目规则入口

- **仓库架构**：统一 Python Monorepo（`src/data_agent/` 分析引擎与 UI + `src/eval_suite/` 独立评测台 + 唯一冻结协议 `contracts/`），唯一远端 `https://github.com/kymeo/data-agent`。
- **配置与术语**：见 `.k/config.json` 与 `.k/glossary.md`；跨机必入库 `AGENTS.md`、`.k/`、`uv.lock`、`.env.example`、`.gitignore`。
- **边界隔离**：`src/eval_suite/` 严禁 import `data_agent` 内部逻辑，仅通过 CLI 子进程与 Contract v1.0 JSONL 边界交互；金标 `scoring_store/` 禁泄入被测上下文。
- **核心不变量**：
  - 金额一律整数分 + ISO 币种，展示统一 `Money.format_yuan()`；时间用 `Asia/Shanghai` 左闭右开区间 `[start, end)`；退款按订单预聚合防 1-to-N JOIN 膨胀。
  - SQLite 三层只读（`?mode=ro` + `PRAGMA query_only=ON` + `set_authorizer`）+ `set_progress_handler` 协作中断；入口强校验 `AccessScope` 与物理尝试预算。
  - 严禁 `.env`、API Key、Token、PII、本地数据库文件或本机绝对路径入库；所有文本统一 UTF-8 无 BOM + LF。
- **开发与提交**：Python 3.11+ 与 `uv`；TDD 垂直切片小步原子提交（Conventional Commits ≤ 50 字符无句号）；提交前跑 `uv run pytest -q`；禁止 mock 冒充真实模型成绩。
- **冷启动**：`uv sync --python 3.12` -> `uv run pytest -q` -> `uv run uvicorn data_agent.api:app --port 8000`。
