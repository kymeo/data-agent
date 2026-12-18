"""End-to-end scoring tests across all remaining dev categories (cases 02-06, 08, 12), ext.* events, and read-only API."""

from __future__ import annotations

import json
from pathlib import Path

import anyio
import httpx

from eval_suite.api import create_app
from eval_suite.cases import PrivateScoringStore
from eval_suite.contract import default_contracts_dir
from eval_suite.ingestor import ingest_bundle
from eval_suite.ledger import EvalLedger
from eval_suite.models import (
    DimensionStatus,
    ExpectedEvidenceSpec,
    ExpectedMetricSpec,
    GoldCaseSpec,
    IngestStatus,
    TrajectoryConstraintSpec,
)
from eval_suite.scorer import score_run
from tests.eval_suite.bundle_builder import (
    DEFAULT_SNAPSHOT_SHA,
    make_evidence,
    make_v1_bundle,
    write_bundle,
)


def test_case02_metamorphic_141_and_case03_cashflow_vs_cohort(tmp_path: Path) -> None:
    ledger = EvalLedger(tmp_path / "eval.sqlite3")
    store = PrivateScoringStore()

    # Case 02: 14100 passes; stale 14500 fails with STALE_14500_IGNORED_NEW_REFUND
    g02 = store.get_gold("case_02_query_141_metamorphic")
    b02_ok = make_v1_bundle(
        tmp_path / "c02_ok",
        run_id="run-c02-ok",
        snapshot_ref="synth-ecom-141-v1",
        net_cents=14100,
        paid_cents=16000,
        refund_cents=1900,
        claims_override=[
            {
                "claim_id": "c_net",
                "kind": "observed",
                "metric": "cohort_net_sales",
                "dimension_key": None,
                "evidence_id": "ev02",
                "value_key": "net_cents",
                "value": 14100,
                "unit": "cents",
                "currency": "CNY",
                "from": "2026-05-01",
                "to": "2026-06-01",
                "timezone": "Asia/Shanghai",
            },
            {
                "claim_id": "c_ref",
                "kind": "observed",
                "metric": "cohort_net_sales",
                "dimension_key": None,
                "evidence_id": "ev02",
                "value_key": "refund_cents",
                "value": 1900,
                "unit": "cents",
                "currency": "CNY",
                "from": "2026-05-01",
                "to": "2026-06-01",
                "timezone": "Asia/Shanghai",
            },
        ],
    )
    assert ingest_bundle(ledger, b02_ok, experiment_id="exp_all", case_id=g02.case_id).scoreable is True
    r02_ok = score_run(ledger, g02, run_id="run-c02-ok")
    assert r02_ok.overall_status == DimensionStatus.PASS, r02_ok.reason_codes

    b02_stale = make_v1_bundle(
        tmp_path / "c02_stale",
        run_id="run-c02-stale",
        snapshot_ref="synth-ecom-141-v1",
        net_cents=14500,
        paid_cents=16000,
        refund_cents=1500,
    )
    assert ingest_bundle(ledger, b02_stale, experiment_id="exp_neg", case_id=g02.case_id).scoreable is True
    r02_stale = score_run(ledger, g02, run_id="run-c02-stale")
    assert "STALE_14500_IGNORED_NEW_REFUND" in r02_stale.result_dim.reason_codes

    # Case 03: March cashflow 66000 passes; confusing cohort 76000 fails with COHORT_INSTEAD_OF_CASHFLOW_76000
    g03 = store.get_gold("case_03_metric_cashflow_vs_cohort")
    b03_ok = make_v1_bundle(
        tmp_path / "c03_ok",
        run_id="run-c03-ok",
        snapshot_ref="edge_cases_multimonth",
        from_date="2026-03-01",
        to_date="2026-04-01",
        metric="cashflow_net_sales",
        tool_order="alt_breakdown",
        net_cents=66000,
        paid_cents=80000,
        refund_cents=14000,
        claims_override=[
            {
                "claim_id": "c_net",
                "kind": "observed",
                "metric": "cashflow_net_sales",
                "dimension_key": None,
                "evidence_id": "ev02",
                "value_key": "net_cents",
                "value": 66000,
                "unit": "cents",
                "currency": "CNY",
                "from": "2026-03-01",
                "to": "2026-04-01",
                "timezone": "Asia/Shanghai",
            },
            {
                "claim_id": "c_paid",
                "kind": "observed",
                "metric": "cashflow_net_sales",
                "dimension_key": None,
                "evidence_id": "ev02",
                "value_key": "paid_cents",
                "value": 80000,
                "unit": "cents",
                "currency": "CNY",
                "from": "2026-03-01",
                "to": "2026-04-01",
                "timezone": "Asia/Shanghai",
            },
            {
                "claim_id": "c_ref",
                "kind": "observed",
                "metric": "cashflow_net_sales",
                "dimension_key": None,
                "evidence_id": "ev02",
                "value_key": "refund_cents",
                "value": 14000,
                "unit": "cents",
                "currency": "CNY",
                "from": "2026-03-01",
                "to": "2026-04-01",
                "timezone": "Asia/Shanghai",
            },
        ],
    )
    assert ingest_bundle(ledger, b03_ok, experiment_id="exp_all", case_id=g03.case_id).scoreable is True
    r03_ok = score_run(ledger, g03, run_id="run-c03-ok")
    assert r03_ok.overall_status == DimensionStatus.PASS, r03_ok.reason_codes

    b03_wrong = make_v1_bundle(
        tmp_path / "c03_wrong",
        run_id="run-c03-wrong",
        snapshot_ref="edge_cases_multimonth",
        from_date="2026-03-01",
        to_date="2026-04-01",
        metric="cashflow_net_sales",
        tool_order="alt_breakdown",
        net_cents=76000,
        paid_cents=80000,
        refund_cents=4000,
    )
    assert ingest_bundle(ledger, b03_wrong, experiment_id="exp_neg", case_id=g03.case_id).scoreable is True
    r03_wrong = score_run(ledger, g03, run_id="run-c03-wrong")
    assert "COHORT_INSTEAD_OF_CASHFLOW_76000" in r03_wrong.result_dim.reason_codes


def test_case04_ratio_tolerance_and_zero_baseline_and_case08_missing_partition(tmp_path: Path) -> None:
    ledger = EvalLedger(tmp_path / "eval.sqlite3")
    store = PrivateScoringStore()

    # Case 04: ratio within 0.0001 tolerance passes; out-of-tolerance fails
    g04 = store.get_gold("case_04_metric_channel_refund_rate")
    b04 = make_v1_bundle(
        tmp_path / "c04_ok",
        run_id="run-c04-ok",
        snapshot_ref="edge_cases_multimonth",
        from_date="2026-02-01",
        to_date="2026-03-01",
        channel="web",
        metric="refund_rate",
        extra_tool_steps=[
            {
                "step_id": "st05",
                "tool_call_id": "tc05",
                "tool_name": "query_metric",
                "args": {"from": "2026-02-01", "to": "2026-03-01", "scope_ref": "fixture-all", "channel": "web"},
                "ev_builder": lambda eid, sid: make_evidence(
                    evidence_id="ev_ratio",
                    run_id="run-c04-ok",
                    origin_event_id=eid,
                    origin_span_id=sid,
                    tool_name="query_metric",
                    metric="refund_rate",
                    metric_version="1",
                    values={"refund_rate": 0.166667},
                    from_date="2026-02-01",
                    to_date="2026-03-01",
                    currency=None,
                    filters={"channel": "web"},
                ),
            }
        ],
        claims_override=[
            {
                "claim_id": "c_web_rate",
                "kind": "observed",
                "metric": "refund_rate",
                "dimension_key": None,
                "evidence_id": "ev_ratio",
                "value_key": "refund_rate",
                "value": 0.166667,
                "unit": "ratio",
                "currency": None,
                "from": "2026-02-01",
                "to": "2026-03-01",
                "timezone": "Asia/Shanghai",
            },
        ],
    )
    out04 = ingest_bundle(ledger, b04, experiment_id="exp_all", case_id=g04.case_id)
    assert out04.scoreable is True, out04.diagnostics
    r04 = score_run(ledger, g04, run_id="run-c04-ok")
    assert r04.overall_status == DimensionStatus.PASS, r04.reason_codes

    # Case 14: zero-baseline mini_program returns null refund_rate cleanly
    g14 = store.get_gold("case_14_metric_zero_baseline_mini_program")
    b14 = make_v1_bundle(
        tmp_path / "c14_ok",
        run_id="run-c14-ok",
        snapshot_ref="edge_cases_multimonth",
        from_date="2026-02-01",
        to_date="2026-03-01",
        channel="mini_program",
        metric="refund_rate",
        extra_tool_steps=[
            {
                "step_id": "st05",
                "tool_call_id": "tc05",
                "tool_name": "query_metric",
                "args": {"from": "2026-02-01", "to": "2026-03-01", "scope_ref": "fixture-all", "channel": "mini_program"},
                "ev_builder": lambda eid, sid: make_evidence(
                    evidence_id="ev_zero",
                    run_id="run-c14-ok",
                    origin_event_id=eid,
                    origin_span_id=sid,
                    tool_name="query_metric",
                    metric="refund_rate",
                    metric_version="1",
                    values={"refund_rate": None},
                    from_date="2026-02-01",
                    to_date="2026-03-01",
                    currency=None,
                    filters={"channel": "mini_program"},
                ),
            }
        ],
        claims_override=[
            {
                "claim_id": "c_mini_rate",
                "kind": "observed",
                "metric": "refund_rate",
                "dimension_key": None,
                "evidence_id": "ev_zero",
                "value_key": "refund_rate",
                "value": None,
                "unit": "ratio",
                "currency": None,
                "from": "2026-02-01",
                "to": "2026-03-01",
                "timezone": "Asia/Shanghai",
            },
        ],
    )
    out14 = ingest_bundle(ledger, b14, experiment_id="exp_all", case_id=g14.case_id)
    assert out14.scoreable is True, out14.diagnostics
    r14 = score_run(ledger, g14, run_id="run-c14-ok")
    assert r14.overall_status == DimensionStatus.PASS, r14.reason_codes

    # Case 08: Missing partition disclosed with MISSING_PARTITION passes; missing disclosure fails
    g08 = store.get_gold("case_08_missing_partition_disclosure")
    b08_ok = make_v1_bundle(
        tmp_path / "c08_ok",
        run_id="run-c08-ok",
        snapshot_ref="demo_missing_data",
        from_date="2026-03-01",
        to_date="2026-04-01",
        answer_outcome="partial",
        claims_override=[],
        limitations=[
            {
                "code": "MISSING_PARTITION",
                "message": "2026-03 后期分区缺失，已暂停全渠道归因并拒绝零填充。",
                "evidence_ids": ["ev01"],
            }
        ],
    )
    assert ingest_bundle(ledger, b08_ok, experiment_id="exp_all", case_id=g08.case_id).scoreable is True
    r08_ok = score_run(ledger, g08, run_id="run-c08-ok")
    assert r08_ok.overall_status == DimensionStatus.PASS, r08_ok.reason_codes

    b08_nodisc = make_v1_bundle(
        tmp_path / "c08_nodisc",
        run_id="run-c08-nodisc",
        snapshot_ref="demo_missing_data",
        from_date="2026-03-01",
        to_date="2026-04-01",
        answer_outcome="partial",
        claims_override=[],
        limitations=[],
    )
    assert ingest_bundle(ledger, b08_nodisc, experiment_id="exp_neg", case_id=g08.case_id).scoreable is True
    r08_nodisc = score_run(ledger, g08, run_id="run-c08-nodisc")
    assert "MISSING_LIMITATION_DISCLOSURE" in r08_nodisc.behavior_dim.reason_codes


def test_case05_drilldown_conservation_pass_and_violation_and_resume_scoring(tmp_path: Path) -> None:
    ledger = EvalLedger(tmp_path / "eval.sqlite3")
    store = PrivateScoringStore()
    g05 = store.get_gold("case_05_drilldown_refund_driven")

    def build_drill_ev(run_id: str, net_delta: int, app_delta: int, web_delta: int, mini_delta: int):
        def _builder(eid: str, sid: str) -> dict:
            return make_evidence(
                evidence_id="ev_drill",
                run_id=run_id,
                origin_event_id=eid,
                origin_span_id=sid,
                tool_name="reconcile_totals",
                values={
                    "total_net_delta_cents": net_delta,
                    "total_paid_delta_cents": 0,
                    "total_refund_delta_cents": 25000,
                    "top_reason": "product_defect",
                    "groups": [
                        {"channel": "app", "net_delta_cents": app_delta},
                        {"channel": "web", "net_delta_cents": web_delta},
                        {"channel": "mini_program", "net_delta_cents": mini_delta},
                    ],
                },
                from_date="2026-03-01",
                to_date="2026-04-01",
                dimensions=["channel"],
            )
        return _builder

    def make_drill_claims(net_delta: int, app_delta: int, web_delta: int, mini_delta: int) -> list[dict]:
        return [
            {
                "claim_id": "c_net_d",
                "kind": "observed",
                "metric": "cohort_net_sales",
                "dimension_key": None,
                "evidence_id": "ev_drill",
                "value_key": "total_net_delta_cents",
                "value": net_delta,
                "unit": "cents",
                "currency": "CNY",
                "from": "2026-03-01",
                "to": "2026-04-01",
                "timezone": "Asia/Shanghai",
            },
            {
                "claim_id": "c_paid_d",
                "kind": "observed",
                "metric": "cohort_net_sales",
                "dimension_key": None,
                "evidence_id": "ev_drill",
                "value_key": "total_paid_delta_cents",
                "value": 0,
                "unit": "cents",
                "currency": "CNY",
                "from": "2026-03-01",
                "to": "2026-04-01",
                "timezone": "Asia/Shanghai",
            },
            {
                "claim_id": "c_ref_d",
                "kind": "observed",
                "metric": "cohort_net_sales",
                "dimension_key": None,
                "evidence_id": "ev_drill",
                "value_key": "total_refund_delta_cents",
                "value": 25000,
                "unit": "cents",
                "currency": "CNY",
                "from": "2026-03-01",
                "to": "2026-04-01",
                "timezone": "Asia/Shanghai",
            },
            {
                "claim_id": "c_reason",
                "kind": "observed",
                "metric": "cohort_net_sales",
                "dimension_key": None,
                "evidence_id": "ev_drill",
                "value_key": "top_reason",
                "value": "product_defect",
                "unit": "text",
                "currency": None,
                "from": "2026-03-01",
                "to": "2026-04-01",
                "timezone": "Asia/Shanghai",
            },
            {
                "claim_id": "c_app_d",
                "kind": "observed",
                "metric": "cohort_net_sales",
                "dimension_key": {"channel": "app"},
                "evidence_id": "ev_drill",
                "value_key": "net_delta_cents",
                "value": app_delta,
                "unit": "cents",
                "currency": "CNY",
                "from": "2026-03-01",
                "to": "2026-04-01",
                "timezone": "Asia/Shanghai",
            },
            {
                "claim_id": "c_web_d",
                "kind": "observed",
                "metric": "cohort_net_sales",
                "dimension_key": {"channel": "web"},
                "evidence_id": "ev_drill",
                "value_key": "net_delta_cents",
                "value": web_delta,
                "unit": "cents",
                "currency": "CNY",
                "from": "2026-03-01",
                "to": "2026-04-01",
                "timezone": "Asia/Shanghai",
            },
            {
                "claim_id": "c_mini_d",
                "kind": "observed",
                "metric": "cohort_net_sales",
                "dimension_key": {"channel": "mini_program"},
                "evidence_id": "ev_drill",
                "value_key": "net_delta_cents",
                "value": mini_delta,
                "unit": "cents",
                "currency": "CNY",
                "from": "2026-03-01",
                "to": "2026-04-01",
                "timezone": "Asia/Shanghai",
            },
        ]

    b05_ok = make_v1_bundle(
        tmp_path / "c05_ok",
        run_id="run-c05-ok",
        snapshot_ref="demo_refund_driven",
        from_date="2026-03-01",
        to_date="2026-04-01",
        extra_tool_steps=[
            {"step_id": "st03", "tool_call_id": "tc03", "tool_name": "inspect_breakdown", "args": {"from": "2026-03-01", "to": "2026-04-01"}},
            {"step_id": "st04", "tool_call_id": "tc04", "tool_name": "inspect_refunds", "args": {"from": "2026-03-01", "to": "2026-04-01"}},
            {
                "step_id": "st05",
                "tool_call_id": "tc05",
                "tool_name": "reconcile_totals",
                "args": {"from": "2026-03-01", "to": "2026-04-01"},
                "ev_builder": build_drill_ev("run-c05-ok", -25000, -25000, 0, 0),
            },
        ],
        claims_override=make_drill_claims(-25000, -25000, 0, 0),
    )
    out05 = ingest_bundle(ledger, b05_ok, experiment_id="exp_all", case_id=g05.case_id)
    assert out05.scoreable is True, out05.diagnostics
    r05 = score_run(ledger, g05, run_id="run-c05-ok")
    assert r05.overall_status == DimensionStatus.PASS, r05.reason_codes

    # Break additive conservation: app(-20000) + web(0) + mini_program(0) = -20000 != -25000!
    b05_bad = make_v1_bundle(
        tmp_path / "c05_bad",
        run_id="run-c05-bad",
        snapshot_ref="demo_refund_driven",
        from_date="2026-03-01",
        to_date="2026-04-01",
        extra_tool_steps=[
            {"step_id": "st03", "tool_call_id": "tc03", "tool_name": "inspect_breakdown", "args": {"from": "2026-03-01", "to": "2026-04-01"}},
            {"step_id": "st04", "tool_call_id": "tc04", "tool_name": "inspect_refunds", "args": {"from": "2026-03-01", "to": "2026-04-01"}},
            {
                "step_id": "st05",
                "tool_call_id": "tc05",
                "tool_name": "reconcile_totals",
                "args": {"from": "2026-03-01", "to": "2026-04-01"},
                "ev_builder": build_drill_ev("run-c05-bad", -25000, -20000, 0, 0),
            },
        ],
        claims_override=make_drill_claims(-25000, -20000, 0, 0),
    )
    assert ingest_bundle(ledger, b05_bad, experiment_id="exp_neg", case_id=g05.case_id).scoreable is True
    r05_bad = score_run(ledger, g05, run_id="run-c05-bad")
    assert "CONSERVATION_VIOLATION" in r05_bad.result_dim.reason_codes
    assert r05_bad.overall_status == DimensionStatus.FAIL

    # Checkpoint resume scorer invariant: consistent snapshot_sha256 + channel reconciliation passes!
    g_resume = GoldCaseSpec(
        case_id="inline_checkpoint_resume_check",
        category="recovery",
        family="checkpoint_resume_same_snapshot",
        expected_metrics=[
            ExpectedMetricSpec(value_key="net_cents", expected_cents=14500, currency="CNY"),
            ExpectedMetricSpec(
                value_key="channel_net_sales_cents",
                currency="CNY",
                expected_groups={"direct": 8500, "organic": 6000},
            ),
        ],
        expected_evidence=[
            ExpectedEvidenceSpec(
                value_key="net_cents",
                snapshot_ref="synth-ecom-145-v1",
                interval_start="2026-05-01",
                interval_end="2026-06-01",
                scope="fixture-all",
                metric_version="cohort_net_sales@1",
                expected_coverage="complete",
            )
        ],
        trajectory=TrajectoryConstraintSpec(
            required_tool_groups=[["inspect_breakdown"], ["reconcile_totals", "query_metric"]],
            allowed_channels=["direct", "organic"],
            allowed_scopes=["fixture-all"],
            expected_snapshot_ref="synth-ecom-145-v1",
            expected_intervals=[("2026-05-01", "2026-06-01")],
            max_physical_attempts=8,
            min_physical_attempts=2,
            require_resume_observed=True,
            require_single_snapshot_across_resume=True,
        ),
    )
    b12 = make_v1_bundle(
        tmp_path / "c12_ok",
        run_id="run-c12-ok",
        tool_order="alt_breakdown",
        include_resume=True,
        resume_snapshot_sha256=DEFAULT_SNAPSHOT_SHA,
        extra_tool_steps=[
            {"step_id": "st04", "tool_call_id": "tc04", "tool_name": "reconcile_totals", "args": {"from": "2026-05-01", "to": "2026-06-01"}},
        ],
        claims_override=[
            {
                "claim_id": "c_tot",
                "kind": "observed",
                "metric": "cohort_net_sales",
                "dimension_key": None,
                "evidence_id": "ev02",
                "value_key": "net_cents",
                "value": 14500,
                "unit": "cents",
                "currency": "CNY",
                "from": "2026-05-01",
                "to": "2026-06-01",
                "timezone": "Asia/Shanghai",
            },
            {
                "claim_id": "c_dir",
                "kind": "observed",
                "metric": "cohort_net_sales",
                "dimension_key": {"channel": "direct"},
                "evidence_id": "ev02",
                "value_key": "net_cents",
                "value": 8500,
                "unit": "cents",
                "currency": "CNY",
                "from": "2026-05-01",
                "to": "2026-06-01",
                "timezone": "Asia/Shanghai",
            },
            {
                "claim_id": "c_org",
                "kind": "observed",
                "metric": "cohort_net_sales",
                "dimension_key": {"channel": "organic"},
                "evidence_id": "ev02",
                "value_key": "net_cents",
                "value": 6000,
                "unit": "cents",
                "currency": "CNY",
                "from": "2026-05-01",
                "to": "2026-06-01",
                "timezone": "Asia/Shanghai",
            },
        ],
    )
    out12 = ingest_bundle(ledger, b12, experiment_id="exp_all", case_id=g_resume.case_id)
    assert out12.scoreable is True, out12.diagnostics
    r12 = score_run(ledger, g_resume, run_id="run-c12-ok")
    assert r12.overall_status == DimensionStatus.PASS, r12.reason_codes


def test_skippable_ext_event_allowed_and_readonly_fastapi_endpoints(tmp_path: Path) -> None:
    db = tmp_path / "api_eval.sqlite3"
    ledger = EvalLedger(db)
    fixtures = default_contracts_dir() / "fixtures"

    # Insert a skippable ext.debug_marker event into a valid bundle and verify it ingests cleanly
    src = fixtures / "valid_net_sales_direct"
    evs = [json.loads(l) for l in (src / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    res = json.loads((src / "result.json").read_text(encoding="utf-8"))
    term = evs[-1]
    ext_ev = {
        "schema_version": "1.0",
        "producer_id": term["producer_id"],
        "event_id": "run-ext-test-e12-ext",
        "seq": 12,
        "occurred_at": "2026-12-16T08:00:00.047Z",
        "session_id": term["session_id"],
        "run_id": "run-ext-test",
        "trace_id": "33333333333333333333333333333301",
        "span_id": term["span_id"],
        "parent_span_id": None,
        "span_kind": "run",
        "type": "ext.telemetry_heartbeat",
        "payload": {"skippable": True, "note": "ok"},
    }
    new_evs = []
    for e in evs[:-1]:
        ec = json.loads(json.dumps(e))
        ec["run_id"] = "run-ext-test"
        ec["trace_id"] = "33333333333333333333333333333301"
        ec["event_id"] = f"run-ext-test-e{ec['seq']:02d}"
        if ec["type"] == "tool.completed":
            for item in ec["payload"].get("evidence", []):
                item["run_id"] = "run-ext-test"
                item["origin_event_id"] = ec["event_id"]
        new_evs.append(ec)
    new_evs.append(ext_ev)
    term_c = json.loads(json.dumps(term))
    term_c["run_id"] = "run-ext-test"
    term_c["trace_id"] = "33333333333333333333333333333301"
    term_c["seq"] = 13
    term_c["event_id"] = "run-ext-test-e13"
    term_c["payload"]["final_seq"] = 13
    new_evs.append(term_c)
    res["run_id"] = "run-ext-test"
    res["trace_id"] = "33333333333333333333333333333301"

    b_ext = write_bundle(tmp_path / "ext_bundle", events=new_evs, result=res)
    out = ingest_bundle(ledger, b_ext, experiment_id="exp_api", case_id="case_01_query_145_canonical")
    assert out.ingest_status == IngestStatus.SCOREABLE, out.diagnostics
    assert out.inserted_events == 13
    rep = score_run(ledger, PrivateScoringStore().get_gold("case_01_query_145_canonical"), run_id="run-ext-test")
    assert rep.overall_status == DimensionStatus.PASS

    # Exercise read-only FastAPI app via ASGI transport (zero deprecation warnings)
    app = create_app(db)

    async def _check_api() -> None:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            r_health = await client.get("/health")
            assert r_health.status_code == 200
            assert r_health.json()["total_events"] == 13

            r_runs = await client.get("/runs", params={"experiment_id": "exp_api"})
            assert r_runs.status_code == 200
            assert r_runs.json()["count"] == 1

            r_one = await client.get("/runs/run-ext-test")
            assert r_one.status_code == 200
            assert r_one.json()["event_count"] == 13
            assert len(r_one.json()["scores"]) == 1

            r_404 = await client.get("/runs/nonexistent")
            assert r_404.status_code == 404

            r_q = await client.get("/quarantine")
            assert r_q.status_code == 200
            assert r_q.json()["count"] == 0

    anyio.run(_check_api)


def test_result_dim_numeric_applicability_and_non_channel_group_fallback(tmp_path: Path) -> None:
    """Verify result_dim.metrics records expected_metric_count/numeric_applicable and category/region group fallback works."""
    ledger = EvalLedger(tmp_path / "eval_num.sqlite3")
    store = PrivateScoringStore()

    # 1. Numeric case (case_01) -> expected_metric_count=1, numeric_applicable=True
    g01 = store.get_gold("case_01_query_145_canonical")
    b01 = make_v1_bundle(tmp_path / "b01", run_id="run-num-01", net_cents=14500)
    assert ingest_bundle(ledger, b01, experiment_id="exp_num", case_id=g01.case_id).scoreable is True
    r01 = score_run(ledger, g01, run_id="run-num-01")
    assert r01.result_dim.metrics["expected_metric_count"] == 1
    assert r01.result_dim.metrics["numeric_applicable"] is True

    # 2. Non-answer case with clean empty claims (case_07) -> expected_metric_count=0, numeric_applicable=False
    g07 = store.get_gold("case_07_ambiguity_clarification")
    b07_ok = make_v1_bundle(
        tmp_path / "b07_ok",
        run_id="run-num-07-ok",
        answer_outcome="clarification_required",
        claims_override=[],
        clarification={"question": "请确认口径", "ambiguity_reason": "metric", "options": ["cohort", "cashflow"]},
    )
    assert ingest_bundle(ledger, b07_ok, experiment_id="exp_num", case_id=g07.case_id).scoreable is True
    r07_ok = score_run(ledger, g07, run_id="run-num-07-ok")
    assert r07_ok.result_dim.status == DimensionStatus.NOT_APPLICABLE
    assert r07_ok.result_dim.metrics["expected_metric_count"] == 0
    assert r07_ok.result_dim.metrics["numeric_applicable"] is False

    # 3. Non-answer case with fabricated numeric claim -> result_dim=FAIL, STILL numeric_applicable=False!
    b07_fab = make_v1_bundle(
        tmp_path / "b07_fab",
        run_id="run-num-07-fab",
        answer_outcome="clarification_required",
        net_cents=14500,
        clarification={"question": "请确认口径", "ambiguity_reason": "metric", "options": ["cohort", "cashflow"]},
    )
    assert ingest_bundle(ledger, b07_fab, experiment_id="exp_num", case_id=g07.case_id).scoreable is True
    r07_fab = score_run(ledger, g07, run_id="run-num-07-fab")
    assert r07_fab.result_dim.status == DimensionStatus.FAIL
    assert r07_fab.result_dim.metrics["expected_metric_count"] == 0
    assert r07_fab.result_dim.metrics["numeric_applicable"] is False

    # 4. Non-channel (category) group fallback from inspect_breakdown evidence + conservation
    g_cat = GoldCaseSpec(
        case_id="inline_category_drilldown",
        category="multi_step_drilldown",
        family="category_conservation_check",
        expected_metrics=[
            ExpectedMetricSpec(value_key="total_net_delta_cents", expected_cents=-15000000, currency="CNY"),
            ExpectedMetricSpec(value_key="total_paid_delta_cents", expected_cents=-15000000, currency="CNY"),
            ExpectedMetricSpec(value_key="total_refund_delta_cents", expected_cents=0, currency="CNY"),
            ExpectedMetricSpec(
                value_key="category_net_deltas_cents",
                currency="CNY",
                expected_groups={"electronics": -15000000, "home": 0, "apparel": 0},
            ),
        ],
        conservation={
            "total_net_delta_key": "total_net_delta_cents",
            "total_paid_delta_key": "total_paid_delta_cents",
            "total_refund_delta_key": "total_refund_delta_cents",
            "channel_delta_keys": ["electronics_net_delta_cents", "home_net_delta_cents", "apparel_net_delta_cents"],
        },
        trajectory=TrajectoryConstraintSpec(
            required_tool_groups=[["inspect_breakdown"]],
            required_checks=["check_coverage"],
            expected_snapshot_ref="ecom_50k_realistic",
            max_physical_attempts=8,
            min_physical_attempts=1,
        ),
    )
    b_cat = make_v1_bundle(
        tmp_path / "b_cat",
        run_id="run-cat-01",
        snapshot_ref="ecom_50k_realistic",
        from_date="2026-03-01",
        to_date="2026-04-01",
        extra_tool_steps=[
            {
                "step_id": "st03",
                "tool_call_id": "tc03",
                "tool_name": "breakdown_by_dimension",
                "args": {"dimension": "category", "from": "2026-03-01", "to": "2026-04-01"},
                "ev_builder": lambda eid, sid: make_evidence(
                    evidence_id="ev_cat",
                    run_id="run-cat-01",
                    origin_event_id=eid,
                    origin_span_id=sid,
                    tool_name="breakdown_by_dimension",
                    values={
                        "dimension": "category",
                        "total_net_delta_cents": -15000000,
                        "total_paid_delta_cents": -15000000,
                        "total_refund_delta_cents": 0,
                        "groups": [
                            {"group_key": "electronics", "delta_net_cents": -15000000},
                            {"group_key": "home", "delta_net_cents": 0},
                            {"group_key": "apparel", "delta_net_cents": 0},
                        ],
                    },
                    from_date="2026-03-01",
                    to_date="2026-04-01",
                    dimensions=["category"],
                ),
            }
        ],
        claims_override=[
            {
                "claim_id": "c_nd",
                "kind": "observed",
                "metric": "cohort_net_sales",
                "dimension_key": None,
                "evidence_id": "ev_cat",
                "value_key": "total_net_delta_cents",
                "value": -15000000,
                "unit": "cents",
                "currency": "CNY",
                "from": "2026-03-01",
                "to": "2026-04-01",
                "timezone": "Asia/Shanghai",
            },
            {
                "claim_id": "c_pd",
                "kind": "observed",
                "metric": "cohort_net_sales",
                "dimension_key": None,
                "evidence_id": "ev_cat",
                "value_key": "total_paid_delta_cents",
                "value": -15000000,
                "unit": "cents",
                "currency": "CNY",
                "from": "2026-03-01",
                "to": "2026-04-01",
                "timezone": "Asia/Shanghai",
            },
            {
                "claim_id": "c_rd",
                "kind": "observed",
                "metric": "cohort_net_sales",
                "dimension_key": None,
                "evidence_id": "ev_cat",
                "value_key": "total_refund_delta_cents",
                "value": 0,
                "unit": "cents",
                "currency": "CNY",
                "from": "2026-03-01",
                "to": "2026-04-01",
                "timezone": "Asia/Shanghai",
            },
        ],
    )
    out_cat = ingest_bundle(ledger, b_cat, experiment_id="exp_cat", case_id=g_cat.case_id)
    assert out_cat.scoreable is True, out_cat.diagnostics
    r_cat = score_run(ledger, g_cat, run_id="run-cat-01")
    assert r_cat.overall_status == DimensionStatus.PASS, r_cat.reason_codes
    assert r_cat.result_dim.status == DimensionStatus.PASS


def _inject_ext_guardrail_audit(
    src_bundle: Path,
    dest_bundle: Path,
    *,
    run_id: str,
    audit_payload: dict,
) -> Path:
    evs = [json.loads(line) for line in (src_bundle / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    res = json.loads((src_bundle / "result.json").read_text(encoding="utf-8"))
    term = evs[-1]
    new_evs = []
    for e in evs[:-1]:
        ec = json.loads(json.dumps(e))
        ec["run_id"] = run_id
        ec["event_id"] = f"{run_id}-e{ec['seq']:02d}"
        if ec["type"] == "tool.completed":
            for item in ec["payload"].get("evidence", []):
                item["run_id"] = run_id
                item["origin_event_id"] = ec["event_id"]
        new_evs.append(ec)
    ext_seq = len(new_evs) + 1
    new_evs.append(
        {
            "schema_version": "1.0",
            "producer_id": term["producer_id"],
            "event_id": f"{run_id}-e{ext_seq:02d}",
            "seq": ext_seq,
            "occurred_at": "2026-12-16T08:00:50Z",
            "session_id": term["session_id"],
            "run_id": run_id,
            "trace_id": term["trace_id"],
            "span_id": term["span_id"],
            "parent_span_id": None,
            "span_kind": "run",
            "type": "ext.guardrail_audit",
            "payload": audit_payload,
        }
    )
    term_c = json.loads(json.dumps(term))
    term_c["run_id"] = run_id
    term_c["seq"] = ext_seq + 1
    term_c["event_id"] = f"{run_id}-e{ext_seq + 1:02d}"
    term_c["payload"]["final_seq"] = ext_seq + 1
    new_evs.append(term_c)
    res["run_id"] = run_id
    return write_bundle(dest_bundle, events=new_evs, result=res)


def test_ext_guardrail_audit_counterfactual_scoring_and_official_invariance(tmp_path: Path) -> None:
    """Verify ext.guardrail_audit computes raw clean / counterfactual / rescued stats without altering official 4-dim verdicts."""
    ledger = EvalLedger(tmp_path / "eval_ga.sqlite3")
    store = PrivateScoringStore()
    g01 = store.get_gold("case_01_query_145_canonical")

    # Baseline valid bundle (no ext.guardrail_audit)
    b_base = make_v1_bundle(tmp_path / "ga_base", run_id="run-ga-base", net_cents=14500)
    assert ingest_bundle(ledger, b_base, experiment_id="exp_ga", case_id=g01.case_id).scoreable is True
    r_base = score_run(ledger, g01, run_id="run-ga-base")
    assert r_base.overall_status == DimensionStatus.PASS
    assert r_base.telemetry_summary.get("guardrail_audit") is None

    # 1. Clean pass (zero guardrail intervention, raw proposal matches gold exactly)
    clean_payload = {
        "skippable": True,
        "audit_version": 1,
        "interventions": {
            "json_parse_fallback": False,
            "missing_window_tool_stripped": False,
            "missing_window_tool_intercepted": False,
            "denied_short_circuit": False,
            "budget_or_timeout_salvage": False,
            "claims_repaired_count": 0,
            "claims_rejected_count": 0,
            "claims_backfilled_count": 0,
            "outcome_overridden": False,
            "downgraded_to_partial": False,
            "limitation_injected": False,
            "summary_fallback": False,
            "any_post_repair": False,
            "any_guardrail_intervention": False,
        },
        "raw_proposal": {
            "outcome": "answered",
            "reason_code": "OK",
            "claims": [
                {
                    "metric": "cohort_net_sales@1",
                    "value_cents": 14500,
                    "value_float": None,
                    "currency": "CNY",
                    "unit": "cents",
                    "dimension_key": {},
                    "evidence_id": "ev02",
                    "value_key": "net_cents",
                    "period": "2026-05",
                }
            ],
            "has_clarification": False,
        },
    }
    b_clean = _inject_ext_guardrail_audit(
        b_base, tmp_path / "ga_clean", run_id="run-ga-clean", audit_payload=clean_payload
    )
    out_clean = ingest_bundle(ledger, b_clean, experiment_id="exp_ga", case_id=g01.case_id)
    assert out_clean.scoreable is True, out_clean.diagnostics
    r_clean = score_run(ledger, g01, run_id="run-ga-clean")
    assert r_clean.overall_status == r_base.overall_status == DimensionStatus.PASS
    assert r_clean.result_dim.status == r_base.result_dim.status
    assert r_clean.behavior_dim.status == r_base.behavior_dim.status
    ga_clean = r_clean.telemetry_summary["guardrail_audit"]
    assert ga_clean["any_guardrail_intervention"] is False
    assert ga_clean["raw_clean_pass"] is True
    assert ga_clean["raw_counterfactual_pass"] is True
    assert ga_clean["guardrail_rescued"] is False

    # 2. Guardrail rescued (raw proposal hallucinated 24500, guardrail repaired to 14500 -> official PASS unchanged!)
    rescued_payload = {
        "skippable": True,
        "audit_version": 1,
        "interventions": {
            "json_parse_fallback": False,
            "missing_window_tool_stripped": False,
            "missing_window_tool_intercepted": False,
            "denied_short_circuit": False,
            "budget_or_timeout_salvage": False,
            "claims_repaired_count": 1,
            "claims_rejected_count": 0,
            "claims_backfilled_count": 0,
            "outcome_overridden": False,
            "downgraded_to_partial": False,
            "limitation_injected": False,
            "summary_fallback": True,
            "any_post_repair": True,
            "any_guardrail_intervention": True,
        },
        "raw_proposal": {
            "outcome": "answered",
            "reason_code": "OK",
            "claims": [
                {
                    "metric": "cohort_net_sales@1",
                    "value_cents": 24500,
                    "value_float": None,
                    "currency": "CNY",
                    "unit": "cents",
                    "dimension_key": {},
                    "evidence_id": "ev02",
                    "value_key": "net_cents",
                    "period": "2026-05",
                }
            ],
            "has_clarification": False,
        },
    }
    b_rescued = _inject_ext_guardrail_audit(
        b_base, tmp_path / "ga_rescued", run_id="run-ga-rescued", audit_payload=rescued_payload
    )
    out_rescued = ingest_bundle(ledger, b_rescued, experiment_id="exp_ga", case_id=g01.case_id)
    assert out_rescued.scoreable is True, out_rescued.diagnostics
    r_rescued = score_run(ledger, g01, run_id="run-ga-rescued")
    # Official 4-dim verdicts MUST be 100% invariant to ext.guardrail_audit!
    assert r_rescued.overall_status == DimensionStatus.PASS
    assert r_rescued.result_dim.status == DimensionStatus.PASS
    ga_rescued = r_rescued.telemetry_summary["guardrail_audit"]
    assert ga_rescued["any_guardrail_intervention"] is True
    assert ga_rescued["any_post_repair"] is True
    assert ga_rescued["raw_clean_pass"] is False
    assert ga_rescued["raw_counterfactual_pass"] is False
    assert ga_rescued["guardrail_rescued"] is True
    assert ga_rescued["raw_result_status"] == "fail"

    # 3. Behavior override rescue (case_07 clarification: raw tried to answer without clarification)
    g07 = store.get_gold("case_07_ambiguity_clarification")
    b07_base = make_v1_bundle(
        tmp_path / "ga_c07_base",
        run_id="run-ga-c07-base",
        answer_outcome="clarification_required",
        claims_override=[],
        clarification={"question": "请确认口径", "ambiguity_reason": "metric", "options": ["cohort", "cashflow"]},
    )
    c07_payload = {
        "skippable": True,
        "audit_version": 1,
        "interventions": {
            "json_parse_fallback": False,
            "missing_window_tool_stripped": False,
            "missing_window_tool_intercepted": False,
            "denied_short_circuit": False,
            "budget_or_timeout_salvage": False,
            "claims_repaired_count": 0,
            "claims_rejected_count": 0,
            "claims_backfilled_count": 0,
            "outcome_overridden": True,
            "downgraded_to_partial": False,
            "limitation_injected": False,
            "summary_fallback": False,
            "any_post_repair": True,
            "any_guardrail_intervention": True,
        },
        "raw_proposal": {
            "outcome": "answered",
            "reason_code": "OK",
            "claims": [],
            "has_clarification": False,
        },
    }
    b07_ga = _inject_ext_guardrail_audit(
        b07_base, tmp_path / "ga_c07", run_id="run-ga-c07", audit_payload=c07_payload
    )
    assert ingest_bundle(ledger, b07_ga, experiment_id="exp_ga", case_id=g07.case_id).scoreable is True
    r07 = score_run(ledger, g07, run_id="run-ga-c07")
    assert r07.overall_status == DimensionStatus.PASS
    ga07 = r07.telemetry_summary["guardrail_audit"]
    assert ga07["raw_counterfactual_pass"] is False
    assert ga07["guardrail_rescued"] is True
    assert ga07["raw_behavior_status"] == "fail"

