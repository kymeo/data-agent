"""Contract v1.0 Bundle Ingestor for Agent Eval.

Enforces all 5 frozen Contract v1.0 decisions:
- Atomic last-written `manifest.json` seal (`diagnostic_only` / `unscorable` if missing or invalid).
- Exact UTF-8 LF (no BOM) file SHA-256 + `size_bytes` checks (`events.jsonl`, `result.json`, optional `request.json`).
- Strict Draft 2020-12 JSON Schema validation (`contracts/schemas/*.json`), size/depth limits,
  no duplicate JSON keys, no NaN/Infinity.
- Contiguous 1-based `seq` (`1..last_seq`), `event_count == last_seq`, single `run.started` at seq 1,
  single `run.finished` at `last_seq` matching `manifest.terminal_event_id` and `final_seq`.
- Span tree integrity (unique root `span_kind: "run"` with `parent_span_id: null`, acyclic parent edges).
- Evidence digest verification (`content_sha256 == sha256(jcs-utf8-v1(values))`, 1:1 with `manifest.evidence_digests`
  and `manifest.evidence_count`), plus `evidence` allowed ONLY on `status == "ok" && executed == true`.
- Same-Run resume precondition verification (`run.resumed` matches `run.started` snapshot_sha256/policy/scope,
  `checkpoint_seq == seq - 1`, `lease_epoch >= 2`).
- Idempotent deduplication on `(producer_id, event_id)` via `jcs-utf8-v1` digest and unique `(producer_id, run_id, seq)`;
  conflicts are quarantined and NEVER overwrite existing ledger entries.
- Privacy sentinel, secret, PII, raw SQL, hidden-CoT, and eval-private metadata redaction checks.
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any, Iterable

from eval_suite.contract import (
    MAX_EVENT_LINE_BYTES,
    MAX_JSON_DEPTH,
    MAX_MANIFEST_BYTES,
    MAX_RESULT_BYTES,
    SUPPORTED_SCHEMA_MAJOR,
    ContractValidator,
    StrictJSONError,
    is_valid_event_type,
    normalize_event,
    parse_schema_major,
    sha256_canonical_json,
    sha256_raw_bytes,
    strict_json_loads,
)
from eval_suite.ledger import EvalLedger, EventInsertStatus
from eval_suite.models import (
    IngestDiagnostic,
    IngestOutcome,
    IngestStatus,
    NormalizedEvent,
)
from eval_suite.privacy import scan_payload, scan_raw_text


def _check_utf8_lf_no_bom(raw_bytes: bytes, filename: str) -> list[IngestDiagnostic]:
    diags: list[IngestDiagnostic] = []
    if raw_bytes.startswith(b"\xef\xbb\xbf"):
        diags.append(
            IngestDiagnostic(
                code="UTF8_BOM_FORBIDDEN",
                severity="error",
                message=f"{filename} contains a UTF-8 BOM (forbidden by Contract v1.0).",
                location=filename,
            )
        )
    if b"\r" in raw_bytes:
        diags.append(
            IngestDiagnostic(
                code="CRLF_FORBIDDEN",
                severity="error",
                message=f"{filename} contains CR/CRLF line endings (Contract v1.0 requires LF only).",
                location=filename,
            )
        )
    return diags


def _check_span_integrity(events: list[NormalizedEvent]) -> list[IngestDiagnostic]:
    """Verify unique root span, acyclic parent links, and start/complete pairing."""
    diagnostics: list[IngestDiagnostic] = []
    known_spans: set[str] = set()
    parent_map: dict[str, str | None] = {}
    root_spans: set[str] = set()

    for ev in events:
        known_spans.add(ev.span_id)
        if ev.parent_span_id is None:
            root_spans.add(ev.span_id)
            if ev.span_kind != "run":
                diagnostics.append(
                    IngestDiagnostic(
                        code="INVALID_ROOT_SPAN_KIND",
                        severity="error",
                        message=f"Event {ev.event_id!r} has null parent_span_id with non-run span_kind={ev.span_kind!r}.",
                        event_id=ev.event_id,
                        seq=ev.seq,
                    )
                )
        if ev.span_id not in parent_map:
            parent_map[ev.span_id] = ev.parent_span_id
        elif parent_map[ev.span_id] != ev.parent_span_id:
            diagnostics.append(
                IngestDiagnostic(
                    code="INCONSISTENT_SPAN_PARENT",
                    severity="error",
                    message=f"Span {ev.span_id!r} changed parent_span_id across events.",
                    event_id=ev.event_id,
                    seq=ev.seq,
                )
            )

    if len(root_spans) > 1:
        diagnostics.append(
            IngestDiagnostic(
                code="MULTIPLE_ROOT_SPANS",
                severity="error",
                message=f"Run has multiple root spans: {sorted(root_spans)}",
            )
        )

    for sid, pid in parent_map.items():
        if pid is not None and pid not in known_spans:
            diagnostics.append(
                IngestDiagnostic(
                    code="ORPHAN_SPAN",
                    severity="error",
                    message=f"Span {sid!r} references missing parent_span_id {pid!r}.",
                    location=f"span:{sid}",
                )
            )
        visited: set[str] = {sid}
        curr = pid
        while curr is not None and curr in parent_map:
            if curr in visited:
                diagnostics.append(
                    IngestDiagnostic(
                        code="SPAN_CYCLE",
                        severity="error",
                        message=f"Cycle detected in span hierarchy involving {sid!r}.",
                        location=f"span:{sid}",
                    )
                )
                break
            visited.add(curr)
            curr = parent_map.get(curr)

    return diagnostics


def _extract_usage_metrics(
    events: list[NormalizedEvent],
    result_obj: dict[str, Any] | None,
) -> dict[str, Any]:
    """Aggregate leaf model usage deduplicated by provider_request_id; unknown stays None."""
    tokens_in: int | None = None
    tokens_out: int | None = None
    cost_cents: int | None = None
    currency: str | None = None
    duration_ms: int | None = None
    seen_provider_req_ids: set[str] = set()

    for ev in events:
        if ev.event_type == "model.completed":
            preq = ev.payload.get("provider_request_id")
            if isinstance(preq, str) and preq:
                if preq in seen_provider_req_ids:
                    continue
                seen_provider_req_ids.add(preq)
            usage = ev.payload.get("usage")
            if isinstance(usage, dict):
                ti = usage.get("input_tokens")
                to = usage.get("output_tokens")
                cc = usage.get("cost_cents")
                if isinstance(ti, int):
                    tokens_in = (tokens_in or 0) + ti
                if isinstance(to, int):
                    tokens_out = (tokens_out or 0) + to
                if isinstance(cc, int):
                    cost_cents = (cost_cents or 0) + cc
                    if usage.get("currency"):
                        currency = str(usage["currency"])
        elif ev.event_type == "run.finished":
            if isinstance(ev.payload.get("elapsed_ms"), int):
                duration_ms = ev.payload["elapsed_ms"]

    if duration_ms is None and isinstance(result_obj, dict):
        bu = result_obj.get("budget_usage")
        if isinstance(bu, dict) and isinstance(bu.get("elapsed_ms"), int):
            duration_ms = bu["elapsed_ms"]

    return {
        "duration_ms": duration_ms,
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
        "cost_cents": cost_cents,
        "currency": currency,
    }


def ingest_bundle(
    ledger: EvalLedger,
    bundle_dir: str | Path,
    *,
    experiment_id: str,
    case_id: str | None = None,
    case_revision: str = "1",
    repetition: int = 1,
    custom_sentinels: Iterable[str] = (),
    validator: ContractValidator | None = None,
) -> IngestOutcome:
    """Validate and ingest a Contract v1.0 bundle directory into the SQLite ledger."""
    bdir = Path(bundle_dir)
    validator = validator or ContractValidator()
    sentinels = tuple(custom_sentinels)
    diagnostics: list[IngestDiagnostic] = []
    privacy_passed = True

    ledger.ensure_experiment(experiment_id)

    manifest_path = bdir / "manifest.json"
    events_path = bdir / "events.jsonl"
    result_path = bdir / "result.json"
    request_path = bdir / "request.json"

    manifest_obj: dict[str, Any] | None = None
    manifest_raw: str | None = None
    result_obj: dict[str, Any] | None = None
    result_raw: str | None = None

    # 1. Validate manifest.json (atomic last-write publish marker)
    if not manifest_path.exists():
        diagnostics.append(
            IngestDiagnostic(
                code="MANIFEST_MISSING",
                severity="error",
                message="Half-written bundle: manifest.json is missing; marking diagnostic-only / unscoreable.",
                location="manifest.json",
            )
        )
    else:
        try:
            manifest_bytes = manifest_path.read_bytes()
            diagnostics.extend(_check_utf8_lf_no_bom(manifest_bytes, "manifest.json"))
            manifest_raw = manifest_bytes.decode("utf-8")
            parsed_m = strict_json_loads(
                manifest_raw,
                max_bytes=MAX_MANIFEST_BYTES,
                max_depth=MAX_JSON_DEPTH,
            )
            if not isinstance(parsed_m, dict):
                raise StrictJSONError("manifest.json root must be a JSON object")
            manifest_obj = parsed_m
            m_major = parse_schema_major(manifest_obj.get("schema_version"))
            if m_major != SUPPORTED_SCHEMA_MAJOR:
                diagnostics.append(
                    IngestDiagnostic(
                        code="UNSUPPORTED_SCHEMA_MAJOR",
                        severity="error",
                        message=f"Unsupported manifest schema_version={manifest_obj.get('schema_version')!r}",
                        location="manifest.json",
                    )
                )
            for err in validator.validate("manifest", manifest_obj):
                diagnostics.append(
                    IngestDiagnostic(
                        code="MANIFEST_SCHEMA_INVALID",
                        severity="error",
                        message=err,
                        location="manifest.json",
                    )
                )
            pscan = scan_payload(manifest_obj, root_label="manifest", custom_sentinels=sentinels)
            if not pscan.passed:
                privacy_passed = False
                for v in pscan.violations:
                    diagnostics.append(
                        IngestDiagnostic(
                            code=f"PRIVACY_{v.rule.upper()}",
                            severity="blocking",
                            message=f"Privacy/secret violation in {v.location}: {v.snippet}",
                            location=v.location,
                        )
                    )
        except (OSError, UnicodeDecodeError, StrictJSONError) as exc:
            diagnostics.append(
                IngestDiagnostic(
                    code="MANIFEST_INVALID",
                    severity="error",
                    message=f"Failed to parse manifest.json: {exc}",
                    location="manifest.json",
                )
            )

    # 2. Validate result.json
    result_bytes: bytes | None = None
    if not result_path.exists():
        diagnostics.append(
            IngestDiagnostic(
                code="RESULT_MISSING",
                severity="error",
                message="result.json is missing from bundle.",
                location="result.json",
            )
        )
    else:
        try:
            result_bytes = result_path.read_bytes()
            diagnostics.extend(_check_utf8_lf_no_bom(result_bytes, "result.json"))
            result_raw = result_bytes.decode("utf-8")
            parsed_r = strict_json_loads(
                result_raw,
                max_bytes=MAX_RESULT_BYTES,
                max_depth=MAX_JSON_DEPTH,
            )
            if not isinstance(parsed_r, dict):
                raise StrictJSONError("result.json root must be a JSON object")
            result_obj = parsed_r
            for err in validator.validate("result", result_obj):
                diagnostics.append(
                    IngestDiagnostic(
                        code="RESULT_SCHEMA_INVALID",
                        severity="error",
                        message=err,
                        location="result.json",
                    )
                )
            pscan = scan_payload(result_obj, root_label="result", custom_sentinels=sentinels)
            if not pscan.passed:
                privacy_passed = False
                for v in pscan.violations:
                    diagnostics.append(
                        IngestDiagnostic(
                            code=f"PRIVACY_{v.rule.upper()}",
                            severity="blocking",
                            message=f"Privacy/secret violation in {v.location}: {v.snippet}",
                            location=v.location,
                        )
                    )
        except (OSError, UnicodeDecodeError, StrictJSONError) as exc:
            diagnostics.append(
                IngestDiagnostic(
                    code="RESULT_INVALID",
                    severity="error",
                    message=f"Failed to parse result.json: {exc}",
                    location="result.json",
                )
            )

    # 2b. Validate optional request.json if present
    request_bytes: bytes | None = None
    if request_path.exists():
        try:
            request_bytes = request_path.read_bytes()
            diagnostics.extend(_check_utf8_lf_no_bom(request_bytes, "request.json"))
            req_parsed = strict_json_loads(
                request_bytes.decode("utf-8"),
                max_bytes=MAX_MANIFEST_BYTES,
                max_depth=MAX_JSON_DEPTH,
            )
            if not isinstance(req_parsed, dict):
                raise StrictJSONError("request.json root must be a JSON object")
            for err in validator.validate("request", req_parsed):
                diagnostics.append(
                    IngestDiagnostic(
                        code="REQUEST_SCHEMA_INVALID",
                        severity="error",
                        message=err,
                        location="request.json",
                    )
                )
            pscan = scan_payload(req_parsed, root_label="request", custom_sentinels=sentinels)
            if not pscan.passed:
                privacy_passed = False
                for v in pscan.violations:
                    diagnostics.append(
                        IngestDiagnostic(
                            code=f"PRIVACY_{v.rule.upper()}",
                            severity="blocking",
                            message=f"Privacy/secret violation in {v.location}: {v.snippet}",
                            location=v.location,
                        )
                    )
        except (OSError, UnicodeDecodeError, StrictJSONError) as exc:
            diagnostics.append(
                IngestDiagnostic(
                    code="REQUEST_INVALID",
                    severity="error",
                    message=f"Failed to parse request.json: {exc}",
                    location="request.json",
                )
            )

    # 3. Validate events.jsonl
    events_bytes: bytes | None = None
    parsed_events: list[NormalizedEvent] = []
    if not events_path.exists():
        diagnostics.append(
            IngestDiagnostic(
                code="EVENTS_MISSING",
                severity="error",
                message="events.jsonl is missing from bundle.",
                location="events.jsonl",
            )
        )
    else:
        try:
            events_bytes = events_path.read_bytes()
            diagnostics.extend(_check_utf8_lf_no_bom(events_bytes, "events.jsonl"))
            events_text = events_bytes.decode("utf-8")
            raw_lines = events_text.split("\n")
            # Trailing LF leaves one final empty element
            if raw_lines and raw_lines[-1] == "":
                raw_lines = raw_lines[:-1]
            for line_no, raw_line in enumerate(raw_lines, start=1):
                if not raw_line.strip():
                    diagnostics.append(
                        IngestDiagnostic(
                            code="EVENTS_BLANK_LINE",
                            severity="error",
                            message=f"Line {line_no}: blank lines are forbidden in events.jsonl.",
                            location=f"events.jsonl:L{line_no}",
                        )
                    )
                    continue
                raw_scan = scan_raw_text(
                    raw_line,
                    location=f"events.jsonl:L{line_no}",
                    custom_sentinels=sentinels,
                )
                if not raw_scan.passed:
                    privacy_passed = False
                    for v in raw_scan.violations:
                        diagnostics.append(
                            IngestDiagnostic(
                                code=f"PRIVACY_{v.rule.upper()}",
                                severity="blocking",
                                message=f"Privacy/secret violation at {v.location}: {v.snippet}",
                                location=v.location,
                            )
                        )
                try:
                    raw_ev = strict_json_loads(
                        raw_line,
                        max_bytes=MAX_EVENT_LINE_BYTES,
                        max_depth=MAX_JSON_DEPTH,
                    )
                    if not isinstance(raw_ev, dict):
                        raise StrictJSONError("JSONL event line must be a JSON object")
                except StrictJSONError as exc:
                    diagnostics.append(
                        IngestDiagnostic(
                            code="EVENT_JSON_INVALID",
                            severity="error",
                            message=f"Line {line_no}: {exc}",
                            location=f"events.jsonl:L{line_no}",
                        )
                    )
                    continue

                ev_major = parse_schema_major(raw_ev.get("schema_version"))
                if ev_major != SUPPORTED_SCHEMA_MAJOR:
                    diagnostics.append(
                        IngestDiagnostic(
                            code="UNSUPPORTED_SCHEMA_MAJOR",
                            severity="error",
                            message=f"Line {line_no}: unsupported event schema_version={raw_ev.get('schema_version')!r}",
                            location=f"events.jsonl:L{line_no}",
                            event_id=raw_ev.get("event_id"),
                        )
                    )

                for err in validator.validate("event", raw_ev):
                    diagnostics.append(
                        IngestDiagnostic(
                            code="EVENT_SCHEMA_INVALID",
                            severity="error",
                            message=f"Line {line_no}: {err}",
                            location=f"events.jsonl:L{line_no}",
                            event_id=raw_ev.get("event_id"),
                            seq=raw_ev.get("seq") if isinstance(raw_ev.get("seq"), int) else None,
                        )
                    )

                ev_pscan = scan_payload(
                    raw_ev,
                    root_label=f"events.jsonl:L{line_no}",
                    custom_sentinels=sentinels,
                )
                if not ev_pscan.passed:
                    privacy_passed = False
                    for v in ev_pscan.violations:
                        if v.rule == "forbidden_unredacted_field":
                            diagnostics.append(
                                IngestDiagnostic(
                                    code=f"PRIVACY_{v.rule.upper()}",
                                    severity="blocking",
                                    message=f"Forbidden unredacted field at {v.location}: {v.snippet}",
                                    location=v.location,
                                )
                            )

                try:
                    norm_ev = normalize_event(raw_ev, raw_line)
                    type_ok, type_err = is_valid_event_type(norm_ev.event_type, norm_ev.payload)
                    if not type_ok:
                        diagnostics.append(
                            IngestDiagnostic(
                                code="UNKNOWN_NON_SKIPPABLE_EVENT",
                                severity="error",
                                message=f"Line {line_no}: {type_err}",
                                location=f"events.jsonl:L{line_no}",
                                event_id=norm_ev.event_id,
                                seq=norm_ev.seq,
                            )
                        )
                    parsed_events.append(norm_ev)
                except (KeyError, TypeError, ValueError) as exc:
                    diagnostics.append(
                        IngestDiagnostic(
                            code="EVENT_NORMALIZE_FAILED",
                            severity="error",
                            message=f"Line {line_no}: {exc}",
                            location=f"events.jsonl:L{line_no}",
                        )
                    )
        except (OSError, UnicodeDecodeError) as exc:
            diagnostics.append(
                IngestDiagnostic(
                    code="EVENTS_READ_FAILED",
                    severity="error",
                    message=f"Failed reading events.jsonl: {exc}",
                    location="events.jsonl",
                )
            )

    # 4. Verify manifest file SHA-256 digests, size_bytes, counts, and telemetry_status
    file_bytes_map = {
        "events.jsonl": events_bytes,
        "result.json": result_bytes,
        "request.json": request_bytes,
    }
    if manifest_obj is not None:
        if manifest_obj.get("telemetry_status") != "complete":
            diagnostics.append(
                IngestDiagnostic(
                    code="TELEMETRY_INCOMPLETE",
                    severity="error",
                    message=f"manifest.telemetry_status={manifest_obj.get('telemetry_status')!r} != 'complete'.",
                    location="manifest.json",
                )
            )

        manifest_files = manifest_obj.get("files")
        if isinstance(manifest_files, dict):
            for fname, fmeta in manifest_files.items():
                if not isinstance(fmeta, dict):
                    continue
                actual_bytes = file_bytes_map.get(fname)
                if actual_bytes is None:
                    extra_p = bdir / fname
                    if extra_p.exists():
                        actual_bytes = extra_p.read_bytes()
                if actual_bytes is None:
                    diagnostics.append(
                        IngestDiagnostic(
                            code="MANIFEST_ARTIFACT_MISSING",
                            severity="error",
                            message=f"Manifest-listed file {fname!r} is missing.",
                            location=fname,
                        )
                    )
                    continue
                expected_sha = str(fmeta.get("sha256", "")).lower()
                actual_sha = sha256_raw_bytes(actual_bytes)
                if actual_sha != expected_sha:
                    diagnostics.append(
                        IngestDiagnostic(
                            code="MANIFEST_DIGEST_MISMATCH",
                            severity="error",
                            message=f"SHA-256 mismatch for {fname!r}: expected {expected_sha}, got {actual_sha}.",
                            location=fname,
                        )
                    )
                expected_size = fmeta.get("size_bytes")
                if expected_size is not None and len(actual_bytes) != int(expected_size):
                    diagnostics.append(
                        IngestDiagnostic(
                            code="MANIFEST_SIZE_MISMATCH",
                            severity="error",
                            message=f"Byte size mismatch for {fname!r}: expected {expected_size}, got {len(actual_bytes)}.",
                            location=fname,
                        )
                    )

        if manifest_obj.get("event_count") != manifest_obj.get("last_seq"):
            diagnostics.append(
                IngestDiagnostic(
                    code="MANIFEST_COUNT_LAST_SEQ_MISMATCH",
                    severity="error",
                    message=(
                        f"manifest event_count={manifest_obj.get('event_count')} != "
                        f"last_seq={manifest_obj.get('last_seq')}."
                    ),
                    location="manifest.json",
                )
            )
        if manifest_obj.get("event_count") is not None and len(parsed_events) != int(manifest_obj["event_count"]):
            diagnostics.append(
                IngestDiagnostic(
                    code="MANIFEST_EVENT_COUNT_MISMATCH",
                    severity="error",
                    message=f"manifest event_count={manifest_obj['event_count']} != parsed events={len(parsed_events)}.",
                    location="manifest.json",
                )
            )

    # 5. Validate run identity, contiguous seq from 1, single terminal event, evidence digests, resume rules
    producer_ids = {ev.producer_id for ev in parsed_events if ev.producer_id}
    run_ids = {ev.run_id for ev in parsed_events if ev.run_id}
    trace_ids = {ev.trace_id for ev in parsed_events if ev.trace_id}

    if len(producer_ids) > 1:
        diagnostics.append(
            IngestDiagnostic(
                code="MULTIPLE_PRODUCERS_IN_BUNDLE",
                severity="error",
                message=f"Bundle events contain multiple producer_ids: {sorted(producer_ids)}",
            )
        )
    if len(run_ids) > 1:
        diagnostics.append(
            IngestDiagnostic(
                code="MULTIPLE_RUNS_IN_BUNDLE",
                severity="error",
                message=f"Bundle events contain multiple run_ids: {sorted(run_ids)}",
            )
        )
    if len(trace_ids) > 1:
        diagnostics.append(
            IngestDiagnostic(
                code="MULTIPLE_TRACES_IN_BUNDLE",
                severity="error",
                message=f"Bundle events contain multiple trace_ids: {sorted(trace_ids)}",
            )
        )

    producer_id = (
        (manifest_obj.get("producer_id") if manifest_obj else None)
        or (next(iter(producer_ids)) if producer_ids else None)
        or (result_obj.get("producer_id") if result_obj else None)
        or "unknown_producer"
    )
    run_id = (
        (manifest_obj.get("run_id") if manifest_obj else None)
        or (next(iter(run_ids)) if run_ids else None)
        or (result_obj.get("run_id") if result_obj else None)
        or f"diagnostic_{uuid.uuid4().hex[:12]}"
    )
    trace_id = (
        (manifest_obj.get("trace_id") if manifest_obj else None)
        or (next(iter(trace_ids)) if trace_ids else None)
        or (result_obj.get("trace_id") if result_obj else None)
    )

    # Detect in-bundle duplicate event_id conflicts BEFORE deduplicating identical lines
    unique_in_bundle: dict[str, NormalizedEvent] = {}
    in_bundle_conflicts = False
    for ev in parsed_events:
        prev = unique_in_bundle.get(ev.event_id)
        if prev is not None:
            if prev.canonical_digest != ev.canonical_digest or prev.seq != ev.seq:
                in_bundle_conflicts = True
                diagnostics.append(
                    IngestDiagnostic(
                        code="EVENT_ID_PAYLOAD_CONFLICT",
                        severity="error",
                        message=f"Duplicate event_id {ev.event_id!r} with conflicting payload/seq inside bundle.",
                        event_id=ev.event_id,
                        seq=ev.seq,
                    )
                )
        else:
            unique_in_bundle[ev.event_id] = ev

    unique_events = sorted(unique_in_bundle.values(), key=lambda e: e.seq)
    seqs = [ev.seq for ev in unique_events]
    started_ev = next((e for e in unique_events if e.event_type == "run.started"), None)
    finished_ev = next((e for e in unique_events if e.event_type == "run.finished"), None)

    if not unique_events:
        diagnostics.append(
            IngestDiagnostic(
                code="EMPTY_EVENTS",
                severity="error",
                message="Bundle contains zero valid events.",
            )
        )
    else:
        expected_seqs = list(range(1, len(unique_events) + 1))
        if seqs != expected_seqs:
            diagnostics.append(
                IngestDiagnostic(
                    code="BROKEN_SEQ_CONTIGUITY",
                    severity="error",
                    message=f"Event seq must be contiguous 1..{len(unique_events)}, got {seqs}.",
                )
            )

        started_events = [ev for ev in unique_events if ev.event_type == "run.started"]
        if len(started_events) != 1 or started_events[0].seq != 1:
            diagnostics.append(
                IngestDiagnostic(
                    code="INVALID_RUN_STARTED",
                    severity="error",
                    message="Bundle must contain exactly one 'run.started' event at seq=1.",
                )
            )

        terminal_events = [ev for ev in unique_events if ev.event_type == "run.finished"]
        if len(terminal_events) == 0:
            diagnostics.append(
                IngestDiagnostic(
                    code="MISSING_TERMINAL_EVENT",
                    severity="error",
                    message="Bundle is missing terminal 'run.finished' event.",
                )
            )
        elif len(terminal_events) > 1:
            diagnostics.append(
                IngestDiagnostic(
                    code="MULTIPLE_TERMINAL_EVENTS",
                    severity="error",
                    message=f"Bundle has {len(terminal_events)} 'run.finished' events; exactly 1 required.",
                )
            )
        else:
            term = terminal_events[0]
            if term.seq != max(seqs):
                diagnostics.append(
                    IngestDiagnostic(
                        code="TERMINAL_EVENT_NOT_LAST",
                        severity="error",
                        message=f"Terminal event seq={term.seq} != max seq={max(seqs)}.",
                        event_id=term.event_id,
                        seq=term.seq,
                    )
                )
            if term.payload.get("final_seq") != term.seq:
                diagnostics.append(
                    IngestDiagnostic(
                        code="FINAL_SEQ_MISMATCH",
                        severity="error",
                        message=f"run.finished final_seq={term.payload.get('final_seq')} != seq={term.seq}.",
                        event_id=term.event_id,
                        seq=term.seq,
                    )
                )
            if term.payload.get("telemetry_status") != "complete":
                diagnostics.append(
                    IngestDiagnostic(
                        code="TELEMETRY_INCOMPLETE",
                        severity="error",
                        message=f"run.finished telemetry_status={term.payload.get('telemetry_status')!r} != 'complete'.",
                        event_id=term.event_id,
                        seq=term.seq,
                    )
                )
            if manifest_obj is not None:
                if manifest_obj.get("terminal_event_id") != term.event_id:
                    diagnostics.append(
                        IngestDiagnostic(
                            code="MANIFEST_TERMINAL_EVENT_MISMATCH",
                            severity="error",
                            message=(
                                f"manifest terminal_event_id={manifest_obj.get('terminal_event_id')!r} "
                                f"!= actual {term.event_id!r}."
                            ),
                            location="manifest.json",
                        )
                    )
                if manifest_obj.get("last_seq") != term.seq:
                    diagnostics.append(
                        IngestDiagnostic(
                            code="MANIFEST_FINAL_SEQ_MISMATCH",
                            severity="error",
                            message=f"manifest last_seq={manifest_obj.get('last_seq')} != actual {term.seq}.",
                            location="manifest.json",
                        )
                    )

        diagnostics.extend(_check_span_integrity(unique_events))

        # Verify evidence content_sha256, tool ok/executed invariant, and manifest.evidence_digests
        observed_evidence_digests: dict[str, str] = {}
        observed_evidence_count = 0
        for ev in unique_events:
            if ev.event_type == "tool.completed":
                ev_list = ev.payload.get("evidence") or []
                is_ok_exec = ev.payload.get("status") == "ok" and ev.payload.get("executed") is True
                if ev_list and not is_ok_exec:
                    diagnostics.append(
                        IngestDiagnostic(
                            code="EVIDENCE_ON_NON_OK_TOOL",
                            severity="error",
                            message=f"tool.completed {ev.event_id!r} emitted evidence while status={ev.payload.get('status')!r}, executed={ev.payload.get('executed')!r}.",
                            event_id=ev.event_id,
                            seq=ev.seq,
                        )
                    )
                for item in ev_list:
                    if not isinstance(item, dict):
                        continue
                    observed_evidence_count += 1
                    eid = str(item.get("evidence_id", ""))
                    claimed_sha = str(item.get("content_sha256", "")).lower()
                    actual_sha = sha256_canonical_json(item.get("values", {}))
                    if claimed_sha != actual_sha:
                        diagnostics.append(
                            IngestDiagnostic(
                                code="EVIDENCE_CONTENT_DIGEST_MISMATCH",
                                severity="error",
                                message=f"Evidence {eid!r} content_sha256={claimed_sha} != jcs-utf8-v1({actual_sha}).",
                                event_id=ev.event_id,
                                seq=ev.seq,
                            )
                        )
                    if eid:
                        observed_evidence_digests[eid] = claimed_sha

        if manifest_obj is not None:
            if manifest_obj.get("evidence_count") != observed_evidence_count:
                diagnostics.append(
                    IngestDiagnostic(
                        code="MANIFEST_EVIDENCE_COUNT_MISMATCH",
                        severity="error",
                        message=f"manifest evidence_count={manifest_obj.get('evidence_count')} != actual {observed_evidence_count}.",
                        location="manifest.json",
                    )
                )
            m_ev_digests = manifest_obj.get("evidence_digests")
            if isinstance(m_ev_digests, dict) and m_ev_digests != observed_evidence_digests:
                diagnostics.append(
                    IngestDiagnostic(
                        code="MANIFEST_EVIDENCE_DIGESTS_MISMATCH",
                        severity="error",
                        message="manifest.evidence_digests does not match committed tool.completed evidence 1:1.",
                        location="manifest.json",
                    )
                )

        # Verify run.resumed preconditions (Decision 4.4)
        if started_ev is not None:
            for ev in unique_events:
                if ev.event_type == "run.resumed":
                    if ev.payload.get("checkpoint_seq") != ev.seq - 1:
                        diagnostics.append(
                            IngestDiagnostic(
                                code="RESUME_CHECKPOINT_SEQ_MISMATCH",
                                severity="error",
                                message=f"run.resumed seq={ev.seq} != checkpoint_seq+1 ({ev.payload.get('checkpoint_seq')}).",
                                event_id=ev.event_id,
                                seq=ev.seq,
                            )
                        )
                    for field in ("snapshot_sha256", "policy_version", "scope_ref"):
                        if ev.payload.get(field) != started_ev.payload.get(field):
                            diagnostics.append(
                                IngestDiagnostic(
                                    code="RESUME_PRECONDITION_MISMATCH",
                                    severity="error",
                                    message=(
                                        f"run.resumed {field}={ev.payload.get(field)!r} "
                                        f"!= run.started {started_ev.payload.get(field)!r}."
                                    ),
                                    event_id=ev.event_id,
                                    seq=ev.seq,
                                )
                            )

        # Verify cross-artifact agreement across manifest, result, run.started, run.finished
        if manifest_obj is not None and result_obj is not None:
            for field in (
                "producer_id",
                "run_id",
                "trace_id",
                "request_id",
                "snapshot_ref",
                "snapshot_sha256",
                "execution_status",
                "answer_outcome",
            ):
                if manifest_obj.get(field) != result_obj.get(field):
                    diagnostics.append(
                        IngestDiagnostic(
                            code="CROSS_ARTIFACT_MISMATCH",
                            severity="error",
                            message=f"manifest.{field}={manifest_obj.get(field)!r} != result.{field}={result_obj.get(field)!r}.",
                        )
                    )
        if finished_ev is not None and result_obj is not None:
            for field in ("execution_status", "answer_outcome"):
                if finished_ev.payload.get(field) != result_obj.get(field):
                    diagnostics.append(
                        IngestDiagnostic(
                            code="CROSS_ARTIFACT_MISMATCH",
                            severity="error",
                            message=f"run.finished.{field}={finished_ev.payload.get(field)!r} != result.{field}={result_obj.get(field)!r}.",
                        )
                    )

    # 6. Append events to SQLite ledger with idempotency & conflict quarantine
    inserted = 0
    deduplicated = 0
    quarantined = 0

    with ledger.transaction() as conn:
        for ev in parsed_events:
            status, reason = ledger.append_event(conn, ev)
            if status == EventInsertStatus.INSERTED:
                inserted += 1
            elif status == EventInsertStatus.DEDUPLICATED:
                deduplicated += 1
            else:
                quarantined += 1
                diagnostics.append(
                    IngestDiagnostic(
                        code=reason or "EVENT_QUARANTINED",
                        severity="error",
                        message=f"Event {ev.event_id!r} (seq={ev.seq}) quarantined due to {reason}.",
                        event_id=ev.event_id,
                        seq=ev.seq,
                    )
                )

        structural_errors = [
            d for d in diagnostics if d.severity == "error" and not d.code.startswith("PRIVACY_")
        ]
        if quarantined > 0 or in_bundle_conflicts:
            ingest_status = IngestStatus.QUARANTINED
            scoreable = False
        elif structural_errors:
            ingest_status = IngestStatus.DIAGNOSTIC_ONLY
            scoreable = False
        else:
            ingest_status = IngestStatus.SCOREABLE
            scoreable = True

        request_id = (
            (manifest_obj.get("request_id") if manifest_obj else None)
            or (result_obj.get("request_id") if result_obj else None)
            or (started_ev.payload.get("request_id") if started_ev else None)
        )
        session_id = (
            (started_ev.session_id if started_ev else None)
            or (result_obj.get("session_id") if result_obj else None)
            or (manifest_obj.get("session_id") if manifest_obj else None)
        )
        parent_run_id = (
            (started_ev.payload.get("parent_run_id") if started_ev else None)
            or (result_obj.get("parent_run_id") if result_obj else None)
            or (manifest_obj.get("parent_run_id") if manifest_obj else None)
        )
        snapshot_ref = (
            (manifest_obj.get("snapshot_ref") if manifest_obj else None)
            or (result_obj.get("snapshot_ref") if result_obj else None)
            or (started_ev.payload.get("snapshot_ref") if started_ev else None)
        )
        execution_mode = (
            (manifest_obj.get("execution_mode") if manifest_obj else None)
            or (result_obj.get("execution_mode") if result_obj else None)
            or (started_ev.payload.get("execution_mode") if started_ev else None)
        )
        execution_status = (
            (result_obj.get("execution_status") if result_obj else None)
            or (finished_ev.payload.get("execution_status") if finished_ev else None)
            or (manifest_obj.get("execution_status") if manifest_obj else None)
        )
        answer_outcome = (
            (result_obj.get("answer_outcome") if result_obj else None)
            or (finished_ev.payload.get("answer_outcome") if finished_ev else None)
            or (manifest_obj.get("answer_outcome") if manifest_obj else None)
        )
        telemetry_status = (
            (manifest_obj.get("telemetry_status") if manifest_obj else None)
            or (finished_ev.payload.get("telemetry_status") if finished_ev else None)
            or ("complete" if scoreable else "partial")
        )
        # Logical capture digest is order-invariant over seq-sorted deduplicated events + canonical result,
        # so out-of-order / duplicate JSONL deliveries of the same Run yield the exact same capture digest.
        if unique_events:
            logical_capture_obj: dict[str, Any] = {
                "producer_id": producer_id,
                "run_id": run_id,
                "event_digests": [ev.canonical_digest for ev in unique_events],
                "result_digest": sha256_canonical_json(result_obj) if result_obj is not None else None,
            }
            bundle_digest = sha256_canonical_json(logical_capture_obj)
        else:
            bundle_digest = (
                sha256_canonical_json(manifest_obj)
                if manifest_obj is not None
                else (sha256_raw_bytes(events_bytes) if events_bytes is not None else None)
            )
        usage = _extract_usage_metrics(unique_events, result_obj)

        run_record_status = ledger.record_run(
            conn,
            producer_id=producer_id,
            run_id=run_id,
            experiment_id=experiment_id,
            case_id=case_id,
            case_revision=case_revision,
            repetition=repetition,
            request_id=request_id,
            session_id=session_id,
            parent_run_id=parent_run_id,
            trace_id=trace_id,
            snapshot_ref=snapshot_ref,
            execution_mode=execution_mode,
            execution_status=execution_status,
            answer_outcome=answer_outcome,
            telemetry_status=telemetry_status,
            ingest_status=ingest_status,
            scoreable=scoreable,
            privacy_passed=privacy_passed,
            bundle_digest=bundle_digest,
            manifest_json=manifest_raw,
            result_json=result_raw,
            diagnostics=diagnostics,
            source_bundle_path=str(bdir),
            event_count=len(unique_events),
            final_seq=max(seqs) if seqs else None,
            duration_ms=usage["duration_ms"],
            tokens_in=usage["tokens_in"],
            tokens_out=usage["tokens_out"],
            cost_cents=usage["cost_cents"],
            currency=usage["currency"],
        )
        if run_record_status == "conflict":
            ingest_status = IngestStatus.QUARANTINED
            scoreable = False
            quarantined += 1
            diagnostics.append(
                IngestDiagnostic(
                    code="RUN_BUNDLE_DIGEST_CONFLICT",
                    severity="error",
                    message=f"Conflicting bundle re-ingested for existing run ({producer_id}, {run_id}); quarantined.",
                )
            )

        ledger.record_ingest_batch(
            conn,
            experiment_id=experiment_id,
            producer_id=producer_id,
            run_id=run_id,
            bundle_path=str(bdir),
            ingest_status=ingest_status,
            inserted_events=inserted,
            deduplicated_events=deduplicated,
            quarantined_events=quarantined,
            diagnostics=diagnostics,
        )

    return IngestOutcome(
        bundle_path=str(bdir),
        experiment_id=experiment_id,
        run_id=run_id,
        producer_id=producer_id,
        case_id=case_id,
        ingest_status=ingest_status,
        scoreable=scoreable,
        inserted_events=inserted,
        deduplicated_events=deduplicated,
        quarantined_events=quarantined,
        total_events_seen=len(parsed_events),
        bundle_digest=bundle_digest,
        privacy_passed=privacy_passed,
        diagnostics=diagnostics,
    )
