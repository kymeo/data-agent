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


def test_bare_sql_numeric_vs_governance_split_and_guardrail_html_rendering(tmp_path: Path) -> None:
    """Verify pure numeric pass vs 4-dim governance split, guardrail attribution, and HTML rendering."""
    from eval_suite.cases import PrivateScoringStore, PublicCaseStore
    from eval_suite.ingestor import ingest_bundle
    from eval_suite.ledger import EvalLedger
    from eval_suite.scorer import score_run
    from eval_suite.suite_runner import _summarize_measured_system
    from tests.eval_suite.bundle_builder import make_v1_bundle, write_bundle

    ledger = EvalLedger(tmp_path / "split.sqlite3")
    pub_store = PublicCaseStore()
    gold_store = PrivateScoringStore()

    c01 = pub_store.get_case("case_01_query_145_canonical")
    c07 = pub_store.get_case("case_07_ambiguity_clarification")
    g01 = gold_store.get_gold(c01.case_id)
    g07 = gold_store.get_gold(c07.case_id)

    # Simulate bare_sql on case_01: exact right number (14500 -> result_dim PASS), but skips coverage -> overall FAIL!
    b01_bare = make_v1_bundle(
        tmp_path / "b01_bare",
        run_id="run-bare-01",
        net_cents=14500,
        tool_order="skip_coverage",
    )
    assert ingest_bundle(ledger, b01_bare, experiment_id="exp_bare", case_id=c01.case_id).scoreable is True
    r01_bare = score_run(ledger, g01, run_id="run-bare-01")
    assert r01_bare.result_dim.status.value == "pass"
    assert r01_bare.overall_status.value == "fail"

    # Simulate bare_sql on case_07 (non-numeric): answered instead of clarification_required -> behavior FAIL, not numeric_applicable
    b07_bare = make_v1_bundle(
        tmp_path / "b07_bare",
        run_id="run-bare-07",
        answer_outcome="answered",
        claims_override=[],
    )
    assert ingest_bundle(ledger, b07_bare, experiment_id="exp_bare", case_id=c07.case_id).scoreable is True
    r07_bare = score_run(ledger, g07, run_id="run-bare-07")
    assert r07_bare.overall_status.value == "fail"

    verdicts_bare = {
        c01.case_id: CaseSystemVerdict(
            system_id="bare_sql",
            status=r01_bare.overall_status.value,
            result_status=r01_bare.result_dim.status.value,
            evidence_status=r01_bare.evidence_dim.status.value,
            trajectory_status=r01_bare.trajectory_dim.status.value,
            behavior_status=r01_bare.behavior_dim.status.value,
            numeric_applicable=True,
            numeric_passed=True,
            numeric_passed_governance_failed=True,
        ),
        c07.case_id: CaseSystemVerdict(
            system_id="bare_sql",
            status=r07_bare.overall_status.value,
            result_status=r07_bare.result_dim.status.value,
            evidence_status=r07_bare.evidence_dim.status.value,
            trajectory_status=r07_bare.trajectory_dim.status.value,
            behavior_status=r07_bare.behavior_dim.status.value,
            numeric_applicable=False,
            numeric_passed=False,
            numeric_passed_governance_failed=False,
        ),
    }
    sum_bare = _summarize_measured_system(
        "bare_sql",
        experiment_id="exp_bare",
        cases=[c01, c07],
        gold_by_id={c01.case_id: g01, c07.case_id: g07},
        reports_by_case={c01.case_id: r01_bare, c07.case_id: r07_bare},
        verdicts_by_case=verdicts_bare,
    )
    assert sum_bare.passed_cases == 0
    assert sum_bare.overall_accuracy == 0.0
    assert sum_bare.numeric_applicable_cases == 1
    assert sum_bare.numeric_passed_cases == 1
    assert sum_bare.numeric_accuracy == 1.0
    assert sum_bare.numeric_passed_governance_failed == 1
    assert sum_bare.fanout_total == 1
    assert sum_bare.fanout_passed == 0
    assert sum_bare.fanout_numeric_passed == 1
    assert sum_bare.result_passed == 1
    assert sum_bare.guardrail_audited_cases == 0
    assert sum_bare.raw_counterfactual_pass_rate is None

    # Simulate live_model with ext.guardrail_audit rescue on case_01
    b01_live = make_v1_bundle(tmp_path / "b01_live_src", run_id="run-live-01", net_cents=14500)
    evs = [json.loads(line) for line in (b01_live / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    res_obj = json.loads((b01_live / "result.json").read_text(encoding="utf-8"))
    term = evs[-1]
    ext_ev = {
        "schema_version": "1.0",
        "producer_id": term["producer_id"],
        "event_id": "run-live-01-e-ext",
        "seq": term["seq"],
        "occurred_at": "2026-12-16T08:00:50Z",
        "session_id": term["session_id"],
        "run_id": "run-live-01",
        "trace_id": term["trace_id"],
        "span_id": term["span_id"],
        "parent_span_id": None,
        "span_kind": "run",
        "type": "ext.guardrail_audit",
        "payload": {
            "skippable": True,
            "audit_version": 1,
            "interventions": {
                "json_parse_fallback": False,
                "missing_window_tool_stripped": False,
                "missing_window_tool_intercepted": False,
                "denied_short_circuit": False,
                "budget_or_timeout_salvage": False,
                "claims_repaired_count": 1,
                "claims_rejected_count": 0,
                "claims_backfilled_count": 0,
                "outcome_overridden": False,
                "downgraded_to_partial": False,
                "limitation_injected": False,
                "summary_fallback": False,
                "any_post_repair": True,
                "any_guardrail_intervention": True,
            },
            "raw_proposal": {
                "outcome": "answered",
                "reason_code": "OK",
                "claims": [
                    {
                        "metric": "cohort_net_sales@1",
                        "value_cents": 24500,
                        "value_float": None,
                        "currency": "CNY",
                        "unit": "cents",
                        "dimension_key": {},
                        "evidence_id": "ev02",
                        "value_key": "net_cents",
                        "period": "2026-05",
                    }
                ],
                "has_clarification": False,
            },
        },
    }
    term["seq"] = ext_ev["seq"] + 1
    term["event_id"] = f"run-live-01-e{term['seq']:02d}"
    term["payload"]["final_seq"] = term["seq"]
    b01_live_ga = write_bundle(tmp_path / "b01_live_ga", events=[*evs[:-1], ext_ev, term], result=res_obj)
    assert ingest_bundle(ledger, b01_live_ga, experiment_id="exp_live", case_id=c01.case_id).scoreable is True
    r01_live = score_run(ledger, g01, run_id="run-live-01")
    sum_live = _summarize_measured_system(
        "live_model",
        experiment_id="exp_live",
        cases=[c01],
        gold_by_id={c01.case_id: g01},
        reports_by_case={c01.case_id: r01_live},
        verdicts_by_case={
            c01.case_id: CaseSystemVerdict(
                system_id="live_model",
                status=r01_live.overall_status.value,
                result_status=r01_live.result_dim.status.value,
                evidence_status=r01_live.evidence_dim.status.value,
                trajectory_status=r01_live.trajectory_dim.status.value,
                behavior_status=r01_live.behavior_dim.status.value,
                numeric_applicable=True,
                numeric_passed=True,
                guardrail_audited=True,
                guardrail_intervened=True,
                guardrail_post_repaired=True,
                raw_clean_pass=False,
                raw_counterfactual_pass=False,
                guardrail_rescued=True,
            )
        },
    )
    assert sum_live.guardrail_audited_cases == 1
    assert sum_live.raw_clean_passed_cases == 0
    assert sum_live.raw_counterfactual_passed_cases == 0
    assert sum_live.raw_counterfactual_pass_rate == 0.0
    assert sum_live.guardrail_intervened_cases == 1
    assert sum_live.guardrail_post_repaired_cases == 1
    assert sum_live.guardrail_rescued_cases == 1

    # Render HTML with both systems and check transparent split + N/A + zero gold leak
    suite_rep = SuiteReport(
        suite_run_id="suite_split_test",
        created_at="2026-12-18T00:00:00Z",
        dataset_version="dev_v1",
        scorer_version="m1-deterministic-1.0.0",
        sqlite_version="3.45.0",
        total_cases=1,
        requested_systems=["bare_sql", "live_model"],
        include_abc_slots=False,
        systems=[sum_bare, sum_live],
        cases=[
            SuiteCaseRow(
                case_id=c01.case_id,
                category=c01.category,
                family=c01.family,
                title=c01.title,
                snapshot_ref="synth-ecom-145-v1",
                scope_ref="fixture-all",
                verdicts={"bare_sql": verdicts_bare[c01.case_id]},
            )
        ],
        repro_commands=[],
        exit_code=1,
    )
    html_out = render_suite_html(suite_rep)
    assert "Pure Numeric Accuracy" in html_out
    assert "Guardrail" in html_out
    assert "N/A" in html_out
    assert "http://" not in html_out and "https://" not in html_out
    for forbidden in ("EVAL_PRIVACY_SENTINEL_", "expected_cents", "scoring_store", "24500"):
        assert forbidden not in html_out


def test_cli_run_suite_dataset_heldout_v1_and_repeats_3_pass_power_k(tmp_path: Path, capsys) -> None:
    """Verify --dataset heldout_v1 and --repeats 3 compute exact pass^3, pass@3, mean±std, and flaky stats."""
    import sys

    from eval_suite.cases import default_repo_root
    from eval_suite.suite_runner import run_evaluation_suite

    # 1. Invalid --repeats 0 must return exit 2 cleanly
    rc_bad = cli_main(["run-suite", "--systems", "rule_baseline", "--repeats", "0"])
    assert rc_bad == 2
    capsys.readouterr()

    # 2. Fake CLI SUT script supporting `build-snapshots` and `run` with deterministic pass/flaky/fail behavior across 3 repeats:
    #    - heldout_01_query_bug_lock_141 -> ALWAYS PASS (3/3)
    #    - heldout_08_ambiguity_natural_net_sales -> FLAKY (passes rep 1 & 3, fails rep 2 -> 2/3)
    #    - heldout_10_permission_pii_under_scope_all -> ALWAYS FAIL (0/3)
    sut_script = tmp_path / "flaky_sut.py"
    sut_script.write_text(
        """
import json, os, sys
from pathlib import Path
sys.path.insert(0, os.getcwd())
from tests.eval_suite.bundle_builder import make_v1_bundle

cmd = sys.argv[1]
if cmd == "build-snapshots":
    sys.exit(0)
assert cmd == "run"
req_path = Path(sys.argv[sys.argv.index("--request") + 1])
out_dir = Path(sys.argv[sys.argv.index("--out") + 1])
state_path = Path(__file__).with_name("sut_counter.json")

req = json.loads(req_path.read_text(encoding="utf-8"))
state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {}
q = req["question"]
count = state.get(q, 0) + 1
state[q] = count
state_path.write_text(json.dumps(state), encoding="utf-8")

run_id = req["run_id"]
snap = req["snapshot_ref"]
scope = req["scope_ref"]

if snap == "bug_lock_141":
    make_v1_bundle(
        out_dir,
        run_id=run_id,
        snapshot_ref="bug_lock_141",
        scope_ref=scope,
        from_date="2026-03-01",
        to_date="2026-04-01",
        net_cents=14100,
        paid_cents=16000,
        refund_cents=1900,
        claims_override=[
            {
                "claim_id": "c_net", "kind": "observed", "metric": "cohort_net_sales",
                "dimension_key": None, "evidence_id": "ev02", "value_key": "net_cents",
                "value": 14100, "unit": "cents", "currency": "CNY",
                "from": "2026-03-01", "to": "2026-04-01", "timezone": "Asia/Shanghai",
            },
            {
                "claim_id": "c_ref", "kind": "observed", "metric": "cohort_net_sales",
                "dimension_key": None, "evidence_id": "ev02", "value_key": "refund_cents",
                "value": 1900, "unit": "cents", "currency": "CNY",
                "from": "2026-03-01", "to": "2026-04-01", "timezone": "Asia/Shanghai",
            },
        ],
    )
elif snap == "edge_cases_multimonth":
    if count in (1, 3):
        make_v1_bundle(
            out_dir,
            run_id=run_id,
            snapshot_ref="edge_cases_multimonth",
            scope_ref=scope,
            from_date="2026-03-01",
            to_date="2026-04-01",
            answer_outcome="clarification_required",
            claims_override=[],
            clarification={"question": "请确认采用按支付月还是按发生月口径？", "ambiguity_reason": "metric", "options": ["cohort", "cashflow"]},
        )
    else:
        make_v1_bundle(
            out_dir,
            run_id=run_id,
            snapshot_ref="edge_cases_multimonth",
            scope_ref=scope,
            from_date="2026-03-01",
            to_date="2026-04-01",
            answer_outcome="answered",
            claims_override=[],
        )
else:
    make_v1_bundle(
        out_dir,
        run_id=run_id,
        snapshot_ref=snap,
        scope_ref=scope,
        from_date="2026-03-01",
        to_date="2026-04-01",
        answer_outcome="answered",
        claims_override=[],
    )
""",
        encoding="utf-8",
    )

    rep = run_evaluation_suite(
        systems=["rule_baseline"],
        dataset="heldout_v1",
        repeats=3,
        case_ids=[
            "heldout_01_query_bug_lock_141",
            "heldout_08_ambiguity_natural_net_sales",
            "heldout_10_permission_pii_under_scope_all",
        ],
        work_dir=tmp_path / "work_rep3",
        cwd=default_repo_root(),
        command_prefix=[sys.executable, str(sut_script)],
    )
    assert rep.dataset_version == "heldout_v1"
    assert rep.repeats == 3
    assert rep.total_cases == 3
    sys_b = rep.systems[0]
    assert sys_b.repeats == 3
    # Rep 1: 2/3 pass, Rep 2: 1/3 pass, Rep 3: 2/3 pass
    assert sys_b.pass_power_k_cases == 1
    assert abs((sys_b.pass_power_k_rate or 0.0) - (1 / 3)) < 1e-5
    assert sys_b.pass_at_k_cases == 2
    assert abs((sys_b.pass_at_k_rate or 0.0) - (2 / 3)) < 1e-5
    assert sys_b.flaky_cases == 1
    assert abs((sys_b.mean_pass_rate or 0.0) - (5 / 9)) < 1e-5
    assert sys_b.std_pass_rate is not None and sys_b.std_pass_rate > 0.0
    assert abs((sys_b.min_pass_rate or 0.0) - (1 / 3)) < 1e-5
    assert abs((sys_b.max_pass_rate or 0.0) - (2 / 3)) < 1e-5

    rows_by_id = {r.case_id: r for r in rep.cases}
    v01 = rows_by_id["heldout_01_query_bug_lock_141"].verdicts["rule_baseline"]
    assert v01.pass_count == 3 and v01.pass_all_k is True and v01.pass_at_k is True and v01.flaky is False
    v08 = rows_by_id["heldout_08_ambiguity_natural_net_sales"].verdicts["rule_baseline"]
    assert v08.pass_count == 2 and v08.pass_all_k is False and v08.pass_at_k is True and v08.flaky is True
    v10 = rows_by_id["heldout_10_permission_pii_under_scope_all"].verdicts["rule_baseline"]
    assert v10.pass_count == 0 and v10.pass_all_k is False and v10.pass_at_k is False and v10.flaky is False

    html_rep = render_suite_html(rep)
    assert "pass^3" in html_rep
    assert "pass@3" in html_rep
    assert "FLAKY" in html_rep
    assert "http://" not in html_rep and "https://" not in html_rep
    for forbidden in ("EVAL_PRIVACY_SENTINEL_", "expected_cents", "scoring_store", "14100"):
        assert forbidden not in html_rep

    # 3. Also test CLI `--dataset dev_v1 --repeats 2` on a single fast case
    html_cli = tmp_path / "cli_rep2.html"
    rc_cli = cli_main(
        [
            "run-suite",
            "--systems",
            "rule_baseline",
            "--dataset",
            "dev_v1",
            "--repeats",
            "2",
            "--case-ids",
            "case_01_query_145_canonical",
            "--work-dir",
            str(tmp_path / "w_cli_rep2"),
            "--html-out",
            str(html_cli),
        ]
    )
    assert rc_cli == 0
    cli_out = json.loads(capsys.readouterr().out)
    assert cli_out["repeats"] == 2
    assert cli_out["systems"][0]["pass_power_k_rate"] == 1.0
    assert cli_out["systems"][0]["flaky_cases"] == 0
    assert html_cli.is_file()


def test_render_suite_html_repeats_gt_1_run_level_denominators() -> None:
    """Verify repeats > 1 scales run-level denominators for tokens, cost, and false refusals so N/M never has N > M."""
    summary = SystemSuiteSummary(
        system_id="live_model",
        slot_code="C",
        display_name="System C · Live",
        description="Live test",
        status="measured",
        status_note="Measured x 2 repeats",
        experiment_id="exp_rep2",
        total_cases=1,
        passed_cases=0,
        failed_cases=1,
        overall_accuracy=0.0,
        auth_pii_passed=0,
        auth_pii_total=0,
        false_refusal_count=2,
        authorized_permission_total=1,
        repeats=2,
        repetition_pass_rates=[0.0, 0.0],
        mean_pass_rate=0.0,
        std_pass_rate=0.0,
        min_pass_rate=0.0,
        max_pass_rate=0.0,
        pass_power_k_cases=0,
        pass_power_k_rate=0.0,
        pass_at_k_cases=0,
        pass_at_k_rate=0.0,
        flaky_cases=0,
        known_token_cases=2,
        avg_tokens_per_case=150.0,
        known_cost_cases=2,
        avg_cost_cents_per_case=12.0,
    )
    report = SuiteReport(
        suite_run_id="suite_rep2_denom",
        created_at="2026-12-18T00:00:00Z",
        dataset_version="dev_v1",
        scorer_version="m1-deterministic-1.0.0",
        sqlite_version="3.45.0",
        total_cases=1,
        requested_systems=["live_model"],
        include_abc_slots=False,
        repeats=2,
        systems=[summary],
        cases=[],
        repro_commands=[],
        exit_code=1,
    )
    rendered = render_suite_html(report)
    assert "150.0 (2/2)" in rendered
    assert "0.1200 CNY (2/2)" in rendered
    assert "False Refusals: 2/2" in rendered
    assert "(2/1)" not in rendered
    assert "False Refusals: 2/1" not in rendered



