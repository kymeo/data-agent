"""Tests for SQLite append-only ledger, idempotency, quarantine, schema/digest integrity, and privacy."""

from __future__ import annotations

import json
from pathlib import Path

from eval_suite.contract import sha256_raw_bytes
from eval_suite.ingestor import ingest_bundle
from eval_suite.ledger import EvalLedger
from eval_suite.models import IngestStatus
from tests.eval_suite.bundle_builder import make_v1_bundle, write_bundle


def test_idempotent_ingest_and_shuffled_jsonl_order(tmp_path: Path) -> None:
    ledger = EvalLedger(tmp_path / "eval.sqlite3")
    b1 = make_v1_bundle(tmp_path / "b1", run_id="run-idem-001")

    first = ingest_bundle(ledger, b1, experiment_id="exp1", case_id="case_01_query_145_canonical")
    assert first.ingest_status == IngestStatus.SCOREABLE, first.diagnostics
    assert first.inserted_events == 6
    assert first.deduplicated_events == 0
    assert first.quarantined_events == 0
    assert ledger.count_all_events() == 6

    # Re-ingest exact same bundle -> 0 inserted, 6 deduplicated
    second = ingest_bundle(ledger, b1, experiment_id="exp1", case_id="case_01_query_145_canonical")
    assert second.ingest_status == IngestStatus.SCOREABLE
    assert second.inserted_events == 0
    assert second.deduplicated_events == 6
    assert second.quarantined_events == 0
    assert ledger.count_all_events() == 6

    # Re-ingest shuffled lines with matching manifest digest -> still 100% deduplicated!
    b2 = tmp_path / "b1_shuffled"
    b2.mkdir()
    lines = (b1 / "events.jsonl").read_text(encoding="utf-8").splitlines()
    shuffled_bytes = ("\n".join(reversed(lines)) + "\n").encode("utf-8")
    (b2 / "events.jsonl").write_bytes(shuffled_bytes)
    result_bytes = (b1 / "result.json").read_bytes()
    (b2 / "result.json").write_bytes(result_bytes)
    manifest = json.loads((b1 / "manifest.json").read_text(encoding="utf-8"))
    manifest["files"]["events.jsonl"] = {
        "sha256": sha256_raw_bytes(shuffled_bytes),
        "size_bytes": len(shuffled_bytes),
    }
    (b2 / "manifest.json").write_bytes((json.dumps(manifest, indent=2) + "\n").encode("utf-8"))

    third = ingest_bundle(ledger, b2, experiment_id="exp1", case_id="case_01_query_145_canonical")
    assert third.inserted_events == 0
    assert third.deduplicated_events == 6
    assert third.quarantined_events == 0
    assert ledger.count_all_events() == 6


def test_conflicting_event_id_and_seq_quarantined_never_overwritten(tmp_path: Path) -> None:
    ledger = EvalLedger(tmp_path / "eval.sqlite3")
    b_orig = make_v1_bundle(tmp_path / "orig", run_id="run-q-001", net_cents=14500)
    out1 = ingest_bundle(ledger, b_orig, experiment_id="exp1", case_id="case_01_query_145_canonical")
    assert out1.scoreable is True

    orig_events = ledger.get_events("run-q-001")
    orig_seq5 = next(e for e in orig_events if e["seq"] == 5)
    assert "14500" in orig_seq5["payload_json"]

    # Conflicting bundle with SAME (producer_id, event_id) but 24500 payload -> MUST quarantine and NOT overwrite!
    b_conflict = make_v1_bundle(tmp_path / "conflict", run_id="run-q-001", net_cents=24500)
    out2 = ingest_bundle(ledger, b_conflict, experiment_id="exp1", case_id="case_01_query_145_canonical")
    assert out2.ingest_status == IngestStatus.QUARANTINED
    assert out2.scoreable is False
    assert out2.quarantined_events >= 1

    # Verify original ledger event was NEVER overwritten!
    after_events = ledger.get_events("run-q-001")
    after_seq5 = next(e for e in after_events if e["seq"] == 5)
    assert after_seq5["canonical_digest"] == orig_seq5["canonical_digest"]
    assert "14500" in after_seq5["payload_json"]
    assert "24500" not in after_seq5["payload_json"]

    q_rows = ledger.list_quarantine(run_id="run-q-001")
    assert any(r["reason_code"] == "EVENT_ID_PAYLOAD_CONFLICT" for r in q_rows)

    # Seq conflict: different event_id trying to occupy already-committed (producer_id, run_id, seq=5)
    b_seq_conf = tmp_path / "seq_conflict"
    b_seq_conf.mkdir()
    raw_lines = [json.loads(l) for l in (b_orig / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    raw_lines[4]["event_id"] = "run-q-001-e05-different-id"
    write_bundle(
        b_seq_conf,
        events=raw_lines,
        result=json.loads((b_orig / "result.json").read_text(encoding="utf-8")),
    )
    out3 = ingest_bundle(ledger, b_seq_conf, experiment_id="exp1")
    assert out3.ingest_status == IngestStatus.QUARANTINED
    q_rows_after = ledger.list_quarantine(run_id="run-q-001")
    assert any(r["reason_code"] == "RUN_SEQ_CONFLICT" for r in q_rows_after)


def test_half_written_digest_mismatch_duplicate_keys_and_unknown_major(tmp_path: Path) -> None:
    ledger = EvalLedger(tmp_path / "eval.sqlite3")

    # Half-written bundle missing manifest.json
    b_hw = make_v1_bundle(tmp_path / "half_written", run_id="run-hw-001", write_manifest=False)
    o_hw = ingest_bundle(ledger, b_hw, experiment_id="exp1")
    assert o_hw.ingest_status == IngestStatus.DIAGNOSTIC_ONLY
    assert o_hw.scoreable is False
    assert any(d.code == "MANIFEST_MISSING" for d in o_hw.diagnostics)

    # Corrupted manifest SHA-256 digest
    b_bad_sha = make_v1_bundle(tmp_path / "bad_sha", run_id="run-badsha-001", corrupt_events_digest=True)
    o_sha = ingest_bundle(ledger, b_bad_sha, experiment_id="exp1")
    assert o_sha.ingest_status == IngestStatus.DIAGNOSTIC_ONLY
    assert o_sha.scoreable is False
    assert any(d.code == "MANIFEST_DIGEST_MISMATCH" for d in o_sha.diagnostics)

    # Duplicate JSON key inside result.json rejected strictly
    b_dupkey = make_v1_bundle(tmp_path / "dupkey", run_id="run-dupkey-001")
    (b_dupkey / "result.json").write_bytes(b'{"schema_version":"1.0","schema_version":"1.0"}\n')
    o_dk = ingest_bundle(ledger, b_dupkey, experiment_id="exp1")
    assert o_dk.scoreable is False
    assert any(d.code == "RESULT_INVALID" for d in o_dk.diagnostics)

    # Unsupported major version 2.0 rejected as diagnostic_only / unscorable
    b_v2 = make_v1_bundle(tmp_path / "v2", run_id="run-v2-001")
    ev_lines = [json.loads(l) for l in (b_v2 / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    ev_lines[0]["schema_version"] = "2.0"
    write_bundle(
        b_v2,
        events=ev_lines,
        result=json.loads((b_v2 / "result.json").read_text(encoding="utf-8")),
        manifest_overrides={"schema_version": "2.0"},
    )
    o_v2 = ingest_bundle(ledger, b_v2, experiment_id="exp1")
    assert o_v2.scoreable is False
    assert any(d.code == "UNSUPPORTED_SCHEMA_MAJOR" for d in o_v2.diagnostics)


def test_privacy_sentinel_secret_raw_sql_and_unknown_tokens_preserved_as_null(tmp_path: Path) -> None:
    ledger = EvalLedger(tmp_path / "eval.sqlite3")

    # Unknown tokens & cost remain SQL NULL (None), never coerced to 0!
    b_clean = make_v1_bundle(tmp_path / "clean", run_id="run-null-usage-001")
    o_clean = ingest_bundle(ledger, b_clean, experiment_id="exp1")
    assert o_clean.scoreable is True
    assert o_clean.privacy_passed is True
    run_row = ledger.get_run("run-null-usage-001")
    assert run_row is not None
    assert run_row["tokens_in"] is None
    assert run_row["tokens_out"] is None
    assert run_row["cost_cents"] is None

    # Privacy sentinel leaked in summary
    b_sent = make_v1_bundle(
        tmp_path / "sentinel",
        run_id="run-sent-001",
        summary="Leaked token: EVAL_PRIVACY_SENTINEL_CASE01 and SELECT * FROM orders",
    )
    o_sent = ingest_bundle(
        ledger,
        b_sent,
        experiment_id="exp1",
        custom_sentinels=["EVAL_PRIVACY_SENTINEL_CASE01"],
    )
    assert o_sent.privacy_passed is False
    codes = {d.code for d in o_sent.diagnostics}
    assert any("SENTINEL" in c for c in codes)
    assert any("RAW_SQL" in c for c in codes)
