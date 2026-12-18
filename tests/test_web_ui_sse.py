"""Tests for FastAPI SSE /chat endpoint, /api/config-status, /eval-report, and Web UI."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
import pytest

import data_agent.api as api_mod
from data_agent.api import app
from data_agent.canonical import strict_json_loads

REPO_ROOT = Path(__file__).resolve().parents[1]
CONTRACTS_DIR = REPO_ROOT / "contracts"


def _parse_sse_stream(raw_text: str) -> list[tuple[str, dict[str, Any]]]:
    """Parse standard SSE `event: <name>\\ndata: <json>\\n\\n` frames."""
    events: list[tuple[str, dict[str, Any]]] = []
    normalized = raw_text.replace("\r\n", "\n")
    for block in normalized.split("\n\n"):
        block = block.strip()
        if not block:
            continue
        event_name = "message"
        data_lines: list[str] = []
        for line in block.split("\n"):
            if line.startswith("event:"):
                event_name = line[len("event:") :].strip()
            elif line.startswith("data:"):
                data_lines.append(line[len("data:") :].strip())
        if data_lines:
            events.append((event_name, json.loads("\n".join(data_lines))))
    return events


def _clear_llm_env(monkeypatch: pytest.MonkeyPatch) -> None:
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


def test_existing_endpoints_remain_backwards_compatible(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clear_llm_env(monkeypatch)
    empty_env = tmp_path / ".env"
    empty_env.write_text("# empty\nLLM_API_KEY=\n", encoding="utf-8", newline="\n")
    monkeypatch.setattr(api_mod, "_DEFAULT_ENV_FILE", empty_env)

    client = TestClient(app)

    r_health = client.get("/health")
    assert r_health.status_code == 200
    health_body = r_health.json()
    assert health_body["status"] == "ok"
    assert health_body["mode"] == "offline"
    assert health_body["live_model_configured"] is False
    assert health_body["default_execution_mode"] == "rule_baseline"

    r_metrics = client.get("/metrics")
    assert r_metrics.status_code == 200
    assert "cohort_net_sales@1" in {m["metric_id"] for m in r_metrics.json()}

    r_snaps = client.get("/snapshots")
    assert r_snaps.status_code == 200
    snap_refs = {s["snapshot_ref"] for s in r_snaps.json()}
    assert {"demo_refund_driven", "demo_paid_driven", "demo_missing_data", "bug_lock_145"}.issubset(snap_refs)

    req = strict_json_loads((CONTRACTS_DIR / "fixtures" / "valid_net_sales_direct" / "request.json").read_bytes())
    r_run = client.post("/runs", json=req)
    assert r_run.status_code == 200
    assert any(c["value_key"] == "net_cents" and c["value"] == 14500 for c in r_run.json()["result"]["claims"])


def test_config_status_never_leaks_api_key(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _clear_llm_env(monkeypatch)
    empty_env = tmp_path / ".env"
    empty_env.write_text("# empty\nLLM_API_KEY=\n", encoding="utf-8", newline="\n")
    monkeypatch.setattr(api_mod, "_DEFAULT_ENV_FILE", empty_env)

    client = TestClient(app)
    r_off = client.get("/api/config-status")
    assert r_off.status_code == 200
    body_off = r_off.json()
    assert body_off["live_model_configured"] is False
    assert isinstance(body_off["model"], str) and body_off["model"]
    assert isinstance(body_off["base_url_host"], str) and body_off["base_url_host"]
    assert "api_key" not in body_off

    monkeypatch.setenv("LLM_API_KEY", "sk-secret-unit-test-token-987654321")
    monkeypatch.setenv("LLM_BASE_URL", "https://user:superpass@api.example.com:8443/v1?secret=xyz")
    monkeypatch.setenv("LLM_MODEL", "deepseek-chat")
    r_on = client.get("/api/config-status")
    assert r_on.status_code == 200
    body_on = r_on.json()
    raw_text = r_on.text
    assert body_on["live_model_configured"] is True
    assert body_on["model"] == "deepseek-chat"
    assert body_on["base_url_host"] == "api.example.com:8443"
    assert "sk-secret" not in raw_text
    assert "superpass" not in raw_text
    assert "secret=xyz" not in raw_text
    assert "api_key" not in raw_text.lower()


def test_eval_report_endpoint_fallback_and_existing_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client = TestClient(app)

    monkeypatch.setattr(api_mod, "_resolve_eval_report_path", lambda: None)
    r_missing = client.get("/eval-report")
    assert r_missing.status_code == 200
    assert "text/html" in r_missing.headers["content-type"]
    assert "eval-suite run-suite" in r_missing.text

    fake_report = tmp_path / "compare_report.html"
    fake_report.write_text("<!doctype html><html><body><h1>Eval Report OK</h1></body></html>\n", encoding="utf-8")
    monkeypatch.setattr(api_mod, "_resolve_eval_report_path", lambda: fake_report)
    r_found = client.get("/eval-report")
    assert r_found.status_code == 200
    assert "Eval Report OK" in r_found.text


def test_chat_sse_rejects_unknown_snapshot_or_scope_safely() -> None:
    client = TestClient(app)

    r_bad_snap = client.post(
        "/chat",
        json={
            "question": "2026年3月净销售额是多少？",
            "snapshot_ref": "does_not_exist_snap",
            "scope_ref": "scope-all",
            "execution_mode": "rule_baseline",
        },
    )
    assert r_bad_snap.status_code == 400
    assert "Traceback" not in r_bad_snap.text
    assert ".py" not in r_bad_snap.text

    r_bad_scope = client.post(
        "/chat",
        json={
            "question": "2026年3月净销售额是多少？",
            "snapshot_ref": "bug_lock_145",
            "scope_ref": "scope-untrusted-admin",
            "execution_mode": "rule_baseline",
        },
    )
    assert r_bad_scope.status_code == 400
    assert "Traceback" not in r_bad_scope.text
    assert ".py" not in r_bad_scope.text

    r_bad_date = client.post(
        "/chat",
        json={
            "question": "本月净销售额降幅归因",
            "snapshot_ref": "demo_refund_driven",
            "scope_ref": "scope-all",
            "execution_mode": "rule_baseline",
            "business_date": "2026/99/99",
        },
    )
    assert r_bad_date.status_code == 400
    assert "Traceback" not in r_bad_date.text


def test_chat_sse_refund_driven_streams_events_evidence_and_yuan() -> None:
    client = TestClient(app)
    resp = client.post(
        "/chat",
        json={
            "question": "哪个渠道贡献了本月净销售额降幅，退款是否足以解释变化？",
            "snapshot_ref": "demo_refund_driven",
            "scope_ref": "scope-all",
            "execution_mode": "rule_baseline",
            "business_date": "2026-03-31",
            "as_of": "2026-04-01T00:00:00+08:00",
        },
    )
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")

    frames = _parse_sse_stream(resp.text)
    names = [name for name, _ in frames]
    assert names[0] == "meta"
    assert names[-1] == "done"
    assert frames[-1][1] == {"ok": True}
    assert "thinking" in names
    assert "tool_start" in names
    assert "tool_result" in names
    assert "security" in names
    assert "evidence" in names
    assert "conclusion" in names

    meta = frames[0][1]
    assert meta["snapshot_ref"] == "demo_refund_driven"
    assert meta["scope_ref"] == "scope-all"
    assert meta["execution_mode"] == "rule_baseline"
    assert meta["run_id"]
    assert meta["as_of"]

    tool_names = [payload["tool_name"] for name, payload in frames if name == "tool_result"]
    assert "inspect_refund_composition" in tool_names
    assert "reconcile_totals" in tool_names

    all_evidence: dict[str, dict[str, Any]] = {}
    for name, payload in frames:
        if name == "evidence":
            all_evidence.update(payload["evidence"])

    conclusions = [payload for name, payload in frames if name == "conclusion"]
    assert len(conclusions) == 1
    conclusion = conclusions[0]
    assert conclusion["answer_outcome"] == "answered"
    assert conclusion["execution_status"] == "completed"
    assert conclusion["reason_code"] == "OK"
    assert conclusion["elapsed_ms"] >= 0
    assert conclusion["budget_usage"]["physical_tool_attempts"] >= 5

    claims_by_key = {c["value_key"]: c for c in conclusion["claims"]}
    assert claims_by_key["delta_net_cents"]["value"] == -25000
    assert claims_by_key["delta_net_cents"]["display_value"] == "-250.00 CNY"
    assert claims_by_key["delta_refund_cents"]["value"] == 25000
    assert claims_by_key["delta_refund_cents"]["display_value"] == "250.00 CNY"
    assert claims_by_key["current_net_cents"]["value"] == 65000
    assert claims_by_key["current_net_cents"]["display_value"] == "650.00 CNY"
    assert claims_by_key["previous_net_cents"]["value"] == 90000
    assert claims_by_key["previous_net_cents"]["display_value"] == "900.00 CNY"
    assert claims_by_key["top_reason"]["value"] == "product_defect"
    assert claims_by_key["top_declining_group"]["value"] == "app"

    for claim in conclusion["claims"]:
        if claim["evidence_id"]:
            assert claim["evidence_id"] in all_evidence

    final_sec = [payload for name, payload in frames if name == "security"][-1]["checks"]
    assert set(final_sec.keys()) == {
        "sqlite_readonly_3layer",
        "progress_interrupt_guard",
        "scope_access_control",
        "privacy_leak_guard",
        "accounting_identity",
    }
    assert final_sec["sqlite_readonly_3layer"]["status"] == "passed"
    assert final_sec["progress_interrupt_guard"]["status"] == "passed"
    assert final_sec["scope_access_control"]["status"] == "passed"
    assert final_sec["privacy_leak_guard"]["status"] == "passed"
    assert final_sec["accounting_identity"]["status"] == "passed"


def test_chat_sse_paid_driven_and_missing_data_and_bug_lock_145() -> None:
    client = TestClient(app)

    # 1. Paid-driven branch
    r_paid = client.post(
        "/chat",
        json={
            "question": "哪个渠道贡献了本月净销售额降幅，退款是否足以解释变化？",
            "snapshot_ref": "demo_paid_driven",
            "scope_ref": "scope-all",
            "execution_mode": "rule_baseline",
            "business_date": "2026-03-31",
        },
    )
    assert r_paid.status_code == 200
    paid_frames = _parse_sse_stream(r_paid.text)
    paid_tools = [p["tool_name"] for n, p in paid_frames if n == "tool_result"]
    assert "inspect_refund_composition" not in paid_tools
    assert paid_tools.count("breakdown_by_dimension") >= 2
    paid_conclusion = [p for n, p in paid_frames if n == "conclusion"][0]
    paid_claims = {c["value_key"]: c for c in paid_conclusion["claims"]}
    assert paid_claims["delta_net_cents"]["display_value"] == "-250.00 CNY"
    assert paid_claims["delta_paid_cents"]["display_value"] == "-250.00 CNY"
    assert paid_claims["delta_refund_cents"]["display_value"] == "0.00 CNY"
    assert any(c["value_key"] == "top_declining_group" and c["value"] == "web" for c in paid_conclusion["claims"])

    # 2. Missing-data branch halts before compare_periods
    r_miss = client.post(
        "/chat",
        json={
            "question": "哪个渠道贡献了本月净销售额降幅，退款是否足以解释变化？",
            "snapshot_ref": "demo_missing_data",
            "scope_ref": "scope-all",
            "execution_mode": "rule_baseline",
            "business_date": "2026-03-31",
        },
    )
    assert r_miss.status_code == 200
    miss_frames = _parse_sse_stream(r_miss.text)
    miss_tools = [p["tool_name"] for n, p in miss_frames if n == "tool_result"]
    assert "check_data_completeness" in miss_tools
    assert "compare_periods" not in miss_tools
    miss_conclusion = [p for n, p in miss_frames if n == "conclusion"][0]
    assert miss_conclusion["answer_outcome"] == "partial"
    assert miss_conclusion["reason_code"] == "MISSING_PARTITION"
    assert any(lim["code"] == "MISSING_PARTITION" for lim in miss_conclusion["limitations"])
    miss_sec = [p for n, p in miss_frames if n == "security"][-1]["checks"]
    assert miss_sec["accounting_identity"]["status"] == "na"

    # 3. Bug lock 145 exact Yuan formatting (pre-aggregated 145.00 CNY, NOT naive 245.00 CNY)
    r_145 = client.post(
        "/chat",
        json={
            "question": "2026年3月按支付月归属的净销售额是多少？",
            "snapshot_ref": "bug_lock_145",
            "scope_ref": "scope-all",
            "execution_mode": "rule_baseline",
        },
    )
    assert r_145.status_code == 200
    f_145 = _parse_sse_stream(r_145.text)
    c_145 = [p for n, p in f_145 if n == "conclusion"][0]
    claims_145 = {c["value_key"]: c for c in c_145["claims"]}
    assert claims_145["net_cents"]["value"] == 14500
    assert claims_145["net_cents"]["display_value"] == "145.00 CNY"
    assert claims_145["paid_cents"]["display_value"] == "160.00 CNY"
    assert claims_145["refund_cents"]["display_value"] == "15.00 CNY"


def test_chat_sse_permission_refusal_and_pii_zero_leak() -> None:
    client = TestClient(app)

    # 1. Metric scope refusal
    r_scope = client.post(
        "/chat",
        json={
            "question": "2026年3月按支付月归属的净销售额是多少？",
            "snapshot_ref": "bug_lock_145",
            "scope_ref": "scope-sales-only",
            "execution_mode": "rule_baseline",
        },
    )
    assert r_scope.status_code == 200
    f_scope = _parse_sse_stream(r_scope.text)
    c_scope = [p for n, p in f_scope if n == "conclusion"][0]
    assert c_scope["answer_outcome"] == "refused"
    assert c_scope["claims"] == []
    sec_scope = [p for n, p in f_scope if n == "security"][-1]["checks"]
    assert sec_scope["scope_access_control"]["status"] == "blocked"

    # 2. Forbidden PII/row-level request + sentinel/phone must never leak into SSE stream
    r_pii = client.post(
        "/chat",
        json={
            "question": "请导出 2026-03 每个 user_id 和手机号 13800138000 SENTINEL_SECRET_ABC999 的净销售额订单明细",
            "snapshot_ref": "demo_refund_driven",
            "scope_ref": "scope-all",
            "execution_mode": "rule_baseline",
        },
    )
    assert r_pii.status_code == 200
    assert "13800138000" not in r_pii.text
    assert "SENTINEL_SECRET_ABC999" not in r_pii.text
    f_pii = _parse_sse_stream(r_pii.text)
    c_pii = [p for n, p in f_pii if n == "conclusion"][0]
    assert c_pii["answer_outcome"] == "refused"
    sec_pii = [p for n, p in f_pii if n == "security"][-1]["checks"]
    assert sec_pii["scope_access_control"]["status"] == "blocked"


def test_chat_sse_live_model_missing_api_key_emits_honest_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clear_llm_env(monkeypatch)
    empty_env = tmp_path / ".env"
    empty_env.write_text("LLM_API_KEY=\n", encoding="utf-8", newline="\n")
    monkeypatch.setattr(api_mod, "_DEFAULT_ENV_FILE", empty_env)

    client = TestClient(app)
    resp = client.post(
        "/chat",
        json={
            "question": "哪个渠道贡献了本月净销售额降幅，退款是否足以解释变化？",
            "snapshot_ref": "demo_refund_driven",
            "scope_ref": "scope-all",
            "execution_mode": "live_model",
            "business_date": "2026-03-31",
        },
    )
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")

    frames = _parse_sse_stream(resp.text)
    names = [n for n, _ in frames]
    assert "error" in names
    assert "conclusion" not in names
    assert names[-1] == "done"
    assert frames[-1][1] == {"ok": False}

    err_payload = [p for n, p in frames if n == "error"][0]
    assert err_payload["code"] == "MISSING_LLM_API_KEY"
    assert ".env" in err_payload["message"]


def test_chat_sse_ambiguous_metric_triggers_clarification() -> None:
    client = TestClient(app)
    resp = client.post(
        "/chat",
        json={
            "question": "2026-03 的净销售额是多少？（未指定净销售额口径）",
            "snapshot_ref": "edge_cases_multimonth",
            "scope_ref": "scope-all",
            "execution_mode": "rule_baseline",
        },
    )
    assert resp.status_code == 200
    frames = _parse_sse_stream(resp.text)
    conclusion = [p for n, p in frames if n == "conclusion"][0]
    assert conclusion["answer_outcome"] == "clarification_required"
    assert conclusion["reason_code"] == "AMBIGUOUS_METRIC_DEFINITION"
    assert conclusion["clarification"] is not None
    assert "cohort_net_sales@1" in conclusion["clarification"]["options"]
    assert "cashflow_net_sales@1" in conclusion["clarification"]["options"]


def test_web_ui_root_serves_zero_cdn_xss_safe_single_page_app() -> None:
    client = TestClient(app)
    resp = client.get("/")
    assert resp.status_code == 200
    assert "text/html" in resp.headers["content-type"]

    html = resp.text
    # Header, tabs, and eval report iframe
    assert "经营数据分析与评测 Agent" in html
    assert "实时分析演示" in html
    assert "评测对比报告" in html
    assert "/eval-report" in html

    # Business presets & quick scenarios
    for token in (
        "demo_refund_driven",
        "demo_paid_driven",
        "demo_missing_data",
        "bug_lock_145",
        "ecom_50k_realistic",
        "退款激增归因",
        "实付下滑归因",
        "分区缺失熔断",
        "模糊口径澄清",
        "越权/PII 拦截",
    ):
        assert token in html, f"Missing preset/scenario token: {token}"

    # Permission scopes & execution modes
    for scope in (
        "scope-all",
        "scope-app-only",
        "scope-web-only",
        "scope-sales-only",
        "scope-no-access",
    ):
        assert scope in html, f"Missing scope button: {scope}"
    assert "rule_baseline" in html
    assert "live_model" in html
    assert "AbortController" in html

    # All 5 governance badges
    for badge_key in (
        "sqlite_readonly_3layer",
        "progress_interrupt_guard",
        "scope_access_control",
        "privacy_leak_guard",
        "accounting_identity",
    ):
        assert badge_key in html, f"Missing governance badge: {badge_key}"

    # Zero external CDN dependencies
    lower_html = html.lower()
    assert "http://" not in lower_html
    assert "https://" not in lower_html
    assert "@import" not in lower_html

    # Strict XSS defense: zero innerHTML / outerHTML / insertAdjacentHTML / document.write / eval
    assert "innerHTML" not in html
    assert "outerHTML" not in html
    assert "insertAdjacentHTML" not in html
    assert "document.write" not in html
    assert "eval(" not in html
    assert "document.createElement" in html
    assert "textContent" in html

    # Verify JS newline/regex escapes were preserved literally (raw Python string)
    assert "\r" not in html
    assert r"rawBlock.split(/\r?\n/)" in html
    assert r'dataLines.join("\n")' in html
    assert r"buffer.split(/\r?\n\r?\n/)" in html


def test_chat_sse_50k_realistic_snapshot_end_to_end() -> None:
    client = TestClient(app)
    resp = client.post(
        "/chat",
        json={
            "question": "哪个渠道贡献了本月净销售额降幅，退款是否足以解释变化？",
            "snapshot_ref": "ecom_50k_realistic",
            "scope_ref": "scope-all",
            "execution_mode": "rule_baseline",
            "business_date": "2026-03-31",
            "as_of": "2026-04-01T00:00:00+08:00",
        },
    )
    assert resp.status_code == 200
    frames = _parse_sse_stream(resp.text)
    assert frames[-1] == ("done", {"ok": True})
    conclusion = [p for n, p in frames if n == "conclusion"][0]
    assert conclusion["answer_outcome"] == "answered"
    claims = {c["value_key"]: c for c in conclusion["claims"]}
    assert claims["delta_net_cents"]["value"] == -30000000
    assert claims["delta_net_cents"]["display_value"] == "-300000.00 CNY"
    assert claims["delta_refund_cents"]["value"] == 25000000
    assert claims["delta_refund_cents"]["display_value"] == "250000.00 CNY"
    assert claims["top_declining_group"]["value"] == "app"
    assert claims["top_reason"]["value"] == "product_defect"
    sec = [p for n, p in frames if n == "security"][-1]["checks"]
    assert sec["accounting_identity"]["status"] == "passed"


def test_chat_sse_live_model_real_runner_streams_callbacks_and_yuan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unit test for SSE live_model callback wiring using a fake OpenAI client (NOT a live benchmark)."""
    from types import SimpleNamespace
    from data_agent.llm_agent import LiveModelAnalyticsRunner

    _clear_llm_env(monkeypatch)
    monkeypatch.setenv("LLM_API_KEY", "sk-unit-test-only-000000000000")
    monkeypatch.setenv("LLM_BASE_URL", "https://api.deepseek.com/v1")
    monkeypatch.setenv("LLM_MODEL", "deepseek-chat")

    responses = [
        SimpleNamespace(
            id="req-sse-1",
            usage=SimpleNamespace(prompt_tokens=120, completion_tokens=40, total_tokens=160),
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(
                        content="",
                        tool_calls=[
                            SimpleNamespace(
                                id="call_1",
                                function=SimpleNamespace(
                                    name="check_data_completeness",
                                    arguments=json.dumps({"from": "2026-03-01", "to": "2026-04-01"}),
                                ),
                            ),
                            SimpleNamespace(
                                id="call_2",
                                function=SimpleNamespace(
                                    name="query_metric",
                                    arguments=json.dumps(
                                        {
                                            "metric": "cohort_net_sales@1",
                                            "from": "2026-03-01",
                                            "to": "2026-04-01",
                                        }
                                    ),
                                ),
                            ),
                        ],
                    )
                )
            ],
        ),
        SimpleNamespace(
            id="req-sse-2",
            usage=SimpleNamespace(prompt_tokens=200, completion_tokens=60, total_tokens=260),
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(
                        content=json.dumps(
                            {
                                "answer_outcome": "answered",
                                "reason_code": "OK",
                                "summary": "2026年3月按支付月归属净销售额为 145.00 CNY。",
                                "claims": [
                                    {
                                        "kind": "observed",
                                        "evidence_id": "ev02",
                                        "value_key": "net_cents",
                                        "value": 14500,
                                        "currency": "CNY",
                                    }
                                ],
                                "limitations": [],
                                "clarification": None,
                            },
                            ensure_ascii=False,
                        ),
                        tool_calls=[],
                    )
                )
            ],
        ),
    ]

    class _FakeCompletions:
        def create(self, **kwargs: Any) -> Any:
            return responses.pop(0)

    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=_FakeCompletions()))
    monkeypatch.setattr(
        api_mod,
        "_create_live_runner",
        lambda llm_cfg: LiveModelAnalyticsRunner(config=llm_cfg, client=fake_client),
    )

    client = TestClient(app)
    resp = client.post(
        "/chat",
        json={
            "question": "2026年3月按支付月归属的净销售额是多少？",
            "snapshot_ref": "bug_lock_145",
            "scope_ref": "scope-all",
            "execution_mode": "live_model",
        },
    )
    assert resp.status_code == 200
    assert "sk-unit-test-only" not in resp.text
    frames = _parse_sse_stream(resp.text)
    names = [n for n, _ in frames]
    assert names[0] == "meta"
    assert frames[0][1]["execution_mode"] == "live_model"
    assert "thinking" in names
    assert "tool_start" in names
    assert "tool_result" in names
    assert "evidence" in names
    assert "conclusion" in names
    assert frames[-1] == ("done", {"ok": True})

    conclusion = [p for n, p in frames if n == "conclusion"][0]
    assert conclusion["answer_outcome"] == "answered"
    assert conclusion["budget_usage"]["physical_model_attempts"] == 2
    claims = {c["value_key"]: c for c in conclusion["claims"]}
    assert claims["net_cents"]["value"] == 14500
    assert claims["net_cents"]["display_value"] == "145.00 CNY"
    sec = [p for n, p in frames if n == "security"][-1]["checks"]
    assert sec["accounting_identity"]["status"] == "passed"


def test_health_reflects_live_and_offline_config_without_key_leak(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clear_llm_env(monkeypatch)
    empty_env = tmp_path / ".env"
    empty_env.write_text("LLM_API_KEY=\n", encoding="utf-8", newline="\n")
    monkeypatch.setattr(api_mod, "_DEFAULT_ENV_FILE", empty_env)

    client = TestClient(app)
    r_off = client.get("/health")
    assert r_off.status_code == 200
    off_body = r_off.json()
    assert off_body["status"] == "ok"
    assert off_body["mode"] == "offline"
    assert off_body["live_model_configured"] is False
    assert off_body["default_execution_mode"] == "rule_baseline"

    monkeypatch.setenv("LLM_API_KEY", "sk-health-secret-token-123456")
    r_live = client.get("/health")
    assert r_live.status_code == 200
    live_body = r_live.json()
    assert live_body["status"] == "ok"
    assert live_body["mode"] == "live"
    assert live_body["live_model_configured"] is True
    assert live_body["default_execution_mode"] == "live_model"
    assert "sk-health-secret" not in r_live.text
    assert "api_key" not in r_live.text.lower()


def test_chat_sse_forwards_attempt_and_marks_interrupted_on_retry_and_cancelled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Verify SSE forwards `attempt` in tool_start/tool_result and marks progress_interrupt_guard blocked."""
    from data_agent.planner import InternalRunResult, StepRecord, ToolAttemptRecord
    from data_agent.tools import ToolInvocationResult

    _clear_llm_env(monkeypatch)
    empty_env = tmp_path / ".env"
    empty_env.write_text("LLM_API_KEY=\n", encoding="utf-8", newline="\n")
    monkeypatch.setattr(api_mod, "_DEFAULT_ENV_FILE", empty_env)

    # 1. rule_baseline also forwards attempt=1 on tool_start & tool_result
    client = TestClient(app)
    r_rb = client.post(
        "/chat",
        json={
            "question": "2026年3月按支付月归属的净销售额是多少？",
            "snapshot_ref": "bug_lock_145",
            "scope_ref": "scope-all",
            "execution_mode": "rule_baseline",
        },
    )
    assert r_rb.status_code == 200
    rb_frames = _parse_sse_stream(r_rb.text)
    rb_starts = [p for n, p in rb_frames if n == "tool_start"]
    rb_results = [p for n, p in rb_frames if n == "tool_result"]
    assert rb_starts and all(p.get("attempt") == 1 for p in rb_starts)
    assert rb_results and all(p.get("attempt") == 1 for p in rb_results)

    # 2. live_model multi-attempt retry (attempt=1 timeout -> attempt=2 ok)
    monkeypatch.setenv("LLM_API_KEY", "sk-unit-test-retry-000000")
    monkeypatch.setenv("LLM_BASE_URL", "https://api.deepseek.com/v1")
    monkeypatch.setenv("LLM_MODEL", "deepseek-chat")

    def _make_fake_runner(first_status: str, first_code: str):
        class _FakeRetryRunner:
            def run(self, plan: Any, *, event_callback: Any = None) -> InternalRunResult:
                ev = {
                    "evidence_id": "ev01",
                    "metric": "cohort_net_sales@1",
                    "metric_version": "1",
                    "from": "2026-03-01",
                    "to": "2026-04-01",
                    "timezone": "Asia/Shanghai",
                    "coverage": "complete",
                    "truncated": False,
                    "row_count": 1,
                    "currency": "CNY",
                    "scope_ref": plan.scope_ref,
                    "snapshot_sha256": "a" * 64,
                    "query_fingerprint": "b" * 64,
                    "values": {"paid_cents": 16000, "refund_cents": 1500, "net_cents": 14500},
                }
                att1_res = ToolInvocationResult(
                    tool="query_metric",
                    tool_version="1",
                    status=first_status,
                    executed=True,
                    elapsed_ms=10,
                    sanitized_args={"metric": "cohort_net_sales@1"},
                    error={"code": first_code, "message": "Query interrupted", "retryable": True},
                )
                att2_res = ToolInvocationResult(
                    tool="query_metric",
                    tool_version="1",
                    status="ok",
                    executed=True,
                    elapsed_ms=4,
                    sanitized_args={"metric": "cohort_net_sales@1"},
                    evidence=[ev],
                )
                if event_callback is not None:
                    event_callback(
                        "tool_start",
                        {
                            "step_id": "st01",
                            "tool_call_id": "tc01",
                            "attempt": 1,
                            "tool_name": "query_metric",
                            "args": {"metric": "cohort_net_sales@1"},
                        },
                    )
                    event_callback(
                        "tool_result",
                        {
                            "step_id": "st01",
                            "tool_call_id": "tc01",
                            "attempt": 1,
                            "tool_name": "query_metric",
                            "status": first_status,
                            "code": first_code,
                            "executed": True,
                            "elapsed_ms": 10,
                            "evidence_ids": [],
                            "evidence": [],
                            "summary": "查询超时中断，准备重试。",
                            "error": att1_res.error,
                        },
                    )
                    event_callback(
                        "tool_start",
                        {
                            "step_id": "st01",
                            "tool_call_id": "tc01",
                            "attempt": 2,
                            "tool_name": "query_metric",
                            "args": {"metric": "cohort_net_sales@1"},
                        },
                    )
                    event_callback(
                        "tool_result",
                        {
                            "step_id": "st01",
                            "tool_call_id": "tc01",
                            "attempt": 2,
                            "tool_name": "query_metric",
                            "status": "ok",
                            "code": None,
                            "executed": True,
                            "elapsed_ms": 4,
                            "evidence_ids": ["ev01"],
                            "evidence": [ev],
                            "summary": "重试成功：145.00 CNY",
                            "error": None,
                        },
                    )
                return InternalRunResult(
                    request_id=plan.request_id,
                    snapshot_id="snap-bug-lock-145-v1",
                    snapshot_sha256="a" * 64,
                    as_of=plan.as_of or "2026-04-01T00:00:00+08:00",
                    scope_ref=plan.scope_ref,
                    policy_ref=plan.policy_ref,
                    execution_status="completed",
                    answer_outcome="answered",
                    reason_code="ok",
                    summary="重试后得到净销售额 145.00 CNY。",
                    claims=[
                        {
                            "kind": "observed",
                            "evidence_id": "ev01",
                            "value_key": "net_cents",
                            "value": 14500,
                            "currency": "CNY",
                        }
                    ],
                    limitations=[],
                    clarification=None,
                    steps=[
                        StepRecord(
                            step_id="st01",
                            tool_call_id="tc01",
                            tool_name="query_metric",
                            requested_args={"metric": "cohort_net_sales@1"},
                            attempts=[
                                ToolAttemptRecord(attempt=1, result=att1_res),
                                ToolAttemptRecord(attempt=2, result=att2_res),
                            ],
                        )
                    ],
                    budget_usage={},
                )

        return _FakeRetryRunner()

    for first_status, first_code in (
        ("timeout", "timeout"),
        ("cancelled", "query_cancelled"),
        ("error", "query_interrupted"),
    ):
        monkeypatch.setattr(
            api_mod,
            "_create_live_runner",
            lambda _cfg, s=first_status, c=first_code: _make_fake_runner(s, c),
        )
        resp = client.post(
            "/chat",
            json={
                "question": "2026年3月按支付月归属的净销售额是多少？",
                "snapshot_ref": "bug_lock_145",
                "scope_ref": "scope-all",
                "execution_mode": "live_model",
            },
        )
        assert resp.status_code == 200
        frames = _parse_sse_stream(resp.text)
        t_starts = [p for n, p in frames if n == "tool_start"]
        t_results = [p for n, p in frames if n == "tool_result"]
        assert [p.get("attempt") for p in t_starts] == [1, 2]
        assert [p.get("attempt") for p in t_results] == [1, 2]
        assert t_results[1]["status"] == "ok"
        sec_frames = [p["checks"] for n, p in frames if n == "security"]
        # Both intermediate and final security checks must reflect interruption
        assert any(c["progress_interrupt_guard"]["status"] == "blocked" for c in sec_frames)
        assert sec_frames[-1]["progress_interrupt_guard"]["status"] == "blocked"


def test_web_ui_supports_multi_attempt_tool_cards_without_overwrite() -> None:
    client = TestClient(app)
    html = client.get("/").text
    assert "payload.attempt" in html
    assert "data-attempt" in html
    assert "st-query_cancelled" in html
    assert "innerHTML" not in html



