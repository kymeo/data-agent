"""Command-line interface (`data-agent`) for Data Agent M1."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Sequence

from data_agent.bundle_exporter import export_contract_v1_bundle, validate_bundle_dir
from data_agent.canonical import strict_json_loads
from data_agent.html_report import render_html_report
from data_agent.metrics import MetricRegistry
from data_agent.synthetic_data import build_all_snapshots


def _cmd_run(args: argparse.Namespace) -> int:
    req_path = Path(args.request).resolve()
    if not req_path.is_file():
        print(f"Error: request file not found: {req_path}", file=sys.stderr)
        return 2
    request_obj = strict_json_loads(req_path.read_bytes())
    exported = export_contract_v1_bundle(
        request_obj=request_obj,
        out_dir=Path(args.out),
        db_path=Path(args.db) if args.db else None,
        contracts_dir=Path(args.contracts) if args.contracts else None,
        baseline=args.baseline,
    )
    if args.html:
        html_out = Path(args.html).resolve()
        html_out.parent.mkdir(parents=True, exist_ok=True)
        html_text = render_html_report(
            result=exported.result,
            events=exported.events,
            manifest=exported.manifest,
        )
        html_out.write_text(html_text, encoding="utf-8", newline="\n")

    summary = {
        "run_id": exported.run_id,
        "trace_id": exported.trace_id,
        "out_dir": str(exported.out_dir),
        "execution_status": exported.manifest["execution_status"],
        "answer_outcome": exported.manifest["answer_outcome"],
        "event_count": exported.manifest["event_count"],
        "evidence_count": exported.manifest["evidence_count"],
        "manifest_path": str(exported.manifest_path),
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def _cmd_build_snapshots(args: argparse.Namespace) -> int:
    built = build_all_snapshots(Path(args.out))
    summary = {
        name: {
            "snapshot_id": item.spec.snapshot_id,
            "path": str(item.path),
            "sha256": item.sha256,
        }
        for name, item in sorted(built.items())
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def _cmd_validate_bundle(args: argparse.Namespace) -> int:
    report = validate_bundle_dir(
        Path(args.bundle),
        contracts_dir=Path(args.contracts) if args.contracts else None,
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


def _cmd_list_metrics(_args: argparse.Namespace) -> int:
    registry = MetricRegistry()
    out = [m.model_dump() for m in registry.list_metrics()]
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="data-agent",
        description="Data Agent (数据中台Agent) M1 - offline read-only analytics engine & Contract v1.0 exporter",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run", help="Execute an offline request and emit a sealed Contract v1.0 bundle")
    p_run.add_argument("--request", required=True, help="Path to Contract v1.0 request.json")
    p_run.add_argument("--out", required=True, help="Output directory for events.jsonl, result.json, manifest.json")
    p_run.add_argument("--db", default=None, help="Optional explicit SQLite snapshot file path")
    p_run.add_argument("--contracts", default=None, help="Optional path to contracts/ directory")
    p_run.add_argument("--html", default=None, help="Optional path to write deterministic static HTML evidence report")
    p_run.add_argument(
        "--baseline",
        choices=["governed", "bare_sql"],
        default="governed",
        help="Execution baseline: 'governed' (default) or 'bare_sql' (raw Text-to-SQL Baseline A)",
    )
    p_run.set_defaults(func=_cmd_run)

    p_snap = sub.add_parser("build-snapshots", help="Generate all deterministic M1 synthetic SQLite snapshots")
    p_snap.add_argument("--out", required=True, help="Output directory for generated .sqlite snapshots")
    p_snap.set_defaults(func=_cmd_build_snapshots)

    p_val = sub.add_parser("validate-bundle", help="Validate an exported Contract v1.0 bundle directory")
    p_val.add_argument("--bundle", required=True, help="Path to exported bundle directory")
    p_val.add_argument("--contracts", default=None, help="Optional path to contracts/ directory")
    p_val.set_defaults(func=_cmd_validate_bundle)

    p_met = sub.add_parser("list-metrics", help="List all governed metrics in the semantic dictionary")
    p_met.set_defaults(func=_cmd_list_metrics)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except Exception as exc:  # pragma: no cover - surfaced cleanly to CLI caller
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
