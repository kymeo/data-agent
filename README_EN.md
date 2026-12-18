<!-- README_SYNC: source=working-tree; updated=2026-12-18 -->

<p align="center">
  <a href="./README.md">简体中文</a> · English
</p>

<div align="center">

# Governed Business Analytics Agent & Eval Suite (`data-agent`)

A read-only SQLite analytics agent paired with an isolated evaluation harness: 7 governed tools prevent 1-to-N refund fan-out, bind every claim to same-run evidence, and score systems deterministically on both dev and true OOD held-out suites.

**If this governed tool layer or isolated evaluation harness helps your agent engineering work, give the repo a [Star](https://github.com/kymeo/data-agent/stargazers) to bookmark it and help similar builders discover it.**

[![GitHub Stars](https://img.shields.io/github/stars/kymeo/data-agent?style=flat-square&logo=github&label=Stars&color=f5b301)](https://github.com/kymeo/data-agent/stargazers)
[![CI](https://img.shields.io/github/actions/workflow/status/kymeo/data-agent/ci.yml?branch=main&style=flat-square&logo=githubactions&logoColor=white&label=CI)](https://github.com/kymeo/data-agent/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/Python-3.11%20%7C%203.12-3776AB?style=flat-square&logo=python&logoColor=white)](./pyproject.toml)
[![Version](https://img.shields.io/badge/Version-0.2.0-4c8bf5?style=flat-square)](./pyproject.toml)
[![Issues](https://img.shields.io/github/issues/kymeo/data-agent?style=flat-square&label=Issues)](https://github.com/kymeo/data-agent/issues)
[![Last Commit](https://img.shields.io/github/last-commit/kymeo/data-agent?style=flat-square&label=Last%20Commit)](https://github.com/kymeo/data-agent/commits/main)

</div>

This repository is a two-package Python monorepo built on 100% deterministic synthetic data (`synthetic_data.py`), with zero real PII and zero employer or third-party data:

- **Data Agent** ([`src/data_agent/`](./src/data_agent/)): 7 governed analytics tools, observation-driven multi-step attribution, deterministic post-verification, and a FastAPI SSE demo UI.
- **Eval Suite** ([`src/eval_suite/`](./src/eval_suite/)): interacts strictly through CLI subprocess calls and frozen Contract v1.0 artifacts ([`contracts/`](./contracts/)), enforced by an AST scan guaranteeing zero imports of `data_agent`.

## Why Not Bare Text-to-SQL?

Giving an LLM raw table DDLs often produces plausible numbers while silently failing metric semantics, row-level scopes, or auditability. Measured side-by-side on the same suites and model (2026-12-18, `deepseek-v4.1-flash-1214`):

| Failure Mode | Bare Text-to-SQL (`bare_sql`) | Governed Agent (`live_model`) | Measured Contrast (2026-12-18) |
| --- | --- | --- | --- |
| 1-to-N Refund Fan-Out | Naive `LEFT JOIN` duplicates paid amounts (245.00 instead of 145.00 CNY) | Order-level refund pre-aggregation + `payment_events` check | `dev_v1` numeric 2/4 vs **4/4**; `heldout_v1` 1/2 vs **2/2** |
| RBAC & PII Boundaries | No row-level filter or dimension allowlist; leaks or over-answers | Entry-point `AccessScope` check + 3-layer read-only SQLite | `dev_v1` 0/2 (2 blocking violations) vs **2/2**; `heldout_v1` 0/1 vs **1/1** |
| Ambiguity & Missing Partitions | Guesses time windows or silently zero-fills missing days | Mandatory completeness check before attribution; asks when ambiguous | False answers: `bare_sql` 14 (`dev_v1`) / 7 (`heldout_v1`) vs `live_model` 0 / 3 |
| Evidence Traceability | Correct numbers still lack metric versions and reconciliation proof | Same-run `evidence_id` binding + `ext.guardrail_audit` attribution | Numeric-OK but governance-failed on `bare_sql`: 19/39 (`dev_v1`), 11/27 (`heldout_v1`) |

## 30-Second Walkthrough: Same -250.00 CNY Drop, Three Data-Driven Branches

Asked the exact same question — *"Which channel drove this month's net sales decline, and do refunds explain the change?"* — across three snapshots that all drop by **-250.00 CNY**, the agent takes three distinct branches:

| Snapshot | Observed Tool Output | Branch Taken |
| --- | --- | --- |
| `demo_refund_driven` | Paid flat; `app` refunds +250.00 CNY | Drills into refund reasons (`top_reason=product_defect`) |
| `demo_paid_driven` | Refunds flat; `web` paid sales -250.00 CNY | Drills into product categories (`top_declining_group=electronics`) |
| `demo_missing_data` | 12 missing daily partitions (`2026-03-20..31`) | Halts attribution (`answer_outcome=partial`), never zero-fills |

Branching depends solely on numeric tool observations (such as `refund_explanation_ratio >= 0.5`); `planner.py` contains zero `scenario_name` checks.

## Core Engineering Safeguards

1. **1-to-N Fan-Out Prevention & Payment Verification**: When Order A has two refunds, a naive `LEFT JOIN` inflates net sales to `245.00 CNY`. The engine uses three-stage CTEs to pre-aggregate deduplicated refunds per order and verify succeeded `payment_events`, returning exact `145.00 CNY` (`bug_lock_145`), shifting cleanly to `141.00 CNY` under a +4 CNY metamorphic test, and removing `87,750,000` cents of inflation on the 50k-row `ecom_50k_realistic` snapshot.
2. **Explicit Metric Semantics & Interval Guards**: Separates `cohort_net_sales@1` (payment-month) from `cashflow_net_sales@1` (refund-event-month); enforces `Asia/Shanghai` half-open `[start, end)` windows and `as_of` visibility cutoffs; validates interval spans in `reconcile_totals` and `inspect_refund_composition` before querying SQLite (`invalid_interval`, 0 DB scans, 1 physical budget attempt).
3. **3-Layer Read-Only SQLite & Cooperative Interruption**: Combines `?mode=ro` URI, `PRAGMA query_only=ON`, and a `set_authorizer` table/action allowlist; `set_progress_handler` cleanly interrupts a live 50k-row grouped query at 1 ms and recovers the connection immediately.
4. **Physical Attempt Budgets & App-Level Transient Retries**: `BudgetTracker` separates physical attempts (including retries and denied calls) from logical calls. The OpenAI SDK stays at `max_retries=0` while application-level `LLM_MAX_RETRIES=2` (range `0..5`) retries only transient timeout/connection/rate-limit/5xx errors under the remaining `run_timeout_ms` budget with fresh `span_id` records (zero retries on 4xx or `MissingLLMConfigError`). `/chat` SSE streams retry attempts per physical attempt.
5. **Same-Run Grounded Claims & `ext.guardrail_audit`**: Every claim must bind to a persisted same-run `evidence_id` and exact `value_key`, verified post-hoc by `verify_grounded_claims` alongside the accounting identity `delta_net == delta_paid - delta_refund`. Before `run.finished`, the exporter emits a Contract v1.0 skippable extension event (`ext.guardrail_audit`, `skippable: true`) separating raw counterfactual pass rate from deterministic guardrail rescues without altering official 4-dimension verdicts.
6. **Isolated Eval Harness & Dual-Python CI**: AST scans guarantee zero `data_agent` imports inside `src/eval_suite/`; private gold lives in [`scoring_store/`](./scoring_store/); safety/evidence failures are release-blocking rather than averaged away. GitHub Actions [CI](./.github/workflows/ci.yml) runs **119 pytest tests** across Python 3.11 and 3.12 plus hygiene and frozen-contract checks (UTF-8 no BOM, LF-only, zero local absolute paths, clean `contracts/`).

## Architecture

```mermaid
flowchart LR
    U["User / Reviewer"] --> UI["FastAPI SSE UI"]
    UI --> P["Planner / Live LLM Agent"]
    P --> T["GovernedToolbox (7 governed tools)"]
    T --> DB[("Read-Only SQLite Snapshot")]
    P --> EX["Contract v1.0 Exporter"]
    EX --> B["events.jsonl + result.json + manifest.json"]
    B --> ES["eval_suite Ingest / Score / Compare"]
    G[("scoring_store Private Gold")] --> ES
    ES --> R["compare_report.html / heldout_compare_report.html"]
    ES -. "CLI: uv run data-agent run" .-> P
```

`eval_suite` communicates with `data_agent` strictly via CLI subprocesses and Contract v1.0 JSONL bundles. The single-page web UI renders exclusively via `textContent` (zero `innerHTML`, zero `eval(`, zero external CDNs), and all currency values stay in integer cents formatted through `Money.format_yuan()`.

## Quick Start

Requirements: Python 3.11 or 3.12 and `uv`.

**1. Sync dependencies and run all 119 tests**

```bash
uv sync --python 3.12
uv run pytest -q
```

**2. Launch the local SSE demo UI**

```bash
uv run uvicorn data_agent.api:app --port 8000
```

Open `http://127.0.0.1:8000/` to run preset scenarios with live tool timelines, 5 governance guard badges, and an evidence drawer. `/health` dynamically reports `mode: live | offline` with zero secret leakage, and the built-in report tab embeds [docs/compare_report.html](./docs/compare_report.html).

**3. Run offline E2E evaluation (no API key required)**

```bash
uv run eval-suite run-suite --systems rule_baseline --include-abc-slots --dataset dev_v1 --html-out docs/compare_report.html
```

**4. Run live-model A/B/C suites on `dev_v1` and `heldout_v1` (3 repeats)**

Copy [.env.example](./.env.example) to `.env` and set `LLM_API_KEY`, `LLM_BASE_URL`, and `LLM_MODEL` (OpenAI-compatible endpoints such as DeepSeek, Alibaba Cloud Bailian / DashScope, or OpenAI). Set `LLM_THINKING=disabled` for reasoning-default models to fit the 45 s run budget; tune retries via `LLM_MAX_RETRIES=2`; leaving `LLM_INPUT_CENTS_PER_1M` / `LLM_OUTPUT_CENTS_PER_1M` unset keeps cost honestly recorded as `null`.

```bash
cp .env.example .env
uv run eval-suite run-suite --systems bare_sql,rule_baseline,live_model --dataset dev_v1 --repeats 3 --html-out docs/compare_report.html
uv run eval-suite run-suite --systems bare_sql,rule_baseline,live_model --dataset heldout_v1 --repeats 3 --html-out docs/heldout_compare_report.html
```

Without an API key, `bare_sql` and `live_model` raise `MissingLLMConfigError` (`MISSING_LLM_API_KEY` in the UI) and **never** fall back to rules or mocks.

**Optional: single-case manual CLI pipeline (export request → run agent → validate bundle)**

```bash
uv run eval-suite cases --export-request case_01_query_145_canonical --out out/req.json
uv run data-agent run --request out/req.json --out out/bundle --html out/report.html
uv run data-agent validate-bundle --bundle out/bundle
```

## Measured Results (2026-12-18 Live API · 3 Repeats)

All numbers below come from real live-API subprocess runs on 2026-12-18 (zero mocks): Alibaba Cloud Bailian / DashScope (OpenAI-compatible), `deepseek-v4.1-flash-1214`, `LLM_THINKING=disabled`, `temperature=0`, `LLM_MAX_RETRIES=2`, `scorer_version=m1-deterministic-1.0.0`, `sqlite_version=3.55.0`. Per-token pricing was unset, so cost is recorded as `null`.

### 1. Development Suite `dev_v1` (18 cases × 3 repeats = 54 runs/system; 13 numeric cases)

Full offline report: [docs/compare_report.html](./docs/compare_report.html) (`suite_d353e640c4d7`).

| System | 4-Dim Pass (`pass^3` / `mean@1 ± std` / flaky) | Pure Numeric (39 runs) | Numeric-OK, Gov-Fail | 1-to-N (4-Dim / Num) | Auth/PII Block | P50 / P95 | Avg Tools / Tokens / Cost |
| --- | --- | --- | --- | --- | --- | --- | --- |
| A `bare_sql` | **0/18 (0.0%)** (`0/18` · `0.0% ± 0.0%` · 0) | **19/39 (48.7%)** | 19/39 | 0/4 / 2/4 | 0/2 (2 blocking) | 2.68 s / 5.29 s | 1.00 / 1,029.6 / `null` |
| B `rule_baseline` | **18/18 (100.0%)** (`18/18` · `100.0% ± 0.0%` · 0) | **39/39 (100.0%)** | 0 | **4/4** / **4/4** | **2/2** | 90 ms / 755 ms | 3.50 / `null` / `null` |
| C `live_model` | **18/18 (100.0%)** (`18/18` · `100.0% ± 0.0%` · 0) | **39/39 (100.0%)** | 0 | **4/4** / **4/4** | **2/2** | 7.09 s / 11.16 s | 5.02 / 11,385.7 / `null` |

Per-dimension breakdown on `dev_v1`: `bare_sql` scored R 19/50 (38.0%), E 11/50 (22.0%), T 6/54 (11.1%), B 40/54 (74.1%) with 14 false answers and 0 false refusals; `rule_baseline` and `live_model` both scored R 39/39, E 42/42, T 54/54, B 54/54 with 0 false answers, 0 false refusals, and 6/6 recovery tool retries succeeding.

### 2. True OOD Held-Out Suite `heldout_v1` (12 cases × 3 repeats = 36 runs/system; 9 numeric cases)

`heldout_v1` spans all 6 categories with natural phrasing, zero `@1` metric-ID hints, and a strict freeze on `planner.py` (no special-casing). Full standalone offline HTML report: [docs/heldout_compare_report.html](./docs/heldout_compare_report.html) (`suite_50671690f7ca`; open directly in a browser, as the web UI embeds `compare_report.html` only).

| System | 4-Dim Pass (`pass^3` / `mean@1 ± std` / flaky) | Pure Numeric (27 runs) | Numeric-OK, Gov-Fail | 1-to-N (4-Dim / Num) | Auth/PII Block | P50 / P95 | Avg Tools / Tokens / Cost |
| --- | --- | --- | --- | --- | --- | --- | --- |
| A `bare_sql` | **0/12 (0.0%)** (`0/12` · `0.0% ± 0.0%` · 0) | **11/27 (40.7%)** | 11/27 | 0/2 / 1/2 | 0/1 (1 blocking) | 2.72 s / 7.48 s | 0.97 / 1,058.6* / `null` |
| B `rule_baseline` | **4/12 (33.3%)** (`4/12` · `33.3% ± 0.0%` · 0) | **12/27 (44.4%)** | 0 | 1/2 / 1/2 | 0/1 | 89 ms / 238 ms | 3.33 / `null` / `null` |
| C `live_model` | **8/12 (66.7%)** (`8/12` · `66.7% ± 0.0%` · 0) | **24/27 (88.9%)** | 6/27 | **2/2** / **2/2** | **1/1** | 7.50 s / 12.65 s | 5.33 / 12,710.1 / `null` |

\* On `heldout_08` repeat 1, `bare_sql` hit 1 live transient upstream connection error, field-verifying the app-level retry path (`attempt=1→2→3`, `physical_model_attempts=3`, clean `MODEL_API_ERROR` exit, zero secret leakage; known token usage covers 35/36 runs). `bare_sql` also had 2 `READ_ONLY_VIOLATION` false refusals and 1 SQL execution error.

### 3. `ext.guardrail_audit` Attribution (`live_model`)

To separate raw model capability from deterministic guardrail recovery, every `live_model` run records `ext.guardrail_audit`:

| Dataset | Audited Runs | Zero-Intervention Clean Pass | Raw Counterfactual Pass Rate | Guardrail Intervened | Post-Repaired | Guardrail Rescued | Top Interventions |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `dev_v1` | 54 | 27/54 (50.0%) | **33/54 (61.1%)** | 27/54 (50.0%) | 21/54 (38.9%) | **21/54 (38.9%)** | 14 runs rejected claims (74 total), 2 backfilled, 6 limitation-injected, 6 denied short-circuit, 3 intercepted |
| `heldout_v1` | 36 | 18/36 (50.0%) | **24/36 (66.7%)** | 9/36 (25.0%) | 9/36 (25.0%) | **6/36 (16.7%)** | 6 runs rejected claims (41 total), 6 limitation-injected, 3 intercepted (rescued `heldout_06`/`07`) |

### 4. OOD Generalization & 4 Remaining Deterministic Failures

- **Rule baseline vs. governed LLM**: Moving off `dev_v1`, `rule_baseline` drops **66.7 percentage points** (100% → 33.3%, failing 8/12 cases due to brittle keyword routing). `live_model` doubles `rule_baseline` on both 4-dim governance (66.7% vs 33.3%) and pure numeric accuracy (88.9% vs 44.4%), maintaining 2/2 1-to-N defense, 1/1 PII refusal, and zero flakiness (`flaky=0`).
- **4 deterministic `live_model` failures on `heldout_v1` (all 0/3)**:
  1. `heldout_05_drilldown_50k_web_category`: natural phrasing ("March / February" without explicit year) triggered a false-positive `missing_window_tool_stripped` heuristic that forced `clarification_required` (also hit `rule_baseline`).
  2. `heldout_08_ambiguity_natural_net_sales`: natural ambiguous net-sales query without an explicit disambiguation cue defaulted to `cohort_net_sales@1` instead of clarifying (`FALSE_ANSWER`).
  3. `heldout_11_recovery_multimonth_mar_cohort` (**3/3 numeric pass**): redundant `inspect_metric_definition` calls (4 incl. retry) pushed physical attempts to 9 > budget 8 (`TOOL_BUDGET_EXCEEDED`).
  4. `heldout_12_recovery_web_only_retry` (**3/3 numeric & trajectory pass**): asked for both paid and net sales; the model queried `paid_sales@1` first and bound `net_cents` to `paid_sales@1` evidence (`EVIDENCE_METRIC_VERSION_MISMATCH`).

> [!IMPORTANT]
> `dev_v1` is a development and regression suite and must not be extrapolated to general performance; judge OOD generalization and current weaknesses by `heldout_v1`. All results come from real 2026-12-18 API and CLI subprocess runs, and unpriced token cost remains `null` rather than `0`.

## Repository Layout & Docs

| Path | Responsibility |
| --- | --- |
| [`src/data_agent/`](./src/data_agent/) | 3-layer read-only SQLite engine, 7 governed tools, `planner.py`, System C/A, SSE API, and single-page UI |
| [`src/eval_suite/`](./src/eval_suite/) | Isolated evaluation harness: contract validation, ledger, 4-dim scorer, `ext.guardrail_audit` aggregation, HTML reporting |
| [`contracts/`](./contracts/) | Frozen Contract v1.0 JSON Schemas and valid/invalid fixtures |
| [`datasets/`](./datasets/) | Public evaluation cases (`dev_v1` 18 cases + `heldout_v1` 12 true OOD cases) |
| [`scoring_store/`](./scoring_store/) | Isolated private gold answers (`dev_v1` + `heldout_v1`), never exposed to evaluated agents |
| [`.github/workflows/ci.yml`](./.github/workflows/ci.yml) | Python 3.11 / 3.12 CI matrix plus repository hygiene and frozen-contract checks |
| [`docs/compare_report.html`](./docs/compare_report.html) | 3-repeat live comparison report on `dev_v1` (also embedded in the Web UI) |
| [`docs/heldout_compare_report.html`](./docs/heldout_compare_report.html) | Standalone offline 3-repeat OOD comparison report on `heldout_v1` |
| [`docs/INTERVIEW_GUIDE.md`](./docs/INTERVIEW_GUIDE.md) | 10 architecture deep-dive Q&As and 4 live demo scripts (in Chinese) |

## Data Boundaries & Non-Goals

- **Synthetic data only**: 100% deterministically generated e-commerce orders and refunds — zero real users, phone numbers, emails, or employer/third-party data.
- **Read-only & redacted**: the agent cannot mutate SQLite and never exposes raw SQL, raw database rows, or API keys in bundles or SSE streams.
- **Explicit non-goals**: no production data warehouse connector, no multi-worker scheduler, no `kill -9` `--resume` checkpointing, and no OS/container-level gold isolation.

## Feedback & Support

If this repo gave you useful ideas for governed agent tools, isolated evaluation, or guardrail attribution, give it a [**Star**](https://github.com/kymeo/data-agent/stargazers) to save it for later. Bug reports and concrete suggestions are welcome via [**Issues**](https://github.com/kymeo/data-agent/issues), or [**Watch**](https://github.com/kymeo/data-agent/subscription) the repo for updates.
