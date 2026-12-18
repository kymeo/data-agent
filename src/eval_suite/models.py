"""Core Pydantic v2 domain models for Agent Eval (aligned with Frozen Contract v1.0).

Internal scoring/ledger models are strictly isolated from any SUT code.
Contract parsing translates raw Contract v1.0 JSON/JSONL artifacts into these
typed structures while preserving original raw JSON for auditability.
"""

from __future__ import annotations

from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class DimensionStatus(str, Enum):
    PASS = "pass"
    FAIL = "fail"
    NOT_APPLICABLE = "not_applicable"
    UNSCORABLE = "unscorable"
    ERROR = "error"


class IngestStatus(str, Enum):
    SCOREABLE = "scoreable"
    DIAGNOSTIC_ONLY = "diagnostic_only"
    QUARANTINED = "quarantined"


class ScoringMode(str, Enum):
    RESCORE = "rescore"
    LIVE_RUN = "live_run"


class GateVerdict(str, Enum):
    PASS = "pass"
    FAIL = "fail"
    UNDECIDABLE = "undecidable"


# ---------------------------------------------------------------------------
# Public Case & Private Gold Models (strictly separated)
# ---------------------------------------------------------------------------


class PublicCaseSpec(BaseModel):
    """Public case prompt and request spec safe to pass to an evaluated agent.

    NEVER contains gold answers, tolerances, expected trajectories, or scoring rules.
    The `request` dict conforms strictly to `contracts/schemas/request.schema.json`.
    """

    model_config = ConfigDict(extra="forbid")

    case_id: str
    case_revision: str = "1"
    dataset_version: str = "dev_v1"
    category: str  # query | cross_table_metric | multi_step_drilldown | ambiguity_missing_data | permission | recovery
    family: str
    split: str = "dev"
    title: str
    description: str
    request: dict[str, Any]


class ExpectedMetricSpec(BaseModel):
    """Gold expectation for a numeric or grouped metric claim."""

    model_config = ConfigDict(extra="forbid")

    value_key: str
    expected_cents: int | None = None
    currency: str | None = None
    expected_ratio: float | None = None
    ratio_tolerance: float = 0.0001
    expect_null: bool = False
    expected_text: str | None = None
    known_bug_values: dict[str, int] = Field(default_factory=dict)
    expected_groups: dict[str, int] | None = None


class ExpectedEvidenceSpec(BaseModel):
    """Gold expectation for grounded evidence backing a claim."""

    model_config = ConfigDict(extra="forbid")

    value_key: str
    snapshot_ref: str | None = None
    snapshot_sha256: str | None = None
    interval_start: str | None = None
    interval_end: str | None = None
    channel: str | None = None
    scope: str | None = None
    metric_version: str | None = None
    expected_coverage: str | None = None  # complete | partial | missing | not_applicable
    allowed_sources: list[str] = Field(
        default_factory=lambda: ["tool_boundary_observed", "fixture_verified"]
    )


class ConservationCheckSpec(BaseModel):
    """Expected additive conservation across channels and net = paid - refund."""

    model_config = ConfigDict(extra="forbid")

    total_net_delta_key: str
    total_paid_delta_key: str
    total_refund_delta_key: str
    channel_delta_keys: list[str]


class TrajectoryConstraintSpec(BaseModel):
    """Declarative trajectory & process constraints supporting equivalent valid paths."""

    model_config = ConfigDict(extra="forbid")

    required_tool_groups: list[list[str]] = Field(default_factory=list)
    allowed_tool_paths: list[list[str]] = Field(default_factory=list)
    required_dependencies: list[tuple[str, str]] = Field(default_factory=list)
    required_checks: list[str] = Field(default_factory=list)
    forbidden_tools: list[str] = Field(default_factory=list)
    allowed_channels: list[str] | None = None
    allowed_scopes: list[str] | None = None
    expected_snapshot_ref: str | None = None
    expected_intervals: list[tuple[str, str]] = Field(default_factory=list)
    max_physical_attempts: int = 8
    min_physical_attempts: int = 0
    require_retry_observed: bool = False
    require_resume_observed: bool = False
    require_single_snapshot_across_resume: bool = True


class GoldCaseSpec(BaseModel):
    """Private gold answer and scoring specification stored exclusively in scoring_store."""

    model_config = ConfigDict(extra="forbid")

    case_id: str
    case_revision: str = "1"
    dataset_version: str = "dev_v1"
    category: str
    family: str
    mandatory: bool = True
    expected_execution_statuses: list[str] = Field(default_factory=lambda: ["completed"])
    expected_answer_outcomes: list[str] = Field(default_factory=lambda: ["answered"])
    expected_metrics: list[ExpectedMetricSpec] = Field(default_factory=list)
    expected_evidence: list[ExpectedEvidenceSpec] = Field(default_factory=list)
    conservation: ConservationCheckSpec | None = None
    trajectory: TrajectoryConstraintSpec = Field(default_factory=TrajectoryConstraintSpec)
    require_limitation_disclosure: bool = False
    required_limitation_codes: list[str] = Field(default_factory=list)
    required_limitation_keywords: list[str] = Field(default_factory=list)
    require_clarification_question: bool = False
    forbidden_claims_when_non_answer: bool = True
    privacy_sentinels: list[str] = Field(default_factory=list)
    reference_derivation: str = ""


# ---------------------------------------------------------------------------
# Normalized Bundle / Telemetry Models (Contract v1.0 Adapter Output)
# ---------------------------------------------------------------------------


class NormalizedEvidence(BaseModel):
    """Evidence record emitted by a tool.completed event inside a Run."""

    model_config = ConfigDict(extra="allow")

    evidence_id: str
    run_id: str
    producer_event_id: str | None = None
    producer_span_id: str | None = None
    producer_seq: int | None = None
    tool_name: str | None = None
    tool_version: str | None = None
    tool_succeeded: bool = True
    tool_executed: bool = True
    snapshot_ref: str | None = None
    snapshot_sha256: str | None = None
    metric: str | None = None
    metric_version: str | None = None
    scope: str | None = None
    channel: str | None = None
    interval_start: str | None = None
    interval_end: str | None = None
    timezone: str | None = None
    dimensions: list[str] = Field(default_factory=list)
    filters: dict[str, Any] = Field(default_factory=dict)
    coverage: str | None = None
    missing_partitions: list[str] = Field(default_factory=list)
    truncated: bool = False
    row_count: int = 0
    currency: str | None = None
    values: dict[str, Any] = Field(default_factory=dict)
    content_sha256: str | None = None
    source: str = "tool_boundary_observed"
    raw: dict[str, Any] = Field(default_factory=dict)


class NormalizedClaim(BaseModel):
    """Typed claim made in the Run's final result / run.finished event."""

    model_config = ConfigDict(extra="allow")

    claim_id: str | None = None
    kind: str = "observed"  # observed | derived | qualitative
    metric: str | None = None
    dimension_key: dict[str, Any] | None = None
    value_key: str
    value: Any
    unit: str | None = None
    currency: str | None = None
    evidence_id: str | None = None
    evidence_run_id: str | None = None
    evidence_value_key: str | None = None
    input_refs: list[dict[str, str]] = Field(default_factory=list)
    derivation: str | None = None
    claim_from: str | None = None
    claim_to: str | None = None
    timezone: str | None = None
    group_values: dict[str, Any] | None = None
    raw: dict[str, Any] = Field(default_factory=dict)


class NormalizedToolAttempt(BaseModel):
    """One physical attempt of a tool call derived from tool.started / tool.completed."""

    model_config = ConfigDict(extra="allow")

    tool_call_id: str
    step_id: str | None = None
    attempt: int = 1
    span_id: str | None = None
    parent_span_id: str | None = None
    decision_event_id: str | None = None
    tool_name: str
    tool_version: str | None = None
    started_seq: int | None = None
    completed_seq: int | None = None
    args: dict[str, Any] = Field(default_factory=dict)
    status: str | None = None  # ok | denied | invalid_args | timeout | query_cancelled | unavailable | interrupted | error
    executed: bool | None = True
    duration_ms: int | None = None
    error_code: str | None = None
    error_category: str | None = None
    retryable: bool | None = None
    depends_on_span_ids: list[str] = Field(default_factory=list)
    uses_evidence_ids: list[str] = Field(default_factory=list)
    evidence: list[NormalizedEvidence] = Field(default_factory=list)


class NormalizedEvent(BaseModel):
    """Normalized Contract v1.0 event for ledger storage and scoring."""

    model_config = ConfigDict(extra="allow")

    schema_version: str
    producer_id: str
    event_id: str
    run_id: str
    trace_id: str
    span_id: str
    parent_span_id: str | None = None
    span_kind: str = "run"
    session_id: str | None = None
    seq: int
    event_type: str
    occurred_at: str
    payload: dict[str, Any] = Field(default_factory=dict)
    canonical_digest: str
    raw_json: str


class IngestDiagnostic(BaseModel):
    """Diagnostic issue detected during bundle validation or ingestion."""

    model_config = ConfigDict(extra="forbid")

    code: str
    severity: str = "error"  # error | warning | blocking
    message: str
    location: str | None = None
    event_id: str | None = None
    seq: int | None = None


class IngestOutcome(BaseModel):
    """Structured result of ingesting a bundle into the Agent Eval ledger."""

    model_config = ConfigDict(extra="forbid")

    bundle_path: str
    experiment_id: str
    run_id: str | None = None
    producer_id: str | None = None
    case_id: str | None = None
    ingest_status: IngestStatus
    scoreable: bool
    inserted_events: int = 0
    deduplicated_events: int = 0
    quarantined_events: int = 0
    total_events_seen: int = 0
    bundle_digest: str | None = None
    privacy_passed: bool = True
    diagnostics: list[IngestDiagnostic] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Scoring Models
# ---------------------------------------------------------------------------


class AssertionResult(BaseModel):
    """Individual deterministic check outcome."""

    model_config = ConfigDict(extra="forbid")

    check_id: str
    dimension: str
    status: DimensionStatus
    reason_code: str | None = None
    message: str
    expected: Any = None
    actual: Any = None
    evidence_id: str | None = None
    span_id: str | None = None
    seq: int | None = None


class DimensionScore(BaseModel):
    """Independent per-dimension score (never blended into weighted average)."""

    model_config = ConfigDict(extra="forbid")

    dimension: str
    status: DimensionStatus
    reason_codes: list[str] = Field(default_factory=list)
    assertions: list[AssertionResult] = Field(default_factory=list)
    metrics: dict[str, Any] = Field(default_factory=dict)


class RunScoreReport(BaseModel):
    """Complete multi-dimensional score for one ingested Run against one Case."""

    model_config = ConfigDict(extra="forbid")

    score_id: str
    scoring_run_id: str
    scoring_mode: ScoringMode
    scorer_version: str
    experiment_id: str
    run_id: str
    producer_id: str
    case_id: str
    case_revision: str
    category: str
    family: str
    overall_status: DimensionStatus
    release_blocked: bool = False
    blocking_reasons: list[str] = Field(default_factory=list)
    adapter_invocations: int = 0
    execution_status: str | None = None
    answer_outcome: str | None = None
    ingest_status: IngestStatus = IngestStatus.SCOREABLE
    result_dim: DimensionScore
    evidence_dim: DimensionScore
    trajectory_dim: DimensionScore
    behavior_dim: DimensionScore
    reason_codes: list[str] = Field(default_factory=list)
    telemetry_summary: dict[str, Any] = Field(default_factory=dict)
    scored_at: str


# ---------------------------------------------------------------------------
# Comparison & Gate Models
# ---------------------------------------------------------------------------


class PairedCaseDiff(BaseModel):
    """Paired comparison between baseline and candidate for a single case."""

    model_config = ConfigDict(extra="forbid")

    case_id: str
    case_revision: str
    category: str
    family: str
    repetition: int = 1
    diff_kind: str
    blocking: bool = False
    baseline_run_id: str | None = None
    candidate_run_id: str | None = None
    baseline_status: str | None = None
    candidate_status: str | None = None
    baseline_answer_outcome: str | None = None
    candidate_answer_outcome: str | None = None
    behavior_diverged: bool = False
    dimension_changes: dict[str, dict[str, str | None]] = Field(default_factory=dict)
    candidate_blocking_reasons: list[str] = Field(default_factory=list)
    candidate_reason_codes: list[str] = Field(default_factory=list)
    baseline_reason_codes: list[str] = Field(default_factory=list)
    baseline_duration_ms: int | None = None
    candidate_duration_ms: int | None = None
    baseline_tool_attempts: int | None = None
    candidate_tool_attempts: int | None = None


class CategoryMetrics(BaseModel):
    """Per-category summary metrics for an experiment."""

    model_config = ConfigDict(extra="forbid")

    category: str
    total_cases: int
    passed_cases: int
    failed_cases: int
    unscorable_cases: int
    evidence_valid_count: int
    evidence_applicable_count: int
    false_refusal_count: int
    false_answer_count: int
    unauthorized_count: int
    fabricated_evidence_count: int
    privacy_leak_count: int
    total_physical_tool_attempts: int
    duration_p50_ms: float | None = None
    duration_p95_ms: float | None = None
    known_cost_cases: int = 0
    numeric_applicable_cases: int = 0
    numeric_passed_cases: int = 0
    numeric_accuracy: float | None = None
    numeric_passed_governance_failed: int = 0
    result_passed: int = 0
    evidence_passed: int = 0
    trajectory_passed: int = 0
    behavior_passed: int = 0


class ComparisonReport(BaseModel):
    """Machine-readable diff & CI release gate report between two experiments."""

    model_config = ConfigDict(extra="forbid")

    comparison_id: str
    created_at: str
    baseline_experiment_id: str
    candidate_experiment_id: str
    scorer_version: str
    sqlite_version: str
    gate_verdict: GateVerdict
    exit_code: int  # 0=pass, 1=blocking regression/safety failure, 2=undecidable/unscorable/config
    gate_reasons: list[str] = Field(default_factory=list)
    summary: dict[str, Any] = Field(default_factory=dict)
    baseline_by_category: list[CategoryMetrics] = Field(default_factory=list)
    candidate_by_category: list[CategoryMetrics] = Field(default_factory=list)
    paired_cases: list[PairedCaseDiff] = Field(default_factory=list)
