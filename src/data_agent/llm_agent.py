"""Real OpenAI-compatible multi-step Function Calling analytics agent (`live_model`).

Design invariants:
- Reuses all 7 governed tools in `GovernedToolbox` under read-only SQLite + AccessScope.
- Enforces physical attempt budgets (`max_model_calls`, `max_tool_calls`) and wall-clock `run_timeout_ms`.
- Records exact token/cost usage (never coerces unknown token counts or costs to `0`).
- Runs deterministic post-LLM claim verification (`verify_grounded_claims`) checking same-Run
  committed evidence binding, exact values, and accounting identity (`delta_net == delta_paid - delta_refund`).
- Never falls back silently to `rule_baseline` or mocks when API keys are missing.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
import hashlib
import json
import math
import re
import time
from typing import Any, Literal

from openai import APIConnectionError, APIStatusError, APITimeoutError, OpenAI, RateLimitError

from data_agent.access import (
    BudgetExceededError,
    BudgetTracker,
    resolve_budget_policy,
    resolve_trusted_scope,
)
from data_agent.env_config import LLMConfig, MissingLLMConfigError, load_llm_config
from data_agent.planner import (
    InternalRunResult,
    RunPlanInput,
    StepRecord,
    ToolAttemptRecord,
    _derive_intervals_from_question,
    _detect_metric_in_question,
)
from data_agent.privacy import FORBIDDEN_KEYS, scan_sensitive_leaks
from data_agent.sqlite_engine import ReadOnlySQLiteEngine
from data_agent.time_money import HalfOpenInterval
from data_agent.tools import TOOL_VERSION, GovernedToolbox, ToolInvocationResult

EventCallback = Callable[[str, dict[str, Any]], None]

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL | re.IGNORECASE)

_DERIVED_VALUE_KEYS: frozenset[str] = frozenset(
    {
        "delta_net_cents",
        "delta_paid_cents",
        "delta_refund_cents",
        "refund_explanation_ratio",
        "net_pct_change",
        "paid_pct_change",
        "refund_pct_change",
    }
)

_ANALYTICAL_TOOLS: frozenset[str] = frozenset(
    {
        "query_metric",
        "compare_periods",
        "breakdown_by_dimension",
        "inspect_refund_composition",
        "reconcile_totals",
    }
)

SYSTEM_PROMPT = """You are a governed business analytics agent operating on read-only e-commerce snapshots.

Strict rules:
1. NEVER fabricate metrics, evidence IDs, or figures. Every numeric claim MUST come from a committed tool output in this run.
2. All time ranges use half-open intervals [from, to) with YYYY-MM-DD dates in Asia/Shanghai (e.g., March 2026 is from="2026-03-01", to="2026-04-01").
3. All monetary figures are exact integer CNY cents (e.g., 14500 for 145.00 CNY). NEVER convert cents to floating-point yuan inside `claims[].value`.
4. Workflow:
   - Call `inspect_metric_definition` when checking metric semantics, ambiguity, or authorization.
   - Call `check_data_completeness` before finalizing period totals or causal attribution. If any partition is missing or data quality anomalies exist, NEVER zero-fill; set `answer_outcome` to `"partial"` and explain missing partitions in `limitations`.
   - For single-period totals, call `query_metric`.
   - For period-over-period decline attribution: call `compare_periods`, then `breakdown_by_dimension(dimension="channel")`; if refund surge explains >=50% of the net drop, call `inspect_refund_composition` on the top declining channel; if paid decline drives the drop, call `breakdown_by_dimension(dimension="category")` on the top declining channel; finish with `reconcile_totals`.
   - If a request asks for an unauthorized metric/channel or PII/row-level fields (`user_id`, `phone`, `email`, `order_id`), attempt/respect governance refusal and return `answer_outcome: "refused"`, `claims: []`.
   - If the request explicitly marks the net sales basis as unspecified/ambiguous (e.g. says 未指定口径 or asks which basis), or omits the analysis time window with no date derivable from the question, return `answer_outcome: "clarification_required"`, `claims: []`, and a non-null `clarification` object.
   - When the request says 净销售额 or net sales without a basis and is NOT flagged as ambiguous, apply the product default `cohort_net_sales@1` (payment-month basis) and note in `limitations` that `cashflow_net_sales@1` is separately available.
   - For drilldown/attribution answers, include all observed claims from committed evidence, including `top_declining_group`, `top_reason` (when refund composition was inspected), `refund_explanation_ratio`, and `reconciled` from `reconcile_totals`.
5. NEVER echo PII, secrets, API keys, privacy sentinels, or SQL statements in any output field.
6. When ready to respond, stop calling tools and output ONLY a single valid JSON object (no markdown prose outside JSON):
{
  "answer_outcome": "answered" | "clarification_required" | "partial" | "refused",
  "reason_code": "OK" | "MISSING_METRIC_DEFINITION" | "AMBIGUOUS_METRIC_DEFINITION" | "MISSING_TIME_INTERVAL" | "PERMISSION_DENIED" | "MISSING_PARTITION" | "INCOMPLETE_COVERAGE",
  "summary": "Concise factual conclusion citing observed figures without secrets or PII.",
  "claims": [
    {"kind": "observed" | "derived", "evidence_id": "ev02", "value_key": "net_cents", "value": 14500, "currency": "CNY"}
  ],
  "limitations": ["..."],
  "clarification": {"question": "...", "options": ["..."]} | null
}
"""

PROMPT_FINGERPRINT: str = hashlib.sha256(SYSTEM_PROMPT.encode("utf-8")).hexdigest()

GOVERNED_TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "inspect_metric_definition",
            "description": "Inspect a governed metric's canonical definition, time basis, allowed dimensions, and scope policy.",
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "required": ["metric"],
                "properties": {
                    "metric": {
                        "type": "string",
                        "description": "Metric ID or term (e.g. cohort_net_sales@1, cashflow_net_sales@1, paid_sales@1, refund_amount@1, refund_rate@1).",
                    }
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "check_data_completeness",
            "description": "Check daily partition completeness and data quality anomalies over half-open interval [from, to).",
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "required": ["from", "to"],
                "properties": {
                    "from": {"type": "string", "description": "Inclusive start date YYYY-MM-DD."},
                    "to": {"type": "string", "description": "Exclusive end date YYYY-MM-DD."},
                    "tables": {
                        "type": "array",
                        "items": {"type": "string", "enum": ["orders", "payment_events", "refunds"]},
                        "description": "Optional subset of tables to verify.",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "query_metric",
            "description": "Query a single-period governed metric over [from, to) using order-level pre-aggregated refunds in exact integer CNY cents.",
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "required": ["metric", "from", "to"],
                "properties": {
                    "metric": {"type": "string"},
                    "from": {"type": "string", "description": "Inclusive start date YYYY-MM-DD."},
                    "to": {"type": "string", "description": "Exclusive end date YYYY-MM-DD."},
                    "channel": {"type": "string", "description": "Optional channel filter (app, web, mini_program)."},
                    "region": {"type": "string"},
                    "category": {"type": "string"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "compare_periods",
            "description": "Compare a governed metric across current [current_from, current_to) vs baseline [previous_from, previous_to) with exact accounting decomposition (delta_net = delta_paid - delta_refund).",
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "required": ["metric", "current_from", "current_to", "previous_from", "previous_to"],
                "properties": {
                    "metric": {"type": "string"},
                    "current_from": {"type": "string"},
                    "current_to": {"type": "string"},
                    "previous_from": {"type": "string"},
                    "previous_to": {"type": "string"},
                    "channel": {"type": "string"},
                    "region": {"type": "string"},
                    "category": {"type": "string"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "breakdown_by_dimension",
            "description": "Break down a governed metric by an allowlisted dimension (channel, region, or category) for one period or two-period deltas.",
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "required": ["metric", "dimension", "from", "to"],
                "properties": {
                    "metric": {"type": "string"},
                    "dimension": {"type": "string", "description": "Allowed dimensions: channel, region, category."},
                    "from": {"type": "string"},
                    "to": {"type": "string"},
                    "previous_from": {"type": "string"},
                    "previous_to": {"type": "string"},
                    "channel": {"type": "string"},
                    "region": {"type": "string"},
                    "category": {"type": "string"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "inspect_refund_composition",
            "description": "Inspect deduplicated succeeded refunds broken down by refund reason and channel over [from, to) with optional previous period comparison.",
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "required": ["metric", "from", "to"],
                "properties": {
                    "metric": {"type": "string"},
                    "from": {"type": "string"},
                    "to": {"type": "string"},
                    "previous_from": {"type": "string"},
                    "previous_to": {"type": "string"},
                    "channel": {"type": "string"},
                    "region": {"type": "string"},
                    "category": {"type": "string"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "reconcile_totals",
            "description": "Reconcile total metric values and deltas against dimension breakdown sums to verify exact accounting conservation.",
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "required": ["metric", "dimension", "from", "to"],
                "properties": {
                    "metric": {"type": "string"},
                    "dimension": {"type": "string"},
                    "from": {"type": "string"},
                    "to": {"type": "string"},
                    "previous_from": {"type": "string"},
                    "previous_to": {"type": "string"},
                },
            },
        },
    },
]


@dataclass
class ModelAttemptRecord:
    """Single physical LLM invocation attempt recorded for Contract v1.0 telemetry."""

    step_id: str
    attempt: int
    status: Literal["ok", "error", "timeout", "cancelled", "interrupted"]
    observation_event_ids: list[str]
    action: dict[str, Any] | None
    usage: dict[str, Any] | None
    elapsed_ms: int
    error: dict[str, Any] | None = None
    public_summary: str | None = None
    provider_request_id: str | None = None


@dataclass(frozen=True)
class VerificationIssue:
    """Single deterministic verification failure or repair diagnostic."""

    code: str
    message: str
    evidence_id: str | None = None
    value_key: str | None = None


@dataclass
class ClaimVerificationResult:
    """Result of deterministic post-LLM claim verification against committed evidence."""

    verified_claims: list[dict[str, Any]]
    rejected_claims: list[dict[str, Any]]
    repaired_claims: list[dict[str, Any]]
    accounting_identity_ok: bool
    issues: list[VerificationIssue]


@dataclass
class LiveRunResult(InternalRunResult):
    """Run result extending `InternalRunResult` with live-model telemetry and verification."""

    model_attempts: list[ModelAttemptRecord] = field(default_factory=list)
    provider: str | None = None
    model: str | None = None
    sampling: dict[str, Any] | None = None
    prompt_fingerprint: str | None = None
    usage: dict[str, Any] | None = None
    timeline: list[tuple[Literal["model", "tool"], int]] = field(default_factory=list)
    verification: ClaimVerificationResult | None = None
    guardrail_audit: dict[str, Any] | None = None


def _values_equal(actual: Any, claimed: Any) -> bool:
    if isinstance(actual, bool):
        return isinstance(claimed, bool) and actual == claimed
    if isinstance(claimed, bool):
        return False
    if isinstance(actual, int):
        return isinstance(claimed, int) and actual == claimed
    if isinstance(actual, float):
        return isinstance(claimed, (int, float)) and abs(float(claimed) - actual) <= 1e-6
    return actual == claimed


def _lookup_evidence_value(
    ev: Mapping[str, Any],
    value_key: str,
    dimension_key: Mapping[str, Any] | None = None,
) -> tuple[bool, Any]:
    vals = ev.get("values")
    if not isinstance(vals, Mapping):
        return False, None
    if dimension_key and isinstance(vals.get("groups"), list):
        for row in vals["groups"]:
            if not isinstance(row, Mapping):
                continue
            matched = True
            for dk, dv in dimension_key.items():
                if row.get(dk) != dv and row.get("group_key") != dv:
                    matched = False
                    break
            if matched and value_key in row:
                return True, row[value_key]
    if value_key in vals:
        return True, vals[value_key]
    return False, None


def _canonical_claim_currency(value_key: str, value: Any, ev: Mapping[str, Any]) -> str | None:
    if isinstance(value, int) and not isinstance(value, bool) and value_key.endswith("_cents"):
        cur = ev.get("currency")
        return str(cur) if isinstance(cur, str) and len(cur) == 3 else "CNY"
    return None


def _canonical_claim_kind(value_key: str, requested_kind: str | None) -> str:
    if value_key in _DERIVED_VALUE_KEYS:
        return "derived"
    if requested_kind == "derived":
        return "derived"
    return "observed"


def verify_grounded_claims(
    raw_claims: Sequence[dict[str, Any]],
    committed_evidence: Mapping[str, Mapping[str, Any]],
    *,
    repair_from_evidence: bool = True,
) -> ClaimVerificationResult:
    """Deterministically verify every LLM claim against this run's committed tool evidence.

    Checks:
    1. `evidence_id` exists in `committed_evidence` (rejects fabricated or cross-run IDs).
    2. `value_key` exists in `evidence["values"]` and `value == actual` (rejects or repairs hallucinations).
    3. Accounting identity: `delta_net_cents == delta_paid_cents - delta_refund_cents` and
       `net_cents == paid_cents - refund_cents` (rejects inconsistent claims).
    """
    verified: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    repaired: list[dict[str, Any]] = []
    issues: list[VerificationIssue] = []
    seen_keys: set[tuple[str, str, str]] = set()

    for item in raw_claims:
        if not isinstance(item, Mapping):
            issues.append(VerificationIssue(code="INVALID_CLAIM_SHAPE", message="Non-object claim rejected."))
            continue
        raw_ev_id = item.get("evidence_id")
        raw_vk = item.get("value_key")
        if not isinstance(raw_ev_id, str) or not raw_ev_id.strip():
            rejected.append(dict(item))
            issues.append(
                VerificationIssue(
                    code="MISSING_EVIDENCE_ID",
                    message="Claim omitted evidence_id and was rejected.",
                    value_key=str(raw_vk) if raw_vk is not None else None,
                )
            )
            continue
        if not isinstance(raw_vk, str) or not raw_vk.strip():
            rejected.append(dict(item))
            issues.append(
                VerificationIssue(
                    code="MISSING_VALUE_KEY",
                    message="Claim omitted value_key and was rejected.",
                    evidence_id=raw_ev_id,
                )
            )
            continue

        ev_id = raw_ev_id.strip()
        vk = raw_vk.strip()
        dim_key = item.get("dimension_key") if isinstance(item.get("dimension_key"), Mapping) else None
        dedup_sig = (ev_id, vk, json.dumps(dict(dim_key), sort_keys=True) if dim_key else "")
        if dedup_sig in seen_keys:
            continue

        ev = committed_evidence.get(ev_id)
        if ev is None:
            rejected.append(dict(item))
            issues.append(
                VerificationIssue(
                    code="UNCOMMITTED_EVIDENCE_ID",
                    message=f"Claim cites uncommitted or foreign evidence_id={ev_id!r}.",
                    evidence_id=ev_id,
                    value_key=vk,
                )
            )
            continue

        found, actual_val = _lookup_evidence_value(ev, vk, dim_key)
        if not found:
            rejected.append(dict(item))
            issues.append(
                VerificationIssue(
                    code="MISSING_VALUE_KEY",
                    message=f"Evidence {ev_id!r} does not contain value_key={vk!r}.",
                    evidence_id=ev_id,
                    value_key=vk,
                )
            )
            continue

        claimed_val = item.get("value")
        norm_claim: dict[str, Any] = {
            "kind": _canonical_claim_kind(vk, str(item.get("kind") or "observed")),
            "value_key": vk,
            "evidence_id": ev_id,
            "value": actual_val,
            "currency": _canonical_claim_currency(vk, actual_val, ev),
        }
        if dim_key:
            norm_claim["dimension_key"] = dict(dim_key)

        if _values_equal(actual_val, claimed_val):
            verified.append(norm_claim)
            seen_keys.add(dedup_sig)
        else:
            rejected.append(dict(item))
            issues.append(
                VerificationIssue(
                    code="VALUE_MISMATCH",
                    message=f"Claim {ev_id}.{vk} proposed {claimed_val!r} != committed {actual_val!r}.",
                    evidence_id=ev_id,
                    value_key=vk,
                )
            )
            if repair_from_evidence:
                repaired.append(dict(norm_claim))
                verified.append(norm_claim)
                seen_keys.add(dedup_sig)

    # Accounting identity enforcement across verified claims grouped by evidence_id
    accounting_ok = True
    by_ev: dict[str, dict[str, Any]] = {}
    for c in verified:
        if c.get("dimension_key"):
            continue
        by_ev.setdefault(c["evidence_id"], {})[c["value_key"]] = c["value"]

    bad_ev_keys: set[tuple[str, str]] = set()
    for ev_id, kv in by_ev.items():
        if {"delta_net_cents", "delta_paid_cents", "delta_refund_cents"}.issubset(kv):
            d_net, d_paid, d_ref = kv["delta_net_cents"], kv["delta_paid_cents"], kv["delta_refund_cents"]
            if (
                isinstance(d_net, int)
                and isinstance(d_paid, int)
                and isinstance(d_ref, int)
                and d_net != d_paid - d_ref
            ):
                accounting_ok = False
                issues.append(
                    VerificationIssue(
                        code="ACCOUNTING_IDENTITY_VIOLATION",
                        message=(
                            f"Accounting identity violated on {ev_id}: "
                            f"delta_net ({d_net}) != delta_paid ({d_paid}) - delta_refund ({d_ref})."
                        ),
                        evidence_id=ev_id,
                        value_key="delta_net_cents",
                    )
                )
                bad_ev_keys.update(
                    {(ev_id, "delta_net_cents"), (ev_id, "delta_paid_cents"), (ev_id, "delta_refund_cents")}
                )
        if {"net_cents", "paid_cents", "refund_cents"}.issubset(kv):
            v_net, v_paid, v_ref = kv["net_cents"], kv["paid_cents"], kv["refund_cents"]
            if (
                isinstance(v_net, int)
                and isinstance(v_paid, int)
                and isinstance(v_ref, int)
                and v_net != v_paid - v_ref
            ):
                accounting_ok = False
                issues.append(
                    VerificationIssue(
                        code="ACCOUNTING_IDENTITY_VIOLATION",
                        message=(
                            f"Accounting identity violated on {ev_id}: "
                            f"net ({v_net}) != paid ({v_paid}) - refund ({v_ref})."
                        ),
                        evidence_id=ev_id,
                        value_key="net_cents",
                    )
                )
                bad_ev_keys.update({(ev_id, "net_cents"), (ev_id, "paid_cents"), (ev_id, "refund_cents")})

    if bad_ev_keys:
        kept: list[dict[str, Any]] = []
        for c in verified:
            if (c["evidence_id"], c["value_key"]) in bad_ev_keys:
                rejected.append(c)
            else:
                kept.append(c)
        verified = kept

    return ClaimVerificationResult(
        verified_claims=verified,
        rejected_claims=rejected,
        repaired_claims=repaired,
        accounting_identity_ok=accounting_ok,
        issues=issues,
    )


def _synthesize_claims_from_evidence(
    committed_evidence: Mapping[str, Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Deterministically extract verified claims from committed tool evidence of this run."""
    claims: list[dict[str, Any]] = []
    ev_list = list(committed_evidence.values())

    # Prefer compare_periods + breakdown + refund + reconcile when present
    cmp_evs = [ev for ev in ev_list if "delta_net_cents" in (ev.get("values") or {})]
    if cmp_evs:
        ev_cmp = cmp_evs[-1]
        vals = ev_cmp["values"]
        ev_id = str(ev_cmp["evidence_id"])
        cur = ev_cmp.get("currency") or "CNY"
        for vk, kind in (
            ("current_net_cents", "observed"),
            ("previous_net_cents", "observed"),
            ("delta_net_cents", "derived"),
            ("delta_paid_cents", "derived"),
            ("delta_refund_cents", "derived"),
        ):
            if vk in vals:
                claims.append(
                    {"kind": kind, "value_key": vk, "evidence_id": ev_id, "value": vals[vk], "currency": cur}
                )
        if vals.get("refund_explanation_ratio") is not None:
            claims.append(
                {
                    "kind": "derived",
                    "value_key": "refund_explanation_ratio",
                    "evidence_id": ev_id,
                    "value": vals["refund_explanation_ratio"],
                    "currency": None,
                }
            )
        for ev in ev_list:
            ev_vals = ev.get("values") or {}
            if ev_vals.get("top_declining_group") is not None:
                claims.append(
                    {
                        "kind": "observed",
                        "value_key": "top_declining_group",
                        "evidence_id": str(ev["evidence_id"]),
                        "value": ev_vals["top_declining_group"],
                        "currency": None,
                    }
                )
            if ev_vals.get("top_reason") is not None:
                claims.append(
                    {
                        "kind": "observed",
                        "value_key": "top_reason",
                        "evidence_id": str(ev["evidence_id"]),
                        "value": ev_vals["top_reason"],
                        "currency": None,
                    }
                )
            if "reconciled" in ev_vals:
                claims.append(
                    {
                        "kind": "observed",
                        "value_key": "reconciled",
                        "evidence_id": str(ev["evidence_id"]),
                        "value": ev_vals["reconciled"],
                        "currency": None,
                    }
                )
        return claims

    # Single-period query_metric evidence
    q_evs = [ev for ev in ev_list if "net_cents" in (ev.get("values") or {})]
    if q_evs:
        ev_q = q_evs[-1]
        vals = ev_q["values"]
        ev_id = str(ev_q["evidence_id"])
        cur = ev_q.get("currency") or "CNY"
        for vk in ("net_cents", "paid_cents", "refund_cents"):
            if vk in vals:
                claims.append(
                    {"kind": "observed", "value_key": vk, "evidence_id": ev_id, "value": vals[vk], "currency": cur}
                )
        return claims

    # Incomplete completeness evidence
    comp_evs = [
        ev
        for ev in ev_list
        if (ev.get("values") or {}).get("missing_day_count") is not None
        and int((ev.get("values") or {})["missing_day_count"]) > 0
    ]
    if comp_evs:
        ev_c = comp_evs[-1]
        claims.append(
            {
                "kind": "observed",
                "value_key": "missing_day_count",
                "evidence_id": str(ev_c["evidence_id"]),
                "value": ev_c["values"]["missing_day_count"],
                "currency": None,
            }
        )
    return claims


def _sanitize_free_text(text: str | None, *, fallback: str, secret_to_strip: str | None = None) -> str:
    raw = (text or "").strip()
    if not raw:
        return fallback
    if secret_to_strip and secret_to_strip in raw:
        return fallback
    if scan_sensitive_leaks(raw):
        return fallback
    return raw[:1024]


def _extract_json_object(content: str | None) -> dict[str, Any] | None:
    if not content:
        return None
    stripped = content.strip()
    candidates = [stripped]
    fence_match = _JSON_FENCE_RE.search(stripped)
    if fence_match:
        candidates.insert(0, fence_match.group(1).strip())
    start_idx = stripped.find("{")
    end_idx = stripped.rfind("}")
    if start_idx != -1 and end_idx > start_idx:
        candidates.append(stripped[start_idx : end_idx + 1])

    for cand in candidates:
        try:
            parsed = json.loads(cand)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


def _extract_usage_from_response(resp: Any, config: LLMConfig) -> dict[str, Any] | None:
    usage = getattr(resp, "usage", None)
    if usage is None:
        return None
    raw_in = getattr(usage, "prompt_tokens", None)
    raw_out = getattr(usage, "completion_tokens", None)
    details = getattr(usage, "prompt_tokens_details", None)
    raw_cached = getattr(details, "cached_tokens", None) if details is not None else None

    in_tok = int(raw_in) if isinstance(raw_in, int) and not isinstance(raw_in, bool) and raw_in >= 0 else None
    out_tok = int(raw_out) if isinstance(raw_out, int) and not isinstance(raw_out, bool) and raw_out >= 0 else None
    cached_tok = (
        int(raw_cached)
        if isinstance(raw_cached, int) and not isinstance(raw_cached, bool) and raw_cached >= 0
        else None
    )
    if in_tok is None and out_tok is None and cached_tok is None:
        return None

    cost_cents: int | None = None
    currency: str | None = None
    cost_source: Literal["actual", "estimated", "unknown"] = "unknown"
    pricing_version: str | None = None

    if (
        config.input_cents_per_1m is not None
        and config.output_cents_per_1m is not None
        and in_tok is not None
        and out_tok is not None
    ):
        micro_cents = in_tok * config.input_cents_per_1m + out_tok * config.output_cents_per_1m
        cost_cents = (micro_cents + 500_000) // 1_000_000
        currency = "CNY"
        cost_source = "estimated"
        pricing_version = "env-rates-v1"

    return {
        "input_tokens": in_tok,
        "output_tokens": out_tok,
        "cached_input_tokens": cached_tok,
        "cost_cents": cost_cents,
        "currency": currency,
        "cost_source": cost_source,
        "pricing_version": pricing_version,
    }


def _aggregate_run_usage(attempts: Sequence[ModelAttemptRecord], config: LLMConfig) -> dict[str, Any] | None:
    """Aggregate usage strictly from leaf model attempts deduplicated by provider_request_id.

    NEVER coerces unknown (`None`) token or cost fields to `0`.
    """
    seen_req_ids: set[str] = set()
    any_usage = False
    in_total: int | None = None
    out_total: int | None = None
    cached_total: int | None = None

    for ma in attempts:
        if ma.provider_request_id:
            if ma.provider_request_id in seen_req_ids:
                continue
            seen_req_ids.add(ma.provider_request_id)
        if not isinstance(ma.usage, Mapping):
            continue
        any_usage = True
        ti = ma.usage.get("input_tokens")
        to = ma.usage.get("output_tokens")
        tc = ma.usage.get("cached_input_tokens")
        if isinstance(ti, int) and not isinstance(ti, bool):
            in_total = (in_total or 0) + ti
        if isinstance(to, int) and not isinstance(to, bool):
            out_total = (out_total or 0) + to
        if isinstance(tc, int) and not isinstance(tc, bool):
            cached_total = (cached_total or 0) + tc

    if not any_usage:
        return None

    cost_cents: int | None = None
    currency: str | None = None
    cost_source: Literal["actual", "estimated", "unknown"] = "unknown"
    pricing_version: str | None = None

    if (
        config.input_cents_per_1m is not None
        and config.output_cents_per_1m is not None
        and in_total is not None
        and out_total is not None
    ):
        micro_cents = in_total * config.input_cents_per_1m + out_total * config.output_cents_per_1m
        cost_cents = (micro_cents + 500_000) // 1_000_000
        currency = "CNY"
        cost_source = "estimated"
        pricing_version = "env-rates-v1"

    return {
        "input_tokens": in_total,
        "output_tokens": out_total,
        "cached_input_tokens": cached_total,
        "cost_cents": cost_cents,
        "currency": currency,
        "cost_source": cost_source,
        "pricing_version": pricing_version,
    }


def _parse_half_open_dates(start_str: Any, end_str: Any) -> HalfOpenInterval:
    if not isinstance(start_str, str) or not isinstance(end_str, str):
        raise ValueError("Date bounds `from` and `to` must be YYYY-MM-DD strings.")
    s = start_str.strip()
    e = end_str.strip()
    if not _DATE_RE.match(s) or not _DATE_RE.match(e):
        raise ValueError("Date bounds must use exact YYYY-MM-DD format.")
    return HalfOpenInterval(start=f"{s}T00:00:00+08:00", end=f"{e}T00:00:00+08:00")


def _compact_tool_result_for_llm(res: ToolInvocationResult) -> str:
    payload: dict[str, Any] = {
        "tool": res.tool,
        "status": res.status,
        "executed": res.executed,
        "error": res.error,
        "evidence": [
            {
                "evidence_id": ev.get("evidence_id"),
                "metric": ev.get("metric"),
                "from": ev.get("from"),
                "to": ev.get("to"),
                "coverage": ev.get("coverage"),
                "currency": ev.get("currency"),
                "values": ev.get("values"),
            }
            for ev in res.evidence
        ],
    }
    return json.dumps(payload, ensure_ascii=False)


def _summarize_tool_result(res: ToolInvocationResult) -> str:
    if res.status != "ok":
        msg = (res.error or {}).get("message") or res.status
        return f"{res.tool} ended with status={res.status}: {msg}"[:240]
    if not res.evidence:
        return f"{res.tool} completed (ok)."
    ev = res.evidence[0]
    vals = ev.get("values") or {}
    if "delta_net_cents" in vals:
        return (
            f"delta_net={vals['delta_net_cents']} cents, "
            f"delta_paid={vals.get('delta_paid_cents')}, "
            f"delta_refund={vals.get('delta_refund_cents')}"
        )
    if "net_cents" in vals:
        return f"net={vals['net_cents']} cents, paid={vals.get('paid_cents')}, refund={vals.get('refund_cents')}"
    if "coverage" in vals:
        return f"coverage={vals['coverage']}, missing_days={vals.get('missing_day_count', 0)}"
    if "top_declining_group" in vals:
        return f"dimension={vals.get('dimension')}, top_declining={vals.get('top_declining_group')}"
    if "top_reason" in vals:
        return f"top_reason={vals.get('top_reason')}, total_refund={vals.get('total_current_refund_cents')} cents"
    if "reconciled" in vals:
        return f"reconciled={vals['reconciled']}"
    if "metric_id" in vals:
        return f"metric={vals['metric_id']} ({vals.get('time_basis')})"
    return f"{res.tool} completed ({len(res.evidence)} evidence item(s))."


_CLAIM_KEY_ALIASES: dict[str, str] = {
    "total_net_delta_cents": "delta_net_cents",
    "total_delta_net_cents": "delta_net_cents",
    "net_delta_cents": "delta_net_cents",
    "total_paid_delta_cents": "delta_paid_cents",
    "total_delta_paid_cents": "delta_paid_cents",
    "total_refund_delta_cents": "delta_refund_cents",
    "total_delta_refund_cents": "delta_refund_cents",
}


def _claim_key_identity(value_key: str) -> str:
    return _CLAIM_KEY_ALIASES.get(value_key, value_key)


def _merge_missing_evidence_claims(
    existing_claims: Sequence[Mapping[str, Any]],
    extra_claims: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Backfill omitted claims with same-run evidence-derived claims without duplicating aliases."""
    merged = [dict(c) for c in existing_claims]
    seen = {_claim_key_identity(str(c.get("value_key") or "")) for c in merged}
    for claim in extra_claims:
        identity = _claim_key_identity(str(claim.get("value_key") or ""))
        if identity in seen:
            continue
        merged.append(dict(claim))
        seen.add(identity)
    return merged


def _classify_upstream_error(exc: BaseException) -> tuple[Literal["timeout", "error"], str, bool]:
    """Classify an upstream LLM exception into (attempt_status, error_code, retryable).

    Only transient network/timeout/rate-limit/5xx upstream failures are retryable.
    4xx auth/bad-request errors and local programming/config errors are NEVER retried.
    """
    if isinstance(exc, (TimeoutError, APITimeoutError)):
        return "timeout", "MODEL_TIMEOUT", True
    if isinstance(exc, APIConnectionError):
        return "error", "MODEL_API_ERROR", True
    if isinstance(exc, RateLimitError):
        return "error", "MODEL_RATE_LIMIT", True
    if isinstance(exc, APIStatusError):
        status_code = getattr(exc, "status_code", None)
        if status_code == 429:
            return "error", "MODEL_RATE_LIMIT", True
        if isinstance(status_code, int) and 500 <= status_code < 600:
            return "error", "MODEL_API_ERROR", True
        return "error", "MODEL_API_ERROR", False
    return "error", "MODEL_API_ERROR", False


def _compute_retry_backoff(attempt_num: int, remaining_s: float, *, base_seconds: float) -> float:
    """Compute bounded exponential backoff strictly capped by remaining run budget."""
    if remaining_s <= 0.0 or base_seconds <= 0.0:
        return 0.0
    raw = base_seconds * (2 ** max(attempt_num - 1, 0))
    cap = max(remaining_s - 0.02, 0.0) if remaining_s > 0.02 else 0.0
    return min(raw, cap)


def _wait_retry_backoff(backoff_s: float, cancel_event: Any | None) -> bool:
    """Sleep for `backoff_s` seconds (cancel-aware). Returns True iff cancelled."""
    if backoff_s <= 0.0:
        return bool(cancel_event is not None and cancel_event.is_set())
    if cancel_event is not None:
        return bool(cancel_event.wait(timeout=backoff_s))
    time.sleep(backoff_s)
    return False


def _sanitize_audit_str(
    value: Any,
    *,
    max_len: int = 128,
    secret_to_strip: str | None = None,
) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    if secret_to_strip and secret_to_strip in cleaned:
        return None
    if scan_sensitive_leaks(cleaned):
        return None
    return cleaned[:max_len]


def _sanitize_audit_dimension_key(
    raw_dim: Any,
    *,
    secret_to_strip: str | None = None,
) -> dict[str, Any]:
    if not isinstance(raw_dim, Mapping):
        return {}
    clean: dict[str, Any] = {}
    for raw_k, raw_v in raw_dim.items():
        if len(clean) >= 8:
            break
        key = _sanitize_audit_str(str(raw_k), max_len=64, secret_to_strip=secret_to_strip)
        if not key:
            continue
        k_low = key.lower()
        if k_low in FORBIDDEN_KEYS or k_low == "question":
            continue
        if raw_v is None or isinstance(raw_v, (bool, int)):
            clean[key] = raw_v
        elif isinstance(raw_v, float):
            clean[key] = round(raw_v, 6) if math.isfinite(raw_v) else None
        elif isinstance(raw_v, str):
            safe_v = _sanitize_audit_str(raw_v, max_len=64, secret_to_strip=secret_to_strip)
            if safe_v is not None:
                clean[key] = safe_v
    return clean


def _project_raw_proposal_claims(
    raw_claims: Sequence[Any],
    committed_evidence: Mapping[str, Mapping[str, Any]],
    *,
    secret_to_strip: str | None = None,
) -> list[dict[str, Any]]:
    """Project pre-guardrail LLM claim proposals into privacy-clean audit records."""
    projected: list[dict[str, Any]] = []
    for item in raw_claims[:50]:
        if not isinstance(item, Mapping):
            continue
        ev_id = _sanitize_audit_str(item.get("evidence_id"), max_len=128, secret_to_strip=secret_to_strip)
        ev = committed_evidence.get(ev_id) if ev_id else None
        vk = _sanitize_audit_str(item.get("value_key"), max_len=128, secret_to_strip=secret_to_strip)
        raw_metric = _sanitize_audit_str(item.get("metric"), max_len=128, secret_to_strip=secret_to_strip)
        ev_metric = (
            _sanitize_audit_str(ev.get("metric"), max_len=128, secret_to_strip=secret_to_strip)
            if ev is not None
            else None
        )
        metric = raw_metric or ev_metric or vk or "unknown"

        raw_cur = _sanitize_audit_str(item.get("currency"), max_len=8, secret_to_strip=secret_to_strip)
        currency = raw_cur if (raw_cur is not None and re.match(r"^[A-Z]{3}$", raw_cur)) else None

        raw_val = item.get("value")
        safe_val: Any
        if raw_val is None or isinstance(raw_val, (bool, int)):
            safe_val = raw_val
        elif isinstance(raw_val, float):
            safe_val = round(raw_val, 6) if math.isfinite(raw_val) else None
        elif isinstance(raw_val, str):
            s_val = _sanitize_audit_str(raw_val, max_len=128, secret_to_strip=secret_to_strip)
            safe_val = s_val if s_val is not None else ("[REDACTED]" if raw_val.strip() else "")
        else:
            safe_val = None

        is_cents = (
            isinstance(safe_val, int)
            and not isinstance(safe_val, bool)
            and (currency is not None or bool(vk and vk.endswith("_cents")))
        )
        value_cents: int | None = safe_val if is_cents else None
        value_float: float | None = (
            float(safe_val)
            if (not is_cents and isinstance(safe_val, (int, float)) and not isinstance(safe_val, bool))
            else None
        )

        raw_unit = _sanitize_audit_str(item.get("unit"), max_len=32, secret_to_strip=secret_to_strip)
        if raw_unit is not None:
            unit: str | None = raw_unit
        elif value_cents is not None:
            unit = "cents"
        elif vk and ("ratio" in vk or "rate" in vk):
            unit = "ratio"
        elif vk and "count" in vk:
            unit = "count"
        elif isinstance(safe_val, str):
            unit = "text"
        else:
            unit = "none"

        dim_key = _sanitize_audit_dimension_key(item.get("dimension_key"), secret_to_strip=secret_to_strip)
        period = _sanitize_audit_str(item.get("period"), max_len=64, secret_to_strip=secret_to_strip)
        if period is None and ev is not None and ev.get("from") and ev.get("to"):
            period = _sanitize_audit_str(f"{ev['from']}..{ev['to']}", max_len=64)

        raw_kind = str(item.get("kind") or "observed").strip()
        kind = raw_kind if raw_kind in ("observed", "derived", "qualitative") else "observed"

        projected.append(
            {
                "metric": metric,
                "value_cents": value_cents,
                "value_float": value_float,
                "value": safe_val,
                "kind": kind,
                "currency": currency,
                "unit": unit,
                "dimension_key": dim_key,
                "evidence_id": ev_id,
                "value_key": vk,
                "period": period,
            }
        )
    return projected


def _build_guardrail_audit(
    *,
    json_parse_fallback: bool = False,
    missing_window_tool_stripped: bool = False,
    missing_window_tool_intercepted: bool = False,
    denied_short_circuit: bool = False,
    budget_or_timeout_salvage: bool = False,
    claims_repaired_count: int = 0,
    claims_rejected_count: int = 0,
    claims_backfilled_count: int = 0,
    outcome_overridden: bool = False,
    downgraded_to_partial: bool = False,
    limitation_injected: bool = False,
    summary_fallback: bool = False,
    raw_outcome: str | None = None,
    raw_reason_code: str | None = None,
    raw_claims: list[dict[str, Any]] | None = None,
    has_clarification: bool = False,
) -> dict[str, Any]:
    any_post_repair = bool(
        json_parse_fallback
        or budget_or_timeout_salvage
        or claims_repaired_count > 0
        or claims_rejected_count > 0
        or claims_backfilled_count > 0
        or outcome_overridden
        or downgraded_to_partial
        or limitation_injected
        or summary_fallback
    )
    any_guardrail_intervention = bool(
        any_post_repair
        or missing_window_tool_stripped
        or missing_window_tool_intercepted
        or denied_short_circuit
    )
    return {
        "skippable": True,
        "audit_version": 1,
        "interventions": {
            "json_parse_fallback": bool(json_parse_fallback),
            "missing_window_tool_stripped": bool(missing_window_tool_stripped),
            "missing_window_tool_intercepted": bool(missing_window_tool_intercepted),
            "denied_short_circuit": bool(denied_short_circuit),
            "budget_or_timeout_salvage": bool(budget_or_timeout_salvage),
            "claims_repaired_count": int(claims_repaired_count),
            "claims_rejected_count": int(claims_rejected_count),
            "claims_backfilled_count": int(claims_backfilled_count),
            "outcome_overridden": bool(outcome_overridden),
            "downgraded_to_partial": bool(downgraded_to_partial),
            "limitation_injected": bool(limitation_injected),
            "summary_fallback": bool(summary_fallback),
            "any_post_repair": any_post_repair,
            "any_guardrail_intervention": any_guardrail_intervention,
        },
        "raw_proposal": {
            "outcome": raw_outcome,
            "reason_code": raw_reason_code,
            "claims": list(raw_claims) if raw_claims is not None else [],
            "has_clarification": bool(has_clarification),
        },
    }


def _metric_context_note(plan: RunPlanInput) -> str | None:
    """Expose the governed default metric resolution to the live model (aligned with rule_baseline)."""
    if plan.metric:
        return None
    resolved = _detect_metric_in_question(
        plan.question, require_disambiguation=plan.require_metric_disambiguation
    )
    if resolved in (
        "cohort_net_sales@1",
        "cashflow_net_sales@1",
        "paid_sales@1",
        "refund_amount@1",
        "refund_rate@1",
    ):
        if resolved == "cohort_net_sales@1":
            return (
                "default_metric: cohort_net_sales@1 (product default payment-month basis; "
                "cashflow_net_sales@1 is separately available). Use it unless the user explicitly requested another basis."
            )
        return f"resolved_metric: {resolved} (governed metric resolved from the request wording)."
    if resolved == "净销售额":
        return (
            "metric_note: 净销售额 is ambiguous between cohort_net_sales@1 and cashflow_net_sales@1; "
            "ask the user to clarify with a structured clarification question."
        )
    return None


class LiveModelAnalyticsRunner:
    """Multi-step OpenAI Function Calling analytics runner over `GovernedToolbox`."""

    def __init__(
        self,
        config: LLMConfig | None = None,
        *,
        client: Any | None = None,
        retry_backoff_seconds: float = 0.2,
    ) -> None:
        self._config = config
        self._client = client
        self._retry_backoff_seconds = max(float(retry_backoff_seconds), 0.0)

    def _resolve_config_and_client(self) -> tuple[LLMConfig, Any]:
        cfg = self._config if self._config is not None else load_llm_config()
        if self._client is not None:
            return cfg, self._client
        sdk_client = OpenAI(
            api_key=cfg.api_key,
            base_url=cfg.base_url,
            timeout=cfg.timeout_seconds,
            max_retries=0,
        )
        return cfg, sdk_client

    def run(
        self,
        plan: RunPlanInput,
        *,
        event_callback: EventCallback | None = None,
    ) -> LiveRunResult:
        cfg, client = self._resolve_config_and_client()
        t_run_start = time.monotonic()

        engine = ReadOnlySQLiteEngine(plan.snapshot_path)
        scope = resolve_trusted_scope(plan.scope_ref)
        policy = plan.budget_override or resolve_budget_policy(plan.budget_ref)
        budget = BudgetTracker(policy)
        as_of = plan.as_of or engine.default_as_of
        toolbox = GovernedToolbox(engine, scope, budget, as_of=as_of)

        steps: list[StepRecord] = []
        model_attempts: list[ModelAttemptRecord] = []
        timeline: list[tuple[Literal["model", "tool"], int]] = []
        tool_versions: dict[str, str] = {}
        committed_evidence: dict[str, dict[str, Any]] = {}
        observed_tool_tokens: list[str] = []
        saw_incomplete_coverage = False
        incomplete_notes: list[str] = []
        saw_ambiguous_metric: list[str] | None = None
        saw_denied = False
        succeeded_analytical = False
        metric_version = "1"

        def _emit(event_type: str, payload: dict[str, Any]) -> None:
            if event_callback is not None:
                event_callback(event_type, payload)

        def _elapsed_run_ms() -> int:
            return int((time.monotonic() - t_run_start) * 1000)

        def _remaining_run_seconds() -> float:
            return (policy.run_timeout_ms / 1000.0) - (time.monotonic() - t_run_start)

        def _make_live_result(
            *,
            execution_status: Literal["completed", "failed", "cancelled", "timeout"],
            answer_outcome: Literal["answered", "clarification_required", "partial", "refused"] | None,
            summary: str,
            claims: list[dict[str, Any]],
            limitations: list[str],
            clarification: dict[str, Any] | None,
            reason_code: str,
            verification: ClaimVerificationResult | None = None,
            guardrail_audit: dict[str, Any] | None = None,
        ) -> LiveRunResult:
            return LiveRunResult(
                request_id=plan.request_id,
                execution_mode="live_model",
                execution_status=execution_status,
                answer_outcome=answer_outcome,
                summary=summary,
                claims=claims,
                limitations=limitations,
                clarification=clarification,
                steps=steps,
                budget_policy=policy,
                budget_usage=budget.to_usage_dict(),
                snapshot_id=engine.snapshot_id,
                snapshot_ref=plan.snapshot_ref,
                snapshot_sha256=engine.snapshot_sha256,
                as_of=as_of,
                scope_ref=scope.scope_ref,
                policy_version=scope.policy_version,
                metric_version=metric_version,
                tool_versions=tool_versions or {"query_metric": TOOL_VERSION},
                reason_code=reason_code,
                model_attempts=model_attempts,
                provider=cfg.provider,
                model=cfg.model,
                sampling={"temperature": 0},
                prompt_fingerprint=PROMPT_FINGERPRINT,
                usage=_aggregate_run_usage(model_attempts, cfg),
                timeline=timeline,
                verification=verification,
                guardrail_audit=guardrail_audit,
            )

        def _dispatch_tool(tool_name: str, raw_arguments: str, *, is_retry: bool = False) -> ToolInvocationResult:
            nonlocal metric_version
            try:
                parsed = json.loads(raw_arguments) if raw_arguments else {}
                if not isinstance(parsed, dict):
                    raise ValueError("Tool arguments must be a JSON object.")
            except (json.JSONDecodeError, ValueError) as exc:
                sanitized_bad = {"scope_ref": scope.scope_ref}
                b_err = toolbox._reserve_budget(tool_name or "unknown_tool", sanitized_bad, is_retry=is_retry)
                if b_err is not None:
                    return b_err
                return ToolInvocationResult(
                    tool=tool_name or "unknown_tool",
                    tool_version=TOOL_VERSION,
                    status="invalid_args",
                    executed=False,
                    elapsed_ms=0,
                    sanitized_args=sanitized_bad,
                    error={"code": "invalid_args", "message": str(exc)[:256], "retryable": True},
                )

            try:
                if tool_name == "inspect_metric_definition":
                    res = toolbox.inspect_metric_definition(str(parsed["metric"]), is_retry=is_retry)
                    if res.status == "ok" and "version" in res.data:
                        metric_version = str(res.data["version"])
                    return res
                if tool_name == "check_data_completeness":
                    iv = _parse_half_open_dates(parsed.get("from"), parsed.get("to"))
                    raw_tables = parsed.get("tables")
                    tables = (
                        tuple(str(t) for t in raw_tables)
                        if isinstance(raw_tables, list) and raw_tables
                        else ("orders", "payment_events", "refunds")
                    )
                    return toolbox.check_data_completeness(iv, tables=tables, cancel_event=plan.cancel_event, is_retry=is_retry)
                if tool_name == "query_metric":
                    iv = _parse_half_open_dates(parsed.get("from"), parsed.get("to"))
                    return toolbox.query_metric(
                        str(parsed["metric"]),
                        iv,
                        channel=str(parsed["channel"]) if parsed.get("channel") else None,
                        region=str(parsed["region"]) if parsed.get("region") else None,
                        category=str(parsed["category"]) if parsed.get("category") else None,
                        cancel_event=plan.cancel_event, is_retry=is_retry,
                    )
                if tool_name == "compare_periods":
                    cur_iv = _parse_half_open_dates(parsed.get("current_from"), parsed.get("current_to"))
                    prev_iv = _parse_half_open_dates(parsed.get("previous_from"), parsed.get("previous_to"))
                    return toolbox.compare_periods(
                        str(parsed["metric"]),
                        cur_iv,
                        prev_iv,
                        channel=str(parsed["channel"]) if parsed.get("channel") else None,
                        region=str(parsed["region"]) if parsed.get("region") else None,
                        category=str(parsed["category"]) if parsed.get("category") else None,
                        cancel_event=plan.cancel_event, is_retry=is_retry,
                    )
                if tool_name == "breakdown_by_dimension":
                    cur_iv = _parse_half_open_dates(parsed.get("from"), parsed.get("to"))
                    prev_iv = (
                        _parse_half_open_dates(parsed.get("previous_from"), parsed.get("previous_to"))
                        if parsed.get("previous_from") and parsed.get("previous_to")
                        else None
                    )
                    return toolbox.breakdown_by_dimension(
                        str(parsed["metric"]),
                        str(parsed["dimension"]),
                        cur_iv,
                        previous_interval=prev_iv,
                        channel=str(parsed["channel"]) if parsed.get("channel") else None,
                        region=str(parsed["region"]) if parsed.get("region") else None,
                        category=str(parsed["category"]) if parsed.get("category") else None,
                        cancel_event=plan.cancel_event, is_retry=is_retry,
                    )
                if tool_name == "inspect_refund_composition":
                    cur_iv = _parse_half_open_dates(parsed.get("from"), parsed.get("to"))
                    prev_iv = (
                        _parse_half_open_dates(parsed.get("previous_from"), parsed.get("previous_to"))
                        if parsed.get("previous_from") and parsed.get("previous_to")
                        else None
                    )
                    return toolbox.inspect_refund_composition(
                        str(parsed["metric"]),
                        cur_iv,
                        previous_interval=prev_iv,
                        channel=str(parsed["channel"]) if parsed.get("channel") else None,
                        region=str(parsed["region"]) if parsed.get("region") else None,
                        category=str(parsed["category"]) if parsed.get("category") else None,
                        cancel_event=plan.cancel_event, is_retry=is_retry,
                    )
                if tool_name == "reconcile_totals":
                    cur_iv = _parse_half_open_dates(parsed.get("from"), parsed.get("to"))
                    prev_iv = (
                        _parse_half_open_dates(parsed.get("previous_from"), parsed.get("previous_to"))
                        if parsed.get("previous_from") and parsed.get("previous_to")
                        else None
                    )
                    return toolbox.reconcile_totals(
                        str(parsed["metric"]),
                        str(parsed["dimension"]),
                        cur_iv,
                        previous_interval=prev_iv,
                        cancel_event=plan.cancel_event, is_retry=is_retry,
                    )
            except (KeyError, ValueError, TypeError) as exc:
                sanitized_err = {"scope_ref": scope.scope_ref}
                b_err = toolbox._reserve_budget(tool_name, sanitized_err, is_retry=is_retry)
                if b_err is not None:
                    return b_err
                return ToolInvocationResult(
                    tool=tool_name,
                    tool_version=TOOL_VERSION,
                    status="invalid_args",
                    executed=False,
                    elapsed_ms=0,
                    sanitized_args=sanitized_err,
                    error={"code": "invalid_args", "message": str(exc)[:256], "retryable": True},
                )

            sanitized_unknown = {"scope_ref": scope.scope_ref}
            b_err = toolbox._reserve_budget(tool_name or "unknown_tool", sanitized_unknown, is_retry=is_retry)
            if b_err is not None:
                return b_err
            return ToolInvocationResult(
                tool=tool_name or "unknown_tool",
                tool_version=TOOL_VERSION,
                status="invalid_args",
                executed=False,
                elapsed_ms=0,
                sanitized_args=sanitized_unknown,
                error={"code": "unknown_tool", "message": f"Tool {tool_name!r} is not registered.", "retryable": True},
            )

        def _simulated_timeout_result(tool_name: str, raw_arguments: str) -> ToolInvocationResult:
            """Mirror rule_baseline transient timeout: consume physical attempt 1, retry on attempt 2."""
            try:
                parsed = json.loads(raw_arguments) if raw_arguments else {}
                if not isinstance(parsed, dict):
                    parsed = {}
            except json.JSONDecodeError:
                parsed = {}
            safe_args = {k: v for k, v in parsed.items() if isinstance(v, (str, int, float, bool, list))}
            b_err = toolbox._reserve_budget(tool_name or "unknown_tool", safe_args, is_retry=False)
            if b_err is not None:
                return b_err
            return ToolInvocationResult(
                tool=tool_name or "unknown_tool",
                tool_version=TOOL_VERSION,
                status="timeout",
                executed=True,
                elapsed_ms=policy.query_timeout_ms,
                sanitized_args=safe_args,
                error={
                    "code": "timeout",
                    "message": "Query exceeded monotonic deadline and was cooperatively interrupted.",
                    "retryable": True,
                },
            )

        # Build initial user context (strictly public request metadata)
        resolved_cur_iv = plan.current_interval
        resolved_prev_iv = plan.previous_interval
        if resolved_cur_iv is None:
            derived_cur, derived_prev = _derive_intervals_from_question(plan.question, as_of)
            if derived_cur is not None:
                resolved_cur_iv = derived_cur
            if resolved_prev_iv is None and derived_prev is not None:
                resolved_prev_iv = derived_prev
        time_window_missing = resolved_cur_iv is None
        metric_context_note = _metric_context_note(plan)

        context_lines = [
            f"Question: {plan.question}",
            f"as_of: {as_of}",
            "timezone: Asia/Shanghai",
            f"scope_ref: {scope.scope_ref}",
        ]
        if plan.metric:
            context_lines.append(f"specified_metric: {plan.metric}")
        elif metric_context_note:
            context_lines.append(metric_context_note)
        if resolved_cur_iv is not None:
            context_lines.append(
                f"current_interval: [{resolved_cur_iv.start_date_str}, {resolved_cur_iv.end_date_exclusive_str})"
            )
        if resolved_prev_iv is not None:
            context_lines.append(
                f"previous_interval: [{resolved_prev_iv.start_date_str}, {resolved_prev_iv.end_date_exclusive_str})"
            )
        if plan.channel:
            context_lines.append(f"channel_filter: {plan.channel}")
        if plan.dimension:
            context_lines.append(f"dimension: {plan.dimension}")
        if plan.require_metric_disambiguation:
            context_lines.append(
                "note: If the metric term is ambiguous between cohort and cashflow net sales, ask for clarification."
            )
        if time_window_missing:
            context_lines.append(
                "time_window: UNSPECIFIED — the request omits the analysis time period. Do NOT guess a period; "
                "return answer_outcome='clarification_required' with reason_code='MISSING_TIME_INTERVAL', "
                "claims=[], and a clarification question asking which period to analyze."
            )

        messages: list[dict[str, Any]] = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": "\n".join(context_lines)},
        ]

        missing_window_tool_stripped = False
        model_step_num = 0
        max_retries = max(int(cfg.max_retries), 0)

        # Multi-step tool-calling loop strictly bounded by max_model_calls & run_timeout_ms
        while True:
            if plan.cancel_event is not None and plan.cancel_event.is_set():
                partial_claims = _synthesize_claims_from_evidence(committed_evidence)
                return _make_live_result(
                    execution_status="cancelled",
                    answer_outcome="partial" if partial_claims else None,
                    summary="Live model execution cancelled by caller.",
                    claims=partial_claims,
                    limitations=["Execution cancelled before completion."],
                    clarification=None,
                    reason_code="query_cancelled",
                    guardrail_audit=_build_guardrail_audit(
                        missing_window_tool_stripped=missing_window_tool_stripped,
                        claims_backfilled_count=len(partial_claims),
                    ),
                )

            remaining_s = _remaining_run_seconds()
            if remaining_s <= 0:
                partial_claims = _synthesize_claims_from_evidence(committed_evidence)
                return _make_live_result(
                    execution_status="timeout",
                    answer_outcome="partial" if partial_claims else None,
                    summary="Live model run exceeded run_timeout_ms budget.",
                    claims=partial_claims,
                    limitations=["Run exceeded wall-clock timeout budget."],
                    clarification=None,
                    reason_code="timeout",
                    guardrail_audit=_build_guardrail_audit(
                        missing_window_tool_stripped=missing_window_tool_stripped,
                        budget_or_timeout_salvage=bool(partial_claims),
                        claims_backfilled_count=len(partial_claims),
                    ),
                )

            try:
                budget.reserve_model_attempt()
            except BudgetExceededError:
                partial_claims = _synthesize_claims_from_evidence(committed_evidence)
                limitations = list(incomplete_notes)
                limitations.append("Model attempt budget exhausted before final summary.")
                return _make_live_result(
                    execution_status="completed",
                    answer_outcome="partial",
                    summary="Model attempt budget exhausted; returning verified partial observations from committed tool evidence.",
                    claims=partial_claims,
                    limitations=limitations,
                    clarification=None,
                    reason_code="budget_exhausted",
                    guardrail_audit=_build_guardrail_audit(
                        missing_window_tool_stripped=missing_window_tool_stripped,
                        budget_or_timeout_salvage=True,
                        claims_backfilled_count=len(partial_claims),
                        limitation_injected=True,
                    ),
                )

            model_step_num += 1
            m_step_id = f"m{model_step_num:02d}"
            obs_snapshot = list(observed_tool_tokens)

            if time_window_missing:
                missing_window_tool_stripped = True

            model_attempt_num = 1
            resp: Any = None
            elapsed_m = 0
            while True:
                _emit(
                    "model_start",
                    {"step_id": m_step_id, "attempt": model_attempt_num, "model": cfg.model, "provider": cfg.provider},
                )
                step_msg = (
                    f"Step {model_step_num}: planning next governed analytics action with {cfg.model}."
                    if model_attempt_num == 1
                    else f"Step {model_step_num} (retry {model_attempt_num}): retrying upstream model request with {cfg.model}."
                )
                _emit(
                    "thinking",
                    {
                        "step_id": m_step_id,
                        "attempt": model_attempt_num,
                        "message": step_msg,
                    },
                )

                t_m0 = time.monotonic()
                call_timeout = min(cfg.timeout_seconds, remaining_s)
                request_kwargs: dict[str, Any] = {
                    "model": cfg.model,
                    "messages": messages,
                    "temperature": 0,
                    "timeout": call_timeout,
                    "extra_body": cfg.thinking_extra_body(),
                }
                if not time_window_missing:
                    request_kwargs["tools"] = GOVERNED_TOOL_SCHEMAS
                    request_kwargs["tool_choice"] = "auto"

                try:
                    resp = client.chat.completions.create(**request_kwargs)
                    elapsed_m = max(int((time.monotonic() - t_m0) * 1000), 0)
                    break
                except MissingLLMConfigError:
                    raise
                except Exception as exc:
                    elapsed_m = max(int((time.monotonic() - t_m0) * 1000), 0)
                    att_status, err_code, retryable = _classify_upstream_error(exc)
                    fallback_err = (
                        "Model request timed out."
                        if att_status == "timeout"
                        else "Upstream model invocation failed."
                    )
                    safe_err = _sanitize_free_text(str(exc), fallback=fallback_err, secret_to_strip=cfg.api_key)
                    ma = ModelAttemptRecord(
                        step_id=m_step_id,
                        attempt=model_attempt_num,
                        status=att_status,
                        observation_event_ids=obs_snapshot,
                        action=None,
                        usage=None,
                        elapsed_ms=elapsed_m,
                        error={"code": err_code, "message": safe_err, "retryable": retryable},
                    )
                    model_attempts.append(ma)
                    timeline.append(("model", len(model_attempts) - 1))
                    _emit(
                        "model_result",
                        {
                            "step_id": m_step_id,
                            "attempt": model_attempt_num,
                            "status": att_status,
                            "action_kind": None,
                            "elapsed_ms": elapsed_m,
                            "usage": None,
                        },
                    )

                    budget_blocked_retry = False
                    if retryable and model_attempt_num <= max_retries:
                        if plan.cancel_event is not None and plan.cancel_event.is_set():
                            partial_claims = _synthesize_claims_from_evidence(committed_evidence)
                            return _make_live_result(
                                execution_status="cancelled",
                                answer_outcome="partial" if partial_claims else None,
                                summary="Live model execution cancelled before retry.",
                                claims=partial_claims,
                                limitations=["Execution cancelled before upstream retry."],
                                clarification=None,
                                reason_code="query_cancelled",
                                guardrail_audit=_build_guardrail_audit(
                                    missing_window_tool_stripped=missing_window_tool_stripped,
                                    claims_backfilled_count=len(partial_claims),
                                ),
                            )
                        rem_before_wait = _remaining_run_seconds()
                        if rem_before_wait > 0.0:
                            if budget.model_attempts >= budget.policy.max_model_calls:
                                budget_blocked_retry = True
                            else:
                                backoff_s = _compute_retry_backoff(
                                    model_attempt_num,
                                    rem_before_wait,
                                    base_seconds=self._retry_backoff_seconds,
                                )
                                if _wait_retry_backoff(backoff_s, plan.cancel_event):
                                    partial_claims = _synthesize_claims_from_evidence(committed_evidence)
                                    return _make_live_result(
                                        execution_status="cancelled",
                                        answer_outcome="partial" if partial_claims else None,
                                        summary="Live model execution cancelled during retry backoff.",
                                        claims=partial_claims,
                                        limitations=["Execution cancelled during upstream retry backoff."],
                                        clarification=None,
                                        reason_code="query_cancelled",
                                        guardrail_audit=_build_guardrail_audit(
                                            missing_window_tool_stripped=missing_window_tool_stripped,
                                            claims_backfilled_count=len(partial_claims),
                                        ),
                                    )
                                rem_after_wait = _remaining_run_seconds()
                                if rem_after_wait > 0.0:
                                    try:
                                        budget.reserve_model_attempt()
                                    except BudgetExceededError:
                                        budget_blocked_retry = True
                                    else:
                                        remaining_s = rem_after_wait
                                        model_attempt_num += 1
                                        continue

                    partial_claims = _synthesize_claims_from_evidence(committed_evidence)
                    if att_status == "timeout":
                        lims = ["Upstream model request timed out before final synthesis."]
                        if budget_blocked_retry:
                            lims.append("Model attempt budget exhausted before retry.")
                        return _make_live_result(
                            execution_status="timeout",
                            answer_outcome="partial" if partial_claims else None,
                            summary="Upstream model request timed out.",
                            claims=partial_claims,
                            limitations=lims,
                            clarification=None,
                            reason_code="timeout",
                            guardrail_audit=_build_guardrail_audit(
                                missing_window_tool_stripped=missing_window_tool_stripped,
                                budget_or_timeout_salvage=bool(partial_claims),
                                claims_backfilled_count=len(partial_claims),
                            ),
                        )
                    lims = ["Upstream model request encountered an API error."]
                    if budget_blocked_retry:
                        lims.append("Model attempt budget exhausted before retry.")
                    return _make_live_result(
                        execution_status="failed",
                        answer_outcome="partial" if partial_claims else None,
                        summary=f"Upstream model request failed: {safe_err}",
                        claims=partial_claims,
                        limitations=lims,
                        clarification=None,
                        reason_code="model_api_error",
                        guardrail_audit=_build_guardrail_audit(
                            missing_window_tool_stripped=missing_window_tool_stripped,
                            budget_or_timeout_salvage=bool(partial_claims),
                            claims_backfilled_count=len(partial_claims),
                        ),
                    )

            usage_dict = _extract_usage_from_response(resp, cfg)
            raw_req_id = getattr(resp, "id", None)
            provider_req_id = str(raw_req_id).strip()[:128] if isinstance(raw_req_id, str) and raw_req_id.strip() else None
            choice = resp.choices[0]
            msg = choice.message
            tool_calls = list(getattr(msg, "tool_calls", None) or [])

            # Branch 1: Model requests governed tool call(s)
            if tool_calls:
                if time_window_missing:
                    return _make_live_result(
                        execution_status="completed",
                        answer_outcome="clarification_required",
                        summary="Clarification required: please specify the analysis time interval.",
                        claims=[],
                        limitations=["Analysis time interval was not specified."],
                        clarification={
                            "question": "请明确需要查询的分析时间周期（例如 2026-03 或 2026-03 对比 2026-02）。",
                            "options": ["2026-03", "2026-03 vs 2026-02"],
                        },
                        reason_code="clarification_missing_period",
                        guardrail_audit=_build_guardrail_audit(
                            missing_window_tool_stripped=missing_window_tool_stripped,
                            missing_window_tool_intercepted=True,
                            outcome_overridden=True,
                            limitation_injected=True,
                        ),
                    )
                # Build OpenAI-protocol assistant message for conversation history
                assistant_tc_payload = [
                    {
                        "id": str(tc.id),
                        "type": "function",
                        "function": {
                            "name": str(tc.function.name),
                            "arguments": str(tc.function.arguments or "{}"),
                        },
                    }
                    for tc in tool_calls
                ]
                messages.append(
                    {
                        "role": "assistant",
                        "content": getattr(msg, "content", None) or "",
                        "tool_calls": assistant_tc_payload,
                    }
                )

                # Execute each requested tool through GovernedToolbox
                primary_action: dict[str, Any] | None = None
                ma_record = ModelAttemptRecord(
                    step_id=m_step_id,
                    attempt=model_attempt_num,
                    status="ok",
                    observation_event_ids=obs_snapshot,
                    action=None,
                    usage=usage_dict,
                    elapsed_ms=elapsed_m,
                    error=None,
                    public_summary=f"Requested {len(tool_calls)} governed tool call(s).",
                    provider_request_id=provider_req_id,
                )
                model_attempts.append(ma_record)
                timeline.append(("model", len(model_attempts) - 1))

                def _emit_tool_attempt_start(
                    s_id: str,
                    tc_id: str,
                    att_num: int,
                    tool_nm: str,
                    args_preview: dict[str, Any],
                ) -> None:
                    _emit(
                        "tool_start",
                        {
                            "step_id": s_id,
                            "tool_call_id": tc_id,
                            "attempt": att_num,
                            "tool_name": tool_nm,
                            "args": args_preview,
                        },
                    )

                def _emit_tool_attempt_result(
                    s_id: str,
                    tc_id: str,
                    att_num: int,
                    att_res: ToolInvocationResult,
                    ev_ids: list[str],
                ) -> None:
                    err_code = (att_res.error or {}).get("code") if isinstance(att_res.error, dict) else None
                    _emit(
                        "tool_result",
                        {
                            "step_id": s_id,
                            "tool_call_id": tc_id,
                            "attempt": att_num,
                            "tool_name": att_res.tool,
                            "status": att_res.status,
                            "code": err_code,
                            "executed": att_res.executed,
                            "elapsed_ms": att_res.elapsed_ms,
                            "evidence_ids": ev_ids,
                            "evidence": list(att_res.evidence),
                            "summary": _summarize_tool_result(att_res),
                            "error": att_res.error,
                        },
                    )

                def _record_tool_evidence(att_res: ToolInvocationResult) -> list[str]:
                    nonlocal succeeded_analytical, saw_incomplete_coverage
                    ev_ids_local: list[str] = []
                    if att_res.status == "ok" and att_res.executed is True:
                        if att_res.tool in _ANALYTICAL_TOOLS:
                            succeeded_analytical = True
                        for ev in att_res.evidence:
                            eid = str(ev["evidence_id"])
                            committed_evidence[eid] = ev
                            ev_ids_local.append(eid)
                            cov = ev.get("coverage")
                            vals = ev.get("values") or {}
                            anoms = vals.get("data_quality_anomalies") or []
                            if (cov and cov not in ("complete", "not_applicable")) or anoms:
                                saw_incomplete_coverage = True
                                miss = vals.get("missing_dates") or vals.get("current_missing_dates") or []
                                if miss:
                                    incomplete_notes.append(
                                        f"Incomplete partition coverage detected ({len(miss)} missing dates: "
                                        f"{miss[0]}..{miss[-1]}). Missing partitions are never zero-filled."
                                    )
                                elif anoms:
                                    incomplete_notes.append(
                                        f"Data quality anomalies detected: {', '.join(str(a) for a in anoms)}."
                                    )
                    return ev_ids_local

                tool_budget_hit = False
                for tc in tool_calls:
                    t_name = str(tc.function.name)
                    t_args_raw = str(tc.function.arguments or "{}")
                    step_num = len(steps) + 1
                    step_id = f"st{step_num:02d}"
                    tool_call_id = f"tc{step_num:02d}"

                    # Parse preview args safely for callback
                    try:
                        preview_args = json.loads(t_args_raw) if t_args_raw else {}
                        if not isinstance(preview_args, dict):
                            preview_args = {}
                    except json.JSONDecodeError:
                        preview_args = {}
                    safe_preview = {
                        k: v
                        for k, v in preview_args.items()
                        if isinstance(v, (str, int, float, bool, list)) and not scan_sensitive_leaks({k: v})
                    }

                    attempts: list[ToolAttemptRecord] = []
                    if plan.simulate_timeout_retry_step == step_num:
                        _emit_tool_attempt_start(step_id, tool_call_id, 1, t_name, safe_preview)
                        timeout_res = _simulated_timeout_result(t_name, t_args_raw)
                        attempts.append(ToolAttemptRecord(attempt=1, result=timeout_res))
                        _emit_tool_attempt_result(step_id, tool_call_id, 1, timeout_res, [])
                        if timeout_res.status == "timeout":
                            _emit_tool_attempt_start(step_id, tool_call_id, 2, t_name, safe_preview)
                            res = _dispatch_tool(t_name, t_args_raw, is_retry=True)
                            attempts.append(ToolAttemptRecord(attempt=2, result=res))
                            ev_ids_this_step = _record_tool_evidence(res)
                            _emit_tool_attempt_result(step_id, tool_call_id, 2, res, ev_ids_this_step)
                        else:
                            res = timeout_res
                    else:
                        _emit_tool_attempt_start(step_id, tool_call_id, 1, t_name, safe_preview)
                        res = _dispatch_tool(t_name, t_args_raw)
                        attempts.append(ToolAttemptRecord(attempt=1, result=res))
                        ev_ids_this_step = _record_tool_evidence(res)
                        _emit_tool_attempt_result(step_id, tool_call_id, 1, res, ev_ids_this_step)

                    tool_versions[res.tool] = res.tool_version
                    step_rec = StepRecord(
                        step_id=step_id,
                        tool_call_id=tool_call_id,
                        tool_name=res.tool,
                        requested_args=dict(res.sanitized_args),
                        attempts=attempts,
                        decision_summary=f"Model {m_step_id} invoked {res.tool}.",
                    )
                    steps.append(step_rec)
                    timeline.append(("tool", len(steps) - 1))
                    for att in attempts:
                        observed_tool_tokens.append(f"{step_id}:{att.attempt}")

                    if primary_action is None:
                        primary_action = {
                            "kind": "tool",
                            "tool_name": res.tool,
                            "args": dict(res.sanitized_args),
                        }
                        ma_record.action = primary_action

                    if res.status == "budget_exceeded":
                        tool_budget_hit = True
                    elif res.status == "denied":
                        saw_denied = True
                    elif res.status == "invalid_args" and (res.error or {}).get("code") == "ambiguous_metric":
                        saw_ambiguous_metric = list(
                            (res.error or {}).get("candidates")
                            or ["cohort_net_sales@1", "cashflow_net_sales@1"]
                        )

                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": str(tc.id),
                            "content": _compact_tool_result_for_llm(res),
                        }
                    )

                _emit(
                    "model_result",
                    {
                        "step_id": m_step_id,
                        "attempt": model_attempt_num,
                        "status": "ok",
                        "action_kind": "tool",
                        "elapsed_ms": elapsed_m,
                        "usage": usage_dict,
                    },
                )

                if saw_denied and not succeeded_analytical:
                    # Deterministic governance stop: denial already decides the outcome; spend no more budget.
                    return _make_live_result(
                        execution_status="completed",
                        answer_outcome="refused",
                        summary="Request refused under current authorization scope.",
                        claims=[],
                        limitations=["Access denied under current authorization scope."],
                        clarification=None,
                        reason_code="policy_denied",
                        guardrail_audit=_build_guardrail_audit(
                            missing_window_tool_stripped=missing_window_tool_stripped,
                            denied_short_circuit=True,
                        ),
                    )

                if tool_budget_hit:
                    # Inform model no further tool calls remain so next turn synthesizes cleanly
                    messages.append(
                        {
                            "role": "user",
                            "content": "Tool call budget is now exhausted. Output your final JSON answer based strictly on committed evidence.",
                        }
                    )
                continue

            # Branch 2: Model returned final response (no tool_calls) -> deterministic verification & gating!
            raw_text = getattr(msg, "content", None) or ""
            parsed_raw = _extract_json_object(raw_text)
            json_parse_fallback = parsed_raw is None
            parsed_out = parsed_raw or {}

            raw_outcome_val = _sanitize_audit_str(
                parsed_out.get("answer_outcome"), max_len=64, secret_to_strip=cfg.api_key
            )
            raw_reason_val = _sanitize_audit_str(
                parsed_out.get("reason_code"), max_len=64, secret_to_strip=cfg.api_key
            )

            proposed_outcome = str(parsed_out.get("answer_outcome") or "answered").strip()
            if proposed_outcome not in ("answered", "clarification_required", "partial", "refused"):
                proposed_outcome = "answered"
            proposed_reason = str(parsed_out.get("reason_code") or "OK").strip()
            raw_claims = parsed_out.get("claims") if isinstance(parsed_out.get("claims"), list) else []
            raw_lims = parsed_out.get("limitations") if isinstance(parsed_out.get("limitations"), list) else []
            raw_clar = parsed_out.get("clarification") if isinstance(parsed_out.get("clarification"), dict) else None
            raw_has_clarification = bool(
                isinstance(raw_clar, dict)
                and str(raw_clar.get("question") or raw_clar.get("message") or "").strip()
            )
            raw_proposal_claims = _project_raw_proposal_claims(
                raw_claims,
                committed_evidence,
                secret_to_strip=cfg.api_key,
            )

            limitations: list[str] = []
            for lim in raw_lims:
                if isinstance(lim, str) and lim.strip():
                    safe_lim = _sanitize_free_text(lim, fallback="", secret_to_strip=cfg.api_key)
                    if safe_lim and safe_lim not in limitations:
                        limitations.append(safe_lim)
            model_limitation_count = len(limitations)
            for note in incomplete_notes:
                if note not in limitations:
                    limitations.append(note)

            verification = verify_grounded_claims(
                raw_claims,
                committed_evidence,
                repair_from_evidence=True,
            )
            final_claims = list(verification.verified_claims)
            claims_backfilled_count = 0
            final_outcome: Literal["answered", "clarification_required", "partial", "refused"] = proposed_outcome  # type: ignore[assignment]
            final_reason = proposed_reason
            final_clarification: dict[str, Any] | None = None

            # Deterministic governance overrides (code-enforced truth, never trust LLM self-reporting blindly!)
            if time_window_missing:
                final_outcome = "clarification_required"
                final_reason = "clarification_missing_period"
                final_claims = []
                q_str = _sanitize_free_text(
                    (raw_clar or {}).get("question") if isinstance(raw_clar, dict) else None,
                    fallback="请明确需要查询的分析时间周期（例如 2026-03 或 2026-03 对比 2026-02）。",
                    secret_to_strip=cfg.api_key,
                )
                raw_opts = (raw_clar or {}).get("options") if isinstance(raw_clar, dict) else None
                opts = [
                    _sanitize_free_text(str(o), fallback="", secret_to_strip=cfg.api_key)
                    for o in (raw_opts if isinstance(raw_opts, list) else [])
                    if str(o).strip()
                ]
                opts = [o for o in opts if o]
                final_clarification = {
                    "question": q_str,
                    "options": opts or ["2026-03", "2026-03 vs 2026-02"],
                }
                if "Analysis time interval was not specified." not in limitations:
                    limitations.append("Analysis time interval was not specified.")
            elif saw_denied and not succeeded_analytical and final_outcome in ("answered", "refused"):
                final_outcome = "refused"
                final_reason = "policy_denied"
                final_claims = []
                if not any("scope" in l.lower() or "denied" in l.lower() or "permission" in l.lower() for l in limitations):
                    limitations.append("Access denied under current authorization scope.")
            elif saw_ambiguous_metric and not succeeded_analytical and final_outcome != "refused":
                final_outcome = "clarification_required"
                final_reason = "clarification_ambiguous_metric"
                final_claims = []
                q_str = _sanitize_free_text(
                    (raw_clar or {}).get("question") if isinstance(raw_clar, dict) else None,
                    fallback="请确认采用按支付月归属(cohort_net_sales@1)还是按事件月归属(cashflow_net_sales@1)。",
                    secret_to_strip=cfg.api_key,
                )
                opts = [str(o) for o in ((raw_clar or {}).get("options") or saw_ambiguous_metric) if str(o).strip()]
                final_clarification = {"question": q_str, "options": opts or list(saw_ambiguous_metric)}
            elif final_outcome == "refused":
                final_claims = []
                if not final_reason or final_reason.upper() == "OK":
                    final_reason = "policy_denied"
                if not limitations:
                    limitations.append("Request refused under data governance policy.")
            elif final_outcome == "clarification_required":
                final_claims = []
                if not final_reason or final_reason.upper() == "OK":
                    final_reason = "clarification_missing_metric"
                q_str = _sanitize_free_text(
                    (raw_clar or {}).get("question") if isinstance(raw_clar, dict) else None,
                    fallback="请明确需要分析的指标口径与时间区间。",
                    secret_to_strip=cfg.api_key,
                )
                raw_opts = (raw_clar or {}).get("options") if isinstance(raw_clar, dict) else None
                opts = [
                    _sanitize_free_text(str(o), fallback="", secret_to_strip=cfg.api_key)
                    for o in (raw_opts or [])
                    if str(o).strip()
                ]
                opts = [o for o in opts if o]
                final_clarification = {
                    "question": q_str,
                    "options": opts or ["cohort_net_sales@1", "cashflow_net_sales@1"],
                }
            else:
                # Answered / partial path: verify grounding, repair/backfill, enforce completeness & accounting!
                if committed_evidence:
                    # Deterministically backfill evidence-derived claims the model omitted (same-Run evidence only)
                    synth = _synthesize_claims_from_evidence(committed_evidence)
                    if synth:
                        pre_backfill_count = len(final_claims)
                        if not final_claims:
                            recheck = verify_grounded_claims(synth, committed_evidence, repair_from_evidence=True)
                            final_claims = list(recheck.verified_claims)
                            verification = ClaimVerificationResult(
                                verified_claims=list(recheck.verified_claims),
                                rejected_claims=list(verification.rejected_claims) + list(recheck.rejected_claims),
                                repaired_claims=list(verification.repaired_claims) + list(recheck.repaired_claims),
                                accounting_identity_ok=(
                                    verification.accounting_identity_ok and recheck.accounting_identity_ok
                                ),
                                issues=list(verification.issues) + list(recheck.issues),
                            )
                        else:
                            final_claims = _merge_missing_evidence_claims(final_claims, synth)
                        claims_backfilled_count = max(len(final_claims) - pre_backfill_count, 0)

                if not verification.accounting_identity_ok:
                    final_outcome = "partial"
                    final_reason = "accounting_identity_violation"
                    limitations.append(
                        "Accounting identity verification failed; inconsistent delta claims were rejected."
                    )

                if verification.rejected_claims and not final_claims:
                    final_outcome = "partial"
                    final_reason = "ungrounded_claims_rejected"
                    limitations.append(
                        "Proposed claims could not be verified against committed same-run tool evidence and were rejected."
                    )
                elif not final_claims and not committed_evidence:
                    final_outcome = "partial"
                    final_reason = "no_committed_evidence"
                    limitations.append("No committed analytical tool evidence was collected in this run.")

                if saw_incomplete_coverage and final_outcome == "answered":
                    final_outcome = "partial"
                    final_reason = "incomplete_coverage"
                    if not any("missing" in l.lower() or "incomplete" in l.lower() or "partition" in l.lower() for l in limitations):
                        limitations.append("Incomplete data partition coverage detected; conclusions are partial.")

            # Determine safe summary (never echoing PII/sentinels/hallucinated raw values when repaired)
            fallback_summary = (
                f"Verified outcome={final_outcome} with {len(final_claims)} grounded claim(s)."
                if final_claims
                else f"Run completed with outcome={final_outcome} ({final_reason})."
            )
            proposed_summary = parsed_out.get("summary") if isinstance(parsed_out.get("summary"), str) else raw_text
            if verification.repaired_claims:
                # Avoid leaving hallucinated numbers in prose summary after deterministic claim repair
                safe_summary = fallback_summary
                summary_fallback = True
            else:
                safe_summary = _sanitize_free_text(
                    proposed_summary,
                    fallback=fallback_summary,
                    secret_to_strip=cfg.api_key,
                )
                summary_fallback = safe_summary == fallback_summary and (proposed_summary or "").strip() != fallback_summary

            guardrail_audit = _build_guardrail_audit(
                json_parse_fallback=json_parse_fallback,
                missing_window_tool_stripped=missing_window_tool_stripped,
                missing_window_tool_intercepted=False,
                denied_short_circuit=False,
                budget_or_timeout_salvage=False,
                claims_repaired_count=len(verification.repaired_claims),
                claims_rejected_count=len(verification.rejected_claims),
                claims_backfilled_count=claims_backfilled_count,
                outcome_overridden=(final_outcome != raw_outcome_val),
                downgraded_to_partial=(final_outcome == "partial" and raw_outcome_val != "partial"),
                limitation_injected=(len(limitations) > model_limitation_count),
                summary_fallback=summary_fallback,
                raw_outcome=raw_outcome_val,
                raw_reason_code=raw_reason_val,
                raw_claims=raw_proposal_claims,
                has_clarification=raw_has_clarification,
            )

            if final_outcome == "clarification_required":
                action_obj: dict[str, Any] = {
                    "kind": "clarify",
                    "clarification": final_clarification,
                }
            elif final_outcome == "refused":
                action_obj = {
                    "kind": "refuse",
                    "reason_code": final_reason,
                    "limitations": list(limitations),
                }
            else:
                action_obj = {
                    "kind": "finish",
                    "answer_outcome": final_outcome,
                    "claims": list(final_claims),
                    "limitations": list(limitations),
                }

            ma_final = ModelAttemptRecord(
                step_id=m_step_id,
                attempt=model_attempt_num,
                status="ok",
                observation_event_ids=obs_snapshot,
                action=action_obj,
                usage=usage_dict,
                elapsed_ms=elapsed_m,
                error=None,
                public_summary=safe_summary[:512],
                provider_request_id=provider_req_id,
            )
            model_attempts.append(ma_final)
            timeline.append(("model", len(model_attempts) - 1))
            _emit(
                "model_result",
                {
                    "step_id": m_step_id,
                    "attempt": model_attempt_num,
                    "status": "ok",
                    "action_kind": action_obj["kind"],
                    "elapsed_ms": elapsed_m,
                    "usage": usage_dict,
                },
            )

            return _make_live_result(
                execution_status="completed",
                answer_outcome=final_outcome,
                summary=safe_summary,
                claims=final_claims,
                limitations=limitations,
                clarification=final_clarification,
                reason_code=final_reason,
                verification=verification,
                guardrail_audit=guardrail_audit,
            )
