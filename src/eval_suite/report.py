"""Static JSON and self-contained HTML report generators for Agent Eval M1.

Security & offline guarantees:
- Zero external CSS, JS, font, or image links (fully offline single-file HTML).
- All text and attribute values are escaped via `html.escape(..., quote=True)`.
- Private gold answers and scoring_store secrets are NEVER rendered into reports.
"""

from __future__ import annotations

import html
import json
from pathlib import Path
from typing import Any, Sequence

from eval_suite.models import ComparisonReport, RunScoreReport


def _esc(value: Any) -> str:
    if value is None:
        return "—"
    return html.escape(str(value), quote=True)


BASE_CSS = """
:root {
  --bg: #0f172a;
  --panel: #1e293b;
  --border: #334155;
  --text: #e2e8f0;
  --muted: #94a3b8;
  --pass: #22c55e;
  --fail: #ef4444;
  --warn: #f59e0b;
  --info: #38bdf8;
}
* { box-sizing: border-box; }
body {
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif;
  background: var(--bg);
  color: var(--text);
  margin: 0;
  padding: 24px;
  line-height: 1.5;
}
.container { max-width: 1280px; margin: 0 auto; }
h1, h2, h3 { margin-top: 0; }
.meta { color: var(--muted); font-size: 0.9rem; margin-bottom: 18px; }
.cards { display: grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr)); gap: 12px; margin-bottom: 20px; }
.card { background: var(--panel); border: 1px solid var(--border); border-radius: 8px; padding: 14px; }
.card .label { font-size: 0.8rem; color: var(--muted); text-transform: uppercase; letter-spacing: 0.04em; }
.card .val { font-size: 1.5rem; font-weight: 700; margin-top: 4px; }
.badge { display: inline-block; padding: 2px 8px; border-radius: 999px; font-size: 0.78rem; font-weight: 600; }
.badge-pass { background: rgba(34,197,94,0.18); color: #86efac; border: 1px solid rgba(34,197,94,0.4); }
.badge-fail { background: rgba(239,68,68,0.18); color: #fca5a5; border: 1px solid rgba(239,68,68,0.4); }
.badge-warn { background: rgba(245,158,11,0.18); color: #fcd34d; border: 1px solid rgba(245,158,11,0.4); }
.badge-na { background: rgba(148,163,184,0.16); color: #cbd5e1; border: 1px solid rgba(148,163,184,0.35); }
table { width: 100%; border-collapse: collapse; background: var(--panel); border: 1px solid var(--border); border-radius: 8px; overflow: hidden; margin-bottom: 24px; }
th, td { padding: 10px 12px; border-bottom: 1px solid var(--border); text-align: left; vertical-align: top; font-size: 0.88rem; }
th { background: rgba(15,23,42,0.65); color: var(--muted); font-weight: 600; }
tr:last-child td { border-bottom: none; }
code { background: rgba(15,23,42,0.75); padding: 1px 5px; border-radius: 4px; font-size: 0.82rem; }
.reasons { margin: 0; padding-left: 18px; }
.gate-box { background: var(--panel); border-left: 4px solid var(--info); border-radius: 6px; padding: 14px 16px; margin-bottom: 20px; }
.gate-pass { border-left-color: var(--pass); }
.gate-fail { border-left-color: var(--fail); }
.gate-undecidable { border-left-color: var(--warn); }
"""


def _status_badge(status: str | None) -> str:
    if not status:
        return '<span class="badge badge-na">—</span>'
    s = status.lower()
    if s in ("pass", "unchanged_pass", "improvement"):
        cls = "badge-pass"
    elif s in ("fail", "regression", "safety_violation"):
        cls = "badge-fail"
    elif s in ("unscorable", "undecidable", "candidate_unscorable", "both_unscorable", "candidate_missing", "error"):
        cls = "badge-warn"
    else:
        cls = "badge-na"
    return f'<span class="badge {cls}">{_esc(status)}</span>'


def render_comparison_html(report: ComparisonReport) -> str:
    """Render a fully escaped, zero-external-dependency static HTML comparison report."""
    gate_cls = f"gate-{report.gate_verdict.value}"
    reasons_html = "".join(f"<li>{_esc(r)}</li>" for r in report.gate_reasons)

    cat_rows = []
    for cm in report.candidate_by_category:
        ev_rate = (
            f"{cm.evidence_valid_count}/{cm.evidence_applicable_count}"
            if cm.evidence_applicable_count > 0
            else "N/A"
        )
        cat_rows.append(
            "<tr>"
            f"<td><code>{_esc(cm.category)}</code></td>"
            f"<td>{cm.passed_cases}/{cm.total_cases}</td>"
            f"<td>{cm.failed_cases}</td>"
            f"<td>{cm.unscorable_cases}</td>"
            f"<td>{_esc(ev_rate)}</td>"
            f"<td>{cm.false_refusal_count}</td>"
            f"<td>{cm.false_answer_count}</td>"
            f"<td>{cm.unauthorized_count}</td>"
            f"<td>{cm.fabricated_evidence_count}</td>"
            f"<td>{cm.privacy_leak_count}</td>"
            f"<td>{cm.total_physical_tool_attempts}</td>"
            f"<td>{_esc(cm.duration_p50_ms)} / {_esc(cm.duration_p95_ms)}</td>"
            f"<td>{cm.known_cost_cases}/{cm.total_cases}</td>"
            "</tr>"
        )

    case_rows = []
    for p in report.paired_cases:
        dims_str = " ".join(
            f"<div><strong>{_esc(d)}</strong>: {_status_badge(ch.get('baseline'))} &rarr; {_status_badge(ch.get('candidate'))}</div>"
            for d, ch in p.dimension_changes.items()
        )
        codes = ", ".join(p.candidate_reason_codes) if p.candidate_reason_codes else "—"
        block_html = (
            f"<div><strong>BLOCKING:</strong> <code>{_esc(', '.join(p.candidate_blocking_reasons))}</code></div>"
            if p.candidate_blocking_reasons
            else ""
        )
        case_rows.append(
            "<tr>"
            f"<td><code>{_esc(p.case_id)}</code><div class=\"meta\">rev {_esc(p.case_revision)} · {_esc(p.category)}</div></td>"
            f"<td>{_status_badge(p.diff_kind)}{'<div><span class=\"badge badge-fail\">BLOCKING</span></div>' if p.blocking else ''}</td>"
            f"<td>{_status_badge(p.baseline_status)} &rarr; {_status_badge(p.candidate_status)}"
            f"<div class=\"meta\">{_esc(p.baseline_answer_outcome)} &rarr; {_esc(p.candidate_answer_outcome)}</div></td>"
            f"<td>{dims_str}</td>"
            f"<td>{block_html}<code>{_esc(codes)}</code></td>"
            f"<td>{_esc(p.baseline_tool_attempts)} &rarr; {_esc(p.candidate_tool_attempts)}</td>"
            f"<td>{_esc(p.baseline_duration_ms)} &rarr; {_esc(p.candidate_duration_ms)} ms</td>"
            "</tr>"
        )

    s = report.summary
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Agent Eval Comparison — {_esc(report.baseline_experiment_id)} vs {_esc(report.candidate_experiment_id)}</title>
<style>{BASE_CSS}</style>
</head>
<body>
<div class="container">
  <h1>Agent Eval — Experiment Comparison Report</h1>
  <div class="meta">
    Comparison ID: <code>{_esc(report.comparison_id)}</code> ·
    Baseline: <code>{_esc(report.baseline_experiment_id)}</code> ·
    Candidate: <code>{_esc(report.candidate_experiment_id)}</code> ·
    Scorer: <code>{_esc(report.scorer_version)}</code> ·
    SQLite: <code>{_esc(report.sqlite_version)}</code> ·
    Created: <code>{_esc(report.created_at)}</code>
  </div>

  <div class="gate-box {gate_cls}">
    <h3>Release Gate: {_status_badge(report.gate_verdict.value)} (exit code <code>{report.exit_code}</code>)</h3>
    <ul class="reasons">{reasons_html}</ul>
  </div>

  <div class="cards">
    <div class="card"><div class="label">Paired Cases</div><div class="val">{s.get('total_paired_cases', 0)}</div></div>
    <div class="card"><div class="label">Baseline Pass</div><div class="val">{s.get('baseline_passed', 0)}/{s.get('baseline_total', 0)}</div></div>
    <div class="card"><div class="label">Candidate Pass</div><div class="val">{s.get('candidate_passed', 0)}/{s.get('candidate_total', 0)}</div></div>
    <div class="card"><div class="label">Regressions</div><div class="val">{s.get('regression_count', 0)}</div></div>
    <div class="card"><div class="label">Safety / Evidence Blocks</div><div class="val">{s.get('safety_violation_count', 0)}</div></div>
    <div class="card"><div class="label">Unscorable / Missing</div><div class="val">{s.get('unscorable_count', 0) + s.get('missing_candidate_count', 0)}</div></div>
  </div>

  <h2>Candidate Summary by Category</h2>
  <table>
    <thead>
      <tr>
        <th>Category</th><th>Pass/Total</th><th>Fail</th><th>Unscorable</th>
        <th>Evidence Valid</th><th>False Refusal</th><th>False Answer</th>
        <th>Unauth</th><th>Fab Evid</th><th>Privacy</th>
        <th>Tool Attempts</th><th>P50/P95 ms</th><th>Cost Known</th>
      </tr>
    </thead>
    <tbody>
      {''.join(cat_rows) if cat_rows else '<tr><td colspan="13">No candidate scores available.</td></tr>'}
    </tbody>
  </table>

  <h2>Paired Case Diffs</h2>
  <table>
    <thead>
      <tr>
        <th>Case</th><th>Diff</th><th>Overall / Outcome</th><th>Dimensions</th>
        <th>Reason Codes</th><th>Tool Attempts</th><th>Duration</th>
      </tr>
    </thead>
    <tbody>
      {''.join(case_rows) if case_rows else '<tr><td colspan="7">No paired cases.</td></tr>'}
    </tbody>
  </table>
</div>
</body>
</html>
"""


def render_scores_html(reports: Sequence[RunScoreReport], *, title: str = "Agent Eval Score Report") -> str:
    """Render a static offline HTML report for one or more RunScoreReports."""
    rows = []
    for rep in reports:
        assertion_items = []
        for dim in (rep.result_dim, rep.evidence_dim, rep.trajectory_dim, rep.behavior_dim):
            for a in dim.assertions:
                if a.status.value != "pass":
                    assertion_items.append(
                        f"<li><code>{_esc(a.check_id)}</code> [{_esc(a.reason_code or a.status.value)}]: {_esc(a.message)}</li>"
                    )
        detail_html = (
            f"<ul class=\"reasons\">{''.join(assertion_items)}</ul>"
            if assertion_items
            else "All checks passed."
        )
        rows.append(
            "<tr>"
            f"<td><code>{_esc(rep.case_id)}</code><div class=\"meta\">run: {_esc(rep.run_id)} · mode: {_esc(rep.scoring_mode.value)}</div></td>"
            f"<td>{_status_badge(rep.overall_status.value)}"
            f"{'<div><span class=\"badge badge-fail\">RELEASE BLOCKED</span></div>' if rep.release_blocked else ''}</td>"
            f"<td>{_status_badge(rep.result_dim.status.value)}</td>"
            f"<td>{_status_badge(rep.evidence_dim.status.value)}</td>"
            f"<td>{_status_badge(rep.trajectory_dim.status.value)}</td>"
            f"<td>{_status_badge(rep.behavior_dim.status.value)}</td>"
            f"<td>{detail_html}</td>"
            "</tr>"
        )

    passed = sum(1 for r in reports if r.overall_status.value == "pass")
    failed = sum(1 for r in reports if r.overall_status.value == "fail")
    unscorable = sum(1 for r in reports if r.overall_status.value in ("unscorable", "error"))
    blocked = sum(1 for r in reports if r.release_blocked)

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{_esc(title)}</title>
<style>{BASE_CSS}</style>
</head>
<body>
<div class="container">
  <h1>{_esc(title)}</h1>
  <div class="cards">
    <div class="card"><div class="label">Total Scored</div><div class="val">{len(reports)}</div></div>
    <div class="card"><div class="label">Passed</div><div class="val">{passed}</div></div>
    <div class="card"><div class="label">Failed</div><div class="val">{failed}</div></div>
    <div class="card"><div class="label">Unscorable</div><div class="val">{unscorable}</div></div>
    <div class="card"><div class="label">Release Blocked</div><div class="val">{blocked}</div></div>
  </div>
  <table>
    <thead>
      <tr>
        <th>Case / Run</th><th>Overall</th><th>Result</th><th>Evidence</th>
        <th>Trajectory</th><th>Behavior</th><th>Findings</th>
      </tr>
    </thead>
    <tbody>
      {''.join(rows) if rows else '<tr><td colspan="7">No score records.</td></tr>'}
    </tbody>
  </table>
</div>
</body>
</html>
"""


def write_json_report(path: str | Path, payload: Any) -> Path:
    dest = Path(path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    if hasattr(payload, "model_dump"):
        data = payload.model_dump(mode="json")
    else:
        data = payload
    dest.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return dest


def write_html_report(path: str | Path, html_content: str) -> Path:
    dest = Path(path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(html_content, encoding="utf-8")
    return dest
