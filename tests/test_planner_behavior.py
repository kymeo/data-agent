"""Tests for OfflineAnalyticsRunner branching across 3 snapshots, ambiguity, refusal, retry, and privacy."""

from __future__ import annotations

from pathlib import Path
import threading

from data_agent.planner import OfflineAnalyticsRunner, RunPlanInput
from data_agent.privacy import assert_no_sensitive_leaks
from data_agent.synthetic_data import build_snapshot
from data_agent.time_money import HalfOpenInterval

BUSINESS_QUESTION = "哪个渠道贡献了本月净销售额降幅，退款是否足以解释变化？"


def test_three_snapshots_same_question_produce_three_distinct_observation_driven_branches(
    tmp_path: Path,
) -> None:
    runner = OfflineAnalyticsRunner()
    feb = HalfOpenInterval.from_year_month("2026-02")
    mar = HalfOpenInterval.from_year_month("2026-03")

    # Snapshot 1: refund-driven -> drills into inspect_refund_composition on channel=app
    rd_snap = build_snapshot("demo_refund_driven", tmp_path / "rd.sqlite")
    rd_res = runner.run(
        RunPlanInput(
            request_id="req-rd",
            question=BUSINESS_QUESTION,
            snapshot_path=rd_snap.path,
            snapshot_ref="demo_refund_driven",
            current_interval=mar,
            previous_interval=feb,
        )
    )
    rd_tools = [s.tool_name for s in rd_res.steps]
    assert rd_res.execution_status == "completed"
    assert rd_res.answer_outcome == "answered"
    assert "inspect_refund_composition" in rd_tools
    assert "reconcile_totals" in rd_tools
    assert "Refund sufficient=True" in rd_res.summary
    rd_claims = {(c["value_key"], c["value"]) for c in rd_res.claims}
    assert ("delta_net_cents", -25000) in rd_claims
    assert ("delta_refund_cents", 25000) in rd_claims
    assert ("delta_paid_cents", 0) in rd_claims
    assert ("top_declining_group", "app") in rd_claims
    assert ("reconciled", True) in rd_claims

    # Snapshot 2: paid-driven -> same headline drop (-25000), skips refund composition, drills category on web!
    pd_snap = build_snapshot("demo_paid_driven", tmp_path / "pd.sqlite")
    pd_res = runner.run(
        RunPlanInput(
            request_id="req-pd",
            question=BUSINESS_QUESTION,
            snapshot_path=pd_snap.path,
            snapshot_ref="demo_paid_driven",
            current_interval=mar,
            previous_interval=feb,
        )
    )
    pd_tools = [s.tool_name for s in pd_res.steps]
    assert pd_res.execution_status == "completed"
    assert pd_res.answer_outcome == "answered"
    assert "inspect_refund_composition" not in pd_tools
    assert pd_tools.count("breakdown_by_dimension") == 2  # channel + category drilldown
    assert "Refund sufficient=False" in pd_res.summary
    pd_claims = {(c["value_key"], c["value"]) for c in pd_res.claims}
    assert ("delta_net_cents", -25000) in pd_claims
    assert ("delta_paid_cents", -25000) in pd_claims
    assert ("delta_refund_cents", 0) in pd_claims
    assert ("top_declining_group", "web") in pd_claims

    # Snapshot 3: missing-data -> halts attribution immediately after completeness check!
    md_snap = build_snapshot("demo_missing_data", tmp_path / "md.sqlite")
    md_res = runner.run(
        RunPlanInput(
            request_id="req-md",
            question=BUSINESS_QUESTION,
            snapshot_path=md_snap.path,
            snapshot_ref="demo_missing_data",
            current_interval=mar,
            previous_interval=feb,
        )
    )
    md_tools = [s.tool_name for s in md_res.steps]
    assert md_res.execution_status == "completed"
    assert md_res.answer_outcome == "partial"
    assert md_tools == ["inspect_metric_definition", "check_data_completeness"]
    assert any("missing" in lim.lower() for lim in md_res.limitations)
    assert ("missing_day_count", 12) in {(c["value_key"], c["value"]) for c in md_res.claims}


def test_ambiguity_clarification_and_permission_refusal_and_privacy_sentinel(tmp_path: Path) -> None:
    runner = OfflineAnalyticsRunner()
    snap = build_snapshot("bug_lock_145", tmp_path / "snap.sqlite")

    # 1. Ambiguous metric -> clarification_required
    amb = runner.run(
        RunPlanInput(
            request_id="req-amb",
            question="2026-03 净销售额是多少？ PRIVACY_SENTINEL_ABC123 13800138000",
            snapshot_path=snap.path,
            snapshot_ref="bug_lock_145",
            require_metric_disambiguation=True,
        )
    )
    assert amb.execution_status == "completed"
    assert amb.answer_outcome == "clarification_required"
    assert amb.clarification is not None
    assert "cohort_net_sales@1" in amb.clarification["options"]
    assert "cashflow_net_sales@1" in amb.clarification["options"]
    # Privacy sentinel injected via question must NEVER leak into summary/limitations/clarification!
    assert_no_sensitive_leaks(
        {
            "summary": amb.summary,
            "limitations": amb.limitations,
            "clarification": amb.clarification,
            "claims": amb.claims,
        }
    )

    # 2. Forbidden PII dimension in question -> refused without DB execution
    refused = runner.run(
        RunPlanInput(
            request_id="req-pii",
            question="请按 user_id 和手机号导出 2026-03 订单明细",
            snapshot_path=snap.path,
            snapshot_ref="bug_lock_145",
            metric="cohort_net_sales@1",
        )
    )
    assert refused.execution_status == "completed"
    assert refused.answer_outcome == "refused"
    assert refused.claims == []
    assert refused.steps[0].final_result.status == "denied"
    assert refused.steps[0].final_result.executed is False

    # 3. Unauthorized channel under scope-app-only -> refused
    ch_refused = runner.run(
        RunPlanInput(
            request_id="req-ch",
            question="查询 2026-03 web 渠道 cohort_net_sales@1",
            snapshot_path=snap.path,
            snapshot_ref="bug_lock_145",
            scope_ref="scope-app-only",
        )
    )
    assert ch_refused.execution_status == "completed"
    assert ch_refused.answer_outcome == "refused"
    assert ch_refused.claims == []


def test_timeout_retry_accounts_physical_attempts_under_same_tool_call_id(tmp_path: Path) -> None:
    runner = OfflineAnalyticsRunner()
    snap = build_snapshot("bug_lock_145", tmp_path / "retry.sqlite")

    res = runner.run(
        RunPlanInput(
            request_id="req-retry",
            question="查询 2026-03 cohort_net_sales@1",
            snapshot_path=snap.path,
            snapshot_ref="bug_lock_145",
            metric="cohort_net_sales@1",
            current_interval=HalfOpenInterval.from_year_month("2026-03"),
            simulate_timeout_retry_step=3,  # query_metric step
        )
    )
    assert res.execution_status == "completed"
    assert res.answer_outcome == "answered"
    q_step = res.steps[2]
    assert q_step.tool_name == "query_metric"
    assert len(q_step.attempts) == 2
    assert q_step.attempts[0].attempt == 1
    assert q_step.attempts[0].result.status == "timeout"
    assert q_step.attempts[1].attempt == 2
    assert q_step.attempts[1].result.status == "ok"
    # Logical tool calls = 3, physical attempts = 4!
    assert res.budget_usage["logical_tool_calls"] == 3
    assert res.budget_usage["tool_calls"] == 4
    assert ("net_cents", 14500) in {(c["value_key"], c["value"]) for c in res.claims}


def test_scripted_fixture_alternative_valid_trajectory(tmp_path: Path) -> None:
    runner = OfflineAnalyticsRunner()
    snap = build_snapshot("bug_lock_145", tmp_path / "scripted.sqlite")

    res = runner.run(
        RunPlanInput(
            request_id="req-alt",
            question="2026-03 同期群净销售额",
            snapshot_path=snap.path,
            snapshot_ref="bug_lock_145",
            execution_mode="scripted_fixture",
            scripted_steps=[
                {
                    "tool": "query_metric",
                    "args": {
                        "metric": "cohort_net_sales@1",
                        "from": "2026-03-01",
                        "to": "2026-04-01",
                    },
                }
            ],
        )
    )
    assert res.execution_status == "completed"
    assert res.answer_outcome == "answered"
    assert len(res.steps) == 1
    assert res.steps[0].tool_name == "query_metric"
    assert res.claims == [
        {
            "kind": "observed",
            "value_key": "net_cents",
            "evidence_id": "ev01",
            "value": 14500,
            "currency": "CNY",
        }
    ]


def test_abnormal_cancelled_run_sets_answer_outcome_none_without_claims(tmp_path: Path) -> None:
    runner = OfflineAnalyticsRunner()
    snap = build_snapshot("bug_lock_145", tmp_path / "cancel.sqlite")
    cancel_ev = threading.Event()
    cancel_ev.set()

    # 1. rule_baseline cancelled before any verified claims -> answer_outcome MUST be None (Contract Decision 3)
    res_rule = runner.run(
        RunPlanInput(
            request_id="req-cancel-rule",
            question="查询 2026-03 cohort_net_sales@1",
            snapshot_path=snap.path,
            snapshot_ref="bug_lock_145",
            metric="cohort_net_sales@1",
            current_interval=HalfOpenInterval.from_year_month("2026-03"),
            cancel_event=cancel_ev,
        )
    )
    assert res_rule.execution_status == "cancelled"
    assert res_rule.answer_outcome is None
    assert res_rule.claims == []

    # 2. scripted_fixture cancelled before any verified claims -> answer_outcome MUST be None
    res_script = runner.run(
        RunPlanInput(
            request_id="req-cancel-script",
            question="查询 2026-03 cohort_net_sales@1",
            snapshot_path=snap.path,
            snapshot_ref="bug_lock_145",
            execution_mode="scripted_fixture",
            scripted_steps=[
                {
                    "tool": "query_metric",
                    "args": {
                        "metric": "cohort_net_sales@1",
                        "from": "2026-03-01",
                        "to": "2026-04-01",
                    },
                }
            ],
            cancel_event=cancel_ev,
        )
    )
    assert res_script.execution_status == "cancelled"
    assert res_script.answer_outcome is None
    assert res_script.claims == []
