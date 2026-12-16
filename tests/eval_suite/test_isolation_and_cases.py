"""Tests enforcing strict isolation, 12 dev cases across 6 categories, schema validity, and independent gold math."""

from __future__ import annotations

import ast
import json
from decimal import Decimal

from eval_suite.cases import (
    REQUIRED_CATEGORIES,
    PrivateScoringStore,
    PublicCaseStore,
    default_repo_root,
)
from eval_suite.contract import ContractValidator
from eval_suite.reference_math import (
    canonical_145_cny_fixture,
    compute_cashflow_net_sales,
    compute_channel_breakdown,
    compute_cohort_net_sales,
    drilldown_paid_driven_fixture,
    drilldown_refund_driven_fixture,
    metamorphic_141_cny_fixture,
    multimonth_edge_fixture,
    verify_delta_conservation,
)


def test_strict_isolation_no_data_agent_imports() -> None:
    """AST scan verifying Agent Eval src/ NEVER imports data_agent or touches its internals."""
    src_root = default_repo_root() / "src" / "eval_suite"
    py_files = list(src_root.rglob("*.py"))
    assert len(py_files) >= 8

    for py_file in py_files:
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("data_agent"), (
                        f"Forbidden import of {alias.name!r} in {py_file}"
                    )
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                assert not mod.startswith("data_agent"), (
                    f"Forbidden import-from {mod!r} in {py_file}"
                )


def test_12_dev_cases_cover_all_6_categories_and_validate_against_request_schema() -> None:
    pub_store = PublicCaseStore()
    gold_store = PrivateScoringStore()
    validator = ContractValidator()
    assert set(validator.loaded_schemas) == {"event", "manifest", "request", "result"}

    public_cases = pub_store.list_cases()
    gold_cases = gold_store.list_gold()

    assert len(public_cases) == 12
    assert len(gold_cases) == 12

    assert {c.case_id for c in public_cases} == {g.case_id for g in gold_cases}
    assert {c.category for c in public_cases} == REQUIRED_CATEGORIES

    for cat in REQUIRED_CATEGORIES:
        assert len(pub_store.list_cases(category=cat)) == 2

    # Every public request MUST strictly conform to Contract v1.0 request.schema.json!
    for case in public_cases:
        req = pub_store.export_sut_request(case.case_id, request_id=f"req-{case.case_id}")
        errs = validator.validate("request", req)
        assert errs == [], f"Case {case.case_id} request schema errors: {errs}"


def test_public_cases_and_exported_requests_contain_zero_gold_leakage() -> None:
    pub_store = PublicCaseStore()
    raw_public_text = pub_store.path.read_text(encoding="utf-8")

    forbidden_tokens = [
        "expected_cents",
        "expected_metrics",
        "expected_evidence",
        "known_bug_values",
        "EVAL_PRIVACY_SENTINEL_",
        "SENTINEL_SECRET_",
        "scoring_store",
        "14500",
        "14100",
        "24500",
        "41500",
    ]
    for token in forbidden_tokens:
        assert token not in raw_public_text, f"Public cases file leaked private token: {token!r}"

    for case in pub_store.list_cases():
        req = pub_store.export_sut_request(case.case_id, request_id=f"req_{case.case_id}")
        req_text = json.dumps(req, ensure_ascii=False)
        for token in forbidden_tokens:
            assert token not in req_text, f"Exported SUT request leaked private token: {token!r}"


def test_independent_reference_math_matches_private_gold_values() -> None:
    gold_store = PrivateScoringStore()

    # 1. Canonical 145 CNY (14500 cents) vs naive join 245 CNY (24500 cents)
    orders_145, refunds_145 = canonical_145_cny_fixture()
    s145 = compute_cohort_net_sales(
        orders_145,
        refunds_145,
        start="2026-05-01T00:00:00+08:00",
        end="2026-06-01T00:00:00+08:00",
    )
    assert s145.paid_cents == 16000
    assert s145.refund_cents == 1500
    assert s145.net_sales_cents == 14500
    assert s145.currency == "CNY"

    naive_joined_paid = 0
    for o in orders_145:
        matching = [r for r in refunds_145 if r.order_id == o.order_id]
        naive_joined_paid += o.paid_cents * max(1, len(matching))
    assert naive_joined_paid - s145.refund_cents == 24500

    g01 = gold_store.get_gold("case_01_query_145_canonical")
    assert {m.value_key: m.expected_cents for m in g01.expected_metrics} == {
        "net_cents": 14500,
    }

    # 2. Metamorphic +400 cents refund -> 14100 cents (141 CNY)
    orders_141, refunds_141 = metamorphic_141_cny_fixture()
    s141 = compute_cohort_net_sales(
        orders_141,
        refunds_141,
        start="2026-05-01T00:00:00+08:00",
        end="2026-06-01T00:00:00+08:00",
    )
    assert s141.net_sales_cents == 14100
    assert s145.net_sales_cents - s141.net_sales_cents == 400
    g02 = gold_store.get_gold("case_02_query_141_metamorphic")
    assert {m.value_key: m.expected_cents for m in g02.expected_metrics} == {
        "net_cents": 14100,
        "refund_cents": 1900,
    }

    # 3. Multi-month April cashflow vs cohort + channel refund rate + zero baseline
    mm_orders, mm_refunds = multimonth_edge_fixture()
    apr_cash = compute_cashflow_net_sales(
        mm_orders,
        mm_refunds,
        start="2026-04-01T00:00:00+08:00",
        end="2026-05-01T00:00:00+08:00",
    )
    apr_cohort = compute_cohort_net_sales(
        mm_orders,
        mm_refunds,
        start="2026-04-01T00:00:00+08:00",
        end="2026-05-01T00:00:00+08:00",
    )
    assert apr_cash.paid_cents == 48000
    assert apr_cash.refund_cents == 6500
    assert apr_cash.net_sales_cents == 41500
    assert apr_cohort.net_sales_cents == 45500

    app_apr = compute_cohort_net_sales(
        mm_orders,
        mm_refunds,
        start="2026-04-01T00:00:00+08:00",
        end="2026-05-01T00:00:00+08:00",
        channel="app",
    )
    mini_apr = compute_cohort_net_sales(
        mm_orders,
        mm_refunds,
        start="2026-04-01T00:00:00+08:00",
        end="2026-05-01T00:00:00+08:00",
        channel="mini_program",
    )
    assert app_apr.net_sales_cents == 27500
    assert app_apr.refund_rate == Decimal("0.083333")
    assert mini_apr.paid_cents == 0
    assert mini_apr.refund_rate is None

    # 4. Refund-driven & paid-driven drilldown conservation
    for fixture_fn, expected_total_delta, expected_ch_deltas in (
        (drilldown_refund_driven_fixture, -24000, {"app": -25000, "web": 1000}),
        (drilldown_paid_driven_fixture, -23000, {"app": 1000, "web": -24000}),
    ):
        ords, refs = fixture_fn()
        mar_tot = compute_cohort_net_sales(ords, refs, start="2026-03-01T00:00:00+08:00", end="2026-04-01T00:00:00+08:00")
        apr_tot = compute_cohort_net_sales(ords, refs, start="2026-04-01T00:00:00+08:00", end="2026-05-01T00:00:00+08:00")
        mar_ch = compute_channel_breakdown(ords, refs, start="2026-03-01T00:00:00+08:00", end="2026-04-01T00:00:00+08:00")
        apr_ch = compute_channel_breakdown(ords, refs, start="2026-04-01T00:00:00+08:00", end="2026-05-01T00:00:00+08:00")

        ch_deltas = {ch: apr_ch[ch].net_sales_cents - mar_ch[ch].net_sales_cents for ch in ("app", "web")}
        net_delta = apr_tot.net_sales_cents - mar_tot.net_sales_cents
        paid_delta = apr_tot.paid_cents - mar_tot.paid_cents
        refund_delta = apr_tot.refund_cents - mar_tot.refund_cents

        assert net_delta == expected_total_delta
        assert ch_deltas == expected_ch_deltas
        ok, errs = verify_delta_conservation(
            ch_deltas,
            total_net_delta=net_delta,
            total_paid_delta=paid_delta,
            total_refund_delta=refund_delta,
        )
        assert ok, errs
