"""Independent SQLite append-only ledger for Agent Eval.

Design principles:
- Strictly separate SQLite database owned solely by Agent Eval.
- WAL journal mode, foreign keys enforced, explicit schema migration tracking.
- Append-only raw event ledger: deduplicates on `(producer_id, event_id)` when
  canonical digest matches; quarantines payload or `(producer_id, run_id, seq)`
  conflicts without EVER overwriting committed rows.
- Append-only score ledger: historical rescoring appends new `scoring_run_id`
  entries without destroying prior score records.
- Unknown token counts or costs are persisted as SQL NULL (never coerced to 0).
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from eval_suite.models import (
    ComparisonReport,
    IngestDiagnostic,
    IngestStatus,
    NormalizedEvent,
    PublicCaseSpec,
    RunScoreReport,
)

LEDGER_SCHEMA_VERSION = 1

SCHEMA_DDL = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    applied_at TEXT NOT NULL,
    sqlite_version TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS experiments (
    experiment_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    dataset_version TEXT NOT NULL,
    scorer_version TEXT,
    execution_mode TEXT,
    code_version TEXT,
    model_id TEXT,
    prompt_hash TEXT,
    tool_version TEXT,
    snapshot_ref TEXT,
    config_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cases (
    case_id TEXT NOT NULL,
    case_revision TEXT NOT NULL,
    dataset_version TEXT NOT NULL,
    category TEXT NOT NULL,
    family TEXT NOT NULL,
    split TEXT NOT NULL,
    title TEXT NOT NULL,
    snapshot_ref TEXT,
    public_payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (case_id, case_revision)
);

CREATE TABLE IF NOT EXISTS runs (
    producer_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    experiment_id TEXT NOT NULL,
    case_id TEXT,
    case_revision TEXT,
    repetition INTEGER NOT NULL DEFAULT 1,
    request_id TEXT,
    session_id TEXT,
    parent_run_id TEXT,
    trace_id TEXT,
    snapshot_ref TEXT,
    execution_mode TEXT,
    execution_status TEXT,
    answer_outcome TEXT,
    telemetry_status TEXT,
    ingest_status TEXT NOT NULL,
    scoreable INTEGER NOT NULL,
    privacy_passed INTEGER NOT NULL DEFAULT 1,
    bundle_digest TEXT,
    manifest_json TEXT,
    result_json TEXT,
    diagnostics_json TEXT NOT NULL DEFAULT '[]',
    source_bundle_path TEXT,
    event_count INTEGER NOT NULL DEFAULT 0,
    final_seq INTEGER,
    duration_ms INTEGER,
    tokens_in INTEGER,
    tokens_out INTEGER,
    cost_cents INTEGER,
    currency TEXT,
    ingested_at TEXT NOT NULL,
    PRIMARY KEY (producer_id, run_id),
    FOREIGN KEY (experiment_id) REFERENCES experiments(experiment_id)
);

CREATE INDEX IF NOT EXISTS idx_runs_experiment ON runs(experiment_id);
CREATE INDEX IF NOT EXISTS idx_runs_case ON runs(case_id, case_revision);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    producer_id TEXT NOT NULL,
    event_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    trace_id TEXT NOT NULL,
    span_id TEXT,
    parent_span_id TEXT,
    session_id TEXT,
    seq INTEGER NOT NULL,
    event_type TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    schema_version TEXT NOT NULL,
    canonical_digest TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    raw_json TEXT NOT NULL,
    ingested_at TEXT NOT NULL,
    UNIQUE (producer_id, event_id),
    UNIQUE (producer_id, run_id, seq)
);

CREATE INDEX IF NOT EXISTS idx_events_run_seq ON events(producer_id, run_id, seq);

CREATE TABLE IF NOT EXISTS ingest_quarantine (
    quarantine_id TEXT PRIMARY KEY,
    producer_id TEXT NOT NULL,
    run_id TEXT,
    event_id TEXT,
    seq INTEGER,
    reason_code TEXT NOT NULL,
    detail TEXT NOT NULL,
    existing_digest TEXT,
    incoming_digest TEXT,
    incoming_raw_json TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_quarantine_run ON ingest_quarantine(producer_id, run_id);

CREATE TABLE IF NOT EXISTS ingest_batches (
    batch_id TEXT PRIMARY KEY,
    experiment_id TEXT NOT NULL,
    producer_id TEXT,
    run_id TEXT,
    bundle_path TEXT NOT NULL,
    ingest_status TEXT NOT NULL,
    inserted_events INTEGER NOT NULL,
    deduplicated_events INTEGER NOT NULL,
    quarantined_events INTEGER NOT NULL,
    diagnostics_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS scores (
    score_id TEXT PRIMARY KEY,
    scoring_run_id TEXT NOT NULL,
    scoring_mode TEXT NOT NULL,
    scorer_version TEXT NOT NULL,
    experiment_id TEXT NOT NULL,
    producer_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    case_id TEXT NOT NULL,
    case_revision TEXT NOT NULL,
    category TEXT NOT NULL,
    family TEXT NOT NULL,
    overall_status TEXT NOT NULL,
    release_blocked INTEGER NOT NULL,
    result_status TEXT NOT NULL,
    evidence_status TEXT NOT NULL,
    trajectory_status TEXT NOT NULL,
    behavior_status TEXT NOT NULL,
    reason_codes_json TEXT NOT NULL,
    report_json TEXT NOT NULL,
    scored_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_scores_exp_run ON scores(experiment_id, run_id, scored_at);
CREATE INDEX IF NOT EXISTS idx_scores_case ON scores(experiment_id, case_id, case_revision);

CREATE TABLE IF NOT EXISTS comparisons (
    comparison_id TEXT PRIMARY KEY,
    baseline_experiment_id TEXT NOT NULL,
    candidate_experiment_id TEXT NOT NULL,
    gate_verdict TEXT NOT NULL,
    exit_code INTEGER NOT NULL,
    report_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


class EventInsertStatus:
    INSERTED = "inserted"
    DEDUPLICATED = "deduplicated"
    CONFLICT_EVENT_ID = "conflict_event_id"
    CONFLICT_SEQ = "conflict_seq"


class EvalLedger:
    """Independent SQLite-backed append-only ledger for Agent Eval."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA synchronous = NORMAL;")
        conn.execute("PRAGMA busy_timeout = 5000;")
        return conn

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self.transaction() as conn:
            conn.executescript(SCHEMA_DDL)
            existing = conn.execute(
                "SELECT version FROM schema_migrations WHERE version = ?",
                (LEDGER_SCHEMA_VERSION,),
            ).fetchone()
            if existing is None:
                conn.execute(
                    "INSERT INTO schema_migrations (version, applied_at, sqlite_version) VALUES (?, ?, ?)",
                    (LEDGER_SCHEMA_VERSION, utc_now_iso(), sqlite3.sqlite_version),
                )

    @property
    def sqlite_version(self) -> str:
        return sqlite3.sqlite_version

    # -----------------------------------------------------------------------
    # Experiments & Public Cases
    # -----------------------------------------------------------------------

    def ensure_experiment(
        self,
        experiment_id: str,
        *,
        name: str | None = None,
        dataset_version: str = "dev_v1",
        scorer_version: str | None = None,
        execution_mode: str | None = None,
        code_version: str | None = None,
        model_id: str | None = None,
        prompt_hash: str | None = None,
        tool_version: str | None = None,
        snapshot_ref: str | None = None,
        config: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Idempotently register an experiment (does not overwrite existing metadata)."""
        now = utc_now_iso()
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM experiments WHERE experiment_id = ?",
                (experiment_id,),
            ).fetchone()
            if row is not None:
                return dict(row)
            conn.execute(
                """
                INSERT INTO experiments (
                    experiment_id, name, dataset_version, scorer_version, execution_mode,
                    code_version, model_id, prompt_hash, tool_version, snapshot_ref,
                    config_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    experiment_id,
                    name or experiment_id,
                    dataset_version,
                    scorer_version,
                    execution_mode,
                    code_version,
                    model_id,
                    prompt_hash,
                    tool_version,
                    snapshot_ref,
                    json.dumps(config or {}, sort_keys=True, ensure_ascii=False),
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM experiments WHERE experiment_id = ?",
                (experiment_id,),
            ).fetchone()
            assert row is not None
            return dict(row)

    def get_experiment(self, experiment_id: str) -> dict[str, Any] | None:
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM experiments WHERE experiment_id = ?",
                (experiment_id,),
            ).fetchone()
            return dict(row) if row is not None else None

    def register_public_case(self, case: PublicCaseSpec) -> None:
        """Store public case metadata (strictly no gold answers) idempotently."""
        snapshot_ref = case.request.get("snapshot_ref")
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO cases (
                    case_id, case_revision, dataset_version, category, family, split,
                    title, snapshot_ref, public_payload_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    case.case_id,
                    case.case_revision,
                    case.dataset_version,
                    case.category,
                    case.family,
                    case.split,
                    case.title,
                    snapshot_ref,
                    case.model_dump_json(),
                    utc_now_iso(),
                ),
            )

    # -----------------------------------------------------------------------
    # Append-Only Events & Quarantine
    # -----------------------------------------------------------------------

    def append_event(
        self,
        conn: sqlite3.Connection,
        event: NormalizedEvent,
    ) -> tuple[str, str | None]:
        """Append a single event inside an active transaction.

        Returns `(status, quarantine_reason)` where status is one of
        EventInsertStatus.*:
        - identical `(producer_id, event_id)` + identical digest -> DEDUPLICATED
        - identical `(producer_id, event_id)` + different digest -> QUARANTINED (never overwritten!)
        - occupied `(producer_id, run_id, seq)` by different event_id -> QUARANTINED (never overwritten!)
        """
        existing_by_id = conn.execute(
            """
            SELECT event_id, run_id, seq, canonical_digest
            FROM events
            WHERE producer_id = ? AND event_id = ?
            """,
            (event.producer_id, event.event_id),
        ).fetchone()

        if existing_by_id is not None:
            if (
                existing_by_id["canonical_digest"] == event.canonical_digest
                and existing_by_id["run_id"] == event.run_id
                and existing_by_id["seq"] == event.seq
            ):
                return EventInsertStatus.DEDUPLICATED, None

            detail = (
                f"Conflicting payload for (producer_id={event.producer_id!r}, "
                f"event_id={event.event_id!r}): existing run_id={existing_by_id['run_id']!r} "
                f"seq={existing_by_id['seq']} digest={existing_by_id['canonical_digest']} vs "
                f"incoming run_id={event.run_id!r} seq={event.seq} digest={event.canonical_digest}"
            )
            self._insert_quarantine(
                conn,
                producer_id=event.producer_id,
                run_id=event.run_id,
                event_id=event.event_id,
                seq=event.seq,
                reason_code="EVENT_ID_PAYLOAD_CONFLICT",
                detail=detail,
                existing_digest=existing_by_id["canonical_digest"],
                incoming_digest=event.canonical_digest,
                incoming_raw_json=event.raw_json,
            )
            return EventInsertStatus.CONFLICT_EVENT_ID, "EVENT_ID_PAYLOAD_CONFLICT"

        existing_by_seq = conn.execute(
            """
            SELECT event_id, canonical_digest
            FROM events
            WHERE producer_id = ? AND run_id = ? AND seq = ?
            """,
            (event.producer_id, event.run_id, event.seq),
        ).fetchone()

        if existing_by_seq is not None:
            detail = (
                f"Sequence conflict for (producer_id={event.producer_id!r}, "
                f"run_id={event.run_id!r}, seq={event.seq}): existing "
                f"event_id={existing_by_seq['event_id']!r} vs incoming event_id={event.event_id!r}"
            )
            self._insert_quarantine(
                conn,
                producer_id=event.producer_id,
                run_id=event.run_id,
                event_id=event.event_id,
                seq=event.seq,
                reason_code="RUN_SEQ_CONFLICT",
                detail=detail,
                existing_digest=existing_by_seq["canonical_digest"],
                incoming_digest=event.canonical_digest,
                incoming_raw_json=event.raw_json,
            )
            return EventInsertStatus.CONFLICT_SEQ, "RUN_SEQ_CONFLICT"

        conn.execute(
            """
            INSERT INTO events (
                producer_id, event_id, run_id, trace_id, span_id, parent_span_id,
                session_id, seq, event_type, occurred_at, schema_version,
                canonical_digest, payload_json, raw_json, ingested_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event.producer_id,
                event.event_id,
                event.run_id,
                event.trace_id,
                event.span_id,
                event.parent_span_id,
                event.session_id,
                event.seq,
                event.event_type,
                event.occurred_at,
                event.schema_version,
                event.canonical_digest,
                json.dumps(event.payload, sort_keys=True, ensure_ascii=False),
                event.raw_json,
                utc_now_iso(),
            ),
        )
        return EventInsertStatus.INSERTED, None

    def _insert_quarantine(
        self,
        conn: sqlite3.Connection,
        *,
        producer_id: str,
        run_id: str | None,
        event_id: str | None,
        seq: int | None,
        reason_code: str,
        detail: str,
        existing_digest: str | None = None,
        incoming_digest: str | None = None,
        incoming_raw_json: str | None = None,
    ) -> str:
        qid = f"q_{uuid.uuid4().hex[:16]}"
        conn.execute(
            """
            INSERT INTO ingest_quarantine (
                quarantine_id, producer_id, run_id, event_id, seq,
                reason_code, detail, existing_digest, incoming_digest,
                incoming_raw_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                qid,
                producer_id,
                run_id,
                event_id,
                seq,
                reason_code,
                detail,
                existing_digest,
                incoming_digest,
                incoming_raw_json,
                utc_now_iso(),
            ),
        )
        return qid

    def record_quarantine_entry(
        self,
        *,
        producer_id: str,
        run_id: str | None,
        event_id: str | None,
        seq: int | None,
        reason_code: str,
        detail: str,
        existing_digest: str | None = None,
        incoming_digest: str | None = None,
        incoming_raw_json: str | None = None,
    ) -> str:
        with self.transaction() as conn:
            return self._insert_quarantine(
                conn,
                producer_id=producer_id,
                run_id=run_id,
                event_id=event_id,
                seq=seq,
                reason_code=reason_code,
                detail=detail,
                existing_digest=existing_digest,
                incoming_digest=incoming_digest,
                incoming_raw_json=incoming_raw_json,
            )

    def record_run(
        self,
        conn: sqlite3.Connection,
        *,
        producer_id: str,
        run_id: str,
        experiment_id: str,
        case_id: str | None,
        case_revision: str | None,
        repetition: int,
        request_id: str | None,
        session_id: str | None,
        parent_run_id: str | None,
        trace_id: str | None,
        snapshot_ref: str | None,
        execution_mode: str | None,
        execution_status: str | None,
        answer_outcome: str | None,
        telemetry_status: str | None,
        ingest_status: IngestStatus,
        scoreable: bool,
        privacy_passed: bool,
        bundle_digest: str | None,
        manifest_json: str | None,
        result_json: str | None,
        diagnostics: list[IngestDiagnostic],
        source_bundle_path: str | None,
        event_count: int,
        final_seq: int | None,
        duration_ms: int | None,
        tokens_in: int | None,
        tokens_out: int | None,
        cost_cents: int | None,
        currency: str | None,
    ) -> str:
        """Record a run idempotently; never silently overwrite an existing different run."""
        existing = conn.execute(
            "SELECT bundle_digest, ingest_status FROM runs WHERE producer_id = ? AND run_id = ?",
            (producer_id, run_id),
        ).fetchone()
        diag_str = json.dumps([d.model_dump() for d in diagnostics], ensure_ascii=False)

        if existing is not None:
            if (
                existing["bundle_digest"] is not None
                and bundle_digest is not None
                and existing["bundle_digest"] != bundle_digest
            ):
                self._insert_quarantine(
                    conn,
                    producer_id=producer_id,
                    run_id=run_id,
                    event_id=None,
                    seq=None,
                    reason_code="RUN_BUNDLE_DIGEST_CONFLICT",
                    detail=(
                        f"Re-ingested run ({producer_id}, {run_id}) has conflicting bundle digest: "
                        f"existing={existing['bundle_digest']} vs incoming={bundle_digest}"
                    ),
                    existing_digest=existing["bundle_digest"],
                    incoming_digest=bundle_digest,
                )
                return "conflict"
            return "deduplicated"

        conn.execute(
            """
            INSERT INTO runs (
                producer_id, run_id, experiment_id, case_id, case_revision, repetition,
                request_id, session_id, parent_run_id, trace_id, snapshot_ref,
                execution_mode, execution_status, answer_outcome, telemetry_status,
                ingest_status, scoreable, privacy_passed, bundle_digest, manifest_json,
                result_json, diagnostics_json, source_bundle_path, event_count,
                final_seq, duration_ms, tokens_in, tokens_out, cost_cents, currency,
                ingested_at
            ) VALUES (
                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
            )
            """,
            (
                producer_id,
                run_id,
                experiment_id,
                case_id,
                case_revision,
                repetition,
                request_id,
                session_id,
                parent_run_id,
                trace_id,
                snapshot_ref,
                execution_mode,
                execution_status,
                answer_outcome,
                telemetry_status,
                ingest_status.value,
                1 if scoreable else 0,
                1 if privacy_passed else 0,
                bundle_digest,
                manifest_json,
                result_json,
                diag_str,
                source_bundle_path,
                event_count,
                final_seq,
                duration_ms,
                tokens_in,
                tokens_out,
                cost_cents,
                currency,
                utc_now_iso(),
            ),
        )
        return "inserted"

    def record_ingest_batch(
        self,
        conn: sqlite3.Connection,
        *,
        experiment_id: str,
        producer_id: str | None,
        run_id: str | None,
        bundle_path: str,
        ingest_status: IngestStatus,
        inserted_events: int,
        deduplicated_events: int,
        quarantined_events: int,
        diagnostics: list[IngestDiagnostic],
    ) -> str:
        batch_id = f"batch_{uuid.uuid4().hex[:16]}"
        conn.execute(
            """
            INSERT INTO ingest_batches (
                batch_id, experiment_id, producer_id, run_id, bundle_path,
                ingest_status, inserted_events, deduplicated_events, quarantined_events,
                diagnostics_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                batch_id,
                experiment_id,
                producer_id,
                run_id,
                bundle_path,
                ingest_status.value,
                inserted_events,
                deduplicated_events,
                quarantined_events,
                json.dumps([d.model_dump() for d in diagnostics], ensure_ascii=False),
                utc_now_iso(),
            ),
        )
        return batch_id

    # -----------------------------------------------------------------------
    # Append-Only Scores & Comparisons
    # -----------------------------------------------------------------------

    def append_score(self, report: RunScoreReport) -> None:
        """Append a score record (never updates or deletes prior scoring runs)."""
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO scores (
                    score_id, scoring_run_id, scoring_mode, scorer_version,
                    experiment_id, producer_id, run_id, case_id, case_revision,
                    category, family, overall_status, release_blocked,
                    result_status, evidence_status, trajectory_status, behavior_status,
                    reason_codes_json, report_json, scored_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    report.score_id,
                    report.scoring_run_id,
                    report.scoring_mode.value,
                    report.scorer_version,
                    report.experiment_id,
                    report.producer_id,
                    report.run_id,
                    report.case_id,
                    report.case_revision,
                    report.category,
                    report.family,
                    report.overall_status.value,
                    1 if report.release_blocked else 0,
                    report.result_dim.status.value,
                    report.evidence_dim.status.value,
                    report.trajectory_dim.status.value,
                    report.behavior_dim.status.value,
                    json.dumps(report.reason_codes, ensure_ascii=False),
                    report.model_dump_json(),
                    report.scored_at,
                ),
            )

    def append_comparison(self, comparison: ComparisonReport) -> None:
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO comparisons (
                    comparison_id, baseline_experiment_id, candidate_experiment_id,
                    gate_verdict, exit_code, report_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    comparison.comparison_id,
                    comparison.baseline_experiment_id,
                    comparison.candidate_experiment_id,
                    comparison.gate_verdict.value,
                    comparison.exit_code,
                    comparison.model_dump_json(),
                    comparison.created_at,
                ),
            )

    # -----------------------------------------------------------------------
    # Query Methods
    # -----------------------------------------------------------------------

    def get_run(self, run_id: str, producer_id: str | None = None) -> dict[str, Any] | None:
        with self.transaction() as conn:
            if producer_id is not None:
                row = conn.execute(
                    "SELECT * FROM runs WHERE producer_id = ? AND run_id = ?",
                    (producer_id, run_id),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM runs WHERE run_id = ? ORDER BY ingested_at DESC LIMIT 1",
                    (run_id,),
                ).fetchone()
            return dict(row) if row is not None else None

    def list_runs(self, experiment_id: str | None = None) -> list[dict[str, Any]]:
        with self.transaction() as conn:
            if experiment_id is not None:
                rows = conn.execute(
                    "SELECT * FROM runs WHERE experiment_id = ? ORDER BY ingested_at ASC, run_id ASC",
                    (experiment_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM runs ORDER BY ingested_at ASC, run_id ASC"
                ).fetchall()
            return [dict(r) for r in rows]

    def get_events(self, run_id: str, producer_id: str | None = None) -> list[dict[str, Any]]:
        with self.transaction() as conn:
            if producer_id is not None:
                rows = conn.execute(
                    """
                    SELECT * FROM events
                    WHERE producer_id = ? AND run_id = ?
                    ORDER BY seq ASC
                    """,
                    (producer_id, run_id),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM events
                    WHERE run_id = ?
                    ORDER BY seq ASC
                    """,
                    (run_id,),
                ).fetchall()
            return [dict(r) for r in rows]

    def list_quarantine(self, run_id: str | None = None) -> list[dict[str, Any]]:
        with self.transaction() as conn:
            if run_id is not None:
                rows = conn.execute(
                    "SELECT * FROM ingest_quarantine WHERE run_id = ? ORDER BY created_at ASC",
                    (run_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM ingest_quarantine ORDER BY created_at ASC"
                ).fetchall()
            return [dict(r) for r in rows]

    def list_scores(
        self,
        *,
        experiment_id: str | None = None,
        run_id: str | None = None,
        latest_per_run: bool = False,
    ) -> list[RunScoreReport]:
        clauses: list[str] = []
        params: list[Any] = []
        if experiment_id is not None:
            clauses.append("experiment_id = ?")
            params.append(experiment_id)
        if run_id is not None:
            clauses.append("run_id = ?")
            params.append(run_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self.transaction() as conn:
            rows = conn.execute(
                f"SELECT report_json, producer_id, run_id FROM scores {where} ORDER BY scored_at ASC, score_id ASC",
                params,
            ).fetchall()

        reports = [RunScoreReport.model_validate_json(r["report_json"]) for r in rows]
        if not latest_per_run:
            return reports

        latest: dict[tuple[str, str], RunScoreReport] = {}
        for rep in reports:
            latest[(rep.producer_id, rep.run_id)] = rep
        return list(latest.values())

    def count_all_events(self) -> int:
        with self.transaction() as conn:
            row = conn.execute("SELECT COUNT(*) AS cnt FROM events").fetchone()
            return int(row["cnt"]) if row is not None else 0

    def find_evidence_run_ids(self, evidence_id: str) -> list[str]:
        """Look up which run_ids in the ledger emitted a given evidence_id (detects cross-run reuse)."""
        with self.transaction() as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT run_id, payload_json FROM events
                WHERE payload_json LIKE ?
                """,
                (f"%{evidence_id}%",),
            ).fetchall()
        matched: list[str] = []
        for row in rows:
            try:
                payload = json.loads(row["payload_json"])
            except json.JSONDecodeError:
                continue
            if _payload_defines_evidence_id(payload, evidence_id):
                matched.append(str(row["run_id"]))
        return sorted(set(matched))


def _payload_defines_evidence_id(payload: Any, target_id: str) -> bool:
    """Return True if a tool event payload defines an evidence item with evidence_id == target_id."""
    if not isinstance(payload, dict):
        return False
    for key in ("evidence", "evidence_refs", "evidences"):
        items = payload.get(key)
        if isinstance(items, dict) and items.get("evidence_id") == target_id:
            return True
        if isinstance(items, list):
            for item in items:
                if isinstance(item, dict) and item.get("evidence_id") == target_id:
                    return True
    return False
