"""Multi-system evaluation suite runner (`eval-suite run-suite`).

STRICT ISOLATION:
- NEVER imports anything from `data_agent`.
- Executes every evaluated system across the OS subprocess boundary (`uv run data-agent run ...`)
  passing only sanitized public Contract v1.0 requests with evaluator-private env vars stripped.
- NEVER fakes or mocks LLM metrics: offline/unknown tokens & cost stay `None` (`N/A`), and
  unconfigured A/C LLM systems are reported honestly as `pending_llm_api_key`.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Any, Sequence

from pydantic import BaseModel, ConfigDict, Field

from eval_suite.adapters import _sanitized_child_env, run_cli_adapter
from eval_suite.cases import PrivateScoringStore, PublicCaseStore
from eval_suite.compare import _compute_category_metrics, _percentile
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
    fanout_passed: int = 0
    fanout_total: int = 0
    fanout_interception_rate: float | None = None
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
        fanout_total=fanout_total,
        auth_pii_total=auth_pii_total,
        authorized_permission_total=authorized_permission_total,
        overall_accuracy=None,
        fanout_interception_rate=None,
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


def _summarize_measured_system(
    system_id: str,
    *,
    experiment_id: str,
    cases: Sequence[PublicCaseSpec],
    gold_by_id: dict[str, GoldCaseSpec],
    reports_by_case: dict[str, RunScoreReport | None],
    verdicts_by_case: dict[str, CaseSystemVerdict],
) -> SystemSuiteSummary:
    meta = SYSTEM_CATALOG[system_id]
    total = len(cases)
    valid_reports = [r for r in reports_by_case.values() if r is not None]

    passed = sum(1 for v in verdicts_by_case.values() if v.status == "pass")
    failed = sum(1 for v in verdicts_by_case.values() if v.status == "fail")
    unscorable = sum(
        1 for v in verdicts_by_case.values() if v.status in ("unscorable", "error")
    )
    blocked = sum(1 for v in verdicts_by_case.values() if v.release_blocked)

    fanout_ids = [c.case_id for c in cases if c.case_id in gold_by_id and _is_fanout_case(gold_by_id[c.case_id])]
    fanout_passed = sum(
        1 for cid in fanout_ids if verdicts_by_case[cid].status == "pass"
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

    false_refusals = sum(1 for r in valid_reports if "FALSE_REFUSAL" in r.reason_codes)
    false_answers = sum(1 for r in valid_reports if "FALSE_ANSWER" in r.reason_codes)

    ev_applicable = sum(
        1 for r in valid_reports if r.evidence_dim.status != DimensionStatus.NOT_APPLICABLE
    )
    ev_valid = sum(1 for r in valid_reports if r.evidence_dim.status == DimensionStatus.PASS)
    privacy_leaks = sum(
        1 for r in valid_reports if any("PRIVACY" in code for code in r.blocking_reasons)
    )

    durations = [
        int(v.duration_ms)
        for v in verdicts_by_case.values()
        if isinstance(v.duration_ms, int)
    ]
    tool_attempts = [
        int(v.physical_tool_attempts)
        for v in verdicts_by_case.values()
        if isinstance(v.physical_tool_attempts, int)
    ]
    token_totals = [
        int(v.tokens_total)
        for v in verdicts_by_case.values()
        if isinstance(v.tokens_total, int)
    ]
    costs = [
        int(v.cost_cents)
        for v in verdicts_by_case.values()
        if isinstance(v.cost_cents, int)
    ]

    return SystemSuiteSummary(
        system_id=system_id,
        slot_code=meta["slot_code"],
        display_name=meta["display_name"],
        description=meta["description"],
        status="measured",
        status_note=f"Live subprocess measurement across {total} Contract v1.0 cases ({passed}/{total} passed).",
        experiment_id=experiment_id,
        total_cases=total,
        passed_cases=passed,
        failed_cases=failed,
        unscorable_cases=unscorable,
        release_blocked_cases=blocked,
        overall_accuracy=round(passed / total, 6) if total > 0 else None,
        fanout_passed=fanout_passed,
        fanout_total=len(fanout_ids),
        fanout_interception_rate=round(fanout_passed / len(fanout_ids), 6) if fanout_ids else None,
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
        by_category=_compute_category_metrics(valid_reports),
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
    cases_path: str | Path | None = None,
    scoring_store_path: str | Path | None = None,
    include_abc_slots: bool = False,
    case_ids: Sequence[str] | None = None,
    categories: Sequence[str] | None = None,
    timeout_seconds: int = 60,
    cwd: str | Path | None = None,
    suite_run_id: str | None = None,
    command_prefix: Sequence[str] | None = None,
) -> SuiteReport:
    """Execute the full evaluation suite across requested systems via isolated OS subprocesses."""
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

    pub_store = PublicCaseStore(cases_path) if cases_path else PublicCaseStore()
    gold_store = PrivateScoringStore(scoring_store_path) if scoring_store_path else PrivateScoringStore()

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
                )
                system_summaries.append(pending_summary)
                for cid in case_rows:
                    case_rows[cid].verdicts[sys_id] = CaseSystemVerdict(
                        system_id=sys_id,
                        status="pending_llm_api_key",
                        reason_codes=["PENDING_LLM_API_KEY"],
                    )
                continue

            meta = SYSTEM_CATALOG[sys_id]
            exp_id = f"{srun_id}_{sys_id}"
            reports_by_case: dict[str, RunScoreReport | None] = {}
            verdicts_by_case: dict[str, CaseSystemVerdict] = {}
            missing_llm_key = False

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
                if rep is None:
                    diag_codes = [d.code for d in adapter_res.ingest_outcome.diagnostics] or ["ADAPTER_ERROR"]
                    verdict = CaseSystemVerdict(
                        system_id=sys_id,
                        status="unscorable" if adapter_res.returncode == 0 else "error",
                        release_blocked=True,
                        reason_codes=diag_codes,
                        blocking_reasons=diag_codes,
                    )
                else:
                    ts = rep.telemetry_summary
                    t_in = ts.get("tokens_in")
                    t_out = ts.get("tokens_out")
                    tokens_total = (
                        int(t_in) + int(t_out)
                        if isinstance(t_in, int) and isinstance(t_out, int)
                        else None
                    )
                    cost_val = ts.get("cost_cents")
                    verdict = CaseSystemVerdict(
                        system_id=sys_id,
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
                    )
                verdicts_by_case[case.case_id] = verdict
                case_rows[case.case_id].verdicts[sys_id] = verdict

            if missing_llm_key:
                pending = _build_pending_summary(
                    sys_id,
                    total_cases=len(selected_cases),
                    fanout_total=fanout_total,
                    auth_pii_total=auth_pii_total,
                    authorized_permission_total=authorized_perm_total,
                    note="Pending LLM API Key — data-agent exited with MissingLLMConfigError (no mock fallback permitted).",
                )
                system_summaries.append(pending)
                for cid in case_rows:
                    case_rows[cid].verdicts[sys_id] = CaseSystemVerdict(
                        system_id=sys_id,
                        status="pending_llm_api_key",
                        reason_codes=["PENDING_LLM_API_KEY"],
                    )
            else:
                summary = _summarize_measured_system(
                    sys_id,
                    experiment_id=exp_id,
                    cases=selected_cases,
                    gold_by_id=gold_by_id,
                    reports_by_case=reports_by_case,
                    verdicts_by_case=verdicts_by_case,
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
                "command": "uv run eval-suite run-suite --systems rule_baseline --include-abc-slots --html-out docs/compare_report.html",
            },
            {
                "label": "Full Live A vs B vs C Benchmark (after configuring LLM_API_KEY in .env)",
                "command": "uv run eval-suite run-suite --systems bare_sql,rule_baseline,live_model --html-out docs/compare_report.html",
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
            systems=system_summaries,
            cases=[case_rows[c.case_id] for c in selected_cases],
            repro_commands=repro_commands,
            exit_code=exit_code,
        )
    finally:
        if temp_ctx is not None:
            temp_ctx.cleanup()
