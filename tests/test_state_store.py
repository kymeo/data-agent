"""Tests for RunStateStore checkpoint resume guards and stale-lease rejection."""

from __future__ import annotations

from pathlib import Path
import pytest

from data_agent.state_store import LeaseConflictError, ResumeIncompatibleError, RunStateStore


def test_same_run_resume_validates_snapshot_policy_seq_and_rejects_stale_lease(tmp_path: Path) -> None:
    store = RunStateStore(tmp_path / "state.sqlite")
    epoch1 = store.create_run(
        run_id="run-01",
        session_id="sess-01",
        trace_id="1234567890abcdef1234567890abcdef",
        request_id="req-01",
        snapshot_sha256="a" * 64,
        policy_version="1",
        metric_version="1",
    )
    store.commit_step(
        run_id="run-01",
        lease_epoch=epoch1,
        step_id="st01",
        tool_call_id="tc01",
        tool_name="query_metric",
        committed_seq=5,
        result_summary={"net_cents": 14500},
    )

    # Snapshot mismatch MUST forbid same-Run resume
    with pytest.raises(ResumeIncompatibleError, match="snapshot_sha256_mismatch"):
        store.acquire_resume_lease(
            run_id="run-01",
            snapshot_sha256="b" * 64,
            policy_version="1",
            metric_version="1",
            expected_last_seq=5,
        )

    # Seq mismatch MUST forbid same-Run resume
    with pytest.raises(ResumeIncompatibleError, match="checkpoint_seq_mismatch"):
        store.acquire_resume_lease(
            run_id="run-01",
            snapshot_sha256="a" * 64,
            policy_version="1",
            metric_version="1",
            expected_last_seq=4,
        )

    # Valid resume bumps lease_epoch and returns committed steps
    cp, epoch2 = store.acquire_resume_lease(
        run_id="run-01",
        snapshot_sha256="a" * 64,
        policy_version="1",
        metric_version="1",
        expected_last_seq=5,
    )
    assert epoch2 == 2
    assert cp.last_committed_seq == 5
    assert "st01" in cp.completed_steps

    # Old worker with stale epoch1 is rejected!
    with pytest.raises(LeaseConflictError):
        store.commit_step(
            run_id="run-01",
            lease_epoch=epoch1,
            step_id="st02",
            tool_call_id="tc02",
            tool_name="reconcile_totals",
            committed_seq=7,
            result_summary={"reconciled": True},
        )

    # New worker with epoch2 commits and finishes cleanly
    store.finish_run(
        run_id="run-01",
        lease_epoch=epoch2,
        execution_status="completed",
        answer_outcome="answered",
        last_committed_seq=8,
    )

    # Terminal run cannot be resumed
    with pytest.raises(ResumeIncompatibleError, match="run_already_terminal"):
        store.acquire_resume_lease(
            run_id="run-01",
            snapshot_sha256="a" * 64,
            policy_version="1",
            metric_version="1",
        )
