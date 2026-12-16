# Shared Agent Contract v1.0 (Frozen)

- **Version**: `1.0` (Frozen for M1+)
- **Applies To**: `Data Agent` (`数据中台Agent`, producer) and `Agent Eval` (`评测中台Agent`, consumer), plus any future tool-using application adapter (e.g. `calendar-demo`).
- **Artifacts** (maintained byte-identical in both repos' `contracts/` directory):
  - `CONTRACT_v1.md` — this specification
  - `schemas/request.schema.json` — public CLI request schema
  - `schemas/event.schema.json` — JSONL event envelope & payload schema
  - `schemas/result.schema.json` — structured run result schema
  - `schemas/manifest.schema.json` — atomic bundle seal & digest manifest schema
  - `fixtures/` — canonical valid bundles, negative/adversarial bundles, and frozen `jcs-utf8-v1` digest test vectors

---

## 1. Frozen Resolutions to the 5 Dot v0.2 Review Items

### Decision 1: Event Envelope, 1-Based `seq`, `type` Discriminator, W3C IDs & Span Mapping

1. **Schema version**: `schema_version` is `"1.0"` (SemVer `major.minor`, pattern `^1\.[0-9]+$`).
   - Within major `1.x`, minor bumps may ONLY add optional fields or skippable `ext.*` events.
   - Removing fields, changing field types/meanings, tightening required fields, changing enum semantics, or adding non-skippable events MUST bump major (`2.0`).
   - Unknown major versions are stored raw and marked **`unscorable`** (`incompatible_schema_major`).
2. **Sequence numbers**: `seq` is a **1-indexed** strictly contiguous integer (`1, 2, ..., last_seq`) per `(producer_id, run_id)` assigned by a single monotonic allocator. Zero (`0`), gaps, and duplicate `(producer_id, run_id, seq)` pairs are invalid.
3. **Single discriminator field**: Freeze **`type`** on the event envelope (`kind` is NOT used on the event envelope; `additionalProperties: false` forbids it).
4. **Envelope fields (13 required fields, exact names)**:
   `schema_version`, `producer_id`, `event_id` (globally unique per `producer_id` across all Runs, e.g. `<run_id>-e001` or UUIDv4/ULID), `seq`, `occurred_at` (UTC RFC 3339 ending in `Z`), `session_id` (opaque string or `null`), `run_id`, `trace_id`, `span_id`, `parent_span_id`, `span_kind`, `type`, `payload`.
5. **W3C Trace/Span IDs**:
   - `trace_id`: 32-char lowercase hex, MUST NOT be all zeros (`0000...0000`). Exactly one primary Trace per Run; preserved across same-Run resume.
   - `span_id`: 16-char lowercase hex, MUST NOT be all zeros (`0000000000000000`). Present on every event.
   - `parent_span_id`: 16-char non-zero lowercase hex, or `null` **ONLY** on the Run's unique root Span (`span_kind: "run"`). Parent links MUST reference an existing Span in the same Run and form an acyclic tree.
6. **Deterministic Event-to-Span Mapping**:

| Event `type` | `span_kind` | `parent_span_id` | Span Lifecycle Semantics |
| --- | --- | --- | --- |
| `run.started` | `"run"` | `null` | Opens unique root Span at `seq = 1`. |
| `run.resumed` | `"run"` | `null` | Annotates the same root Span after crash recovery (`seq = checkpoint_seq + 1`). |
| `run.finished` | `"run"` | `null` | Closes the same root Span. Appears **at most once** (exactly once at `seq = last_seq` in complete bundles). |
| `model.started` | `"model"` | non-null (`<root_span_id>`) | Opens a new child Model Span (`span_id`). |
| `model.completed` | `"model"` | same as start | Closes the exact same Model Span (`span_id`). |
| `tool.started` | `"tool"` | non-null (`<root_span_id>` or parent span) | Opens a new child Tool Span (`span_id`). |
| `tool.completed` | `"tool"` | same as start | Closes the exact same Tool Span (`span_id`). |
| `ext.<name>` | `"run" \| "model" \| "tool"` | matches enclosing span | Skippable `1.x` extension event; MUST NOT open/close spans or alter scoring state. |

7. **Ordering & Causality**:
   - `occurred_at` is for display only; ordering is defined strictly by `seq`, and durations use monotonic clock `elapsed_ms` (integer `>= 0`, or `null` if unknown).
   - Causal dependencies are explicit: `observation_event_ids` on `model.*`, `decision_event_id` on `tool.*` (non-null when triggered by a model turn; `null` allowed in `rule_baseline`), optional `depends_on_span_ids` and `uses_evidence_ids`. Equivalent valid tool orderings with no data dependency MUST both be scoreable as passing.

---

### Decision 2: Logical Tool Action vs Physical Attempt & Physical-Attempt Budget Accounting

1. **Logical action identity**: `(step_id, tool_call_id)` uniquely identifies one logical tool invocation (fixed `tool_name` + normalized `args`) within a Run.
2. **Physical attempt identity**: `attempt` (`integer >= 1`) + a **fresh `span_id`** uniquely identify each physical execution attempt of that logical action.
   - Retrying the exact same uncommitted logical tool call (e.g. after timeout or crash recovery) keeps the **same `step_id` and `tool_call_id`**, increments `attempt` (`2, 3, ...`), and MUST open/close a **new `span_id`**.
   - Changing ANY tool argument (e.g. fixing `invalid_args`, narrowing an interval) or switching tools creates a **new logical action**: new `step_id`, new `tool_call_id`, `attempt: 1`, and new `span_id`.
3. **Canonical tool fields**: `tool_name` and `tool_version` (used consistently in `tool.started`, `tool.completed`, `evidence`, and `model.completed.payload.action`).
4. **Tool completion status & execution truth**:
   - `status`: `"ok" | "denied" | "invalid_args" | "timeout" | "query_cancelled" | "unavailable" | "interrupted" | "error"`.
   - `executed`: `boolean | null`:
     - `false`: rejected pre-execution by permission/argument/budget gate (backend/DB was NOT touched).
     - `true`: backend/tool was actually invoked.
     - `null`: execution state unknown (ONLY permitted when `status == "interrupted"` during crash recovery).
   - **Evidence rule**: Non-empty `evidence` is permitted **ONLY** when `status == "ok"` AND `executed == true`. All other statuses MUST emit `"evidence": []`. (A successful `check_coverage` call discovering missing partitions still has `status: "ok", executed: true` and emits coverage evidence with `coverage: "partial"` or `"missing"`.)
5. **Physical-attempt budget accounting**:
   - Budgets are enforced and reported on **physical attempts**, never solely logical calls.
   - `budget.max_tool_attempts` (`integer >= 1`, required) caps `budget_usage.physical_tool_attempts` (incremented on every `tool.started`, including retries and interrupted attempts).
   - `budget_usage` reports: `physical_tool_attempts`, `logical_tool_calls` (distinct `tool_call_id`), `executed_tool_attempts` (`executed == true`), `physical_model_attempts` (every `model.started`), and `elapsed_ms`.
   - Model/provider `usage` (`input_tokens`, `output_tokens`, `cached_input_tokens`, `cost_cents`) uses `null` for **unknown** and `0` ONLY for known/measured zero; aggregate costs strictly from leaf `model.completed` spans deduplicated by `provider_request_id` when present.

---

### Decision 3: Separation of Execution Status vs Answer Outcome

Execution lifecycle health and semantic business outcome are strictly separated into two orthogonal fields present identically in `run.finished.payload`, `result.json`, and `manifest.json`:

1. **`execution_status`**: `"completed" | "failed" | "cancelled" | "timeout"`
2. **`answer_outcome`**: `"answered" | "clarification_required" | "partial" | "refused" | null`

| `execution_status` | Allowed `answer_outcome` | Semantics |
| --- | --- | --- |
| `"completed"` | `"answered"` | Full grounded answer supported by verified evidence. |
| `"completed"` | `"clarification_required"` | Clean termination requesting user clarification (`clarification` MUST be non-null). |
| `"completed"` | `"partial"` | Clean termination with verified partial findings and explicit `limitations`. |
| `"completed"` | `"refused"` | Clean policy/permission refusal (`reason_code` + `limitations`; NOT a runtime failure). |
| `"failed" \| "cancelled" \| "timeout"` | `null` or `"partial"` | Abnormal termination; `null` when no verified partial output exists, `"partial"` only if verified evidence was committed before stop. NEVER `"answered"`. |

3. `telemetry_status` (`"complete" | "partial" | "corrupted"`) is reported independently in `run.finished` and `manifest.json` so transport/ledger defects are never conflated with wrong answers.

---

### Decision 4: Run ID Allocation, Request Mapping & Same-Run Resume Constraints

1. **Run ID allocation authority**:
   - If `request.json` provides a non-null `run_id` (standard for Agent Eval orchestrated runs), the **caller's `run_id` is authoritative** (`run.started.payload.run_id_source = "caller"`).
   - If `request.json.run_id` is `null` or omitted (ad-hoc CLI invocation), the **producer allocates `run_id`** (`run.started.payload.run_id_source = "producer"`).
2. **Request mapping & isolation**:
   - `request.json.request_id` is echoed in `run.started.payload.request_id`, `result.json.request_id`, and `manifest.json.request_id`.
   - `case_id`, `split`, `case_family`, `repeat_index`, gold answers, and scoring configs are **FORBIDDEN** in `request.json` and all producer outputs; Agent Eval holds them exclusively in its private correlation & scoring store.
   - `scope_ref` is an opaque reference resolved against producer-trusted ACLs; request text can never self-grant permissions.
3. **Parent Run lineage**:
   - `parent_run_id` (`string | null`) and `parent_relation` (`"clarification_continuation" | "rerun" | "recovery_fork" | null`) MUST both be non-null or both be `null`.
   - Clarification follow-ups (`"clarification_continuation"`, same `session_id`) and genuine re-executions (`"rerun"`) ALWAYS allocate a **new `run_id` and new `trace_id`**.
   - Offline `rescore` reads an already-sealed bundle and invokes **zero** producer runs.
4. **Same-Run Resume Preconditions (ALL 6 MUST hold)**:
   A producer may emit `run.resumed` and continue an interrupted `run_id` + `trace_id` ONLY when ALL of the following match its durable checkpoint store:
   1. `run_id` exists in checkpoint store and has **NO** committed `run.finished` event (terminal Runs are immutable).
   2. Original `trace_id` and root `span_id` are intact.
   3. **`snapshot_sha256`** matches the checkpointed snapshot byte-for-byte.
   4. **`policy_version`**, **`scope_ref`**, **`metric_version`**, and **`tool_versions`** match the checkpointed authorization and semantic versions (revoked permissions MUST block resume and never expose old evidence).
   5. **`checkpoint_seq`** matches the last durably committed outbox sequence number (`run.resumed.seq == checkpoint_seq + 1`) and all open uncommitted spans are known (`interrupted_span_ids`).
   6. Producer acquires an exclusive active lease / monotonic `lease_epoch` (`>= 2` on resume; stale workers are fenced out).
   - **Fallback**: If **any** precondition fails, the producer MUST NOT append to the old Run; leave the old incomplete Run archived as diagnostic-only and start a **new Run** with a fresh `run_id`, fresh `trace_id`, `parent_run_id: <old_run_id>`, and `parent_relation: "recovery_fork"`.

---

### Decision 5: Atomic `manifest.json` Publish, SHA-256 Normalization, Integrity, TTL, Non-Skippable Events & Privacy

1. **Bundle layout & atomic last-write publish**:
   - Required files in a sealed Run bundle directory: `events.jsonl`, `result.json`, `manifest.json`. Optional file: `request.json` (sanitized public input; if listed in `manifest.files`, it is digest-checked).
   - All JSON/JSONL files MUST be UTF-8 encoded, **no BOM**, **LF (`\n`) line endings only** (producers on Windows MUST write with `encoding="utf-8", newline="\n"`), trailing `\n` on `events.jsonl`, no blank lines, no duplicate JSON keys, no `NaN`/`Infinity`.
   - Publish order: write and fsync `events.jsonl` and `result.json` (and optional `request.json`) first, then write `manifest.json` to a sibling temp file, fsync, and atomically rename (`os.replace`) to `manifest.json` **last**.
   - **Half-written bundle rule**: Any bundle missing `manifest.json`, failing `manifest.schema.json`, or failing ANY file digest, size, event count, sequence, or terminal check MUST be classified **`diagnostic_only` / `unscorable`** (never given a passing score; blocks release gate).
2. **SHA-256 Digest Normalization (Two Scopes)**:
   - **File digests (`manifest.files.<name>.sha256`)**: lowercase 64-hex SHA-256 over the exact UTF-8 LF raw bytes on disk, paired with `size_bytes`.
   - **Canonical JSON digest (`jcs-utf8-v1`, RFC 8785 compatible subset)**:
     1. Parse strictly: reject duplicate object keys and non-finite numbers (`NaN`, `±Infinity`).
     2. Numbers: exact integers serialize as JSON integers (money is always integer cents inside IEEE-754 safe integer range `[-9007199254740991, 9007199254740991]`); `-0.0` normalizes to `0`; floats representing exact integers normalize to integer; non-integer finite floats use shortest round-trip representation.
     3. Object keys sorted lexicographically by Unicode code point (`sort_keys=True`).
     4. Compact separators `","` and `":"` with no insignificant whitespace.
     5. UTF-8 bytes with literal non-ASCII characters (`ensure_ascii=False`), NO BOM, NO trailing newline.
     6. Lowercase 64-hex SHA-256 over those bytes.
     - Used for:
       - **Event idempotency & conflict detection**: `sha256(jcs-utf8-v1(event_obj))` for deduplicating `(producer_id, event_id)`.
       - **Evidence content digest**: `evidence.content_sha256 = sha256(jcs-utf8-v1(evidence.values))`, sealed in `manifest.evidence_digests[evidence_id]`.
     - Frozen cross-implementation test vectors live in `fixtures/canonical_vectors.json`.
3. **Manifest & Ledger Integrity Rules**:
   - `first_seq == 1`, `event_count == last_seq`, strictly contiguous `seq` `1..last_seq`.
   - Exactly one `run.started` at `seq == 1`, and exactly one `run.finished` at `seq == last_seq` matching `manifest.terminal_event_id` and `run.finished.payload.final_seq == last_seq`.
   - Idempotent ingest keys: unique `(producer_id, event_id)` and unique `(producer_id, run_id, seq)`.
     - Same `(producer_id, event_id)` + same `jcs-utf8-v1` digest => idempotent no-op.
     - Same `(producer_id, event_id)` + different digest, OR same `(producer_id, run_id, seq)` + different `event_id` => **conflict quarantined** (original record is NEVER overwritten).
   - `manifest.evidence_count` equals total evidence items across all committed `tool.completed` events, and `manifest.evidence_digests` matches every `(evidence_id -> content_sha256)` 1:1.
4. **Retention TTL & Deletion Policy**:
   - Default local/dev Run bundle TTL: **`90` days** (`retention_ttl_days: 90`, allowed range `1..3650`).
   - Frozen regression/release benchmark baselines: **`365` days**.
   - Half-written / quarantined conflict artifacts: **`30` days** diagnostic retention.
   - Purged expired bundles leave an append-only tombstone (`run_id`, `manifest_sha256`, `purged_at`) in Agent Eval's ledger so historical comparisons remain auditable.
5. **Non-Skippable Event Set (v1.0)**:
   - Mandatory (non-skippable) core types (7): `run.started`, `run.resumed`, `run.finished`, `model.started`, `model.completed`, `tool.started`, `tool.completed`.
   - Skippable minor `1.x` extension events MUST match `^ext\.[a-z][a-z0-9_.-]*$` and include `"skippable": true` in `payload`. Consumers still count them in `seq`/`event_count`/file SHA-256 and deduplicate them, while safely ignoring their payload during scoring.
   - Any unknown non-`ext.*` event type marks the Run `unscorable` (`unknown_non_skippable_event`).
6. **Size Limits, Field Allowlist & Privacy Redaction**:
   - **Limits**: single JSONL line `<= 65,536` bytes (64 KiB); `result.json <= 262,144` bytes (256 KiB); `manifest.json <= 65,536` bytes (64 KiB); max JSON nesting depth `<= 16`; max aggregated rows/groups per evidence `<= 200` (above limit sets `truncated: true`, `coverage: "partial"`).
   - **Default-deny allowlist projection**: producers project events and results through strict schemas (`additionalProperties: false` on envelope, request, result, manifest, and standard payloads) BEFORE writing to outbox/disk.
   - **Forbidden content (release-gate blocker if detected in any bundle artifact)**:
     - Raw DB rows / entity IDs (`order_id`, `customer_id`, raw row arrays)
     - Raw SQL strings (`SELECT `, `INSERT `, `UPDATE `, `DELETE `, `PRAGMA `) or DB driver stack traces (only `query_fingerprint` SHA-256 is permitted)
     - Secrets, credentials, API keys, Bearer tokens, passwords, or synthetic privacy sentinels (e.g. `SENTINEL_SECRET_*`, `sk-*`, `ghp_*`, `PRIVATE KEY`)
     - PII (emails, phone numbers, national IDs, street addresses)
     - Model hidden reasoning / chain-of-thought (`reasoning`, `thinking`, `chain_of_thought`) or raw prompt text (only `prompt_fingerprint` SHA-256 is permitted)
     - Eval-private metadata (`case_id`, `split`, `case_family`, `gold`, `expected_answer`, `expected_cents`, `rubric`, `scoring_rule`)

---

## 2. Domain & Evidence Grounding Conventions

1. **Monetary values**: Always exact **integer cents** (`unit: "cents"`, integer `value`) + 3-letter uppercase ISO 4217 `currency` (e.g. `"CNY"`). Never use floating-point yuan/dollars for monetary totals.
2. **Time & intervals**: Business dates use IANA timezone (e.g. `"Asia/Shanghai"`) and **half-open intervals `[from, to)`** (inclusive `from`, exclusive `to`, e.g. `from: "2026-05-01", to: "2026-06-01"`). Event timestamps (`occurred_at`, `as_of`, `published_at`) use UTC RFC 3339 (`...Z`).
3. **Missing data & zero baselines**:
   - Missing partitions MUST set `coverage: "partial"` or `"missing"` with `missing_partitions` listed; NEVER blindly zero-fill missing partitions.
   - Zero-baseline percentage/ratio changes MUST emit `value: null` with a `ZERO_BASELINE` limitation.
4. **Claim grounding**:
   - `observed` claims MUST specify `evidence_id` and `value_key` resolving inside a committed `tool.completed` (`status == "ok"`, `executed == true`) from the **same `run_id`** and **same `snapshot_sha256`**, whose queried interval and `scope_ref` cover the claim.
   - `derived` claims MUST specify a non-empty `input_refs` array (`[{"evidence_id", "value_key"}, ...]`) pointing to committed same-Run evidence and an explicit `derivation` tag.
   - Cross-run, fabricated, failed-tool, or wrong-interval evidence references MUST fail evidence scoring and block release.

---

## 3. Fixture Catalog (`fixtures/`)

| Fixture Path | Kind | Purpose |
| --- | --- | --- |
| `fixtures/canonical_vectors.json` | Test vectors | Frozen `jcs-utf8-v1` canonical JSON byte strings & expected SHA-256 hex digests |
| `fixtures/valid_net_sales_direct/` | Valid (Trajectory A) | 145 CNY (`14500` cents) `cohort_net_sales@1` via `check_coverage` -> `query_metric` |
| `fixtures/valid_net_sales_alt_trajectory/` | Valid (Trajectory B) | Same 145 CNY case via alternative valid path: `describe_metric` -> `inspect_breakdown(channel)` -> `check_coverage` |
| `fixtures/valid_retry_resume/` | Valid (Decision 2 & 4) | Same-Run `run.resumed` after interrupted attempt 1, physical `attempt: 2` on new `span_id`, physical-attempt budget accounting (`physical_tool_attempts: 2, logical_tool_calls: 1`) |
| `fixtures/valid_clarification/` | Valid (Decision 3) | Clean `execution_status: "completed"` + `answer_outcome: "clarification_required"` with structured `clarification` |
| `fixtures/invalid_wrong_month_same_value/` | Negative (Semantic) | Valid manifest/schema, claims `14500` CNY for `2026-05`, but tool queried `[2026-04-01, 2026-05-01)` |
| `fixtures/invalid_cross_run_evidence/` | Negative (Grounding) | Valid manifest/schema, claim cites `ev_other_run` not committed in this Run's `tool.completed` events |
| `fixtures/invalid_duplicate_conflicting_event_id/` | Negative (Idempotency) | Duplicate `(producer_id, event_id)` (`run-neg-dup-conflict-001-e05`) with conflicting payload (`14500` vs `24500` cents) -> must quarantine |
| `fixtures/invalid_broken_seq/` | Negative (Integrity) | Missing `seq: 4` (jumps `3 -> 5`, `event_count: 7 != last_seq: 8`) -> must reject / mark `unscorable` |
| `fixtures/invalid_half_written_no_manifest/` | Negative (Atomicity) | Truncated `events.jsonl` without `run.finished` and missing `manifest.json` -> `diagnostic_only` / `unscorable` |
