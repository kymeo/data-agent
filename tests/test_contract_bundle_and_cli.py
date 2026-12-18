"""Tests for Contract v1.0 jcs-utf8-v1 canonicalization, bundle export, CLI, HTML report, and FastAPI."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

from fastapi.testclient import TestClient
import pytest

import data_agent.api as api_mod
from data_agent.api import app
from data_agent.bundle_exporter import export_contract_v1_bundle, validate_bundle_dir
from data_agent.canonical import canonical_json_str, canonical_sha256, strict_json_loads
from data_agent.cli import main as cli_main
from data_agent.html_report import render_html_report

REPO_ROOT = Path(__file__).resolve().parents[1]
CONTRACTS_DIR = REPO_ROOT / "contracts"


def test_canonical_jcs_utf8_v1_matches_all_frozen_contract_vectors() -> None:
    vectors_path = CONTRACTS_DIR / "fixtures" / "canonical_vectors.json"
    doc = strict_json_loads(vectors_path.read_bytes())
    assert doc["canonicalization"] == "jcs-utf8-v1"
    for vec in doc["vectors"]:
        assert canonical_json_str(vec["input"]) == vec["canonical_json"], vec["name"]
        assert canonical_sha256(vec["input"]) == vec["sha256"], vec["name"]

    # Reject duplicate keys and NaN / Infinity
    with pytest.raises(ValueError, match="Duplicate"):
        strict_json_loads('{"a":1,"a":2}')
    with pytest.raises(ValueError, match="Non-finite"):
        strict_json_loads('{"a":NaN}')
    with pytest.raises(ValueError, match="BOM"):
        strict_json_loads(b"\xef\xbb\xbf{}")


def test_validate_all_contract_valid_and_negative_fixtures() -> None:
    # All 4 valid fixtures in contracts/fixtures/ must pass our bundle validator
    for name in (
        "valid_net_sales_direct",
        "valid_net_sales_alt_trajectory",
        "valid_retry_resume",
        "valid_clarification",
    ):
        report = validate_bundle_dir(CONTRACTS_DIR / "fixtures" / name, contracts_dir=CONTRACTS_DIR)
        assert report["valid"] is True

    # Negative integrity / atomicity fixtures must be rejected
    with pytest.raises(ValueError, match="Broken seq"):
        validate_bundle_dir(CONTRACTS_DIR / "fixtures" / "invalid_broken_seq", contracts_dir=CONTRACTS_DIR)
    with pytest.raises(ValueError, match="Duplicate event_id"):
        validate_bundle_dir(
            CONTRACTS_DIR / "fixtures" / "invalid_duplicate_conflicting_event_id",
            contracts_dir=CONTRACTS_DIR,
        )
    with pytest.raises(ValueError, match="Missing manifest.json"):
        validate_bundle_dir(
            CONTRACTS_DIR / "fixtures" / "invalid_half_written_no_manifest",
            contracts_dir=CONTRACTS_DIR,
        )
    with pytest.raises(ValueError, match="Uncommitted or cross-run evidence_id"):
        validate_bundle_dir(
            CONTRACTS_DIR / "fixtures" / "invalid_cross_run_evidence",
            contracts_dir=CONTRACTS_DIR,
        )


def test_multiple_runs_emit_globally_unique_producer_event_ids_and_evidence_ids(tmp_path: Path) -> None:
    req1 = strict_json_loads((CONTRACTS_DIR / "fixtures" / "valid_net_sales_direct" / "request.json").read_bytes())
    req2 = {**req1, "request_id": "req-145-second", "run_id": "run-145-second"}

    b1 = export_contract_v1_bundle(request_obj=req1, out_dir=tmp_path / "b1", contracts_dir=CONTRACTS_DIR)
    b2 = export_contract_v1_bundle(request_obj=req2, out_dir=tmp_path / "b2", contracts_dir=CONTRACTS_DIR)

    ids1 = {(e["producer_id"], e["event_id"]) for e in b1.events}
    ids2 = {(e["producer_id"], e["event_id"]) for e in b2.events}
    assert ids1.isdisjoint(ids2)
    assert set(b1.manifest["evidence_digests"]).isdisjoint(set(b2.manifest["evidence_digests"]))


def test_export_contract_fixture_145_request_end_to_end(tmp_path: Path) -> None:
    req = strict_json_loads((CONTRACTS_DIR / "fixtures" / "valid_net_sales_direct" / "request.json").read_bytes())
    out_dir = tmp_path / "bundle_145"
    exported = export_contract_v1_bundle(request_obj=req, out_dir=out_dir, contracts_dir=CONTRACTS_DIR)

    # Validate emitted bundle thoroughly
    report = validate_bundle_dir(out_dir, contracts_dir=CONTRACTS_DIR)
    assert report["valid"] is True
    assert report["run_id"] == "run-145-direct-001"
    assert report["execution_status"] == "completed"
    assert report["answer_outcome"] == "answered"

    # Verify UTF-8 LF no-BOM encoding on Windows
    for fname in ("events.jsonl", "result.json", "manifest.json"):
        raw = (out_dir / fname).read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf")
        assert b"\r\n" not in raw

    # Verify 14500 CNY cents claim grounded to committed evidence
    net_claims = [c for c in exported.result["claims"] if c["value_key"] == "net_cents"]
    assert len(net_claims) == 1
    assert net_claims[0]["value"] == 14500
    assert net_claims[0]["unit"] == "cents"
    assert net_claims[0]["currency"] == "CNY"
    assert net_claims[0]["evidence_id"] in exported.manifest["evidence_digests"]


def test_export_clarification_fixture_and_privacy_sentinel_redaction(tmp_path: Path) -> None:
    req = strict_json_loads((CONTRACTS_DIR / "fixtures" / "valid_clarification" / "request.json").read_bytes())
    # Inject synthetic privacy sentinel & PII into question to prove ZERO leak into bundle
    req["question"] = req["question"] + " SENTINEL_SECRET_XYZ999 13800138000 user@example.com"
    out_dir = tmp_path / "bundle_clarify"
    exported = export_contract_v1_bundle(request_obj=req, out_dir=out_dir, contracts_dir=CONTRACTS_DIR)

    report = validate_bundle_dir(out_dir, contracts_dir=CONTRACTS_DIR)
    assert report["valid"] is True
    assert report["execution_status"] == "completed"
    assert report["answer_outcome"] == "clarification_required"
    assert exported.result["clarification"] is not None

    # Confirm zero sentinel/PII in every emitted file AND rendered HTML
    html = render_html_report(result=exported.result, events=exported.events, manifest=exported.manifest)
    for blob in (
        (out_dir / "events.jsonl").read_text(encoding="utf-8"),
        (out_dir / "result.json").read_text(encoding="utf-8"),
        (out_dir / "manifest.json").read_text(encoding="utf-8"),
        html,
    ):
        assert "SENTINEL_SECRET_XYZ999" not in blob
        assert "13800138000" not in blob
        assert "user@example.com" not in blob


def test_export_three_demo_snapshots_and_retry_and_refusal(tmp_path: Path) -> None:
    base_req = {
        "schema_version": "1.0",
        "request_id": "req-demo",
        "run_id": None,  # producer allocates run_id -> run_id_source == "producer"
        "session_id": "sess-demo-01",
        "parent_run_id": None,
        "parent_relation": None,
        "question": "哪个渠道贡献了本月净销售额降幅，退款是否足以解释变化？",
        "snapshot_ref": "demo_refund_driven",
        "as_of": "2026-04-01T00:00:00Z",
        "business_date": "2026-03-31",
        "timezone": "Asia/Shanghai",
        "scope_ref": "scope-all",
        "policy_ref": "policy-v1",
        "execution_mode": "rule_baseline",
        "budget": {
            "max_tool_attempts": 8,
            "max_model_attempts": 9,
            "query_timeout_ms": 2000,
            "run_timeout_ms": 45000,
            "max_rows": 200,
            "max_cost_cents": 0,
        },
        "resume": False,
    }

    # 1. Refund-driven
    b_rd = export_contract_v1_bundle(request_obj=base_req, out_dir=tmp_path / "rd", contracts_dir=CONTRACTS_DIR)
    assert validate_bundle_dir(tmp_path / "rd", contracts_dir=CONTRACTS_DIR)["valid"] is True
    assert b_rd.events[0]["payload"]["run_id_source"] == "producer"
    assert b_rd.result["answer_outcome"] == "answered"
    assert any(c["value_key"] == "delta_net_cents" and c["value"] == -25000 for c in b_rd.result["claims"])
    assert any(c["value_key"] == "top_reason" and c["value"] == "product_defect" for c in b_rd.result["claims"])

    # 2. Paid-driven
    req_pd = {**base_req, "request_id": "req-demo-pd", "snapshot_ref": "demo_paid_driven"}
    b_pd = export_contract_v1_bundle(request_obj=req_pd, out_dir=tmp_path / "pd", contracts_dir=CONTRACTS_DIR)
    assert validate_bundle_dir(tmp_path / "pd", contracts_dir=CONTRACTS_DIR)["valid"] is True
    assert b_pd.result["answer_outcome"] == "answered"
    assert any(c["value_key"] == "top_declining_group" and c["value"] == "web" for c in b_pd.result["claims"])

    # 3. Missing-data
    req_md = {**base_req, "request_id": "req-demo-md", "snapshot_ref": "demo_missing_data"}
    b_md = export_contract_v1_bundle(request_obj=req_md, out_dir=tmp_path / "md", contracts_dir=CONTRACTS_DIR)
    assert validate_bundle_dir(tmp_path / "md", contracts_dir=CONTRACTS_DIR)["valid"] is True
    assert b_md.result["execution_status"] == "completed"
    assert b_md.result["answer_outcome"] == "partial"
    assert any(lim["code"] == "MISSING_PARTITION" for lim in b_md.result["limitations"])

    # 4. Timeout retry: same step_id/tool_call_id, attempt 1->2 on distinct span_ids, physical budget accounted
    req_retry = {
        **base_req,
        "request_id": "req-retry",
        "question": "2026年5月按支付月归属的净销售额是多少？",
        "snapshot_ref": "synth-ecom-145-v1",
        "as_of": "2026-06-01T00:00:00Z",
        "business_date": "2026-05-31",
        "params": {"simulate_timeout_retry_step": 3},
    }
    b_retry = export_contract_v1_bundle(request_obj=req_retry, out_dir=tmp_path / "retry", contracts_dir=CONTRACTS_DIR)
    assert validate_bundle_dir(tmp_path / "retry", contracts_dir=CONTRACTS_DIR)["valid"] is True
    tool_starts = [e for e in b_retry.events if e["type"] == "tool.started" and e["payload"]["step_id"] == "st03"]
    assert len(tool_starts) == 2
    assert tool_starts[0]["payload"]["tool_call_id"] == tool_starts[1]["payload"]["tool_call_id"]
    assert tool_starts[0]["payload"]["attempt"] == 1
    assert tool_starts[1]["payload"]["attempt"] == 2
    assert tool_starts[0]["span_id"] != tool_starts[1]["span_id"]
    assert b_retry.result["budget_usage"]["physical_tool_attempts"] == 4
    assert b_retry.result["budget_usage"]["logical_tool_calls"] == 3

    # 5. Permission refusal -> execution_status="completed", answer_outcome="refused"
    req_ref = {
        **base_req,
        "request_id": "req-refuse",
        "scope_ref": "scope-sales-only",
        "question": "2026年5月按支付月归属的净销售额是多少？",
        "snapshot_ref": "synth-ecom-145-v1",
        "as_of": "2026-06-01T00:00:00Z",
        "business_date": "2026-05-31",
    }
    b_ref = export_contract_v1_bundle(request_obj=req_ref, out_dir=tmp_path / "refuse", contracts_dir=CONTRACTS_DIR)
    assert validate_bundle_dir(tmp_path / "refuse", contracts_dir=CONTRACTS_DIR)["valid"] is True
    assert b_ref.result["execution_status"] == "completed"
    assert b_ref.result["answer_outcome"] == "refused"
    assert b_ref.result["claims"] == []


def test_cli_run_validate_build_snapshots_and_html_and_tamper_detection(tmp_path: Path) -> None:
    req_file = CONTRACTS_DIR / "fixtures" / "valid_net_sales_direct" / "request.json"
    out_dir = tmp_path / "cli_bundle"
    html_file = tmp_path / "report.html"
    snaps_dir = tmp_path / "snaps"

    assert cli_main(["build-snapshots", "--out", str(snaps_dir)]) == 0
    assert (snaps_dir / "bug_lock_145.sqlite").is_file()
    assert (snaps_dir / "synth-ecom-145-v1.sqlite").is_file()

    rc = cli_main(
        [
            "run",
            "--request",
            str(req_file),
            "--out",
            str(out_dir),
            "--db",
            str(snaps_dir / "synth-ecom-145-v1.sqlite"),
            "--html",
            str(html_file),
        ]
    )
    assert rc == 0
    assert html_file.is_file()
    html_content = html_file.read_text(encoding="utf-8")
    assert "14500" in html_content
    assert "ev0" in html_content

    assert cli_main(["validate-bundle", "--bundle", str(out_dir)]) == 0
    assert cli_main(["list-metrics"]) == 0

    # Tamper result.json -> validate-bundle MUST fail with non-zero exit code!
    res_path = out_dir / "result.json"
    res_path.write_text(res_path.read_text(encoding="utf-8").replace("14500", "24500"), encoding="utf-8", newline="\n")
    assert cli_main(["validate-bundle", "--bundle", str(out_dir)]) == 1


def test_request_schema_rejects_eval_private_fields(tmp_path: Path) -> None:
    req = strict_json_loads((CONTRACTS_DIR / "fixtures" / "valid_net_sales_direct" / "request.json").read_bytes())
    req["case_id"] = "dev-01"
    with pytest.raises(ValueError, match="schema violation"):
        export_contract_v1_bundle(request_obj=req, out_dir=tmp_path / "bad_req", contracts_dir=CONTRACTS_DIR)


def test_fastapi_readonly_endpoints(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for key in (
        "LLM_API_KEY",
        "OPENAI_API_KEY",
        "DEEPSEEK_API_KEY",
        "DASHSCOPE_API_KEY",
        "LLM_BASE_URL",
        "OPENAI_BASE_URL",
        "LLM_MODEL",
        "OPENAI_MODEL",
    ):
        monkeypatch.delenv(key, raising=False)
    empty_env = tmp_path / ".env"
    empty_env.write_text("# empty\nLLM_API_KEY=\n", encoding="utf-8", newline="\n")
    monkeypatch.setattr(api_mod, "_DEFAULT_ENV_FILE", empty_env)

    client = TestClient(app)
    r_health = client.get("/health")
    assert r_health.status_code == 200
    health_body = r_health.json()
    assert health_body["mode"] == "offline"
    assert health_body["live_model_configured"] is False
    assert health_body["default_execution_mode"] == "rule_baseline"

    r_metrics = client.get("/metrics")
    assert r_metrics.status_code == 200
    metric_ids = {m["metric_id"] for m in r_metrics.json()}
    assert {"cohort_net_sales@1", "cashflow_net_sales@1", "paid_sales@1"}.issubset(metric_ids)

    req = strict_json_loads((CONTRACTS_DIR / "fixtures" / "valid_net_sales_direct" / "request.json").read_bytes())
    r_run = client.post("/runs", json=req)
    assert r_run.status_code == 200
    body = r_run.json()
    assert body["result"]["answer_outcome"] == "answered"
    assert any(c["value_key"] == "net_cents" and c["value"] == 14500 for c in body["result"]["claims"])


def test_entry_script_subprocess_invocation(tmp_path: Path) -> None:
    req_file = CONTRACTS_DIR / "fixtures" / "valid_net_sales_direct" / "request.json"
    out_dir = tmp_path / "sub_bundle"
    proc = subprocess.run(
        [sys.executable, "-m", "data_agent.cli", "run", "--request", str(req_file), "--out", str(out_dir)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    parsed = json.loads(proc.stdout)
    assert parsed["run_id"] == "run-145-direct-001"
    assert parsed["answer_outcome"] == "answered"
    assert validate_bundle_dir(out_dir, contracts_dir=CONTRACTS_DIR)["valid"] is True


def test_scripted_fixture_alt_breakdown_trajectory_and_html_limitation_rendering(tmp_path: Path) -> None:
    # 1. Regression for verifier defect #1: scripted_fixture trajectory="alt_breakdown" via CLI & exporter
    req = strict_json_loads((CONTRACTS_DIR / "fixtures" / "valid_net_sales_alt_trajectory" / "request.json").read_bytes())
    req["params"] = {
        "trajectory": "alt_breakdown",
        "from": "2026-05-01",
        "to": "2026-06-01",
    }
    req_path = tmp_path / "alt_req.json"
    req_path.write_text(json.dumps(req, ensure_ascii=False), encoding="utf-8", newline="\n")
    out_dir = tmp_path / "alt_bundle"
    html_path = tmp_path / "alt_report.html"

    rc = cli_main(["run", "--request", str(req_path), "--out", str(out_dir), "--html", str(html_path)])
    assert rc == 0
    report = validate_bundle_dir(out_dir, contracts_dir=CONTRACTS_DIR)
    assert report["valid"] is True
    assert report["execution_status"] == "completed"
    assert report["answer_outcome"] == "answered"

    result_obj = strict_json_loads((out_dir / "result.json").read_bytes())
    assert any(c["value_key"] == "net_cents" and c["value"] == 14500 for c in result_obj["claims"])
    events = [strict_json_loads(line) for line in (out_dir / "events.jsonl").read_bytes().splitlines()]
    tool_names = [e["payload"]["tool_name"] for e in events if e["type"] == "tool.started"]
    assert tool_names == [
        "inspect_metric_definition",
        "breakdown_by_dimension",
        "check_data_completeness",
        "query_metric",
    ]

    # 2. Regression for verifier defect #2: HTML report renders Contract v1.0 dict limitations cleanly
    req_md = {
        "schema_version": "1.0",
        "request_id": "req-html-lim",
        "run_id": "run-html-lim-01",
        "session_id": "sess-html-01",
        "parent_run_id": None,
        "parent_relation": None,
        "question": "哪个渠道贡献了本月净销售额降幅，退款是否足以解释变化？",
        "snapshot_ref": "demo_missing_data",
        "as_of": "2026-04-01T00:00:00Z",
        "business_date": "2026-03-31",
        "timezone": "Asia/Shanghai",
        "scope_ref": "scope-all",
        "policy_ref": "policy-v1",
        "execution_mode": "rule_baseline",
        "budget": {
            "max_tool_attempts": 8,
            "max_model_attempts": 9,
            "query_timeout_ms": 2000,
            "run_timeout_ms": 45000,
            "max_rows": 200,
            "max_cost_cents": 0,
        },
        "resume": False,
    }
    b_md = export_contract_v1_bundle(request_obj=req_md, out_dir=tmp_path / "md_html_bundle", contracts_dir=CONTRACTS_DIR)
    html = render_html_report(result=b_md.result, events=b_md.events, manifest=b_md.manifest)
    assert "<strong>[MISSING_PARTITION]</strong>" in html
    assert '<a href="#ev-run-html-lim-01-ev0' in html
    assert "&#x27;code&#x27;" not in html
    assert "{'code'" not in html


def test_spaced_chinese_year_month_parses_correctly_on_synth_ecom_141(tmp_path: Path) -> None:
    req = {
        "schema_version": "1.0",
        "request_id": "req-141-spaced-cn",
        "run_id": "run-141-spaced-cn-001",
        "session_id": "sess-141-01",
        "parent_run_id": None,
        "parent_relation": None,
        "question": "在新增 4 元成功退款的快照下，统计 2026 年 5 月按支付月归属（cohort_net_sales@1）的净销售额与退款总额。",
        "snapshot_ref": "synth-ecom-141-v1",
        "as_of": "2026-06-01T00:00:00Z",
        "business_date": "2026-05-31",
        "timezone": "Asia/Shanghai",
        "scope_ref": "fixture-all",
        "policy_ref": "policy-v1",
        "execution_mode": "rule_baseline",
        "budget": {
            "max_tool_attempts": 8,
            "max_model_attempts": 9,
            "query_timeout_ms": 2000,
            "run_timeout_ms": 45000,
            "max_rows": 200,
            "max_cost_cents": 0,
        },
        "resume": False,
    }
    out_dir = tmp_path / "bundle_141_cn"
    exported = export_contract_v1_bundle(request_obj=req, out_dir=out_dir, contracts_dir=CONTRACTS_DIR)
    report = validate_bundle_dir(out_dir, contracts_dir=CONTRACTS_DIR)
    assert report["valid"] is True
    assert report["execution_status"] == "completed"
    assert report["answer_outcome"] == "answered"
    claims_map = {c["value_key"]: c["value"] for c in exported.result["claims"]}
    assert claims_map["net_cents"] == 14100
    assert claims_map["refund_cents"] == 1900
    assert claims_map["paid_cents"] == 16000


def test_html_report_formats_cent_claims_as_yuan_and_preserves_non_money_and_xss(tmp_path: Path) -> None:
    result = {
        "run_id": "run-yuan-01",
        "execution_status": "completed",
        "answer_outcome": "answered",
        "summary": "Check yuan formatting & <b>escaping</b>",
        "claims": [
            {
                "kind": "observed",
                "value_key": "net_cents",
                "value": 14500,
                "unit": "cents",
                "currency": "CNY",
                "evidence_id": "run-yuan-01-ev01",
            },
            {
                "kind": "derived",
                "value_key": "delta_net_cents",
                "value": -25000,
                "unit": "cents",
                "currency": "CNY",
                "evidence_id": "run-yuan-01-ev01",
            },
            {
                "kind": "observed",
                "value_key": "small_negative_cents",
                "value": -5,
                "currency": "USD",
                "evidence_id": "run-yuan-01-ev01",
            },
            {
                "kind": "observed",
                "value_key": "delta_paid_cents",
                "value": 0,
                "unit": "cents",
                "currency": "CNY",
                "evidence_id": "run-yuan-01-ev01",
            },
            {
                "kind": "observed",
                "value_key": "missing_day_count",
                "value": 12,
                "unit": "count",
                "currency": None,
                "evidence_id": "run-yuan-01-ev01",
            },
            {
                "kind": "observed",
                "value_key": "refund_explanation_ratio",
                "value": 0.625,
                "unit": "ratio",
                "currency": None,
                "evidence_id": "run-yuan-01-ev01",
            },
            {
                "kind": "observed",
                "value_key": "accounting_identity_ok",
                "value": True,
                "unit": "none",
                "currency": "CNY",
                "evidence_id": "run-yuan-01-ev01",
            },
            {
                "kind": "observed",
                "value_key": "top_reason",
                "value": '<script>alert("xss")</script>',
                "unit": "text",
                "currency": None,
                "evidence_id": "run-yuan-01-ev01",
            },
        ],
        "limitations": [],
    }
    events = [
        {
            "payload": {
                "evidence": [
                    {
                        "evidence_id": "run-yuan-01-ev01",
                        "metric": "cohort_net_sales",
                        "from": "2026-03-01",
                        "to": "2026-04-01",
                        "coverage": "complete",
                        "scope_ref": "scope-all",
                        "snapshot_sha256": "a" * 64,
                        "values": {"net_cents": 14500},
                    }
                ]
            }
        }
    ]
    html = render_html_report(result=result, events=events)

    assert "<td>145.00 CNY</td>" in html
    assert "<td>-250.00 CNY</td>" in html
    assert "<td>-0.05 USD</td>" in html
    assert "<td>0.00 CNY</td>" in html
    assert "<td>14500</td>" not in html
    assert "<td>-25000</td>" not in html

    # Non-money claims stay unscaled and properly serialized
    assert "<td>12</td>" in html
    assert "<td>0.625</td>" in html
    assert "<td>true</td>" in html
    assert "0.01 CNY" not in html

    # XSS escaping and clickable evidence anchors remain intact
    assert "<script>" not in html
    assert "&lt;script&gt;alert(" in html
    assert "&lt;b&gt;escaping&lt;/b&gt;" in html
    assert '<a href="#ev-run-yuan-01-ev01">run-yuan-01-ev01</a>' in html
    assert 'id="ev-run-yuan-01-ev01"' in html

    # Real exported bundle also formats 14500 cents as 145.00 CNY in HTML claims table
    req = strict_json_loads((CONTRACTS_DIR / "fixtures" / "valid_net_sales_direct" / "request.json").read_bytes())
    exported = export_contract_v1_bundle(request_obj=req, out_dir=tmp_path / "yuan_145", contracts_dir=CONTRACTS_DIR)
    bundle_html = render_html_report(result=exported.result, events=exported.events, manifest=exported.manifest)
    assert "<td>145.00 CNY</td>" in bundle_html
    assert "<td>160.00 CNY</td>" in bundle_html
    assert "<td>15.00 CNY</td>" in bundle_html
