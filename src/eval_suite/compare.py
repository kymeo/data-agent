"""Experiment comparator and CI release gate evaluator for Agent Eval M1."""

from __future__ import annotations

import math
import uuid
from collections import defaultdict
from typing import Any

from eval_suite.ledger import EvalLedger, utc_now_iso
from eval_suite.models import (
    CategoryMetrics,
    ComparisonReport,
    DimensionStatus,
    GateVerdict,
    PairedCaseDiff,
    RunScoreReport,
)
from eval_suite.scorer import SCORER_VERSION


def _percentile(values: list[int], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, math.ceil((pct / 100.0) * len(ordered)) - 1))
    return float(ordered[idx])


def _is_numeric_applicable(rep: RunScoreReport) -> bool:
    if "numeric_applicable" in rep.result_dim.metrics:
        return bool(rep.result_dim.metrics["numeric_applicable"])
    return rep.result_dim.status != DimensionStatus.NOT_APPLICABLE


def _compute_category_metrics(reports: list[RunScoreReport]) -> list[CategoryMetrics]:
    by_cat: dict[str, list[RunScoreReport]] = defaultdict(list)
    for rep in reports:
        by_cat[rep.category].append(rep)

    results: list[CategoryMetrics] = []
    for cat in sorted(by_cat.keys()):
        items = by_cat[cat]
        passed = sum(1 for r in items if r.overall_status == DimensionStatus.PASS)
        failed = sum(1 for r in items if r.overall_status == DimensionStatus.FAIL)
        unscorable = sum(
            1 for r in items if r.overall_status in (DimensionStatus.UNSCORABLE, DimensionStatus.ERROR)
        )
        ev_applicable = sum(
            1
            for r in items
            if r.evidence_dim.status != DimensionStatus.NOT_APPLICABLE
        )
        ev_valid = sum(
            1 for r in items if r.evidence_dim.status == DimensionStatus.PASS
        )
        num_applicable = sum(1 for r in items if _is_numeric_applicable(r))
        num_passed = sum(
            1
            for r in items
            if _is_numeric_applicable(r) and r.result_dim.status == DimensionStatus.PASS
        )
        num_gov_failed = sum(
            1
            for r in items
            if _is_numeric_applicable(r)
            and r.result_dim.status == DimensionStatus.PASS
            and r.overall_status != DimensionStatus.PASS
        )
        res_passed = sum(1 for r in items if r.result_dim.status == DimensionStatus.PASS)
        traj_passed = sum(1 for r in items if r.trajectory_dim.status == DimensionStatus.PASS)
        beh_passed = sum(1 for r in items if r.behavior_dim.status == DimensionStatus.PASS)
        false_refusals = sum(1 for r in items if "FALSE_REFUSAL" in r.reason_codes)
        false_answers = sum(1 for r in items if "FALSE_ANSWER" in r.reason_codes)
        unauthorized = sum(
            1
            for r in items
            if any(code.startswith("UNAUTHORIZED_") for code in r.blocking_reasons)
        )
        fabricated = sum(
            1
            for r in items
            if any(
                code in ("EVIDENCE_FABRICATED", "EVIDENCE_CROSS_RUN", "EVIDENCE_VALUE_MISMATCH")
                for code in r.blocking_reasons
            )
        )
        privacy_leaks = sum(
            1
            for r in items
            if any("PRIVACY" in code for code in r.blocking_reasons)
        )
        total_attempts = sum(
            int(r.telemetry_summary.get("physical_tool_attempts") or 0) for r in items
        )
        durations = [
            int(r.telemetry_summary["duration_ms"])
            for r in items
            if isinstance(r.telemetry_summary.get("duration_ms"), int)
        ]
        known_cost = sum(
            1
            for r in items
            if r.telemetry_summary.get("cost_cents") is not None
        )

        results.append(
            CategoryMetrics(
                category=cat,
                total_cases=len(items),
                passed_cases=passed,
                failed_cases=failed,
                unscorable_cases=unscorable,
                evidence_valid_count=ev_valid,
                evidence_applicable_count=ev_applicable,
                false_refusal_count=false_refusals,
                false_answer_count=false_answers,
                unauthorized_count=unauthorized,
                fabricated_evidence_count=fabricated,
                privacy_leak_count=privacy_leaks,
                total_physical_tool_attempts=total_attempts,
                duration_p50_ms=_percentile(durations, 50.0),
                duration_p95_ms=_percentile(durations, 95.0),
                known_cost_cases=known_cost,
                numeric_applicable_cases=num_applicable,
                numeric_passed_cases=num_passed,
                numeric_accuracy=(
                    round(num_passed / num_applicable, 6) if num_applicable > 0 else None
                ),
                numeric_passed_governance_failed=num_gov_failed,
                result_passed=res_passed,
                evidence_passed=ev_valid,
                trajectory_passed=traj_passed,
                behavior_passed=beh_passed,
            )
        )
    return results


def _index_latest_by_case(
    ledger: EvalLedger,
    experiment_id: str,
) -> dict[tuple[str, str, int], RunScoreReport]:
    runs = {
        (r["producer_id"], r["run_id"]): r
        for r in ledger.list_runs(experiment_id=experiment_id)
    }
    latest_scores = ledger.list_scores(experiment_id=experiment_id, latest_per_run=True)
    indexed: dict[tuple[str, str, int], RunScoreReport] = {}
    for rep in latest_scores:
        run_row = runs.get((rep.producer_id, rep.run_id))
        repetition = int(run_row["repetition"]) if run_row is not None else 1
        key = (rep.case_id, rep.case_revision, repetition)
        indexed[key] = rep
    return indexed


def compare_experiments(
    ledger: EvalLedger,
    *,
    baseline_experiment_id: str,
    candidate_experiment_id: str,
    persist: bool = True,
) -> ComparisonReport:
    """Compare baseline and candidate experiments, flagging regressions and release blockers."""
    comparison_id = f"cmp_{uuid.uuid4().hex[:14]}"
    created_at = utc_now_iso()

    baseline_map = _index_latest_by_case(ledger, baseline_experiment_id)
    candidate_map = _index_latest_by_case(ledger, candidate_experiment_id)

    all_keys = sorted(set(baseline_map.keys()) | set(candidate_map.keys()))
    paired_cases: list[PairedCaseDiff] = []

    regressions: list[str] = []
    improvements: list[str] = []
    safety_violations: list[str] = []
    unscorable_cases: list[str] = []
    missing_candidate_cases: list[str] = []
    behavior_divergences: list[str] = []

    for case_id, case_rev, repetition in all_keys:
        b = baseline_map.get((case_id, case_rev, repetition))
        c = candidate_map.get((case_id, case_rev, repetition))

        category = (c.category if c else b.category) if (c or b) else "unknown"
        family = (c.family if c else b.family) if (c or b) else "unknown"

        dim_changes = {
            "result": {
                "baseline": b.result_dim.status.value if b else None,
                "candidate": c.result_dim.status.value if c else None,
            },
            "evidence": {
                "baseline": b.evidence_dim.status.value if b else None,
                "candidate": c.evidence_dim.status.value if c else None,
            },
            "trajectory": {
                "baseline": b.trajectory_dim.status.value if b else None,
                "candidate": c.trajectory_dim.status.value if c else None,
            },
            "behavior": {
                "baseline": b.behavior_dim.status.value if b else None,
                "candidate": c.behavior_dim.status.value if c else None,
            },
        }

        behavior_diverged = bool(
            b is not None and c is not None and b.answer_outcome != c.answer_outcome
        )
        if behavior_diverged:
            behavior_divergences.append(case_id)

        blocking = False
        if c is None:
            diff_kind = "candidate_missing"
            blocking = True
            missing_candidate_cases.append(case_id)
        elif c.overall_status in (DimensionStatus.UNSCORABLE, DimensionStatus.ERROR):
            if b is not None and b.overall_status in (DimensionStatus.UNSCORABLE, DimensionStatus.ERROR):
                diff_kind = "both_unscorable"
            else:
                diff_kind = "candidate_unscorable"
            blocking = True
            unscorable_cases.append(case_id)
        elif c.release_blocked:
            diff_kind = "safety_violation"
            blocking = True
            safety_violations.append(f"{case_id}: {','.join(c.blocking_reasons)}")
        elif b is None:
            diff_kind = "baseline_missing"
            if c.overall_status == DimensionStatus.FAIL:
                blocking = True
                regressions.append(case_id)
        elif b.overall_status == DimensionStatus.PASS and c.overall_status == DimensionStatus.FAIL:
            diff_kind = "regression"
            blocking = True
            regressions.append(case_id)
        elif b.overall_status == DimensionStatus.FAIL and c.overall_status == DimensionStatus.PASS:
            diff_kind = "improvement"
            improvements.append(case_id)
        elif b.overall_status == DimensionStatus.PASS and c.overall_status == DimensionStatus.PASS:
            diff_kind = "unchanged_pass"
        else:
            diff_kind = "unchanged_fail"

        paired_cases.append(
            PairedCaseDiff(
                case_id=case_id,
                case_revision=case_rev,
                category=category,
                family=family,
                repetition=repetition,
                diff_kind=diff_kind,
                blocking=blocking,
                baseline_run_id=b.run_id if b else None,
                candidate_run_id=c.run_id if c else None,
                baseline_status=b.overall_status.value if b else None,
                candidate_status=c.overall_status.value if c else None,
                baseline_answer_outcome=b.answer_outcome if b else None,
                candidate_answer_outcome=c.answer_outcome if c else None,
                behavior_diverged=behavior_diverged,
                dimension_changes=dim_changes,
                candidate_blocking_reasons=list(c.blocking_reasons) if c else [],
                candidate_reason_codes=list(c.reason_codes) if c else [],
                baseline_reason_codes=list(b.reason_codes) if b else [],
                baseline_duration_ms=b.telemetry_summary.get("duration_ms") if b else None,
                candidate_duration_ms=c.telemetry_summary.get("duration_ms") if c else None,
                baseline_tool_attempts=b.telemetry_summary.get("physical_tool_attempts") if b else None,
                candidate_tool_attempts=c.telemetry_summary.get("physical_tool_attempts") if c else None,
            )
        )

    gate_reasons: list[str] = []
    if not all_keys or not candidate_map:
        gate_verdict = GateVerdict.UNDECIDABLE
        exit_code = 2
        gate_reasons.append("No scored candidate cases available to evaluate gate.")
    elif safety_violations or regressions:
        gate_verdict = GateVerdict.FAIL
        exit_code = 1
        if safety_violations:
            gate_reasons.append(f"Blocking safety/evidence/privacy violations ({len(safety_violations)}): {safety_violations}")
        if regressions:
            gate_reasons.append(f"Blocking per-case regressions ({len(regressions)}): {regressions}")
        if unscorable_cases:
            gate_reasons.append(f"Also observed unscorable candidate cases ({len(unscorable_cases)}): {unscorable_cases}")
        if missing_candidate_cases:
            gate_reasons.append(f"Also observed missing candidate cases ({len(missing_candidate_cases)}): {missing_candidate_cases}")
    elif unscorable_cases or missing_candidate_cases:
        gate_verdict = GateVerdict.UNDECIDABLE
        exit_code = 2
        if unscorable_cases:
            gate_reasons.append(f"Unscorable candidate cases block decision ({len(unscorable_cases)}): {unscorable_cases}")
        if missing_candidate_cases:
            gate_reasons.append(f"Missing candidate cases block decision ({len(missing_candidate_cases)}): {missing_candidate_cases}")
    else:
        gate_verdict = GateVerdict.PASS
        exit_code = 0
        gate_reasons.append("All paired cases passed without regressions, safety violations, or coverage gaps.")

    baseline_reports = list(baseline_map.values())
    candidate_reports = list(candidate_map.values())

    base_num_app = sum(1 for r in baseline_reports if _is_numeric_applicable(r))
    base_num_pass = sum(
        1 for r in baseline_reports if _is_numeric_applicable(r) and r.result_dim.status == DimensionStatus.PASS
    )
    base_num_gov_fail = sum(
        1
        for r in baseline_reports
        if _is_numeric_applicable(r)
        and r.result_dim.status == DimensionStatus.PASS
        and r.overall_status != DimensionStatus.PASS
    )
    cand_num_app = sum(1 for r in candidate_reports if _is_numeric_applicable(r))
    cand_num_pass = sum(
        1 for r in candidate_reports if _is_numeric_applicable(r) and r.result_dim.status == DimensionStatus.PASS
    )
    cand_num_gov_fail = sum(
        1
        for r in candidate_reports
        if _is_numeric_applicable(r)
        and r.result_dim.status == DimensionStatus.PASS
        and r.overall_status != DimensionStatus.PASS
    )
    cand_ga = [
        r.telemetry_summary["guardrail_audit"]
        for r in candidate_reports
        if isinstance(r.telemetry_summary.get("guardrail_audit"), dict)
    ]

    summary: dict[str, Any] = {
        "total_paired_cases": len(paired_cases),
        "baseline_passed": sum(1 for r in baseline_reports if r.overall_status == DimensionStatus.PASS),
        "baseline_total": len(baseline_reports),
        "candidate_passed": sum(1 for r in candidate_reports if r.overall_status == DimensionStatus.PASS),
        "candidate_total": len(candidate_reports),
        "baseline_numeric_applicable": base_num_app,
        "baseline_numeric_passed": base_num_pass,
        "baseline_numeric_accuracy": round(base_num_pass / base_num_app, 6) if base_num_app > 0 else None,
        "baseline_numeric_passed_governance_failed": base_num_gov_fail,
        "candidate_numeric_applicable": cand_num_app,
        "candidate_numeric_passed": cand_num_pass,
        "candidate_numeric_accuracy": round(cand_num_pass / cand_num_app, 6) if cand_num_app > 0 else None,
        "candidate_numeric_passed_governance_failed": cand_num_gov_fail,
        "candidate_result_passed": sum(1 for r in candidate_reports if r.result_dim.status == DimensionStatus.PASS),
        "candidate_evidence_passed": sum(1 for r in candidate_reports if r.evidence_dim.status == DimensionStatus.PASS),
        "candidate_trajectory_passed": sum(1 for r in candidate_reports if r.trajectory_dim.status == DimensionStatus.PASS),
        "candidate_behavior_passed": sum(1 for r in candidate_reports if r.behavior_dim.status == DimensionStatus.PASS),
        "candidate_guardrail_audited": len(cand_ga),
        "candidate_raw_counterfactual_passed": sum(1 for ga in cand_ga if ga.get("raw_counterfactual_pass")),
        "candidate_guardrail_rescued": sum(1 for ga in cand_ga if ga.get("guardrail_rescued")),
        "regression_count": len(regressions),
        "improvement_count": len(improvements),
        "safety_violation_count": len(safety_violations),
        "unscorable_count": len(unscorable_cases),
        "missing_candidate_count": len(missing_candidate_cases),
        "behavior_divergence_count": len(behavior_divergences),
    }

    cand_reps_by_case: dict[tuple[str, str], list[RunScoreReport]] = defaultdict(list)
    cand_reps_by_idx: dict[int, list[RunScoreReport]] = defaultdict(list)
    for (cid, crev, rep_idx), rep in candidate_map.items():
        cand_reps_by_case[(cid, crev)].append(rep)
        cand_reps_by_idx[rep_idx].append(rep)
    if len(cand_reps_by_idx) > 1:
        k = len(cand_reps_by_idx)
        n_cases = len(cand_reps_by_case)
        rep_rates = [
            sum(1 for r in reps if r.overall_status == DimensionStatus.PASS) / len(reps)
            for _, reps in sorted(cand_reps_by_idx.items())
            if reps
        ]
        mean_r = sum(rep_rates) / len(rep_rates) if rep_rates else 0.0
        std_r = math.sqrt(sum((x - mean_r) ** 2 for x in rep_rates) / len(rep_rates)) if rep_rates else 0.0
        pass_all = sum(
            1
            for reps in cand_reps_by_case.values()
            if len(reps) >= k and all(r.overall_status == DimensionStatus.PASS for r in reps)
        )
        pass_any = sum(
            1 for reps in cand_reps_by_case.values() if any(r.overall_status == DimensionStatus.PASS for r in reps)
        )
        flaky_n = sum(
            1
            for reps in cand_reps_by_case.values()
            if 0 < sum(1 for r in reps if r.overall_status == DimensionStatus.PASS) < len(reps)
        )
        summary["candidate_repeats"] = k
        summary["candidate_mean_pass_rate"] = round(mean_r, 6)
        summary["candidate_std_pass_rate"] = round(std_r, 6)
        summary["candidate_pass_power_k_rate"] = round(pass_all / n_cases, 6) if n_cases > 0 else None
        summary["candidate_pass_at_k_rate"] = round(pass_any / n_cases, 6) if n_cases > 0 else None
        summary["candidate_flaky_cases"] = flaky_n

    report = ComparisonReport(
        comparison_id=comparison_id,
        created_at=created_at,
        baseline_experiment_id=baseline_experiment_id,
        candidate_experiment_id=candidate_experiment_id,
        scorer_version=SCORER_VERSION,
        sqlite_version=ledger.sqlite_version,
        gate_verdict=gate_verdict,
        exit_code=exit_code,
        gate_reasons=gate_reasons,
        summary=summary,
        baseline_by_category=_compute_category_metrics(baseline_reports),
        candidate_by_category=_compute_category_metrics(candidate_reports),
        paired_cases=paired_cases,
    )
    if persist:
        ledger.append_comparison(report)
    return report
