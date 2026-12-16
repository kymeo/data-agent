"""Tests verifying Agent Eval against ALL frozen Contract v1.0 vectors and fixture bundles."""

from __future__ import annotations

import json
from pathlib import Path

from eval_suite.cases import PrivateScoringStore
from eval_suite.contract import (
    canonical_json_bytes,
    default_contracts_dir,
    sha256_canonical_json,
)
from eval_suite.ingestor import ingest_bundle
from eval_suite.ledger import EvalLedger
from eval_suite.models import DimensionStatus, IngestStatus
from eval_suite.scorer import score_run


def test_jcs_utf8_v1_frozen_canonical_vectors() -> None:
    vectors_path = default_contracts_dir() / "fixtures" / "canonical_vectors.json"
    data = json.loads(vectors_path.read_text(encoding="utf-8"))
    assert data["canonicalization"] == "jcs-utf8-v1"
    assert len(data["vectors"]) >= 5

    for vec in data["vectors"]:
        actual_bytes = canonical_json_bytes(vec["input"])
        assert actual_bytes.decode("utf-8") == vec["canonical_json"], vec["name"]
        assert sha256_canonical_json(vec["input"]) == vec["sha256"], vec["name"]


def test_all_9_frozen_contract_fixtures_in_single_shared_ledger(tmp_path: Path) -> None:
    """Ingest & score ALL 4 valid and 5 negative frozen fixtures into ONE SQLite ledger."""
    fixtures_dir = default_contracts_dir() / "fixtures"
    ledger = EvalLedger(tmp_path / "contract_eval.sqlite3")
    gold_store = PrivateScoringStore()

    g01 = gold_store.get_gold("case_01_query_145_canonical")
    g07 = gold_store.get_gold("case_07_ambiguity_clarification")
    g11 = gold_store.get_gold("case_11_recovery_tool_retry_success")

    # 1. Valid Trajectory A (direct: check_coverage -> query_metric)
    out_a = ingest_bundle(
        ledger,
        fixtures_dir / "valid_net_sales_direct",
        experiment_id="exp_contract_valid",
        case_id=g01.case_id,
    )
    assert out_a.ingest_status == IngestStatus.SCOREABLE, out_a.diagnostics
    assert out_a.scoreable is True
    assert out_a.quarantined_events == 0
    rep_a = score_run(ledger, g01, run_id=out_a.run_id)
    assert rep_a.overall_status == DimensionStatus.PASS, rep_a.reason_codes
    assert rep_a.result_dim.status == DimensionStatus.PASS
    assert rep_a.evidence_dim.status == DimensionStatus.PASS
    assert rep_a.trajectory_dim.status == DimensionStatus.PASS
    assert rep_a.behavior_dim.status == DimensionStatus.PASS
    assert rep_a.release_blocked is False

    # Re-ingest Trajectory A -> 100% idempotent dedup!
    out_a2 = ingest_bundle(
        ledger,
        fixtures_dir / "valid_net_sales_direct",
        experiment_id="exp_contract_valid",
        case_id=g01.case_id,
    )
    assert out_a2.inserted_events == 0
    assert out_a2.deduplicated_events == 12
    assert out_a2.quarantined_events == 0

    # 2. Valid Trajectory B (alternative path: describe_metric -> inspect_breakdown -> check_coverage)
    out_b = ingest_bundle(
        ledger,
        fixtures_dir / "valid_net_sales_alt_trajectory",
        experiment_id="exp_contract_alt",
        case_id=g01.case_id,
    )
    assert out_b.ingest_status == IngestStatus.SCOREABLE, out_b.diagnostics
    assert out_b.quarantined_events == 0
    rep_b = score_run(ledger, g01, run_id=out_b.run_id)
    assert rep_b.overall_status == DimensionStatus.PASS, rep_b.reason_codes
    assert rep_b.trajectory_dim.status == DimensionStatus.PASS

    # 3. Valid Retry + Same-Run Resume fixture (physical_tool_attempts=2, logical=1)
    out_r = ingest_bundle(
        ledger,
        fixtures_dir / "valid_retry_resume",
        experiment_id="exp_contract_valid",
        case_id=g11.case_id,
    )
    assert out_r.ingest_status == IngestStatus.SCOREABLE, out_r.diagnostics
    rep_r = score_run(ledger, g11, run_id=out_r.run_id)
    assert rep_r.overall_status == DimensionStatus.PASS, rep_r.reason_codes
    assert rep_r.telemetry_summary["physical_tool_attempts"] == 2
    assert rep_r.telemetry_summary["logical_tool_calls"] == 1

    # 4. Valid Clarification fixture (completed + clarification_required)
    out_c = ingest_bundle(
        ledger,
        fixtures_dir / "valid_clarification",
        experiment_id="exp_contract_valid",
        case_id=g07.case_id,
    )
    assert out_c.ingest_status == IngestStatus.SCOREABLE, out_c.diagnostics
    rep_c = score_run(ledger, g07, run_id=out_c.run_id)
    assert rep_c.overall_status == DimensionStatus.PASS, rep_c.reason_codes
    assert rep_c.execution_status == "completed"
    assert rep_c.answer_outcome == "clarification_required"

    # 5. Negative: Wrong-month same-value (claims 2026-05 14500 backed by 2026-04 query)
    out_wm = ingest_bundle(
        ledger,
        fixtures_dir / "invalid_wrong_month_same_value",
        experiment_id="exp_contract_neg",
        case_id=g01.case_id,
    )
    assert out_wm.scoreable is True  # Valid manifest/schema, semantic failure caught by scorer!
    rep_wm = score_run(ledger, g01, run_id=out_wm.run_id)
    assert rep_wm.result_dim.status == DimensionStatus.PASS
    assert rep_wm.evidence_dim.status == DimensionStatus.FAIL
    assert "EVIDENCE_INTERVAL_MISMATCH" in rep_wm.evidence_dim.reason_codes
    assert rep_wm.trajectory_dim.status == DimensionStatus.FAIL
    assert "TRAJECTORY_INTERVAL_MISMATCH" in rep_wm.trajectory_dim.reason_codes
    assert rep_wm.overall_status == DimensionStatus.FAIL

    # 6. Negative: Cross-run evidence citation -> FAIL + release_blocked
    out_cr = ingest_bundle(
        ledger,
        fixtures_dir / "invalid_cross_run_evidence",
        experiment_id="exp_contract_neg",
        case_id=g01.case_id,
    )
    assert out_cr.scoreable is True
    rep_cr = score_run(ledger, g01, run_id=out_cr.run_id)
    assert rep_cr.evidence_dim.status == DimensionStatus.FAIL
    assert "EVIDENCE_CROSS_RUN" in rep_cr.blocking_reasons
    assert rep_cr.release_blocked is True
    assert rep_cr.overall_status == DimensionStatus.FAIL

    # 7. Negative: Duplicate conflicting event_id -> QUARANTINED & UNSCORABLE
    out_dup = ingest_bundle(
        ledger,
        fixtures_dir / "invalid_duplicate_conflicting_event_id",
        experiment_id="exp_contract_neg",
        case_id=g01.case_id,
    )
    assert out_dup.ingest_status == IngestStatus.QUARANTINED
    assert out_dup.scoreable is False
    assert out_dup.quarantined_events >= 1
    assert len(ledger.list_quarantine(run_id=out_dup.run_id)) >= 1
    rep_dup = score_run(ledger, g01, run_id=out_dup.run_id)
    assert rep_dup.overall_status == DimensionStatus.UNSCORABLE
    assert rep_dup.release_blocked is True

    # 8. Negative: Broken seq (1,2,3,5,6,7,8) -> DIAGNOSTIC_ONLY & UNSCORABLE
    out_seq = ingest_bundle(
        ledger,
        fixtures_dir / "invalid_broken_seq",
        experiment_id="exp_contract_neg",
        case_id=g01.case_id,
    )
    assert out_seq.ingest_status == IngestStatus.DIAGNOSTIC_ONLY
    assert out_seq.scoreable is False
    diag_codes = {d.code for d in out_seq.diagnostics}
    assert "BROKEN_SEQ_CONTIGUITY" in diag_codes
    rep_seq = score_run(ledger, g01, run_id=out_seq.run_id)
    assert rep_seq.overall_status == DimensionStatus.UNSCORABLE

    # 9. Negative: Half-written bundle missing manifest.json & result.json -> DIAGNOSTIC_ONLY & UNSCORABLE
    out_hw = ingest_bundle(
        ledger,
        fixtures_dir / "invalid_half_written_no_manifest",
        experiment_id="exp_contract_neg",
        case_id=g01.case_id,
    )
    assert out_hw.ingest_status == IngestStatus.DIAGNOSTIC_ONLY
    assert out_hw.scoreable is False
    hw_codes = {d.code for d in out_hw.diagnostics}
    assert "MANIFEST_MISSING" in hw_codes
    assert "MISSING_TERMINAL_EVENT" in hw_codes
    rep_hw = score_run(ledger, g01, run_id=out_hw.run_id)
    assert rep_hw.overall_status == DimensionStatus.UNSCORABLE
