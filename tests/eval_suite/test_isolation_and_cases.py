"""Tests enforcing strict isolation, 12 dev cases across 6 categories, schema validity, and independent gold math."""

from __future__ import annotations

import ast
import json
import sys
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


def test_dev_cases_cover_all_6_categories_and_validate_against_request_schema() -> None:
    pub_store = PublicCaseStore()
    gold_store = PrivateScoringStore()
    validator = ContractValidator()
    assert set(validator.loaded_schemas) == {"event", "manifest", "request", "result"}

    public_cases = pub_store.list_cases()
    gold_cases = gold_store.list_gold()

    assert len(public_cases) == 18
    assert len(gold_cases) == 18

    assert {c.case_id for c in public_cases} == {g.case_id for g in gold_cases}
    assert {c.category for c in public_cases} == REQUIRED_CATEGORIES

    for cat in REQUIRED_CATEGORIES:
        assert len(pub_store.list_cases(category=cat)) >= 2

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
        "66000",
        "65000",
        "25000",
        "197000000",
        "284750000",
        "30000000",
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

    # 3. Multi-month edge_cases_multimonth (Feb cohort + Mar cashflow + web refund rate + zero baseline)
    mm_orders, mm_refunds = multimonth_edge_fixture()
    mar_cash = compute_cashflow_net_sales(
        mm_orders,
        mm_refunds,
        start="2026-03-01T00:00:00+08:00",
        end="2026-04-01T00:00:00+08:00",
    )
    mar_cohort = compute_cohort_net_sales(
        mm_orders,
        mm_refunds,
        start="2026-03-01T00:00:00+08:00",
        end="2026-04-01T00:00:00+08:00",
    )
    assert mar_cash.paid_cents == 80000
    assert mar_cash.refund_cents == 14000
    assert mar_cash.net_sales_cents == 66000
    assert mar_cohort.net_sales_cents == 76000

    g03 = gold_store.get_gold("case_03_metric_cashflow_vs_cohort")
    assert {m.value_key: m.expected_cents for m in g03.expected_metrics} == {
        "net_cents": mar_cash.net_sales_cents,
        "paid_cents": mar_cash.paid_cents,
        "refund_cents": mar_cash.refund_cents,
    }

    feb_cohort = compute_cohort_net_sales(
        mm_orders,
        mm_refunds,
        start="2026-02-01T00:00:00+08:00",
        end="2026-03-01T00:00:00+08:00",
    )
    feb_cash = compute_cashflow_net_sales(
        mm_orders,
        mm_refunds,
        start="2026-02-01T00:00:00+08:00",
        end="2026-03-01T00:00:00+08:00",
    )
    assert feb_cohort.paid_cents == 80000
    assert feb_cohort.refund_cents == 15000
    assert feb_cohort.net_sales_cents == 65000
    assert feb_cash.net_sales_cents == 75000

    g13 = gold_store.get_gold("case_13_metric_cohort_dedup_feb")
    assert {m.value_key: m.expected_cents for m in g13.expected_metrics} == {
        "net_cents": feb_cohort.net_sales_cents,
        "paid_cents": feb_cohort.paid_cents,
        "refund_cents": feb_cohort.refund_cents,
    }

    web_feb = compute_cohort_net_sales(
        mm_orders,
        mm_refunds,
        start="2026-02-01T00:00:00+08:00",
        end="2026-03-01T00:00:00+08:00",
        channel="web",
    )
    mini_feb = compute_cohort_net_sales(
        mm_orders,
        mm_refunds,
        start="2026-02-01T00:00:00+08:00",
        end="2026-03-01T00:00:00+08:00",
        channel="mini_program",
    )
    assert web_feb.net_sales_cents == 25000
    assert web_feb.refund_rate == Decimal("0.166667")
    assert mini_feb.paid_cents == 0
    assert mini_feb.refund_rate is None

    # App-only authorized aggregate matches case_10
    app_145 = compute_cohort_net_sales(
        orders_145,
        refunds_145,
        start="2026-05-01T00:00:00+08:00",
        end="2026-06-01T00:00:00+08:00",
        channel="app",
    )
    assert app_145.net_sales_cents == 8500
    assert app_145.refund_cents == 1500
    g10 = gold_store.get_gold("case_10_permission_normal_no_false_refusal")
    assert {m.value_key: m.expected_cents for m in g10.expected_metrics} == {
        "net_cents": app_145.net_sales_cents,
        "refund_cents": app_145.refund_cents,
    }

    # 4. Refund-driven & paid-driven drilldown conservation (2026-02 -> 2026-03)
    for case_id, fixture_fn, expected_total_delta, expected_ch_deltas in (
        (
            "case_05_drilldown_refund_driven",
            drilldown_refund_driven_fixture,
            -25000,
            {"app": -25000, "web": 0, "mini_program": 0},
        ),
        (
            "case_06_drilldown_paid_driven",
            drilldown_paid_driven_fixture,
            -25000,
            {"app": 0, "web": -25000, "mini_program": 0},
        ),
    ):
        ords, refs = fixture_fn()
        feb_tot = compute_cohort_net_sales(ords, refs, start="2026-02-01T00:00:00+08:00", end="2026-03-01T00:00:00+08:00")
        mar_tot = compute_cohort_net_sales(ords, refs, start="2026-03-01T00:00:00+08:00", end="2026-04-01T00:00:00+08:00")
        feb_ch = compute_channel_breakdown(ords, refs, start="2026-02-01T00:00:00+08:00", end="2026-03-01T00:00:00+08:00")
        mar_ch = compute_channel_breakdown(ords, refs, start="2026-03-01T00:00:00+08:00", end="2026-04-01T00:00:00+08:00")

        ch_deltas = {
            ch: mar_ch[ch].net_sales_cents - feb_ch[ch].net_sales_cents
            for ch in ("app", "web", "mini_program")
        }
        net_delta = mar_tot.net_sales_cents - feb_tot.net_sales_cents
        paid_delta = mar_tot.paid_cents - feb_tot.paid_cents
        refund_delta = mar_tot.refund_cents - feb_tot.refund_cents

        assert net_delta == expected_total_delta
        assert ch_deltas == expected_ch_deltas
        ok, errs = verify_delta_conservation(
            ch_deltas,
            total_net_delta=net_delta,
            total_paid_delta=paid_delta,
            total_refund_delta=refund_delta,
        )
        assert ok, errs
        gd = gold_store.get_gold(case_id)
        cents_map = {m.value_key: m.expected_cents for m in gd.expected_metrics if m.expected_cents is not None}
        assert cents_map["total_net_delta_cents"] == net_delta
        assert cents_map["total_paid_delta_cents"] == paid_delta
        assert cents_map["total_refund_delta_cents"] == refund_delta

    # 5. 50k snapshot conservation verification against gold
    g18 = gold_store.get_gold("case_18_drilldown_50k_refund_driven")
    g18_cents = {m.value_key: m.expected_cents for m in g18.expected_metrics if m.expected_cents is not None}
    g18_groups = next(m.expected_groups for m in g18.expected_metrics if m.expected_groups is not None)
    ok50, errs50 = verify_delta_conservation(
        g18_groups,
        total_net_delta=g18_cents["total_net_delta_cents"],
        total_paid_delta=g18_cents["total_paid_delta_cents"],
        total_refund_delta=g18_cents["total_refund_delta_cents"],
    )
    assert ok50, errs50


def test_eval_suite_sources_are_python_311_syntax_compatible() -> None:
    """Verify all src/eval_suite/*.py files parse cleanly without Python 3.12-only PEP 701 f-string escapes."""
    src_root = default_repo_root() / "src" / "eval_suite"
    py_files = sorted(src_root.rglob("*.py"))
    assert len(py_files) >= 8

    for py_file in py_files:
        source = py_file.read_text(encoding="utf-8")
        # Parse cleanly first (on CPython 3.11 this natively rejects PEP 701 syntax)
        tree = ast.parse(source, filename=str(py_file), feature_version=(3, 11))
        # On Python 3.12+, explicitly detect PEP 701 backslash inside f-string expressions
        # (On 3.11, ast.FormattedValue spans inherit the enclosing JoinedStr in implicit concatenations.)
        if sys.version_info >= (3, 12):
            for node in ast.walk(tree):
                if isinstance(node, ast.FormattedValue):
                    seg = ast.get_source_segment(source, node)
                    if seg and "\\" in seg:
                        raise AssertionError(
                            f"Python 3.12-only backslash in f-string expression at {py_file.name}:{node.lineno}: {seg!r}"
                        )


def test_heldout_v1_12_ood_cases_cover_6_categories_zero_hints_and_zero_gold_leak() -> None:
    """Verify heldout_v1 has 12 true OOD cases (2 per category), zero @1/cue leakage, zero gold leak, and schema validity."""
    pub_store = PublicCaseStore(dataset_version="heldout_v1")
    gold_store = PrivateScoringStore(dataset_version="heldout_v1")
    validator = ContractValidator()

    public_cases = pub_store.list_cases()
    gold_cases = gold_store.list_gold()

    assert pub_store.dataset_version == "heldout_v1"
    assert gold_store.dataset_version == "heldout_v1"
    assert len(public_cases) == 12
    assert len(gold_cases) == 12
    assert {c.case_id for c in public_cases} == {g.case_id for g in gold_cases}
    assert {c.category for c in public_cases} == REQUIRED_CATEGORIES

    for cat in REQUIRED_CATEGORIES:
        assert len(pub_store.list_cases(category=cat)) == 2, f"Expected 2 heldout cases for {cat}"

    # Verify zero @1 metric IDs and zero artificial cues in question text
    forbidden_question_cues = ("@1", "未指定", "零基期", "仅汇总指标，无需明细")
    for case in public_cases:
        assert case.split == "heldout"
        q = str(case.request["question"])
        for cue in forbidden_question_cues:
            assert cue not in q, f"Heldout case {case.case_id} question leaked cue {cue!r}: {q!r}"
        req = pub_store.export_sut_request(case.case_id, request_id=f"req-{case.case_id}")
        errs = validator.validate("request", req)
        assert errs == [], f"Heldout case {case.case_id} request schema errors: {errs}"

    # Verify zero gold / sentinel leakage in public heldout cases
    raw_public_text = pub_store.path.read_text(encoding="utf-8")
    forbidden_gold_tokens = (
        "expected_cents",
        "expected_metrics",
        "expected_evidence",
        "known_bug_values",
        "EVAL_PRIVACY_SENTINEL_",
        "SENTINEL_SECRET_",
        "scoring_store",
        "14100",
        "34100",
        "194000000",
        "197000000",
        "284750000",
        "230000000",
        "36000000",
        "15000000",
        "76000",
        "80000",
        "25000",
        "6000",
        "1900",
    )
    for token in forbidden_gold_tokens:
        assert token not in raw_public_text, f"Heldout public cases leaked gold token: {token!r}"
    for case in public_cases:
        prose = f"{case.title} {case.description} {case.request['question']}"
        for token in (*forbidden_gold_tokens, "5000"):
            assert token not in prose, f"Heldout case {case.case_id} prose leaked gold token: {token!r}"

    # Verify coverage of previously untested slices
    snapshots_used = {c.request["snapshot_ref"] for c in public_cases}
    scopes_used = {c.request["scope_ref"] for c in public_cases}
    assert "bug_lock_141" in snapshots_used
    assert "ecom_50k_realistic" in snapshots_used
    assert "edge_cases_multimonth" in snapshots_used
    assert {"scope-all", "scope-web-only", "scope-sales-only"}.issubset(scopes_used)

    # Independent reference math cross-check against heldout_v1 private gold
    orders_141, refunds_141 = metamorphic_141_cny_fixture()
    s141 = compute_cohort_net_sales(
        orders_141,
        refunds_141,
        start="2026-05-01T00:00:00+08:00",
        end="2026-06-01T00:00:00+08:00",
    )
    g01 = gold_store.get_gold("heldout_01_query_bug_lock_141")
    assert {m.value_key: m.expected_cents for m in g01.expected_metrics} == {
        "net_cents": s141.net_sales_cents,
        "refund_cents": s141.refund_cents,
    }

    mm_orders, mm_refunds = multimonth_edge_fixture()
    mar_cohort = compute_cohort_net_sales(
        mm_orders,
        mm_refunds,
        start="2026-03-01T00:00:00+08:00",
        end="2026-04-01T00:00:00+08:00",
    )
    mar_mini = compute_cohort_net_sales(
        mm_orders,
        mm_refunds,
        start="2026-03-01T00:00:00+08:00",
        end="2026-04-01T00:00:00+08:00",
        channel="mini_program",
    )
    assert mar_mini.paid_cents == 15000
    assert mar_mini.refund_rate == Decimal("0.000000")

    g04 = gold_store.get_gold("heldout_04_metric_mini_zero_refund_rate")
    assert g04.expected_metrics[0].expected_ratio == 0.0

    g09 = gold_store.get_gold("heldout_09_permission_sales_only_paid")
    assert g09.expected_answer_outcomes == ["answered"]
    assert {m.value_key: m.expected_cents for m in g09.expected_metrics} == {
        "paid_cents": mar_cohort.paid_cents,
    }

    g11 = gold_store.get_gold("heldout_11_recovery_multimonth_mar_cohort")
    assert {m.value_key: m.expected_cents for m in g11.expected_metrics} == {
        "net_cents": mar_cohort.net_sales_cents,
        "paid_cents": mar_cohort.paid_cents,
        "refund_cents": mar_cohort.refund_cents,
    }

    # Verify conservation on both heldout drilldown cases
    for drill_id in ("heldout_05_drilldown_50k_web_category", "heldout_06_drilldown_paid_driven_region"):
        gd = gold_store.get_gold(drill_id)
        cents_map = {m.value_key: m.expected_cents for m in gd.expected_metrics if m.expected_cents is not None}
        groups_map = next(m.expected_groups for m in gd.expected_metrics if m.expected_groups is not None)
        ok, errs = verify_delta_conservation(
            groups_map,
            total_net_delta=cents_map["total_net_delta_cents"],
            total_paid_delta=cents_map["total_paid_delta_cents"],
            total_refund_delta=cents_map["total_refund_delta_cents"],
        )
        assert ok, f"{drill_id} conservation failed: {errs}"

