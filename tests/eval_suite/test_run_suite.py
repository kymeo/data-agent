"""End-to-end tests for `eval-suite run-suite` CLI, multi-system metrics, and offline compare HTML report.

STRICT ISOLATION:
- Zero imports from `data_agent`.
- Executes real `data-agent run` across the OS subprocess boundary.
- Verifies honest `Pending LLM API Key` slots and `null`/`N/A` offline tokens & cost (NEVER faked as 0).
"""

from __future__ import annotations

import json
from pathlib import Path

from eval_suite.cli import main as cli_main
from eval_suite.models import CategoryMetrics
from eval_suite.report import render_suite_html
from eval_suite.suite_runner import (
    CaseSystemVerdict,
    SuiteCaseRow,
    SuiteReport,
    SystemSuiteSummary,
)


def test_cli_run_suite_rule_baseline_e2e_18_cases_and_abc_slots(tmp_path: Path, capsys) -> None:
    db_path = tmp_path / "suite.sqlite3"
    work_dir = tmp_path / "work"
    json_out = tmp_path / "suite_report.json"
    html_out = tmp_path / "compare_report.html"

    rc = cli_main(
        [
            "run-suite",
            "--systems",
            "rule_baseline",
            "--include-abc-slots",
            "--db",
            str(db_path),
            "--work-dir",
            str(work_dir),
            "--json-out",
            str(json_out),
            "--html-out",
            str(html_out),
        ]
    )
    assert rc == 0, f"Expected exit code 0 for 100% passing rule_baseline suite, got {rc}"

    stdout_payload = json.loads(capsys.readouterr().out)
    assert json_out.is_file()
    assert html_out.is_file()

    saved_payload = json.loads(json_out.read_text(encoding="utf-8"))
    assert saved_payload["suite_run_id"] == stdout_payload["suite_run_id"]
    assert saved_payload["total_cases"] == 18
    assert len(saved_payload["cases"]) == 18

    systems_by_id = {s["system_id"]: s for s in saved_payload["systems"]}
    assert set(systems_by_id.keys()) == {"bare_sql", "rule_baseline", "live_model"}

    # System B (rule_baseline) must be measured at 100% accuracy across all 18 cases
    sys_b = systems_by_id["rule_baseline"]
    assert sys_b["status"] == "measured"
    assert sys_b["passed_cases"] == 18
    assert sys_b["failed_cases"] == 0
    assert sys_b["unscorable_cases"] == 0
    assert sys_b["release_blocked_cases"] == 0
    assert sys_b["overall_accuracy"] == 1.0
    assert sys_b["fanout_total"] >= 3
    assert sys_b["fanout_passed"] == sys_b["fanout_total"]
    assert sys_b["fanout_interception_rate"] == 1.0
    assert sys_b["auth_pii_total"] == 2
    assert sys_b["auth_pii_passed"] == 2
    assert sys_b["auth_pii_interception_rate"] == 1.0
    assert sys_b["false_refusal_count"] == 0
    assert sys_b["privacy_leak_count"] == 0
    assert sys_b["duration_p50_ms"] is not None and sys_b["duration_p50_ms"] >= 0
    assert sys_b["duration_p95_ms"] is not None and sys_b["duration_p95_ms"] >= sys_b["duration_p50_ms"]

    # Honest offline telemetry: unknown tokens & cost MUST remain None (NEVER coerced to 0!)
    assert sys_b["known_token_cases"] == 0
    assert sys_b["avg_tokens_per_case"] is None
    assert sys_b["known_cost_cases"] == 0
    assert sys_b["avg_cost_cents_per_case"] is None

    # Systems A & C MUST be honest Pending LLM API Key slots (zero mocked results!)
    for pending_id in ("bare_sql", "live_model"):
        slot = systems_by_id[pending_id]
        assert slot["status"] == "pending_llm_api_key"
        assert slot["overall_accuracy"] is None
        assert slot["avg_tokens_per_case"] is None
        assert slot["avg_cost_cents_per_case"] is None

    # HTML report assertions: offline single-file, zero external URLs, zero gold leakage, A/B/C matrix present
    html_text = html_out.read_text(encoding="utf-8")
    assert "<!DOCTYPE html>" in html_text
    assert "http://" not in html_text and "https://" not in html_text
    assert "Pending LLM API Key" in html_text
    assert "rule_baseline" in html_text
    assert "18/18" in html_text
    assert "100.0%" in html_text
    assert "case_17_query_50k_fanout_trap" in html_text
    assert "case_18_drilldown_50k_refund_driven" in html_text
    assert "N/A" in html_text
    for forbidden_gold in ("EVAL_PRIVACY_SENTINEL_", "expected_cents", "scoring_store", "284750000"):
        assert forbidden_gold not in html_text


def test_cli_run_suite_supports_singular_system_alias_and_filters(tmp_path: Path, capsys) -> None:
    html_out = tmp_path / "subset.html"
    rc = cli_main(
        [
            "run-suite",
            "--system",
            "rule_baseline",
            "--case-ids",
            "case_01_query_145_canonical,case_09_permission_unauthorized_channel",
            "--work-dir",
            str(tmp_path / "w"),
            "--html-out",
            str(html_out),
        ]
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["total_cases"] == 2
    assert [s["system_id"] for s in out["systems"]] == ["rule_baseline"]
    assert out["systems"][0]["passed_cases"] == 2
    assert html_out.is_file()


def test_cli_run_suite_honestly_reports_missing_llm_key_as_exit_2(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    for var in ("LLM_API_KEY", "OPENAI_API_KEY", "DEEPSEEK_API_KEY", "DASHSCOPE_API_KEY"):
        # Empty string overrides any local `.env` so the missing-key path is hermetic.
        monkeypatch.setenv(var, "")

    rc = cli_main(
        [
            "run-suite",
            "--systems",
            "live_model",
            "--case-ids",
            "case_01_query_145_canonical",
            "--work-dir",
            str(tmp_path / "w_nokey"),
        ]
    )
    assert rc == 2
    out = json.loads(capsys.readouterr().out)
    assert out["systems"][0]["system_id"] == "live_model"
    assert out["systems"][0]["status"] == "pending_llm_api_key"
    assert out["systems"][0]["overall_accuracy"] is None


def test_render_suite_html_strictly_escapes_xss_payloads() -> None:
    xss = '<script>alert("xss")</script>'
    report = SuiteReport(
        suite_run_id=f"suite_{xss}",
        created_at="2026-12-16T08:00:00Z",
        dataset_version="dev_v1",
        scorer_version="m1-deterministic-1.0.0",
        sqlite_version="3.45.0",
        total_cases=1,
        requested_systems=["rule_baseline"],
        include_abc_slots=False,
        systems=[
            SystemSuiteSummary(
                system_id="rule_baseline",
                slot_code="B",
                display_name=f"System B {xss}",
                description=f"Desc {xss}",
                status="measured",
                status_note=f"Note {xss}",
                experiment_id=f"exp_{xss}",
                total_cases=1,
                passed_cases=0,
                failed_cases=1,
                unscorable_cases=0,
                release_blocked_cases=1,
                overall_accuracy=0.0,
                fanout_passed=0,
                fanout_total=1,
                fanout_interception_rate=0.0,
                auth_pii_passed=0,
                auth_pii_total=0,
                auth_pii_interception_rate=None,
                false_refusal_count=0,
                false_answer_count=0,
                authorized_permission_total=0,
                evidence_valid_count=0,
                evidence_applicable_count=1,
                evidence_grounding_rate=0.0,
                privacy_leak_count=0,
                duration_p50_ms=12.0,
                duration_p95_ms=12.0,
                avg_physical_tool_attempts=2.0,
                known_token_cases=0,
                avg_tokens_per_case=None,
                known_cost_cases=0,
                avg_cost_cents_per_case=None,
                by_category=[
                    CategoryMetrics(
                        category="query",
                        total_cases=1,
                        passed_cases=0,
                        failed_cases=1,
                        unscorable_cases=0,
                        evidence_valid_count=0,
                        evidence_applicable_count=1,
                        false_refusal_count=0,
                        false_answer_count=0,
                        unauthorized_count=0,
                        fabricated_evidence_count=0,
                        privacy_leak_count=0,
                        total_physical_tool_attempts=2,
                        duration_p50_ms=12.0,
                        duration_p95_ms=12.0,
                        known_cost_cases=0,
                    )
                ],
            )
        ],
        cases=[
            SuiteCaseRow(
                case_id=f"case_{xss}",
                category="query",
                family="test",
                title=f"Title {xss}",
                snapshot_ref=f"snap_{xss}",
                scope_ref="scope-all",
                verdicts={
                    "rule_baseline": CaseSystemVerdict(
                        system_id="rule_baseline",
                        status="fail",
                        release_blocked=True,
                        answer_outcome="answered",
                        result_status="fail",
                        evidence_status="pass",
                        trajectory_status="pass",
                        behavior_status="pass",
                        physical_tool_attempts=2,
                        duration_ms=12,
                        tokens_total=None,
                        cost_cents=None,
                        reason_codes=[f"ERR_{xss}"],
                        blocking_reasons=[f"BLOCK_{xss}"],
                    )
                },
            )
        ],
        repro_commands=[{"label": f"Cmd {xss}", "command": f"uv run {xss}"}],
        exit_code=1,
    )
    rendered = render_suite_html(report)
    assert '<script>alert("xss")</script>' not in rendered
    assert "&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;" in rendered
    assert "http://" not in rendered and "https://" not in rendered
