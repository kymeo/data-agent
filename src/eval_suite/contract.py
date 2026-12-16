"""Contract v1.0 strict JSON parsing, `jcs-utf8-v1` hashing, schema validation, and extraction.

Aligned strictly with `contracts/CONTRACT_v1.md` and `contracts/schemas/*.json`.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker

from eval_suite.models import (
    NormalizedClaim,
    NormalizedEvent,
    NormalizedEvidence,
    NormalizedToolAttempt,
)

SUPPORTED_SCHEMA_MAJOR = 1
MAX_EVENT_LINE_BYTES = 65_536  # 64 KiB (Decision 5.6)
MAX_MANIFEST_BYTES = 65_536    # 64 KiB
MAX_RESULT_BYTES = 262_144     # 256 KiB
MAX_JSON_DEPTH = 16            # Decision 5.6

CORE_NON_SKIPPABLE_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "run.started",
        "run.resumed",
        "run.finished",
        "model.started",
        "model.completed",
        "tool.started",
        "tool.completed",
    }
)
SKIPPABLE_EXT_PATTERN = re.compile(r"^ext\.[a-z][a-z0-9_.-]*$")


class StrictJSONError(ValueError):
    """Raised when JSON violates strict contract constraints (duplicate keys, NaN, size, depth)."""


def _no_duplicate_keys_hook(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise StrictJSONError(f"Duplicate JSON key detected: {key!r}")
        result[key] = value
    return result


def _reject_non_finite_constant(token: str) -> Any:
    raise StrictJSONError(f"Non-finite JSON constant not allowed: {token!r}")


def _check_depth_and_numbers(obj: Any, *, max_depth: int, depth: int = 0) -> None:
    if depth > max_depth:
        raise StrictJSONError(f"JSON nesting depth exceeds maximum ({max_depth})")
    if isinstance(obj, dict):
        for val in obj.values():
            _check_depth_and_numbers(val, max_depth=max_depth, depth=depth + 1)
    elif isinstance(obj, list):
        for item in obj:
            _check_depth_and_numbers(item, max_depth=max_depth, depth=depth + 1)
    elif isinstance(obj, float):
        if not math.isfinite(obj):
            raise StrictJSONError(f"Non-finite float value not allowed: {obj!r}")


def strict_json_loads(
    raw: str,
    *,
    max_bytes: int = MAX_EVENT_LINE_BYTES,
    max_depth: int = MAX_JSON_DEPTH,
) -> Any:
    """Parse JSON strictly: no duplicate keys, no NaN/Infinity, bounded size and depth."""
    encoded_len = len(raw.encode("utf-8"))
    if encoded_len > max_bytes:
        raise StrictJSONError(
            f"JSON payload size ({encoded_len} bytes) exceeds limit ({max_bytes} bytes)"
        )
    try:
        parsed = json.loads(
            raw,
            object_pairs_hook=_no_duplicate_keys_hook,
            parse_constant=_reject_non_finite_constant,
        )
    except StrictJSONError:
        raise
    except json.JSONDecodeError as exc:
        raise StrictJSONError(f"Invalid JSON: {exc}") from exc
    _check_depth_and_numbers(parsed, max_depth=max_depth)
    return parsed


def _normalize_jcs_value(obj: Any) -> Any:
    """Normalize numbers per Contract v1.0 `jcs-utf8-v1` (Decision 5.2).

    - `-0.0` normalizes to integer `0`.
    - Finite floats representing exact integers (e.g. `14500.0`) normalize to `int`.
    - Dicts and lists are normalized recursively preserving array order.
    """
    if isinstance(obj, dict):
        return {k: _normalize_jcs_value(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_normalize_jcs_value(item) for item in obj]
    if isinstance(obj, bool):
        return obj
    if isinstance(obj, float):
        if not math.isfinite(obj):
            raise StrictJSONError(f"Non-finite float cannot be canonicalized: {obj!r}")
        if obj == 0.0:
            return 0
        if obj.is_integer():
            return int(obj)
        return obj
    return obj


def canonical_json_bytes(obj: Any) -> bytes:
    """Produce deterministic `jcs-utf8-v1` UTF-8 bytes (no BOM, no trailing LF)."""
    normalized = _normalize_jcs_value(obj)
    return json.dumps(
        normalized,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def sha256_canonical_json(obj: Any) -> str:
    """Compute lowercase 64-hex SHA-256 over `jcs-utf8-v1` bytes."""
    return hashlib.sha256(canonical_json_bytes(obj)).hexdigest()


def sha256_raw_bytes(raw_bytes: bytes) -> str:
    """Compute lowercase 64-hex SHA-256 over exact file bytes on disk."""
    return hashlib.sha256(raw_bytes).hexdigest()


def default_contracts_dir() -> Path:
    return Path(__file__).resolve().parents[2] / "contracts"


class ContractValidator:
    """Loads frozen Draft 2020-12 JSON Schemas from `contracts/schemas/` and validates artifacts."""

    def __init__(self, contracts_dir: str | Path | None = None) -> None:
        self.contracts_dir = (
            Path(contracts_dir) if contracts_dir is not None else default_contracts_dir()
        )
        self.schemas_dir = self.contracts_dir / "schemas"
        self._validators: dict[str, Draft202012Validator] = {}
        self._load_schemas()

    def _load_schemas(self) -> None:
        if not self.schemas_dir.exists():
            return
        for name in ("manifest", "event", "result", "request"):
            schema_path = self.schemas_dir / f"{name}.schema.json"
            if schema_path.exists():
                schema = json.loads(schema_path.read_text(encoding="utf-8"))
                self._validators[name] = Draft202012Validator(
                    schema, format_checker=FormatChecker()
                )

    @property
    def loaded_schemas(self) -> list[str]:
        return sorted(self._validators.keys())

    def validate(self, artifact_kind: str, instance: Any) -> list[str]:
        """Validate an artifact dict against its frozen JSON Schema. Returns error messages."""
        validator = self._validators.get(artifact_kind)
        if validator is None:
            return []
        errors: list[str] = []
        for err in sorted(validator.iter_errors(instance), key=lambda e: list(e.path)):
            path = ".".join(str(p) for p in err.path) or "<root>"
            errors.append(f"{path}: {err.message}")
        return errors


def parse_schema_major(version: str | None) -> int | None:
    if not version or not isinstance(version, str):
        return None
    parts = version.split(".")
    try:
        return int(parts[0])
    except ValueError:
        return None


def is_valid_event_type(event_type: str, payload: dict[str, Any]) -> tuple[bool, str | None]:
    """Check Decision 5.5: 7 non-skippable core types or skippable `ext.*` extension."""
    if event_type in CORE_NON_SKIPPABLE_EVENT_TYPES:
        return True, None
    if SKIPPABLE_EXT_PATTERN.match(event_type):
        if payload.get("skippable") is True:
            return True, None
        return False, f"Extension event {event_type!r} must have payload.skippable == true"
    return False, f"Unknown non-skippable event type {event_type!r}"


def normalize_event(raw_event: dict[str, Any], raw_json: str) -> NormalizedEvent:
    """Convert a parsed Contract v1.0 event dict into a NormalizedEvent with `jcs-utf8-v1` digest."""
    if "kind" in raw_event:
        raise ValueError("Envelope field 'kind' is forbidden in Contract v1.0 (use 'type')")
    et = raw_event.get("type")
    if not isinstance(et, str) or not et:
        raise ValueError("Event missing required envelope discriminator 'type'")
    payload = raw_event.get("payload")
    if not isinstance(payload, dict):
        raise ValueError("Event payload must be a JSON object")
    span_id = raw_event.get("span_id")
    if not isinstance(span_id, str) or not span_id:
        raise ValueError("Event missing required 'span_id'")

    return NormalizedEvent(
        schema_version=str(raw_event.get("schema_version", "")),
        producer_id=str(raw_event.get("producer_id", "")),
        event_id=str(raw_event.get("event_id", "")),
        run_id=str(raw_event.get("run_id", "")),
        trace_id=str(raw_event.get("trace_id", "")),
        span_id=span_id,
        parent_span_id=raw_event.get("parent_span_id"),
        span_kind=str(raw_event.get("span_kind", "run")),
        session_id=raw_event.get("session_id"),
        seq=int(raw_event["seq"]),
        event_type=et,
        occurred_at=str(raw_event.get("occurred_at", "")),
        payload=payload,
        canonical_digest=sha256_canonical_json(raw_event),
        raw_json=raw_json,
    )


def _format_metric_version(metric: str | None, metric_version: str | None) -> str | None:
    if metric and "@" in metric:
        return metric
    if metric and metric_version:
        if "@" in metric_version:
            return metric_version
        return f"{metric}@{metric_version}"
    return metric_version or metric


def _parse_evidence_item(
    item: dict[str, Any],
    *,
    run_id: str,
    event_id: str,
    span_id: str,
    seq: int,
    tool_name: str,
    tool_version: str | None,
    tool_succeeded: bool,
    tool_executed: bool,
    default_snapshot_ref: str | None,
    evidence_source: str,
    attempt_args: dict[str, Any] | None = None,
) -> NormalizedEvidence:
    filters = dict(item.get("filters") or {}) if isinstance(item.get("filters"), dict) else {}
    channel = filters.get("channel") if isinstance(filters.get("channel"), str) else None
    if channel is None and isinstance(attempt_args, dict):
        arg_ch = attempt_args.get("channel")
        if isinstance(arg_ch, str) and arg_ch and arg_ch.lower() != "all":
            channel = arg_ch
        elif isinstance(attempt_args.get("filters"), dict):
            f_ch = attempt_args["filters"].get("channel")
            if isinstance(f_ch, str) and f_ch and f_ch.lower() != "all":
                channel = f_ch
    values = dict(item.get("values") or {}) if isinstance(item.get("values"), dict) else {}

    metric = item.get("metric")
    raw_mv = item.get("metric_version")
    combined_mv = _format_metric_version(
        str(metric) if metric is not None else None,
        str(raw_mv) if raw_mv is not None else None,
    )

    return NormalizedEvidence(
        evidence_id=str(item.get("evidence_id", "")),
        run_id=str(item.get("run_id") or run_id),
        producer_event_id=str(item.get("origin_event_id") or event_id),
        producer_span_id=str(item.get("origin_span_id") or span_id),
        producer_seq=seq,
        tool_name=str(item.get("tool_name") or tool_name),
        tool_version=str(item.get("tool_version") or tool_version) if (item.get("tool_version") or tool_version) else None,
        tool_succeeded=tool_succeeded,
        tool_executed=tool_executed,
        snapshot_ref=default_snapshot_ref,
        snapshot_sha256=item.get("snapshot_sha256"),
        metric=str(metric) if metric is not None else None,
        metric_version=combined_mv,
        scope=item.get("scope_ref"),
        channel=channel,
        interval_start=item.get("from"),
        interval_end=item.get("to"),
        timezone=item.get("timezone"),
        dimensions=list(item.get("dimensions") or []),
        filters=filters,
        coverage=item.get("coverage"),
        missing_partitions=list(item.get("missing_partitions") or []),
        truncated=bool(item.get("truncated", False)),
        row_count=int(item.get("row_count", 0)),
        currency=item.get("currency"),
        values=values,
        content_sha256=item.get("content_sha256"),
        source=evidence_source,
        raw=dict(item),
    )


def extract_tool_attempts_and_evidence(
    events: list[dict[str, Any]],
    *,
    run_id: str,
    default_snapshot: str | None = None,
) -> tuple[list[NormalizedToolAttempt], dict[str, NormalizedEvidence]]:
    """Reconstruct physical tool attempts and in-run evidence registry from ordered v1.0 events."""
    attempts_by_span: dict[str, NormalizedToolAttempt] = {}
    attempts_order: list[str] = []
    evidence_map: dict[str, NormalizedEvidence] = {}

    for ev in sorted(events, key=lambda e: int(e["seq"])):
        etype = ev["event_type"]
        payload = ev["payload"] if isinstance(ev.get("payload"), dict) else json.loads(ev["payload_json"])
        span_id = str(ev["span_id"])
        parent_span_id = ev.get("parent_span_id")
        seq = int(ev["seq"])
        event_id = str(ev["event_id"])

        if etype == "tool.started":
            attempt = NormalizedToolAttempt(
                tool_call_id=str(payload["tool_call_id"]),
                step_id=payload.get("step_id"),
                attempt=int(payload.get("attempt", 1)),
                span_id=span_id,
                parent_span_id=parent_span_id,
                decision_event_id=payload.get("decision_event_id"),
                tool_name=str(payload["tool_name"]),
                tool_version=payload.get("tool_version"),
                started_seq=seq,
                args=dict(payload.get("args") or {}),
                depends_on_span_ids=list(payload.get("depends_on_span_ids") or []),
            )
            attempts_by_span[span_id] = attempt
            attempts_order.append(span_id)

        elif etype == "tool.completed":
            if span_id not in attempts_by_span:
                attempt = NormalizedToolAttempt(
                    tool_call_id=str(payload.get("tool_call_id", span_id)),
                    step_id=payload.get("step_id"),
                    attempt=int(payload.get("attempt", 1)),
                    span_id=span_id,
                    parent_span_id=parent_span_id,
                    decision_event_id=payload.get("decision_event_id"),
                    tool_name=str(payload.get("tool_name", "unknown")),
                    tool_version=payload.get("tool_version"),
                )
                attempts_by_span[span_id] = attempt
                attempts_order.append(span_id)
            else:
                attempt = attempts_by_span[span_id]

            attempt.completed_seq = seq
            attempt.status = str(payload.get("status", "error"))
            attempt.executed = payload.get("executed")
            if payload.get("elapsed_ms") is not None:
                attempt.duration_ms = int(payload["elapsed_ms"])
            if payload.get("uses_evidence_ids"):
                for eid in payload["uses_evidence_ids"]:
                    if eid not in attempt.uses_evidence_ids:
                        attempt.uses_evidence_ids.append(str(eid))

            err = payload.get("error")
            if isinstance(err, dict):
                attempt.error_code = err.get("code")
                attempt.error_category = err.get("category")
                attempt.retryable = err.get("retryable")

            tool_ok = attempt.status == "ok" and attempt.executed is True
            evidence_source = str(payload.get("evidence_source") or "tool_boundary_observed")
            for raw_ev in payload.get("evidence") or []:
                if not isinstance(raw_ev, dict) or not raw_ev.get("evidence_id"):
                    continue
                ev_obj = _parse_evidence_item(
                    raw_ev,
                    run_id=run_id,
                    event_id=event_id,
                    span_id=span_id,
                    seq=seq,
                    tool_name=attempt.tool_name,
                    tool_version=attempt.tool_version,
                    tool_succeeded=tool_ok,
                    tool_executed=bool(attempt.executed),
                    default_snapshot_ref=default_snapshot,
                    evidence_source=evidence_source,
                    attempt_args=attempt.args,
                )
                attempt.evidence.append(ev_obj)
                evidence_map[ev_obj.evidence_id] = ev_obj

    return [attempts_by_span[k] for k in attempts_order], evidence_map


def extract_claims(
    result_obj: dict[str, Any] | None,
    terminal_payload: dict[str, Any] | None,
) -> list[NormalizedClaim]:
    """Extract Contract v1.0 typed claims from result.json (falling back to run.finished)."""
    source_claims: list[dict[str, Any]] = []
    for container in (result_obj, terminal_payload):
        if isinstance(container, dict) and isinstance(container.get("claims"), list):
            source_claims = [c for c in container["claims"] if isinstance(c, dict)]
            break

    claims: list[NormalizedClaim] = []
    for raw in source_claims:
        vkey = str(raw.get("value_key") or raw.get("metric") or raw.get("claim_id") or "")
        val = raw.get("value")
        dim_key = raw.get("dimension_key") if isinstance(raw.get("dimension_key"), dict) else None
        input_refs: list[dict[str, str]] = []
        for ref in raw.get("input_refs") or []:
            if isinstance(ref, dict) and ref.get("evidence_id") and ref.get("value_key"):
                input_refs.append(
                    {
                        "evidence_id": str(ref["evidence_id"]),
                        "value_key": str(ref["value_key"]),
                    }
                )
        claims.append(
            NormalizedClaim(
                claim_id=raw.get("claim_id"),
                kind=str(raw.get("kind") or "observed"),
                metric=raw.get("metric"),
                dimension_key=dim_key,
                value_key=vkey,
                value=val,
                unit=raw.get("unit"),
                currency=raw.get("currency"),
                evidence_id=raw.get("evidence_id"),
                evidence_run_id=None,
                evidence_value_key=raw.get("value_key"),
                input_refs=input_refs,
                derivation=raw.get("derivation"),
                claim_from=raw.get("from"),
                claim_to=raw.get("to"),
                timezone=raw.get("timezone"),
                group_values=dict(val) if isinstance(val, dict) else None,
                raw=dict(raw),
            )
        )
    return claims
