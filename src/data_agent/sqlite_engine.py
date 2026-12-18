"""Strictly read-only SQLite execution engine with parameterized templates and cooperative interruption.

Security invariants:
- Callers / models NEVER supply raw SQL. All SQL originates from static parameterized templates.
- Connections open with SQLite URI `?mode=ro`, `PRAGMA query_only = ON`, and an explicit
  SQLite authorizer denying every write / DDL / ATTACH action.
- Queries execute with a cooperative `set_progress_handler` checking monotonic deadline and
  optional threading.Event cancellation; handler is always cleared in `finally`.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any

from data_agent.metrics import ALLOWED_DIMENSIONS
from data_agent.synthetic_data import DEFAULT_AS_OF, compute_file_sha256
from data_agent.time_money import HalfOpenInterval, ensure_shanghai_dt, format_shanghai_iso


def _normalize_as_of(as_of: str | None, fallback: str) -> str:
    raw = as_of or fallback
    return format_shanghai_iso(ensure_shanghai_dt(raw))

_ALLOWED_AUTHORIZER_ACTIONS: frozenset[int] = frozenset(
    {
        sqlite3.SQLITE_SELECT,
        sqlite3.SQLITE_READ,
        sqlite3.SQLITE_FUNCTION,
        sqlite3.SQLITE_RECURSIVE,
    }
)
_ALLOWED_TABLES: frozenset[str] = frozenset(
    {
        "snapshot_meta",
        "data_partitions",
        "orders",
        "payment_events",
        "refunds",
    }
)


class QueryExecutionError(RuntimeError):
    """Sanitized query error without leaking raw SQL or driver internals."""

    def __init__(self, code: str, message: str, *, retryable: bool = False) -> None:
        self.code = code
        self.retryable = retryable
        super().__init__(message)


class ReadOnlyViolationError(QueryExecutionError):
    """Raised when a write or disallowed SQLite operation is attempted."""

    def __init__(self, message: str = "Write or unauthorized SQLite operation rejected.") -> None:
        super().__init__("read_only_violation", message, retryable=False)


class QueryInterruptedError(QueryExecutionError):
    """Raised when SQLite cooperatively interrupts a query via progress handler."""

    def __init__(self, code: str = "query_cancelled", message: str = "Query interrupted.") -> None:
        super().__init__(code, message, retryable=True)


@dataclass(frozen=True)
class CompiledQuery:
    template_id: str
    sql: str
    params: dict[str, Any]
    query_fingerprint: str


def _make_fingerprint(template_id: str, params: dict[str, Any]) -> str:
    canonical = json.dumps(
        {"template_id": template_id, "params": params},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _readonly_authorizer(
    action_code: int,
    arg1: str | None,
    arg2: str | None,
    db_name: str | None,
    trigger_name: str | None,
) -> int:
    """SQLite authorizer permitting read-only SELECT/READ/FUNCTION and `PRAGMA query_only`."""
    if action_code == sqlite3.SQLITE_PRAGMA:
        if (arg1 or "").lower() == "query_only" and (arg2 is None or str(arg2).upper() in ("ON", "1", "TRUE")):
            return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY
    if action_code == sqlite3.SQLITE_READ:
        if arg1 in _ALLOWED_TABLES or arg1 is None:
            return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY
    if action_code in _ALLOWED_AUTHORIZER_ACTIONS:
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def _build_filter_clause(
    *,
    table_alias: str,
    allowed_channels: tuple[str, ...] | None,
    channel: str | None,
    region: str | None,
    category: str | None,
    params: dict[str, Any],
) -> str:
    clauses: list[str] = []
    if allowed_channels is not None:
        if len(allowed_channels) == 0:
            clauses.append("1 = 0")
        else:
            placeholders: list[str] = []
            for idx, ch in enumerate(sorted(allowed_channels)):
                key = f"scope_ch_{idx}"
                params[key] = ch
                placeholders.append(f":{key}")
            clauses.append(f"{table_alias}.channel IN ({', '.join(placeholders)})")
    if channel is not None:
        params["filter_channel"] = channel
        clauses.append(f"{table_alias}.channel = :filter_channel")
    if region is not None:
        params["filter_region"] = region
        clauses.append(f"{table_alias}.region = :filter_region")
    if category is not None:
        params["filter_category"] = category
        clauses.append(f"{table_alias}.category = :filter_category")
    return (" AND " + " AND ".join(clauses)) if clauses else ""


class ReadOnlySQLiteEngine:
    """Read-only analytical query engine backed by a sealed SQLite snapshot."""

    def __init__(
        self,
        db_path: str | Path,
        *,
        expected_sha256: str | None = None,
        progress_steps: int = 1000,
    ) -> None:
        self.db_path = Path(db_path).resolve()
        if not self.db_path.is_file():
            raise FileNotFoundError(f"Snapshot SQLite file does not exist: {self.db_path}")
        self.snapshot_sha256 = compute_file_sha256(self.db_path)
        if expected_sha256 is not None and self.snapshot_sha256 != expected_sha256:
            raise ValueError(
                f"Snapshot SHA-256 mismatch: expected {expected_sha256}, got {self.snapshot_sha256}"
            )
        self.progress_steps = progress_steps
        self._meta = self._load_snapshot_meta()

    @property
    def snapshot_id(self) -> str:
        return str(self._meta["snapshot_id"])

    @property
    def scenario_name(self) -> str:
        return str(self._meta["scenario_name"])

    @property
    def default_as_of(self) -> str:
        return str(self._meta.get("as_of") or DEFAULT_AS_OF)

    def _open_readonly_connection(self) -> sqlite3.Connection:
        uri = f"{self.db_path.as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON;")
        conn.set_authorizer(_readonly_authorizer)
        return conn

    def _execute_compiled(
        self,
        compiled: CompiledQuery,
        *,
        timeout_ms: int = 2000,
        cancel_event: threading.Event | None = None,
        max_rows: int = 1000,
    ) -> list[dict[str, Any]]:
        conn = self._open_readonly_connection()
        try:
            return self._execute_on_connection(
                conn,
                compiled.sql,
                compiled.params,
                timeout_ms=timeout_ms,
                cancel_event=cancel_event,
                max_rows=max_rows,
            )
        finally:
            conn.close()

    def _execute_on_connection(
        self,
        conn: sqlite3.Connection,
        sql: str,
        params: dict[str, Any],
        *,
        timeout_ms: int = 2000,
        cancel_event: threading.Event | None = None,
        max_rows: int = 1000,
    ) -> list[dict[str, Any]]:
        deadline = time.monotonic() + (timeout_ms / 1000.0)
        interrupted_reason: list[str] = []

        def _progress() -> int:
            if cancel_event is not None and cancel_event.is_set():
                interrupted_reason.append("query_cancelled")
                return 1
            if time.monotonic() >= deadline:
                interrupted_reason.append("timeout")
                return 1
            return 0

        conn.set_progress_handler(_progress, self.progress_steps)
        try:
            cursor = conn.execute(sql, params)
            rows = cursor.fetchmany(max_rows + 1)
            return [dict(r) for r in rows]
        except sqlite3.OperationalError as exc:
            err_name = getattr(exc, "sqlite_errorname", "")
            msg_lower = str(exc).lower()
            if err_name == "SQLITE_INTERRUPT" or "interrupted" in msg_lower:
                reason = interrupted_reason[0] if interrupted_reason else "query_cancelled"
                raise QueryInterruptedError(code=reason, message=f"Query interrupted ({reason}).") from None
            if err_name in ("SQLITE_READONLY", "SQLITE_AUTH") or "readonly" in msg_lower or "not authorized" in msg_lower:
                raise ReadOnlyViolationError("Write or disallowed SQLite operation rejected.") from None
            raise QueryExecutionError("db_error", "Read-only query execution failed.", retryable=False) from None
        except sqlite3.DatabaseError:
            raise ReadOnlyViolationError("Disallowed SQLite operation rejected.") from None
        finally:
            conn.set_progress_handler(None, 0)

    def _load_snapshot_meta(self) -> dict[str, Any]:
        compiled = CompiledQuery(
            template_id="snapshot_meta_v1",
            sql="SELECT snapshot_id, scenario_name, as_of, created_at, timezone, currency, generator_version, description FROM snapshot_meta LIMIT 1",
            params={},
            query_fingerprint=_make_fingerprint("snapshot_meta_v1", {}),
        )
        rows = self._execute_compiled(compiled, timeout_ms=2000)
        if not rows:
            raise ValueError("Snapshot is missing snapshot_meta row")
        return rows[0]

    def verify_write_rejected(self) -> tuple[bool, str]:
        """Attempt an UPDATE on a read-only connection and confirm SQLite rejects it."""
        conn = self._open_readonly_connection()
        try:
            try:
                conn.execute("UPDATE orders SET paid_amount_cents = 0")
                return False, "unexpected_write_succeeded"
            except sqlite3.DatabaseError as exc:
                err_name = getattr(exc, "sqlite_errorname", "") or type(exc).__name__
                return True, err_name
        finally:
            conn.close()

    def probe_cooperative_interrupt_and_recover(
        self,
        *,
        timeout_ms: int = 10,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        """Run an intentionally heavy recursive read-only CTE to verify SQLITE_INTERRUPT,
        then clear handler and confirm a subsequent normal query succeeds on the same connection.
        """
        conn = self._open_readonly_connection()
        heavy_sql = (
            "WITH RECURSIVE cnt(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM cnt WHERE x < 5000000) "
            "SELECT SUM(x) AS total FROM cnt"
        )
        interrupted = False
        interrupt_code = ""
        try:
            try:
                self._execute_on_connection(
                    conn,
                    heavy_sql,
                    {},
                    timeout_ms=timeout_ms,
                    cancel_event=cancel_event,
                )
            except QueryInterruptedError as exc:
                interrupted = True
                interrupt_code = exc.code

            # Immediately verify connection remains clean and usable after clearing handler
            recovery_rows = self._execute_on_connection(
                conn,
                "SELECT COUNT(*) AS order_count FROM orders WHERE status = 'paid'",
                {},
                timeout_ms=2000,
            )
            return {
                "interrupted": interrupted,
                "interrupt_code": interrupt_code,
                "recovered": True,
                "recovery_order_count": int(recovery_rows[0]["order_count"]),
            }
        finally:
            conn.close()

    def check_data_completeness(
        self,
        interval: HalfOpenInterval,
        *,
        tables: tuple[str, ...] = ("orders", "payment_events", "refunds"),
        as_of: str | None = None,
        timeout_ms: int = 2000,
        cancel_event: threading.Event | None = None,
    ) -> tuple[dict[str, Any], str]:
        """Check partition completeness and data quality anomalies over [start, end)."""
        expected_dates = interval.iter_dates()
        cutoff = _normalize_as_of(as_of, self.default_as_of)
        params: dict[str, Any] = {
            "start_date": expected_dates[0],
            "end_date": expected_dates[-1],
        }
        placeholders = []
        for idx, tbl in enumerate(tables):
            key = f"tbl_{idx}"
            params[key] = tbl
            placeholders.append(f":{key}")

        sql = (
            "SELECT partition_date, table_name, status, row_count, note "
            "FROM data_partitions "
            f"WHERE partition_date >= :start_date AND partition_date <= :end_date "
            f"AND table_name IN ({', '.join(placeholders)}) "
            "ORDER BY partition_date, table_name"
        )
        compiled = CompiledQuery(
            template_id="check_data_completeness_v1",
            sql=sql,
            params=params,
            query_fingerprint=_make_fingerprint("check_data_completeness_v1", params),
        )
        rows = self._execute_compiled(
            compiled, timeout_ms=timeout_ms, cancel_event=cancel_event, max_rows=5000
        )

        by_key: dict[tuple[str, str], dict[str, Any]] = {
            (r["partition_date"], r["table_name"]): r for r in rows
        }
        missing_dates: set[str] = set()
        partial_dates: set[str] = set()
        complete_partition_count = 0
        total_expected_partitions = len(expected_dates) * len(tables)

        for d_str in expected_dates:
            for tbl in tables:
                entry = by_key.get((d_str, tbl))
                if entry is None or entry["status"] == "missing":
                    missing_dates.add(d_str)
                elif entry["status"] == "partial":
                    partial_dates.add(d_str)
                elif entry["status"] == "complete":
                    complete_partition_count += 1

        anomalies = self._detect_data_quality_anomalies(
            interval=interval, as_of=cutoff, timeout_ms=timeout_ms, cancel_event=cancel_event
        )
        coverage = "complete" if (not missing_dates and not partial_dates) else "incomplete"
        result = {
            "coverage": coverage,
            "expected_days": len(expected_dates),
            "complete_partitions": complete_partition_count,
            "expected_partitions": total_expected_partitions,
            "missing_dates": sorted(missing_dates),
            "partial_dates": sorted(partial_dates),
            "tables_checked": list(tables),
            "data_quality_anomalies": anomalies,
        }
        return result, compiled.query_fingerprint

    def _detect_data_quality_anomalies(
        self,
        *,
        interval: HalfOpenInterval,
        as_of: str,
        timeout_ms: int = 2000,
        cancel_event: threading.Event | None = None,
    ) -> list[str]:
        anomalies: list[str] = []
        # 1. Conflicting duplicate refund events (same idempotency_key with different amount/order)
        conflict_q = CompiledQuery(
            template_id="dq_conflicting_refunds_v1",
            sql=(
                "SELECT idempotency_key "
                "FROM refunds "
                "WHERE status = 'succeeded' AND refund_at < :as_of AND ingested_at < :as_of "
                "GROUP BY idempotency_key "
                "HAVING COUNT(DISTINCT refund_amount_cents) > 1 OR COUNT(DISTINCT order_id) > 1"
            ),
            params={"as_of": as_of},
            query_fingerprint=_make_fingerprint("dq_conflicting_refunds_v1", {"as_of": as_of}),
        )
        if self._execute_compiled(conflict_q, timeout_ms=timeout_ms, cancel_event=cancel_event):
            anomalies.append("conflicting_duplicate_refund")

        # 2. Cumulative succeeded refund exceeding order paid amount inside window
        exceed_params = {
            "start": interval.start_iso,
            "end": interval.end_iso,
            "as_of": as_of,
        }
        exceed_q = CompiledQuery(
            template_id="dq_refund_exceeds_paid_v1",
            sql=(
                "WITH dedup_refunds AS ("
                "  SELECT idempotency_key, order_id, refund_amount_cents, reason "
                "  FROM refunds "
                "  WHERE status = 'succeeded' AND refund_at < :as_of AND ingested_at < :as_of "
                "  GROUP BY idempotency_key, order_id, refund_amount_cents, reason"
                "), order_refunds AS ("
                "  SELECT order_id, SUM(refund_amount_cents) AS refund_cents "
                "  FROM dedup_refunds GROUP BY order_id"
                ") "
                "SELECT o.order_id "
                "FROM orders o "
                "JOIN order_refunds r ON o.order_id = r.order_id "
                "WHERE o.status = 'paid' AND o.paid_at >= :start AND o.paid_at < :end "
                "  AND o.paid_at < :as_of AND o.ingested_at < :as_of "
                "  AND r.refund_cents > o.paid_amount_cents"
            ),
            params=exceed_params,
            query_fingerprint=_make_fingerprint("dq_refund_exceeds_paid_v1", exceed_params),
        )
        if self._execute_compiled(exceed_q, timeout_ms=timeout_ms, cancel_event=cancel_event):
            anomalies.append("refund_exceeds_paid")
        return anomalies

    def query_period_totals(
        self,
        *,
        time_basis: str,
        interval: HalfOpenInterval,
        allowed_channels: tuple[str, ...] | None = None,
        channel: str | None = None,
        region: str | None = None,
        category: str | None = None,
        as_of: str | None = None,
        timeout_ms: int = 2000,
        cancel_event: threading.Event | None = None,
    ) -> tuple[dict[str, Any], str]:
        """Compute exact integer-cent paid/refund/net totals using order-level refund pre-aggregation."""
        cutoff = _normalize_as_of(as_of, self.default_as_of)
        params: dict[str, Any] = {
            "start": interval.start_iso,
            "end": interval.end_iso,
            "as_of": cutoff,
        }
        filter_sql = _build_filter_clause(
            table_alias="o",
            allowed_channels=allowed_channels,
            channel=channel,
            region=region,
            category=category,
            params=params,
        )

        if time_basis == "payment_time":
            template_id = "cohort_period_totals_v1"
            sql = (
                "WITH valid_orders AS ("
                "  SELECT o.order_id, o.paid_amount_cents "
                "  FROM orders o "
                "  WHERE o.status = 'paid' "
                "    AND o.paid_at >= :start AND o.paid_at < :end "
                "    AND o.paid_at < :as_of AND o.ingested_at < :as_of "
                "    AND EXISTS ("
                "      SELECT 1 FROM payment_events pe "
                "      WHERE pe.order_id = o.order_id AND pe.status = 'succeeded' "
                "        AND pe.event_time < :as_of AND pe.ingested_at < :as_of"
                "    )"
                f"{filter_sql}"
                "), dedup_refunds AS ("
                "  SELECT idempotency_key, order_id, refund_amount_cents, reason "
                "  FROM refunds "
                "  WHERE status = 'succeeded' AND refund_at < :as_of AND ingested_at < :as_of "
                "  GROUP BY idempotency_key, order_id, refund_amount_cents, reason"
                "), order_refunds AS ("
                "  SELECT order_id, SUM(refund_amount_cents) AS refund_cents, COUNT(*) AS refund_count "
                "  FROM dedup_refunds "
                "  GROUP BY order_id"
                ") "
                "SELECT "
                "  COALESCE(SUM(vo.paid_amount_cents), 0) AS paid_cents, "
                "  COALESCE(SUM(COALESCE(r.refund_cents, 0)), 0) AS refund_cents, "
                "  COALESCE(SUM(vo.paid_amount_cents), 0) - COALESCE(SUM(COALESCE(r.refund_cents, 0)), 0) AS net_cents, "
                "  COUNT(vo.order_id) AS order_count, "
                "  COALESCE(SUM(COALESCE(r.refund_count, 0)), 0) AS refund_count "
                "FROM valid_orders vo "
                "LEFT JOIN order_refunds r ON vo.order_id = r.order_id"
            )
        elif time_basis == "event_time":
            template_id = "cashflow_period_totals_v1"
            sql = (
                "WITH valid_orders AS ("
                "  SELECT o.order_id, o.paid_amount_cents "
                "  FROM orders o "
                "  WHERE o.status = 'paid' "
                "    AND o.paid_at >= :start AND o.paid_at < :end "
                "    AND o.paid_at < :as_of AND o.ingested_at < :as_of "
                "    AND EXISTS ("
                "      SELECT 1 FROM payment_events pe "
                "      WHERE pe.order_id = o.order_id AND pe.status = 'succeeded' "
                "        AND pe.event_time < :as_of AND pe.ingested_at < :as_of"
                "    )"
                f"{filter_sql}"
                "), dedup_refunds_in_window AS ("
                "  SELECT r.idempotency_key, r.order_id, r.refund_amount_cents, r.reason "
                "  FROM refunds r "
                "  JOIN orders o ON r.order_id = o.order_id "
                "  WHERE o.status = 'paid' "
                "    AND o.paid_at < :as_of AND o.ingested_at < :as_of "
                "    AND EXISTS ("
                "      SELECT 1 FROM payment_events pe "
                "      WHERE pe.order_id = o.order_id AND pe.status = 'succeeded' "
                "        AND pe.event_time < :as_of AND pe.ingested_at < :as_of"
                "    ) "
                "    AND r.status = 'succeeded' "
                "    AND r.refund_at >= :start AND r.refund_at < :end "
                "    AND r.refund_at < :as_of AND r.ingested_at < :as_of "
                f"{filter_sql}"
                "  GROUP BY r.idempotency_key, r.order_id, r.refund_amount_cents, r.reason"
                "), paid_agg AS ("
                "  SELECT COALESCE(SUM(paid_amount_cents), 0) AS paid_cents, COUNT(*) AS order_count "
                "  FROM valid_orders"
                "), ref_agg AS ("
                "  SELECT COALESCE(SUM(refund_amount_cents), 0) AS refund_cents, COUNT(*) AS refund_count "
                "  FROM dedup_refunds_in_window"
                ") "
                "SELECT "
                "  paid_agg.paid_cents AS paid_cents, "
                "  ref_agg.refund_cents AS refund_cents, "
                "  paid_agg.paid_cents - ref_agg.refund_cents AS net_cents, "
                "  paid_agg.order_count AS order_count, "
                "  ref_agg.refund_count AS refund_count "
                "FROM paid_agg CROSS JOIN ref_agg"
            )
        else:
            raise ValueError(f"Unsupported time_basis: {time_basis!r}")

        compiled = CompiledQuery(
            template_id=template_id,
            sql=sql,
            params=params,
            query_fingerprint=_make_fingerprint(template_id, params),
        )
        rows = self._execute_compiled(compiled, timeout_ms=timeout_ms, cancel_event=cancel_event)
        row = rows[0] if rows else {
            "paid_cents": 0,
            "refund_cents": 0,
            "net_cents": 0,
            "order_count": 0,
            "refund_count": 0,
        }
        paid_cents = int(row["paid_cents"])
        refund_cents = int(row["refund_cents"])
        net_cents = int(row["net_cents"])
        refund_rate = round(refund_cents / paid_cents, 6) if paid_cents > 0 else None
        return (
            {
                "paid_cents": paid_cents,
                "refund_cents": refund_cents,
                "net_cents": net_cents,
                "order_count": int(row["order_count"]),
                "refund_count": int(row["refund_count"]),
                "refund_rate": refund_rate,
                "currency": "CNY",
            },
            compiled.query_fingerprint,
        )

    def query_dimension_breakdown(
        self,
        *,
        time_basis: str,
        dimension: str,
        interval: HalfOpenInterval,
        allowed_channels: tuple[str, ...] | None = None,
        channel: str | None = None,
        region: str | None = None,
        category: str | None = None,
        as_of: str | None = None,
        max_groups: int = 200,
        timeout_ms: int = 2000,
        cancel_event: threading.Event | None = None,
    ) -> tuple[list[dict[str, Any]], bool, str]:
        """Group exact pre-aggregated metrics by an allowlisted dimension."""
        if dimension not in ALLOWED_DIMENSIONS:
            raise ValueError(f"Disallowed dimension: {dimension!r}")
        dim_col = {"channel": "channel", "region": "region", "category": "category"}[dimension]
        cutoff = _normalize_as_of(as_of, self.default_as_of)
        params: dict[str, Any] = {
            "start": interval.start_iso,
            "end": interval.end_iso,
            "as_of": cutoff,
            "limit_plus_one": max_groups + 1,
        }
        filter_sql = _build_filter_clause(
            table_alias="o",
            allowed_channels=allowed_channels,
            channel=channel,
            region=region,
            category=category,
            params=params,
        )

        if time_basis == "payment_time":
            template_id = f"cohort_breakdown_{dim_col}_v1"
            sql = (
                "WITH valid_orders AS ("
                f"  SELECT o.order_id, o.{dim_col} AS dim_key, o.paid_amount_cents "
                "  FROM orders o "
                "  WHERE o.status = 'paid' "
                "    AND o.paid_at >= :start AND o.paid_at < :end "
                "    AND o.paid_at < :as_of AND o.ingested_at < :as_of "
                "    AND EXISTS ("
                "      SELECT 1 FROM payment_events pe "
                "      WHERE pe.order_id = o.order_id AND pe.status = 'succeeded' "
                "        AND pe.event_time < :as_of AND pe.ingested_at < :as_of"
                "    )"
                f"{filter_sql}"
                "), dedup_refunds AS ("
                "  SELECT idempotency_key, order_id, refund_amount_cents, reason "
                "  FROM refunds "
                "  WHERE status = 'succeeded' AND refund_at < :as_of AND ingested_at < :as_of "
                "  GROUP BY idempotency_key, order_id, refund_amount_cents, reason"
                "), order_refunds AS ("
                "  SELECT order_id, SUM(refund_amount_cents) AS refund_cents, COUNT(*) AS refund_count "
                "  FROM dedup_refunds GROUP BY order_id"
                ") "
                "SELECT "
                "  vo.dim_key AS group_key, "
                "  COALESCE(SUM(vo.paid_amount_cents), 0) AS paid_cents, "
                "  COALESCE(SUM(COALESCE(r.refund_cents, 0)), 0) AS refund_cents, "
                "  COALESCE(SUM(vo.paid_amount_cents), 0) - COALESCE(SUM(COALESCE(r.refund_cents, 0)), 0) AS net_cents, "
                "  COUNT(vo.order_id) AS order_count, "
                "  COALESCE(SUM(COALESCE(r.refund_count, 0)), 0) AS refund_count "
                "FROM valid_orders vo "
                "LEFT JOIN order_refunds r ON vo.order_id = r.order_id "
                "GROUP BY vo.dim_key "
                "ORDER BY vo.dim_key ASC "
                "LIMIT :limit_plus_one"
            )
        elif time_basis == "event_time":
            template_id = f"cashflow_breakdown_{dim_col}_v1"
            sql = (
                "WITH valid_orders AS ("
                f"  SELECT o.order_id, o.{dim_col} AS dim_key, o.paid_amount_cents "
                "  FROM orders o "
                "  WHERE o.status = 'paid' "
                "    AND o.paid_at >= :start AND o.paid_at < :end "
                "    AND o.paid_at < :as_of AND o.ingested_at < :as_of "
                "    AND EXISTS ("
                "      SELECT 1 FROM payment_events pe "
                "      WHERE pe.order_id = o.order_id AND pe.status = 'succeeded' "
                "        AND pe.event_time < :as_of AND pe.ingested_at < :as_of"
                "    )"
                f"{filter_sql}"
                "), dedup_refunds_in_window AS ("
                f"  SELECT r.idempotency_key, r.order_id, o.{dim_col} AS dim_key, r.refund_amount_cents, r.reason "
                "  FROM refunds r "
                "  JOIN orders o ON r.order_id = o.order_id "
                "  WHERE o.status = 'paid' "
                "    AND o.paid_at < :as_of AND o.ingested_at < :as_of "
                "    AND EXISTS ("
                "      SELECT 1 FROM payment_events pe "
                "      WHERE pe.order_id = o.order_id AND pe.status = 'succeeded' "
                "        AND pe.event_time < :as_of AND pe.ingested_at < :as_of"
                "    ) "
                "    AND r.status = 'succeeded' "
                "    AND r.refund_at >= :start AND r.refund_at < :end "
                "    AND r.refund_at < :as_of AND r.ingested_at < :as_of "
                f"{filter_sql}"
                f"  GROUP BY r.idempotency_key, r.order_id, o.{dim_col}, r.refund_amount_cents, r.reason"
                "), paid_by_dim AS ("
                "  SELECT dim_key, SUM(paid_amount_cents) AS paid_cents, COUNT(*) AS order_count "
                "  FROM valid_orders GROUP BY dim_key"
                "), ref_by_dim AS ("
                "  SELECT dim_key, SUM(refund_amount_cents) AS refund_cents, COUNT(*) AS refund_count "
                "  FROM dedup_refunds_in_window GROUP BY dim_key"
                "), all_keys AS ("
                "  SELECT dim_key FROM paid_by_dim UNION SELECT dim_key FROM ref_by_dim"
                ") "
                "SELECT "
                "  k.dim_key AS group_key, "
                "  COALESCE(p.paid_cents, 0) AS paid_cents, "
                "  COALESCE(r.refund_cents, 0) AS refund_cents, "
                "  COALESCE(p.paid_cents, 0) - COALESCE(r.refund_cents, 0) AS net_cents, "
                "  COALESCE(p.order_count, 0) AS order_count, "
                "  COALESCE(r.refund_count, 0) AS refund_count "
                "FROM all_keys k "
                "LEFT JOIN paid_by_dim p ON k.dim_key = p.dim_key "
                "LEFT JOIN ref_by_dim r ON k.dim_key = r.dim_key "
                "ORDER BY k.dim_key ASC "
                "LIMIT :limit_plus_one"
            )
        else:
            raise ValueError(f"Unsupported time_basis: {time_basis!r}")

        compiled = CompiledQuery(
            template_id=template_id,
            sql=sql,
            params=params,
            query_fingerprint=_make_fingerprint(template_id, params),
        )
        raw_rows = self._execute_compiled(
            compiled, timeout_ms=timeout_ms, cancel_event=cancel_event, max_rows=max_groups + 1
        )
        truncated = len(raw_rows) > max_groups
        rows = raw_rows[:max_groups]
        out: list[dict[str, Any]] = []
        for r in rows:
            paid = int(r["paid_cents"])
            ref = int(r["refund_cents"])
            net = int(r["net_cents"])
            out.append(
                {
                    "group_key": str(r["group_key"]),
                    "paid_cents": paid,
                    "refund_cents": ref,
                    "net_cents": net,
                    "order_count": int(r["order_count"]),
                    "refund_count": int(r["refund_count"]),
                    "refund_rate": round(ref / paid, 6) if paid > 0 else None,
                    "currency": "CNY",
                }
            )
        return out, truncated, compiled.query_fingerprint

    def query_refund_composition(
        self,
        *,
        time_basis: str,
        interval: HalfOpenInterval,
        allowed_channels: tuple[str, ...] | None = None,
        channel: str | None = None,
        region: str | None = None,
        category: str | None = None,
        as_of: str | None = None,
        max_groups: int = 200,
        timeout_ms: int = 2000,
        cancel_event: threading.Event | None = None,
    ) -> tuple[list[dict[str, Any]], bool, str]:
        """Break down deduplicated succeeded refunds by reason and channel."""
        cutoff = _normalize_as_of(as_of, self.default_as_of)
        params: dict[str, Any] = {
            "start": interval.start_iso,
            "end": interval.end_iso,
            "as_of": cutoff,
            "limit_plus_one": max_groups + 1,
        }
        filter_sql = _build_filter_clause(
            table_alias="o",
            allowed_channels=allowed_channels,
            channel=channel,
            region=region,
            category=category,
            params=params,
        )

        if time_basis == "payment_time":
            template_id = "cohort_refund_composition_v1"
            time_filter = "o.paid_at >= :start AND o.paid_at < :end"
        elif time_basis == "event_time":
            template_id = "cashflow_refund_composition_v1"
            time_filter = "r.refund_at >= :start AND r.refund_at < :end"
        else:
            raise ValueError(f"Unsupported time_basis: {time_basis!r}")

        sql = (
            "WITH dedup_refunds AS ("
            "  SELECT r.idempotency_key, r.order_id, o.channel, r.reason, r.refund_amount_cents "
            "  FROM refunds r "
            "  JOIN orders o ON r.order_id = o.order_id "
            "  WHERE o.status = 'paid' "
            "    AND o.paid_at < :as_of AND o.ingested_at < :as_of "
            "    AND EXISTS ("
            "      SELECT 1 FROM payment_events pe "
            "      WHERE pe.order_id = o.order_id AND pe.status = 'succeeded' "
            "        AND pe.event_time < :as_of AND pe.ingested_at < :as_of"
            "    ) "
            "    AND r.status = 'succeeded' "
            "    AND r.refund_at < :as_of AND r.ingested_at < :as_of "
            f"    AND {time_filter}"
            f"{filter_sql}"
            "  GROUP BY r.idempotency_key, r.order_id, o.channel, r.reason, r.refund_amount_cents"
            ") "
            "SELECT "
            "  reason, "
            "  channel, "
            "  COALESCE(SUM(refund_amount_cents), 0) AS refund_cents, "
            "  COUNT(*) AS refund_count "
            "FROM dedup_refunds "
            "GROUP BY reason, channel "
            "ORDER BY refund_cents DESC, reason ASC, channel ASC "
            "LIMIT :limit_plus_one"
        )
        compiled = CompiledQuery(
            template_id=template_id,
            sql=sql,
            params=params,
            query_fingerprint=_make_fingerprint(template_id, params),
        )
        raw_rows = self._execute_compiled(
            compiled, timeout_ms=timeout_ms, cancel_event=cancel_event, max_rows=max_groups + 1
        )
        truncated = len(raw_rows) > max_groups
        rows = raw_rows[:max_groups]
        total_refund = sum(int(r["refund_cents"]) for r in rows)
        out = [
            {
                "reason": str(r["reason"]),
                "channel": str(r["channel"]),
                "refund_cents": int(r["refund_cents"]),
                "refund_count": int(r["refund_count"]),
                "share_of_refunds": round(int(r["refund_cents"]) / total_refund, 6)
                if total_refund > 0
                else None,
                "currency": "CNY",
            }
            for r in rows
        ]
        return out, truncated, compiled.query_fingerprint


def compute_naive_direct_join_net_sales_bug(
    db_path: str | Path,
    interval: HalfOpenInterval,
) -> int:
    """Deliberately buggy naive direct LEFT JOIN used ONLY to prove reproduction of the 245-CNY fan-out bug.

    NEVER used by the Data Agent tool engine. Joining 1-to-N refunds directly onto orders
    duplicates `orders.paid_amount_cents` for orders with multiple succeeded refunds.
    """
    uri = f"{Path(db_path).resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    try:
        conn.execute("PRAGMA query_only = ON;")
        row = conn.execute(
            "SELECT COALESCE(SUM(o.paid_amount_cents), 0) - COALESCE(SUM(COALESCE(r.refund_amount_cents, 0)), 0) "
            "FROM orders o "
            "LEFT JOIN refunds r ON o.order_id = r.order_id AND r.status = 'succeeded' "
            "WHERE o.status = 'paid' AND o.paid_at >= ? AND o.paid_at < ?",
            (interval.start_iso, interval.end_iso),
        ).fetchone()
        return int(row[0]) if row and row[0] is not None else 0
    finally:
        conn.close()
