# 数据中台Agent — 项目规则入口

- **配置与权限边界**：见 `.k/config.json`（个人仓，远端 `https://github.com/kymeo/data-agent`，连同 `.k/` 同步至 GitHub 支持跨机开发）。
- **业务术语真源**：见 `.k/glossary.md`（术语冲突拍板后原位更新，总长 ≤ 8 KB）。
- **设计真源**：Notion [Data Agent｜智能数据分析系统](https://app.notion.com/p/437835ea99ce81dfb247f938b1d5d31d) 与 [共享接口](https://app.notion.com/p/437835ea99ce8197af42f4ac884675a9)。
- **仓内隐性坑与约定**：
  - Python 3.11+、Pydantic、SQLite、pytest、FastAPI，使用 `uv` 管理环境与依赖。
  - 严禁将密钥、Token、API Key、真实公司数据或 `.env` 写入 `.k/`、源码或 Git 提交；仅使用公开或合成数据。
  - 金额统一用整数分 + ISO 币种，日期用左闭右开区间，按订单预聚合退款防关联重复计数。
