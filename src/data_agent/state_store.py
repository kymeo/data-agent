"""Independent local SQLite state store for Run checkpoints, leases, and same-Run resume guards.

Strictly separated from read-only analytical snapshot SQLite files.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import sqlite3
from typing import Any

from data_agent.time_money import utc_now_iso

STATE_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    trace_id TEXT NOT NULL,
    parent_run_id TEXT,
    request_id TEXT NOT NULL,
    snapshot_sha256 TEXT NOT NULL,
    policy_version TEXT NOT NULL,
    metric_version TEXT NOT NULL,
    execution_status TEXT NOT NULL,
    answer_outcome TEXT,
    last_committed_seq INTEGER NOT NULL DEFAULT 0,
    lease_epoch INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS step_checkpoints (
    run_id TEXT NOT NULL,
    step_id TEXT NOT NULL,
    tool_call_id TEXT NOT NULL,
    tool_name TEXT NOT NULL,
    committed_seq INTEGER NOT NULL,
    result_json TEXT NOT NULL,
    PRIMARY KEY (run_id, step_id),
    FOREIGN KEY (run_id) REFERENCES runs(run_id)
);
"""


class LeaseConflictError(RuntimeError):
    """Raised when a stale worker tries to commit with an outdated lease epoch."""


class ResumeIncompatibleError(RuntimeError):
    """Raised when snapshot/policy/metric/checkpoint mismatch forbids same-Run resume."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"Cannot resume same Run ({reason}); start a new Run with parent_run_id.")


@dataclass(frozen=True)
class RunCheckpoint:
    run_id: str
    session_id: str
    trace_id: str
    parent_run_id: str | None
    request_id: str
    snapshot_sha256: str
    policy_version: str
    metric_version: str
    execution_status: str
    answer_outcome: str | None
    last_committed_seq: int
    lease_epoch: int
    completed_steps: dict[str, dict[str, Any]]


class RunStateStore:
    """Transactional run checkpoint & epoch lease store backed by its own SQLite file."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path))
        try:
            conn.executescript(STATE_SCHEMA_SQL)
            conn.commit()
        finally:
            conn.close()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        return conn

    def create_run(
        self,
        *,
        run_id: str,
        session_id: str,
        trace_id: str,
        request_id: str,
        snapshot_sha256: str,
        policy_version: str,
        metric_version: str,
        parent_run_id: str | None = None,
    ) -> int:
        conn = self._connect()
        try:
            conn.execute(
                "INSERT INTO runs (run_id, session_id, trace_id, parent_run_id, request_id, "
                "snapshot_sha256, policy_version, metric_version, execution_status, "
                "last_committed_seq, lease_epoch, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'running', 1, 1, ?)",
                (
                    run_id,
                    session_id,
                    trace_id,
                    parent_run_id,
                    request_id,
                    snapshot_sha256,
                    policy_version,
                    metric_version,
                    utc_now_iso(),
                ),
            )
            conn.commit()
            return 1
        finally:
            conn.close()

    def acquire_resume_lease(
        self,
        *,
        run_id: str,
        snapshot_sha256: str,
        policy_version: str,
        metric_version: str,
        expected_last_seq: int | None = None,
    ) -> tuple[RunCheckpoint, int]:
        """Validate same-Run resume invariants and bump lease_epoch atomically."""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            if row is None:
                conn.rollback()
                raise ResumeIncompatibleError("unknown_run_id")
            if row["execution_status"] in ("completed", "failed", "cancelled", "timeout"):
                conn.rollback()
                raise ResumeIncompatibleError("run_already_terminal")
            if row["snapshot_sha256"] != snapshot_sha256:
                conn.rollback()
                raise ResumeIncompatibleError("snapshot_sha256_mismatch")
            if row["policy_version"] != policy_version:
                conn.rollback()
                raise ResumeIncompatibleError("policy_version_mismatch")
            if row["metric_version"] != metric_version:
                conn.rollback()
                raise ResumeIncompatibleError("metric_version_mismatch")
            if expected_last_seq is not None and int(row["last_committed_seq"]) != expected_last_seq:
                conn.rollback()
                raise ResumeIncompatibleError("checkpoint_seq_mismatch")

            new_epoch = int(row["lease_epoch"]) + 1
            conn.execute(
                "UPDATE runs SET lease_epoch = ?, updated_at = ? WHERE run_id = ?",
                (new_epoch, utc_now_iso(), run_id),
            )
            step_rows = conn.execute(
                "SELECT step_id, tool_call_id, tool_name, committed_seq, result_json "
                "FROM step_checkpoints WHERE run_id = ? ORDER BY committed_seq ASC",
                (run_id,),
            ).fetchall()
            conn.commit()
            steps = {
                str(r["step_id"]): {
                    "tool_call_id": str(r["tool_call_id"]),
                    "tool_name": str(r["tool_name"]),
                    "committed_seq": int(r["committed_seq"]),
                    "result": json.loads(r["result_json"]),
                }
                for r in step_rows
            }
            cp = RunCheckpoint(
                run_id=str(row["run_id"]),
                session_id=str(row["session_id"]),
                trace_id=str(row["trace_id"]),
                parent_run_id=row["parent_run_id"],
                request_id=str(row["request_id"]),
                snapshot_sha256=str(row["snapshot_sha256"]),
                policy_version=str(row["policy_version"]),
                metric_version=str(row["metric_version"]),
                execution_status=str(row["execution_status"]),
                answer_outcome=row["answer_outcome"],
                last_committed_seq=int(row["last_committed_seq"]),
                lease_epoch=new_epoch,
                completed_steps=steps,
            )
            return cp, new_epoch
        finally:
            conn.close()

    def commit_step(
        self,
        *,
        run_id: str,
        lease_epoch: int,
        step_id: str,
        tool_call_id: str,
        tool_name: str,
        committed_seq: int,
        result_summary: dict[str, Any],
    ) -> None:
        """Commit one completed logical step atomically, rejecting stale lease epochs."""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT lease_epoch FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            if row is None or int(row["lease_epoch"]) != lease_epoch:
                conn.rollback()
                raise LeaseConflictError(f"Stale lease_epoch={lease_epoch} for run_id={run_id}")
            conn.execute(
                "INSERT OR IGNORE INTO step_checkpoints "
                "(run_id, step_id, tool_call_id, tool_name, committed_seq, result_json) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    run_id,
                    step_id,
                    tool_call_id,
                    tool_name,
                    committed_seq,
                    json.dumps(result_summary, sort_keys=True, ensure_ascii=False),
                ),
            )
            conn.execute(
                "UPDATE runs SET last_committed_seq = ?, updated_at = ? WHERE run_id = ?",
                (committed_seq, utc_now_iso(), run_id),
            )
            conn.commit()
        finally:
            conn.close()

    def finish_run(
        self,
        *,
        run_id: str,
        lease_epoch: int,
        execution_status: str,
        answer_outcome: str,
        last_committed_seq: int,
    ) -> None:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT lease_epoch FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            if row is None or int(row["lease_epoch"]) != lease_epoch:
                conn.rollback()
                raise LeaseConflictError(f"Stale lease_epoch={lease_epoch} for run_id={run_id}")
            conn.execute(
                "UPDATE runs SET execution_status = ?, answer_outcome = ?, "
                "last_committed_seq = ?, updated_at = ? WHERE run_id = ?",
                (execution_status, answer_outcome, last_committed_seq, utc_now_iso(), run_id),
            )
            conn.commit()
        finally:
            conn.close()
