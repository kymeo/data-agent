"""Tests for strictly read-only SQLite, cooperative interruption, scope/budget gates, tools, and privacy guards."""

from __future__ import annotations

from pathlib import Path
import threading

import pytest

from data_agent.access import BudgetPolicy, BudgetTracker, resolve_budget_policy, resolve_trusted_scope
from data_agent.privacy import PrivacyLeakError, assert_no_sensitive_leaks, scan_sensitive_leaks
from data_agent.sqlite_engine import QueryExecutionError, ReadOnlySQLiteEngine
from data_agent.synthetic_data import build_snapshot
from data_agent.time_money import HalfOpenInterval
from data_agent.tools import GovernedToolbox


def test_readonly_sqlite_rejects_writes(tmp_path: Path) -> None:
    snap = build_snapshot("bug_lock_145", tmp_path / "ro.sqlite")
    engine = ReadOnlySQLiteEngine(snap.path)
    rejected, err_name = engine.verify_write_rejected()
    assert rejected is True
    assert err_name in ("SQLITE_READONLY", "SQLITE_AUTH", "OperationalError", "DatabaseError")


def test_cooperative_query_interrupt_by_timeout_and_cancel_event_then_recover(tmp_path: Path) -> None:
    snap = build_snapshot("bug_lock_141", tmp_path / "interrupt.sqlite")
    engine = ReadOnlySQLiteEngine(snap.path, progress_steps=100)

    # 1. Timeout interruption -> handler cleared -> subsequent normal query succeeds
    probe = engine.probe_cooperative_interrupt_and_recover(timeout_ms=5)
    assert probe["interrupted"] is True
    assert probe["interrupt_code"] == "timeout"
    assert probe["recovered"] is True
    assert probe["recovery_order_count"] == 2

    # 2. Explicit cancellation via threading.Event -> query_cancelled -> recovers cleanly
    cancel_ev = threading.Event()
    cancel_ev.set()
    probe_cancel = engine.probe_cooperative_interrupt_and_recover(timeout_ms=5000, cancel_event=cancel_ev)
    assert probe_cancel["interrupted"] is True
    assert probe_cancel["interrupt_code"] == "query_cancelled"
    assert probe_cancel["recovered"] is True

    # 3. Verify normal metric query returns 14100 cleanly after interruptions
    tot, _ = engine.query_period_totals(
        time_basis="payment_time", interval=HalfOpenInterval.from_year_month("2026-03")
    )
    assert tot["net_cents"] == 14100


def test_scope_permission_denial_before_sqlite_and_row_level_filtering(tmp_path: Path) -> None:
    snap = build_snapshot("demo_refund_driven", tmp_path / "scope.sqlite")
    engine = ReadOnlySQLiteEngine(snap.path)
    mar = HalfOpenInterval.from_year_month("2026-03")
    feb = HalfOpenInterval.from_year_month("2026-02")

    # 1. Sales-only scope denies refund-dependent metric and refund composition before DB touch
    tb_sales = GovernedToolbox(
        engine, resolve_trusted_scope("scope-sales-only"), BudgetTracker(resolve_budget_policy("default-m1"))
    )
    denied_metric = tb_sales.query_metric("cohort_net_sales@1", mar)
    assert denied_metric.status == "denied"
    assert denied_metric.executed is False
    assert denied_metric.evidence == []

    denied_ref = tb_sales.inspect_refund_composition("cohort_net_sales@1", mar)
    assert denied_ref.status == "denied"
    assert denied_ref.executed is False

    # Paid sales IS allowed under scope-sales-only
    ok_paid = tb_sales.query_metric("paid_sales@1", mar)
    assert ok_paid.status == "ok"
    assert ok_paid.data["paid_cents"] == 100000

    # 2. App-only scope denies explicit channel="web" without leaking hidden channel name
    tb_app = GovernedToolbox(
        engine, resolve_trusted_scope("scope-app-only"), BudgetTracker(resolve_budget_policy("default-m1"))
    )
    denied_web = tb_app.query_metric("cohort_net_sales@1", mar, channel="web")
    assert denied_web.status == "denied"
    assert denied_web.executed is False
    assert "web" not in (denied_web.error or {}).get("message", "")
    assert "channel" not in denied_web.sanitized_args

    # Unfiltered query under scope-app-only applies row-level filtering to `app` only
    app_bd = tb_app.breakdown_by_dimension("cohort_net_sales@1", "channel", mar, previous_interval=feb)
    assert app_bd.status == "ok"
    assert [g["group_key"] for g in app_bd.data["groups"]] == ["app"]
    assert app_bd.data["sum_current_net_cents"] == 20000

    # 3. Forbidden PII / raw row dimension denied before DB touch
    denied_dim = tb_app.breakdown_by_dimension("cohort_net_sales@1", "user_id", mar)
    assert denied_dim.status == "denied"
    assert denied_dim.executed is False


def test_budget_exhaustion_blocks_extra_physical_attempts(tmp_path: Path) -> None:
    snap = build_snapshot("bug_lock_145", tmp_path / "budget.sqlite")
    engine = ReadOnlySQLiteEngine(snap.path)
    mar = HalfOpenInterval.from_year_month("2026-03")
    tracker = BudgetTracker(resolve_budget_policy("tight-budget"))  # max_tool_calls = 2
    tb = GovernedToolbox(engine, resolve_trusted_scope("scope-all"), tracker)

    r1 = tb.inspect_metric_definition("cohort_net_sales@1")
    r2 = tb.query_metric("cohort_net_sales@1", mar)
    r3 = tb.check_data_completeness(mar)
    assert r1.status == "ok"
    assert r2.status == "ok"
    assert r3.status == "budget_exceeded"
    assert r3.executed is False
    assert tracker.physical_tool_attempts == 2


def test_three_demo_snapshots_conservation_and_branch_facts(tmp_path: Path) -> None:
    feb = HalfOpenInterval.from_year_month("2026-02")
    mar = HalfOpenInterval.from_year_month("2026-03")

    # 1. Refund-driven: 90000 -> 65000 (-25000), paid delta 0, refund delta +25000 (100% refund explained)
    rd_snap = build_snapshot("demo_refund_driven", tmp_path / "rd.sqlite")
    tb_rd = GovernedToolbox(
        ReadOnlySQLiteEngine(rd_snap.path),
        resolve_trusted_scope("scope-all"),
        BudgetTracker(resolve_budget_policy("default-m1")),
    )
    cmp_rd = tb_rd.compare_periods("cohort_net_sales@1", mar, feb)
    bd_rd = tb_rd.breakdown_by_dimension("cohort_net_sales@1", "channel", mar, previous_interval=feb)
    ref_rd = tb_rd.inspect_refund_composition("cohort_net_sales@1", mar, previous_interval=feb, channel="app")
    rec_rd = tb_rd.reconcile_totals("cohort_net_sales@1", "channel", mar, previous_interval=feb)
    assert cmp_rd.data["delta_net_cents"] == -25000
    assert cmp_rd.data["delta_paid_cents"] == 0
    assert cmp_rd.data["delta_refund_cents"] == 25000
    assert cmp_rd.data["refund_explanation_ratio"] == 1.0
    assert bd_rd.data["top_declining_group"] == "app"
    assert bd_rd.data["sum_delta_net_cents"] == cmp_rd.data["delta_net_cents"]
    assert ref_rd.data["top_reason"] == "product_defect"
    assert rec_rd.data["reconciled"] is True
    assert all(rec_rd.data["checks"].values())

    # 2. Paid-driven: 90000 -> 65000 (-25000), paid delta -25000, refund delta 0 (0% refund explained)
    pd_snap = build_snapshot("demo_paid_driven", tmp_path / "pd.sqlite")
    tb_pd = GovernedToolbox(
        ReadOnlySQLiteEngine(pd_snap.path),
        resolve_trusted_scope("scope-all"),
        BudgetTracker(resolve_budget_policy("default-m1")),
    )
    cmp_pd = tb_pd.compare_periods("cohort_net_sales@1", mar, feb)
    bd_pd = tb_pd.breakdown_by_dimension("cohort_net_sales@1", "channel", mar, previous_interval=feb)
    rec_pd = tb_pd.reconcile_totals("cohort_net_sales@1", "channel", mar, previous_interval=feb)
    assert cmp_pd.data["delta_net_cents"] == -25000
    assert cmp_pd.data["delta_paid_cents"] == -25000
    assert cmp_pd.data["delta_refund_cents"] == 0
    assert cmp_pd.data["refund_explanation_ratio"] == 0.0
    assert bd_pd.data["top_declining_group"] == "web"
    assert rec_pd.data["reconciled"] is True

    # 3. Missing-data: Mar missing 2026-03-20..2026-03-31 -> coverage incomplete, refund_explanation_ratio is None
    md_snap = build_snapshot("demo_missing_data", tmp_path / "md.sqlite")
    tb_md = GovernedToolbox(
        ReadOnlySQLiteEngine(md_snap.path),
        resolve_trusted_scope("scope-all"),
        BudgetTracker(resolve_budget_policy("default-m1")),
    )
    comp_md = tb_md.check_data_completeness(mar)
    cmp_md = tb_md.compare_periods("cohort_net_sales@1", mar, feb)
    assert comp_md.data["coverage"] == "incomplete"
    assert len(comp_md.data["missing_dates"]) == 12
    assert cmp_md.data["coverage"] == "incomplete"
    assert cmp_md.data["refund_explanation_ratio"] is None


def test_privacy_guard_catches_sql_sentinels_secrets_and_pii() -> None:
    clean = {
        "metric": "cohort_net_sales@1",
        "values": {"net_cents": 14500},
        "currency": "CNY",
        # Hex SHA-256 containing an 11-digit mobile-like substring must NOT trigger cn_mobile false positive
        "sha256": "abcdef13800138000" + "a" * 47,
    }
    assert_no_sensitive_leaks(clean)

    for bad in [
        {"raw_sql": "SELECT * FROM orders"},
        {"summary": "SELECT paid_amount_cents FROM orders"},
        {"summary": "leaked PRIVACY_SENTINEL_12345"},
        {"summary": "call 13800138000"},
        {"summary": "contact user@example.com"},
        {"summary": "Bearer eyJhbGciOiJIUzI1NiJ9.payload"},
        {"gold": {"net_cents": 14500}},
    ]:
        assert scan_sensitive_leaks(bad)
        with pytest.raises(PrivacyLeakError):
            assert_no_sensitive_leaks(bad)


def test_completeness_cache_deduplicates_db_scans_across_full_drilldown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    snap = build_snapshot("demo_refund_driven", tmp_path / "cache_drill.sqlite")
    engine = ReadOnlySQLiteEngine(snap.path)
    feb = HalfOpenInterval.from_year_month("2026-02")
    mar = HalfOpenInterval.from_year_month("2026-03")

    calls: list[tuple[str, str, tuple[str, ...], str | None]] = []
    real_check = engine.check_data_completeness

    def _spy_check(
        interval: HalfOpenInterval,
        *,
        tables: tuple[str, ...] = ("orders", "payment_events", "refunds"),
        as_of: str | None = None,
        timeout_ms: int = 2000,
        cancel_event: threading.Event | None = None,
    ):
        calls.append((interval.start_iso, interval.end_iso, tuple(tables), as_of))
        return real_check(
            interval,
            tables=tables,
            as_of=as_of,
            timeout_ms=timeout_ms,
            cancel_event=cancel_event,
        )

    monkeypatch.setattr(engine, "check_data_completeness", _spy_check)

    tracker = BudgetTracker(BudgetPolicy(max_tool_calls=20))
    tb = GovernedToolbox(engine, resolve_trusted_scope("scope-all"), tracker)

    r_comp_1 = tb.check_data_completeness(mar)
    r_comp_2 = tb.check_data_completeness(mar)
    r_qm = tb.query_metric("cohort_net_sales@1", mar)
    r_cmp = tb.compare_periods("cohort_net_sales@1", mar, feb)
    r_bd = tb.breakdown_by_dimension("cohort_net_sales@1", "channel", mar, previous_interval=feb)
    r_ref = tb.inspect_refund_composition("cohort_net_sales@1", mar, previous_interval=feb, channel="app")
    r_rec = tb.reconcile_totals("cohort_net_sales@1", "channel", mar, previous_interval=feb)
    r_sub_tbl = tb.check_data_completeness(mar, tables=("orders",))

    for res in (r_comp_1, r_comp_2, r_qm, r_cmp, r_bd, r_ref, r_rec, r_sub_tbl):
        assert res.status == "ok"
        assert res.executed is True
        assert len(res.evidence) == 1

    # Evidence shape, fingerprint, and tool budget accounting stay completely intact
    assert r_comp_1.evidence[0]["evidence_id"] != r_comp_2.evidence[0]["evidence_id"]
    assert r_comp_1.evidence[0]["query_fingerprint"] == r_comp_2.evidence[0]["query_fingerprint"]
    assert r_comp_1.data == r_comp_2.data
    assert tracker.physical_tool_attempts == 8
    assert tracker.logical_tool_calls == 8

    # Across all 8 tool calls touching mar/feb across 6 methods, SQLite was scanned ONCE per unique key
    assert calls == [
        (mar.start_iso, mar.end_iso, ("orders", "payment_events", "refunds"), engine.default_as_of),
        (feb.start_iso, feb.end_iso, ("orders", "payment_events", "refunds"), engine.default_as_of),
        (mar.start_iso, mar.end_iso, ("orders",), engine.default_as_of),
    ]

    # Cache is run-scoped (per GovernedToolbox instance), not leaked across runs or distinct as_of values
    tb2 = GovernedToolbox(
        engine,
        resolve_trusted_scope("scope-all"),
        BudgetTracker(BudgetPolicy(max_tool_calls=8)),
        as_of="2026-04-02T00:00:00+08:00",
    )
    r_other = tb2.query_metric("cohort_net_sales@1", mar)
    assert r_other.status == "ok"
    assert len(calls) == 4
    assert calls[-1][3] == "2026-04-02T00:00:00+08:00"


def test_completeness_cache_never_caches_interrupted_or_error_results(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    snap = build_snapshot("demo_refund_driven", tmp_path / "cache_err.sqlite")
    engine = ReadOnlySQLiteEngine(snap.path, progress_steps=1)
    mar = HalfOpenInterval.from_year_month("2026-03")
    feb = HalfOpenInterval.from_year_month("2026-02")

    real_check = engine.check_data_completeness
    call_count = 0
    fail_once = True

    def _spy_check(
        interval: HalfOpenInterval,
        *,
        tables: tuple[str, ...] = ("orders", "payment_events", "refunds"),
        as_of: str | None = None,
        timeout_ms: int = 2000,
        cancel_event: threading.Event | None = None,
    ):
        nonlocal call_count, fail_once
        call_count += 1
        if interval == feb and fail_once:
            fail_once = False
            raise QueryExecutionError("db_error", "Transient read error", retryable=True)
        return real_check(
            interval,
            tables=tables,
            as_of=as_of,
            timeout_ms=timeout_ms,
            cancel_event=cancel_event,
        )

    monkeypatch.setattr(engine, "check_data_completeness", _spy_check)

    tb = GovernedToolbox(
        engine,
        resolve_trusted_scope("scope-all"),
        BudgetTracker(BudgetPolicy(max_tool_calls=12)),
    )

    # 1. Cancelled completeness check must NOT be cached
    cancel_ev = threading.Event()
    cancel_ev.set()
    r_cancel = tb.check_data_completeness(mar, cancel_event=cancel_ev)
    assert r_cancel.status == "query_cancelled"
    assert call_count == 1

    r_ok_mar = tb.check_data_completeness(mar)
    assert r_ok_mar.status == "ok"
    assert call_count == 2

    # Subsequent analytical call reuses the successful cached mar result
    r_qm_mar = tb.query_metric("cohort_net_sales@1", mar)
    assert r_qm_mar.status == "ok"
    assert call_count == 2

    # 2. Erroring completeness check must NOT be cached
    r_err_feb = tb.query_metric("cohort_net_sales@1", feb)
    assert r_err_feb.status == "error"
    assert call_count == 3

    r_ok_feb = tb.query_metric("cohort_net_sales@1", feb)
    assert r_ok_feb.status == "ok"
    assert call_count == 4

    # Subsequent call on feb now hits cache
    r_comp_feb = tb.check_data_completeness(feb)
    assert r_comp_feb.status == "ok"
    assert call_count == 4


def test_reconcile_totals_and_refund_composition_reject_oversized_interval_before_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    snap = build_snapshot("demo_refund_driven", tmp_path / "span_guard.sqlite")
    engine = ReadOnlySQLiteEngine(snap.path)
    mar = HalfOpenInterval.from_year_month("2026-03")
    # scope-all has max_span_months=12 (max 372 days); 2025-01-01..2026-04-01 spans 455 days
    oversized = HalfOpenInterval(
        start="2025-01-01T00:00:00+08:00",  # type: ignore[arg-type]
        end="2026-04-01T00:00:00+08:00",  # type: ignore[arg-type]
    )

    db_calls: list[str] = []

    def _forbid_db(name: str):
        def _inner(*args, **kwargs):
            db_calls.append(name)
            raise AssertionError(f"DB method {name} must not be invoked on invalid interval")

        return _inner

    monkeypatch.setattr(engine, "check_data_completeness", _forbid_db("check_data_completeness"))
    monkeypatch.setattr(engine, "query_period_totals", _forbid_db("query_period_totals"))
    monkeypatch.setattr(engine, "query_dimension_breakdown", _forbid_db("query_dimension_breakdown"))
    monkeypatch.setattr(engine, "query_refund_composition", _forbid_db("query_refund_composition"))

    tracker = BudgetTracker(BudgetPolicy(max_tool_calls=10))
    tb = GovernedToolbox(engine, resolve_trusted_scope("scope-all"), tracker)

    # 1. reconcile_totals rejects oversized current_interval before any DB call and consumes only 1 attempt
    r_rec_cur = tb.reconcile_totals("cohort_net_sales@1", "channel", oversized)
    assert r_rec_cur.status == "invalid_args"
    assert r_rec_cur.executed is False
    assert (r_rec_cur.error or {}).get("code") == "invalid_interval"
    assert (r_rec_cur.error or {}).get("retryable") is True
    assert db_calls == []
    assert tracker.physical_tool_attempts == 1

    # 2. reconcile_totals rejects oversized previous_interval before any DB call and consumes only 1 attempt
    r_rec_prev = tb.reconcile_totals("cohort_net_sales@1", "channel", mar, previous_interval=oversized)
    assert r_rec_prev.status == "invalid_args"
    assert r_rec_prev.executed is False
    assert (r_rec_prev.error or {}).get("code") == "invalid_interval"
    assert (r_rec_prev.error or {}).get("retryable") is True
    assert db_calls == []
    assert tracker.physical_tool_attempts == 2

    # 3. inspect_refund_composition rejects oversized current_interval with unified invalid_interval error shape
    r_ref_cur = tb.inspect_refund_composition("cohort_net_sales@1", oversized)
    assert r_ref_cur.status == "invalid_args"
    assert r_ref_cur.executed is False
    assert (r_ref_cur.error or {}).get("code") == "invalid_interval"
    assert (r_ref_cur.error or {}).get("retryable") is True
    assert db_calls == []
    assert tracker.physical_tool_attempts == 3

    # 4. inspect_refund_composition rejects oversized previous_interval BEFORE querying current_interval
    r_ref_prev = tb.inspect_refund_composition("cohort_net_sales@1", mar, previous_interval=oversized)
    assert r_ref_prev.status == "invalid_args"
    assert r_ref_prev.executed is False
    assert (r_ref_prev.error or {}).get("code") == "invalid_interval"
    assert (r_ref_prev.error or {}).get("retryable") is True
    assert db_calls == []
    assert tracker.physical_tool_attempts == 4

