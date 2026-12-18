"""CLI entry point for Agent Eval (`uv run agent-eval`).

Commands:
- `ingest`: Validate and idempotently ingest a Contract v1.0 bundle into the SQLite ledger.
- `score` / `rescore`: Deterministically score or offline-rescore runs against the private scoring store.
- `compare`: Diff baseline vs candidate experiments, write JSON & static HTML reports, return CI gate exit code.
- `run`: Execute an external SUT via subprocess CLI adapter boundary (strictly public request only), ingest, and score.
- `cases`: List public dev cases or export a sanitized public SUT request JSON.
- `inspect`: Inspect stored runs, events, and quarantined conflicts in the SQLite ledger.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Sequence

from eval_suite.adapters import run_cli_adapter
from eval_suite.cases import PrivateScoringStore, PublicCaseStore
from eval_suite.compare import compare_experiments
from eval_suite.contract import ContractValidator
from eval_suite.ingestor import ingest_bundle
from eval_suite.ledger import EvalLedger
from eval_suite.models import DimensionStatus, IngestStatus, RunScoreReport, ScoringMode
from eval_suite.report import (
    render_comparison_html,
    render_scores_html,
    render_suite_html,
    write_html_report,
    write_json_report,
)
from eval_suite.scorer import score_run
from eval_suite.suite_runner import parse_systems_arg, run_evaluation_suite


def _print_json(data: Any) -> None:
    if hasattr(data, "model_dump"):
        payload = data.model_dump(mode="json")
    else:
        payload = data
    print(json.dumps(payload, indent=2, ensure_ascii=False))


def _score_exit_code(reports: Sequence[RunScoreReport]) -> int:
    if not reports:
        return 2
    has_confirmed_fail = any(
        r.overall_status == DimensionStatus.FAIL
        or (r.release_blocked and r.overall_status not in (DimensionStatus.UNSCORABLE, DimensionStatus.ERROR))
        for r in reports
    )
    if has_confirmed_fail:
        return 1
    if any(r.overall_status in (DimensionStatus.UNSCORABLE, DimensionStatus.ERROR) for r in reports):
        return 2
    return 0


def _cmd_ingest(args: argparse.Namespace) -> int:
    ledger = EvalLedger(args.db)
    sentinels: list[str] = list(args.sentinel or [])
    if args.case_id and args.scoring_store:
        store = PrivateScoringStore(args.scoring_store)
        if store.has_case(args.case_id):
            sentinels.extend(store.get_gold(args.case_id).privacy_sentinels)
    elif args.case_id:
        try:
            store = PrivateScoringStore()
            if store.has_case(args.case_id):
                sentinels.extend(store.get_gold(args.case_id).privacy_sentinels)
        except FileNotFoundError:
            pass

    validator = ContractValidator(args.contracts_dir) if args.contracts_dir else ContractValidator()
    outcome = ingest_bundle(
        ledger,
        args.bundle,
        experiment_id=args.experiment,
        case_id=args.case_id,
        case_revision=args.case_revision,
        repetition=args.repetition,
        custom_sentinels=sentinels,
        validator=validator,
    )
    if args.json_out:
        write_json_report(args.json_out, outcome)
    _print_json(outcome)

    if not outcome.scoreable or outcome.ingest_status != IngestStatus.SCOREABLE:
        return 2
    if not outcome.privacy_passed:
        return 1
    return 0


def _cmd_score(args: argparse.Namespace, *, force_rescore: bool = False) -> int:
    ledger = EvalLedger(args.db)
    scoring_store = PrivateScoringStore(args.scoring_store) if args.scoring_store else PrivateScoringStore()
    mode = ScoringMode.RESCORE if force_rescore else ScoringMode(args.mode)

    target_runs: list[dict[str, Any]] = []
    if args.run_id:
        run_row = ledger.get_run(args.run_id, producer_id=args.producer_id)
        if run_row is None:
            _print_json({"error": f"Run not found: {args.run_id}"})
            return 2
        target_runs.append(run_row)
    elif args.experiment:
        target_runs = ledger.list_runs(experiment_id=args.experiment)
    else:
        _print_json({"error": "Must provide either --run-id or --experiment"})
        return 2

    if not target_runs:
        _print_json({"error": "No matching runs found to score"})
        return 2

    reports: list[RunScoreReport] = []
    for run_row in target_runs:
        cid = args.case_id or run_row.get("case_id")
        if not cid or not scoring_store.has_case(cid):
            _print_json(
                {
                    "error": f"Cannot resolve gold case for run_id={run_row['run_id']!r} (case_id={cid!r})"
                }
            )
            return 2
        gold = scoring_store.get_gold(cid)
        rep = score_run(
            ledger,
            gold,
            run_id=run_row["run_id"],
            producer_id=run_row["producer_id"],
            scoring_mode=mode,
            adapter_invocations=0,
            persist=True,
        )
        reports.append(rep)

    payload: Any = reports[0] if len(reports) == 1 and args.run_id else {
        "scored_count": len(reports),
        "scoring_mode": mode.value,
        "adapter_invocations": 0,
        "exit_code": _score_exit_code(reports),
        "reports": [r.model_dump(mode="json") for r in reports],
    }
    if args.json_out:
        write_json_report(args.json_out, payload)
    if args.html_out:
        write_html_report(args.html_out, render_scores_html(reports))
    _print_json(payload)
    return _score_exit_code(reports)


def _cmd_compare(args: argparse.Namespace) -> int:
    ledger = EvalLedger(args.db)
    comparison = compare_experiments(
        ledger,
        baseline_experiment_id=args.baseline,
        candidate_experiment_id=args.candidate,
        persist=True,
    )
    if args.json_out:
        write_json_report(args.json_out, comparison)
    if args.html_out:
        write_html_report(args.html_out, render_comparison_html(comparison))
    _print_json(comparison)
    return comparison.exit_code


def _cmd_run(args: argparse.Namespace) -> int:
    ledger = EvalLedger(args.db)
    pub_store = PublicCaseStore(args.cases_path) if args.cases_path else PublicCaseStore()
    gold_store = PrivateScoringStore(args.scoring_store) if args.scoring_store else PrivateScoringStore()

    cmd = list(args.cmd)
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if not cmd:
        _print_json({"error": "No adapter command supplied after --cmd"})
        return 2

    res = run_cli_adapter(
        ledger=ledger,
        public_store=pub_store,
        scoring_store=gold_store,
        case_id=args.case_id,
        experiment_id=args.experiment,
        command_template=cmd,
        work_dir=args.work_dir,
        timeout_seconds=args.timeout,
        repetition=args.repetition,
        cwd=args.cwd,
    )
    summary = {
        "adapter_returncode": res.returncode,
        "bundle_dir": str(res.run_dir),
        "ingest": res.ingest_outcome.model_dump(mode="json"),
        "score": res.score_report.model_dump(mode="json") if res.score_report else None,
    }
    if args.json_out:
        write_json_report(args.json_out, summary)
    _print_json(summary)
    if res.score_report is not None:
        return _score_exit_code([res.score_report])
    return 2


def _cmd_run_suite(args: argparse.Namespace) -> int:
    try:
        systems = parse_systems_arg(args.systems)
    except ValueError as exc:
        _print_json({"error": str(exc)})
        return 2

    if args.repeats < 1:
        _print_json({"error": f"--repeats must be >= 1, got {args.repeats}"})
        return 2

    case_ids = [x.strip() for x in args.case_ids.split(",") if x.strip()] if args.case_ids else None
    categories = [x.strip() for x in args.categories.split(",") if x.strip()] if args.categories else None

    try:
        report = run_evaluation_suite(
            systems=systems,
            db_path=args.db,
            work_dir=args.work_dir,
            dataset=args.dataset,
            cases_path=args.cases_path,
            scoring_store_path=args.scoring_store,
            include_abc_slots=bool(args.include_abc_slots),
            case_ids=case_ids,
            categories=categories,
            repeats=args.repeats,
            timeout_seconds=args.timeout,
            cwd=args.cwd,
        )
    except ValueError as exc:
        _print_json({"error": str(exc)})
        return 2

    if args.json_out:
        write_json_report(args.json_out, report)
    if args.html_out:
        write_html_report(args.html_out, render_suite_html(report))
    _print_json(report)
    return report.exit_code


def _cmd_cases(args: argparse.Namespace) -> int:
    if args.cases_path:
        pub_store = PublicCaseStore(args.cases_path)
    elif args.dataset:
        pub_store = PublicCaseStore(dataset_version=args.dataset)
    else:
        pub_store = PublicCaseStore()
    if args.export_request:
        req = pub_store.export_sut_request(args.export_request, request_id=args.request_id)
        if args.out:
            write_json_report(args.out, req)
        _print_json(req)
        return 0
    cases = pub_store.list_cases(category=args.category)
    _print_json(
        {
            "dataset_version": pub_store.dataset_version,
            "count": len(cases),
            "cases": [c.model_dump(mode="json") for c in cases],
        }
    )
    return 0


def _cmd_inspect(args: argparse.Namespace) -> int:
    ledger = EvalLedger(args.db)
    if args.quarantine:
        _print_json({"quarantine": ledger.list_quarantine(run_id=args.run_id)})
        return 0
    if args.run_id:
        run_row = ledger.get_run(args.run_id)
        if run_row is None:
            _print_json({"error": f"Run not found: {args.run_id}"})
            return 2
        events = ledger.get_events(args.run_id, producer_id=run_row["producer_id"])
        scores = ledger.list_scores(run_id=args.run_id)
        _print_json(
            {
                "run": run_row,
                "event_count": len(events),
                "events": [
                    {
                        "seq": e["seq"],
                        "event_id": e["event_id"],
                        "event_type": e["event_type"],
                        "span_id": e["span_id"],
                    }
                    for e in events
                ],
                "scores": [s.model_dump(mode="json") for s in scores],
            }
        )
        return 0
    runs = ledger.list_runs(experiment_id=args.experiment)
    _print_json({"sqlite_version": ledger.sqlite_version, "run_count": len(runs), "runs": runs})
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="eval-suite",
        description="Independent agent evaluation and observability platform (M1 CLI)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # ingest
    p_ing = sub.add_parser("ingest", help="Validate and ingest a Contract v1.0 bundle")
    p_ing.add_argument("--db", required=True, help="Path to Agent Eval SQLite ledger DB")
    p_ing.add_argument("--bundle", required=True, help="Path to bundle directory (events.jsonl, result.json, manifest.json)")
    p_ing.add_argument("--experiment", required=True, help="Experiment ID to associate this run with")
    p_ing.add_argument("--case-id", default=None, help="Case ID associated with this run")
    p_ing.add_argument("--case-revision", default="1", help="Case revision")
    p_ing.add_argument("--repetition", type=int, default=1, help="Repetition index")
    p_ing.add_argument("--scoring-store", default=None, help="Optional private gold store path for case sentinels")
    p_ing.add_argument("--contracts-dir", default=None, help="Optional contracts directory containing schemas/")
    p_ing.add_argument("--sentinel", action="append", default=[], help="Extra privacy sentinel string to detect")
    p_ing.add_argument("--json-out", default=None, help="Write JSON ingest report to file")

    # score
    p_sc = sub.add_parser("score", help="Score ingested run(s) against private gold answers")
    p_sc.add_argument("--db", required=True, help="Path to Agent Eval SQLite ledger DB")
    p_sc.add_argument("--run-id", default=None, help="Specific run_id to score")
    p_sc.add_argument("--producer-id", default=None, help="Optional producer_id disambiguator")
    p_sc.add_argument("--experiment", default=None, help="Score all runs in this experiment")
    p_sc.add_argument("--case-id", default=None, help="Override case_id when scoring")
    p_sc.add_argument("--scoring-store", default=None, help="Path to private gold.json")
    p_sc.add_argument("--mode", choices=["rescore", "live_run"], default="rescore")
    p_sc.add_argument("--json-out", default=None, help="Write JSON score output to file")
    p_sc.add_argument("--html-out", default=None, help="Write static HTML score report to file")

    # rescore (explicit offline re-scoring with 0 adapter calls)
    p_re = sub.add_parser("rescore", help="Offline re-score historical run(s) with zero adapter invocations")
    p_re.add_argument("--db", required=True)
    p_re.add_argument("--run-id", default=None)
    p_re.add_argument("--producer-id", default=None)
    p_re.add_argument("--experiment", default=None)
    p_re.add_argument("--case-id", default=None)
    p_re.add_argument("--scoring-store", default=None)
    p_re.add_argument("--json-out", default=None)
    p_re.add_argument("--html-out", default=None)

    # compare
    p_cmp = sub.add_parser("compare", help="Compare baseline vs candidate experiments and evaluate CI gate")
    p_cmp.add_argument("--db", required=True)
    p_cmp.add_argument("--baseline", required=True, help="Baseline experiment ID")
    p_cmp.add_argument("--candidate", required=True, help="Candidate experiment ID")
    p_cmp.add_argument("--json-out", default=None, help="Write comparison JSON report")
    p_cmp.add_argument("--html-out", default=None, help="Write static comparison HTML report")

    # run (live adapter subprocess)
    p_run = sub.add_parser("run", help="Run external SUT CLI via subprocess adapter, ingest, and score")
    p_run.add_argument("--db", required=True)
    p_run.add_argument("--experiment", required=True)
    p_run.add_argument("--case-id", required=True)
    p_run.add_argument("--work-dir", required=True)
    p_run.add_argument("--cases-path", default=None)
    p_run.add_argument("--scoring-store", default=None)
    p_run.add_argument("--timeout", type=int, default=60)
    p_run.add_argument("--repetition", type=int, default=1)
    p_run.add_argument("--cwd", default=None)
    p_run.add_argument("--json-out", default=None)
    p_run.add_argument("--cmd", nargs=argparse.REMAINDER, required=True, help="Command template using {request} and {out}")

    # run-suite (full multi-system E2E benchmark & A/B/C comparison report)
    p_suite = sub.add_parser(
        "run-suite",
        help="Run evaluation suite across system(s) via isolated subprocesses and generate offline compare HTML report",
    )
    p_suite.add_argument(
        "--systems",
        "--system",
        dest="systems",
        default="rule_baseline",
        help="Comma-separated systems to execute: bare_sql,rule_baseline,live_model (default: rule_baseline)",
    )
    p_suite.add_argument(
        "--include-abc-slots",
        action="store_true",
        help="Show honest 'Pending LLM API Key' slots for unexecuted A/C systems alongside measured B results",
    )
    p_suite.add_argument("--db", default=None, help="Optional SQLite ledger path (defaults to temp work dir)")
    p_suite.add_argument("--work-dir", default=None, help="Optional working directory for requests, snapshots, and bundles")
    p_suite.add_argument("--dataset", default=None, help="Dataset shorthand (e.g. dev_v1, heldout_v1); overridden by --cases-path/--scoring-store")
    p_suite.add_argument("--cases-path", default=None, help="Optional public cases.json override")
    p_suite.add_argument("--scoring-store", default=None, help="Optional private gold.json override")
    p_suite.add_argument("--categories", default=None, help="Optional comma-separated category filter")
    p_suite.add_argument("--case-ids", default=None, help="Optional comma-separated case_id filter")
    p_suite.add_argument("--repeats", type=int, default=1, help="Number of repeated runs per case for pass^k / pass@k variance (default: 1)")
    p_suite.add_argument("--timeout", type=int, default=60, help="Per-case subprocess timeout in seconds")
    p_suite.add_argument("--cwd", default=None, help="Optional subprocess working directory")
    p_suite.add_argument("--json-out", default=None, help="Write JSON suite report to file")
    p_suite.add_argument("--html-out", default=None, help="Write single-file offline HTML comparison report to file")

    # cases
    p_cases = sub.add_parser("cases", help="List public dev cases or export sanitized SUT request")
    p_cases.add_argument("--dataset", default=None, help="Dataset shorthand (e.g. dev_v1, heldout_v1)")
    p_cases.add_argument("--cases-path", default=None)
    p_cases.add_argument("--category", default=None)
    p_cases.add_argument("--export-request", default=None, help="Export public request JSON for case_id")
    p_cases.add_argument("--request-id", default=None)
    p_cases.add_argument("--out", default=None)

    # inspect
    p_ins = sub.add_parser("inspect", help="Inspect ledger runs, events, or quarantine entries")
    p_ins.add_argument("--db", required=True)
    p_ins.add_argument("--experiment", default=None)
    p_ins.add_argument("--run-id", default=None)
    p_ins.add_argument("--quarantine", action="store_true")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "ingest":
        return _cmd_ingest(args)
    if args.command == "score":
        return _cmd_score(args, force_rescore=False)
    if args.command == "rescore":
        return _cmd_score(args, force_rescore=True)
    if args.command == "compare":
        return _cmd_compare(args)
    if args.command == "run":
        return _cmd_run(args)
    if args.command == "run-suite":
        return _cmd_run_suite(args)
    if args.command == "cases":
        return _cmd_cases(args)
    if args.command == "inspect":
        return _cmd_inspect(args)
    parser.error(f"Unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    sys.exit(main())
