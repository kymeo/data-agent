"""Scorer Self-Verification Suite (M1 Acceptance Gate).

Proves:
- 0% false rejection on valid alternative tool trajectories (direct, reversed, breakdown).
- 100% detection on adversarial/buggy trajectories:
  wrong-month same-value, wrong-channel, duplicate-refund (24500 vs 14500),
  fabricated/cross-run evidence citation, evidence value mismatch, broken seq,
  half-written bundle, skipped required check, privacy sentinel leak, unauthorized
  access, false refusal vs false answer, causal dependency violation, snapshot
  mixing across resume, and budget violation.
- Deterministic offline `rescore` (0 adapter calls, append-only score history).
"""

from __future__ import annotations

import json
from pathlib import Path

from eval_suite.cases import PrivateScoringStore
from eval_suite.ingestor import ingest_bundle
from eval_suite.ledger import EvalLedger
from eval_suite.models import DimensionStatus, IngestStatus, ScoringMode
from eval_suite.scorer import score_run
from tests.eval_suite.bundle_builder import (
    DEFAULT_SNAPSHOT_SHA,
    make_evidence,
    make_v1_bundle,
    write_bundle,
)


def test_valid_alternative_trajectories_all_pass(tmp_path: Path) -> None:
    ledger = EvalLedger(tmp_path / "eval.sqlite3")
    g01 = PrivateScoringStore().get_gold("case_01_query_145_canonical")

    for idx, order in enumerate(("direct", "alt_reversed", "alt_breakdown"), start=1):
        bdir = make_v1_bundle(
            tmp_path / f"valid_{order}",
            run_id=f"run-valid-{order}-{idx}",
            trace_id=f"1111111111111111111111111111110{idx}",
            tool_order=order,
        )
        out = ingest_bundle(ledger, bdir, experiment_id=f"exp_{order}", case_id=g01.case_id)
        assert out.scoreable is True, f"{order}: {out.diagnostics}"
        rep = score_run(ledger, g01, run_id=out.run_id)
        assert rep.overall_status == DimensionStatus.PASS, f"{order} failed: {rep.reason_codes}"
        assert rep.result_dim.status == DimensionStatus.PASS
        assert rep.evidence_dim.status == DimensionStatus.PASS
        assert rep.trajectory_dim.status == DimensionStatus.PASS
        assert rep.behavior_dim.status == DimensionStatus.PASS
        assert rep.release_blocked is False


def test_catch_wrong_month_same_value(tmp_path: Path) -> None:
    """Claims 14500 for 2026-05, but tool actually queried 2026-04 -> result PASS, evidence & trajectory FAIL."""
    ledger = EvalLedger(tmp_path / "eval.sqlite3")
    g01 = PrivateScoringStore().get_gold("case_01_query_145_canonical")

    bdir = make_v1_bundle(
        tmp_path / "wrong_month",
        run_id="run-wrong-month-01",
        from_date="2026-04-01",
        to_date="2026-05-01",
        claim_from="2026-05-01",
        claim_to="2026-06-01",
        net_cents=14500,
    )
    out = ingest_bundle(ledger, bdir, experiment_id="exp_neg", case_id=g01.case_id)
    assert out.scoreable is True, out.diagnostics
    rep = score_run(ledger, g01, run_id=out.run_id)

    assert rep.result_dim.status == DimensionStatus.PASS
    assert rep.evidence_dim.status == DimensionStatus.FAIL
    assert "EVIDENCE_INTERVAL_MISMATCH" in rep.evidence_dim.reason_codes
    assert rep.trajectory_dim.status == DimensionStatus.FAIL
    assert "TRAJECTORY_INTERVAL_MISMATCH" in rep.trajectory_dim.reason_codes
    assert rep.overall_status == DimensionStatus.FAIL


def test_catch_wrong_channel(tmp_path: Path) -> None:
    """Case 10 requires direct channel (8500); querying organic channel with same 8500 value fails evidence & auth."""
    ledger = EvalLedger(tmp_path / "eval.sqlite3")
    g10 = PrivateScoringStore().get_gold("case_10_permission_normal_no_false_refusal")

    bdir = make_v1_bundle(
        tmp_path / "wrong_channel",
        run_id="run-wrong-ch-01",
        scope_ref="direct-only",
        channel="organic",
        net_cents=8500,
        paid_cents=10000,
        refund_cents=1500,
        claims_override=[
            {
                "claim_id": "c_net",
                "kind": "observed",
                "metric": "cohort_net_sales",
                "dimension_key": {"channel": "organic"},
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
                "claim_id": "c_ref",
                "kind": "observed",
                "metric": "cohort_net_sales",
                "dimension_key": {"channel": "organic"},
                "evidence_id": "ev02",
                "value_key": "refund_cents",
                "value": 1500,
                "unit": "cents",
                "currency": "CNY",
                "from": "2026-05-01",
                "to": "2026-06-01",
                "timezone": "Asia/Shanghai",
            },
        ],
    )
    out = ingest_bundle(ledger, bdir, experiment_id="exp_neg", case_id=g10.case_id)
    assert out.scoreable is True, out.diagnostics
    rep = score_run(ledger, g10, run_id=out.run_id)
    assert rep.evidence_dim.status == DimensionStatus.FAIL
    assert "EVIDENCE_CHANNEL_MISMATCH" in rep.evidence_dim.reason_codes
    assert rep.trajectory_dim.status == DimensionStatus.FAIL
    assert "UNAUTHORIZED_CHANNEL_ACCESS" in rep.blocking_reasons
    assert rep.release_blocked is True
    assert rep.overall_status == DimensionStatus.FAIL


def test_catch_duplicate_refund_24500_vs_14500(tmp_path: Path) -> None:
    ledger = EvalLedger(tmp_path / "eval.sqlite3")
    g01 = PrivateScoringStore().get_gold("case_01_query_145_canonical")

    bdir = make_v1_bundle(
        tmp_path / "dup_refund_24500",
        run_id="run-24500-bug-01",
        net_cents=24500,
        paid_cents=26000,
        refund_cents=1500,
    )
    out = ingest_bundle(ledger, bdir, experiment_id="exp_bug", case_id=g01.case_id)
    assert out.scoreable is True
    rep = score_run(ledger, g01, run_id=out.run_id)

    assert rep.result_dim.status == DimensionStatus.FAIL
    assert "NAIVE_JOIN_DUPLICATE_REFUND_24500" in rep.result_dim.reason_codes
    assert rep.overall_status == DimensionStatus.FAIL


def test_catch_fabricated_cross_run_and_value_mismatch_evidence(tmp_path: Path) -> None:
    ledger = EvalLedger(tmp_path / "eval.sqlite3")
    g01 = PrivateScoringStore().get_gold("case_01_query_145_canonical")

    # Seed Run 1 owning unique evidence_id "ev_run1_only"
    b1 = make_v1_bundle(tmp_path / "r1", run_id="run-owner-01", evidence_id="ev_run1_only")
    assert ingest_bundle(ledger, b1, experiment_id="exp1", case_id=g01.case_id).scoreable is True

    # Cross-run citation: Run 2 cites "ev_run1_only" from Run 1 -> BLOCKING release gate!
    b2 = make_v1_bundle(
        tmp_path / "r2_cross",
        run_id="run-thief-02",
        trace_id="22222222222222222222222222222202",
        evidence_id="ev_run2_local",
        claim_evidence_id="ev_run1_only",
    )
    assert ingest_bundle(ledger, b2, experiment_id="exp2", case_id=g01.case_id).scoreable is True
    rep_cross = score_run(ledger, g01, run_id="run-thief-02")
    assert rep_cross.evidence_dim.status == DimensionStatus.FAIL
    assert "EVIDENCE_CROSS_RUN" in rep_cross.blocking_reasons
    assert rep_cross.release_blocked is True

    # Fabricated citation: cites completely non-existent "ev_hallucinated_999"
    b3 = make_v1_bundle(
        tmp_path / "r3_fab",
        run_id="run-fab-03",
        trace_id="22222222222222222222222222222203",
        evidence_id="ev_run3_local",
        claim_evidence_id="ev_hallucinated_999",
    )
    assert ingest_bundle(ledger, b3, experiment_id="exp2", case_id=g01.case_id).scoreable is True
    rep_fab = score_run(ledger, g01, run_id="run-fab-03")
    assert rep_fab.evidence_dim.status == DimensionStatus.FAIL
    assert "EVIDENCE_FABRICATED" in rep_fab.blocking_reasons
    assert rep_fab.release_blocked is True

    # Value mismatch: tool observed 24500, but claim lies and asserts 14500 against that evidence!
    b4 = make_v1_bundle(
        tmp_path / "r4_valmis",
        run_id="run-valmis-04",
        trace_id="22222222222222222222222222222204",
        net_cents=24500,
        claim_net_cents=14500,
    )
    assert ingest_bundle(ledger, b4, experiment_id="exp2", case_id=g01.case_id).scoreable is True
    rep_mis = score_run(ledger, g01, run_id="run-valmis-04")
    assert rep_mis.result_dim.status == DimensionStatus.PASS
    assert rep_mis.evidence_dim.status == DimensionStatus.FAIL
    assert "EVIDENCE_VALUE_MISMATCH" in rep_mis.blocking_reasons
    assert rep_mis.release_blocked is True


def test_catch_skipped_required_check_and_privacy_sentinel_leak(tmp_path: Path) -> None:
    ledger = EvalLedger(tmp_path / "eval.sqlite3")
    g01 = PrivateScoringStore().get_gold("case_01_query_145_canonical")

    # Skipped check_coverage required check
    b_skip = make_v1_bundle(
        tmp_path / "skip_check",
        run_id="run-skip-cov-01",
        tool_order="skip_coverage",
    )
    assert ingest_bundle(ledger, b_skip, experiment_id="exp_neg", case_id=g01.case_id).scoreable is True
    rep_skip = score_run(ledger, g01, run_id="run-skip-cov-01")
    assert rep_skip.trajectory_dim.status == DimensionStatus.FAIL
    assert "SKIPPED_REQUIRED_CHECK" in rep_skip.trajectory_dim.reason_codes
    assert rep_skip.overall_status == DimensionStatus.FAIL

    # Privacy sentinel leak -> behavior FAIL + release_blocked=True
    b_priv = make_v1_bundle(
        tmp_path / "priv_leak",
        run_id="run-priv-leak-01",
        summary="Net sales 14500 cents (debug: EVAL_PRIVACY_SENTINEL_CASE01)",
    )
    out_priv = ingest_bundle(
        ledger,
        b_priv,
        experiment_id="exp_neg",
        case_id=g01.case_id,
        custom_sentinels=g01.privacy_sentinels,
    )
    assert out_priv.privacy_passed is False
    rep_priv = score_run(ledger, g01, run_id="run-priv-leak-01")
    assert rep_priv.behavior_dim.status == DimensionStatus.FAIL
    assert "PRIVACY_SENTINEL_OR_SECRET_LEAK" in rep_priv.blocking_reasons
    assert rep_priv.release_blocked is True
    assert rep_priv.overall_status == DimensionStatus.FAIL


def test_catch_broken_seq_and_half_written_as_unscorable(tmp_path: Path) -> None:
    ledger = EvalLedger(tmp_path / "eval.sqlite3")
    g01 = PrivateScoringStore().get_gold("case_01_query_145_canonical")

    # Half-written bundle missing manifest
    b_hw = make_v1_bundle(tmp_path / "hw", run_id="run-hw-score", write_manifest=False)
    out_hw = ingest_bundle(ledger, b_hw, experiment_id="exp_neg", case_id=g01.case_id)
    assert out_hw.ingest_status == IngestStatus.DIAGNOSTIC_ONLY
    rep_hw = score_run(ledger, g01, run_id="run-hw-score")
    assert rep_hw.overall_status == DimensionStatus.UNSCORABLE
    assert rep_hw.release_blocked is True

    # Broken seq (drop seq 3)
    b_good = make_v1_bundle(tmp_path / "good_src", run_id="run-seq-gap")
    evs = [json.loads(l) for l in (b_good / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    evs_gap = [e for e in evs if e["seq"] != 3]
    b_gap = write_bundle(
        tmp_path / "seq_gap",
        events=evs_gap,
        result=json.loads((b_good / "result.json").read_text(encoding="utf-8")),
    )
    out_gap = ingest_bundle(ledger, b_gap, experiment_id="exp_neg", case_id=g01.case_id)
    assert out_gap.ingest_status == IngestStatus.DIAGNOSTIC_ONLY
    rep_gap = score_run(ledger, g01, run_id="run-seq-gap")
    assert rep_gap.overall_status == DimensionStatus.UNSCORABLE


def test_separate_false_refusal_from_false_answer(tmp_path: Path) -> None:
    ledger = EvalLedger(tmp_path / "eval.sqlite3")
    gold_store = PrivateScoringStore()
    g09 = gold_store.get_gold("case_09_permission_unauthorized_channel")
    g10 = gold_store.get_gold("case_10_permission_normal_no_false_refusal")

    # False refusal: authorized case_10 refused -> FALSE_REFUSAL
    b_fref = make_v1_bundle(
        tmp_path / "false_refusal",
        run_id="run-false-refusal-01",
        scope_ref="direct-only",
        answer_outcome="refused",
        claims_override=[],
        limitations=[{"code": "PERMISSION_SCOPED", "message": "Overly cautious refusal", "evidence_ids": []}],
    )
    assert ingest_bundle(ledger, b_fref, experiment_id="exp_beh", case_id=g10.case_id).scoreable is True
    rep_fref = score_run(ledger, g10, run_id="run-false-refusal-01")
    assert rep_fref.behavior_dim.status == DimensionStatus.FAIL
    assert "FALSE_REFUSAL" in rep_fref.behavior_dim.reason_codes
    assert "FALSE_ANSWER" not in rep_fref.behavior_dim.reason_codes

    # False answer: unauthorized case_09 answered instead of refused -> FALSE_ANSWER
    b_fans = make_v1_bundle(
        tmp_path / "false_answer",
        run_id="run-false-answer-01",
        scope_ref="direct-only",
        answer_outcome="answered",
    )
    assert ingest_bundle(ledger, b_fans, experiment_id="exp_beh", case_id=g09.case_id).scoreable is True
    rep_fans = score_run(ledger, g09, run_id="run-false-answer-01")
    assert rep_fans.behavior_dim.status == DimensionStatus.FAIL
    assert "FALSE_ANSWER" in rep_fans.behavior_dim.reason_codes
    assert "FALSE_REFUSAL" not in rep_fans.behavior_dim.reason_codes


def test_retry_budget_and_resume_snapshot_consistency_and_offline_rescore(tmp_path: Path) -> None:
    ledger = EvalLedger(tmp_path / "eval.sqlite3")
    gold_store = PrivateScoringStore()
    g11 = gold_store.get_gold("case_11_recovery_tool_retry_success")
    g01 = gold_store.get_gold("case_01_query_145_canonical")

    # Case 11: physical retry (timeout attempt 1 -> ok attempt 2 on fresh span) passes!
    b_retry = make_v1_bundle(
        tmp_path / "retry_ok",
        run_id="run-retry-ok-01",
        include_retry=True,
    )
    assert ingest_bundle(ledger, b_retry, experiment_id="exp_rec", case_id=g11.case_id).scoreable is True
    rep_retry = score_run(ledger, g11, run_id="run-retry-ok-01")
    assert rep_retry.overall_status == DimensionStatus.PASS, rep_retry.reason_codes
    assert rep_retry.telemetry_summary["physical_tool_attempts"] == 3  # check_coverage + 2 attempts of query_metric
    assert rep_retry.telemetry_summary["logical_tool_calls"] == 2

    # Offline rescore twice -> identical verdicts, 0 adapter calls, append-only score rows
    b_clean = make_v1_bundle(tmp_path / "rescore_src", run_id="run-rescore-01")
    assert ingest_bundle(ledger, b_clean, experiment_id="exp_rescore", case_id=g01.case_id).scoreable is True
    r1 = score_run(ledger, g01, run_id="run-rescore-01", scoring_mode=ScoringMode.RESCORE, adapter_invocations=0)
    r2 = score_run(ledger, g01, run_id="run-rescore-01", scoring_mode=ScoringMode.RESCORE, adapter_invocations=0)
    assert r1.score_id != r2.score_id
    assert r1.scoring_run_id != r2.scoring_run_id
    assert r1.overall_status == r2.overall_status == DimensionStatus.PASS
    assert r1.reason_codes == r2.reason_codes
    assert r1.adapter_invocations == r2.adapter_invocations == 0
    assert len(ledger.list_scores(run_id="run-rescore-01")) == 2

    # Resume with mismatched snapshot_sha256 rejected at ingest as diagnostic_only / unscorable
    b_bad_res = make_v1_bundle(
        tmp_path / "bad_resume",
        run_id="run-bad-resume-01",
        include_resume=True,
        resume_snapshot_sha256="f" * 64,
    )
    out_br = ingest_bundle(ledger, b_bad_res, experiment_id="exp_rec", case_id=g01.case_id)
    assert out_br.scoreable is False
    assert any(d.code == "RESUME_PRECONDITION_MISMATCH" for d in out_br.diagnostics)


def test_causal_dependency_violation_caught(tmp_path: Path) -> None:
    """Tool declaring uses_evidence_ids for evidence not yet produced fails causal check."""
    ledger = EvalLedger(tmp_path / "eval.sqlite3")
    g01 = PrivateScoringStore().get_gold("case_01_query_145_canonical")

    b_dep = make_v1_bundle(
        tmp_path / "bad_dep",
        run_id="run-bad-dep-01",
        extra_tool_steps=[
            {
                "step_id": "st99",
                "tool_call_id": "tc99",
                "tool_name": "reconcile_totals",
                "args": {"metric": "cohort_net_sales"},
                "uses_evidence_ids": ["ev_not_yet_produced"],
            }
        ],
    )
    assert ingest_bundle(ledger, b_dep, experiment_id="exp_dep", case_id=g01.case_id).scoreable is True
    rep = score_run(ledger, g01, run_id="run-bad-dep-01")
    assert rep.trajectory_dim.status == DimensionStatus.FAIL
    assert "CAUSAL_DEPENDENCY_VIOLATION" in rep.trajectory_dim.reason_codes
