"""Deterministic escaped static HTML report renderer derived strictly from result & events."""

from __future__ import annotations

from html import escape
import json
from typing import Any

from data_agent.time_money import ISO_CURRENCY_RE, Money


def _format_claim_value(claim: dict[str, Any]) -> str:
    """Format cent-denominated claims as exact yuan strings; serialize non-money claims cleanly."""
    value = claim.get("value")
    unit = claim.get("unit")
    currency = claim.get("currency")
    is_exact_int = isinstance(value, int) and not isinstance(value, bool)
    is_iso_currency = isinstance(currency, str) and bool(ISO_CURRENCY_RE.fullmatch(currency))

    if is_exact_int and (unit == "cents" or is_iso_currency):
        resolved_currency = currency if is_iso_currency else "CNY"
        return Money(amount_cents=value, currency=resolved_currency).format_yuan()
    return json.dumps(value, ensure_ascii=False)


def render_html_report(
    *,
    result: dict[str, Any],
    events: list[dict[str, Any]],
    manifest: dict[str, Any] | None = None,
) -> str:
    """Render a self-contained static HTML evidence report with clickable evidence anchors.

    All displayed values originate strictly from the verified result/events JSON objects;
    nothing is recalculated or generated freeform.
    """
    evidence_by_id: dict[str, dict[str, Any]] = {}
    for ev in events:
        payload = ev.get("payload") or {}
        for item in payload.get("evidence") or []:
            ev_id = item.get("evidence_id")
            if ev_id:
                evidence_by_id[str(ev_id)] = item

    run_id = escape(str(result.get("run_id", "")))
    raw_outcome = result.get("answer_outcome") if "answer_outcome" in result else result.get("outcome")
    outcome = escape("null" if raw_outcome is None else str(raw_outcome))
    exec_status = escape(str(result.get("execution_status") or (manifest or {}).get("execution_status") or ""))
    summary = escape(str(result.get("summary") or ""))

    claim_rows: list[str] = []
    for claim in result.get("claims") or []:
        ev_id = str(claim.get("evidence_id") or "")
        ev_link = f'<a href="#ev-{escape(ev_id)}">{escape(ev_id)}</a>' if ev_id else "-"
        val = escape(_format_claim_value(claim))
        cur = escape(str(claim.get("currency") or "-"))
        vk = escape(str(claim.get("value_key") or ""))
        kind = escape(str(claim.get("kind") or ""))
        claim_rows.append(
            f"<tr><td>{kind}</td><td><code>{vk}</code></td><td>{val}</td><td>{cur}</td><td>{ev_link}</td></tr>"
        )

    limitation_rows: list[str] = []
    for lim in result.get("limitations") or []:
        if isinstance(lim, dict):
            code = escape(str(lim.get("code") or "OTHER"))
            msg = escape(str(lim.get("message") or ""))
            ev_ids = lim.get("evidence_ids") or []
            if ev_ids:
                links = ", ".join(
                    f'<a href="#ev-{escape(str(eid))}">{escape(str(eid))}</a>' for eid in ev_ids
                )
                limitation_rows.append(f"<li><strong>[{code}]</strong> {msg} (evidence: {links})</li>")
            else:
                limitation_rows.append(f"<li><strong>[{code}]</strong> {msg}</li>")
        else:
            limitation_rows.append(f"<li>{escape(str(lim))}</li>")
    limitation_items = "".join(limitation_rows)

    evidence_blocks: list[str] = []
    for ev_id, item in sorted(evidence_by_id.items()):
        meta_parts = [
            f"metric={item.get('metric', '-')}",
            f"window=[{item.get('from', '-')}, {item.get('to', '-')})",
            f"coverage={item.get('coverage', '-')}",
            f"scope={item.get('scope_ref', '-')}",
            f"snapshot={str(item.get('snapshot_sha256', '-'))[:12]}",
        ]
        pretty_values = escape(json.dumps(item.get("values", {}), ensure_ascii=False, indent=2, sort_keys=True))
        evidence_blocks.append(
            f'<section id="ev-{escape(ev_id)}" class="evidence-card">'
            f"<h3>Evidence <code>{escape(ev_id)}</code></h3>"
            f"<p class=\"meta\">{escape(' | '.join(meta_parts))}</p>"
            f"<pre>{pretty_values}</pre>"
            "</section>"
        )

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<title>Data Agent Report - {run_id}</title>
<style>
  body {{ font-family: system-ui, -apple-system, sans-serif; margin: 24px; color: #1f2937; }}
  table {{ border-collapse: collapse; width: 100%; margin: 16px 0; }}
  th, td {{ border: 1px solid #d1d5db; padding: 8px 10px; text-align: left; }}
  th {{ background: #f3f4f6; }}
  .evidence-card {{ border: 1px solid #e5e7eb; border-radius: 6px; padding: 12px 16px; margin: 12px 0; }}
  .meta {{ color: #4b5563; font-size: 0.9em; }}
  pre {{ background: #f9fafb; padding: 10px; overflow-x: auto; font-size: 0.85em; }}
</style>
</head>
<body>
  <h1>Data Agent Evidence Report</h1>
  <p><strong>Run ID:</strong> <code>{run_id}</code> | <strong>Execution:</strong> <code>{exec_status}</code> | <strong>Outcome:</strong> <code>{outcome}</code></p>
  <p>{summary}</p>
  <h2>Verified Claims</h2>
  <table>
    <thead><tr><th>Kind</th><th>Value Key</th><th>Value</th><th>Currency</th><th>Evidence</th></tr></thead>
    <tbody>{''.join(claim_rows) or '<tr><td colspan="5">No verified claims.</td></tr>'}</tbody>
  </table>
  <h2>Limitations</h2>
  <ul>{limitation_items or '<li>None</li>'}</ul>
  <h2>Evidence Index</h2>
  {''.join(evidence_blocks) or '<p>No evidence recorded.</p>'}
</body>
</html>
"""
