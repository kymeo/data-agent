"""Test helper constructing strictly valid and mutated Contract v1.0 bundles."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from eval_suite.contract import sha256_canonical_json, sha256_raw_bytes

DEFAULT_SNAPSHOT_SHA = "a1b2c3d4e5f60718293a4b5c6d7e8f90a1b2c3d4e5f60718293a4b5c6d7e8f90"
DEFAULT_QUERY_FP = "2222222222222222222222222222222222222222222222222222222222222222"


def write_bundle(
    bundle_dir: Path,
    *,
    events: list[dict[str, Any]],
    result: dict[str, Any],
    manifest_overrides: dict[str, Any] | None = None,
    write_manifest: bool = True,
    corrupt_events_digest: bool = False,
) -> Path:
    bundle_dir.mkdir(parents=True, exist_ok=True)

    events_lines = [json.dumps(e, separators=(",", ":"), ensure_ascii=False) for e in events]
    events_text = "\n".join(events_lines) + ("\n" if events_lines else "")
    events_bytes = events_text.encode("utf-8")
    (bundle_dir / "events.jsonl").write_bytes(events_bytes)

    result_text = json.dumps(result, indent=2, ensure_ascii=False) + "\n"
    result_bytes = result_text.encode("utf-8")
    (bundle_dir / "result.json").write_bytes(result_bytes)

    if write_manifest:
        producer_id = events[0]["producer_id"] if events else result.get("producer_id", "data-agent.local")
        run_id = events[0]["run_id"] if events else result.get("run_id", "run-empty")
        trace_id = events[0]["trace_id"] if events else result.get("trace_id", "11111111111111111111111111111111")
        max_seq = max((int(e["seq"]) for e in events), default=0)
        term_ev = next((e for e in reversed(events) if e.get("type") == "run.finished"), None)
        term_id = term_ev["event_id"] if term_ev else f"{run_id}-e{max_seq:02d}"

        ev_digests: dict[str, str] = {}
        ev_count = 0
        for e in events:
            if e.get("type") == "tool.completed":
                for item in e.get("payload", {}).get("evidence", []):
                    ev_count += 1
                    if "evidence_id" in item and "content_sha256" in item:
                        ev_digests[item["evidence_id"]] = item["content_sha256"]

        events_sha = "0" * 64 if corrupt_events_digest else sha256_raw_bytes(events_bytes)
        manifest: dict[str, Any] = {
            "schema_version": "1.0",
            "digest_algorithm": "sha256",
            "canonicalization": "jcs-utf8-v1",
            "producer_id": producer_id,
            "producer_version": "0.1.0-m1",
            "run_id": run_id,
            "trace_id": trace_id,
            "session_id": result.get("session_id"),
            "parent_run_id": result.get("parent_run_id"),
            "parent_relation": result.get("parent_relation"),
            "request_id": result.get("request_id", f"req-{run_id}"),
            "execution_mode": result.get("execution_mode", "rule_baseline"),
            "snapshot_ref": result.get("snapshot_ref", "synth-ecom-145-v1"),
            "snapshot_sha256": result.get("snapshot_sha256", DEFAULT_SNAPSHOT_SHA),
            "execution_status": result.get("execution_status", "completed"),
            "answer_outcome": result.get("answer_outcome", "answered"),
            "telemetry_status": "complete",
            "event_count": len(events),
            "first_seq": 1,
            "last_seq": max_seq,
            "terminal_event_id": term_id,
            "terminal_event_type": "run.finished",
            "evidence_count": ev_count,
            "evidence_digests": ev_digests,
            "published_at": "2026-12-16T08:00:05Z",
            "retention_ttl_days": 90,
            "files": {
                "events.jsonl": {"sha256": events_sha, "size_bytes": len(events_bytes)},
                "result.json": {"sha256": sha256_raw_bytes(result_bytes), "size_bytes": len(result_bytes)},
            },
        }
        if manifest_overrides:
            manifest.update(manifest_overrides)
        (bundle_dir / "manifest.json").write_bytes(
            (json.dumps(manifest, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
        )

    return bundle_dir


def make_evidence(
    *,
    evidence_id: str,
    run_id: str,
    origin_event_id: str,
    origin_span_id: str,
    tool_name: str,
    values: dict[str, Any],
    snapshot_sha256: str = DEFAULT_SNAPSHOT_SHA,
    scope_ref: str = "fixture-all",
    metric: str | None = "cohort_net_sales",
    metric_version: str | None = "1",
    from_date: str | None = "2026-05-01",
    to_date: str | None = "2026-06-01",
    coverage: str = "complete",
    currency: str | None = "CNY",
    filters: dict[str, Any] | None = None,
    dimensions: list[str] | None = None,
    missing_partitions: list[str] | None = None,
) -> dict[str, Any]:
    rec: dict[str, Any] = {
        "evidence_id": evidence_id,
        "run_id": run_id,
        "origin_event_id": origin_event_id,
        "origin_span_id": origin_span_id,
        "snapshot_sha256": snapshot_sha256,
        "scope_ref": scope_ref,
        "tool_name": tool_name,
        "tool_version": "1",
        "query_fingerprint": DEFAULT_QUERY_FP,
        "metric": metric,
        "metric_version": metric_version,
        "from": from_date,
        "to": to_date,
        "timezone": "Asia/Shanghai",
        "coverage": coverage,
        "truncated": False,
        "row_count": 1,
        "currency": currency,
        "values": values,
        "content_sha256": sha256_canonical_json(values),
    }
    if filters is not None:
        rec["filters"] = filters
    if dimensions is not None:
        rec["dimensions"] = dimensions
    if missing_partitions is not None:
        rec["missing_partitions"] = missing_partitions
    return rec


def make_v1_bundle(
    bundle_dir: Path,
    *,
    run_id: str = "run-145-test-001",
    trace_id: str = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaa01",
    producer_id: str = "data-agent.local",
    snapshot_ref: str = "synth-ecom-145-v1",
    snapshot_sha256: str = DEFAULT_SNAPSHOT_SHA,
    scope_ref: str = "fixture-all",
    from_date: str = "2026-05-01",
    to_date: str = "2026-06-01",
    claim_from: str | None = None,
    claim_to: str | None = None,
    metric: str = "cohort_net_sales",
    metric_version: str = "1",
    net_cents: int = 14500,
    paid_cents: int = 16000,
    refund_cents: int = 1500,
    claim_net_cents: int | None = None,
    evidence_id: str = "ev02",
    claim_evidence_id: str | None = None,
    channel: str | None = None,
    tool_order: str = "direct",  # direct | alt_reversed | alt_breakdown | skip_coverage
    execution_status: str = "completed",
    answer_outcome: str = "answered",
    evidence_source: str = "tool_boundary_observed",
    summary: str = "2026年5月净销售额为 145.00 元（14500 分，CNY）。",
    limitations: list[dict[str, Any]] | None = None,
    clarification: dict[str, Any] | None = None,
    claims_override: list[dict[str, Any]] | None = None,
    write_manifest: bool = True,
    corrupt_events_digest: bool = False,
    extra_tool_steps: list[dict[str, Any]] | None = None,
    include_resume: bool = False,
    resume_snapshot_sha256: str | None = None,
    include_retry: bool = False,
) -> Path:
    root_span = "0000000000000001"
    events: list[dict[str, Any]] = []
    seq = 1
    span_counter = 2

    def next_span() -> str:
        nonlocal span_counter
        s = f"{span_counter:016x}"
        span_counter += 1
        return s

    def add(etype: str, span_kind: str, span_id: str, parent_span_id: str | None, payload: dict[str, Any]) -> str:
        nonlocal seq
        eid = f"{run_id}-e{seq:02d}"
        events.append(
            {
                "schema_version": "1.0",
                "producer_id": producer_id,
                "event_id": eid,
                "seq": seq,
                "occurred_at": f"2026-12-16T08:00:{seq:02d}Z",
                "session_id": f"sess-{run_id}",
                "run_id": run_id,
                "trace_id": trace_id,
                "span_id": span_id,
                "parent_span_id": parent_span_id,
                "span_kind": span_kind,
                "type": etype,
                "payload": payload,
            }
        )
        seq += 1
        return eid

    add(
        "run.started",
        "run",
        root_span,
        None,
        {
            "request_id": f"req-{run_id}",
            "run_id_source": "caller",
            "parent_run_id": None,
            "parent_relation": None,
            "producer_version": "0.1.0-m1",
            "code_version": "test-suite",
            "execution_mode": "rule_baseline",
            "provider": None,
            "model": None,
            "sampling": None,
            "prompt_fingerprint": None,
            "snapshot_ref": snapshot_ref,
            "snapshot_sha256": snapshot_sha256,
            "as_of": "2026-06-01T00:00:00Z",
            "timezone": "Asia/Shanghai",
            "scope_ref": scope_ref,
            "metric_version": metric_version,
            "policy_version": "1",
            "tool_versions": {
                "check_coverage": "1",
                "describe_metric": "1",
                "query_metric": "1",
                "inspect_breakdown": "1",
                "reconcile_totals": "1",
            },
            "budget": {
                "max_tool_attempts": 8,
                "max_model_attempts": 9,
                "query_timeout_ms": 2000,
                "run_timeout_ms": 45000,
                "max_rows": 200,
                "max_cost_cents": 0,
            },
        },
    )

    phys_attempts = 0
    logical_ids: set[str] = set()
    executed_attempts = 0

    def add_tool(
        step_id: str,
        tool_call_id: str,
        tool_name: str,
        args: dict[str, Any],
        *,
        attempt: int = 1,
        status: str = "ok",
        executed: bool | None = True,
        ev_builder: Any = None,
        error: dict[str, Any] | None = None,
        uses_evidence_ids: list[str] | None = None,
        depends_on_span_ids: list[str] | None = None,
    ) -> str:
        nonlocal phys_attempts, executed_attempts
        sid = next_span()
        phys_attempts += 1
        logical_ids.add(tool_call_id)
        if executed is True:
            executed_attempts += 1
        start_p: dict[str, Any] = {
            "step_id": step_id,
            "tool_call_id": tool_call_id,
            "attempt": attempt,
            "decision_event_id": None,
            "tool_name": tool_name,
            "tool_version": "1",
            "args": args,
        }
        if depends_on_span_ids:
            start_p["depends_on_span_ids"] = depends_on_span_ids
        add("tool.started", "tool", sid, root_span, start_p)

        comp_eid = f"{run_id}-e{seq:02d}"
        ev_list = [ev_builder(comp_eid, sid)] if (ev_builder and status == "ok" and executed is True) else []
        comp_p: dict[str, Any] = {
            "step_id": step_id,
            "tool_call_id": tool_call_id,
            "attempt": attempt,
            "decision_event_id": None,
            "tool_name": tool_name,
            "tool_version": "1",
            "status": status,
            "executed": executed,
            "elapsed_ms": 10 if executed is not None else None,
            "error": error,
            "evidence": ev_list,
            "evidence_source": evidence_source,
        }
        if uses_evidence_ids:
            comp_p["uses_evidence_ids"] = uses_evidence_ids
        add("tool.completed", "tool", sid, root_span, comp_p)
        return sid

    q_args: dict[str, Any] = {
        "metric": metric,
        "from": from_date,
        "to": to_date,
        "timezone": "Asia/Shanghai",
        "scope_ref": scope_ref,
    }
    filters: dict[str, Any] = {}
    if channel:
        q_args["filters"] = {"channel": channel}
        filters["channel"] = channel

    metric_vals = {
        "net_cents": net_cents,
        "paid_cents": paid_cents,
        "refund_cents": refund_cents,
        "order_count": 2,
    }

    def build_cov(eid: str, sid: str) -> dict[str, Any]:
        return make_evidence(
            evidence_id="ev01",
            run_id=run_id,
            origin_event_id=eid,
            origin_span_id=sid,
            tool_name="check_coverage",
            values={"coverage": "complete", "missing_partitions": [], "partition_count": 31},
            snapshot_sha256=snapshot_sha256,
            scope_ref=scope_ref,
            metric=None,
            metric_version=None,
            from_date=from_date,
            to_date=to_date,
            currency=None,
            missing_partitions=[],
        )

    def build_metric(eid: str, sid: str) -> dict[str, Any]:
        return make_evidence(
            evidence_id=evidence_id,
            run_id=run_id,
            origin_event_id=eid,
            origin_span_id=sid,
            tool_name="query_metric",
            values=metric_vals,
            snapshot_sha256=snapshot_sha256,
            scope_ref=scope_ref,
            metric=metric,
            metric_version=metric_version,
            from_date=from_date,
            to_date=to_date,
            filters=filters,
        )

    if tool_order == "direct":
        add_tool("st01", "tc01", "check_coverage", {"from": from_date, "to": to_date, "scope_ref": scope_ref}, ev_builder=build_cov)
        if include_retry:
            add_tool(
                "st02",
                "tc02",
                "query_metric",
                q_args,
                attempt=1,
                status="timeout",
                executed=True,
                error={"code": "QUERY_TIMEOUT", "category": "timeout", "retryable": True, "safe_message": "Timed out"},
            )
            add_tool("st02", "tc02", "query_metric", q_args, attempt=2, ev_builder=build_metric)
        else:
            add_tool("st02", "tc02", "query_metric", q_args, ev_builder=build_metric)
    elif tool_order == "alt_reversed":
        add_tool("st01", "tc01", "query_metric", q_args, ev_builder=build_metric)
        add_tool("st02", "tc02", "check_coverage", {"from": from_date, "to": to_date, "scope_ref": scope_ref}, ev_builder=build_cov)
    elif tool_order == "alt_breakdown":
        add_tool(
            "st01",
            "tc01",
            "describe_metric",
            {"metric": metric},
            ev_builder=lambda eid, sid: make_evidence(
                evidence_id="ev00",
                run_id=run_id,
                origin_event_id=eid,
                origin_span_id=sid,
                tool_name="describe_metric",
                values={"metric": metric, "metric_version": metric_version},
                snapshot_sha256=snapshot_sha256,
                scope_ref=scope_ref,
                metric=metric,
                metric_version=metric_version,
                from_date=None,
                to_date=None,
                coverage="not_applicable",
            ),
        )
        add_tool(
            "st02",
            "tc02",
            "inspect_breakdown",
            {**q_args, "group_by": ["channel"]},
            ev_builder=lambda eid, sid: make_evidence(
                evidence_id=evidence_id,
                run_id=run_id,
                origin_event_id=eid,
                origin_span_id=sid,
                tool_name="inspect_breakdown",
                values={
                    **metric_vals,
                    "groups": [
                        {"channel": "direct", "net_cents": 8500},
                        {"channel": "organic", "net_cents": 6000},
                    ],
                },
                snapshot_sha256=snapshot_sha256,
                scope_ref=scope_ref,
                metric=metric,
                metric_version=metric_version,
                from_date=from_date,
                to_date=to_date,
                dimensions=["channel"],
                filters=filters,
            ),
        )
        add_tool("st03", "tc03", "check_coverage", {"from": from_date, "to": to_date, "scope_ref": scope_ref}, ev_builder=build_cov)
    elif tool_order == "skip_coverage":
        add_tool("st01", "tc01", "query_metric", q_args, ev_builder=build_metric)

    if include_resume:
        add(
            "run.resumed",
            "run",
            root_span,
            None,
            {
                "checkpoint_seq": seq - 1,
                "snapshot_sha256": resume_snapshot_sha256 or snapshot_sha256,
                "policy_version": "1",
                "scope_ref": scope_ref,
                "completed_step_ids": ["st01"],
                "interrupted_span_ids": [],
                "lease_epoch": 2,
            },
        )

    if extra_tool_steps:
        for step in extra_tool_steps:
            add_tool(**step)

    reported_net = claim_net_cents if claim_net_cents is not None else net_cents
    cited_ev = claim_evidence_id if claim_evidence_id is not None else evidence_id
    c_from = claim_from if claim_from is not None else from_date
    c_to = claim_to if claim_to is not None else to_date

    claims = (
        claims_override
        if claims_override is not None
        else [
            {
                "claim_id": "c01",
                "kind": "observed",
                "metric": metric,
                "dimension_key": {"channel": channel} if channel else None,
                "evidence_id": cited_ev,
                "value_key": "net_cents",
                "value": reported_net,
                "unit": "cents",
                "currency": "CNY",
                "from": c_from,
                "to": c_to,
                "timezone": "Asia/Shanghai",
            }
        ]
    )

    budget_usage = {
        "physical_tool_attempts": phys_attempts,
        "logical_tool_calls": len(logical_ids),
        "executed_tool_attempts": executed_attempts,
        "physical_model_attempts": 0,
        "elapsed_ms": 42,
    }
    lims = limitations if limitations is not None else []
    reason_code = "OK" if answer_outcome == "answered" else answer_outcome.upper()

    add(
        "run.finished",
        "run",
        root_span,
        None,
        {
            "execution_status": execution_status,
            "answer_outcome": answer_outcome,
            "telemetry_status": "complete",
            "final_seq": seq,
            "reason_code": reason_code,
            "elapsed_ms": 42,
            "usage": None,
            "budget_usage": budget_usage,
            "claims": claims,
            "limitations": lims,
            "clarification": clarification,
            "error": None,
        },
    )

    result = {
        "schema_version": "1.0",
        "producer_id": producer_id,
        "run_id": run_id,
        "trace_id": trace_id,
        "session_id": f"sess-{run_id}",
        "parent_run_id": None,
        "parent_relation": None,
        "request_id": f"req-{run_id}",
        "execution_mode": "rule_baseline",
        "snapshot_ref": snapshot_ref,
        "snapshot_sha256": snapshot_sha256,
        "as_of": "2026-06-01T00:00:00Z",
        "execution_status": execution_status,
        "answer_outcome": answer_outcome,
        "reason_code": reason_code,
        "summary": summary,
        "claims": claims,
        "limitations": lims,
        "clarification": clarification,
        "error": None,
        "budget_usage": budget_usage,
        "usage": None,
    }

    return write_bundle(
        bundle_dir,
        events=events,
        result=result,
        write_manifest=write_manifest,
        corrupt_events_digest=corrupt_events_digest,
    )
