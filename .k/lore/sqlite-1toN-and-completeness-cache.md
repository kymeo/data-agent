# Lore — SQLite 1-to-N 预聚合、完整性缓存与整数分展示

- **日期 / 范围**：`2026-12-16` · `src/data_agent/{sqlite_engine,tools,html_report,time_money}.py`
- **现象 1（1-to-N 膨胀）**：订单含多笔退款时，朴素 `orders LEFT JOIN refunds` 重复累加实付，`bug_lock_145` 算成 24500 分（正确 14500），50k 快照 2026-03 虚增 87,750,000 分。
- **根因 1**：多对一表未先按主表粒度预聚合就做 JOIN，且重复 `idempotency_key` 未先去重。
- **防线 1**：`query_period_totals` 等统一走 `valid_orders` → `dedup_refunds` → `order_refunds (GROUP BY order_id)` → `LEFT JOIN`；`bug_lock_145`、`bug_lock_141` 蜕变、50k 测试永久锁定。
- **现象 2（重复扫库 & 误缓存错误）**：单次下钻中 5 个分析工具各自调用 `engine.check_data_completeness`，重复全扫分区；若缓存异常或超时结果，重试会永久读到旧失败。
- **根因 2**：完整性检查缺少 Run 级去重，且易把失败响应与成功结果混存或共享可变 dict。
- **防线 2**：`GovernedToolbox._get_completeness` 以 `(start_iso, end_iso, tables, as_of)` 为键做 Run 级缓存，仅在引擎成功返回后落盘并 `deepcopy` 隔离；超时/中断/异常绝不缓存。
- **现象 3（裸分展示）**：`html_report.py` 曾直接把 `14500` 分原样渲染进 HTML。
- **根因 3**：未区分 `unit=="cents"` 或整数分金额与普通数字，绕过了 `Money.format_yuan()`。
- **防线 3**：所有金额内部仅存 `int` 分 + ISO 币种，HTML/UI 统一走 `Money.format_yuan()`（`divmod` 无浮点）。
- **核验命令**：
  - `uv run pytest -q tests/test_bug_lock_and_metrics.py tests/test_readonly_and_tools.py`
  - `uv run pytest -q tests/test_contract_bundle_and_cli.py tests/test_large_snapshot_50k.py`
- **来源**：`6403b23`、`14fb351`、`084fa72` | 2026-12-16
