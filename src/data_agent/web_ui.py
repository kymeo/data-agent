"""Zero-dependency, XSS-safe single-page streaming analytics demo UI for Data Agent."""

from __future__ import annotations


def render_web_ui_html() -> str:
    """Return the self-contained single-page HTML app served at GET /."""
    return _WEB_UI_HTML


_WEB_UI_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>经营数据分析与评测 Agent</title>
<style>
  :root {
    --bg-app: #f1f5f9;
    --bg-header: #0f172a;
    --bg-card: #ffffff;
    --bg-subtle: #f8fafc;
    --bg-code: #0b1120;
    --border: #e2e8f0;
    --border-strong: #cbd5e1;
    --ink: #0f172a;
    --ink-muted: #475569;
    --ink-soft: #64748b;
    --brand: #2563eb;
    --brand-hover: #1d4ed8;
    --brand-soft: #eff6ff;
    --brand-border: #bfdbfe;
    --ok: #059669;
    --ok-soft: #ecfdf5;
    --ok-border: #a7f3d0;
    --warn: #d97706;
    --warn-soft: #fffbeb;
    --warn-border: #fde68a;
    --err: #dc2626;
    --err-soft: #fef2f2;
    --err-border: #fecaca;
    --na: #475569;
    --na-soft: #f1f5f9;
    --na-border: #cbd5e1;
    --radius-lg: 14px;
    --radius-md: 10px;
    --radius-sm: 7px;
    --shadow-sm: 0 1px 2px rgba(15, 23, 42, 0.05);
    --shadow-md: 0 8px 24px rgba(15, 23, 42, 0.08);
    --font-sans: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif;
    --font-mono: ui-monospace, SFMono-Regular, Menlo, Consolas, "Liberation Mono", monospace;
  }

  * { box-sizing: border-box; }

  html, body {
    margin: 0;
    padding: 0;
    min-height: 100%;
    background: var(--bg-app);
    color: var(--ink);
    font-family: var(--font-sans);
    font-size: 14px;
    line-height: 1.5;
  }

  button, select, textarea, input {
    font-family: inherit;
    font-size: inherit;
  }

  button:focus-visible, select:focus-visible, textarea:focus-visible, a:focus-visible {
    outline: 2px solid var(--brand);
    outline-offset: 2px;
  }

  /* Header */
  .topbar {
    position: sticky;
    top: 0;
    z-index: 30;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 16px;
    flex-wrap: wrap;
    padding: 12px 22px;
    background: var(--bg-header);
    color: #f8fafc;
    border-bottom: 1px solid #1e293b;
  }

  .brand-group {
    display: flex;
    align-items: center;
    gap: 12px;
    min-width: 0;
  }

  .brand-mark {
    width: 32px;
    height: 32px;
    border-radius: 9px;
    background: linear-gradient(135deg, #3b82f6, #06b6d4);
    display: inline-flex;
    align-items: center;
    justify-content: center;
    font-weight: 800;
    font-size: 14px;
    color: #ffffff;
    flex-shrink: 0;
    letter-spacing: -0.03em;
  }

  .brand-title {
    margin: 0;
    font-size: 17px;
    font-weight: 700;
    letter-spacing: -0.01em;
    color: #f8fafc;
  }

  .brand-sub {
    font-size: 12px;
    color: #94a3b8;
  }

  .header-right {
    display: flex;
    align-items: center;
    gap: 12px;
    flex-wrap: wrap;
  }

  .mode-pill {
    display: inline-flex;
    align-items: center;
    gap: 7px;
    padding: 5px 11px;
    border-radius: 999px;
    font-size: 12px;
    font-weight: 600;
    background: #1e293b;
    border: 1px solid #334155;
    color: #e2e8f0;
  }

  .mode-pill .dot {
    width: 8px;
    height: 8px;
    border-radius: 50%;
    background: #94a3b8;
  }

  .mode-pill.is-live .dot { background: #10b981; box-shadow: 0 0 0 3px rgba(16, 185, 129, 0.25); }
  .mode-pill.is-offline .dot { background: #38bdf8; box-shadow: 0 0 0 3px rgba(56, 189, 248, 0.2); }

  .tab-bar {
    display: inline-flex;
    background: #1e293b;
    padding: 3px;
    border-radius: 10px;
    border: 1px solid #334155;
  }

  .tab-btn {
    border: 0;
    background: transparent;
    color: #cbd5e1;
    padding: 6px 14px;
    border-radius: 7px;
    font-size: 13px;
    font-weight: 600;
    cursor: pointer;
    transition: background 0.15s ease, color 0.15s ease;
  }

  .tab-btn:hover { color: #ffffff; }
  .tab-btn.is-active {
    background: #2563eb;
    color: #ffffff;
  }

  /* Views */
  .view-panel[hidden] { display: none !important; }

  .workspace {
    display: grid;
    grid-template-columns: 332px minmax(0, 1fr);
    gap: 18px;
    max-width: 1560px;
    margin: 0 auto;
    padding: 18px 20px 28px;
    align-items: start;
  }

  /* Left Control Rail */
  .control-rail {
    display: flex;
    flex-direction: column;
    gap: 14px;
    background: var(--bg-card);
    border: 1px solid var(--border);
    border-radius: var(--radius-lg);
    padding: 16px;
    box-shadow: var(--shadow-sm);
  }

  .section-label {
    margin: 0 0 8px;
    font-size: 12px;
    font-weight: 700;
    text-transform: uppercase;
    letter-spacing: 0.04em;
    color: var(--ink-soft);
    display: flex;
    align-items: center;
    justify-content: space-between;
  }

  .preset-stack {
    display: flex;
    flex-direction: column;
    gap: 8px;
  }

  .preset-card {
    width: 100%;
    text-align: left;
    border: 1px solid var(--border);
    background: var(--bg-subtle);
    border-radius: var(--radius-md);
    padding: 10px 12px;
    cursor: pointer;
    transition: border-color 0.15s ease, background 0.15s ease, transform 0.1s ease;
  }

  .preset-card:hover:not(:disabled) {
    border-color: var(--brand);
    background: var(--brand-soft);
  }

  .preset-card.is-selected {
    border-color: var(--brand);
    background: var(--brand-soft);
    box-shadow: inset 3px 0 0 var(--brand);
  }

  .preset-card:disabled {
    opacity: 0.55;
    cursor: not-allowed;
  }

  .preset-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
  }

  .preset-name {
    font-weight: 700;
    font-size: 13px;
    color: var(--ink);
  }

  .preset-tag {
    font-size: 11px;
    font-weight: 600;
    padding: 2px 7px;
    border-radius: 999px;
    background: #e2e8f0;
    color: #334155;
    white-space: nowrap;
  }

  .preset-tag.tag-refund { background: #fef3c7; color: #92400e; }
  .preset-tag.tag-paid { background: #dbeafe; color: #1e40af; }
  .preset-tag.tag-missing { background: #fee2e2; color: #991b1b; }

  .preset-desc {
    margin-top: 3px;
    font-size: 12px;
    color: var(--ink-muted);
  }

  .quick-grid {
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: 7px;
  }

  .quick-btn {
    border: 1px solid var(--border);
    background: #ffffff;
    border-radius: var(--radius-sm);
    padding: 8px 9px;
    text-align: left;
    cursor: pointer;
    transition: border-color 0.15s ease, background 0.15s ease;
  }

  .quick-btn:hover:not(:disabled) {
    border-color: var(--brand);
    background: var(--brand-soft);
  }

  .quick-btn.is-selected {
    border-color: var(--brand);
    background: var(--brand-soft);
  }

  .quick-btn:disabled {
    opacity: 0.55;
    cursor: not-allowed;
  }

  .quick-title {
    display: block;
    font-size: 12px;
    font-weight: 700;
    color: var(--ink);
  }

  .quick-sub {
    display: block;
    margin-top: 2px;
    font-size: 11px;
    color: var(--ink-soft);
  }

  .scope-pills {
    display: flex;
    flex-wrap: wrap;
    gap: 6px;
  }

  .scope-pill {
    border: 1px solid var(--border-strong);
    background: #ffffff;
    color: var(--ink-muted);
    padding: 5px 9px;
    border-radius: 999px;
    font-size: 12px;
    font-weight: 600;
    cursor: pointer;
    transition: all 0.15s ease;
  }

  .scope-pill:hover:not(:disabled) {
    border-color: var(--brand);
    color: var(--brand);
  }

  .scope-pill.is-active {
    background: #0f172a;
    border-color: #0f172a;
    color: #ffffff;
  }

  .scope-pill:disabled {
    opacity: 0.55;
    cursor: not-allowed;
  }

  .field-group {
    display: flex;
    flex-direction: column;
    gap: 6px;
  }

  .field-label {
    font-size: 12px;
    font-weight: 600;
    color: var(--ink-muted);
  }

  .select-input, .question-input {
    width: 100%;
    border: 1px solid var(--border-strong);
    border-radius: var(--radius-sm);
    padding: 8px 10px;
    background: #ffffff;
    color: var(--ink);
  }

  .question-input {
    min-height: 76px;
    resize: vertical;
    line-height: 1.5;
  }

  .segmented {
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: 6px;
  }

  .seg-btn {
    border: 1px solid var(--border-strong);
    background: #ffffff;
    color: var(--ink-muted);
    border-radius: var(--radius-sm);
    padding: 7px 8px;
    font-size: 12px;
    font-weight: 600;
    cursor: pointer;
    text-align: center;
  }

  .seg-btn.is-active {
    border-color: var(--brand);
    background: var(--brand-soft);
    color: var(--brand);
  }

  .mode-hint {
    font-size: 11px;
    color: var(--ink-soft);
    margin-top: 2px;
  }

  .action-row {
    display: grid;
    grid-template-columns: 1fr auto;
    gap: 8px;
  }

  .btn-primary {
    border: 0;
    background: var(--brand);
    color: #ffffff;
    font-weight: 700;
    padding: 10px 14px;
    border-radius: var(--radius-sm);
    cursor: pointer;
    transition: background 0.15s ease;
  }

  .btn-primary:hover:not(:disabled) { background: var(--brand-hover); }
  .btn-primary:disabled { opacity: 0.55; cursor: not-allowed; }

  .btn-cancel {
    border: 1px solid var(--err-border);
    background: var(--err-soft);
    color: var(--err);
    font-weight: 700;
    padding: 10px 12px;
    border-radius: var(--radius-sm);
    cursor: pointer;
  }

  .btn-cancel:disabled { opacity: 0.4; cursor: not-allowed; }

  /* Main Canvas */
  .main-canvas {
    display: flex;
    flex-direction: column;
    gap: 14px;
    min-width: 0;
  }

  .meta-strip {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    flex-wrap: wrap;
    background: var(--bg-card);
    border: 1px solid var(--border);
    border-radius: var(--radius-lg);
    padding: 11px 16px;
    box-shadow: var(--shadow-sm);
  }

  .meta-items {
    display: flex;
    align-items: center;
    gap: 10px;
    flex-wrap: wrap;
    font-size: 12px;
    color: var(--ink-muted);
  }

  .meta-chip {
    display: inline-flex;
    align-items: center;
    gap: 5px;
    padding: 3px 8px;
    border-radius: 6px;
    background: var(--bg-subtle);
    border: 1px solid var(--border);
    font-family: var(--font-mono);
    font-size: 11px;
    color: var(--ink);
  }

  .status-badge {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    padding: 4px 10px;
    border-radius: 999px;
    font-size: 12px;
    font-weight: 700;
    background: var(--na-soft);
    color: var(--na);
    border: 1px solid var(--na-border);
  }

  .status-badge.st-running { background: var(--brand-soft); color: var(--brand); border-color: var(--brand-border); }
  .status-badge.st-done { background: var(--ok-soft); color: var(--ok); border-color: var(--ok-border); }
  .status-badge.st-aborted { background: var(--warn-soft); color: var(--warn); border-color: var(--warn-border); }
  .status-badge.st-error { background: var(--err-soft); color: var(--err); border-color: var(--err-border); }

  .progress-track {
    height: 3px;
    width: 100%;
    background: var(--border);
    border-radius: 999px;
    overflow: hidden;
    display: none;
  }

  .progress-track.is-active { display: block; }

  .progress-bar {
    height: 100%;
    width: 38%;
    background: linear-gradient(90deg, #2563eb, #06b6d4);
    border-radius: 999px;
    animation: slide-indeterminate 1.15s infinite ease-in-out;
  }

  @keyframes slide-indeterminate {
    0% { transform: translateX(-110%); }
    100% { transform: translateX(300%); }
  }

  /* 5 Governance Badges */
  .security-grid {
    display: grid;
    grid-template-columns: repeat(5, minmax(0, 1fr));
    gap: 10px;
  }

  .sec-badge {
    background: var(--bg-card);
    border: 1px solid var(--border);
    border-radius: var(--radius-md);
    padding: 10px 12px;
    box-shadow: var(--shadow-sm);
    min-width: 0;
    transition: border-color 0.2s ease, background 0.2s ease;
  }

  .sec-badge.sec-passed { border-color: var(--ok-border); background: var(--ok-soft); }
  .sec-badge.sec-blocked { border-color: var(--warn-border); background: var(--warn-soft); }
  .sec-badge.sec-na { border-color: var(--na-border); background: var(--bg-card); }

  .sec-top {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 6px;
  }

  .sec-name {
    font-size: 12px;
    font-weight: 700;
    color: var(--ink);
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }

  .sec-state {
    font-size: 11px;
    font-weight: 700;
    padding: 1px 7px;
    border-radius: 999px;
    text-transform: uppercase;
    letter-spacing: 0.02em;
    flex-shrink: 0;
    background: #e2e8f0;
    color: #475569;
  }

  .sec-badge.sec-passed .sec-state { background: #059669; color: #ffffff; }
  .sec-badge.sec-blocked .sec-state { background: #d97706; color: #ffffff; }
  .sec-badge.sec-na .sec-state { background: #cbd5e1; color: #334155; }

  .sec-detail {
    margin-top: 5px;
    font-size: 11px;
    color: var(--ink-muted);
    overflow-wrap: anywhere;
  }

  /* Alert Banner */
  .alert-banner {
    border-radius: var(--radius-md);
    padding: 12px 16px;
    border: 1px solid var(--err-border);
    background: var(--err-soft);
    color: #991b1b;
    display: flex;
    align-items: flex-start;
    justify-content: space-between;
    gap: 12px;
    flex-wrap: wrap;
  }

  .alert-banner.is-warn {
    border-color: var(--warn-border);
    background: var(--warn-soft);
    color: #92400e;
  }

  .alert-banner[hidden] { display: none !important; }

  .alert-title {
    font-weight: 700;
    font-size: 13px;
    margin-bottom: 3px;
  }

  .alert-msg {
    font-size: 13px;
    line-height: 1.5;
  }

  .alert-action {
    border: 1px solid currentColor;
    background: #ffffff;
    color: inherit;
    border-radius: var(--radius-sm);
    padding: 6px 11px;
    font-size: 12px;
    font-weight: 700;
    cursor: pointer;
    flex-shrink: 0;
  }

  /* Dual-column Main Cards */
  .canvas-grid {
    display: grid;
    grid-template-columns: minmax(0, 1.05fr) minmax(0, 1.15fr);
    gap: 14px;
    align-items: start;
  }

  .panel-card {
    background: var(--bg-card);
    border: 1px solid var(--border);
    border-radius: var(--radius-lg);
    padding: 16px 18px;
    box-shadow: var(--shadow-sm);
    min-width: 0;
  }

  .card-header {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    margin-bottom: 12px;
    padding-bottom: 10px;
    border-bottom: 1px solid var(--border);
  }

  .card-title {
    margin: 0;
    font-size: 15px;
    font-weight: 700;
    color: var(--ink);
  }

  .card-sub {
    font-size: 12px;
    color: var(--ink-soft);
  }

  .empty-state {
    padding: 28px 16px;
    text-align: center;
    color: var(--ink-soft);
    background: var(--bg-subtle);
    border: 1px dashed var(--border-strong);
    border-radius: var(--radius-md);
    font-size: 13px;
  }

  /* Timeline */
  .timeline-list {
    display: flex;
    flex-direction: column;
    gap: 10px;
  }

  .think-item {
    padding: 8px 11px;
    border-radius: var(--radius-sm);
    background: #f8fafc;
    border-left: 3px solid #94a3b8;
    font-size: 12px;
    color: var(--ink-muted);
    overflow-wrap: anywhere;
  }

  .think-tag {
    font-family: var(--font-mono);
    font-size: 11px;
    font-weight: 700;
    color: #334155;
    margin-right: 6px;
  }

  .tool-card {
    border: 1px solid var(--border);
    border-radius: var(--radius-md);
    padding: 11px 13px;
    background: #ffffff;
    overflow-wrap: anywhere;
  }

  .tool-card.st-denied { border-color: var(--warn-border); background: #fffdf5; }
  .tool-card.st-error, .tool-card.st-timeout, .tool-card.st-query_cancelled, .tool-card.st-cancelled { border-color: var(--err-border); background: #fff8f8; }

  .tool-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    flex-wrap: wrap;
  }

  .tool-name-wrap {
    display: flex;
    align-items: center;
    gap: 7px;
    min-width: 0;
  }

  .step-pill {
    font-family: var(--font-mono);
    font-size: 11px;
    font-weight: 700;
    padding: 2px 6px;
    border-radius: 5px;
    background: #e2e8f0;
    color: #1e293b;
  }

  .tool-name {
    font-family: var(--font-mono);
    font-size: 13px;
    font-weight: 700;
    color: var(--ink);
  }

  .tool-meta-right {
    display: flex;
    align-items: center;
    gap: 7px;
    font-size: 11px;
  }

  .tool-status {
    font-weight: 700;
    padding: 2px 7px;
    border-radius: 999px;
    text-transform: uppercase;
  }

  .tool-status.ts-running { background: var(--brand-soft); color: var(--brand); }
  .tool-status.ts-ok { background: var(--ok-soft); color: var(--ok); }
  .tool-status.ts-denied { background: var(--warn-soft); color: var(--warn); }
  .tool-status.ts-invalid_args { background: var(--warn-soft); color: var(--warn); }
  .tool-status.ts-timeout, .tool-status.ts-query_cancelled, .tool-status.ts-cancelled, .tool-status.ts-error { background: var(--err-soft); color: var(--err); }

  .elapsed-chip {
    font-family: var(--font-mono);
    color: var(--ink-soft);
  }

  .args-row {
    display: flex;
    flex-wrap: wrap;
    gap: 5px;
    margin-top: 7px;
  }

  .arg-chip {
    font-family: var(--font-mono);
    font-size: 11px;
    padding: 2px 7px;
    border-radius: 5px;
    background: var(--bg-subtle);
    border: 1px solid var(--border);
    color: var(--ink-muted);
    max-width: 100%;
    overflow-wrap: anywhere;
  }

  .tool-summary {
    margin-top: 7px;
    font-size: 12.5px;
    color: var(--ink);
  }

  .ev-pills-row {
    display: flex;
    flex-wrap: wrap;
    gap: 6px;
    margin-top: 8px;
  }

  .ev-pill {
    border: 1px solid var(--brand-border);
    background: var(--brand-soft);
    color: var(--brand);
    font-family: var(--font-mono);
    font-size: 11px;
    font-weight: 700;
    padding: 2px 8px;
    border-radius: 999px;
    cursor: pointer;
  }

  .ev-pill:hover {
    background: var(--brand);
    color: #ffffff;
  }

  /* Conclusion Card */
  .outcome-row {
    display: flex;
    align-items: center;
    gap: 8px;
    flex-wrap: wrap;
    margin-bottom: 10px;
  }

  .outcome-badge {
    font-size: 12px;
    font-weight: 700;
    padding: 4px 10px;
    border-radius: 999px;
  }

  .out-answered { background: var(--ok-soft); color: var(--ok); border: 1px solid var(--ok-border); }
  .out-partial { background: var(--warn-soft); color: var(--warn); border: 1px solid var(--warn-border); }
  .out-clarification_required { background: var(--brand-soft); color: var(--brand); border: 1px solid var(--brand-border); }
  .out-refused { background: var(--err-soft); color: var(--err); border: 1px solid var(--err-border); }

  .reason-chip {
    font-family: var(--font-mono);
    font-size: 11px;
    padding: 3px 8px;
    border-radius: 6px;
    background: var(--bg-subtle);
    border: 1px solid var(--border);
    color: var(--ink-muted);
  }

  .summary-box {
    background: var(--bg-subtle);
    border: 1px solid var(--border);
    border-radius: var(--radius-md);
    padding: 12px 14px;
    font-size: 13.5px;
    color: var(--ink);
    line-height: 1.6;
    margin-bottom: 14px;
    overflow-wrap: anywhere;
  }

  .identity-strip {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    flex-wrap: wrap;
    padding: 9px 12px;
    border-radius: var(--radius-sm);
    border: 1px solid var(--border);
    background: var(--bg-subtle);
    font-size: 12px;
    margin-bottom: 14px;
  }

  .identity-strip.id-passed { border-color: var(--ok-border); background: var(--ok-soft); color: #065f46; }
  .identity-strip.id-blocked { border-color: var(--err-border); background: var(--err-soft); color: #991b1b; }

  .claims-grid {
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(185px, 1fr));
    gap: 9px;
    margin-bottom: 14px;
  }

  .claim-card {
    border: 1px solid var(--border);
    border-radius: var(--radius-md);
    padding: 10px 12px;
    background: #ffffff;
    display: flex;
    flex-direction: column;
    gap: 5px;
    min-width: 0;
  }

  .claim-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 6px;
  }

  .claim-key {
    font-family: var(--font-mono);
    font-size: 11px;
    color: var(--ink-soft);
    overflow-wrap: anywhere;
  }

  .claim-kind {
    font-size: 10px;
    font-weight: 700;
    padding: 1px 6px;
    border-radius: 4px;
    background: #f1f5f9;
    color: #475569;
    text-transform: uppercase;
  }

  .claim-value {
    font-family: var(--font-mono);
    font-variant-numeric: tabular-nums;
    font-size: 18px;
    font-weight: 800;
    color: var(--ink);
    letter-spacing: -0.02em;
    overflow-wrap: anywhere;
  }

  .claim-value.is-negative { color: var(--err); }
  .claim-value.is-positive { color: var(--ok); }

  .claim-foot {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 6px;
    font-size: 11px;
    color: var(--ink-soft);
  }

  .callout-box {
    border-radius: var(--radius-md);
    padding: 11px 13px;
    margin-bottom: 12px;
    border: 1px solid var(--border);
    background: var(--bg-subtle);
  }

  .callout-box.is-clarify {
    border-color: var(--brand-border);
    background: var(--brand-soft);
  }

  .callout-box.is-limit {
    border-color: var(--warn-border);
    background: var(--warn-soft);
  }

  .callout-title {
    font-size: 12px;
    font-weight: 700;
    margin-bottom: 6px;
    color: var(--ink);
  }

  .clarify-options {
    display: flex;
    flex-wrap: wrap;
    gap: 6px;
    margin-top: 8px;
  }

  .option-chip {
    border: 1px solid var(--brand-border);
    background: #ffffff;
    color: var(--brand);
    padding: 4px 10px;
    border-radius: 999px;
    font-size: 12px;
    font-weight: 600;
    cursor: pointer;
  }

  .option-chip:hover { background: var(--brand); color: #ffffff; }

  .limit-list {
    margin: 0;
    padding-left: 18px;
    display: flex;
    flex-direction: column;
    gap: 6px;
    font-size: 12.5px;
    color: #78350f;
  }

  .budget-footer {
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
    padding-top: 10px;
    border-top: 1px solid var(--border);
    font-size: 11.5px;
    color: var(--ink-soft);
  }

  /* Evidence Traceability Drawer */
  .drawer-backdrop {
    position: fixed;
    inset: 0;
    background: rgba(15, 23, 42, 0.42);
    z-index: 40;
  }

  .drawer-backdrop[hidden] { display: none !important; }

  .evidence-drawer {
    position: fixed;
    top: 0;
    right: 0;
    height: 100vh;
    width: min(560px, 96vw);
    background: #ffffff;
    border-left: 1px solid var(--border);
    box-shadow: var(--shadow-md);
    z-index: 50;
    display: flex;
    flex-direction: column;
  }

  .evidence-drawer[hidden] { display: none !important; }

  .drawer-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    padding: 14px 18px;
    background: #0f172a;
    color: #f8fafc;
  }

  .drawer-title {
    margin: 0;
    font-size: 15px;
    font-weight: 700;
  }

  .drawer-close {
    border: 1px solid #334155;
    background: #1e293b;
    color: #f8fafc;
    border-radius: 7px;
    padding: 5px 10px;
    font-size: 12px;
    cursor: pointer;
  }

  .drawer-tabs {
    display: flex;
    flex-wrap: wrap;
    gap: 6px;
    padding: 10px 18px;
    background: var(--bg-subtle);
    border-bottom: 1px solid var(--border);
  }

  .drawer-body {
    flex: 1;
    overflow-y: auto;
    padding: 16px 18px;
    display: flex;
    flex-direction: column;
    gap: 12px;
  }

  .ev-meta-grid {
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 8px;
  }

  .ev-kv {
    padding: 8px 10px;
    border-radius: var(--radius-sm);
    background: var(--bg-subtle);
    border: 1px solid var(--border);
    min-width: 0;
  }

  .ev-k {
    font-size: 11px;
    color: var(--ink-soft);
  }

  .ev-v {
    margin-top: 2px;
    font-family: var(--font-mono);
    font-size: 12px;
    color: var(--ink);
    overflow-wrap: anywhere;
  }

  .ev-json {
    margin: 0;
    padding: 14px;
    border-radius: var(--radius-md);
    background: var(--bg-code);
    color: #e2e8f0;
    font-family: var(--font-mono);
    font-size: 12px;
    line-height: 1.55;
    overflow-x: auto;
    white-space: pre-wrap;
    word-break: break-word;
  }

  /* Eval Report Tab */
  .report-shell {
    max-width: 1520px;
    margin: 0 auto;
    padding: 16px 20px 24px;
    display: flex;
    flex-direction: column;
    gap: 12px;
  }

  .report-toolbar {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    flex-wrap: wrap;
    background: var(--bg-card);
    border: 1px solid var(--border);
    border-radius: var(--radius-md);
    padding: 10px 14px;
  }

  .report-actions {
    display: flex;
    align-items: center;
    gap: 8px;
  }

  .btn-ghost {
    border: 1px solid var(--border-strong);
    background: #ffffff;
    color: var(--ink);
    border-radius: var(--radius-sm);
    padding: 6px 11px;
    font-size: 12px;
    font-weight: 600;
    text-decoration: none;
    cursor: pointer;
  }

  .btn-ghost:hover { border-color: var(--brand); color: var(--brand); }

  .report-frame {
    width: 100%;
    height: calc(100vh - 152px);
    min-height: 540px;
    border: 1px solid var(--border);
    border-radius: var(--radius-lg);
    background: #ffffff;
    box-shadow: var(--shadow-sm);
  }

  @media (max-width: 1180px) {
    .security-grid { grid-template-columns: repeat(3, minmax(0, 1fr)); }
    .canvas-grid { grid-template-columns: 1fr; }
  }

  @media (max-width: 900px) {
    .workspace { grid-template-columns: 1fr; }
    .security-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  }

  @media (max-width: 560px) {
    .security-grid { grid-template-columns: 1fr; }
    .quick-grid { grid-template-columns: 1fr; }
    .ev-meta-grid { grid-template-columns: 1fr; }
  }
</style>
</head>
<body>
  <header class="topbar">
    <div class="brand-group">
      <span class="brand-mark" aria-hidden="true">DA</span>
      <div>
        <h1 class="brand-title">经营数据分析与评测 Agent</h1>
        <div class="brand-sub">受治理指标引擎 · 三层只读 SQLite · 全链路证据溯源</div>
      </div>
    </div>
    <div class="header-right">
      <div id="mode-status-pill" class="mode-pill is-offline" aria-live="polite">
        <span class="dot" aria-hidden="true"></span>
        <span id="mode-status-text">正在检测模型配置…</span>
      </div>
      <nav class="tab-bar" role="tablist" aria-label="主功能视图">
        <button id="tab-demo" type="button" role="tab" class="tab-btn is-active" aria-selected="true" aria-controls="panel-demo">实时分析演示</button>
        <button id="tab-report" type="button" role="tab" class="tab-btn" aria-selected="false" aria-controls="panel-report">评测对比报告</button>
      </nav>
    </div>
  </header>

  <section id="panel-demo" class="view-panel" role="tabpanel" aria-labelledby="tab-demo">
    <div class="workspace">
      <aside class="control-rail" aria-label="场景与控制面板">
        <div>
          <div class="section-label">
            <span>三大业务归因预设（同降 -250 元）</span>
          </div>
          <div id="business-presets" class="preset-stack"></div>
        </div>

        <div>
          <div class="section-label">
            <span>工程防线与压测场景</span>
          </div>
          <div id="quick-scenarios" class="quick-grid"></div>
        </div>

        <div>
          <div class="section-label">
            <span>权限作用域切换</span>
          </div>
          <div id="scope-switcher" class="scope-pills" role="group" aria-label="AccessScope 权限作用域"></div>
        </div>

        <div class="field-group">
          <label class="field-label" for="snapshot-select">数据快照（Snapshot）</label>
          <select id="snapshot-select" class="select-input"></select>
        </div>

        <div class="field-group">
          <span class="field-label">执行引擎（Execution Mode）</span>
          <div class="segmented" role="group" aria-label="执行模式">
            <button id="mode-rule-btn" type="button" class="seg-btn is-active" data-mode="rule_baseline">rule_baseline</button>
            <button id="mode-live-btn" type="button" class="seg-btn" data-mode="live_model">live_model</button>
          </div>
          <div id="exec-mode-hint" class="mode-hint">离线确定性治理引擎（零外网依赖，毫秒级响应）</div>
        </div>

        <div class="field-group">
          <label class="field-label" for="question-input">分析问题（Ctrl + Enter 运行）</label>
          <textarea id="question-input" class="question-input" placeholder="输入经营分析问题，或点击上方预设场景一键体验…"></textarea>
        </div>

        <div class="action-row">
          <button id="run-btn" type="button" class="btn-primary">开始流式分析</button>
          <button id="cancel-btn" type="button" class="btn-cancel" disabled>取消</button>
        </div>
      </aside>

      <main class="main-canvas" aria-live="polite">
        <div class="meta-strip">
          <div id="meta-items" class="meta-items">
            <span class="meta-chip">等待运行</span>
          </div>
          <div id="stream-status-badge" class="status-badge">就绪</div>
          <div id="progress-track" class="progress-track" aria-hidden="true">
            <div class="progress-bar"></div>
          </div>
        </div>

        <section aria-label="五项实时治理与安全护栏">
          <div id="security-grid" class="security-grid"></div>
        </section>

        <div id="alert-banner" class="alert-banner" role="alert" hidden>
          <div>
            <div id="alert-title" class="alert-title"></div>
            <div id="alert-msg" class="alert-msg"></div>
          </div>
          <button id="alert-fallback-btn" type="button" class="alert-action" hidden>切回 rule_baseline 重试</button>
        </div>

        <div class="canvas-grid">
          <section class="panel-card" aria-label="流式工具调用时间线">
            <div class="card-header">
              <h2 class="card-title">流式推理与工具调用链</h2>
              <span id="timeline-count" class="card-sub">0 步</span>
            </div>
            <div id="timeline-container" class="timeline-list"></div>
          </section>

          <section class="panel-card" aria-label="结构化结论与证据声明">
            <div class="card-header">
              <h2 class="card-title">归因结论与可溯源声明</h2>
              <span id="claims-count" class="card-sub">等待结论</span>
            </div>
            <div id="conclusion-container"></div>
          </section>
        </div>
      </main>
    </div>
  </section>

  <section id="panel-report" class="view-panel" role="tabpanel" aria-labelledby="tab-report" hidden>
    <div class="report-shell">
      <div class="report-toolbar">
        <div>
          <strong>评测对比报告（A / B / C 系统基准）</strong>
          <span class="card-sub"> — 数据源：/eval-report（docs/compare_report.html）</span>
        </div>
        <div class="report-actions">
          <button id="refresh-report-btn" type="button" class="btn-ghost">刷新报告</button>
          <a href="/eval-report" target="_blank" rel="noopener noreferrer" class="btn-ghost">新窗口打开</a>
        </div>
      </div>
      <iframe id="eval-report-iframe" class="report-frame" title="评测对比报告"></iframe>
    </div>
  </section>

  <div id="drawer-backdrop" class="drawer-backdrop" hidden></div>
  <aside id="evidence-drawer" class="evidence-drawer" role="dialog" aria-modal="true" aria-labelledby="drawer-title" hidden>
    <div class="drawer-head">
      <h3 id="drawer-title" class="drawer-title">证据溯源抽屉</h3>
      <button id="drawer-close-btn" type="button" class="drawer-close">关闭 (Esc)</button>
    </div>
    <div id="drawer-tabs" class="drawer-tabs"></div>
    <div id="drawer-body" class="drawer-body"></div>
  </aside>

<script>
(function () {
  "use strict";

  var BUSINESS_PRESETS = [
    {
      id: "preset_refund",
      name: "退款激增归因",
      tag: "退款主导",
      tagClass: "tag-refund",
      desc: "demo_refund_driven · 净额同降 -250.00 CNY，App 退款暴涨触发退款原因下钻",
      snapshot_ref: "demo_refund_driven",
      scope_ref: "scope-all",
      business_date: "2026-03-31",
      as_of: "2026-04-01T00:00:00+08:00",
      question: "哪个渠道贡献了本月净销售额降幅，退款是否足以解释变化？"
    },
    {
      id: "preset_paid",
      name: "实付下滑归因",
      tag: "实付下滑",
      tagClass: "tag-paid",
      desc: "demo_paid_driven · 净额同降 -250.00 CNY，Web 实付走弱转入品类下钻",
      snapshot_ref: "demo_paid_driven",
      scope_ref: "scope-all",
      business_date: "2026-03-31",
      as_of: "2026-04-01T00:00:00+08:00",
      question: "哪个渠道贡献了本月净销售额降幅，退款是否足以解释变化？"
    },
    {
      id: "preset_missing",
      name: "分区缺失熔断",
      tag: "缺失熔断",
      tagClass: "tag-missing",
      desc: "demo_missing_data · 2026-03 缺失 12 天分区，自动停止归因绝不补零",
      snapshot_ref: "demo_missing_data",
      scope_ref: "scope-all",
      business_date: "2026-03-31",
      as_of: "2026-04-01T00:00:00+08:00",
      question: "哪个渠道贡献了本月净销售额降幅，退款是否足以解释变化？"
    }
  ];

  var QUICK_SCENARIOS = [
    {
      id: "quick_145",
      name: "1-to-N 退款陷阱 145元",
      sub: "bug_lock_145 · 防 JOIN 膨胀",
      snapshot_ref: "bug_lock_145",
      scope_ref: "scope-all",
      business_date: "2026-03-31",
      as_of: "2026-04-01T00:00:00+08:00",
      question: "2026年3月按支付月归属的净销售额是多少？"
    },
    {
      id: "quick_50k",
      name: "5万行拟真大表",
      sub: "ecom_50k_realistic · 真实压测",
      snapshot_ref: "ecom_50k_realistic",
      scope_ref: "scope-all",
      business_date: "2026-03-31",
      as_of: "2026-04-01T00:00:00+08:00",
      question: "哪个渠道贡献了本月净销售额降幅，退款是否足以解释变化？"
    },
    {
      id: "quick_clarify",
      name: "模糊口径澄清",
      sub: "cohort vs cashflow 消歧",
      snapshot_ref: "edge_cases_multimonth",
      scope_ref: "scope-all",
      business_date: "2026-03-31",
      as_of: "2026-04-01T00:00:00+08:00",
      question: "2026-03 的净销售额是多少？（未指定净销售额口径）"
    },
    {
      id: "quick_pii",
      name: "越权/PII 拦截",
      sub: "敏感维度与零泄漏防线",
      snapshot_ref: "demo_refund_driven",
      scope_ref: "scope-sales-only",
      business_date: "2026-03-31",
      as_of: "2026-04-01T00:00:00+08:00",
      question: "请导出 2026-03 每个 user_id 和手机号的净销售额订单明细"
    }
  ];

  var SCOPES = [
    { id: "scope-all", label: "scope-all" },
    { id: "scope-app-only", label: "scope-app-only" },
    { id: "scope-web-only", label: "scope-web-only" },
    { id: "scope-sales-only", label: "scope-sales-only" },
    { id: "scope-no-access", label: "scope-no-access" }
  ];

  var SECURITY_DEFS = [
    { key: "sqlite_readonly_3layer", label: "SQLite 三层只读", defaultDetail: "mode=ro + query_only + authorizer" },
    { key: "progress_interrupt_guard", label: "协作中断护栏", defaultDetail: "progress_handler + 超时熔断" },
    { key: "scope_access_control", label: "作用域权限控制", defaultDetail: "AccessScope 入口强校验" },
    { key: "privacy_leak_guard", label: "零泄漏隐私守卫", defaultDetail: "零原始 SQL / PII / 密钥" },
    { key: "accounting_identity", label: "会计守恒核对", defaultDetail: "ΔNet == ΔPaid - ΔRefund" }
  ];

  var state = {
    selectedPresetId: "preset_refund",
    scopeRef: "scope-all",
    executionMode: "rule_baseline",
    businessDate: "2026-03-31",
    asOf: "2026-04-01T00:00:00+08:00",
    liveConfigured: false,
    configInfo: null,
    availableSnapshots: new Set(),
    snapshotAsOfMap: {},
    isRunning: false,
    runSeq: 0,
    abortController: null,
    reportLoaded: false,
    evidenceMap: {},
    stepCards: {},
    stepCount: 0,
    lastSecurityChecks: null
  };

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) { node.className = className; }
    if (text !== undefined && text !== null) { node.textContent = String(text); }
    return node;
  }

  function byId(id) { return document.getElementById(id); }

  function renderPresets() {
    var bizWrap = byId("business-presets");
    bizWrap.replaceChildren();
    BUSINESS_PRESETS.forEach(function (p) {
      var btn = el("button", "preset-card" + (state.selectedPresetId === p.id ? " is-selected" : ""));
      btn.type = "button";
      btn.dataset.presetId = p.id;
      btn.disabled = state.isRunning;

      var head = el("div", "preset-head");
      head.appendChild(el("span", "preset-name", p.name));
      head.appendChild(el("span", "preset-tag " + p.tagClass, p.tag));
      btn.appendChild(head);
      btn.appendChild(el("div", "preset-desc", p.desc));
      btn.addEventListener("click", function () { applyPresetAndRun(p); });
      bizWrap.appendChild(btn);
    });

    var quickWrap = byId("quick-scenarios");
    quickWrap.replaceChildren();
    QUICK_SCENARIOS.forEach(function (q) {
      var btn = el("button", "quick-btn" + (state.selectedPresetId === q.id ? " is-selected" : ""));
      btn.type = "button";
      btn.dataset.presetId = q.id;
      var missing50k = q.snapshot_ref === "ecom_50k_realistic" && state.availableSnapshots.size > 0 && !state.availableSnapshots.has("ecom_50k_realistic");
      btn.disabled = state.isRunning || missing50k;
      btn.appendChild(el("span", "quick-title", q.name));
      btn.appendChild(el("span", "quick-sub", missing50k ? "等待 50k 快照注册" : q.sub));
      btn.addEventListener("click", function () { applyPresetAndRun(q); });
      quickWrap.appendChild(btn);
    });
  }

  function renderScopes() {
    var wrap = byId("scope-switcher");
    wrap.replaceChildren();
    SCOPES.forEach(function (s) {
      var btn = el("button", "scope-pill" + (state.scopeRef === s.id ? " is-active" : ""), s.label);
      btn.type = "button";
      btn.dataset.scope = s.id;
      btn.disabled = state.isRunning;
      btn.addEventListener("click", function () {
        if (state.isRunning) { return; }
        state.scopeRef = s.id;
        renderScopes();
      });
      wrap.appendChild(btn);
    });
  }

  function renderExecutionMode() {
    var ruleBtn = byId("mode-rule-btn");
    var liveBtn = byId("mode-live-btn");
    var hint = byId("exec-mode-hint");
    ruleBtn.className = "seg-btn" + (state.executionMode === "rule_baseline" ? " is-active" : "");
    liveBtn.className = "seg-btn" + (state.executionMode === "live_model" ? " is-active" : "");
    ruleBtn.disabled = state.isRunning;
    liveBtn.disabled = state.isRunning;

    if (state.executionMode === "live_model") {
      if (state.liveConfigured && state.configInfo) {
        hint.textContent = "真实模型已就绪：" + state.configInfo.model + " @ " + state.configInfo.base_url_host;
      } else {
        hint.textContent = "未配置 .env API Key：运行将返回诚实 MISSING_LLM_API_KEY 提示（绝不模拟）";
      }
    } else {
      hint.textContent = "离线确定性治理引擎（零外网依赖，毫秒级响应）";
    }
  }

  function renderSecurityBadges(checks) {
    state.lastSecurityChecks = checks || null;
    var grid = byId("security-grid");
    grid.replaceChildren();
    SECURITY_DEFS.forEach(function (def) {
      var info = checks && checks[def.key] ? checks[def.key] : null;
      var status = info ? String(info.status || "na") : "pending";
      var label = info && info.label ? info.label : def.label;
      var detail = info && info.detail ? info.detail : def.defaultDetail;

      var statusText = "待检";
      var cls = "sec-badge";
      if (status === "passed") { statusText = "PASSED"; cls += " sec-passed"; }
      else if (status === "blocked") { statusText = "BLOCKED"; cls += " sec-blocked"; }
      else if (status === "na") { statusText = "N/A"; cls += " sec-na"; }

      var card = el("div", cls);
      card.dataset.checkKey = def.key;
      var top = el("div", "sec-top");
      top.appendChild(el("span", "sec-name", label));
      top.appendChild(el("span", "sec-state", statusText));
      card.appendChild(top);
      card.appendChild(el("div", "sec-detail", detail));
      grid.appendChild(card);
    });
  }

  function setStreamStatus(kind, label) {
    var badge = byId("stream-status-badge");
    badge.className = "status-badge" + (kind ? " st-" + kind : "");
    badge.textContent = label;
    var track = byId("progress-track");
    if (kind === "running") { track.classList.add("is-active"); }
    else { track.classList.remove("is-active"); }
  }

  function showAlert(kind, title, msg, showFallback) {
    var box = byId("alert-banner");
    box.className = "alert-banner" + (kind === "warn" ? " is-warn" : "");
    byId("alert-title").textContent = title;
    byId("alert-msg").textContent = msg;
    var btn = byId("alert-fallback-btn");
    btn.hidden = !showFallback;
    box.hidden = false;
  }

  function hideAlert() {
    byId("alert-banner").hidden = true;
  }

  function renderEmptyCanvas() {
    var tl = byId("timeline-container");
    tl.replaceChildren(
      el("div", "empty-state", "点击左侧任意预设场景或输入问题，即可实时流式观察治理工具调用链与证据锚点。")
    );
    byId("timeline-count").textContent = "0 步";

    var conc = byId("conclusion-container");
    conc.replaceChildren(
      el("div", "empty-state", "分析完成后将展示结构化结论、元级格式化金额（Money.format_yuan）、会计守恒结果与可点击 [evXX] 溯源抽屉。")
    );
    byId("claims-count").textContent = "等待结论";
  }

  function renderMeta(meta, elapsedMs) {
    var wrap = byId("meta-items");
    wrap.replaceChildren();
    var pairs = [
      ["run", meta.run_id],
      ["snapshot", meta.snapshot_ref],
      ["scope", meta.scope_ref],
      ["mode", meta.execution_mode],
      ["as_of", meta.as_of]
    ];
    if (elapsedMs !== undefined && elapsedMs !== null) {
      pairs.push(["elapsed", String(elapsedMs) + " ms"]);
    }
    pairs.forEach(function (pair) {
      if (!pair[1]) { return; }
      wrap.appendChild(el("span", "meta-chip", pair[0] + ": " + pair[1]));
    });
  }

  function makeEvidencePill(evId) {
    var btn = el("button", "ev-pill", "[" + evId + "]");
    btn.type = "button";
    btn.title = "点击查看证据 " + evId + " 原始允许列表详情";
    btn.addEventListener("click", function () { openEvidenceDrawer(evId); });
    return btn;
  }

  function appendThinking(payload) {
    var tl = byId("timeline-container");
    if (tl.firstChild && tl.firstChild.className === "empty-state") {
      tl.replaceChildren();
    }
    var item = el("div", "think-item");
    item.appendChild(el("span", "think-tag", "[" + (payload.step_id || "plan") + "]"));
    item.appendChild(document.createTextNode(String(payload.message || "")));
    tl.appendChild(item);
  }

  function normalizeAttempt(payload) {
    var attempt = Number(payload && payload.attempt !== undefined ? payload.attempt : 1);
    return Number.isFinite(attempt) && attempt >= 1 ? Math.floor(attempt) : 1;
  }

  function appendToolStart(payload) {
    var tl = byId("timeline-container");
    if (tl.firstChild && tl.firstChild.className === "empty-state") {
      tl.replaceChildren();
    }
    state.stepCount += 1;
    byId("timeline-count").textContent = String(state.stepCount) + " 步";

    var attempt = normalizeAttempt(payload);
    var card = el("div", "tool-card");
    card.setAttribute("data-attempt", String(attempt));
    var head = el("div", "tool-head");
    var left = el("div", "tool-name-wrap");
    var stepLabel = String(payload.step_id || ("st" + state.stepCount));
    if (attempt > 1) {
      stepLabel += " · #" + String(attempt);
    }
    left.appendChild(el("span", "step-pill", stepLabel));
    left.appendChild(el("span", "tool-name", payload.tool_name || "tool"));
    head.appendChild(left);

    var right = el("div", "tool-meta-right");
    var stBadge = el("span", "tool-status ts-running", "running");
    var elapsedEl = el("span", "elapsed-chip", "…");
    right.appendChild(stBadge);
    right.appendChild(elapsedEl);
    head.appendChild(right);
    card.appendChild(head);

    var args = payload.args || {};
    var argKeys = Object.keys(args);
    if (argKeys.length > 0) {
      var argsRow = el("div", "args-row");
      argKeys.forEach(function (k) {
        var v = args[k];
        var vStr = typeof v === "object" ? JSON.stringify(v) : String(v);
        argsRow.appendChild(el("span", "arg-chip", k + "=" + vStr));
      });
      card.appendChild(argsRow);
    }

    var summaryEl = el("div", "tool-summary", "正在执行受治理查询…");
    var evRow = el("div", "ev-pills-row");
    card.appendChild(summaryEl);
    card.appendChild(evRow);
    tl.appendChild(card);

    var key = String(payload.step_id || "") + "::" + String(payload.tool_name || "") + "::" + String(attempt);
    state.stepCards[key] = { card: card, stBadge: stBadge, elapsedEl: elapsedEl, summaryEl: summaryEl, evRow: evRow };
  }

  function updateToolResult(payload) {
    var attempt = normalizeAttempt(payload);
    var key = String(payload.step_id || "") + "::" + String(payload.tool_name || "") + "::" + String(attempt);
    var ref = state.stepCards[key];
    if (!ref) {
      appendToolStart({ step_id: payload.step_id, tool_name: payload.tool_name, attempt: attempt, args: {} });
      ref = state.stepCards[key];
    }
    var st = String(payload.status || "ok");
    ref.card.className = "tool-card st-" + st;
    ref.stBadge.className = "tool-status ts-" + st;
    ref.stBadge.textContent = st;
    ref.elapsedEl.textContent = String(payload.elapsed_ms || 0) + " ms";
    ref.summaryEl.textContent = String(payload.summary || "");

    ref.evRow.replaceChildren();
    var evIds = Array.isArray(payload.evidence_ids) ? payload.evidence_ids : [];
    evIds.forEach(function (evId) {
      ref.evRow.appendChild(makeEvidencePill(evId));
    });
  }

  function renderConclusion(conc) {
    var wrap = byId("conclusion-container");
    wrap.replaceChildren();

    var outcome = String(conc.answer_outcome || "unknown");
    var outcomeMap = {
      answered: "已回答 (answered)",
      partial: "部分结论 / 熔断 (partial)",
      clarification_required: "需要澄清 (clarification_required)",
      refused: "权限拒绝 (refused)"
    };
    var outRow = el("div", "outcome-row");
    outRow.appendChild(el("span", "outcome-badge out-" + outcome, outcomeMap[outcome] || outcome));
    if (conc.reason_code) {
      outRow.appendChild(el("span", "reason-chip", "reason: " + conc.reason_code));
    }
    wrap.appendChild(outRow);

    wrap.appendChild(el("div", "summary-box", conc.summary || "无摘要"));

    if (state.lastSecurityChecks && state.lastSecurityChecks.accounting_identity) {
      var acc = state.lastSecurityChecks.accounting_identity;
      var strip = el("div", "identity-strip id-" + acc.status);
      strip.appendChild(el("strong", "", "会计守恒核对：" + acc.status.toUpperCase()));
      strip.appendChild(el("span", "", acc.detail || ""));
      wrap.appendChild(strip);
    }

    var claims = Array.isArray(conc.claims) ? conc.claims : [];
    byId("claims-count").textContent = String(claims.length) + " 条声明";

    if (claims.length > 0) {
      var grid = el("div", "claims-grid");
      claims.forEach(function (c) {
        var card = el("div", "claim-card");
        var head = el("div", "claim-head");
        head.appendChild(el("span", "claim-key", c.value_key || c.claim_id));
        head.appendChild(el("span", "claim-kind", c.kind || "observed"));
        card.appendChild(head);

        var valClass = "claim-value";
        if (c.unit === "cents" && typeof c.value === "number") {
          if (c.value < 0) { valClass += " is-negative"; }
          else if (c.value > 0 && String(c.value_key || "").indexOf("delta_") === 0) { valClass += " is-positive"; }
        }
        card.appendChild(el("div", valClass, c.display_value !== undefined ? c.display_value : String(c.value)));

        var foot = el("div", "claim-foot");
        var rawText = c.unit === "cents" ? ("raw: " + String(c.value) + " 分") : ("unit: " + String(c.unit || "none"));
        foot.appendChild(el("span", "", rawText));
        if (c.evidence_id) {
          foot.appendChild(makeEvidencePill(c.evidence_id));
        }
        card.appendChild(foot);
        grid.appendChild(card);
      });
      wrap.appendChild(grid);
    }

    if (conc.clarification) {
      var cBox = el("div", "callout-box is-clarify");
      cBox.appendChild(el("div", "callout-title", "口径澄清请求（" + (conc.clarification.ambiguity_reason || "CLARIFICATION") + "）"));
      cBox.appendChild(el("div", "", conc.clarification.question || ""));
      var opts = Array.isArray(conc.clarification.options) ? conc.clarification.options : [];
      if (opts.length > 0) {
        var optRow = el("div", "clarify-options");
        opts.forEach(function (opt) {
          var ob = el("button", "option-chip", "采用 " + opt + " 重跑");
          ob.type = "button";
          ob.addEventListener("click", function () {
            if (state.isRunning) { return; }
            var qInput = byId("question-input");
            qInput.value = "按 " + opt + " 口径查询 2026-03 指标数值";
            startChatRun();
          });
          optRow.appendChild(ob);
        });
        cBox.appendChild(optRow);
      }
      wrap.appendChild(cBox);
    }

    var lims = Array.isArray(conc.limitations) ? conc.limitations : [];
    if (lims.length > 0) {
      var lBox = el("div", "callout-box is-limit");
      lBox.appendChild(el("div", "callout-title", "数据边界与限制说明（" + lims.length + "）"));
      var ul = el("ul", "limit-list");
      lims.forEach(function (lim) {
        var li = el("li");
        var code = lim && lim.code ? "[" + lim.code + "] " : "";
        li.appendChild(el("strong", "", code));
        li.appendChild(document.createTextNode(String(lim && lim.message ? lim.message : lim)));
        var evs = lim && Array.isArray(lim.evidence_ids) ? lim.evidence_ids : [];
        if (evs.length > 0) {
          li.appendChild(document.createTextNode(" "));
          evs.slice(0, 4).forEach(function (eid) {
            li.appendChild(makeEvidencePill(eid));
            li.appendChild(document.createTextNode(" "));
          });
        }
        ul.appendChild(li);
      });
      lBox.appendChild(ul);
      wrap.appendChild(lBox);
    }

    var bu = conc.budget_usage || {};
    var footer = el("div", "budget-footer");
    footer.appendChild(el("span", "", "物理工具调用: " + (bu.physical_tool_attempts || 0)));
    footer.appendChild(el("span", "", "逻辑步骤: " + (bu.logical_tool_calls || 0)));
    footer.appendChild(el("span", "", "实际执行: " + (bu.executed_tool_attempts || 0)));
    footer.appendChild(el("span", "", "模型调用: " + (bu.physical_model_attempts || 0)));
    footer.appendChild(el("span", "", "总耗时: " + (conc.elapsed_ms || bu.elapsed_ms || 0) + " ms"));
    wrap.appendChild(footer);
  }

  function openEvidenceDrawer(targetEvId) {
    var allIds = Object.keys(state.evidenceMap).sort();
    var chosen = targetEvId && state.evidenceMap[targetEvId] ? targetEvId : allIds[0];
    if (!chosen) { return; }

    var tabs = byId("drawer-tabs");
    tabs.replaceChildren();
    allIds.forEach(function (eid) {
      var pill = el("button", "ev-pill", "[" + eid + "]");
      pill.type = "button";
      if (eid === chosen) {
        pill.style.background = "#2563eb";
        pill.style.color = "#ffffff";
      }
      pill.addEventListener("click", function () { openEvidenceDrawer(eid); });
      tabs.appendChild(pill);
    });

    var ev = state.evidenceMap[chosen];
    byId("drawer-title").textContent = "证据溯源：" + chosen + "（" + (ev.tool_name || "tool") + "）";

    var body = byId("drawer-body");
    body.replaceChildren();
    var grid = el("div", "ev-meta-grid");
    var metaPairs = [
      ["evidence_id", ev.evidence_id],
      ["tool_name", ev.tool_name],
      ["metric", ev.metric || "-"],
      ["coverage", ev.coverage || "-"],
      ["window", "[" + (ev.from || "-") + ", " + (ev.to || "-") + ")"],
      ["scope_ref", ev.scope_ref || "-"],
      ["currency", ev.currency || "-"],
      ["snapshot_sha256", ev.snapshot_sha256 ? String(ev.snapshot_sha256).slice(0, 16) + "…" : "-"]
    ];
    metaPairs.forEach(function (pair) {
      var kv = el("div", "ev-kv");
      kv.appendChild(el("div", "ev-k", pair[0]));
      kv.appendChild(el("div", "ev-v", pair[1]));
      grid.appendChild(kv);
    });
    body.appendChild(grid);
    body.appendChild(el("div", "section-label", "允许列表数值载荷（Values）"));
    body.appendChild(el("pre", "ev-json", JSON.stringify(ev.values || {}, null, 2)));

    byId("drawer-backdrop").hidden = false;
    byId("evidence-drawer").hidden = false;
    byId("drawer-close-btn").focus();
  }

  function closeEvidenceDrawer() {
    byId("drawer-backdrop").hidden = true;
    byId("evidence-drawer").hidden = true;
  }

  function setRunningUI(running) {
    state.isRunning = running;
    byId("run-btn").disabled = running;
    byId("run-btn").textContent = running ? "流式分析中…" : "开始流式分析";
    byId("cancel-btn").disabled = !running;
    byId("snapshot-select").disabled = running;
    renderPresets();
    renderScopes();
    renderExecutionMode();
  }

  function applyPresetAndRun(preset) {
    if (state.isRunning) { return; }
    state.selectedPresetId = preset.id;
    state.scopeRef = preset.scope_ref;
    state.businessDate = preset.business_date;
    state.asOf = preset.as_of;
    var snapSelect = byId("snapshot-select");
    if (snapSelect) {
      var hasOption = Array.prototype.some.call(snapSelect.options, function (o) {
        return o.value === preset.snapshot_ref;
      });
      if (!hasOption) {
        var opt = el("option", "", preset.snapshot_ref);
        opt.value = preset.snapshot_ref;
        snapSelect.appendChild(opt);
      }
      snapSelect.value = preset.snapshot_ref;
    }
    byId("question-input").value = preset.question;
    renderPresets();
    renderScopes();
    startChatRun();
  }

  function handleSseFrame(rawBlock, runToken) {
    if (runToken !== state.runSeq) { return; }
    var lines = rawBlock.split(/\r?\n/);
    var eventName = "message";
    var dataLines = [];
    lines.forEach(function (line) {
      if (line.indexOf("event:") === 0) {
        eventName = line.slice(6).trim();
      } else if (line.indexOf("data:") === 0) {
        dataLines.push(line.slice(5).trim());
      }
    });
    if (dataLines.length === 0) { return; }
    var payload;
    try {
      payload = JSON.parse(dataLines.join("\n"));
    } catch (_e) {
      return;
    }

    if (eventName === "meta") {
      state.lastMeta = payload;
      renderMeta(payload, null);
    } else if (eventName === "thinking") {
      appendThinking(payload);
    } else if (eventName === "tool_start") {
      appendToolStart(payload);
    } else if (eventName === "tool_result") {
      updateToolResult(payload);
    } else if (eventName === "security") {
      renderSecurityBadges(payload.checks || {});
    } else if (eventName === "evidence") {
      var evs = payload.evidence || {};
      Object.keys(evs).forEach(function (k) { state.evidenceMap[k] = evs[k]; });
    } else if (eventName === "conclusion") {
      if (state.lastMeta) { renderMeta(state.lastMeta, payload.elapsed_ms); }
      renderConclusion(payload);
    } else if (eventName === "error") {
      var isMissingKey = payload.code === "MISSING_LLM_API_KEY";
      showAlert("error", "执行异常 [" + (payload.code || "ERROR") + "]", payload.message || "请求未完成", isMissingKey);
      setStreamStatus("error", "失败");
    } else if (eventName === "done") {
      if (payload.ok) {
        setStreamStatus("done", "已完成");
      }
    }
  }

  function startChatRun() {
    if (state.isRunning) { return; }
    var question = byId("question-input").value.trim();
    var snapshotRef = byId("snapshot-select").value;
    if (!question) {
      showAlert("warn", "请输入分析问题", "问题不能为空，可点击左侧业务预设一键发起演示。", false);
      return;
    }
    if (!snapshotRef) {
      showAlert("warn", "请选择数据快照", "尚未选择可用的只读 SQLite 快照。", false);
      return;
    }

    hideAlert();
    closeEvidenceDrawer();
    state.runSeq += 1;
    var myToken = state.runSeq;
    state.evidenceMap = {};
    state.stepCards = {};
    state.stepCount = 0;
    state.lastMeta = null;

    byId("timeline-container").replaceChildren(el("div", "empty-state", "正在建立 SSE 流式连接…"));
    byId("timeline-count").textContent = "0 步";
    byId("conclusion-container").replaceChildren(el("div", "empty-state", "等待治理工具链执行完毕并核验结论…"));
    byId("claims-count").textContent = "分析中…";
    renderSecurityBadges(null);

    var controller = new AbortController();
    state.abortController = controller;
    setRunningUI(true);
    setStreamStatus("running", "流式分析中…");

    var body = {
      question: question,
      snapshot_ref: snapshotRef,
      scope_ref: state.scopeRef,
      execution_mode: state.executionMode,
      business_date: state.businessDate,
      as_of: state.asOf
    };

    fetch("/chat", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "Accept": "text/event-stream"
      },
      body: JSON.stringify(body),
      signal: controller.signal
    })
      .then(function (resp) {
        if (!resp.ok) {
          return resp.json().catch(function () { return {}; }).then(function (errBody) {
            var detail = errBody && errBody.detail ? String(errBody.detail) : ("HTTP " + resp.status);
            throw new Error(detail);
          });
        }
        if (!resp.body || !resp.body.getReader) {
          return resp.text().then(function (fullText) {
            fullText.split(/\r?\n\r?\n/).forEach(function (blk) {
              if (blk.trim()) { handleSseFrame(blk, myToken); }
            });
          });
        }
        var reader = resp.body.getReader();
        var decoder = new TextDecoder("utf-8");
        var buffer = "";

        function pump() {
          return reader.read().then(function (chunk) {
            if (myToken !== state.runSeq) { return; }
            if (chunk.done) {
              buffer += decoder.decode();
              if (buffer.trim()) { handleSseFrame(buffer, myToken); }
              return;
            }
            buffer += decoder.decode(chunk.value, { stream: true });
            var parts = buffer.split(/\r?\n\r?\n/);
            buffer = parts.pop() || "";
            parts.forEach(function (blk) {
              if (blk.trim()) { handleSseFrame(blk, myToken); }
            });
            return pump();
          });
        }
        return pump();
      })
      .catch(function (err) {
        if (myToken !== state.runSeq) { return; }
        if (err && err.name === "AbortError") {
          setStreamStatus("aborted", "已中止");
          showAlert("warn", "分析已取消", "用户主动中止流式请求（AbortController 已断开连接并触发后端协作取消）。", false);
        } else {
          setStreamStatus("error", "请求异常");
          showAlert("error", "请求失败", err && err.message ? err.message : "无法连接到后端服务。", false);
        }
      })
      .finally(function () {
        if (myToken !== state.runSeq) { return; }
        state.abortController = null;
        setRunningUI(false);
      });
  }

  function loadConfigStatus() {
    fetch("/api/config-status")
      .then(function (r) { return r.json(); })
      .then(function (cfg) {
        state.configInfo = cfg;
        state.liveConfigured = Boolean(cfg.live_model_configured);
        var pill = byId("mode-status-pill");
        var text = byId("mode-status-text");
        if (state.liveConfigured) {
          pill.className = "mode-pill is-live";
          text.textContent = "Live Model 就绪 · " + (cfg.model || "LLM") + " @ " + (cfg.base_url_host || "");
        } else {
          pill.className = "mode-pill is-offline";
          text.textContent = "离线确定性模式 · rule_baseline（未配置 API Key）";
        }
        renderExecutionMode();
      })
      .catch(function () {
        byId("mode-status-text").textContent = "离线模式 · rule_baseline";
      });
  }

  function loadSnapshots() {
    fetch("/snapshots")
      .then(function (r) { return r.json(); })
      .then(function (snaps) {
        var sel = byId("snapshot-select");
        sel.replaceChildren();
        state.availableSnapshots = new Set();
        state.snapshotAsOfMap = {};
        snaps.forEach(function (s) {
          state.availableSnapshots.add(s.snapshot_ref);
          state.snapshotAsOfMap[s.snapshot_ref] = s.as_of;
          var opt = el("option", "", s.snapshot_ref + " (" + s.as_of.slice(0, 10) + ")");
          opt.value = s.snapshot_ref;
          sel.appendChild(opt);
        });
        if (state.availableSnapshots.has("demo_refund_driven")) {
          sel.value = "demo_refund_driven";
        }
        renderPresets();
      })
      .catch(function () {
        var sel = byId("snapshot-select");
        sel.replaceChildren();
        ["demo_refund_driven", "demo_paid_driven", "demo_missing_data", "bug_lock_145"].forEach(function (name) {
          var opt = el("option", "", name);
          opt.value = name;
          sel.appendChild(opt);
        });
      });
  }

  function switchTab(target) {
    var isDemo = target === "demo";
    byId("tab-demo").className = "tab-btn" + (isDemo ? " is-active" : "");
    byId("tab-demo").setAttribute("aria-selected", isDemo ? "true" : "false");
    byId("tab-report").className = "tab-btn" + (!isDemo ? " is-active" : "");
    byId("tab-report").setAttribute("aria-selected", !isDemo ? "true" : "false");
    byId("panel-demo").hidden = !isDemo;
    byId("panel-report").hidden = isDemo;
    if (!isDemo && !state.reportLoaded) {
      state.reportLoaded = true;
      byId("eval-report-iframe").setAttribute("src", "/eval-report");
    }
  }

  function init() {
    renderPresets();
    renderScopes();
    renderExecutionMode();
    renderSecurityBadges(null);
    renderEmptyCanvas();
    byId("question-input").value = BUSINESS_PRESETS[0].question;

    byId("tab-demo").addEventListener("click", function () { switchTab("demo"); });
    byId("tab-report").addEventListener("click", function () { switchTab("report"); });
    byId("refresh-report-btn").addEventListener("click", function () {
      state.reportLoaded = true;
      byId("eval-report-iframe").setAttribute("src", "/eval-report?ts=" + String(Date.now()));
    });

    byId("mode-rule-btn").addEventListener("click", function () {
      if (state.isRunning) { return; }
      state.executionMode = "rule_baseline";
      renderExecutionMode();
    });
    byId("mode-live-btn").addEventListener("click", function () {
      if (state.isRunning) { return; }
      state.executionMode = "live_model";
      renderExecutionMode();
    });

    byId("run-btn").addEventListener("click", startChatRun);
    byId("cancel-btn").addEventListener("click", function () {
      if (state.abortController) { state.abortController.abort(); }
    });
    byId("alert-fallback-btn").addEventListener("click", function () {
      if (state.isRunning) { return; }
      state.executionMode = "rule_baseline";
      renderExecutionMode();
      hideAlert();
      startChatRun();
    });

    byId("question-input").addEventListener("keydown", function (ev) {
      if ((ev.ctrlKey || ev.metaKey) && ev.key === "Enter") {
        ev.preventDefault();
        startChatRun();
      }
    });

    byId("snapshot-select").addEventListener("change", function () {
      var ref = byId("snapshot-select").value;
      state.selectedPresetId = "";
      state.businessDate = null;
      state.asOf = state.snapshotAsOfMap[ref] || null;
      renderPresets();
    });

    byId("drawer-close-btn").addEventListener("click", closeEvidenceDrawer);
    byId("drawer-backdrop").addEventListener("click", closeEvidenceDrawer);
    document.addEventListener("keydown", function (ev) {
      if (ev.key === "Escape") { closeEvidenceDrawer(); }
    });

    loadConfigStatus();
    loadSnapshots();
  }

  init();
})();
</script>
</body>
</html>
"""
