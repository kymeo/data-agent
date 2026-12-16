"""Tests for the 50k realistic SQLite snapshot (ecom_50k_realistic):
1-to-N multi-refund trap, cross-month cohort vs cashflow divergence,
all 3 attribution branches on one snapshot, and real slow-query progress interruption.
"""

from __future__ import annotations

from pathlib import Path
import sqlite3

import pytest

from data_agent.access import BudgetPolicy, BudgetTracker, resolve_trusted_scope
from data_agent.planner import OfflineAnalyticsRunner, RunPlanInput
from data_agent.privacy import assert_no_sensitive_leaks
from data_agent.sqlite_engine import QueryInterruptedError, ReadOnlySQLiteEngine
from data_agent.synthetic_data import SNAPSHOT_CATALOG, build_snapshot
from data_agent.time_money import HalfOpenInterval
from data_agent.tools import GovernedToolbox


@pytest.fixture(scope="module")
def ecom_50k_snapshot(tmp_path_factory: pytest.TempPathFactory):
    out_dir = tmp_path_factory.mktemp("ecom_50k")
    return build_snapshot("ecom_50k_realistic", out_dir / "ecom_50k_realistic.sqlite")


def test_ecom_50k_realistic_build_determinism_row_counts_and_zero_pii(
    ecom_50k_snapshot, tmp_path: Path
) -> None:
    assert "ecom_50k_realistic" in SNAPSHOT_CATALOG
    spec = SNAPSHOT_CATALOG["ecom_50k_realistic"]
    assert spec.as_of == "2026-04-01T00:00:00+08:00"

    # Rebuilding produces byte-for-byte identical SHA-256
    rebuilt = build_snapshot("ecom_50k_realistic", tmp_path / "rebuilt.sqlite")
    assert rebuilt.sha256 == ecom_50k_snapshot.sha256

    conn = sqlite3.connect(f"{ecom_50k_snapshot.path.as_uri()}?mode=ro", uri=True)
    try:
        paid_orders = conn.execute("SELECT COUNT(*) FROM orders WHERE status = 'paid'").fetchone()[0]
        total_orders = conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
        succeeded_payments = conn.execute(
            "SELECT COUNT(*) FROM payment_events WHERE status = 'succeeded'"
        ).fetchone()[0]
        succeeded_refunds = conn.execute(
            "SELECT COUNT(*) FROM refunds WHERE status = 'succeeded'"
        ).fetchone()[0]
        non_succeeded_refunds = conn.execute(
            "SELECT COUNT(*) FROM refunds WHERE status != 'succeeded'"
        ).fetchone()[0]
        multi_refund_orders = conn.execute(
            "SELECT COUNT(*) FROM ("
            "  SELECT order_id FROM refunds WHERE status = 'succeeded' "
            "  GROUP BY order_id HAVING COUNT(*) >= 2"
            ")"
        ).fetchone()[0]
        triple_refund_orders = conn.execute(
            "SELECT COUNT(*) FROM ("
            "  SELECT order_id FROM refunds WHERE status = 'succeeded' "
            "  GROUP BY order_id HAVING COUNT(*) = 3"
            ")"
        ).fetchone()[0]
        sample_orders = conn.execute(
            "SELECT order_id, channel, region, category, status, currency FROM orders LIMIT 20"
        ).fetchall()
        sample_refunds = conn.execute(
            "SELECT refund_id, idempotency_key, order_id, status, reason FROM refunds LIMIT 20"
        ).fetchall()
    finally:
        conn.close()

    assert paid_orders == 50_000
    assert total_orders == 50_000
    assert succeeded_payments == 50_000
    assert succeeded_refunds == 20_400
    assert non_succeeded_refunds == 400
    assert multi_refund_orders == 5_900
    assert triple_refund_orders == 2_000

    assert_no_sensitive_leaks(
        {
            "description": spec.description,
            "sample_orders": [list(r) for r in sample_orders],
            "sample_refunds": [list(r) for r in sample_refunds],
        }
    )


def test_ecom_50k_1_to_n_trap_and_cross_month_ground_truth(ecom_50k_snapshot) -> None:
    engine = ReadOnlySQLiteEngine(ecom_50k_snapshot.path)
    feb = HalfOpenInterval.from_year_month("2026-02")
    mar = HalfOpenInterval.from_year_month("2026-03")

    # 1. Exact hand-computed ground truth for 2026-03 cohort_net_sales@1 (payment_time)
    mar_cohort, _ = engine.query_period_totals(time_basis="payment_time", interval=mar)
    assert mar_cohort["order_count"] == 20_000
    assert mar_cohort["refund_count"] == 15_500
    assert mar_cohort["paid_cents"] == 230_000_000
    assert mar_cohort["refund_cents"] == 33_000_000
    assert mar_cohort["net_cents"] == 197_000_000

    # 2. Prove naive LEFT JOIN significantly inflates 2026-03 paid_cents and net_cents (+87,750,000 cents)
    conn = sqlite3.connect(f"{ecom_50k_snapshot.path.as_uri()}?mode=ro", uri=True)
    try:
        naive_paid, naive_refund, naive_net = conn.execute(
            "SELECT "
            "  SUM(o.paid_amount_cents), "
            "  SUM(COALESCE(r.refund_amount_cents, 0)), "
            "  SUM(o.paid_amount_cents) - SUM(COALESCE(r.refund_amount_cents, 0)) "
            "FROM orders o "
            "LEFT JOIN refunds r ON o.order_id = r.order_id AND r.status = 'succeeded' "
            "WHERE o.status = 'paid' AND o.paid_at >= ? AND o.paid_at < ?",
            (mar.start_iso, mar.end_iso),
        ).fetchone()
    finally:
        conn.close()

    assert naive_paid == 317_750_000
    assert naive_refund == 33_000_000
    assert naive_net == 284_750_000
    assert naive_paid - mar_cohort["paid_cents"] == 87_750_000
    assert naive_net - mar_cohort["net_cents"] == 87_750_000

    # 3. Exact cross-month refund divergence: cohort_net_sales@1 != cashflow_net_sales@1
    mar_cashflow, _ = engine.query_period_totals(time_basis="event_time", interval=mar)
    assert mar_cashflow["paid_cents"] == 230_000_000
    assert mar_cashflow["refund_cents"] == 36_000_000
    assert mar_cashflow["net_cents"] == 194_000_000
    assert mar_cashflow["refund_count"] == 16_500
    assert mar_cohort["net_cents"] - mar_cashflow["net_cents"] == 3_000_000

    feb_cohort, _ = engine.query_period_totals(time_basis="payment_time", interval=feb)
    feb_cashflow, _ = engine.query_period_totals(time_basis="event_time", interval=feb)
    assert feb_cohort["paid_cents"] == 235_000_000
    assert feb_cohort["refund_cents"] == 8_000_000
    assert feb_cohort["net_cents"] == 227_000_000
    assert feb_cashflow["paid_cents"] == 235_000_000
    assert feb_cashflow["refund_cents"] == 5_000_000
    assert feb_cashflow["net_cents"] == 230_000_000
    assert feb_cashflow["net_cents"] - feb_cohort["net_cents"] == 3_000_000


def test_ecom_50k_all_three_attribution_branches(ecom_50k_snapshot) -> None:
    runner = OfflineAnalyticsRunner()
    jan = HalfOpenInterval.from_year_month("2026-01")
    feb = HalfOpenInterval.from_year_month("2026-02")
    mar = HalfOpenInterval.from_year_month("2026-03")

    # Branch 1: Missing partition (2026-01-15) halts attribution cleanly
    res_missing = runner.run(
        RunPlanInput(
            request_id="req-50k-missing",
            question="2026-01 到 2026-02 净销售额变化原因是什么？",
            snapshot_path=ecom_50k_snapshot.path,
            snapshot_ref="ecom_50k_realistic",
            metric="cohort_net_sales@1",
            current_interval=feb,
            previous_interval=jan,
        )
    )
    assert res_missing.execution_status == "completed"
    assert res_missing.answer_outcome == "partial"
    assert res_missing.reason_code == "missing_partition_halted_attribution"
    assert [s.tool_name for s in res_missing.steps] == [
        "inspect_metric_definition",
        "check_data_completeness",
        "check_data_completeness",
    ]
    assert any(c["value_key"] == "missing_day_count" and c["value"] == 1 for c in res_missing.claims)

    # Branch 2: 2026-02 -> 2026-03 overall -> refund-driven branch (app refund surge, ratio >= 0.5)
    res_refund = runner.run(
        RunPlanInput(
            request_id="req-50k-refund",
            question="2026-02 到 2026-03 哪个渠道贡献了净销售额降幅，退款是否足以解释变化？",
            snapshot_path=ecom_50k_snapshot.path,
            snapshot_ref="ecom_50k_realistic",
            metric="cohort_net_sales@1",
            current_interval=mar,
            previous_interval=feb,
        )
    )
    assert res_refund.execution_status == "completed"
    assert res_refund.answer_outcome == "answered"
    refund_tools = [s.tool_name for s in res_refund.steps]
    assert "inspect_refund_composition" in refund_tools
    refund_claims = {c["value_key"]: c["value"] for c in res_refund.claims}
    assert refund_claims["previous_net_cents"] == 227_000_000
    assert refund_claims["current_net_cents"] == 197_000_000
    assert refund_claims["delta_paid_cents"] == -5_000_000
    assert refund_claims["delta_refund_cents"] == 25_000_000
    assert refund_claims["delta_net_cents"] == -30_000_000
    assert refund_claims["refund_explanation_ratio"] == 0.833333
    assert refund_claims["top_declining_group"] == "app"
    assert refund_claims["top_reason"] == "product_defect"
    assert refund_claims["reconciled"] is True

    # Branch 3: 2026-02 -> 2026-03 web channel -> paid-driven decline branch (category drilldown, no refund surge)
    res_paid = runner.run(
        RunPlanInput(
            request_id="req-50k-paid-web",
            question="2026-02 到 2026-03 web 渠道净销售额降幅原因是什么？",
            snapshot_path=ecom_50k_snapshot.path,
            snapshot_ref="ecom_50k_realistic",
            scope_ref="scope-web-only",
            metric="cohort_net_sales@1",
            current_interval=mar,
            previous_interval=feb,
            channel="web",
        )
    )
    assert res_paid.execution_status == "completed"
    assert res_paid.answer_outcome == "answered"
    paid_tools = [s.tool_name for s in res_paid.steps]
    assert "inspect_refund_composition" not in paid_tools
    assert paid_tools.count("breakdown_by_dimension") == 2
    paid_claims_by_key: dict[str, list[object]] = {}
    for c in res_paid.claims:
        paid_claims_by_key.setdefault(c["value_key"], []).append(c["value"])
    assert paid_claims_by_key["delta_paid_cents"] == [-15_000_000]
    assert paid_claims_by_key["delta_refund_cents"] == [0]
    assert paid_claims_by_key["delta_net_cents"] == [-15_000_000]
    assert paid_claims_by_key["refund_explanation_ratio"] == [0.0]
    assert "electronics" in paid_claims_by_key["top_declining_group"]
    assert paid_claims_by_key["reconciled"] == [True]


def test_ecom_50k_real_query_progress_interrupt_and_recovery(ecom_50k_snapshot) -> None:
    engine = ReadOnlySQLiteEngine(ecom_50k_snapshot.path, progress_steps=50)
    mar = HalfOpenInterval.from_year_month("2026-03")

    # 1. Real analytical breakdown query (NOT a synthetic recursive CTE) genuinely times out via progress handler
    with pytest.raises(QueryInterruptedError) as exc_info:
        engine.query_dimension_breakdown(
            time_basis="payment_time",
            dimension="channel",
            interval=mar,
            timeout_ms=1,
        )
    assert exc_info.value.code == "timeout"

    # 2. Immediately recover on subsequent normal analytical query with exact ground truth
    rows, truncated, _ = engine.query_dimension_breakdown(
        time_basis="payment_time",
        dimension="channel",
        interval=mar,
        timeout_ms=5000,
    )
    assert truncated is False
    by_ch = {r["group_key"]: r for r in rows}
    assert by_ch["app"]["net_cents"] == 90_000_000
    assert by_ch["web"]["net_cents"] == 58_000_000
    assert by_ch["mini_program"]["net_cents"] == 49_000_000

    # 3. Also verify through GovernedToolbox: timeout is NOT cached, retry recovers cleanly
    tb = GovernedToolbox(
        engine,
        resolve_trusted_scope("scope-all"),
        BudgetTracker(BudgetPolicy(max_tool_calls=8, query_timeout_ms=5000)),
    )
    timed_out = tb.query_metric("cohort_net_sales@1", mar, timeout_ms=1)
    assert timed_out.status == "timeout"
    assert timed_out.executed is True

    recovered = tb.query_metric("cohort_net_sales@1", mar, timeout_ms=5000)
    assert recovered.status == "ok"
    assert recovered.data["net_cents"] == 197_000_000
