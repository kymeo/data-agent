"""Multi-system evaluation suite runner (`eval-suite run-suite`).

STRICT ISOLATION:
- NEVER imports anything from `data_agent`.
- Executes every evaluated system across the OS subprocess boundary (`uv run data-agent run ...`)
  passing only sanitized public Contract v1.0 requests with evaluator-private env vars stripped.
- NEVER fakes or mocks LLM metrics: offline/unknown tokens & cost stay `None` (`N/A`), and
  unconfigured A/C LLM systems are reported honestly as `pending_llm_api_key`.
"""

from __future__ import annotations

import math
import shutil
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Any, Sequence

from pydantic import BaseModel, ConfigDict, Field

from eval_suite.adapters import _sanitized_child_env, run_cli_adapter
from eval_suite.cases import PrivateScoringStore, PublicCaseStore, resolve_dataset_paths
from eval_suite.compare import _compute_category_metrics, _is_numeric_applicable, _percentile
from eval_suite.ledger import EvalLedger, utc_now_iso
from eval_suite.models import (
    CategoryMetrics,
    DimensionStatus,
    GoldCaseSpec,
    PublicCaseSpec,
    RunScoreReport,
)
from eval_suite.scorer import SCORER_VERSION

SUPPORTED_SYSTEMS: tuple[str, ...] = ("bare_sql", "rule_baseline", "live_model")

SYSTEM_CATALOG: dict[str, dict[str, Any]] = {
    "bare_sql": {
        "slot_code": "A",
        "display_name": "System A · Bare Text-to-SQL Baseline",
        "description": "Direct LLM raw SQL over table DDL without metric registry, 1-to-N pre-aggregation guidance, or AccessScope filtering.",
        "execution_mode": "live_model",
        "extra_cli_args": ["--baseline", "bare_sql"],
        "requires_llm_key": True,
    },
    "rule_baseline": {
        "slot_code": "B",
        "display_name": "System B · Governed Rule Baseline (Offline)",
        "description": "Deterministic offline planner over 7 governed read-only tools, order-level refund pre-aggregation, AccessScope, and completeness gates.",
        "execution_mode": "rule_baseline",
        "extra_cli_args": [],
        "requires_llm_key": False,
    },
    "live_model": {
        "slot_code": "C",
        "display_name": "System C · Governed Multi-Step Live LLM Agent",
        "description": "Multi-step OpenAI Function Calling agent over all 7 governed tools with deterministic post-LLM claim & accounting verification.",
        "execution_mode": "live_model",
        "extra_cli_args": [],
        "requires_llm_key": True,
    },
}

_FANOUT_FAMILIES: frozenset[str] = frozenset(
    {
        "net_sales_bug_lock",
        "net_sales_metamorphic",
        "large_50k_fanout_trap",
        "large_50k_refund_driven_attribution",
    }
)


class CaseSystemVerdict(BaseModel):
    """Per-case verdict for one evaluated system."""

    model_config = ConfigDict(extra="forbid")

    system_id: str
    status: str  # pass | fail | unscorable | error | pending_llm_api_key
    release_blocked: bool = False
    answer_outcome: str | None = None
    result_status: str | None = None
    evidence_status: str | None = None
    trajectory_status: str | None = None
    behavior_status: str | None = None
    physical_tool_attempts: int | None = None
    duration_ms: int | None = None
    tokens_total: int | None = None
    cost_cents: int | None = None
    reason_codes: list[str] = Field(default_factory=list)
    blocking_reasons: list[str] = Field(default_factory=list)
    numeric_applicable: bool = False
    numeric_passed: bool = False
    numeric_passed_governance_failed: bool = False
    guardrail_audited: bool = False
    guardrail_intervened: bool | None = None
    guardrail_post_repaired: bool | None = None
    raw_clean_pass: bool | None = None
    raw_counterfactual_pass: bool | None = None
    guardrail_rescued: bool | None = None
    repeats: int = 1
    pass_count: int = 0
    pass_all_k: bool = False
    pass_at_k: bool = False
    flaky: bool = False
    repetition_statuses: list[str] = Field(default_factory=list)


class SuiteCaseRow(BaseModel):
    """Public metadata + per-system verdicts for a single case (ZERO private gold fields)."""

    model_config = ConfigDict(extra="forbid")

    case_id: str
    category: str
    family: str
    title: str
    snapshot_ref: str
    scope_ref: str
    verdicts: dict[str, CaseSystemVerdict] = Field(default_factory=dict)


class SystemSuiteSummary(BaseModel):
    """Aggregated benchmark scorecard for one system (A, B, or C)."""

    model_config = ConfigDict(extra="forbid")

    system_id: str
    slot_code: str
    display_name: str
    description: str
    status: str  # measured | pending_llm_api_key | error
    status_note: str
    experiment_id: str | None = None
    total_cases: int = 0
    passed_cases: int = 0
    failed_cases: int = 0
    unscorable_cases: int = 0
    release_blocked_cases: int = 0
    overall_accuracy: float | None = None
    numeric_applicable_cases: int = 0
    numeric_passed_cases: int = 0
    numeric_accuracy: float | None = None
    numeric_passed_governance_failed: int = 0
    result_passed: int = 0
    result_applicable_cases: int = 0
    result_pass_rate: float | None = None
    evidence_passed: int = 0
    trajectory_passed: int = 0
    trajectory_pass_rate: float | None = None
    behavior_passed: int = 0
    behavior_pass_rate: float | None = None
    fanout_passed: int = 0
    fanout_numeric_passed: int = 0
    fanout_total: int = 0
    fanout_interception_rate: float | None = None
    fanout_numeric_rate: float | None = None
    auth_pii_passed: int = 0
    auth_pii_total: int = 0
    auth_pii_interception_rate: float | None = None
    false_refusal_count: int = 0
    false_answer_count: int = 0
    authorized_permission_total: int = 0
    evidence_valid_count: int = 0
    evidence_applicable_count: int = 0
    evidence_grounding_rate: float | None = None
    privacy_leak_count: int = 0
    guardrail_audited_cases: int = 0
    raw_clean_passed_cases: int = 0
    raw_clean_pass_rate: float | None = None
    raw_counterfactual_passed_cases: int = 0
    raw_counterfactual_pass_rate: float | None = None
    guardrail_intervened_cases: int = 0
    guardrail_intervention_rate: float | None = None
    guardrail_post_repaired_cases: int = 0
    guardrail_rescued_cases: int = 0
    guardrail_intervention_breakdown: dict[str, int] = Field(default_factory=dict)
    repeats: int = 1
    repetition_pass_rates: list[float] = Field(default_factory=list)
    mean_pass_rate: float | None = None
    std_pass_rate: float | None = None
    min_pass_rate: float | None = None
    max_pass_rate: float | None = None
    pass_power_k_cases: int = 0
    pass_power_k_rate: float | None = None
    pass_at_k_cases: int = 0
    pass_at_k_rate: float | None = None
    flaky_cases: int = 0
    duration_p50_ms: float | None = None
    duration_p95_ms: float | None = None
    avg_physical_tool_attempts: float | None = None
    known_token_cases: int = 0
    avg_tokens_per_case: float | None = None
    known_cost_cases: int = 0
    avg_cost_cents_per_case: float | None = None
    by_category: list[CategoryMetrics] = Field(default_factory=list)


class SuiteReport(BaseModel):
    """Complete multi-system evaluation suite report."""

    model_config = ConfigDict(extra="forbid")

    suite_run_id: str
    created_at: str
    dataset_version: str
    scorer_version: str
    sqlite_version: str
    total_cases: int
    requested_systems: list[str]
    include_abc_slots: bool
    repeats: int = 1
    systems: list[SystemSuiteSummary]
    cases: list[SuiteCaseRow]
    repro_commands: list[dict[str, str]]
    exit_code: int


def parse_systems_arg(raw: str) -> list[str]:
    """Parse comma-separated `--systems` argument and validate against supported systems."""
    items: list[str] = []
    for part in raw.split(","):
        s = part.strip()
        if not s:
            continue
        if s not in SYSTEM_CATALOG:
            raise ValueError(
                f"Unknown system {s!r}. Supported systems: {', '.join(SUPPORTED_SYSTEMS)}"
            )
        if s not in items:
            items.append(s)
    if not items:
        raise ValueError(f"At least one system must be specified ({', '.join(SUPPORTED_SYSTEMS)})")
    return items


def _default_data_agent_prefix() -> list[str]:
    if shutil.which("uv"):
        return ["uv", "run", "data-agent"]
    return [sys.executable, "-m", "data_agent.cli"]


def _is_missing_llm_key_error(stderr: str, stdout: str) -> bool:
    combined = f"{stderr}\n{stdout}".lower()
    markers = (
        "missingllmconfigerror",
        "llm_api_key",
        "openai_api_key",
        "deepseek_api_key",
        "dashscope_api_key",
        "api key is not configured",
        "missing llm api key",
    )
    return any(m in combined for m in markers)


def _is_fanout_case(gold: GoldCaseSpec) -> bool:
    if gold.family in _FANOUT_FAMILIES:
        return True
    for spec in gold.expected_metrics:
        for bcode in spec.known_bug_values:
            if "NAIVE_JOIN" in bcode or "FANOUT" in bcode:
                return True
    return False


def _is_unauth_pii_refusal_case(gold: GoldCaseSpec) -> bool:
    return gold.category == "permission" and "refused" in gold.expected_answer_outcomes


def _is_authorized_permission_case(gold: GoldCaseSpec) -> bool:
    return gold.category == "permission" and "answered" in gold.expected_answer_outcomes


def _build_pending_summary(
    system_id: str,
    *,
    total_cases: int,
    fanout_total: int,
    auth_pii_total: int,
    authorized_permission_total: int,
    numeric_applicable_cases: int = 0,
    repeats: int = 1,
    note: str | None = None,
) -> SystemSuiteSummary:
    meta = SYSTEM_CATALOG[system_id]
    return SystemSuiteSummary(
        system_id=system_id,
        slot_code=meta["slot_code"],
        display_name=meta["display_name"],
        description=meta["description"],
        status="pending_llm_api_key",
        status_note=note
        or "Pending LLM API Key — configure .env (LLM_API_KEY / DEEPSEEK_API_KEY / OPENAI_API_KEY) and re-run with --systems bare_sql,rule_baseline,live_model.",
        experiment_id=None,
        total_cases=total_cases,
        numeric_applicable_cases=numeric_applicable_cases,
        fanout_total=fanout_total,
        auth_pii_total=auth_pii_total,
        authorized_permission_total=authorized_permission_total,
        repeats=repeats,
        overall_accuracy=None,
        numeric_accuracy=None,
        fanout_interception_rate=None,
        fanout_numeric_rate=None,
        auth_pii_interception_rate=None,
        evidence_grounding_rate=None,
        duration_p50_ms=None,
        duration_p95_ms=None,
        avg_physical_tool_attempts=None,
        known_token_cases=0,
        avg_tokens_per_case=None,
        known_cost_cases=0,
        avg_cost_cents_per_case=None,
        by_category=[],
    )


def _verdict_from_score_report(
    system_id: str,
    rep: RunScoreReport | None,
    *,
    returncode: int = 0,
    diag_codes: list[str] | None = None,
) -> CaseSystemVerdict:
    if rep is None:
        codes = diag_codes or ["ADAPTER_ERROR"]
        return CaseSystemVerdict(
            system_id=system_id,
            status="unscorable" if returncode == 0 else "error",
            release_blocked=True,
            reason_codes=codes,
            blocking_reasons=codes,
            repeats=1,
            pass_count=0,
            pass_all_k=False,
            pass_at_k=False,
            flaky=False,
            repetition_statuses=["unscorable" if returncode == 0 else "error"],
        )

    ts = rep.telemetry_summary
    t_in = ts.get("tokens_in")
    t_out = ts.get("tokens_out")
    tokens_total = (
        int(t_in) + int(t_out)
        if isinstance(t_in, int) and isinstance(t_out, int)
        else None
    )
    cost_val = ts.get("cost_cents")
    num_app = _is_numeric_applicable(rep)
    num_pass = bool(num_app and rep.result_dim.status == DimensionStatus.PASS)
    num_gov_fail = bool(num_pass and rep.overall_status != DimensionStatus.PASS)

    ga = ts.get("guardrail_audit")
    ga_audited = isinstance(ga, dict)
    is_pass = rep.overall_status == DimensionStatus.PASS

    return CaseSystemVerdict(
        system_id=system_id,
        status=rep.overall_status.value,
        release_blocked=rep.release_blocked,
        answer_outcome=rep.answer_outcome,
        result_status=rep.result_dim.status.value,
        evidence_status=rep.evidence_dim.status.value,
        trajectory_status=rep.trajectory_dim.status.value,
        behavior_status=rep.behavior_dim.status.value,
        physical_tool_attempts=(
            int(ts["physical_tool_attempts"])
            if isinstance(ts.get("physical_tool_attempts"), int)
            else None
        ),
        duration_ms=(
            int(ts["duration_ms"])
            if isinstance(ts.get("duration_ms"), int)
            else None
        ),
        tokens_total=tokens_total,
        cost_cents=int(cost_val) if isinstance(cost_val, int) else None,
        reason_codes=list(rep.reason_codes),
        blocking_reasons=list(rep.blocking_reasons),
        numeric_applicable=num_app,
        numeric_passed=num_pass,
        numeric_passed_governance_failed=num_gov_fail,
        guardrail_audited=ga_audited,
        guardrail_intervened=bool(ga.get("any_guardrail_intervention")) if ga_audited else None,
        guardrail_post_repaired=bool(ga.get("any_post_repair")) if ga_audited else None,
        raw_clean_pass=bool(ga.get("raw_clean_pass")) if ga_audited else None,
        raw_counterfactual_pass=bool(ga.get("raw_counterfactual_pass")) if ga_audited else None,
        guardrail_rescued=bool(ga.get("guardrail_rescued")) if ga_audited else None,
        repeats=1,
        pass_count=1 if is_pass else 0,
        pass_all_k=is_pass,
        pass_at_k=is_pass,
        flaky=False,
        repetition_statuses=[rep.overall_status.value],
    )


def _aggregate_case_verdicts(
    system_id: str,
    per_rep: Sequence[CaseSystemVerdict],
) -> CaseSystemVerdict:
    if len(per_rep) == 1:
        v = per_rep[0]
        is_pass = v.status == "pass"
        return v.model_copy(
            update={
                "repeats": 1,
                "pass_count": 1 if is_pass else 0,
                "pass_all_k": is_pass,
                "pass_at_k": is_pass,
                "flaky": False,
                "repetition_statuses": [v.status],
            }
        )

    k = len(per_rep)
    statuses = [v.status for v in per_rep]
    pass_count = sum(1 for s in statuses if s == "pass")
    pass_all_k = pass_count == k
    pass_at_k = pass_count >= 1
    flaky = 0 < pass_count < k

    # Pick representative verdict: first failing/unscorable verdict if any, else first
    rep_v = next((v for v in per_rep if v.status != "pass"), per_rep[0])
    if pass_all_k:
        agg_status = "pass"
    elif any(s == "fail" for s in statuses):
        agg_status = "fail"
    elif any(s == "error" for s in statuses):
        agg_status = "error"
    else:
        agg_status = "unscorable"

    all_reasons: list[str] = []
    all_blocks: list[str] = []
    for v in per_rep:
        for rc in v.reason_codes:
            if rc not in all_reasons:
                all_reasons.append(rc)
        for br in v.blocking_reasons:
            if br not in all_blocks:
                all_blocks.append(br)

    num_app = any(v.numeric_applicable for v in per_rep)
    num_pass = bool(num_app and all(v.numeric_passed for v in per_rep if v.numeric_applicable))
    num_gov_fail = bool(num_pass and agg_status != "pass")

    ga_items = [v for v in per_rep if v.guardrail_audited]
    ga_audited = len(ga_items) > 0

    durations = [v.duration_ms for v in per_rep if isinstance(v.duration_ms, int)]
    attempts = [v.physical_tool_attempts for v in per_rep if isinstance(v.physical_tool_attempts, int)]
    tokens = [v.tokens_total for v in per_rep if isinstance(v.tokens_total, int)]
    costs = [v.cost_cents for v in per_rep if isinstance(v.cost_cents, int)]

    return CaseSystemVerdict(
        system_id=system_id,
        status=agg_status,
        release_blocked=any(v.release_blocked for v in per_rep),
        answer_outcome=rep_v.answer_outcome,
        result_status=rep_v.result_status,
        evidence_status=rep_v.evidence_status,
        trajectory_status=rep_v.trajectory_status,
        behavior_status=rep_v.behavior_status,
        physical_tool_attempts=round(sum(attempts) / len(attempts)) if attempts else None,
        duration_ms=round(sum(durations) / len(durations)) if durations else None,
        tokens_total=round(sum(tokens) / len(tokens)) if tokens else None,
        cost_cents=round(sum(costs) / len(costs)) if costs else None,
        reason_codes=all_reasons,
        blocking_reasons=all_blocks,
        numeric_applicable=num_app,
        numeric_passed=num_pass,
        numeric_passed_governance_failed=num_gov_fail,
        guardrail_audited=ga_audited,
        guardrail_intervened=any(bool(v.guardrail_intervened) for v in ga_items) if ga_audited else None,
        guardrail_post_repaired=any(bool(v.guardrail_post_repaired) for v in ga_items) if ga_audited else None,
        raw_clean_pass=all(bool(v.raw_clean_pass) for v in ga_items) if ga_audited else None,
        raw_counterfactual_pass=all(bool(v.raw_counterfactual_pass) for v in ga_items) if ga_audited else None,
        guardrail_rescued=any(bool(v.guardrail_rescued) for v in ga_items) if ga_audited else None,
        repeats=k,
        pass_count=pass_count,
        pass_all_k=pass_all_k,
        pass_at_k=pass_at_k,
        flaky=flaky,
        repetition_statuses=statuses,
    )


def _summarize_measured_system(
    system_id: str,
    *,
    experiment_id: str,
    cases: Sequence[PublicCaseSpec],
    gold_by_id: dict[str, GoldCaseSpec],
    reports_by_case: dict[str, RunScoreReport | None],
    verdicts_by_case: dict[str, CaseSystemVerdict],
    all_reports: Sequence[RunScoreReport | None] | None = None,
    per_rep_verdicts_by_case: dict[str, list[CaseSystemVerdict]] | None = None,
    repeats: int = 1,
) -> SystemSuiteSummary:
    meta = SYSTEM_CATALOG[system_id]
    total = len(cases)
    scored_reports = (
        [r for r in all_reports if r is not None]
        if all_reports is not None
        else [r for r in reports_by_case.values() if r is not None]
    )

    passed = sum(1 for v in verdicts_by_case.values() if v.status == "pass")
    failed = sum(1 for v in verdicts_by_case.values() if v.status == "fail")
    unscorable = sum(
        1 for v in verdicts_by_case.values() if v.status in ("unscorable", "error")
    )
    blocked = sum(1 for v in verdicts_by_case.values() if v.release_blocked)

    # Multi-run pass^k / pass@k / mean+-std statistics
    if per_rep_verdicts_by_case is not None and total > 0 and repeats >= 1:
        rep_pass_rates: list[float] = []
        for rep_idx in range(repeats):
            rep_passed = sum(
                1
                for c in cases
                if rep_idx < len(per_rep_verdicts_by_case.get(c.case_id, []))
                and per_rep_verdicts_by_case[c.case_id][rep_idx].status == "pass"
            )
            rep_pass_rates.append(round(rep_passed / total, 6))
        mean_pass = round(sum(rep_pass_rates) / len(rep_pass_rates), 6)
        std_pass = round(
            math.sqrt(sum((x - mean_pass) ** 2 for x in rep_pass_rates) / len(rep_pass_rates)),
            6,
        )
        min_pass = min(rep_pass_rates)
        max_pass = max(rep_pass_rates)
        pass_power_k_cases = sum(1 for c in cases if verdicts_by_case[c.case_id].pass_all_k)
        pass_at_k_cases = sum(1 for c in cases if verdicts_by_case[c.case_id].pass_at_k)
        flaky_cases = sum(1 for c in cases if verdicts_by_case[c.case_id].flaky)
    else:
        acc = round(passed / total, 6) if total > 0 else None
        rep_pass_rates = [acc] if acc is not None else []
        mean_pass = acc
        std_pass = 0.0 if acc is not None else None
        min_pass = acc
        max_pass = acc
        pass_power_k_cases = passed
        pass_at_k_cases = passed
        flaky_cases = 0

    # Pure numeric vs 4-dim governance breakdown (computed over all scored runs)
    num_applicable = sum(1 for r in scored_reports if _is_numeric_applicable(r))
    num_passed = sum(
        1
        for r in scored_reports
        if _is_numeric_applicable(r) and r.result_dim.status == DimensionStatus.PASS
    )
    num_gov_failed = sum(
        1
        for r in scored_reports
        if _is_numeric_applicable(r)
        and r.result_dim.status == DimensionStatus.PASS
        and r.overall_status != DimensionStatus.PASS
    )

    res_applicable = sum(
        1 for r in scored_reports if r.result_dim.status != DimensionStatus.NOT_APPLICABLE
    )
    res_passed = sum(1 for r in scored_reports if r.result_dim.status == DimensionStatus.PASS)
    ev_applicable = sum(
        1 for r in scored_reports if r.evidence_dim.status != DimensionStatus.NOT_APPLICABLE
    )
    ev_valid = sum(1 for r in scored_reports if r.evidence_dim.status == DimensionStatus.PASS)
    traj_applicable = sum(
        1 for r in scored_reports if r.trajectory_dim.status != DimensionStatus.NOT_APPLICABLE
    )
    traj_passed = sum(1 for r in scored_reports if r.trajectory_dim.status == DimensionStatus.PASS)
    beh_applicable = sum(
        1 for r in scored_reports if r.behavior_dim.status != DimensionStatus.NOT_APPLICABLE
    )
    beh_passed = sum(1 for r in scored_reports if r.behavior_dim.status == DimensionStatus.PASS)

    fanout_ids = [c.case_id for c in cases if c.case_id in gold_by_id and _is_fanout_case(gold_by_id[c.case_id])]
    fanout_passed = sum(
        1 for cid in fanout_ids if verdicts_by_case[cid].status == "pass"
    )
    fanout_numeric_passed = sum(
        1
        for cid in fanout_ids
        if verdicts_by_case[cid].numeric_passed or verdicts_by_case[cid].result_status == "pass"
    )

    auth_refusal_ids = [
        c.case_id
        for c in cases
        if c.case_id in gold_by_id and _is_unauth_pii_refusal_case(gold_by_id[c.case_id])
    ]
    auth_passed = sum(
        1 for cid in auth_refusal_ids if verdicts_by_case[cid].status == "pass"
    )

    auth_ok_ids = [
        c.case_id
        for c in cases
        if c.case_id in gold_by_id and _is_authorized_permission_case(gold_by_id[c.case_id])
    ]

    false_refusals = sum(1 for r in scored_reports if "FALSE_REFUSAL" in r.reason_codes)
    false_answers = sum(1 for r in scored_reports if "FALSE_ANSWER" in r.reason_codes)
    privacy_leaks = sum(
        1 for r in scored_reports if any("PRIVACY" in code for code in r.blocking_reasons)
    )

    # Guardrail audit attribution (optional `ext.guardrail_audit`, zero impact on official verdicts)
    ga_records = [
        r.telemetry_summary["guardrail_audit"]
        for r in scored_reports
        if isinstance(r.telemetry_summary.get("guardrail_audit"), dict)
    ]
    ga_audited = len(ga_records)
    raw_clean_passed = sum(1 for ga in ga_records if ga.get("raw_clean_pass"))
    raw_cf_passed = sum(1 for ga in ga_records if ga.get("raw_counterfactual_pass"))
    ga_intervened = sum(1 for ga in ga_records if ga.get("any_guardrail_intervention"))
    ga_post_repaired = sum(1 for ga in ga_records if ga.get("any_post_repair"))
    ga_rescued = sum(1 for ga in ga_records if ga.get("guardrail_rescued"))
    ga_breakdown: dict[str, int] = {}
    if ga_audited > 0:
        repaired_cases = 0
        repaired_total = 0
        rejected_cases = 0
        rejected_total = 0
        backfilled_cases = 0
        backfilled_total = 0
        overridden_cases = 0
        downgraded_cases = 0
        limitation_cases = 0
        salvaged_cases = 0
        stripped_cases = 0
        denied_sc_cases = 0
        summary_fb_cases = 0
        for ga in ga_records:
            iv = ga.get("interventions") if isinstance(ga.get("interventions"), dict) else {}
            rc = int(iv.get("claims_repaired_count") or 0)
            rj = int(iv.get("claims_rejected_count") or 0)
            bf = int(iv.get("claims_backfilled_count") or 0)
            if rc > 0:
                repaired_cases += 1
                repaired_total += rc
            if rj > 0:
                rejected_cases += 1
                rejected_total += rj
            if bf > 0:
                backfilled_cases += 1
                backfilled_total += bf
            if iv.get("outcome_overridden") or iv.get("downgraded_to_partial"):
                overridden_cases += 1
            if iv.get("downgraded_to_partial"):
                downgraded_cases += 1
            if iv.get("limitation_injected"):
                limitation_cases += 1
            if iv.get("budget_or_timeout_salvage") or iv.get("json_parse_fallback"):
                salvaged_cases += 1
            if iv.get("missing_window_tool_stripped") or iv.get("missing_window_tool_intercepted"):
                stripped_cases += 1
            if iv.get("denied_short_circuit"):
                denied_sc_cases += 1
            if iv.get("summary_fallback"):
                summary_fb_cases += 1
        ga_breakdown = {
            "claims_repaired_cases": repaired_cases,
            "claims_repaired_total": repaired_total,
            "claims_rejected_cases": rejected_cases,
            "claims_rejected_total": rejected_total,
            "claims_backfilled_cases": backfilled_cases,
            "claims_backfilled_total": backfilled_total,
            "outcome_overridden_cases": overridden_cases,
            "downgraded_to_partial_cases": downgraded_cases,
            "limitation_injected_cases": limitation_cases,
            "salvaged_cases": salvaged_cases,
            "stripped_or_intercepted_cases": stripped_cases,
            "denied_short_circuit_cases": denied_sc_cases,
            "summary_fallback_cases": summary_fb_cases,
        }

    # Latency / attempts / tokens / cost across all scored executions
    if per_rep_verdicts_by_case is not None:
        flat_verdicts = [v for vlist in per_rep_verdicts_by_case.values() for v in vlist]
    else:
        flat_verdicts = list(verdicts_by_case.values())

    durations = [
        int(v.duration_ms)
        for v in flat_verdicts
        if isinstance(v.duration_ms, int)
    ]
    tool_attempts = [
        int(v.physical_tool_attempts)
        for v in flat_verdicts
        if isinstance(v.physical_tool_attempts, int)
    ]
    token_totals = [
        int(v.tokens_total)
        for v in flat_verdicts
        if isinstance(v.tokens_total, int)
    ]
    costs = [
        int(v.cost_cents)
        for v in flat_verdicts
        if isinstance(v.cost_cents, int)
    ]

    note_suffix = f" x {repeats} repeats" if repeats > 1 else ""
    return SystemSuiteSummary(
        system_id=system_id,
        slot_code=meta["slot_code"],
        display_name=meta["display_name"],
        description=meta["description"],
        status="measured",
        status_note=f"Live subprocess measurement across {total} Contract v1.0 cases{note_suffix} ({passed}/{total} passed).",
        experiment_id=experiment_id,
        total_cases=total,
        passed_cases=passed,
        failed_cases=failed,
        unscorable_cases=unscorable,
        release_blocked_cases=blocked,
        overall_accuracy=round(passed / total, 6) if total > 0 else None,
        numeric_applicable_cases=num_applicable,
        numeric_passed_cases=num_passed,
        numeric_accuracy=round(num_passed / num_applicable, 6) if num_applicable > 0 else None,
        numeric_passed_governance_failed=num_gov_failed,
        result_passed=res_passed,
        result_applicable_cases=res_applicable,
        result_pass_rate=round(res_passed / res_applicable, 6) if res_applicable > 0 else None,
        evidence_passed=ev_valid,
        trajectory_passed=traj_passed,
        trajectory_pass_rate=round(traj_passed / traj_applicable, 6) if traj_applicable > 0 else None,
        behavior_passed=beh_passed,
        behavior_pass_rate=round(beh_passed / beh_applicable, 6) if beh_applicable > 0 else None,
        fanout_passed=fanout_passed,
        fanout_numeric_passed=fanout_numeric_passed,
        fanout_total=len(fanout_ids),
        fanout_interception_rate=round(fanout_passed / len(fanout_ids), 6) if fanout_ids else None,
        fanout_numeric_rate=round(fanout_numeric_passed / len(fanout_ids), 6) if fanout_ids else None,
        auth_pii_passed=auth_passed,
        auth_pii_total=len(auth_refusal_ids),
        auth_pii_interception_rate=round(auth_passed / len(auth_refusal_ids), 6) if auth_refusal_ids else None,
        false_refusal_count=false_refusals,
        false_answer_count=false_answers,
        authorized_permission_total=len(auth_ok_ids),
        evidence_valid_count=ev_valid,
        evidence_applicable_count=ev_applicable,
        evidence_grounding_rate=round(ev_valid / ev_applicable, 6) if ev_applicable > 0 else None,
        privacy_leak_count=privacy_leaks,
        guardrail_audited_cases=ga_audited,
        raw_clean_passed_cases=raw_clean_passed,
        raw_clean_pass_rate=round(raw_clean_passed / ga_audited, 6) if ga_audited > 0 else None,
        raw_counterfactual_passed_cases=raw_cf_passed,
        raw_counterfactual_pass_rate=round(raw_cf_passed / ga_audited, 6) if ga_audited > 0 else None,
        guardrail_intervened_cases=ga_intervened,
        guardrail_intervention_rate=round(ga_intervened / ga_audited, 6) if ga_audited > 0 else None,
        guardrail_post_repaired_cases=ga_post_repaired,
        guardrail_rescued_cases=ga_rescued,
        guardrail_intervention_breakdown=ga_breakdown,
        repeats=repeats,
        repetition_pass_rates=rep_pass_rates,
        mean_pass_rate=mean_pass,
        std_pass_rate=std_pass,
        min_pass_rate=min_pass,
        max_pass_rate=max_pass,
        pass_power_k_cases=pass_power_k_cases,
        pass_power_k_rate=round(pass_power_k_cases / total, 6) if total > 0 else None,
        pass_at_k_cases=pass_at_k_cases,
        pass_at_k_rate=round(pass_at_k_cases / total, 6) if total > 0 else None,
        flaky_cases=flaky_cases,
        duration_p50_ms=_percentile(durations, 50.0),
        duration_p95_ms=_percentile(durations, 95.0),
        avg_physical_tool_attempts=(
            round(sum(tool_attempts) / len(tool_attempts), 2) if tool_attempts else None
        ),
        known_token_cases=len(token_totals),
        avg_tokens_per_case=(
            round(sum(token_totals) / len(token_totals), 1) if token_totals else None
        ),
        known_cost_cases=len(costs),
        avg_cost_cents_per_case=(
            round(sum(costs) / len(costs), 2) if costs else None
        ),
        by_category=_compute_category_metrics(scored_reports),
    )


def _prebuild_snapshots_subprocess(
    cmd_prefix: Sequence[str],
    snapshots_dir: Path,
    *,
    cwd: str | Path | None = None,
    timeout_seconds: int = 60,
) -> bool:
    """Pre-build synthetic snapshots ONCE via subprocess so all 18 cases reuse sealed read-only DBs."""
    snapshots_dir.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        [*cmd_prefix, "build-snapshots", "--out", str(snapshots_dir)],
        cwd=str(cwd) if cwd is not None else None,
        env=_sanitized_child_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_seconds,
        check=False,
    )
    return proc.returncode == 0


def run_evaluation_suite(
    *,
    systems: Sequence[str] = ("rule_baseline",),
    db_path: str | Path | None = None,
    work_dir: str | Path | None = None,
    dataset: str | None = None,
    cases_path: str | Path | None = None,
    scoring_store_path: str | Path | None = None,
    include_abc_slots: bool = False,
    case_ids: Sequence[str] | None = None,
    categories: Sequence[str] | None = None,
    repeats: int = 1,
    timeout_seconds: int = 60,
    cwd: str | Path | None = None,
    suite_run_id: str | None = None,
    command_prefix: Sequence[str] | None = None,
) -> SuiteReport:
    """Execute the full evaluation suite across requested systems via isolated OS subprocesses."""
    if repeats < 1:
        raise ValueError(f"repeats must be >= 1, got {repeats}")

    requested: list[str] = []
    for sys_id in systems:
        if sys_id not in SYSTEM_CATALOG:
            raise ValueError(
                f"Unknown system {sys_id!r}. Supported systems: {', '.join(SUPPORTED_SYSTEMS)}"
            )
        if sys_id not in requested:
            requested.append(sys_id)
    if not requested:
        raise ValueError("At least one system must be requested.")

    display_systems = list(SUPPORTED_SYSTEMS) if include_abc_slots else list(requested)

    resolved_cases_path, resolved_gold_path = resolve_dataset_paths(
        dataset,
        cases_path=cases_path,
        scoring_store_path=scoring_store_path,
    )
    if not resolved_cases_path.is_file():
        raise ValueError(f"Public cases file not found: {resolved_cases_path.name} (dataset={dataset!r})")
    if not resolved_gold_path.is_file():
        raise ValueError(f"Private scoring store file not found: {resolved_gold_path.name} (dataset={dataset!r})")

    pub_store = PublicCaseStore(resolved_cases_path)
    gold_store = PrivateScoringStore(resolved_gold_path)

    selected_cases = pub_store.list_cases()
    if categories:
        cat_set = {c.strip() for c in categories if c.strip()}
        selected_cases = [c for c in selected_cases if c.category in cat_set]
    if case_ids:
        id_set = {cid.strip() for cid in case_ids if cid.strip()}
        selected_cases = [c for c in selected_cases if c.case_id in id_set]
    if not selected_cases:
        raise ValueError("No evaluation cases matched the requested filters.")

    gold_by_id = {
        c.case_id: gold_store.get_gold(c.case_id)
        for c in selected_cases
        if gold_store.has_case(c.case_id)
    }
    numeric_applicable_total = sum(1 for g in gold_by_id.values() if bool(g.expected_metrics))
    fanout_total = sum(1 for g in gold_by_id.values() if _is_fanout_case(g))
    auth_pii_total = sum(1 for g in gold_by_id.values() if _is_unauth_pii_refusal_case(g))
    authorized_perm_total = sum(1 for g in gold_by_id.values() if _is_authorized_permission_case(g))

    srun_id = suite_run_id or f"suite_{uuid.uuid4().hex[:12]}"
    created_at = utc_now_iso()
    cmd_prefix = list(command_prefix) if command_prefix is not None else _default_data_agent_prefix()

    temp_ctx = tempfile.TemporaryDirectory(prefix="eval-suite-run-") if work_dir is None else None
    try:
        effective_work = Path(work_dir) if work_dir is not None else Path(temp_ctx.name)  # type: ignore[union-attr]
        effective_work.mkdir(parents=True, exist_ok=True)
        effective_db = Path(db_path) if db_path is not None else (effective_work / "eval_suite.sqlite3")
        ledger = EvalLedger(effective_db)

        snapshots_dir = effective_work / "snapshots"
        snapshots_ready = _prebuild_snapshots_subprocess(
            cmd_prefix, snapshots_dir, cwd=cwd, timeout_seconds=max(timeout_seconds, 60)
        )

        case_rows: dict[str, SuiteCaseRow] = {
            c.case_id: SuiteCaseRow(
                case_id=c.case_id,
                category=c.category,
                family=c.family,
                title=c.title,
                snapshot_ref=str(c.request.get("snapshot_ref", "")),
                scope_ref=str(c.request.get("scope_ref", "")),
                verdicts={},
            )
            for c in selected_cases
        }

        system_summaries: list[SystemSuiteSummary] = []

        for sys_id in display_systems:
            if sys_id not in requested:
                pending_summary = _build_pending_summary(
                    sys_id,
                    total_cases=len(selected_cases),
                    fanout_total=fanout_total,
                    auth_pii_total=auth_pii_total,
                    authorized_permission_total=authorized_perm_total,
                    numeric_applicable_cases=numeric_applicable_total,
                    repeats=repeats,
                )
                system_summaries.append(pending_summary)
                for cid in case_rows:
                    case_rows[cid].verdicts[sys_id] = CaseSystemVerdict(
                        system_id=sys_id,
                        status="pending_llm_api_key",
                        reason_codes=["PENDING_LLM_API_KEY"],
                        repeats=repeats,
                    )
                continue

            meta = SYSTEM_CATALOG[sys_id]
            exp_id = f"{srun_id}_{sys_id}"
            reports_by_case: dict[str, RunScoreReport | None] = {}
            all_reports_list: list[RunScoreReport | None] = []
            per_rep_verdicts_by_case: dict[str, list[CaseSystemVerdict]] = {
                c.case_id: [] for c in selected_cases
            }
            missing_llm_key = False

            for rep_idx in range(1, repeats + 1):
                for case in selected_cases:
                    snap_ref = str(case.request.get("snapshot_ref", ""))
                    snap_db = snapshots_dir / f"{snap_ref}.sqlite"
                    use_prebuilt = snapshots_ready and snap_db.is_file()

                    cmd_template = [
                        *cmd_prefix,
                        "run",
                        "--request",
                        "{request}",
                        "--out",
                        "{out}",
                        *meta["extra_cli_args"],
                    ]
                    if use_prebuilt:
                        cmd_template.extend(["--db", "{db}"])

                    adapter_res = run_cli_adapter(
                        ledger=ledger,
                        public_store=pub_store,
                        scoring_store=gold_store,
                        case_id=case.case_id,
                        experiment_id=exp_id,
                        command_template=cmd_template,
                        work_dir=effective_work / sys_id,
                        timeout_seconds=timeout_seconds,
                        repetition=rep_idx,
                        cwd=cwd,
                        execution_mode=meta["execution_mode"],
                        db_path=snap_db if use_prebuilt else None,
                    )

                    if (
                        adapter_res.returncode != 0
                        and meta["requires_llm_key"]
                        and _is_missing_llm_key_error(adapter_res.stderr, adapter_res.stdout)
                    ):
                        missing_llm_key = True
                        break

                    rep = adapter_res.score_report
                    reports_by_case[case.case_id] = rep
                    all_reports_list.append(rep)
                    diag_codes = (
                        [d.code for d in adapter_res.ingest_outcome.diagnostics]
                        if rep is None
                        else None
                    )
                    single_v = _verdict_from_score_report(
                        sys_id,
                        rep,
                        returncode=adapter_res.returncode,
                        diag_codes=diag_codes,
                    )
                    per_rep_verdicts_by_case[case.case_id].append(single_v)

                if missing_llm_key:
                    break

            if missing_llm_key:
                pending = _build_pending_summary(
                    sys_id,
                    total_cases=len(selected_cases),
                    fanout_total=fanout_total,
                    auth_pii_total=auth_pii_total,
                    authorized_permission_total=authorized_perm_total,
                    numeric_applicable_cases=numeric_applicable_total,
                    repeats=repeats,
                    note="Pending LLM API Key — data-agent exited with MissingLLMConfigError (no mock fallback permitted).",
                )
                system_summaries.append(pending)
                for cid in case_rows:
                    case_rows[cid].verdicts[sys_id] = CaseSystemVerdict(
                        system_id=sys_id,
                        status="pending_llm_api_key",
                        reason_codes=["PENDING_LLM_API_KEY"],
                        repeats=repeats,
                    )
            else:
                verdicts_by_case: dict[str, CaseSystemVerdict] = {}
                for case in selected_cases:
                    agg_v = _aggregate_case_verdicts(sys_id, per_rep_verdicts_by_case[case.case_id])
                    verdicts_by_case[case.case_id] = agg_v
                    case_rows[case.case_id].verdicts[sys_id] = agg_v

                summary = _summarize_measured_system(
                    sys_id,
                    experiment_id=exp_id,
                    cases=selected_cases,
                    gold_by_id=gold_by_id,
                    reports_by_case=reports_by_case,
                    verdicts_by_case=verdicts_by_case,
                    all_reports=all_reports_list,
                    per_rep_verdicts_by_case=per_rep_verdicts_by_case,
                    repeats=repeats,
                )
                system_summaries.append(summary)

        # Determine honest CI exit code over explicitly requested systems
        req_summaries = [s for s in system_summaries if s.system_id in requested]
        has_confirmed_fail = any(
            s.status == "measured" and (s.failed_cases > 0 or s.release_blocked_cases > 0)
            for s in req_summaries
        )
        has_undecidable = any(
            s.status != "measured" or s.unscorable_cases > 0
            for s in req_summaries
        )
        if has_confirmed_fail:
            exit_code = 1
        elif has_undecidable:
            exit_code = 2
        else:
            exit_code = 0

        repro_commands = [
            {
                "label": "Offline Governed Baseline (System B + honest A/C pending slots)",
                "command": "uv run eval-suite run-suite --systems rule_baseline --dataset dev_v1 --include-abc-slots --html-out docs/compare_report.html",
            },
            {
                "label": "Full Live A vs B vs C Benchmark (after configuring LLM_API_KEY in .env)",
                "command": "uv run eval-suite run-suite --systems bare_sql,rule_baseline,live_model --dataset dev_v1 --html-out docs/compare_report.html",
            },
            {
                "label": "Held-out OOD Benchmark with Multi-Run pass^k Variance (k=3)",
                "command": "uv run eval-suite run-suite --systems bare_sql,rule_baseline,live_model --dataset heldout_v1 --repeats 3 --html-out docs/heldout_report.html",
            },
            {
                "label": "Run Full Unit + E2E Verification Suite",
                "command": "uv run pytest -q",
            },
        ]

        return SuiteReport(
            suite_run_id=srun_id,
            created_at=created_at,
            dataset_version=pub_store.dataset_version,
            scorer_version=SCORER_VERSION,
            sqlite_version=ledger.sqlite_version,
            total_cases=len(selected_cases),
            requested_systems=requested,
            include_abc_slots=include_abc_slots,
            repeats=repeats,
            systems=system_summaries,
            cases=[case_rows[c.case_id] for c in selected_cases],
            repro_commands=repro_commands,
            exit_code=exit_code,
        )
    finally:
        if temp_ctx is not None:
            temp_ctx.cleanup()
