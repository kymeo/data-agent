"""Contract v1.0 Bundle Exporter, Validator, and Atomic Manifest Publisher.

Emits strictly Draft 2020-12 schema-valid:
- events.jsonl (UTF-8 LF, no BOM, trailing LF, <= 64 KiB/line, 1-based contiguous seq)
- result.json (UTF-8 LF, no BOM, <= 256 KiB)
- manifest.json (UTF-8 LF, no BOM, <= 64 KiB, atomically renamed LAST via os.replace)

Zero raw rows, zero raw SQL, zero secrets/sentinels/PII, zero eval-private fields.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timezone
import json
import os
from pathlib import Path
import secrets
import tempfile
import time
from typing import Any

from jsonschema import Draft202012Validator

from data_agent.access import BudgetPolicy
from data_agent.canonical import bytes_sha256, canonical_json_bytes, canonical_sha256, strict_json_loads
from data_agent.planner import (
    InternalRunResult,
    OfflineAnalyticsRunner,
    RunPlanInput,
    _derive_intervals_from_question,
)
from data_agent.privacy import assert_no_sensitive_leaks, max_nesting_depth
from data_agent.synthetic_data import SNAPSHOT_CATALOG, build_snapshot
from data_agent.time_money import HalfOpenInterval, ensure_shanghai_dt, utc_now_iso

PRODUCER_ID = "data-agent.local"
PRODUCER_VERSION = "0.1.0-m1"
CODE_VERSION = "m1-offline"
SCHEMA_VERSION = "1.0"
DEFAULT_RETENTION_TTL_DAYS = 90

MAX_EVENT_BYTES = 65536
MAX_MANIFEST_BYTES = 65536
MAX_RESULT_BYTES = 262144
MAX_DEPTH = 16


def _locate_contracts_dir() -> Path:
    """Locate the repo's frozen `contracts/` directory."""
    # 1. Relative to package source root (src/data_agent/bundle_exporter.py -> ../../..)
    here = Path(__file__).resolve()
    for parent in (here.parents[2], Path.cwd()):
        candidate = parent / "contracts"
        if (candidate / "schemas" / "manifest.schema.json").is_file():
            return candidate
    raise FileNotFoundError("Cannot locate contracts/schemas/ directory")


def _load_validators(contracts_dir: Path | None = None) -> dict[str, Draft202012Validator]:
    root = (contracts_dir or _locate_contracts_dir()) / "schemas"
    validators: dict[str, Draft202012Validator] = {}
    for name in ("request", "event", "result", "manifest"):
        schema_path = root / f"{name}.schema.json"
        schema = strict_json_loads(schema_path.read_bytes())
        Draft202012Validator.check_schema(schema)
        validators[name] = Draft202012Validator(schema)
    return validators


def _assert_schema_valid(validator: Draft202012Validator, obj: dict[str, Any], label: str) -> None:
    errors = sorted(validator.iter_errors(obj), key=lambda e: list(e.absolute_path))
    if errors:
        first = errors[0]
        path = ".".join(str(p) for p in first.absolute_path) or "$"
        raise ValueError(f"Contract v1.0 schema violation in {label} at {path}: {first.message}")


def _to_utc_rfc3339(ts_str: str) -> str:
    dt = ensure_shanghai_dt(ts_str).astimezone(timezone.utc)
    return dt.isoformat(timespec="seconds").replace("+00:00", "Z")


def _new_trace_id() -> str:
    while True:
        tid = secrets.token_hex(16)
        if tid != "0" * 32:
            return tid


def _new_span_id(counter: int) -> str:
    return f"{counter:016x}"


def _base_metric_name(metric_id: str | None) -> str | None:
    if not metric_id:
        return None
    return metric_id.split("@", 1)[0]


def _map_coverage(raw_cov: str | None, *, missing_dates: list[str] | None = None, expected_days: int | None = None) -> str:
    if raw_cov == "complete":
        return "complete"
    if raw_cov == "not_applicable":
        return "not_applicable"
    if raw_cov in ("partial", "missing"):
        return raw_cov
    # Map internal "incomplete" -> "missing" if all days missing, else "partial"
    if missing_dates and expected_days and len(missing_dates) >= expected_days:
        return "missing"
    return "partial"


def _map_error_info(raw_err: dict[str, Any] | None, status: str) -> dict[str, Any]:
    raw_code = str((raw_err or {}).get("code") or status or "INTERNAL_ERROR").upper()
    # Normalize to ^[A-Z][A-Z0-9_]{1,63}$
    cleaned = "".join(ch if (ch.isalnum() or ch == "_") else "_" for ch in raw_code)
    if not cleaned or not cleaned[0].isalpha():
        cleaned = "ERR_" + cleaned
    cleaned = cleaned[:64]
    if len(cleaned) < 2:
        cleaned = "INTERNAL_ERROR"

    cat_map = {
        "denied": "permission",
        "invalid_args": "input",
        "timeout": "timeout",
        "query_cancelled": "cancelled",
        "budget_exceeded": "budget",
        "unavailable": "dependency",
        "interrupted": "internal",
        "error": "internal",
    }
    category = cat_map.get(status, "internal")
    if cleaned == "BUDGET_EXHAUSTED" or status == "budget_exceeded":
        cleaned = "BUDGET_EXHAUSTED"
        category = "budget"
    safe_msg = str((raw_err or {}).get("message") or f"Tool ended with status={status}.")[:512]
    retryable = bool((raw_err or {}).get("retryable", False))
    return {
        "code": cleaned,
        "category": category,
        "retryable": retryable,
        "safe_message": safe_msg,
    }


def _map_tool_status(internal_status: str) -> str:
    allowed = {"ok", "denied", "invalid_args", "timeout", "query_cancelled", "unavailable", "interrupted", "error"}
    if internal_status in allowed:
        return internal_status
    if internal_status == "budget_exceeded":
        return "denied"
    return "error"


def _map_limitation(text: str, evidence_ids: list[str]) -> dict[str, Any]:
    low = text.lower()
    if "missing" in low or "incomplete" in low or "partition" in low:
        code = "MISSING_PARTITION"
    elif "maturity" in low or "as_of" in low:
        code = "MATURITY_BIAS"
    elif "zero" in low and "baseline" in low:
        code = "ZERO_BASELINE"
    elif "truncat" in low:
        code = "TRUNCATED_RESULT"
    elif "budget" in low:
        code = "BUDGET_EXHAUSTED"
    elif "scope" in low or "permission" in low or "prohibited" in low or "denied" in low:
        code = "PERMISSION_SCOPED"
    elif "causal" in low or "hypothes" in low:
        code = "CAUSALITY_UNVERIFIED"
    elif "anomal" in low or "quality" in low:
        code = "DATA_QUALITY_ANOMALY"
    else:
        code = "OTHER"
    return {
        "code": code,
        "message": text[:512],
        "evidence_ids": list(evidence_ids),
    }


def _map_reason_code(internal_reason: str) -> str:
    mapping = {
        "ok": "OK",
        "clarification_missing_metric": "MISSING_METRIC_DEFINITION",
        "clarification_ambiguous_metric": "AMBIGUOUS_METRIC_DEFINITION",
        "clarification_unknown_metric": "UNKNOWN_METRIC_DEFINITION",
        "clarification_missing_period": "MISSING_TIME_INTERVAL",
        "policy_denied": "PERMISSION_DENIED",
        "policy_denied_dimension": "PERMISSION_DENIED_DIMENSION",
        "policy_denied_metric": "PERMISSION_DENIED_METRIC",
        "policy_denied_channel": "PERMISSION_DENIED_CHANNEL",
        "incomplete_coverage": "INCOMPLETE_COVERAGE",
        "missing_partition_halted_attribution": "MISSING_PARTITION",
        "timeout": "QUERY_TIMEOUT",
        "query_cancelled": "QUERY_CANCELLED",
    }
    return mapping.get(internal_reason, internal_reason.upper().replace("-", "_").replace(" ", "_")[:64] or "OK")


def _write_bytes_lf_atomic(path: Path, data: bytes) -> None:
    """Write exact UTF-8 LF bytes via sibling temp file + fsync + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


@dataclass(frozen=True)
class ExportedBundle:
    out_dir: Path
    run_id: str
    trace_id: str
    events_path: Path
    result_path: Path
    manifest_path: Path
    manifest: dict[str, Any]
    result: dict[str, Any]
    events: list[dict[str, Any]]


def _resolve_scripted_trajectory(
    trajectory: str | None,
    *,
    metric: str,
    cur_iv: HalfOpenInterval,
    prev_iv: HalfOpenInterval | None,
) -> list[dict[str, Any]] | None:
    if trajectory == "direct":
        return [
            {"tool": "check_data_completeness", "args": {"from": cur_iv.start_date_str, "to": cur_iv.end_date_exclusive_str}},
            {"tool": "query_metric", "args": {"metric": metric, "from": cur_iv.start_date_str, "to": cur_iv.end_date_exclusive_str}},
        ]
    if trajectory == "alt_breakdown":
        return [
            {"tool": "inspect_metric_definition", "args": {"metric": metric}},
            {
                "tool": "breakdown_by_dimension",
                "args": {"metric": metric, "dimension": "channel", "from": cur_iv.start_date_str, "to": cur_iv.end_date_exclusive_str},
            },
            {"tool": "check_data_completeness", "args": {"from": cur_iv.start_date_str, "to": cur_iv.end_date_exclusive_str}},
            {"tool": "query_metric", "args": {"metric": metric, "from": cur_iv.start_date_str, "to": cur_iv.end_date_exclusive_str}},
        ]
    return None


def _request_to_plan(
    request_obj: dict[str, Any],
    *,
    db_path: Path | None,
    snapshot_cache_dir: Path,
) -> tuple[RunPlanInput, dict[str, Any]]:
    exec_mode = request_obj.get("execution_mode", "rule_baseline")

    snapshot_ref = str(request_obj["snapshot_ref"])
    if db_path is not None:
        resolved_db = Path(db_path).resolve()
    else:
        if snapshot_ref not in SNAPSHOT_CATALOG:
            raise ValueError(
                f"Unknown snapshot_ref {snapshot_ref!r} and no --db supplied. "
                f"Registered snapshots: {sorted(SNAPSHOT_CATALOG)}"
            )
        resolved_db = snapshot_cache_dir / f"{snapshot_ref}.sqlite"
        if not resolved_db.is_file():
            build_snapshot(snapshot_ref, resolved_db)

    b_spec = request_obj["budget"]
    budget_policy = BudgetPolicy(
        budget_ref="request-budget",
        max_tool_calls=int(b_spec["max_tool_attempts"]),
        max_model_calls=int(b_spec.get("max_model_attempts") or 9),
        query_timeout_ms=int(b_spec.get("query_timeout_ms") or 2000),
        run_timeout_ms=int(b_spec.get("run_timeout_ms") or 45000),
        max_groups=int(b_spec.get("max_rows") or 200),
    )

    params = request_obj.get("params") or {}
    cur_iv: HalfOpenInterval | None = None
    prev_iv: HalfOpenInterval | None = None
    if params.get("from") and params.get("to"):
        cur_iv = HalfOpenInterval(
            start=f"{params['from']}T00:00:00+08:00",
            end=f"{params['to']}T00:00:00+08:00",
        )
    if params.get("previous_from") and params.get("previous_to"):
        prev_iv = HalfOpenInterval(
            start=f"{params['previous_from']}T00:00:00+08:00",
            end=f"{params['previous_to']}T00:00:00+08:00",
        )
    # If business_date is provided and question refers to "本月" without explicit params dates:
    if cur_iv is None and request_obj.get("business_date"):
        bdate = str(request_obj["business_date"])
        by, bm = int(bdate[:4]), int(bdate[5:7])
        q_text = str(request_obj["question"])
        if any(k in q_text for k in ("本月", "当月", "this month")):
            cur_iv = HalfOpenInterval.for_month(by, bm)
            if any(k in q_text for k in ("降幅", "变化", "环比", "对比", "drop", "decline")):
                py, pm = (by - 1, 12) if bm == 1 else (by, bm - 1)
                prev_iv = HalfOpenInterval.for_month(py, pm)

    scripted_steps = None
    if exec_mode == "scripted_fixture" and params.get("trajectory"):
        traj_iv = cur_iv
        if traj_iv is None:
            traj_iv, _ = _derive_intervals_from_question(str(request_obj["question"]), str(request_obj["as_of"]))
        if traj_iv is not None:
            scripted_steps = _resolve_scripted_trajectory(
                str(params["trajectory"]),
                metric=str(params.get("metric") or "cohort_net_sales@1"),
                cur_iv=traj_iv,
                prev_iv=prev_iv,
            )

    plan = RunPlanInput(
        request_id=str(request_obj["request_id"]),
        question=str(request_obj["question"]),
        snapshot_path=resolved_db,
        snapshot_ref=snapshot_ref,
        scope_ref=str(request_obj["scope_ref"]),
        budget_override=budget_policy,
        as_of=str(request_obj["as_of"]),
        execution_mode=exec_mode,
        metric=str(params["metric"]) if params.get("metric") else None,
        current_interval=cur_iv,
        previous_interval=prev_iv,
        dimension=str(params["dimension"]) if params.get("dimension") else None,
        channel=str(params["channel"]) if params.get("channel") else None,
        region=str(params["region"]) if params.get("region") else None,
        category=str(params["category"]) if params.get("category") else None,
        scripted_steps=scripted_steps,
        require_metric_disambiguation=bool(params.get("require_metric_disambiguation", False)),
        simulate_timeout_retry_step=int(params["simulate_timeout_retry_step"])
        if params.get("simulate_timeout_retry_step") is not None
        else None,
    )
    return plan, request_obj


def _project_contract_claims(
    raw_claims: list[dict[str, Any]],
    *,
    evidence_by_id: dict[str, dict[str, Any]],
    scope_evidence_id: Any,
    tz_name: str,
) -> list[dict[str, Any]]:
    """Project internal grounded claims to strict Contract v1.0 `$defs/claim` objects."""
    contract_claims: list[dict[str, Any]] = []
    for idx, raw_claim in enumerate(raw_claims, start=1):
        raw_ev_id = raw_claim.get("evidence_id")
        ev_id = scope_evidence_id(str(raw_ev_id)) if raw_ev_id else None
        ev_rec = evidence_by_id.get(ev_id) if ev_id else None
        vk = raw_claim.get("value_key")
        val = raw_claim.get("value")
        cur = raw_claim.get("currency")
        kind = str(raw_claim.get("kind") or "observed")

        if cur is not None and isinstance(val, int) and not isinstance(val, bool):
            unit = "cents"
        elif vk and ("ratio" in str(vk) or "rate" in str(vk)):
            unit = "ratio"
            cur = None
        elif vk and "count" in str(vk):
            unit = "count"
            cur = None
        elif isinstance(val, str):
            unit = "text"
            cur = None
        else:
            unit = "none"
            cur = None

        raw_dim_key = raw_claim.get("dimension_key")
        dim_key = dict(raw_dim_key) if isinstance(raw_dim_key, dict) else None

        c_obj: dict[str, Any] = {
            "claim_id": f"c{idx:02d}",
            "kind": kind,
            "metric": ev_rec.get("metric") if ev_rec else None,
            "dimension_key": dim_key,
            "evidence_id": str(ev_id) if ev_id else None,
            "value_key": str(vk) if vk else None,
            "value": val,
            "unit": unit,
            "currency": cur,
            "from": ev_rec.get("from") if ev_rec else None,
            "to": ev_rec.get("to") if ev_rec else None,
            "timezone": ev_rec.get("timezone") if ev_rec else tz_name,
        }
        if kind == "derived":
            in_refs: list[dict[str, str]] = []
            if ev_rec and ev_id:
                ev_vals = ev_rec["values"]
                if vk == "delta_net_cents" and "current_net_cents" in ev_vals and "previous_net_cents" in ev_vals:
                    in_refs = [
                        {"evidence_id": str(ev_id), "value_key": "current_net_cents"},
                        {"evidence_id": str(ev_id), "value_key": "previous_net_cents"},
                    ]
                    derivation = "current_minus_previous_net_cents"
                elif vk == "delta_paid_cents" and "current_paid_cents" in ev_vals and "previous_paid_cents" in ev_vals:
                    in_refs = [
                        {"evidence_id": str(ev_id), "value_key": "current_paid_cents"},
                        {"evidence_id": str(ev_id), "value_key": "previous_paid_cents"},
                    ]
                    derivation = "current_minus_previous_paid_cents"
                elif vk == "delta_refund_cents" and "current_refund_cents" in ev_vals and "previous_refund_cents" in ev_vals:
                    in_refs = [
                        {"evidence_id": str(ev_id), "value_key": "current_refund_cents"},
                        {"evidence_id": str(ev_id), "value_key": "previous_refund_cents"},
                    ]
                    derivation = "current_minus_previous_refund_cents"
                elif vk == "refund_explanation_ratio" and "delta_refund_cents" in ev_vals and "delta_net_cents" in ev_vals:
                    in_refs = [
                        {"evidence_id": str(ev_id), "value_key": "delta_refund_cents"},
                        {"evidence_id": str(ev_id), "value_key": "delta_net_cents"},
                    ]
                    derivation = "delta_refund_cents_over_neg_delta_net_cents"
                else:
                    in_refs = [{"evidence_id": str(ev_id), "value_key": str(vk)}]
                    derivation = "derived_from_evidence"
            else:
                derivation = "derived"
            c_obj["input_refs"] = in_refs
            c_obj["derivation"] = derivation
            if unit == "ratio":
                c_obj["rounding"] = {"mode": "half_up", "decimals": 6}
        contract_claims.append(c_obj)
    return contract_claims


def export_contract_v1_bundle(
    *,
    request_obj: dict[str, Any],
    out_dir: str | Path,
    db_path: str | Path | None = None,
    contracts_dir: str | Path | None = None,
    retention_ttl_days: int = DEFAULT_RETENTION_TTL_DAYS,
    llm_config: Any | None = None,
    llm_client: Any | None = None,
    baseline: str = "governed",
) -> ExportedBundle:
    """Validate request.json, execute Data Agent, and export a sealed Contract v1.0 bundle."""
    if baseline not in ("governed", "bare_sql"):
        raise ValueError(f"Unsupported baseline {baseline!r}; expected 'governed' or 'bare_sql'.")
    t_run_start = time.monotonic()
    validators = _load_validators(Path(contracts_dir) if contracts_dir else None)
    _assert_schema_valid(validators["request"], request_obj, "request.json")

    out_path = Path(out_dir).resolve()
    out_path.mkdir(parents=True, exist_ok=True)

    caller_run_id = request_obj.get("run_id")
    if caller_run_id:
        run_id = str(caller_run_id)
        run_id_source = "caller"
    else:
        run_id = f"run-{secrets.token_hex(8)}"
        run_id_source = "producer"

    session_id = request_obj.get("session_id")
    parent_run_id = request_obj.get("parent_run_id")
    parent_relation = request_obj.get("parent_relation")
    trace_id = _new_trace_id()
    root_span_id = _new_span_id(1)
    span_counter = 1

    # Keep temporary auto-built snapshots strictly outside the output bundle directory
    with tempfile.TemporaryDirectory(prefix="data-agent-snap-") as snap_tmp:
        plan, _ = _request_to_plan(
            request_obj,
            db_path=Path(db_path) if db_path else None,
            snapshot_cache_dir=Path(snap_tmp),
        )
        if baseline == "bare_sql":
            from data_agent.bare_sql_agent import BareTextToSQLRunner

            bare_runner = BareTextToSQLRunner(config=llm_config, client=llm_client)
            internal: InternalRunResult = bare_runner.run(plan)
        elif plan.execution_mode == "live_model":
            from data_agent.llm_agent import LiveModelAnalyticsRunner

            live_runner = LiveModelAnalyticsRunner(config=llm_config, client=llm_client)
            internal = live_runner.run(plan)
        else:
            runner = OfflineAnalyticsRunner()
            internal = runner.run(plan)

    as_of_utc = _to_utc_rfc3339(request_obj["as_of"])
    tz_name = str(request_obj.get("timezone") or "Asia/Shanghai")

    events: list[dict[str, Any]] = []
    evidence_by_id: dict[str, dict[str, Any]] = {}
    evidence_digests: dict[str, str] = {}

    def _next_seq() -> int:
        return len(events) + 1

    def _next_event_id(seq_num: int) -> str:
        return f"{run_id[:118]}-e{seq_num:02d}"

    def _scope_evidence_id(raw_ev_id: str) -> str:
        return f"{run_id[:116]}-{raw_ev_id}"

    # 1. Emit run.started (seq = 1)
    req_budget = request_obj["budget"]
    budget_spec = {
        "max_tool_attempts": int(req_budget["max_tool_attempts"]),
        "max_model_attempts": req_budget.get("max_model_attempts"),
        "query_timeout_ms": req_budget.get("query_timeout_ms"),
        "run_timeout_ms": req_budget.get("run_timeout_ms"),
        "max_rows": req_budget.get("max_rows"),
        "max_cost_cents": req_budget.get("max_cost_cents"),
    }
    e1 = {
        "schema_version": SCHEMA_VERSION,
        "producer_id": PRODUCER_ID,
        "event_id": _next_event_id(1),
        "seq": 1,
        "occurred_at": utc_now_iso(),
        "session_id": session_id,
        "run_id": run_id,
        "trace_id": trace_id,
        "span_id": root_span_id,
        "parent_span_id": None,
        "span_kind": "run",
        "type": "run.started",
        "payload": {
            "request_id": internal.request_id,
            "run_id_source": run_id_source,
            "parent_run_id": parent_run_id,
            "parent_relation": parent_relation,
            "producer_version": PRODUCER_VERSION,
            "code_version": (
                "m2-bare-sql"
                if baseline == "bare_sql"
                else "m2-live-model"
                if internal.execution_mode == "live_model"
                else CODE_VERSION
            ),
            "execution_mode": internal.execution_mode,
            "provider": getattr(internal, "provider", None),
            "model": getattr(internal, "model", None),
            "sampling": getattr(internal, "sampling", None),
            "prompt_fingerprint": getattr(internal, "prompt_fingerprint", None),
            "snapshot_ref": internal.snapshot_ref,
            "snapshot_sha256": internal.snapshot_sha256,
            "as_of": as_of_utc,
            "timezone": tz_name,
            "scope_ref": internal.scope_ref,
            "metric_version": internal.metric_version,
            "policy_version": internal.policy_version,
            "tool_versions": dict(internal.tool_versions),
            "budget": budget_spec,
        },
    }
    events.append(e1)

    # 2. Emit model.* and tool.* pairs in exact causal order (fresh span_id per physical attempt!)
    physical_tool_attempts = 0
    executed_tool_attempts = 0
    physical_model_attempts = 0
    distinct_tool_call_ids: set[str] = set()
    committed_tool_event_ids: list[str] = []
    last_model_decision_event_id: str | None = None

    def _emit_step(step: Any, *, decision_event_id: str | None) -> None:
        nonlocal physical_tool_attempts, executed_tool_attempts, span_counter
        distinct_tool_call_ids.add(step.tool_call_id)
        for att in step.attempts:
            physical_tool_attempts += 1
            span_counter += 1
            tool_span_id = _new_span_id(span_counter)
            res = att.result
            mapped_status = _map_tool_status(res.status)
            executed_flag: bool | None = res.executed
            if mapped_status in ("denied", "invalid_args"):
                executed_flag = False
            elif mapped_status == "ok":
                executed_flag = True
            if executed_flag is True:
                executed_tool_attempts += 1

            seq_start = _next_seq()
            ev_start_id = _next_event_id(seq_start)
            events.append(
                {
                    "schema_version": SCHEMA_VERSION,
                    "producer_id": PRODUCER_ID,
                    "event_id": ev_start_id,
                    "seq": seq_start,
                    "occurred_at": utc_now_iso(),
                    "session_id": session_id,
                    "run_id": run_id,
                    "trace_id": trace_id,
                    "span_id": tool_span_id,
                    "parent_span_id": root_span_id,
                    "span_kind": "tool",
                    "type": "tool.started",
                    "payload": {
                        "step_id": step.step_id,
                        "tool_call_id": step.tool_call_id,
                        "attempt": att.attempt,
                        "decision_event_id": decision_event_id,
                        "tool_name": res.tool or step.tool_name,
                        "tool_version": res.tool_version,
                        "args": dict(res.sanitized_args),
                    },
                }
            )

            seq_end = _next_seq()
            ev_end_id = _next_event_id(seq_end)
            projected_evidence: list[dict[str, Any]] = []
            if mapped_status == "ok" and executed_flag is True:
                for raw_ev in res.evidence:
                    ev_id = _scope_evidence_id(str(raw_ev["evidence_id"]))
                    vals = dict(raw_ev["values"])
                    content_digest = canonical_sha256(vals)
                    tool_name = res.tool or step.tool_name
                    is_meta = tool_name == "inspect_metric_definition"
                    is_comp = tool_name == "check_data_completeness"
                    missing_parts = list(vals.get("missing_dates") or [])
                    exp_days = vals.get("expected_days")
                    coverage_val = (
                        "not_applicable"
                        if is_meta
                        else _map_coverage(
                            raw_ev.get("coverage"),
                            missing_dates=missing_parts,
                            expected_days=int(exp_days) if isinstance(exp_days, int) else None,
                        )
                    )
                    raw_rc = int(raw_ev.get("row_count", 1))
                    if is_comp:
                        raw_rc = min(max(len(missing_parts), 1), 200)
                    elif raw_rc > 200:
                        raw_rc = 200

                    rec: dict[str, Any] = {
                        "evidence_id": ev_id,
                        "run_id": run_id,
                        "origin_event_id": ev_end_id,
                        "origin_span_id": tool_span_id,
                        "snapshot_sha256": internal.snapshot_sha256,
                        "scope_ref": internal.scope_ref,
                        "tool_name": tool_name,
                        "tool_version": res.tool_version,
                        "query_fingerprint": raw_ev.get("query_fingerprint"),
                        "metric": None if is_comp else _base_metric_name(raw_ev.get("metric")),
                        "metric_version": None if is_comp else str(raw_ev.get("metric_version") or "1"),
                        "from": raw_ev.get("from"),
                        "to": raw_ev.get("to"),
                        "timezone": raw_ev.get("timezone") or tz_name,
                        "coverage": coverage_val,
                        "truncated": bool(raw_ev.get("truncated", False)),
                        "row_count": raw_rc,
                        "currency": raw_ev.get("currency"),
                        "values": vals,
                        "content_sha256": content_digest,
                    }
                    if raw_ev.get("dimension"):
                        rec["dimensions"] = [str(raw_ev["dimension"])]
                    if is_comp or missing_parts:
                        rec["missing_partitions"] = missing_parts
                    projected_evidence.append(rec)
                    evidence_by_id[ev_id] = rec
                    evidence_digests[ev_id] = content_digest

            err_obj = None if mapped_status == "ok" else _map_error_info(res.error, res.status)
            tool_completed_payload: dict[str, Any] = {
                "step_id": step.step_id,
                "tool_call_id": step.tool_call_id,
                "attempt": att.attempt,
                "decision_event_id": decision_event_id,
                "tool_name": res.tool or step.tool_name,
                "tool_version": res.tool_version,
                "status": mapped_status,
                "executed": executed_flag,
                "elapsed_ms": max(int(res.elapsed_ms), 0),
                "error": err_obj,
                "evidence": projected_evidence,
                "evidence_source": "tool_boundary_observed",
            }
            events.append(
                {
                    "schema_version": SCHEMA_VERSION,
                    "producer_id": PRODUCER_ID,
                    "event_id": ev_end_id,
                    "seq": seq_end,
                    "occurred_at": utc_now_iso(),
                    "session_id": session_id,
                    "run_id": run_id,
                    "trace_id": trace_id,
                    "span_id": tool_span_id,
                    "parent_span_id": root_span_id,
                    "span_kind": "tool",
                    "type": "tool.completed",
                    "payload": tool_completed_payload,
                }
            )
            committed_tool_event_ids.append(ev_end_id)

    def _emit_model_attempt(ma: Any) -> str:
        nonlocal physical_model_attempts, span_counter
        physical_model_attempts += 1
        span_counter += 1
        model_span_id = _new_span_id(span_counter)
        obs_ids = list(committed_tool_event_ids)

        seq_ms = _next_seq()
        ev_ms_id = _next_event_id(seq_ms)
        events.append(
            {
                "schema_version": SCHEMA_VERSION,
                "producer_id": PRODUCER_ID,
                "event_id": ev_ms_id,
                "seq": seq_ms,
                "occurred_at": utc_now_iso(),
                "session_id": session_id,
                "run_id": run_id,
                "trace_id": trace_id,
                "span_id": model_span_id,
                "parent_span_id": root_span_id,
                "span_kind": "model",
                "type": "model.started",
                "payload": {
                    "step_id": str(ma.step_id),
                    "attempt": int(ma.attempt),
                    "observation_event_ids": obs_ids,
                },
            }
        )

        projected_action: dict[str, Any] | None = None
        model_err: dict[str, Any] | None = None
        if ma.status == "ok":
            raw_act = ma.action or {}
            act_kind = raw_act.get("kind")
            if act_kind == "tool":
                projected_action = {
                    "kind": "tool",
                    "tool_name": str(raw_act["tool_name"]),
                    "args": dict(raw_act.get("args") or {}),
                }
            elif act_kind == "clarify":
                raw_clar = raw_act.get("clarification") or internal.clarification or {}
                projected_action = {
                    "kind": "clarify",
                    "clarification": {
                        "question": str(raw_clar.get("message") or raw_clar.get("question") or "Please clarify."),
                        "ambiguity_reason": _map_reason_code(internal.reason_code),
                        "options": [str(opt) for opt in (raw_clar.get("options") or []) if str(opt).strip()],
                    },
                }
            elif act_kind == "refuse":
                ev_ids_now = sorted(evidence_by_id.keys())
                raw_lims = raw_act.get("limitations") or internal.limitations
                projected_action = {
                    "kind": "refuse",
                    "reason_code": _map_reason_code(str(raw_act.get("reason_code") or internal.reason_code)),
                    "limitations": [_map_limitation(str(lim), ev_ids_now) for lim in raw_lims],
                }
            else:
                ev_ids_now = sorted(evidence_by_id.keys())
                raw_cls = raw_act.get("claims") if isinstance(raw_act.get("claims"), list) else internal.claims
                raw_lims = raw_act.get("limitations") if isinstance(raw_act.get("limitations"), list) else internal.limitations
                ans_out = str(raw_act.get("answer_outcome") or "partial")
                if ans_out not in ("answered", "partial"):
                    ans_out = "partial"
                projected_action = {
                    "kind": "finish",
                    "answer_outcome": ans_out,
                    "claims": _project_contract_claims(
                        raw_cls,
                        evidence_by_id=evidence_by_id,
                        scope_evidence_id=_scope_evidence_id,
                        tz_name=tz_name,
                    ),
                    "limitations": [_map_limitation(str(lim), ev_ids_now) for lim in raw_lims],
                }
        else:
            model_err = _map_error_info(ma.error, ma.status)

        seq_mc = _next_seq()
        ev_mc_id = _next_event_id(seq_mc)
        mc_payload: dict[str, Any] = {
            "step_id": str(ma.step_id),
            "attempt": int(ma.attempt),
            "status": str(ma.status),
            "observation_event_ids": obs_ids,
            "action": projected_action,
            "usage": dict(ma.usage) if isinstance(ma.usage, dict) else None,
            "elapsed_ms": max(int(ma.elapsed_ms), 0),
            "error": model_err,
        }
        if isinstance(ma.public_summary, str) and ma.public_summary.strip():
            mc_payload["public_summary"] = ma.public_summary[:512]
        if isinstance(ma.provider_request_id, str) and ma.provider_request_id.strip():
            mc_payload["provider_request_id"] = ma.provider_request_id[:128]

        events.append(
            {
                "schema_version": SCHEMA_VERSION,
                "producer_id": PRODUCER_ID,
                "event_id": ev_mc_id,
                "seq": seq_mc,
                "occurred_at": utc_now_iso(),
                "session_id": session_id,
                "run_id": run_id,
                "trace_id": trace_id,
                "span_id": model_span_id,
                "parent_span_id": root_span_id,
                "span_kind": "model",
                "type": "model.completed",
                "payload": mc_payload,
            }
        )
        return ev_mc_id

    timeline = getattr(internal, "timeline", None)
    model_attempts = getattr(internal, "model_attempts", None)
    if timeline and isinstance(model_attempts, list):
        for entry_kind, entry_idx in timeline:
            if entry_kind == "model":
                last_model_decision_event_id = _emit_model_attempt(model_attempts[entry_idx])
            elif entry_kind == "tool":
                _emit_step(internal.steps[entry_idx], decision_event_id=last_model_decision_event_id)
    else:
        for step in internal.steps:
            _emit_step(step, decision_event_id=None)

    # 3. Project claims, limitations, clarification, error to strict Contract v1.0 shapes
    contract_claims = _project_contract_claims(
        internal.claims,
        evidence_by_id=evidence_by_id,
        scope_evidence_id=_scope_evidence_id,
        tz_name=tz_name,
    )

    all_ev_ids = sorted(evidence_by_id.keys())
    contract_limitations = [_map_limitation(lim, all_ev_ids) for lim in internal.limitations]

    contract_clarification: dict[str, Any] | None = None
    if internal.clarification is not None:
        contract_clarification = {
            "question": str(internal.clarification.get("message") or internal.clarification.get("question") or ""),
            "ambiguity_reason": _map_reason_code(internal.reason_code),
            "options": [str(opt) for opt in (internal.clarification.get("options") or [])],
        }

    run_error: dict[str, Any] | None = None
    if internal.execution_status != "completed":
        run_error = _map_error_info({"code": internal.reason_code, "message": internal.summary}, internal.execution_status)

    elapsed_ms = max(int((time.monotonic() - t_run_start) * 1000), 1)
    budget_usage = {
        "physical_tool_attempts": physical_tool_attempts,
        "logical_tool_calls": len(distinct_tool_call_ids),
        "executed_tool_attempts": executed_tool_attempts,
        "physical_model_attempts": physical_model_attempts,
        "elapsed_ms": elapsed_ms,
    }
    reason_code = _map_reason_code(internal.reason_code)
    run_usage = getattr(internal, "usage", None)

    # 3b. Emit Contract v1.0 skippable ext.guardrail_audit (live_model only) BEFORE run.finished
    guardrail_audit = getattr(internal, "guardrail_audit", None)
    if isinstance(guardrail_audit, dict):
        audit_seq = _next_seq()
        events.append(
            {
                "schema_version": SCHEMA_VERSION,
                "producer_id": PRODUCER_ID,
                "event_id": _next_event_id(audit_seq),
                "seq": audit_seq,
                "occurred_at": utc_now_iso(),
                "session_id": session_id,
                "run_id": run_id,
                "trace_id": trace_id,
                "span_id": root_span_id,
                "parent_span_id": None,
                "span_kind": "run",
                "type": "ext.guardrail_audit",
                "payload": dict(guardrail_audit),
            }
        )

    # 4. Emit run.finished (unique terminal event at seq = last_seq)
    final_seq = _next_seq()
    terminal_event_id = _next_event_id(final_seq)
    events.append(
        {
            "schema_version": SCHEMA_VERSION,
            "producer_id": PRODUCER_ID,
            "event_id": terminal_event_id,
            "seq": final_seq,
            "occurred_at": utc_now_iso(),
            "session_id": session_id,
            "run_id": run_id,
            "trace_id": trace_id,
            "span_id": root_span_id,
            "parent_span_id": None,
            "span_kind": "run",
            "type": "run.finished",
            "payload": {
                "execution_status": internal.execution_status,
                "answer_outcome": internal.answer_outcome,
                "telemetry_status": "complete",
                "final_seq": final_seq,
                "reason_code": reason_code,
                "elapsed_ms": elapsed_ms,
                "usage": run_usage,
                "budget_usage": budget_usage,
                "claims": contract_claims,
                "limitations": contract_limitations,
                "clarification": contract_clarification,
                "error": run_error,
            },
        }
    )

    # 5. Build result.json
    result_obj: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "producer_id": PRODUCER_ID,
        "run_id": run_id,
        "trace_id": trace_id,
        "session_id": session_id,
        "parent_run_id": parent_run_id,
        "parent_relation": parent_relation,
        "request_id": internal.request_id,
        "execution_mode": internal.execution_mode,
        "snapshot_ref": internal.snapshot_ref,
        "snapshot_sha256": internal.snapshot_sha256,
        "as_of": as_of_utc,
        "execution_status": internal.execution_status,
        "answer_outcome": internal.answer_outcome,
        "reason_code": reason_code,
        "summary": internal.summary,
        "claims": contract_claims,
        "limitations": contract_limitations,
        "clarification": contract_clarification,
        "error": run_error,
        "budget_usage": budget_usage,
        "usage": run_usage,
    }

    # 6. Validate EVERY event & result against Draft 2020-12 schemas, size/depth limits, and privacy guards!
    event_lines: list[bytes] = []
    for ev in events:
        _assert_schema_valid(validators["event"], ev, f"event seq={ev['seq']}")
        assert_no_sensitive_leaks(ev, artifact_name=f"event seq={ev['seq']}")
        if max_nesting_depth(ev) > MAX_DEPTH:
            raise ValueError(f"Event seq={ev['seq']} exceeds max nesting depth {MAX_DEPTH}")
        line_bytes = canonical_json_bytes(ev)
        if len(line_bytes) > MAX_EVENT_BYTES:
            raise ValueError(f"Event seq={ev['seq']} exceeds {MAX_EVENT_BYTES} byte limit")
        event_lines.append(line_bytes)

    _assert_schema_valid(validators["result"], result_obj, "result.json")
    assert_no_sensitive_leaks(result_obj, artifact_name="result.json")
    if max_nesting_depth(result_obj) > MAX_DEPTH:
        raise ValueError(f"result.json exceeds max nesting depth {MAX_DEPTH}")

    events_bytes = b"\n".join(event_lines) + b"\n"
    result_bytes = (
        json.dumps(result_obj, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    ).encode("utf-8")
    if len(result_bytes) > MAX_RESULT_BYTES:
        raise ValueError(f"result.json exceeds {MAX_RESULT_BYTES} byte limit")

    # 7. Write events.jsonl and result.json FIRST (UTF-8 LF, no BOM, fsync)
    events_path = out_path / "events.jsonl"
    result_path = out_path / "result.json"
    _write_bytes_lf_atomic(events_path, events_bytes)
    _write_bytes_lf_atomic(result_path, result_bytes)

    # 8. Build, validate, and atomically publish manifest.json LAST!
    manifest_obj: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "digest_algorithm": "sha256",
        "canonicalization": "jcs-utf8-v1",
        "producer_id": PRODUCER_ID,
        "producer_version": PRODUCER_VERSION,
        "run_id": run_id,
        "trace_id": trace_id,
        "session_id": session_id,
        "parent_run_id": parent_run_id,
        "parent_relation": parent_relation,
        "request_id": internal.request_id,
        "execution_mode": internal.execution_mode,
        "snapshot_ref": internal.snapshot_ref,
        "snapshot_sha256": internal.snapshot_sha256,
        "execution_status": internal.execution_status,
        "answer_outcome": internal.answer_outcome,
        "telemetry_status": "complete",
        "event_count": len(events),
        "first_seq": 1,
        "last_seq": final_seq,
        "terminal_event_id": terminal_event_id,
        "terminal_event_type": "run.finished",
        "evidence_count": len(evidence_digests),
        "evidence_digests": dict(sorted(evidence_digests.items())),
        "published_at": utc_now_iso(),
        "retention_ttl_days": retention_ttl_days,
        "files": {
            "events.jsonl": {
                "sha256": bytes_sha256(events_bytes),
                "size_bytes": len(events_bytes),
            },
            "result.json": {
                "sha256": bytes_sha256(result_bytes),
                "size_bytes": len(result_bytes),
            },
        },
    }
    _assert_schema_valid(validators["manifest"], manifest_obj, "manifest.json")
    assert_no_sensitive_leaks(manifest_obj, artifact_name="manifest.json")
    manifest_bytes = (
        json.dumps(manifest_obj, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    ).encode("utf-8")
    if len(manifest_bytes) > MAX_MANIFEST_BYTES:
        raise ValueError(f"manifest.json exceeds {MAX_MANIFEST_BYTES} byte limit")

    manifest_path = out_path / "manifest.json"
    _write_bytes_lf_atomic(manifest_path, manifest_bytes)

    return ExportedBundle(
        out_dir=out_path,
        run_id=run_id,
        trace_id=trace_id,
        events_path=events_path,
        result_path=result_path,
        manifest_path=manifest_path,
        manifest=manifest_obj,
        result=result_obj,
        events=events,
    )


def validate_bundle_dir(
    bundle_dir: str | Path,
    *,
    contracts_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Validate an exported bundle directory against Contract v1.0 schemas, digests, seq, and privacy rules."""
    bdir = Path(bundle_dir).resolve()
    manifest_path = bdir / "manifest.json"
    if not manifest_path.is_file():
        raise ValueError("Missing manifest.json (half-written / diagnostic_only bundle)")

    validators = _load_validators(Path(contracts_dir) if contracts_dir else None)

    manifest_raw = manifest_path.read_bytes()
    if b"\r\n" in manifest_raw:
        raise ValueError("manifest.json contains CRLF; UTF-8 LF required")
    manifest = strict_json_loads(manifest_raw)
    _assert_schema_valid(validators["manifest"], manifest, "manifest.json")
    assert_no_sensitive_leaks(manifest, artifact_name="manifest.json")

    # Verify listed file digests & sizes
    for fname, fmeta in manifest["files"].items():
        fpath = bdir / fname
        if not fpath.is_file():
            raise ValueError(f"Missing bundle file listed in manifest: {fname}")
        raw = fpath.read_bytes()
        if b"\r\n" in raw:
            raise ValueError(f"{fname} contains CRLF; UTF-8 LF required")
        actual_sha = bytes_sha256(raw)
        if actual_sha != fmeta["sha256"]:
            raise ValueError(f"SHA-256 mismatch on {fname}: expected {fmeta['sha256']}, got {actual_sha}")
        if len(raw) != fmeta["size_bytes"]:
            raise ValueError(f"Size mismatch on {fname}: expected {fmeta['size_bytes']}, got {len(raw)}")

    # Parse & validate events.jsonl
    events_raw = (bdir / "events.jsonl").read_bytes()
    if not events_raw.endswith(b"\n"):
        raise ValueError("events.jsonl must end with LF")
    lines = events_raw[:-1].split(b"\n")
    events: list[dict[str, Any]] = []
    seen_event_ids: set[str] = set()
    evidence_digests_found: dict[str, str] = {}
    terminal_count = 0

    for idx, line in enumerate(lines, start=1):
        if not line:
            raise ValueError(f"Blank line in events.jsonl at line {idx}")
        if len(line) > MAX_EVENT_BYTES:
            raise ValueError(f"Event line {idx} exceeds 64 KiB")
        ev = strict_json_loads(line)
        _assert_schema_valid(validators["event"], ev, f"events.jsonl line {idx}")
        assert_no_sensitive_leaks(ev, artifact_name=f"events.jsonl line {idx}")
        if ev["seq"] != idx:
            raise ValueError(f"Broken seq at line {idx}: expected {idx}, got {ev['seq']}")
        if ev["event_id"] in seen_event_ids:
            raise ValueError(f"Duplicate event_id: {ev['event_id']}")
        seen_event_ids.add(ev["event_id"])
        if ev["run_id"] != manifest["run_id"] or ev["trace_id"] != manifest["trace_id"]:
            raise ValueError(f"run_id/trace_id mismatch on event {ev['event_id']}")
        if ev["type"] == "run.finished":
            terminal_count += 1
        if ev["type"] == "tool.completed":
            for rec in ev["payload"]["evidence"]:
                computed = canonical_sha256(rec["values"])
                if computed != rec["content_sha256"]:
                    raise ValueError(f"Evidence content_sha256 mismatch on {rec['evidence_id']}")
                evidence_digests_found[rec["evidence_id"]] = computed
        events.append(ev)

    if terminal_count != 1:
        raise ValueError(f"Expected exactly 1 run.finished event, found {terminal_count}")
    if len(events) != manifest["event_count"] or len(events) != manifest["last_seq"]:
        raise ValueError("Manifest event_count / last_seq mismatch")
    if events[-1]["event_id"] != manifest["terminal_event_id"]:
        raise ValueError("Manifest terminal_event_id mismatch")
    if evidence_digests_found != manifest["evidence_digests"] or len(evidence_digests_found) != manifest["evidence_count"]:
        raise ValueError("Manifest evidence_digests / evidence_count mismatch")

    result = strict_json_loads((bdir / "result.json").read_bytes())
    _assert_schema_valid(validators["result"], result, "result.json")
    assert_no_sensitive_leaks(result, artifact_name="result.json")
    if result["run_id"] != manifest["run_id"] or result["trace_id"] != manifest["trace_id"]:
        raise ValueError("result.json run_id/trace_id mismatch with manifest")
    if result["execution_status"] != manifest["execution_status"] or result["answer_outcome"] != manifest["answer_outcome"]:
        raise ValueError("result.json status/outcome mismatch with manifest")

    # Verify every claim's evidence_id / value_key / input_refs resolves to committed same-Run evidence
    evidence_records_by_id: dict[str, dict[str, Any]] = {}
    for ev in events:
        if ev["type"] == "tool.completed" and ev["payload"]["status"] == "ok" and ev["payload"]["executed"] is True:
            for rec in ev["payload"]["evidence"]:
                evidence_records_by_id[rec["evidence_id"]] = rec

    for claim in result["claims"]:
        ev_id = claim.get("evidence_id")
        vk = claim.get("value_key")
        if claim["kind"] == "observed":
            if ev_id not in evidence_records_by_id:
                raise ValueError(f"Uncommitted or cross-run evidence_id referenced by claim {claim['claim_id']}: {ev_id}")
            ev_rec = evidence_records_by_id[ev_id]
            if ev_rec["run_id"] != manifest["run_id"] or ev_rec["snapshot_sha256"] != manifest["snapshot_sha256"]:
                raise ValueError(f"Evidence run/snapshot mismatch on {ev_id}")
            if vk not in ev_rec["values"]:
                raise ValueError(f"Claim {claim['claim_id']} references missing value_key {vk!r} in {ev_id}")
            if ev_rec["values"][vk] != claim["value"]:
                raise ValueError(
                    f"Claim {claim['claim_id']} value {claim['value']!r} != evidence {ev_id}.{vk} {ev_rec['values'][vk]!r}"
                )
        elif claim["kind"] == "derived":
            for ref in claim.get("input_refs") or []:
                ref_ev_id = ref["evidence_id"]
                ref_vk = ref["value_key"]
                if ref_ev_id not in evidence_records_by_id:
                    raise ValueError(f"Derived claim {claim['claim_id']} cites uncommitted evidence_id {ref_ev_id}")
                if ref_vk not in evidence_records_by_id[ref_ev_id]["values"]:
                    raise ValueError(
                        f"Derived claim {claim['claim_id']} cites missing value_key {ref_vk!r} in {ref_ev_id}"
                    )

    return {
        "valid": True,
        "run_id": manifest["run_id"],
        "event_count": len(events),
        "evidence_count": len(evidence_digests_found),
        "execution_status": manifest["execution_status"],
        "answer_outcome": manifest["answer_outcome"],
    }
