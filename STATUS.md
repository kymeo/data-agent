# Data Agent (`数据中台Agent`) — M1 Status

- **Milestone**: M1 (Data, Governed Metrics, Read-Only SQLite Engine, Offline Baseline & Contract v1.0 Bundle Exporter)
- **Status**: M1 Complete (strictly offline, synthetic data only; independently verified with 31/31 pytest and cross-repo Agent Eval E2E)
- **Contract Version**: Shared Agent Contract v1.0 (frozen under `contracts/`, byte-identical with `评测中台Agent/contracts/`)
- **Runtime**: Python 3.12 (`uv`-managed `.venv`, locked in `uv.lock`), Pydantic v2, SQLite (`sqlite3`), `jsonschema` Draft 2020-12, `pytest`, FastAPI

---

## 1. Completed M1 Deliverables

### 1.1 Semantic Layer & Domain Primitives
- **`src/data_agent/time_money.py`**:
  - `Money`: exact integer minor units (`amount_cents: int`, rejects floats/bools) + 3-letter ISO-4217 currency (`CNY`).
  - `HalfOpenInterval`: timezone-aware `Asia/Shanghai` (`+08:00`) half-open intervals `[start, end)`, rejecting naive datetimes and empty/inverted ranges.
- **`src/data_agent/metrics.py`**:
  - Versioned `MetricRegistry` registering `cohort_net_sales@1` (payment-month attribution with order-level refund pre-aggregation), `cashflow_net_sales@1` (event-month attribution), `paid_sales@1`, `refund_amount@1`, and `refund_rate@1`.
  - Explicit `AmbiguousMetricError` for unqualified `"净销售额"` / `"net_sales"`, allowed dimension allowlist (`channel`, `region`, `category`), forbidden PII/raw-row dimension deny-list (`user_id`, `phone`, `email`, `order_id`, `raw_rows`, etc.), and explicit `missing_partition_policy` (never silently zero-fill) + `zero_baseline_policy` (`pct_change = null`).

### 1.2 Deterministic Synthetic SQLite Snapshots
- **`src/data_agent/synthetic_data.py`** generates reproducible, sealed (`PRAGMA journal_mode = DELETE`), SHA-256-hashed SQLite snapshots with zero PII:
  - **`bug_lock_145` (`2026-03`) & `synth-ecom-145-v1` (`2026-05`)**: Order A paid `10000` cents with 2 succeeded refunds (`1000 + 500`), Order B paid `6000` cents with 0 refunds. Naive direct LEFT JOIN reproduces the **`24500` cents (245 CNY)** fan-out bug; order-level pre-aggregation yields **`14500` cents (145 CNY)**.
  - **`bug_lock_141` (`2026-03`) & `synth-ecom-141-v1` (`2026-05`)**: Metamorphic variant adding `+400` cents succeeded refund on Order A -> deterministically drops to **`14100` cents (141 CNY)** (while naive join balloons to `34100`).
  - **`edge_cases_multimonth` (`2026-01`..`2026-03`)**: cross-month refund (`cohort_net_sales@1` vs `cashflow_net_sales@1` divergence), partial refunds, duplicate `idempotency_key` payment & refund events (cleanly deduplicated), voided/cancelled orders & failed/cancelled refunds (excluded), strict `[start, end)` boundary exclusion (`2026-04-01T00:00:00+08:00`), missing partition (`2026-01-15`), point-in-time `as_of` cutoff (UTC normalized), and zero-baseline channel (`mini_program`: `0` -> `15000` cents, `pct_change = null`).
  - **3 Demonstration Snapshots** for the same business question (`"哪个渠道贡献了本月净销售额降幅，退款是否足以解释变化？"`) sharing the identical headline drop `90000 -> 65000` cents (`-25000` cents):
    - `demo_refund_driven`: `paid` flat (`100000 -> 100000`, delta `0`), `refund` surges (`10000 -> 35000`, delta `+25000`), `app` drives `-25000`; branches into `inspect_refund_composition` (`top_reason = "product_defect"`), refund explanation ratio `1.0`.
    - `demo_paid_driven`: `paid` drops (`100000 -> 75000`, delta `-25000`), `refund` flat (`10000 -> 10000`, delta `0`), `web` drives `-25000`; skips refund composition and branches into `breakdown_by_dimension(category)`, refund explanation ratio `0.0`.
    - `demo_missing_data`: `2026-03-20..2026-03-31` partitions marked `missing`; halts causal attribution immediately after `check_data_completeness`, discloses 12 missing dates, emits `answer_outcome = "partial"`.

### 1.3 Read-Only SQLite Engine, Access Control, Tools & Offline Runner
- **`src/data_agent/sqlite_engine.py`**:
  - Strictly parameterized static SQL templates only (no raw SQL interface).
  - Opens SQLite via `?mode=ro` URI + `PRAGMA query_only = ON` + explicit `set_authorizer` denying every write/DDL/ATTACH operation.
  - Cooperative interruption via `set_progress_handler` enforcing monotonic deadline timeouts and `threading.Event` cancellation (`SQLITE_INTERRUPT`), cleanly cleared in `finally` so subsequent queries recover.
  - Data quality anomaly detectors (`conflicting_duplicate_refund`, `refund_exceeds_paid`).
- **`src/data_agent/access.py` & `src/data_agent/tools.py`**:
  - Trusted application-bound `AccessScope` (`scope-all`, `fixture-all`, `scope-app-only`, `scope-web-only`, `scope-sales-only`, `scope-no-access`), fail-closed pre-execution denial (`executed: false`, `evidence: []`), row-level channel filtering, and physical-attempt `BudgetTracker`.
  - 7 governed tools: `inspect_metric_definition`, `check_data_completeness`, `query_metric`, `compare_periods`, `breakdown_by_dimension`, `inspect_refund_composition`, `reconcile_totals`.
- **`src/data_agent/planner.py` & `src/data_agent/state_store.py`**:
  - Deterministic offline `rule_baseline` (observation-driven branching, never peeking at snapshot names) and `scripted_fixture` modes.
  - Independent local SQLite `RunStateStore` validating same-Run resume preconditions (snapshot SHA-256, policy/metric versions, checkpoint seq, monotonic lease epoch fencing).

### 1.4 Contract v1.0 Exporter, Privacy Guard, CLI, HTML Report & Read-Only API
- **`src/data_agent/canonical.py`**: `jcs-utf8-v1` canonicalizer & SHA-256 verified against all 5 frozen vectors in `contracts/fixtures/canonical_vectors.json`.
- **`src/data_agent/privacy.py`**: default-deny allowlist & recursive leak guard blocking raw SQL, raw rows, secrets, synthetic privacy sentinels, PII, hidden reasoning, and eval-private fields.
- **`src/data_agent/bundle_exporter.py`**: emits Draft 2020-12 schema-validated UTF-8 LF (no BOM) `events.jsonl` (producer-unique `<run_id>-eNN` event IDs, 1-based contiguous `seq`, W3C trace/span IDs), `result.json`, and atomically last-written `manifest.json` via `fsync` + `os.replace`.
- **`src/data_agent/cli.py`**: entry script `data-agent` (`run`, `validate-bundle`, `build-snapshots`, `list-metrics`), optional static escaped HTML evidence report (`--html`).
- **`src/data_agent/api.py`**: thin local read-only FastAPI app (`/health`, `/metrics`, `/snapshots`, `/runs`).

---

## 2. Exact Reproducible Commands (Windows PowerShell 7)

Run inside `c:\Users\Administrator\Desktop\项目\数据中台Agent` using PowerShell 7 (`C:\Program Files\PowerShell\7\pwsh.exe`) with portable tools prepended to `PATH`:

```powershell
$d = Join-Path $env:LOCALAPPDATA dev-tools
$env:PATH = (@((Join-Path $d mingit\cmd), (Join-Path $d gh\bin), (Join-Path $d uv), $env:PATH) -join ';')
Set-Location 'c:\Users\Administrator\Desktop\项目\数据中台Agent'

# 1. Sync environment (Python 3.12 + locked dependencies)
uv sync --python 3.12

# 2. Run full test suite (zero skipped tests)
uv run pytest -q

# 3. Export a real Contract v1.0 bundle + static HTML report
uv run data-agent run `
  --request contracts\fixtures\valid_net_sales_direct\request.json `
  --out $env:TEMP\data-agent-e2e-bundle `
  --html $env:TEMP\data-agent-e2e-bundle\report.html

# 4. Validate the exported bundle against Contract v1.0 schemas & SHA-256 digests
uv run data-agent validate-bundle --bundle $env:TEMP\data-agent-e2e-bundle

# 5. Optional: inspect governed metrics or pre-build all synthetic SQLite snapshots
uv run data-agent list-metrics
uv run data-agent build-snapshots --out $env:TEMP\data-agent-snapshots
```

---

## 3. Observed Verification Results (M1)

- **`uv run pytest -q`**: **`31 passed`** (0 failed, 0 skipped, ~5.3s), covering:
  - `tests/test_bug_lock_and_metrics.py`: Money/interval strict validation, metric ambiguity & forbidden dimensions, naive join `24500` reproduction, pre-aggregated `14500`, metamorphic `+400` -> `14100`, multi-month cross-month cohort vs cashflow divergence, dedup, void/cancel exclusion, half-open right boundary, missing partition, zero baseline, UTC `as_of` cutoff, and DQ anomaly detection.
  - `tests/test_readonly_and_tools.py`: read-only SQLite write rejection, cooperative timeout & `threading.Event` cancellation + recovery, scope denial before DB touch & row-level filtering, physical-attempt budget exhaustion, 3-snapshot math conservation (`delta_net == delta_paid - delta_refund` and `sum(channel deltas) == total delta`), and privacy sentinel guard.
  - `tests/test_planner_behavior.py`: 3-snapshot observation-driven branching on identical headline drop (`-25000`), ambiguity clarification, permission refusal, privacy sentinel non-leak, timeout retry accounting (`logical_tool_calls=3`, `tool_calls=4`), scripted alternative trajectory, and abnormal cancelled runs emitting `answer_outcome: null` when zero claims exist (Contract Decision 3).
  - `tests/test_state_store.py`: same-Run resume snapshot/seq mismatch guards, epoch lease increment, and stale-worker fencing.
  - `tests/test_contract_bundle_and_cli.py`: all 5 frozen `jcs-utf8-v1` vectors, all 4 valid + 4 negative contract fixtures, producer-unique `(producer_id, event_id)` across multiple runs, UTF-8 LF no-BOM bundle files, `scripted_fixture` `trajectory="alt_breakdown"` E2E, structured HTML limitation rendering, tamper detection (non-zero CLI exit code), eval-field rejection, FastAPI read-only endpoints, and subprocess CLI E2E.
- **`uv run data-agent run` + `validate-bundle` smoke**:
  - Input: `contracts\fixtures\valid_net_sales_direct\request.json` (`run_id: "run-145-direct-001"`, `snapshot_ref: "synth-ecom-145-v1"`)
  - Observed output: `execution_status: "completed"`, `answer_outcome: "answered"`, `event_count: 8`, `evidence_count: 3`, claim `net_cents = 14500 CNY`, `validate-bundle` -> `valid: true` (exit code `0`).

---

## 4. Explicit Honest Gaps (Deferred to M2+)

1. **No Live LLM Calls Yet**: `execution_mode: "live_model"` explicitly raises `NotImplementedError` in M1. All current runs use deterministic offline `rule_baseline` or `scripted_fixture` execution; none of these results represent real LLM reasoning or model accuracy benchmarks.
2. **M2 Pending (Live Model Loop)**: Real model adapter integration (authorized endpoint), observation-perturbation counterfactual branching tests, and A/B/C comparison (rule baseline vs single-step model vs multi-step agent).
3. **M3 Pending (Crash Recovery & Reliability Drills)**: End-to-end process-kill recovery drills (before commit, after commit, before manifest publish) wired into CLI `--resume` with `run.resumed` emission.
4. **M4/M5 Pending**: Cross-repo 60-dev / 30-holdout batch evaluation via Agent Eval, release freeze, and remote Git push (withheld locally per M1 rules).
