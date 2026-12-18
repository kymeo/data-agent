"""Tests for time/money primitives, metric dictionary, 145-CNY bug-lock, metamorphic 141-CNY, and edge cases."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
import sqlite3

import pytest

from data_agent.access import BudgetTracker, resolve_budget_policy, resolve_trusted_scope
from data_agent.metrics import AmbiguousMetricError, MetricRegistry
from data_agent.sqlite_engine import ReadOnlySQLiteEngine, compute_naive_direct_join_net_sales_bug
from data_agent.synthetic_data import build_snapshot
from data_agent.time_money import HalfOpenInterval, Money, SHANGHAI_TZ
from data_agent.tools import GovernedToolbox


def test_money_enforces_exact_int_cents_and_iso_currency() -> None:
    m1 = Money(amount_cents=14500, currency="CNY")
    m2 = Money(amount_cents=400, currency="CNY")
    assert (m1 - m2) == Money(amount_cents=14100, currency="CNY")
    assert m1.format_yuan() == "145.00 CNY"
    assert Money(amount_cents=-25005, currency="CNY").format_yuan() == "-250.05 CNY"

    with pytest.raises(ValueError):
        Money(amount_cents=145.0, currency="CNY")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        Money(amount_cents=True, currency="CNY")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        Money(amount_cents=100, currency="rmb")


def test_half_open_interval_shanghai_and_validation() -> None:
    mar = HalfOpenInterval.from_year_month("2026-03")
    assert mar.start_iso == "2026-03-01T00:00:00+08:00"
    assert mar.end_iso == "2026-04-01T00:00:00+08:00"
    dates = mar.iter_dates()
    assert dates[0] == "2026-03-01"
    assert dates[-1] == "2026-03-31"
    assert len(dates) == 31

    # Naive datetime rejected
    with pytest.raises(ValueError):
        HalfOpenInterval(
            start=datetime(2026, 3, 1, 0, 0, 0),
            end=datetime(2026, 4, 1, 0, 0, 0, tzinfo=SHANGHAI_TZ),
        )
    # Inverted / empty interval rejected
    with pytest.raises(ValueError):
        HalfOpenInterval(
            start="2026-03-01T00:00:00+08:00",  # type: ignore[arg-type]
            end="2026-03-01T00:00:00+08:00",  # type: ignore[arg-type]
        )


def test_metric_registry_ambiguity_and_forbidden_dimensions() -> None:
    registry = MetricRegistry()
    with pytest.raises(AmbiguousMetricError) as exc_info:
        registry.resolve("净销售额")
    assert exc_info.value.candidates == ("cohort_net_sales@1", "cashflow_net_sales@1")

    cohort = registry.resolve("cohort_net_sales@1")
    cashflow = registry.resolve("cashflow_net_sales@1")
    assert cohort.time_basis == "payment_time"
    assert cashflow.time_basis == "event_time"

    with pytest.raises(PermissionError):
        registry.validate_dimension("cohort_net_sales@1", "user_id")
    with pytest.raises(PermissionError):
        registry.validate_dimension("cohort_net_sales@1", "phone")
    with pytest.raises(PermissionError):
        registry.validate_dimension("cohort_net_sales@1", "order_id")


def test_bug_lock_145_reproduces_naive_245_and_verifies_correct_145(tmp_path: Path) -> None:
    snap = build_snapshot("bug_lock_145", tmp_path / "bug_lock_145.sqlite")
    mar = HalfOpenInterval.from_year_month("2026-03")

    # 1. Prove naive direct LEFT JOIN bug gives 24500 cents (245 CNY)
    naive_cents = compute_naive_direct_join_net_sales_bug(snap.path, mar)
    assert naive_cents == 24500

    # 2. Prove governed order-level pre-aggregation gives 14500 cents (145 CNY)
    engine = ReadOnlySQLiteEngine(snap.path, expected_sha256=snap.sha256)
    toolbox = GovernedToolbox(
        engine, resolve_trusted_scope("scope-all"), BudgetTracker(resolve_budget_policy("default-m1"))
    )
    res = toolbox.query_metric("cohort_net_sales@1", mar)
    assert res.status == "ok"
    assert res.executed is True
    # Independent hand-calculated oracle: (10000 + 6000) - (1000 + 500) = 14500
    assert res.data["paid_cents"] == 16000
    assert res.data["refund_cents"] == 1500
    assert res.data["net_cents"] == 14500
    assert res.evidence[0]["currency"] == "CNY"
    assert res.evidence[0]["coverage"] == "complete"


def test_metamorphic_extra_400_refund_yields_14100(tmp_path: Path) -> None:
    snap_145 = build_snapshot("bug_lock_145", tmp_path / "bug_lock_145.sqlite")
    snap_141 = build_snapshot("bug_lock_141", tmp_path / "bug_lock_141.sqlite")
    mar = HalfOpenInterval.from_year_month("2026-03")

    eng_145 = ReadOnlySQLiteEngine(snap_145.path)
    eng_141 = ReadOnlySQLiteEngine(snap_141.path)
    tot_145, _ = eng_145.query_period_totals(time_basis="payment_time", interval=mar)
    tot_141, _ = eng_141.query_period_totals(time_basis="payment_time", interval=mar)

    assert tot_145["net_cents"] == 14500
    assert tot_141["net_cents"] == 14100
    assert tot_145["net_cents"] - tot_141["net_cents"] == 400
    # Meanwhile naive join balloons to 34100 on bug_lock_141 (3 * 10000 + 6000 - 1900)
    assert compute_naive_direct_join_net_sales_bug(snap_141.path, mar) == 34100


def test_multimonth_edge_cases_cross_month_dedup_void_missing_zero_baseline_and_as_of(
    tmp_path: Path,
) -> None:
    snap = build_snapshot("edge_cases_multimonth", tmp_path / "edge.sqlite")
    engine = ReadOnlySQLiteEngine(snap.path, expected_sha256=snap.sha256)
    toolbox = GovernedToolbox(
        engine, resolve_trusted_scope("scope-all"), BudgetTracker(resolve_budget_policy("default-m1"))
    )

    jan = HalfOpenInterval.from_year_month("2026-01")
    feb = HalfOpenInterval.from_year_month("2026-02")
    mar = HalfOpenInterval.from_year_month("2026-03")

    # 1. Missing partition in Jan is explicitly disclosed (never blindly zero-filled)
    comp_jan = toolbox.check_data_completeness(jan)
    assert comp_jan.status == "ok"
    assert comp_jan.data["coverage"] == "incomplete"
    assert comp_jan.data["missing_dates"] == ["2026-01-15"]

    # 2. Cohort vs Cashflow divergence on cross-month refund + dedup + void/cancel exclusion
    # Feb orders: ORD-FEB-XMONTH (50000, refunded 10000 in Mar), ORD-FEB-PARTIAL (30000, deduped 3000+2000=5000 in Feb)
    # Voided/cancelled orders & failed/cancelled refunds excluded; duplicate payment & refund folded.
    feb_cohort = toolbox.query_metric("cohort_net_sales@1", feb)
    assert feb_cohort.data["paid_cents"] == 80000
    assert feb_cohort.data["refund_cents"] == 15000
    assert feb_cohort.data["net_cents"] == 65000
    assert feb_cohort.data["coverage"] == "complete"

    feb_cashflow = toolbox.query_metric("cashflow_net_sales@1", feb)
    assert feb_cashflow.data["paid_cents"] == 80000
    assert feb_cashflow.data["refund_cents"] == 5000  # Mar cross-month refund NOT in Feb cashflow
    assert feb_cashflow.data["net_cents"] == 75000

    # Mar orders: app 40000 (-4000), web 25000, mini_program 15000; ORD-APR-BOUNDARY (2026-04-01T00:00:00+08:00) excluded!
    mar_cohort = toolbox.query_metric("cohort_net_sales@1", mar)
    assert mar_cohort.data["paid_cents"] == 80000
    assert mar_cohort.data["refund_cents"] == 4000
    assert mar_cohort.data["net_cents"] == 76000

    mar_cashflow = toolbox.query_metric("cashflow_net_sales@1", mar)
    assert mar_cashflow.data["paid_cents"] == 80000
    assert mar_cashflow.data["refund_cents"] == 14000  # 10000 cross-month + 4000 in Mar
    assert mar_cashflow.data["net_cents"] == 66000

    # 3. Zero baseline channel `mini_program`: 0 in Feb -> 15000 in Mar
    bd = toolbox.breakdown_by_dimension("cohort_net_sales@1", "channel", mar, previous_interval=feb)
    assert bd.status == "ok"
    groups = {g["group_key"]: g for g in bd.data["groups"]}
    mini = groups["mini_program"]
    assert mini["previous_net_cents"] == 0
    assert mini["current_net_cents"] == 15000
    assert mini["delta_net_cents"] == 15000
    assert mini["zero_baseline"] is True
    assert mini["net_pct_change"] is None
    assert mini["direction"] == "increase"

    # 4. Point-in-time `as_of` cutoff before cross-month refund (using UTC Z timestamp to test TZ normalization)
    # 2026-03-01T00:00:00+08:00 == 2026-02-28T16:00:00Z
    feb_as_of_mar1, _ = engine.query_period_totals(
        time_basis="payment_time", interval=feb, as_of="2026-02-28T16:00:00Z"
    )
    assert feb_as_of_mar1["paid_cents"] == 80000
    assert feb_as_of_mar1["refund_cents"] == 5000  # 2026-03-05 refund not yet visible as of Mar 1!
    assert feb_as_of_mar1["net_cents"] == 75000


def test_data_quality_anomaly_detection_conflicting_duplicate_and_exceeding_paid(
    tmp_path: Path,
) -> None:
    snap = build_snapshot("bug_lock_145", tmp_path / "anomaly.sqlite")
    # Inject conflicting duplicate refund (same idempotency_key, different amount) and excessive refund
    conn = sqlite3.connect(str(snap.path))
    try:
        conn.execute(
            "INSERT INTO refunds (refund_id, idempotency_key, order_id, refund_at, ingested_at, status, refund_amount_cents, currency, reason) "
            "VALUES ('REF-A1-CONFLICT', 'idem-ref-REF-A1', 'ORD-A', '2026-03-12T10:05:00+08:00', "
            "'2026-03-12T10:05:00+08:00', 'succeeded', 9500, 'CNY', 'quality_issue')"
        )
        conn.commit()
    finally:
        conn.close()

    engine = ReadOnlySQLiteEngine(snap.path)
    comp, _ = engine.check_data_completeness(HalfOpenInterval.from_year_month("2026-03"))
    assert "conflicting_duplicate_refund" in comp["data_quality_anomalies"]
    assert "refund_exceeds_paid" in comp["data_quality_anomalies"]


def test_cashflow_and_refund_composition_exclude_paid_orders_without_succeeded_payment_event(
    tmp_path: Path,
) -> None:
    snap = build_snapshot("bug_lock_145", tmp_path / "orphan_paid_order.sqlite")
    # Inject:
    # 1) A status='paid' order with NO payment_events row + a succeeded refund (2500 cents)
    # 2) A status='paid' order with only a 'failed' payment_events row + a succeeded refund (1200 cents)
    # 3) A status='paid' order with a succeeded payment_event ingested AFTER as_of + a succeeded refund (900 cents)
    conn = sqlite3.connect(str(snap.path))
    try:
        conn.execute(
            "INSERT INTO orders (order_id, paid_at, ingested_at, channel, region, category, status, paid_amount_cents, currency) "
            "VALUES ('ORD-NO-PE', '2026-03-10T10:00:00+08:00', '2026-03-10T10:00:00+08:00', "
            "'web', 'east', 'electronics', 'paid', 7000, 'CNY')"
        )
        conn.execute(
            "INSERT INTO refunds (refund_id, idempotency_key, order_id, refund_at, ingested_at, status, refund_amount_cents, currency, reason) "
            "VALUES ('REF-NO-PE', 'idem-ref-no-pe', 'ORD-NO-PE', '2026-03-15T10:00:00+08:00', "
            "'2026-03-15T10:00:00+08:00', 'succeeded', 2500, 'CNY', 'orphan_no_payment_event')"
        )
        conn.execute(
            "INSERT INTO orders (order_id, paid_at, ingested_at, channel, region, category, status, paid_amount_cents, currency) "
            "VALUES ('ORD-FAILED-PE', '2026-03-11T10:00:00+08:00', '2026-03-11T10:00:00+08:00', "
            "'app', 'north', 'apparel', 'paid', 4000, 'CNY')"
        )
        conn.execute(
            "INSERT INTO payment_events (event_id, idempotency_key, order_id, event_time, ingested_at, status, amount_cents, currency) "
            "VALUES ('PE-FAILED-1', 'idem-pe-failed-1', 'ORD-FAILED-PE', '2026-03-11T10:00:00+08:00', "
            "'2026-03-11T10:00:00+08:00', 'failed', 4000, 'CNY')"
        )
        conn.execute(
            "INSERT INTO refunds (refund_id, idempotency_key, order_id, refund_at, ingested_at, status, refund_amount_cents, currency, reason) "
            "VALUES ('REF-FAILED-PE', 'idem-ref-failed-pe', 'ORD-FAILED-PE', '2026-03-16T10:00:00+08:00', "
            "'2026-03-16T10:00:00+08:00', 'succeeded', 1200, 'CNY', 'orphan_failed_payment_event')"
        )
        conn.execute(
            "INSERT INTO orders (order_id, paid_at, ingested_at, channel, region, category, status, paid_amount_cents, currency) "
            "VALUES ('ORD-LATE-INGEST', '2026-03-12T10:00:00+08:00', '2026-04-02T00:00:00+08:00', "
            "'mini_program', 'south', 'home', 'paid', 5000, 'CNY')"
        )
        conn.execute(
            "INSERT INTO payment_events (event_id, idempotency_key, order_id, event_time, ingested_at, status, amount_cents, currency) "
            "VALUES ('PE-LATE-1', 'idem-pe-late-1', 'ORD-LATE-INGEST', '2026-03-12T10:00:00+08:00', "
            "'2026-03-12T10:00:00+08:00', 'succeeded', 5000, 'CNY')"
        )
        conn.execute(
            "INSERT INTO refunds (refund_id, idempotency_key, order_id, refund_at, ingested_at, status, refund_amount_cents, currency, reason) "
            "VALUES ('REF-LATE-INGEST', 'idem-ref-late-ingest', 'ORD-LATE-INGEST', '2026-03-17T10:00:00+08:00', "
            "'2026-03-17T10:00:00+08:00', 'succeeded', 900, 'CNY', 'late_ingested_order')"
        )
        conn.commit()
    finally:
        conn.close()

    engine = ReadOnlySQLiteEngine(snap.path)
    mar = HalfOpenInterval.from_year_month("2026-03")
    toolbox = GovernedToolbox(
        engine, resolve_trusted_scope("scope-all"), BudgetTracker(resolve_budget_policy("default-m1"))
    )

    # 1. Cashflow period totals must exclude all three invalid orders and their refunds (exact 14500 net)
    cf_tot, _ = engine.query_period_totals(time_basis="event_time", interval=mar)
    assert cf_tot["paid_cents"] == 16000
    assert cf_tot["refund_cents"] == 1500
    assert cf_tot["net_cents"] == 14500

    # 2. Cashflow dimension breakdown must match totals and exclude all orphan refunds & channels
    cf_bd, cf_trunc, _ = engine.query_dimension_breakdown(
        time_basis="event_time", dimension="channel", interval=mar
    )
    assert cf_trunc is False
    assert sum(r["paid_cents"] for r in cf_bd) == 16000
    assert sum(r["refund_cents"] for r in cf_bd) == 1500
    assert sum(r["net_cents"] for r in cf_bd) == 14500
    assert "mini_program" not in {r["group_key"] for r in cf_bd}

    # 3. Refund composition (both event_time and payment_time) must exclude all orphan/late orders
    for basis in ("event_time", "payment_time"):
        ref_items, ref_trunc, _ = engine.query_refund_composition(time_basis=basis, interval=mar)
        assert ref_trunc is False
        assert sum(r["refund_cents"] for r in ref_items) == 1500
        reasons = {r["reason"] for r in ref_items}
        assert "orphan_no_payment_event" not in reasons
        assert "orphan_failed_payment_event" not in reasons
        assert "late_ingested_order" not in reasons

    # 4. reconcile_totals conservation holds for both cashflow and cohort metrics
    rec_cf = toolbox.reconcile_totals("cashflow_net_sales@1", "channel", mar)
    assert rec_cf.status == "ok"
    assert rec_cf.data["reconciled"] is True
    assert all(rec_cf.data["checks"].values())
    assert rec_cf.data["current_net_cents"] == 14500

    rec_coh = toolbox.reconcile_totals("cohort_net_sales@1", "channel", mar)
    assert rec_coh.status == "ok"
    assert rec_coh.data["reconciled"] is True
    assert all(rec_coh.data["checks"].values())
    assert rec_coh.data["current_net_cents"] == 14500

