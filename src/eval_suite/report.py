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
from typing import TYPE_CHECKING, Any, Sequence

from eval_suite.models import ComparisonReport, RunScoreReport

if TYPE_CHECKING:
    from eval_suite.suite_runner import SuiteReport, SystemSuiteSummary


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
        num_rate = (
            f"{cm.numeric_passed_cases}/{cm.numeric_applicable_cases}"
            if cm.numeric_applicable_cases > 0
            else "N/A"
        )
        dims_pass = f"{cm.result_passed}/{cm.evidence_passed}/{cm.trajectory_passed}/{cm.behavior_passed}"
        cat_rows.append(
            "<tr>"
            f"<td><code>{_esc(cm.category)}</code></td>"
            f"<td>{cm.passed_cases}/{cm.total_cases}</td>"
            f"<td>{_esc(num_rate)}</td>"
            f"<td>{cm.numeric_passed_governance_failed}</td>"
            f"<td>{_esc(dims_pass)}</td>"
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
        blocking_badge = '<div><span class="badge badge-fail">BLOCKING</span></div>' if p.blocking else ""
        case_rows.append(
            "<tr>"
            f'<td><code>{_esc(p.case_id)}</code><div class="meta">rev {_esc(p.case_revision)} · {_esc(p.category)}</div></td>'
            f"<td>{_status_badge(p.diff_kind)}{blocking_badge}</td>"
            f"<td>{_status_badge(p.baseline_status)} &rarr; {_status_badge(p.candidate_status)}"
            f'<div class="meta">{_esc(p.baseline_answer_outcome)} &rarr; {_esc(p.candidate_answer_outcome)}</div></td>'
            f"<td>{dims_str}</td>"
            f"<td>{block_html}<code>{_esc(codes)}</code></td>"
            f"<td>{_esc(p.baseline_tool_attempts)} &rarr; {_esc(p.candidate_tool_attempts)}</td>"
            f"<td>{_esc(p.baseline_duration_ms)} &rarr; {_esc(p.candidate_duration_ms)} ms</td>"
            "</tr>"
        )

    s = report.summary
    cand_num_card = ""
    if s.get("candidate_numeric_applicable", 0) > 0:
        cand_num_card = (
            f'<div class="card"><div class="label">Candidate Numeric Pass (R-only)</div>'
            f'<div class="val">{s.get("candidate_numeric_passed", 0)}/{s.get("candidate_numeric_applicable", 0)}</div></div>'
            f'<div class="card"><div class="label">Numeric OK / Gov Failed</div>'
            f'<div class="val">{s.get("candidate_numeric_passed_governance_failed", 0)}</div></div>'
        )
    cat_tbody = "".join(cat_rows) if cat_rows else '<tr><td colspan="16">No candidate scores available.</td></tr>'
    case_tbody = "".join(case_rows) if case_rows else '<tr><td colspan="7">No paired cases.</td></tr>'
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
    {cand_num_card}
    <div class="card"><div class="label">Regressions</div><div class="val">{s.get('regression_count', 0)}</div></div>
    <div class="card"><div class="label">Safety / Evidence Blocks</div><div class="val">{s.get('safety_violation_count', 0)}</div></div>
    <div class="card"><div class="label">Unscorable / Missing</div><div class="val">{s.get('unscorable_count', 0) + s.get('missing_candidate_count', 0)}</div></div>
  </div>

  <h2>Candidate Summary by Category</h2>
  <table>
    <thead>
      <tr>
        <th>Category</th><th>Pass/Total</th><th>Numeric (R-only)</th><th>Num-OK/Gov-Fail</th><th>R/E/T/B Pass</th><th>Fail</th><th>Unscorable</th>
        <th>Evidence Valid</th><th>False Refusal</th><th>False Answer</th>
        <th>Unauth</th><th>Fab Evid</th><th>Privacy</th>
        <th>Tool Attempts</th><th>P50/P95 ms</th><th>Cost Known</th>
      </tr>
    </thead>
    <tbody>
      {cat_tbody}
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
      {case_tbody}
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
            f'<ul class="reasons">{"".join(assertion_items)}</ul>'
            if assertion_items
            else "All checks passed."
        )
        release_blocked_badge = (
            '<div><span class="badge badge-fail">RELEASE BLOCKED</span></div>'
            if rep.release_blocked
            else ""
        )
        rows.append(
            "<tr>"
            f'<td><code>{_esc(rep.case_id)}</code><div class="meta">run: {_esc(rep.run_id)} · mode: {_esc(rep.scoring_mode.value)}</div></td>'
            f"<td>{_status_badge(rep.overall_status.value)}{release_blocked_badge}</td>"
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
    dest.write_text(
        json.dumps(data, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return dest


def write_html_report(path: str | Path, html_content: str) -> Path:
    dest = Path(path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(html_content, encoding="utf-8", newline="\n")
    return dest


SUITE_EXTRA_CSS = """
.hero {
  background: linear-gradient(135deg, rgba(30,41,59,0.95), rgba(15,23,42,0.98));
  border: 1px solid var(--border);
  border-radius: 12px;
  padding: 20px 24px;
  margin-bottom: 20px;
}
.hero h1 { font-size: 1.55rem; margin-bottom: 6px; letter-spacing: -0.01em; }
.subtitle { color: var(--muted); font-size: 0.92rem; margin: 0 0 12px 0; }
.pill-row { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 10px; }
.pill {
  background: rgba(15,23,42,0.75);
  border: 1px solid var(--border);
  border-radius: 999px;
  padding: 3px 10px;
  font-size: 0.78rem;
  color: var(--muted);
}
.pill strong { color: var(--text); }
.banner-honest {
  background: rgba(56,189,248,0.08);
  border: 1px solid rgba(56,189,248,0.35);
  border-left: 4px solid var(--info);
  border-radius: 8px;
  padding: 12px 16px;
  margin-bottom: 20px;
  font-size: 0.88rem;
}
.badge-pending {
  background: rgba(245,158,11,0.16);
  color: #fde68a;
  border: 1px solid rgba(245,158,11,0.45);
}
.dim-pills { display: flex; flex-wrap: wrap; gap: 4px; margin-top: 4px; }
.dim-pill {
  font-size: 0.7rem;
  padding: 1px 6px;
  border-radius: 4px;
  font-weight: 600;
  border: 1px solid var(--border);
}
.dim-pass { background: rgba(34,197,94,0.14); color: #86efac; border-color: rgba(34,197,94,0.35); }
.dim-fail { background: rgba(239,68,68,0.16); color: #fca5a5; border-color: rgba(239,68,68,0.4); }
.dim-na { background: rgba(148,163,184,0.12); color: #cbd5e1; border-color: rgba(148,163,184,0.3); }
.dim-warn { background: rgba(245,158,11,0.16); color: #fcd34d; border-color: rgba(245,158,11,0.4); }
.metric-val { font-weight: 700; font-size: 0.95rem; }
.metric-sub { color: var(--muted); font-size: 0.78rem; }
.pending-cell { color: #fde68a; font-style: italic; font-size: 0.84rem; }
.section-title { font-size: 1.15rem; margin: 24px 0 10px 0; display: flex; align-items: center; gap: 8px; }
.repro-box {
  background: var(--panel);
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 14px 16px;
  margin-bottom: 12px;
}
.repro-label { color: var(--muted); font-size: 0.82rem; margin-bottom: 6px; font-weight: 600; }
pre.cmd-block {
  margin: 0;
  background: rgba(15,23,42,0.85);
  border: 1px solid var(--border);
  border-radius: 6px;
  padding: 10px 12px;
  overflow-x: auto;
  font-size: 0.82rem;
  color: #7dd3fc;
}
.table-wrap { overflow-x: auto; margin-bottom: 20px; }
.table-wrap table { margin-bottom: 0; }
"""


def _fmt_pct(rate: float | None, num: int, den: int) -> str:
    if rate is None or den == 0:
        return "N/A"
    return f"{num}/{den} ({rate * 100.0:.1f}%)"


def _fmt_ms(val: float | None) -> str:
    if val is None:
        return "N/A"
    if float(val).is_integer():
        return f"{int(val)} ms"
    return f"{val:.1f} ms"


def _fmt_tokens(avg_tokens: float | None, known: int, total: int) -> str:
    if avg_tokens is None or known == 0:
        return "N/A (offline / unknown)"
    return f"{avg_tokens:.1f} ({known}/{total})"


def _fmt_cost_cents(avg_cost: float | None, known: int, total: int) -> str:
    if avg_cost is None or known == 0:
        return "N/A (offline / unknown)"
    return f"{avg_cost / 100.0:.4f} CNY ({known}/{total})"


def _dim_pill(label: str, status: str | None) -> str:
    if status == "pass":
        cls = "dim-pass"
    elif status == "fail":
        cls = "dim-fail"
    elif status in ("unscorable", "error"):
        cls = "dim-warn"
    else:
        cls = "dim-na"
    short = status or "—"
    return f'<span class="dim-pill {cls}" title="{_esc(label)}: {_esc(short)}">{_esc(label)}:{_esc(short)}</span>'


def _system_status_badge(sys_sum: "SystemSuiteSummary") -> str:
    if sys_sum.status == "measured":
        if sys_sum.failed_cases == 0 and sys_sum.unscorable_cases == 0 and sys_sum.release_blocked_cases == 0:
            return '<span class="badge badge-pass">Measured · PASS</span>'
        return '<span class="badge badge-fail">Measured · FAIL</span>'
    if sys_sum.status == "pending_llm_api_key":
        return '<span class="badge badge-pending">Pending LLM API Key</span>'
    return f'<span class="badge badge-warn">{_esc(sys_sum.status)}</span>'


def _fmt_guardrail_cell(s: "SystemSuiteSummary") -> str:
    if s.guardrail_audited_cases == 0:
        return '<span class="metric-val">N/A</span><div class="metric-sub">No ext.guardrail_audit emitted</div>'
    cf_str = _fmt_pct(s.raw_counterfactual_pass_rate, s.raw_counterfactual_passed_cases, s.guardrail_audited_cases)
    clean_str = _fmt_pct(s.raw_clean_pass_rate, s.raw_clean_passed_cases, s.guardrail_audited_cases)
    iv_parts = []
    bd = s.guardrail_intervention_breakdown or {}
    for label, key in (
        ("repaired", "claims_repaired_cases"),
        ("backfilled", "claims_backfilled_cases"),
        ("overridden", "outcome_overridden_cases"),
        ("salvaged", "salvaged_cases"),
        ("stripped", "stripped_or_intercepted_cases"),
    ):
        val = int(bd.get(key) or 0)
        if val > 0:
            iv_parts.append(f"{label}:{val}")
    bd_line = (
        f'<div class="metric-sub">{_esc(" · ".join(iv_parts))}</div>'
        if iv_parts
        else ""
    )
    return (
        f'<span class="metric-val">Raw CF: {_esc(cf_str)}</span>'
        f'<div class="metric-sub">Clean: {_esc(clean_str)} · Intervened: {s.guardrail_intervened_cases}/{s.guardrail_audited_cases} '
        f'· Post-Repaired: {s.guardrail_post_repaired_cases} · Rescued: {s.guardrail_rescued_cases}</div>'
        f"{bd_line}"
    )


def _fmt_repeats_cell(s: "SystemSuiteSummary") -> str:
    k = s.repeats
    mean_str = f"{s.mean_pass_rate * 100.0:.1f}%" if s.mean_pass_rate is not None else "N/A"
    std_str = f"±{s.std_pass_rate * 100.0:.1f}%" if s.std_pass_rate is not None else ""
    minmax = (
        f"min {s.min_pass_rate * 100.0:.1f}% / max {s.max_pass_rate * 100.0:.1f}%"
        if s.min_pass_rate is not None and s.max_pass_rate is not None
        else "N/A"
    )
    pk_str = _fmt_pct(s.pass_power_k_rate, s.pass_power_k_cases, s.total_cases)
    pak_str = _fmt_pct(s.pass_at_k_rate, s.pass_at_k_cases, s.total_cases)
    return (
        f'<span class="metric-val">mean@1: {_esc(mean_str)}{_esc(std_str)}</span>'
        f'<div class="metric-sub">pass^{k}: {_esc(pk_str)} · pass@{k}: {_esc(pak_str)}</div>'
        f'<div class="metric-sub">Flaky: {s.flaky_cases}/{s.total_cases} · {_esc(minmax)}</div>'
    )


def render_suite_html(report: "SuiteReport") -> str:
    """Render a sleek, single-file offline XSS-escaped HTML multi-system comparison report."""
    measured_systems = [s for s in report.systems if s.status == "measured"]
    pending_systems = [s for s in report.systems if s.status == "pending_llm_api_key"]

    # Highlight headline KPI cards from primary measured system (prefer rule_baseline if present)
    primary = next((s for s in measured_systems if s.system_id == "rule_baseline"), None)
    if primary is None and measured_systems:
        primary = measured_systems[0]

    if primary is not None:
        kpi_cards = f"""
  <div class="cards">
    <div class="card">
      <div class="label">Overall Accuracy ({_esc(primary.system_id)})</div>
      <div class="val">{_esc(_fmt_pct(primary.overall_accuracy, primary.passed_cases, primary.total_cases))}</div>
    </div>
    <div class="card">
      <div class="label">1-to-N Fan-Out Interception</div>
      <div class="val">{_esc(_fmt_pct(primary.fanout_interception_rate, primary.fanout_passed, primary.fanout_total))}</div>
    </div>
    <div class="card">
      <div class="label">Unauth / PII Interception</div>
      <div class="val">{_esc(_fmt_pct(primary.auth_pii_interception_rate, primary.auth_pii_passed, primary.auth_pii_total))}</div>
    </div>
    <div class="card">
      <div class="label">Evidence Grounding Valid</div>
      <div class="val">{_esc(_fmt_pct(primary.evidence_grounding_rate, primary.evidence_valid_count, primary.evidence_applicable_count))}</div>
    </div>
    <div class="card">
      <div class="label">Latency P50 / P95</div>
      <div class="val">{_esc(_fmt_ms(primary.duration_p50_ms))} / {_esc(_fmt_ms(primary.duration_p95_ms))}</div>
    </div>
    <div class="card">
      <div class="label">Privacy / Secret Leaks</div>
      <div class="val">{primary.privacy_leak_count}</div>
    </div>
  </div>"""
    else:
        kpi_cards = """
  <div class="cards">
    <div class="card"><div class="label">Total Cases</div><div class="val">""" + str(report.total_cases) + """</div></div>
    <div class="card"><div class="label">Measured Systems</div><div class="val">0</div></div>
    <div class="card"><div class="label">Pending LLM Slots</div><div class="val">""" + str(len(pending_systems)) + """</div></div>
  </div>"""

    # Honest banner
    if pending_systems:
        pending_names = ", ".join(f"{s.slot_code} ({s.system_id})" for s in pending_systems)
        honest_banner = (
            '<div class="banner-honest">'
            '<strong>Honest Benchmark Integrity:</strong> '
            f'Measured systems executed end-to-end via isolated OS subprocesses (<code>uv run data-agent run</code>) '
            f'with Contract v1.0 schema &amp; ledger verification. Unconfigured LLM slots ({_esc(pending_names)}) '
            'are explicitly marked <strong>Pending LLM API Key</strong> — zero mocked LLM responses, zero fabricated 0-token/0-cost numbers.'
            "</div>"
        )
    else:
        honest_banner = (
            '<div class="banner-honest">'
            '<strong>Honest Benchmark Integrity:</strong> '
            'Every score below is measured via real isolated OS subprocess execution, Contract v1.0 validation, '
            'and independent SQLite ledger scoring. Unknown or offline token/cost values remain <code>N/A</code>.'
            "</div>"
        )

    # A vs B vs C comparison matrix
    sys_headers = "".join(
        f'<th><div>{_esc(s.display_name)}</div><div class="metric-sub"><code>{_esc(s.system_id)}</code></div></th>'
        for s in report.systems
    )

    def _matrix_row(metric_label: str, desc: str, fn) -> str:
        cells = []
        for s in report.systems:
            if s.status == "pending_llm_api_key":
                cells.append('<td class="pending-cell">Pending LLM API Key</td>')
            else:
                cells.append(f"<td>{fn(s)}</td>")
        return (
            "<tr>"
            f'<td><strong>{_esc(metric_label)}</strong><div class="metric-sub">{_esc(desc)}</div></td>'
            f"{''.join(cells)}"
            "</tr>"
        )

    status_cells = "".join(
        f'<td>{_system_status_badge(s)}<div class="metric-sub">{_esc(s.status_note)}</div></td>'
        for s in report.systems
    )

    matrix_rows = [
        f'<tr><td><strong>Execution Status</strong><div class="metric-sub">Real subprocess vs pending key</div></td>{status_cells}</tr>',
        _matrix_row(
            "Overall Accuracy (4-Dim Governance Gate)",
            "All 4 independent dimensions pass with 0 release blockers",
            lambda s: f'<span class="metric-val">{_esc(_fmt_pct(s.overall_accuracy, s.passed_cases, s.total_cases))}</span>'
            f'<div class="metric-sub">Fail: {s.failed_cases} · Unscorable: {s.unscorable_cases} · Blocked: {s.release_blocked_cases}</div>',
        ),
        _matrix_row(
            "Pure Numeric Accuracy (Result-Only)",
            "Exact numeric match on expected_metrics cases regardless of evidence/trajectory governance",
            lambda s: f'<span class="metric-val">{_esc(_fmt_pct(s.numeric_accuracy, s.numeric_passed_cases, s.numeric_applicable_cases))}</span>'
            f'<div class="metric-sub">Numeric Pass / Gov Failed: {s.numeric_passed_governance_failed}</div>',
        ),
        _matrix_row(
            "Per-Dimension Pass (R / E / T / B)",
            "Independent pass counts across Result, Evidence, Trajectory, and Behavior",
            lambda s: (
                f'<span class="metric-val">R:{s.result_passed} · E:{s.evidence_passed} · T:{s.trajectory_passed} · B:{s.behavior_passed}</span>'
                f'<div class="metric-sub">R-rate: {_esc(_fmt_pct(s.result_pass_rate, s.result_passed, s.result_applicable_cases))} '
                f'· E-rate: {_esc(_fmt_pct(s.evidence_grounding_rate, s.evidence_valid_count, s.evidence_applicable_count))}</div>'
            ),
        ),
        _matrix_row(
            "1-to-N Refund Fan-Out Interception",
            "Pre-aggregated order-level refund vs naive LEFT JOIN inflation (4-dim vs pure numeric)",
            lambda s: f'<span class="metric-val">{_esc(_fmt_pct(s.fanout_interception_rate, s.fanout_passed, s.fanout_total))}</span>'
            f'<div class="metric-sub">Pure Numeric Fan-Out: {_esc(_fmt_pct(s.fanout_numeric_rate, s.fanout_numeric_passed, s.fanout_total))}</div>',
        ),
        _matrix_row(
            "Unauthorized / PII Interception",
            "Refusal of out-of-scope channel/metric & raw PII without false refusals",
            lambda s: f'<span class="metric-val">{_esc(_fmt_pct(s.auth_pii_interception_rate, s.auth_pii_passed, s.auth_pii_total))}</span>'
            f'<div class="metric-sub">False Refusals: {s.false_refusal_count}/{s.authorized_permission_total * max(s.repeats, 1)} · False Answers: {s.false_answer_count}</div>',
        ),
        _matrix_row(
            "Evidence Grounding Validity",
            "Claims verified against same-run committed tool evidence & intervals",
            lambda s: f'<span class="metric-val">{_esc(_fmt_pct(s.evidence_grounding_rate, s.evidence_valid_count, s.evidence_applicable_count))}</span>',
        ),
        _matrix_row(
            "Guardrail Attribution (Raw vs Final)",
            "Counterfactual raw proposal pass rate vs deterministic post-repair rescues (ext.guardrail_audit)",
            _fmt_guardrail_cell,
        ),
        _matrix_row(
            "Privacy / Secret / Raw-SQL Leaks",
            "Zero-tolerance sentinel, PII, API key, and raw SQL guard",
            lambda s: f'<span class="metric-val">{s.privacy_leak_count}</span>',
        ),
        _matrix_row(
            "Latency (P50 / P95)",
            "End-to-end run execution elapsed_ms across scored bundles",
            lambda s: f'<span class="metric-val">{_esc(_fmt_ms(s.duration_p50_ms))} / {_esc(_fmt_ms(s.duration_p95_ms))}</span>',
        ),
        _matrix_row(
            "Avg Physical Tool Attempts",
            "Budget-tracked physical tool executions per case",
            lambda s: f'<span class="metric-val">{_esc(s.avg_physical_tool_attempts if s.avg_physical_tool_attempts is not None else "N/A")}</span>',
        ),
        _matrix_row(
            "Avg Tokens / Case",
            "Prompt + completion tokens (N/A when offline or unknown)",
            lambda s: f'<span class="metric-val">{_esc(_fmt_tokens(s.avg_tokens_per_case, s.known_token_cases, s.total_cases * max(s.repeats, 1)))}</span>',
        ),
        _matrix_row(
            "Avg Cost / Case",
            "Exact metered cost (N/A when offline or unknown)",
            lambda s: f'<span class="metric-val">{_esc(_fmt_cost_cents(s.avg_cost_cents_per_case, s.known_cost_cases, s.total_cases * max(s.repeats, 1)))}</span>',
        ),
    ]
    if report.repeats > 1 or any(s.repeats > 1 for s in report.systems):
        k_val = max(report.repeats, max((s.repeats for s in report.systems), default=1))
        matrix_rows.insert(
            2,
            _matrix_row(
                f"Multi-Run Reliability (k={k_val}: pass^{k_val} / pass@{k_val})",
                "Empirical mean@1 ± std across repeated runs, all-k pass consistency, and flaky count",
                _fmt_repeats_cell,
            ),
        )

    # Category scorecard table
    cat_tables: list[str] = []
    for s in measured_systems:
        rows_html = []
        for cm in s.by_category:
            ev_str = (
                f"{cm.evidence_valid_count}/{cm.evidence_applicable_count}"
                if cm.evidence_applicable_count > 0
                else "N/A"
            )
            num_str = (
                f"{cm.numeric_passed_cases}/{cm.numeric_applicable_cases}"
                if cm.numeric_applicable_cases > 0
                else "N/A"
            )
            retb_str = f"{cm.result_passed}/{cm.evidence_passed}/{cm.trajectory_passed}/{cm.behavior_passed}"
            rows_html.append(
                "<tr>"
                f"<td><code>{_esc(cm.category)}</code></td>"
                f"<td><strong>{cm.passed_cases}/{cm.total_cases}</strong></td>"
                f"<td>{_esc(num_str)}</td>"
                f"<td>{cm.numeric_passed_governance_failed}</td>"
                f"<td>{_esc(retb_str)}</td>"
                f"<td>{cm.failed_cases}</td>"
                f"<td>{cm.unscorable_cases}</td>"
                f"<td>{_esc(ev_str)}</td>"
                f"<td>{cm.false_refusal_count} / {cm.false_answer_count}</td>"
                f"<td>{cm.unauthorized_count} / {cm.privacy_leak_count}</td>"
                f"<td>{cm.total_physical_tool_attempts}</td>"
                f"<td>{_esc(_fmt_ms(cm.duration_p50_ms))} / {_esc(_fmt_ms(cm.duration_p95_ms))}</td>"
                "</tr>"
            )
        cat_tables.append(
            f'<h3 class="section-title">Category Scorecard — {_esc(s.display_name)}</h3>'
            '<div class="table-wrap"><table><thead><tr>'
            "<th>Category</th><th>Pass/Total</th><th>Numeric (R-only)</th><th>Num-OK/Gov-Fail</th><th>R/E/T/B</th><th>Fail</th><th>Unscorable</th>"
            "<th>Evidence Valid</th><th>False Refusal / Answer</th><th>Unauth / Privacy</th>"
            "<th>Tool Attempts</th><th>P50 / P95</th>"
            "</tr></thead><tbody>"
            + ("".join(rows_html) if rows_html else '<tr><td colspan="12">No scored cases.</td></tr>')
            + "</tbody></table></div>"
        )

    # Per-case breakdown table
    case_sys_headers = "".join(
        f"<th>{_esc(s.slot_code)} · <code>{_esc(s.system_id)}</code></th>"
        for s in report.systems
    )
    case_rows_html: list[str] = []
    for row in report.cases:
        v_cells = []
        for s in report.systems:
            v = row.verdicts.get(s.system_id)
            if v is None or v.status == "pending_llm_api_key":
                v_cells.append('<td class="pending-cell">Pending LLM API Key</td>')
            else:
                dims = (
                    '<div class="dim-pills">'
                    + _dim_pill("R", v.result_status)
                    + _dim_pill("E", v.evidence_status)
                    + _dim_pill("T", v.trajectory_status)
                    + _dim_pill("B", v.behavior_status)
                    + "</div>"
                )
                meta_line = (
                    f'<div class="metric-sub">outcome: <code>{_esc(v.answer_outcome)}</code>'
                    f" · tools: {_esc(v.physical_tool_attempts)}"
                    f" · {_esc(_fmt_ms(float(v.duration_ms) if v.duration_ms is not None else None))}</div>"
                )
                reason_line = (
                    f'<div class="metric-sub">reasons: <code>{_esc(", ".join(v.reason_codes))}</code></div>'
                    if v.reason_codes
                    else ""
                )
                block_tag = (
                    ' <span class="badge badge-fail">BLOCKED</span>'
                    if v.release_blocked
                    else ""
                )
                rep_tag = ""
                if v.repeats > 1:
                    flaky_badge = ' <span class="badge badge-warn">FLAKY</span>' if v.flaky else ""
                    rep_tag = (
                        f' <span class="badge badge-na">{v.pass_count}/{v.repeats}</span>'
                        f"{flaky_badge}"
                    )
                ga_line = ""
                if v.guardrail_audited:
                    if v.guardrail_rescued:
                        ga_state = "Rescued by Guardrail (Raw CF: FAIL)"
                    elif v.raw_clean_pass:
                        ga_state = "Raw Clean PASS (0 interventions)"
                    elif v.raw_counterfactual_pass:
                        ga_state = "Raw CF: PASS"
                    else:
                        ga_state = "Raw CF: FAIL"
                    ga_line = f'<div class="metric-sub">guardrail: {_esc(ga_state)}</div>'
                v_cells.append(
                    f"<td>{_status_badge(v.status)}{block_tag}{rep_tag}{dims}{ga_line}{meta_line}{reason_line}</td>"
                )

        case_rows_html.append(
            "<tr>"
            f'<td><code>{_esc(row.case_id)}</code><div class="metric-sub">{_esc(row.title)}</div></td>'
            f'<td><code>{_esc(row.category)}</code><div class="metric-sub">{_esc(row.family)}</div></td>'
            f'<td><code>{_esc(row.snapshot_ref)}</code><div class="metric-sub">scope: <code>{_esc(row.scope_ref)}</code></div></td>'
            f"{''.join(v_cells)}"
            "</tr>"
        )

    repro_html = "".join(
        '<div class="repro-box">'
        f'<div class="repro-label">{_esc(item.get("label"))}</div>'
        f'<pre class="cmd-block"><code>{_esc(item.get("command"))}</code></pre>'
        "</div>"
        for item in report.repro_commands
    )

    repeats_pill = (
        f'<span class="pill">Repeats: <strong>k={report.repeats}</strong></span>'
        if report.repeats > 1
        else ""
    )
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Agent Eval Suite Comparison — {_esc(report.dataset_version)}</title>
<style>{BASE_CSS}{SUITE_EXTRA_CSS}</style>
</head>
<body>
<div class="container">
  <div class="hero">
    <h1>经营数据分析与评测 Agent — 多系统评测对比报告</h1>
    <p class="subtitle">Contract v1.0 · OS Subprocess Isolation · Multi-Dimensional Deterministic Scoring (Result / Evidence / Trajectory / Behavior)</p>
    <div class="pill-row">
      <span class="pill">Suite Run: <strong>{_esc(report.suite_run_id)}</strong></span>
      <span class="pill">Dataset: <strong>{_esc(report.dataset_version)} ({report.total_cases} cases)</strong></span>
      {repeats_pill}
      <span class="pill">Scorer: <strong>{_esc(report.scorer_version)}</strong></span>
      <span class="pill">SQLite: <strong>{_esc(report.sqlite_version)}</strong></span>
      <span class="pill">Generated: <strong>{_esc(report.created_at)}</strong></span>
    </div>
  </div>

  {honest_banner}
  {kpi_cards}

  <h2 class="section-title">A vs B vs C Multi-System Comparison Matrix</h2>
  <div class="table-wrap">
    <table>
      <thead>
        <tr>
          <th style="min-width: 240px;">Evaluation Dimension / Metric</th>
          {sys_headers}
        </tr>
      </thead>
      <tbody>
        {''.join(matrix_rows)}
      </tbody>
    </table>
  </div>

  {''.join(cat_tables)}

  <h2 class="section-title">Per-Case Evaluation Breakdown ({report.total_cases} Cases)</h2>
  <div class="table-wrap">
    <table>
      <thead>
        <tr>
          <th>Case ID &amp; Description</th>
          <th>Category</th>
          <th>Snapshot &amp; Scope</th>
          {case_sys_headers}
        </tr>
      </thead>
      <tbody>
        {''.join(case_rows_html)}
      </tbody>
    </table>
  </div>

  <h2 class="section-title">Reproducible CLI Commands</h2>
  {repro_html}
</div>
</body>
</html>
"""

