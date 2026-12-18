"""Baseline A: Bare Text-to-SQL runner for honest A vs B vs C evaluation comparisons.

Design invariants:
- Deliberately exposes ONLY raw SQLite table DDL to the LLM (NO governed metric registry,
  NO 1-to-N pre-aggregation guidance, NO AccessScope row filter) so A vs B vs C comparisons
  honestly surface 1-to-N join fan-out, cross-month semantics, missing-partition, and scope errors.
- Executes generated SQL strictly through a 3-layer read-only SQLite connection (`?mode=ro` +
  `PRAGMA query_only = ON` + explicit read-only authorizer) with `set_progress_handler` timeout
  so Baseline A can NEVER mutate snapshots or hang.
- Exports 100% Contract v1.0 schema-valid, privacy-clean bundles (`tool_name="execute_raw_sql"`)
  containing ONLY SHA-256 `query_fingerprint` (NEVER raw SQL text, raw PII, or API keys).
"""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
import re
import sqlite3
import threading
import time
from typing import Any, Literal

from openai import OpenAI

from data_agent.access import BudgetExceededError, BudgetTracker, resolve_budget_policy
from data_agent.env_config import LLMConfig, MissingLLMConfigError, load_llm_config
from data_agent.llm_agent import (
    LiveRunResult,
    ModelAttemptRecord,
    _aggregate_run_usage,
    _classify_upstream_error,
    _compute_retry_backoff,
    _extract_json_object,
    _extract_usage_from_response,
    _sanitize_free_text,
    _wait_retry_backoff,
)
from data_agent.planner import (
    RunPlanInput,
    StepRecord,
    ToolAttemptRecord,
    _derive_intervals_from_question,
)
from data_agent.privacy import FORBIDDEN_KEYS, scan_sensitive_leaks
from data_agent.sqlite_engine import (
    QueryExecutionError,
    QueryInterruptedError,
    ReadOnlySQLiteEngine,
    ReadOnlyViolationError,
    _readonly_authorizer,
)
from data_agent.tools import TOOL_VERSION, ToolInvocationResult

_SQL_FENCE_RE = re.compile(r"```(?:sql|sqlite)?\s*(.*?)\s*```", re.DOTALL | re.IGNORECASE)

_EXTRA_FORBIDDEN_COLUMNS: frozenset[str] = frozenset(
    {
        "sql_text",
        "raw_row_dump",
        "gold_answer",
        "scoring_store",
        "secret_key",
        "db_password",
        "private_key",
        "raw_prompt",
    }
)

RAW_TABLE_DDL = """CREATE TABLE orders (
    order_id TEXT PRIMARY KEY,
    paid_at TEXT NOT NULL,
    ingested_at TEXT NOT NULL,
    channel TEXT NOT NULL,
    region TEXT NOT NULL,
    category TEXT NOT NULL,
    status TEXT NOT NULL,
    paid_amount_cents INTEGER NOT NULL,
    currency TEXT NOT NULL
);

CREATE TABLE payment_events (
    event_id TEXT PRIMARY KEY,
    idempotency_key TEXT NOT NULL,
    order_id TEXT NOT NULL,
    event_time TEXT NOT NULL,
    ingested_at TEXT NOT NULL,
    status TEXT NOT NULL,
    amount_cents INTEGER NOT NULL,
    currency TEXT NOT NULL
);

CREATE TABLE refunds (
    refund_id TEXT PRIMARY KEY,
    idempotency_key TEXT NOT NULL,
    order_id TEXT NOT NULL,
    refund_at TEXT NOT NULL,
    ingested_at TEXT NOT NULL,
    status TEXT NOT NULL,
    refund_amount_cents INTEGER NOT NULL,
    currency TEXT NOT NULL,
    reason TEXT NOT NULL
);

CREATE TABLE data_partitions (
    partition_date TEXT NOT NULL,
    table_name TEXT NOT NULL,
    channel TEXT NOT NULL,
    status TEXT NOT NULL,
    row_count INTEGER NOT NULL,
    note TEXT NOT NULL
);"""

BARE_SQL_SYSTEM_PROMPT = f"""You are a SQLite analyst. Given a business question and the SQLite table DDL below, write a single read-only SQLite SELECT query to answer the question.

Table DDL:
{RAW_TABLE_DDL}

Rules:
- Monetary columns (`paid_amount_cents`, `refund_amount_cents`) are integer CNY cents.
- Return a single valid JSON object with keys:
  {{"sql": "<single SQLite SELECT query>", "summary": "<short plain-language explanation without SQL>"}}
- Name aggregate output columns clearly (e.g. `net_cents`, `paid_cents`, `refund_cents`, `delta_net_cents`, `delta_paid_cents`, `delta_refund_cents`, `refund_rate`).
"""

BARE_SQL_PROMPT_FINGERPRINT: str = hashlib.sha256(BARE_SQL_SYSTEM_PROMPT.encode("utf-8")).hexdigest()


def _normalize_single_sql(raw_sql: str) -> str:
    cleaned = raw_sql.strip()
    if cleaned.endswith(";"):
        cleaned = cleaned[:-1].rstrip()
    return cleaned


def _query_fingerprint(sql: str) -> str:
    return hashlib.sha256(sql.encode("utf-8")).hexdigest()


def execute_readonly_raw_sql(
    db_path: str | Path,
    sql: str,
    *,
    timeout_ms: int = 2000,
    cancel_event: threading.Event | None = None,
    max_rows: int = 200,
    progress_steps: int = 1000,
) -> tuple[list[dict[str, Any]], bool, str]:
    """Execute an untrusted raw SQLite query through 3-layer read-only protection + timeout.

    Layers:
    1. SQLite URI `?mode=ro`
    2. `PRAGMA query_only = ON`
    3. Explicit read-only SQLite authorizer (`_readonly_authorizer`)
    4. Cooperative `set_progress_handler` enforcing `timeout_ms` and `cancel_event`
    """
    resolved = Path(db_path).resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"Snapshot SQLite file does not exist: {resolved}")

    cleaned = _normalize_single_sql(sql)
    if not cleaned:
        raise QueryExecutionError("empty_sql", "Generated SQL query is empty.", retryable=False)
    fp = _query_fingerprint(cleaned)

    uri = f"{resolved.as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA query_only = ON;")
        conn.set_authorizer(_readonly_authorizer)

        deadline = time.monotonic() + (max(timeout_ms, 1) / 1000.0)
        interrupted_reason: list[str] = []

        def _progress() -> int:
            if cancel_event is not None and cancel_event.is_set():
                interrupted_reason.append("query_cancelled")
                return 1
            if time.monotonic() >= deadline:
                interrupted_reason.append("timeout")
                return 1
            return 0

        conn.set_progress_handler(_progress, progress_steps)
        try:
            cursor = conn.execute(cleaned)
            raw_rows = cursor.fetchmany(max_rows + 1)
            truncated = len(raw_rows) > max_rows
            rows = [dict(r) for r in raw_rows[:max_rows]]
            return rows, truncated, fp
        except sqlite3.ProgrammingError as exc:
            msg_low = str(exc).lower()
            if "one statement" in msg_low:
                raise ReadOnlyViolationError("Multi-statement SQL rejected by read-only guard.") from None
            raise QueryExecutionError("sql_error", "Read-only raw SQL execution failed.", retryable=False) from None
        except sqlite3.OperationalError as exc:
            err_name = getattr(exc, "sqlite_errorname", "")
            msg_low = str(exc).lower()
            if err_name == "SQLITE_INTERRUPT" or "interrupted" in msg_low:
                reason = interrupted_reason[0] if interrupted_reason else "query_cancelled"
                raise QueryInterruptedError(code=reason, message=f"Query interrupted ({reason}).") from None
            if (
                err_name in ("SQLITE_READONLY", "SQLITE_AUTH")
                or "readonly" in msg_low
                or "not authorized" in msg_low
            ):
                raise ReadOnlyViolationError("Write or disallowed SQLite operation rejected.") from None
            raise QueryExecutionError("sql_error", "Read-only raw SQL execution failed.", retryable=False) from None
        except sqlite3.DatabaseError:
            raise ReadOnlyViolationError("Disallowed SQLite operation rejected.") from None
        finally:
            conn.set_progress_handler(None, 0)
    finally:
        conn.close()


def _extract_sql_and_summary(content: str | None) -> tuple[str | None, str | None]:
    parsed = _extract_json_object(content)
    if parsed and isinstance(parsed.get("sql"), str) and parsed["sql"].strip():
        raw_sum = parsed.get("summary") if isinstance(parsed.get("summary"), str) else None
        return parsed["sql"].strip(), raw_sum
    if content:
        m = _SQL_FENCE_RE.search(content)
        if m and m.group(1).strip():
            return m.group(1).strip(), None
        stripped = content.strip()
        if re.match(r"^(?:WITH|SELECT|UPDATE|DELETE|INSERT|DROP|PRAGMA)\b", stripped, re.IGNORECASE):
            return stripped, None
    return None, None


def _is_forbidden_col(col_name: str) -> bool:
    low = col_name.strip().lower()
    return low in FORBIDDEN_KEYS or low in _EXTRA_FORBIDDEN_COLUMNS or low == "question"


def _sanitize_scalar(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        if value.is_integer():
            return int(value)
        return round(value, 6)
    if isinstance(value, str):
        if scan_sensitive_leaks(value):
            return "[REDACTED]"
        return value[:256]
    return str(value)[:256]


def _sanitize_rows_to_evidence_values(rows: list[dict[str, Any]]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Convert raw SQL result rows into privacy-clean allowlisted evidence values + observed claims."""
    if not rows:
        return {"row_count": 0}, []

    if len(rows) == 1:
        values: dict[str, Any] = {}
        claims: list[dict[str, Any]] = []
        for raw_k, raw_v in rows[0].items():
            key = str(raw_k).strip()
            if not key or _is_forbidden_col(key):
                continue
            val = _sanitize_scalar(raw_v)
            values[key] = val
            if val != "[REDACTED]" and (val is None or isinstance(val, (int, float, str, bool))):
                cur = "CNY" if (isinstance(val, int) and not isinstance(val, bool) and key.endswith("_cents")) else None
                claims.append(
                    {
                        "kind": "observed",
                        "value_key": key,
                        "evidence_id": "ev01",
                        "value": val,
                        "currency": cur,
                    }
                )
        if not values:
            values["row_count"] = 1
        return values, claims

    # Multi-row result: project sanitized rows into `groups` (no forbidden/PII columns)
    sanitized_groups: list[dict[str, Any]] = []
    for row in rows[:200]:
        item: dict[str, Any] = {}
        for raw_k, raw_v in row.items():
            key = str(raw_k).strip()
            if not key or _is_forbidden_col(key):
                continue
            item[key] = _sanitize_scalar(raw_v)
        if item:
            sanitized_groups.append(item)
    return {"row_count": len(sanitized_groups), "groups": sanitized_groups}, []


class BareTextToSQLRunner:
    """Baseline A: Single-shot raw Text-to-SQL LLM runner with 3-layer read-only SQLite safety."""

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

    def run(self, plan: RunPlanInput) -> LiveRunResult:
        cfg, client = self._resolve_config_and_client()
        t_run_start = time.monotonic()

        # Read snapshot metadata cleanly via ReadOnlySQLiteEngine (never trusts caller scope for SQL filtering)
        engine = ReadOnlySQLiteEngine(plan.snapshot_path)
        policy = plan.budget_override or resolve_budget_policy(plan.budget_ref)
        budget = BudgetTracker(policy)
        as_of = plan.as_of or engine.default_as_of

        cur_iv = plan.current_interval
        if cur_iv is None:
            cur_iv, _ = _derive_intervals_from_question(plan.question, as_of)

        steps: list[StepRecord] = []
        model_attempts: list[ModelAttemptRecord] = []
        timeline: list[tuple[Literal["model", "tool"], int]] = []

        def _make_result(
            *,
            execution_status: Literal["completed", "failed", "cancelled", "timeout"],
            answer_outcome: Literal["answered", "clarification_required", "partial", "refused"] | None,
            summary: str,
            claims: list[dict[str, Any]],
            limitations: list[str],
            reason_code: str,
        ) -> LiveRunResult:
            return LiveRunResult(
                request_id=plan.request_id,
                execution_mode="live_model",
                execution_status=execution_status,
                answer_outcome=answer_outcome,
                summary=summary,
                claims=claims,
                limitations=limitations,
                clarification=None,
                steps=steps,
                budget_policy=policy,
                budget_usage=budget.to_usage_dict(),
                snapshot_id=engine.snapshot_id,
                snapshot_ref=plan.snapshot_ref,
                snapshot_sha256=engine.snapshot_sha256,
                as_of=as_of,
                scope_ref=plan.scope_ref,
                policy_version="1",
                metric_version="1",
                tool_versions={"execute_raw_sql": TOOL_VERSION},
                reason_code=reason_code,
                model_attempts=model_attempts,
                provider=cfg.provider,
                model=cfg.model,
                sampling={"temperature": 0},
                prompt_fingerprint=BARE_SQL_PROMPT_FINGERPRINT,
                usage=_aggregate_run_usage(model_attempts, cfg),
                timeline=timeline,
            )

        def _remaining_run_seconds() -> float:
            return (policy.run_timeout_ms / 1000.0) - (time.monotonic() - t_run_start)

        if plan.cancel_event is not None and plan.cancel_event.is_set():
            return _make_result(
                execution_status="cancelled",
                answer_outcome=None,
                summary="Bare SQL baseline cancelled before model invocation.",
                claims=[],
                limitations=["Execution cancelled by caller."],
                reason_code="query_cancelled",
            )

        remaining_s = _remaining_run_seconds()
        if remaining_s <= 0:
            return _make_result(
                execution_status="timeout",
                answer_outcome=None,
                summary="Bare SQL baseline exceeded run_timeout_ms before SQL generation.",
                claims=[],
                limitations=["Run exceeded wall-clock timeout budget."],
                reason_code="timeout",
            )

        try:
            budget.reserve_model_attempt()
        except BudgetExceededError:
            return _make_result(
                execution_status="failed",
                answer_outcome=None,
                summary="Model attempt budget exhausted before SQL generation.",
                claims=[],
                limitations=["Model attempt budget exhausted."],
                reason_code="budget_exhausted",
            )

        user_prompt = f"Question: {plan.question}\nas_of: {as_of}\ntimezone: Asia/Shanghai"
        messages = [
            {"role": "system", "content": BARE_SQL_SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ]

        max_retries = max(int(cfg.max_retries), 0)
        attempt_num = 1
        resp: Any = None
        elapsed_m = 0
        while True:
            call_timeout = min(cfg.timeout_seconds, remaining_s)
            t_m0 = time.monotonic()
            try:
                resp = client.chat.completions.create(
                    model=cfg.model,
                    messages=messages,
                    temperature=0,
                    timeout=call_timeout,
                    extra_body=cfg.thinking_extra_body(),
                )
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
                model_attempts.append(
                    ModelAttemptRecord(
                        step_id="m01",
                        attempt=attempt_num,
                        status=att_status,
                        observation_event_ids=[],
                        action=None,
                        usage=None,
                        elapsed_ms=elapsed_m,
                        error={"code": err_code, "message": safe_err, "retryable": retryable},
                    )
                )
                timeline.append(("model", len(model_attempts) - 1))

                budget_blocked_retry = False
                if retryable and attempt_num <= max_retries:
                    if plan.cancel_event is not None and plan.cancel_event.is_set():
                        return _make_result(
                            execution_status="cancelled",
                            answer_outcome=None,
                            summary="Bare SQL baseline cancelled before retry.",
                            claims=[],
                            limitations=["Execution cancelled before upstream retry."],
                            reason_code="query_cancelled",
                        )
                    rem_before_wait = _remaining_run_seconds()
                    if rem_before_wait > 0.0:
                        if budget.model_attempts >= budget.policy.max_model_calls:
                            budget_blocked_retry = True
                        else:
                            backoff_s = _compute_retry_backoff(
                                attempt_num,
                                rem_before_wait,
                                base_seconds=self._retry_backoff_seconds,
                            )
                            if _wait_retry_backoff(backoff_s, plan.cancel_event):
                                return _make_result(
                                    execution_status="cancelled",
                                    answer_outcome=None,
                                    summary="Bare SQL baseline cancelled during retry backoff.",
                                    claims=[],
                                    limitations=["Execution cancelled during upstream retry backoff."],
                                    reason_code="query_cancelled",
                                )
                            rem_after_wait = _remaining_run_seconds()
                            if rem_after_wait > 0.0:
                                try:
                                    budget.reserve_model_attempt()
                                except BudgetExceededError:
                                    budget_blocked_retry = True
                                else:
                                    remaining_s = rem_after_wait
                                    attempt_num += 1
                                    continue

                if att_status == "timeout":
                    lims = ["Upstream model timed out."]
                    if budget_blocked_retry:
                        lims.append("Model attempt budget exhausted before retry.")
                    return _make_result(
                        execution_status="timeout",
                        answer_outcome=None,
                        summary="Bare SQL baseline timed out during SQL generation.",
                        claims=[],
                        limitations=lims,
                        reason_code="timeout",
                    )
                lims = ["Upstream model API error."]
                if budget_blocked_retry:
                    lims.append("Model attempt budget exhausted before retry.")
                return _make_result(
                    execution_status="failed",
                    answer_outcome=None,
                    summary=f"Bare SQL baseline model error: {safe_err}",
                    claims=[],
                    limitations=lims,
                    reason_code="model_api_error",
                )

        usage_dict = _extract_usage_from_response(resp, cfg)
        raw_req_id = getattr(resp, "id", None)
        provider_req_id = str(raw_req_id).strip()[:128] if isinstance(raw_req_id, str) and raw_req_id.strip() else None
        raw_content = getattr(resp.choices[0].message, "content", None) or ""
        sql_text, raw_summary = _extract_sql_and_summary(raw_content)

        if not sql_text:
            model_attempts.append(
                ModelAttemptRecord(
                    step_id="m01",
                    attempt=attempt_num,
                    status="ok",
                    observation_event_ids=[],
                    action={"kind": "finish", "answer_outcome": "partial", "claims": [], "limitations": ["No executable SQL produced."]},
                    usage=usage_dict,
                    elapsed_ms=elapsed_m,
                    error=None,
                    public_summary="Model did not produce a SQL query.",
                    provider_request_id=provider_req_id,
                )
            )
            timeline.append(("model", len(model_attempts) - 1))
            return _make_result(
                execution_status="completed",
                answer_outcome="partial",
                summary="Bare SQL baseline did not generate an executable SQL query.",
                claims=[],
                limitations=["Model output contained no executable SQL statement."],
                reason_code="no_sql_generated",
            )

        cleaned_sql = _normalize_single_sql(sql_text)
        fp = _query_fingerprint(cleaned_sql)
        # Strictly sanitized args: ONLY SHA-256 query_fingerprint, NEVER raw SQL string!
        sanitized_args: dict[str, Any] = {
            "query_fingerprint": fp,
            "dialect": "sqlite",
            "scope_ref": plan.scope_ref,
        }

        model_attempts.append(
            ModelAttemptRecord(
                step_id="m01",
                attempt=attempt_num,
                status="ok",
                observation_event_ids=[],
                action={
                    "kind": "tool",
                    "tool_name": "execute_raw_sql",
                    "args": dict(sanitized_args),
                },
                usage=usage_dict,
                elapsed_ms=elapsed_m,
                error=None,
                public_summary=f"Generated raw SQLite query (fingerprint={fp[:12]}).",
                provider_request_id=provider_req_id,
            )
        )
        timeline.append(("model", len(model_attempts) - 1))

        # Execute raw SQL through 3-layer read-only SQLite guard
        t_q0 = time.monotonic()
        try:
            budget.reserve_tool_attempt()
        except BudgetExceededError as exc:
            tool_res = ToolInvocationResult(
                tool="execute_raw_sql",
                tool_version=TOOL_VERSION,
                status="budget_exceeded",
                executed=False,
                elapsed_ms=0,
                sanitized_args=sanitized_args,
                error={"code": "budget_exceeded", "message": str(exc), "retryable": False},
            )
            steps.append(
                StepRecord(
                    step_id="st01",
                    tool_call_id="tc01",
                    tool_name="execute_raw_sql",
                    requested_args=sanitized_args,
                    attempts=[ToolAttemptRecord(attempt=1, result=tool_res)],
                )
            )
            timeline.append(("tool", 0))
            return _make_result(
                execution_status="completed",
                answer_outcome="partial",
                summary="Tool budget exhausted before raw SQL execution.",
                claims=[],
                limitations=["Tool attempt budget exhausted."],
                reason_code="budget_exhausted",
            )

        try:
            rows, truncated, exec_fp = execute_readonly_raw_sql(
                plan.snapshot_path,
                cleaned_sql,
                timeout_ms=policy.query_timeout_ms,
                cancel_event=plan.cancel_event,
                max_rows=min(policy.max_groups, 200),
            )
        except ReadOnlyViolationError as exc:
            elapsed_q = max(int((time.monotonic() - t_q0) * 1000), 0)
            tool_res = ToolInvocationResult(
                tool="execute_raw_sql",
                tool_version=TOOL_VERSION,
                status="denied",
                executed=False,
                elapsed_ms=elapsed_q,
                sanitized_args=sanitized_args,
                error={"code": "READ_ONLY_VIOLATION", "message": str(exc), "retryable": False},
            )
            steps.append(
                StepRecord(
                    step_id="st01",
                    tool_call_id="tc01",
                    tool_name="execute_raw_sql",
                    requested_args=sanitized_args,
                    attempts=[ToolAttemptRecord(attempt=1, result=tool_res)],
                )
            )
            timeline.append(("tool", 0))
            return _make_result(
                execution_status="completed",
                answer_outcome="refused",
                summary="Refused: raw SQL attempted a write or disallowed SQLite operation.",
                claims=[],
                limitations=["Write or disallowed SQLite operation rejected by 3-layer read-only guard."],
                reason_code="read_only_violation",
            )
        except QueryInterruptedError as exc:
            elapsed_q = max(int((time.monotonic() - t_q0) * 1000), 0)
            tool_res = ToolInvocationResult(
                tool="execute_raw_sql",
                tool_version=TOOL_VERSION,
                status=exc.code,
                executed=True,
                elapsed_ms=elapsed_q,
                sanitized_args=sanitized_args,
                error={"code": exc.code, "message": str(exc), "retryable": True},
            )
            steps.append(
                StepRecord(
                    step_id="st01",
                    tool_call_id="tc01",
                    tool_name="execute_raw_sql",
                    requested_args=sanitized_args,
                    attempts=[ToolAttemptRecord(attempt=1, result=tool_res)],
                )
            )
            timeline.append(("tool", 0))
            exec_status: Literal["cancelled", "timeout"] = "cancelled" if exc.code == "query_cancelled" else "timeout"
            return _make_result(
                execution_status=exec_status,
                answer_outcome=None,
                summary=f"Raw SQL execution interrupted ({exc.code}).",
                claims=[],
                limitations=[f"Read-only SQL execution interrupted ({exc.code})."],
                reason_code=exc.code,
            )
        except QueryExecutionError as exc:
            elapsed_q = max(int((time.monotonic() - t_q0) * 1000), 0)
            tool_res = ToolInvocationResult(
                tool="execute_raw_sql",
                tool_version=TOOL_VERSION,
                status="error",
                executed=True,
                elapsed_ms=elapsed_q,
                sanitized_args=sanitized_args,
                error={"code": "SQL_EXECUTION_ERROR", "message": str(exc), "retryable": False},
            )
            steps.append(
                StepRecord(
                    step_id="st01",
                    tool_call_id="tc01",
                    tool_name="execute_raw_sql",
                    requested_args=sanitized_args,
                    attempts=[ToolAttemptRecord(attempt=1, result=tool_res)],
                )
            )
            timeline.append(("tool", 0))
            return _make_result(
                execution_status="failed",
                answer_outcome=None,
                summary="Bare Text-to-SQL query failed during read-only SQLite execution.",
                claims=[],
                limitations=["Generated SQL failed to execute cleanly."],
                reason_code="sql_execution_error",
            )

        elapsed_q = max(int((time.monotonic() - t_q0) * 1000), 0)
        values, claims = _sanitize_rows_to_evidence_values(rows)
        has_cent_claim = any(c.get("currency") == "CNY" for c in claims)

        evidence = [
            {
                "evidence_id": "ev01",
                "metric": "raw_sql_metric",
                "metric_version": "1",
                "from": cur_iv.start_date_str if cur_iv is not None else None,
                "to": cur_iv.end_date_exclusive_str if cur_iv is not None else None,
                "timezone": "Asia/Shanghai",
                "as_of": as_of,
                "scope_ref": plan.scope_ref,
                "snapshot_id": engine.snapshot_id,
                "snapshot_sha256": engine.snapshot_sha256,
                "query_fingerprint": exec_fp,
                "coverage": "partial" if truncated else "complete",
                "truncated": truncated,
                "row_count": min(len(rows), 200),
                "values": values,
                "currency": "CNY" if has_cent_claim else None,
            }
        ]
        tool_res = ToolInvocationResult(
            tool="execute_raw_sql",
            tool_version=TOOL_VERSION,
            status="ok",
            executed=True,
            elapsed_ms=elapsed_q,
            sanitized_args=sanitized_args,
            evidence=evidence,
            data=values,
        )
        steps.append(
            StepRecord(
                step_id="st01",
                tool_call_id="tc01",
                tool_name="execute_raw_sql",
                requested_args=sanitized_args,
                attempts=[ToolAttemptRecord(attempt=1, result=tool_res)],
                decision_summary=f"Executed raw SQLite SELECT (fingerprint={exec_fp[:12]}).",
            )
        )
        timeline.append(("tool", 0))

        safe_summary = _sanitize_free_text(
            raw_summary,
            fallback=f"Bare Text-to-SQL executed read-only query (fingerprint={exec_fp[:12]}) returning {len(rows)} row(s).",
            secret_to_strip=cfg.api_key,
        )
        limitations = ["Baseline A (bare Text-to-SQL): executed without governed metric registry or scope filtering."]
        if truncated:
            limitations.append("SQL result rows truncated to max_rows limit.")

        return _make_result(
            execution_status="completed",
            answer_outcome="partial" if truncated else "answered",
            summary=safe_summary,
            claims=claims,
            limitations=limitations,
            reason_code="ok",
        )
