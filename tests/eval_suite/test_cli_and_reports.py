"""End-to-end CLI, static JSON/HTML report, CI exit-code gate, XSS safety, and subprocess adapter tests."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from eval_suite.cli import main as cli_main
from eval_suite.contract import default_contracts_dir
from tests.eval_suite.bundle_builder import make_v1_bundle


def test_cli_cases_ingest_idempotent_score_and_compare_pass_and_regression(tmp_path: Path, capsys) -> None:
    db = tmp_path / "cli_eval.sqlite3"
    fixtures = default_contracts_dir() / "fixtures"

    # 1. `cases` listing & sanitized request export
    rc = cli_main(["cases"])
    assert rc == 0
    cases_out = json.loads(capsys.readouterr().out)
    assert cases_out["count"] == 18

    req_out = tmp_path / "exported_req.json"
    rc = cli_main(["cases", "--export-request", "case_01_query_145_canonical", "--out", str(req_out)])
    assert rc == 0
    capsys.readouterr()
    req_data = json.loads(req_out.read_text(encoding="utf-8"))
    assert req_data["schema_version"] == "1.0"
    assert "case_id" not in req_data
    assert "expected_cents" not in json.dumps(req_data)

    # 2. `ingest` valid bundle twice -> idempotent dedup, exit 0 both times
    rc = cli_main([
        "ingest",
        "--db", str(db),
        "--bundle", str(fixtures / "valid_net_sales_direct"),
        "--experiment", "baseline_exp",
        "--case-id", "case_01_query_145_canonical",
    ])
    assert rc == 0
    ing1 = json.loads(capsys.readouterr().out)
    assert ing1["inserted_events"] == 12
    assert ing1["deduplicated_events"] == 0

    rc = cli_main([
        "ingest",
        "--db", str(db),
        "--bundle", str(fixtures / "valid_net_sales_direct"),
        "--experiment", "baseline_exp",
        "--case-id", "case_01_query_145_canonical",
    ])
    assert rc == 0
    ing2 = json.loads(capsys.readouterr().out)
    assert ing2["inserted_events"] == 0
    assert ing2["deduplicated_events"] == 12

    # 3. `rescore` baseline -> exit 0, adapter_invocations == 0
    score_html = tmp_path / "baseline_score.html"
    rc = cli_main([
        "rescore",
        "--db", str(db),
        "--experiment", "baseline_exp",
        "--html-out", str(score_html),
    ])
    assert rc == 0
    rescore_out = json.loads(capsys.readouterr().out)
    assert rescore_out["adapter_invocations"] == 0
    assert rescore_out["scoring_mode"] == "rescore"
    assert score_html.exists()

    # 4. Ingest valid alternative trajectory as candidate_good -> compare PASS (exit 0)
    rc = cli_main([
        "ingest",
        "--db", str(db),
        "--bundle", str(fixtures / "valid_net_sales_alt_trajectory"),
        "--experiment", "candidate_good",
        "--case-id", "case_01_query_145_canonical",
    ])
    assert rc == 0
    capsys.readouterr()

    rc = cli_main(["score", "--db", str(db), "--experiment", "candidate_good"])
    assert rc == 0
    capsys.readouterr()

    cmp_json_ok = tmp_path / "cmp_ok.json"
    cmp_html_ok = tmp_path / "cmp_ok.html"
    rc = cli_main([
        "compare",
        "--db", str(db),
        "--baseline", "baseline_exp",
        "--candidate", "candidate_good",
        "--json-out", str(cmp_json_ok),
        "--html-out", str(cmp_html_ok),
    ])
    assert rc == 0
    cmp_ok = json.loads(capsys.readouterr().out)
    assert cmp_ok["gate_verdict"] == "pass"
    assert cmp_ok["exit_code"] == 0
    assert cmp_json_ok.exists()
    html_text = cmp_html_ok.read_text(encoding="utf-8")
    assert "http://" not in html_text and "https://" not in html_text  # Strictly offline self-contained HTML!

    # 5. Candidate regression (24500 duplicate refund bug) -> score exit 1, compare exit 1!
    b_reg = make_v1_bundle(tmp_path / "cand_reg", run_id="run-cand-24500", net_cents=24500, paid_cents=26000)
    rc = cli_main([
        "ingest",
        "--db", str(db),
        "--bundle", str(b_reg),
        "--experiment", "candidate_reg",
        "--case-id", "case_01_query_145_canonical",
    ])
    assert rc == 0
    capsys.readouterr()

    rc = cli_main(["score", "--db", str(db), "--experiment", "candidate_reg"])
    assert rc == 1
    capsys.readouterr()

    cmp_html_reg = tmp_path / "cmp_reg.html"
    rc = cli_main([
        "compare",
        "--db", str(db),
        "--baseline", "baseline_exp",
        "--candidate", "candidate_reg",
        "--html-out", str(cmp_html_reg),
    ])
    assert rc == 1
    cmp_reg = json.loads(capsys.readouterr().out)
    assert cmp_reg["gate_verdict"] == "fail"
    assert cmp_reg["summary"]["regression_count"] == 1
    assert cmp_reg["paired_cases"][0]["diff_kind"] == "regression"
    assert cmp_reg["paired_cases"][0]["blocking"] is True


def test_cli_tampered_bundle_undecidable_exit_2_and_xss_html_escaping(tmp_path: Path, capsys) -> None:
    db = tmp_path / "tamper.sqlite3"
    fixtures = default_contracts_dir() / "fixtures"

    # Baseline clean
    assert cli_main([
        "ingest", "--db", str(db),
        "--bundle", str(fixtures / "valid_net_sales_direct"),
        "--experiment", "base_exp",
        "--case-id", "case_01_query_145_canonical",
    ]) == 0
    capsys.readouterr()
    assert cli_main(["score", "--db", str(db), "--experiment", "base_exp"]) == 0
    capsys.readouterr()

    # Tampered manifest digest -> ingest exits 2 (diagnostic_only), score exits 2 (unscorable), compare exits 2 (undecidable)
    b_tamp = make_v1_bundle(
        tmp_path / "tampered",
        run_id="run-tampered-01",
        corrupt_events_digest=True,
    )
    rc_ing = cli_main([
        "ingest", "--db", str(db),
        "--bundle", str(b_tamp),
        "--experiment", "cand_tampered",
        "--case-id", "case_01_query_145_canonical",
    ])
    assert rc_ing == 2
    capsys.readouterr()

    rc_sc = cli_main(["score", "--db", str(db), "--experiment", "cand_tampered"])
    assert rc_sc == 2
    capsys.readouterr()

    rc_cmp = cli_main([
        "compare", "--db", str(db),
        "--baseline", "base_exp",
        "--candidate", "cand_tampered",
    ])
    assert rc_cmp == 2
    cmp_tamp = json.loads(capsys.readouterr().out)
    assert cmp_tamp["gate_verdict"] == "undecidable"

    # XSS safety: malicious <script> inside experiment/run metadata is escaped in static HTML
    b_xss = make_v1_bundle(
        tmp_path / "xss_bundle",
        run_id="run-xss-01",
        net_cents=24500,
    )
    bad_exp = 'cand_<script>alert("xss")</script>'
    assert cli_main([
        "ingest", "--db", str(db),
        "--bundle", str(b_xss),
        "--experiment", bad_exp,
        "--case-id", "case_01_query_145_canonical",
    ]) == 0
    capsys.readouterr()
    assert cli_main(["score", "--db", str(db), "--experiment", bad_exp]) == 1
    capsys.readouterr()

    xss_html = tmp_path / "xss.html"
    assert cli_main([
        "compare", "--db", str(db),
        "--baseline", "base_exp",
        "--candidate", bad_exp,
        "--html-out", str(xss_html),
    ]) == 1
    capsys.readouterr()
    rendered = xss_html.read_text(encoding="utf-8")
    assert '<script>alert("xss")</script>' not in rendered
    assert "&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;" in rendered


def test_cli_live_run_subprocess_adapter_strips_private_env_and_records_live_mode(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """Verify `agent-eval run` crosses a subprocess boundary, strips AGENT_EVAL_SCORING_STORE, and scores LIVE_RUN."""
    monkeypatch.setenv("AGENT_EVAL_SCORING_STORE", str(tmp_path / "secret_gold.json"))

    # Tiny external synthetic SUT script (zero imports of eval_suite scoring store)
    sut_script = tmp_path / "mock_sut.py"
    sut_script.write_text(
        """
import json, os, sys
from pathlib import Path

assert "AGENT_EVAL_SCORING_STORE" not in os.environ, "Private scoring store env leaked into SUT!"
req_path = Path(sys.argv[1])
out_dir = Path(sys.argv[2])
req = json.loads(req_path.read_text(encoding="utf-8"))
assert "case_id" not in req and "expected_cents" not in req

# Copy frozen valid_net_sales_direct fixture adjusted to caller's run_id & request_id
import hashlib
src = Path(sys.argv[3])
events = [json.loads(l) for l in (src / "events.jsonl").read_text(encoding="utf-8").splitlines()]
result = json.loads((src / "result.json").read_text(encoding="utf-8"))
manifest = json.loads((src / "manifest.json").read_text(encoding="utf-8"))

new_run = req["run_id"]
new_req = req["request_id"]
for e in events:
    e["run_id"] = new_run
    e["event_id"] = f"{new_run}-e{e['seq']:02d}"
    if e["type"] == "run.started":
        e["payload"]["request_id"] = new_req
    if e["type"] == "tool.completed":
        for ev in e["payload"].get("evidence", []):
            ev["run_id"] = new_run
            ev["origin_event_id"] = e["event_id"]
    if e["type"] in ("model.started", "model.completed"):
        e["payload"]["observation_event_ids"] = [
            f"{new_run}-e{int(x.rsplit('-e', 1)[1]):02d}" for x in e["payload"]["observation_event_ids"]
        ]
    if e["type"] in ("tool.started", "tool.completed") and e["payload"].get("decision_event_id"):
        num = int(e["payload"]["decision_event_id"].rsplit("-e", 1)[1])
        e["payload"]["decision_event_id"] = f"{new_run}-e{num:02d}"

result["run_id"] = new_run
result["request_id"] = new_req
manifest["run_id"] = new_run
manifest["request_id"] = new_req
manifest["terminal_event_id"] = events[-1]["event_id"]
manifest["files"].pop("request.json", None)

out_dir.mkdir(parents=True, exist_ok=True)
ev_bytes = ("\\n".join(json.dumps(e, separators=(",", ":"), ensure_ascii=False) for e in events) + "\\n").encode("utf-8")
res_bytes = (json.dumps(result, indent=2, ensure_ascii=False) + "\\n").encode("utf-8")
(out_dir / "events.jsonl").write_bytes(ev_bytes)
(out_dir / "result.json").write_bytes(res_bytes)
manifest["files"]["events.jsonl"] = {"sha256": hashlib.sha256(ev_bytes).hexdigest(), "size_bytes": len(ev_bytes)}
manifest["files"]["result.json"] = {"sha256": hashlib.sha256(res_bytes).hexdigest(), "size_bytes": len(res_bytes)}
(out_dir / "manifest.json").write_bytes((json.dumps(manifest, indent=2, ensure_ascii=False) + "\\n").encode("utf-8"))
""",
        encoding="utf-8",
    )

    db = tmp_path / "live.sqlite3"
    fixture_src = default_contracts_dir() / "fixtures" / "valid_net_sales_direct"
    # Pass explicit default gold store path since we overrode env var to test stripping
    gold_path = default_contracts_dir().parent / "scoring_store" / "dev_v1" / "gold.json"

    rc = cli_main([
        "run",
        "--db", str(db),
        "--experiment", "live_exp",
        "--case-id", "case_01_query_145_canonical",
        "--work-dir", str(tmp_path / "work"),
        "--scoring-store", str(gold_path),
        "--cmd", sys.executable, str(sut_script), "{request}", "{out}", str(fixture_src),
    ])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["adapter_returncode"] == 0
    assert out["ingest"]["scoreable"] is True
    assert out["score"]["scoring_mode"] == "live_run"
    assert out["score"]["adapter_invocations"] == 1
    assert out["score"]["overall_status"] == "pass"
