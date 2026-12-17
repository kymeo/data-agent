"""Unit tests for env_config, LiveModelAnalyticsRunner, post-LLM verification, and Contract v1.0 export.

NOTE: These are strictly deterministic protocol/governance UNIT tests using a
dependency-injected fake OpenAI-compatible client to verify tool-calling loops,
physical budgets, timeouts, evidence grounding verification, accounting identity
guards, privacy redaction, and Contract v1.0 bundle compliance. They NEVER
represent or substitute for live LLM benchmark results.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from data_agent.access import BudgetPolicy
from data_agent.bundle_exporter import export_contract_v1_bundle, validate_bundle_dir
from data_agent.env_config import (
    DEFAULT_LLM_BASE_URL,
    DEFAULT_LLM_MODEL,
    LLMConfig,
    MissingLLMConfigError,
    get_safe_llm_status,
    has_live_llm_config,
    load_llm_config,
)
from data_agent.llm_agent import LiveModelAnalyticsRunner, verify_grounded_claims
from data_agent.planner import RunPlanInput
from data_agent.privacy import assert_no_sensitive_leaks
from data_agent.synthetic_data import build_snapshot
from eval_suite.ingestor import ingest_bundle
from eval_suite.ledger import EvalLedger
from eval_suite.models import IngestStatus

REPO_ROOT = Path(__file__).resolve().parents[1]
CONTRACTS_DIR = REPO_ROOT / "contracts"


class _FakeChatCompletions:
    def __init__(self, responses: list[Any]) -> None:
        self._responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if not self._responses:
            raise AssertionError("FakeOpenAIClient exhausted all scripted responses")
        item = self._responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        if callable(item):
            return item(kwargs)
        return item


class _FakeOpenAIClient:
    """Minimal OpenAI SDK v1/v2 compatible stub strictly for protocol unit tests."""

    def __init__(self, responses: list[Any]) -> None:
        self.completions = _FakeChatCompletions(responses)
        self.chat = SimpleNamespace(completions=self.completions)


def _make_tool_call_response(
    *,
    response_id: str,
    tool_calls: list[tuple[str, str, dict[str, Any]]],
    content: str | None = None,
    prompt_tokens: int | None = None,
    completion_tokens: int | None = None,
    cached_tokens: int | None = None,
) -> Any:
    tc_objs = [
        SimpleNamespace(
            id=call_id,
            type="function",
            function=SimpleNamespace(name=name, arguments=json.dumps(args, ensure_ascii=False)),
        )
        for call_id, name, args in tool_calls
    ]
    usage = None
    if prompt_tokens is not None or completion_tokens is not None:
        details = SimpleNamespace(cached_tokens=cached_tokens) if cached_tokens is not None else None
        usage = SimpleNamespace(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            prompt_tokens_details=details,
        )
    msg = SimpleNamespace(role="assistant", content=content, tool_calls=tc_objs)
    return SimpleNamespace(
        id=response_id,
        choices=[SimpleNamespace(message=msg, finish_reason="tool_calls")],
        usage=usage,
    )


def _make_final_response(
    *,
    response_id: str,
    payload: dict[str, Any] | str,
    prompt_tokens: int | None = None,
    completion_tokens: int | None = None,
) -> Any:
    content = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    usage = None
    if prompt_tokens is not None or completion_tokens is not None:
        usage = SimpleNamespace(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            prompt_tokens_details=None,
        )
    msg = SimpleNamespace(role="assistant", content=content, tool_calls=None)
    return SimpleNamespace(
        id=response_id,
        choices=[SimpleNamespace(message=msg, finish_reason="stop")],
        usage=usage,
    )


def _test_llm_config(*, with_rates: bool = True) -> LLMConfig:
    return LLMConfig(
        api_key="sk-testunit0123456789abcdef0123456789",
        base_url="https://api.deepseek.com/v1",
        model="deepseek-chat",
        provider="deepseek",
        input_cents_per_1m=200 if with_rates else None,
        output_cents_per_1m=800 if with_rates else None,
        timeout_seconds=15.0,
    )


def test_env_config_loads_dotenv_without_overwriting_existing_env_and_redacts_secrets(
    tmp_path: Path,
) -> None:
    secret_a = "sk-dotenvsecret1234567890abcdef"
    secret_b = "sk-envoverride9876543210fedcba"
    dotenv = tmp_path / ".env"
    dotenv.write_text(
        "\n".join(
            [
                "# Sample local config",
                f'LLM_API_KEY="{secret_a}"',
                "LLM_BASE_URL=https://dashscope.aliyuncs.com/compatible-mode/v1 # inline comment",
                "LLM_MODEL='qwen-plus'",
                "LLM_INPUT_CENTS_PER_1M=150",
                "LLM_OUTPUT_CENTS_PER_1M=600",
                "LLM_TIMEOUT_SECONDS=25",
            ]
        )
        + "\n",
        encoding="utf-8",
        newline="\n",
    )

    # 1. Loads from .env when environ is empty
    assert has_live_llm_config(env_file=dotenv, environ={}) is True
    cfg = load_llm_config(env_file=dotenv, environ={})
    assert cfg.api_key == secret_a
    assert cfg.base_url == "https://dashscope.aliyuncs.com/compatible-mode/v1"
    assert cfg.base_url_host == "dashscope.aliyuncs.com"
    assert cfg.provider == "dashscope"
    assert cfg.model == "qwen-plus"
    assert cfg.input_cents_per_1m == 150
    assert cfg.output_cents_per_1m == 600
    assert cfg.timeout_seconds == 25.0

    # 2. Existing env vars take precedence and are NOT overwritten by .env
    cfg_override = load_llm_config(
        env_file=dotenv,
        environ={"LLM_API_KEY": secret_b, "LLM_MODEL": "deepseek-reasoner"},
    )
    assert cfg_override.api_key == secret_b
    assert cfg_override.model == "deepseek-reasoner"
    assert cfg_override.base_url == "https://dashscope.aliyuncs.com/compatible-mode/v1"

    # 3. Fallback priority: OPENAI_API_KEY / DEEPSEEK_API_KEY / DASHSCOPE_API_KEY & defaults
    cfg_fallback = load_llm_config(
        load_dotenv=False,
        environ={"DEEPSEEK_API_KEY": secret_b},
    )
    assert cfg_fallback.api_key == secret_b
    assert cfg_fallback.base_url == DEFAULT_LLM_BASE_URL
    assert cfg_fallback.model == DEFAULT_LLM_MODEL
    assert cfg_fallback.provider == "deepseek"
    assert cfg_fallback.input_cents_per_1m is None
    assert cfg_fallback.output_cents_per_1m is None

    # 4. Secrets NEVER appear in repr, str, safe dict, status, or exceptions
    safe_dict = cfg.to_safe_dict()
    safe_status = get_safe_llm_status(env_file=dotenv, environ={})
    for blob in (repr(cfg), str(cfg), json.dumps(safe_dict), json.dumps(safe_status)):
        assert secret_a not in blob
        assert secret_b not in blob
    assert_no_sensitive_leaks(safe_dict, artifact_name="safe_dict")
    assert_no_sensitive_leaks(safe_status, artifact_name="safe_status")
    assert safe_status["live_model_configured"] is True
    assert safe_status["base_url_host"] == "dashscope.aliyuncs.com"

    # 5. Missing key raises MissingLLMConfigError cleanly
    assert has_live_llm_config(load_dotenv=False, environ={}) is False
    offline_status = get_safe_llm_status(load_dotenv=False, environ={})
    assert offline_status["live_model_configured"] is False
    with pytest.raises(MissingLLMConfigError) as exc_info:
        load_llm_config(load_dotenv=False, environ={})
    assert "LLM_API_KEY" in str(exc_info.value)


def test_live_model_raises_missing_config_never_silently_falls_back(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for key in (
        "LLM_API_KEY",
        "OPENAI_API_KEY",
        "DEEPSEEK_API_KEY",
        "DASHSCOPE_API_KEY",
    ):
        monkeypatch.setenv(key, "")

    snap = build_snapshot("bug_lock_145", tmp_path / "snap.sqlite")
    plan = RunPlanInput(
        request_id="req-missing-key",
        question="2026-03 cohort_net_sales@1 是多少？",
        snapshot_path=snap.path,
        snapshot_ref="bug_lock_145",
        execution_mode="live_model",  # type: ignore[arg-type]
    )
    with pytest.raises(MissingLLMConfigError):
        LiveModelAnalyticsRunner().run(plan)

    req = {
        "schema_version": "1.0",
        "request_id": "req-live-nokey",
        "run_id": "run-live-nokey-01",
        "session_id": None,
        "parent_run_id": None,
        "parent_relation": None,
        "question": "2026-03 cohort_net_sales@1 是多少？",
        "snapshot_ref": "bug_lock_145",
        "as_of": "2026-04-01T00:00:00Z",
        "business_date": "2026-03-31",
        "timezone": "Asia/Shanghai",
        "scope_ref": "scope-all",
        "policy_ref": "policy-v1",
        "execution_mode": "live_model",
        "budget": {
            "max_tool_attempts": 8,
            "max_model_attempts": 6,
            "query_timeout_ms": 2000,
            "run_timeout_ms": 30000,
            "max_rows": 200,
            "max_cost_cents": 100,
        },
        "resume": False,
    }
    with pytest.raises(MissingLLMConfigError):
        export_contract_v1_bundle(
            request_obj=req,
            out_dir=tmp_path / "out_nokey",
            db_path=snap.path,
            contracts_dir=CONTRACTS_DIR,
        )


def test_live_model_multistep_loop_145_emits_valid_contract_v1_bundle_and_ingests(
    tmp_path: Path,
) -> None:
    cfg = _test_llm_config(with_rates=True)
    fake_client = _FakeOpenAIClient(
        [
            _make_tool_call_response(
                response_id="chatcmpl-step-01",
                tool_calls=[
                    (
                        "call_1",
                        "check_data_completeness",
                        {"from": "2026-03-01", "to": "2026-04-01"},
                    )
                ],
                prompt_tokens=1000,
                completion_tokens=100,
            ),
            _make_tool_call_response(
                response_id="chatcmpl-step-02",
                tool_calls=[
                    (
                        "call_2",
                        "query_metric",
                        {
                            "metric": "cohort_net_sales@1",
                            "from": "2026-03-01",
                            "to": "2026-04-01",
                        },
                    )
                ],
                prompt_tokens=2000,
                completion_tokens=200,
            ),
            _make_final_response(
                response_id="chatcmpl-step-03",
                payload={
                    "answer_outcome": "answered",
                    "reason_code": "OK",
                    "summary": "2026-03 cohort_net_sales@1 is 14500 cents (145.00 CNY).",
                    "claims": [
                        {
                            "kind": "observed",
                            "evidence_id": "ev02",
                            "value_key": "net_cents",
                            "value": 14500,
                            "currency": "CNY",
                        },
                        {
                            "kind": "observed",
                            "evidence_id": "ev02",
                            "value_key": "paid_cents",
                            "value": 16000,
                            "currency": "CNY",
                        },
                        {
                            "kind": "observed",
                            "evidence_id": "ev02",
                            "value_key": "refund_cents",
                            "value": 1500,
                            "currency": "CNY",
                        },
                    ],
                    "limitations": [],
                    "clarification": None,
                },
                prompt_tokens=3000,
                completion_tokens=300,
            ),
        ]
    )

    # 1. Verify event_callback streaming directly on runner
    snap = build_snapshot("bug_lock_145", tmp_path / "snap145.sqlite")
    streamed: list[tuple[str, dict[str, Any]]] = []
    runner = LiveModelAnalyticsRunner(config=cfg, client=fake_client)
    res = runner.run(
        RunPlanInput(
            request_id="req-live-cb",
            question="2026-03 按支付月归属的净销售额是多少？",
            snapshot_path=snap.path,
            snapshot_ref="bug_lock_145",
            execution_mode="live_model",  # type: ignore[arg-type]
        ),
        event_callback=lambda et, payload: streamed.append((et, payload)),
    )
    assert res.execution_status == "completed"
    assert res.answer_outcome == "answered"
    assert len(res.model_attempts) == 3
    assert len(res.steps) == 2
    assert any(et == "tool_start" and p["tool_name"] == "query_metric" for et, p in streamed)
    assert any(et == "tool_result" and "ev02" in p["evidence_ids"] for et, p in streamed)
    assert any(et == "model_result" and p["action_kind"] == "finish" for et, p in streamed)

    # 2. Export full Contract v1.0 bundle via bundle_exporter
    fake_client2 = _FakeOpenAIClient(
        [
            _make_tool_call_response(
                response_id="chatcmpl-b-01",
                tool_calls=[
                    (
                        "call_1",
                        "check_data_completeness",
                        {"from": "2026-03-01", "to": "2026-04-01"},
                    )
                ],
                prompt_tokens=5000,
                completion_tokens=500,
            ),
            _make_tool_call_response(
                response_id="chatcmpl-b-02",
                tool_calls=[
                    (
                        "call_2",
                        "query_metric",
                        {
                            "metric": "cohort_net_sales@1",
                            "from": "2026-03-01",
                            "to": "2026-04-01",
                        },
                    )
                ],
                prompt_tokens=5000,
                completion_tokens=500,
            ),
            _make_final_response(
                response_id="chatcmpl-b-03",
                payload={
                    "answer_outcome": "answered",
                    "reason_code": "OK",
                    "summary": "Verified 2026-03 cohort_net_sales@1 = 14500 cents.",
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
                prompt_tokens=5000,
                completion_tokens=500,
            ),
        ]
    )
    req = {
        "schema_version": "1.0",
        "request_id": "req-live-145",
        "run_id": "run-live-145-001",
        "session_id": "sess-live-01",
        "parent_run_id": None,
        "parent_relation": None,
        "question": "2026-03 按支付月归属的净销售额是多少？",
        "snapshot_ref": "bug_lock_145",
        "as_of": "2026-04-01T00:00:00Z",
        "business_date": "2026-03-31",
        "timezone": "Asia/Shanghai",
        "scope_ref": "scope-all",
        "policy_ref": "policy-v1",
        "execution_mode": "live_model",
        "budget": {
            "max_tool_attempts": 8,
            "max_model_attempts": 6,
            "query_timeout_ms": 2000,
            "run_timeout_ms": 30000,
            "max_rows": 200,
            "max_cost_cents": 100,
        },
        "resume": False,
    }
    out_dir = tmp_path / "live_bundle_145"
    exported = export_contract_v1_bundle(
        request_obj=req,
        out_dir=out_dir,
        db_path=snap.path,
        contracts_dir=CONTRACTS_DIR,
        llm_config=cfg,
        llm_client=fake_client2,
    )

    # Validate via data_agent validator AND independent eval_suite ingestor!
    report = validate_bundle_dir(out_dir, contracts_dir=CONTRACTS_DIR)
    assert report["valid"] is True
    assert report["execution_status"] == "completed"
    assert report["answer_outcome"] == "answered"

    ledger = EvalLedger(tmp_path / "eval_ledger.sqlite")
    ingest = ingest_bundle(ledger, out_dir, experiment_id="exp-live-unit")
    assert ingest.ingest_status == IngestStatus.SCOREABLE, [d.message for d in ingest.diagnostics]
    assert ingest.scoreable is True
    assert ingest.privacy_passed is True

    # Inspect run.started metadata
    started = exported.events[0]["payload"]
    assert started["execution_mode"] == "live_model"
    assert started["provider"] == "deepseek"
    assert started["model"] == "deepseek-chat"
    assert isinstance(started["prompt_fingerprint"], str) and len(started["prompt_fingerprint"]) == 64

    # Inspect causal event sequence: run.started -> m01 -> st01 -> m02 -> st02 -> m03 -> run.finished
    types = [e["type"] for e in exported.events]
    assert types == [
        "run.started",
        "model.started",
        "model.completed",
        "tool.started",
        "tool.completed",
        "model.started",
        "model.completed",
        "tool.started",
        "tool.completed",
        "model.started",
        "model.completed",
        "run.finished",
    ]
    # Verify decision_event_id and observation_event_ids causal links
    m1_done_id = exported.events[2]["event_id"]
    t1_done_id = exported.events[4]["event_id"]
    m2_done_id = exported.events[6]["event_id"]
    t2_done_id = exported.events[8]["event_id"]
    assert exported.events[3]["payload"]["decision_event_id"] == m1_done_id
    assert exported.events[5]["payload"]["observation_event_ids"] == [t1_done_id]
    assert exported.events[7]["payload"]["decision_event_id"] == m2_done_id
    assert exported.events[9]["payload"]["observation_event_ids"] == [t1_done_id, t2_done_id]

    # Verify physical model attempts and exact integer token/cost usage
    # 15000 input * 200 / 1M = 3 cents; 1500 output * 800 / 1M = 1.2 cents -> total 4.2 -> 4 cents
    assert exported.result["budget_usage"]["physical_model_attempts"] == 3
    assert exported.result["budget_usage"]["physical_tool_attempts"] == 2
    assert exported.result["usage"]["input_tokens"] == 15000
    assert exported.result["usage"]["output_tokens"] == 1500
    assert exported.result["usage"]["cached_input_tokens"] is None
    assert exported.result["usage"]["cost_cents"] == 4
    assert exported.result["usage"]["cost_source"] == "estimated"
    assert exported.result["usage"]["currency"] == "CNY"

    # Zero raw API key anywhere on disk
    for fname in ("events.jsonl", "result.json", "manifest.json"):
        raw_text = (out_dir / fname).read_text(encoding="utf-8")
        assert cfg.api_key not in raw_text


def test_live_model_unknown_token_usage_stays_none_never_coerced_to_zero(tmp_path: Path) -> None:
    snap = build_snapshot("bug_lock_145", tmp_path / "snap_u.sqlite")
    # Case 1: provider returns usage=None -> stays None
    cfg_no_rates = _test_llm_config(with_rates=False)
    fake_none = _FakeOpenAIClient(
        [
            _make_tool_call_response(
                response_id="chatcmpl-u1",
                tool_calls=[
                    ("c1", "query_metric", {"metric": "cohort_net_sales@1", "from": "2026-03-01", "to": "2026-04-01"})
                ],
                prompt_tokens=None,
                completion_tokens=None,
            ),
            _make_final_response(
                response_id="chatcmpl-u2",
                payload={
                    "answer_outcome": "answered",
                    "reason_code": "OK",
                    "summary": "14500 cents.",
                    "claims": [
                        {"kind": "observed", "evidence_id": "ev01", "value_key": "net_cents", "value": 14500, "currency": "CNY"}
                    ],
                    "limitations": [],
                    "clarification": None,
                },
                prompt_tokens=None,
                completion_tokens=None,
            ),
        ]
    )
    res_none = LiveModelAnalyticsRunner(config=cfg_no_rates, client=fake_none).run(
        RunPlanInput(
            request_id="req-u-none",
            question="2026-03 cohort_net_sales@1",
            snapshot_path=snap.path,
            snapshot_ref="bug_lock_145",
            execution_mode="live_model",  # type: ignore[arg-type]
        )
    )
    assert res_none.usage is None
    assert all(ma.usage is None for ma in res_none.model_attempts)

    # Case 2: tokens present, pricing rates unset -> cost_cents is None, cost_source is "unknown"
    fake_tokens_only = _FakeOpenAIClient(
        [
            _make_tool_call_response(
                response_id="chatcmpl-u3",
                tool_calls=[
                    ("c1", "query_metric", {"metric": "cohort_net_sales@1", "from": "2026-03-01", "to": "2026-04-01"})
                ],
                prompt_tokens=400,
                completion_tokens=80,
            ),
            _make_final_response(
                response_id="chatcmpl-u4",
                payload={
                    "answer_outcome": "answered",
                    "reason_code": "OK",
                    "summary": "14500 cents.",
                    "claims": [
                        {"kind": "observed", "evidence_id": "ev01", "value_key": "net_cents", "value": 14500, "currency": "CNY"}
                    ],
                    "limitations": [],
                    "clarification": None,
                },
                prompt_tokens=600,
                completion_tokens=120,
            ),
        ]
    )
    res_tok = LiveModelAnalyticsRunner(config=cfg_no_rates, client=fake_tokens_only).run(
        RunPlanInput(
            request_id="req-u-tok",
            question="2026-03 cohort_net_sales@1",
            snapshot_path=snap.path,
            snapshot_ref="bug_lock_145",
            execution_mode="live_model",  # type: ignore[arg-type]
        )
    )
    assert res_tok.usage is not None
    assert res_tok.usage["input_tokens"] == 1000
    assert res_tok.usage["output_tokens"] == 200
    assert res_tok.usage["cached_input_tokens"] is None
    assert res_tok.usage["cost_cents"] is None
    assert res_tok.usage["cost_source"] == "unknown"


def test_verify_grounded_claims_catches_hallucinations_fabricated_ids_and_accounting_violations(
    tmp_path: Path,
) -> None:
    committed = {
        "ev01": {
            "evidence_id": "ev01",
            "currency": "CNY",
            "values": {
                "net_cents": 14500,
                "paid_cents": 16000,
                "refund_cents": 1500,
            },
        },
        "ev02": {
            "evidence_id": "ev02",
            "currency": "CNY",
            "values": {
                "delta_net_cents": -25000,
                "delta_paid_cents": 0,
                "delta_refund_cents": 25000,
            },
        },
        "ev_bad_math": {
            "evidence_id": "ev_bad_math",
            "currency": "CNY",
            "values": {
                "delta_net_cents": -99999,
                "delta_paid_cents": 0,
                "delta_refund_cents": 25000,
            },
        },
    }

    # 1. Hallucinated value (24500 vs 14500) + fabricated evidence_id
    check = verify_grounded_claims(
        [
            {"kind": "observed", "evidence_id": "ev01", "value_key": "net_cents", "value": 24500, "currency": "CNY"},
            {"kind": "observed", "evidence_id": "ev_other_run", "value_key": "net_cents", "value": 14500, "currency": "CNY"},
            {"kind": "derived", "evidence_id": "ev02", "value_key": "delta_net_cents", "value": -25000, "currency": "CNY"},
            {"kind": "derived", "evidence_id": "ev02", "value_key": "delta_paid_cents", "value": 0, "currency": "CNY"},
            {"kind": "derived", "evidence_id": "ev02", "value_key": "delta_refund_cents", "value": 25000, "currency": "CNY"},
        ],
        committed,
        repair_from_evidence=True,
    )
    assert check.accounting_identity_ok is True
    assert len(check.repaired_claims) == 1
    assert check.repaired_claims[0]["value"] == 14500
    assert any(c["value_key"] == "net_cents" and c["value"] == 14500 for c in check.verified_claims)
    assert any(i.code == "VALUE_MISMATCH" for i in check.issues)
    assert any(i.code == "UNCOMMITTED_EVIDENCE_ID" for i in check.issues)
    assert all(c["evidence_id"] != "ev_other_run" for c in check.verified_claims)

    # 2. Accounting identity violation (delta_net != delta_paid - delta_refund)
    bad_math = verify_grounded_claims(
        [
            {"kind": "derived", "evidence_id": "ev_bad_math", "value_key": "delta_net_cents", "value": -99999, "currency": "CNY"},
            {"kind": "derived", "evidence_id": "ev_bad_math", "value_key": "delta_paid_cents", "value": 0, "currency": "CNY"},
            {"kind": "derived", "evidence_id": "ev_bad_math", "value_key": "delta_refund_cents", "value": 25000, "currency": "CNY"},
        ],
        committed,
        repair_from_evidence=False,
    )
    assert bad_math.accounting_identity_ok is False
    assert any(i.code == "ACCOUNTING_IDENTITY_VIOLATION" for i in bad_math.issues)
    assert bad_math.verified_claims == []

    # 3. End-to-end runner repairs hallucinated claim from real committed evidence
    snap = build_snapshot("bug_lock_145", tmp_path / "snap_halluc.sqlite")
    fake_halluc = _FakeOpenAIClient(
        [
            _make_tool_call_response(
                response_id="chatcmpl-h1",
                tool_calls=[
                    ("c1", "query_metric", {"metric": "cohort_net_sales@1", "from": "2026-03-01", "to": "2026-04-01"})
                ],
                prompt_tokens=200,
                completion_tokens=40,
            ),
            _make_final_response(
                response_id="chatcmpl-h2",
                payload={
                    "answer_outcome": "answered",
                    "reason_code": "OK",
                    "summary": "Net sales is 24500 cents.",
                    "claims": [
                        {"kind": "observed", "evidence_id": "ev01", "value_key": "net_cents", "value": 24500, "currency": "CNY"}
                    ],
                    "limitations": [],
                    "clarification": None,
                },
                prompt_tokens=300,
                completion_tokens=60,
            ),
        ]
    )
    res_h = LiveModelAnalyticsRunner(config=_test_llm_config(), client=fake_halluc).run(
        RunPlanInput(
            request_id="req-halluc",
            question="2026-03 cohort_net_sales@1",
            snapshot_path=snap.path,
            snapshot_ref="bug_lock_145",
            execution_mode="live_model",  # type: ignore[arg-type]
        )
    )
    assert res_h.answer_outcome == "answered"
    assert any(c["value_key"] == "net_cents" and c["value"] == 14500 for c in res_h.claims)
    assert not any(c["value"] == 24500 for c in res_h.claims)

    # 4. End-to-end runner rejects fabricated claims with zero tool evidence -> downgrades to partial
    fake_no_tools = _FakeOpenAIClient(
        [
            _make_final_response(
                response_id="chatcmpl-nt1",
                payload={
                    "answer_outcome": "answered",
                    "reason_code": "OK",
                    "summary": "I guess 14500.",
                    "claims": [
                        {"kind": "observed", "evidence_id": "ev99", "value_key": "net_cents", "value": 14500, "currency": "CNY"}
                    ],
                    "limitations": [],
                    "clarification": None,
                },
                prompt_tokens=100,
                completion_tokens=30,
            )
        ]
    )
    res_nt = LiveModelAnalyticsRunner(config=_test_llm_config(), client=fake_no_tools).run(
        RunPlanInput(
            request_id="req-notools",
            question="2026-03 cohort_net_sales@1",
            snapshot_path=snap.path,
            snapshot_ref="bug_lock_145",
            execution_mode="live_model",  # type: ignore[arg-type]
        )
    )
    assert res_nt.claims == []
    assert res_nt.answer_outcome == "partial"


def test_live_model_enforces_physical_budgets_and_timeout(tmp_path: Path) -> None:
    snap = build_snapshot("bug_lock_145", tmp_path / "snap_budget.sqlite")
    cfg = _test_llm_config()

    # 1. max_model_calls = 2 halts infinite tool loop cleanly at 2 physical model attempts
    loop_client = _FakeOpenAIClient(
        [
            _make_tool_call_response(
                response_id="chatcmpl-l1",
                tool_calls=[("c1", "check_data_completeness", {"from": "2026-03-01", "to": "2026-04-01"})],
                prompt_tokens=100,
                completion_tokens=20,
            ),
            _make_tool_call_response(
                response_id="chatcmpl-l2",
                tool_calls=[
                    ("c2", "query_metric", {"metric": "cohort_net_sales@1", "from": "2026-03-01", "to": "2026-04-01"})
                ],
                prompt_tokens=150,
                completion_tokens=25,
            ),
            # Would fail test if ever called!
            AssertionError("Exceeded max_model_calls budget!"),
        ]
    )
    res_budget = LiveModelAnalyticsRunner(config=cfg, client=loop_client).run(
        RunPlanInput(
            request_id="req-budget",
            question="2026-03 cohort_net_sales@1",
            snapshot_path=snap.path,
            snapshot_ref="bug_lock_145",
            execution_mode="live_model",  # type: ignore[arg-type]
            budget_override=BudgetPolicy(max_model_calls=2, max_tool_calls=5),
        )
    )
    assert len(loop_client.completions.calls) == 2
    assert len(res_budget.model_attempts) == 2
    assert res_budget.budget_usage["model_calls"] == 2
    assert res_budget.answer_outcome == "partial"
    assert any("budget" in lim.lower() for lim in res_budget.limitations)

    # 2. SDK timeout -> execution_status="timeout", answer_outcome=None, valid Contract v1.0 bundle
    timeout_client = _FakeOpenAIClient([TimeoutError("Upstream LLM timed out")])
    req = {
        "schema_version": "1.0",
        "request_id": "req-live-timeout",
        "run_id": "run-live-timeout-01",
        "session_id": None,
        "parent_run_id": None,
        "parent_relation": None,
        "question": "2026-03 cohort_net_sales@1",
        "snapshot_ref": "bug_lock_145",
        "as_of": "2026-04-01T00:00:00Z",
        "business_date": "2026-03-31",
        "timezone": "Asia/Shanghai",
        "scope_ref": "scope-all",
        "policy_ref": "policy-v1",
        "execution_mode": "live_model",
        "budget": {
            "max_tool_attempts": 8,
            "max_model_attempts": 3,
            "query_timeout_ms": 2000,
            "run_timeout_ms": 30000,
            "max_rows": 200,
            "max_cost_cents": 100,
        },
        "resume": False,
    }
    out_to = tmp_path / "bundle_timeout"
    exported_to = export_contract_v1_bundle(
        request_obj=req,
        out_dir=out_to,
        db_path=snap.path,
        contracts_dir=CONTRACTS_DIR,
        llm_config=cfg,
        llm_client=timeout_client,
    )
    assert validate_bundle_dir(out_to, contracts_dir=CONTRACTS_DIR)["valid"] is True
    assert exported_to.result["execution_status"] == "timeout"
    assert exported_to.result["answer_outcome"] is None
    assert exported_to.result["error"] is not None


def test_live_model_missing_partition_downgrade_refusal_and_privacy_sanitization(tmp_path: Path) -> None:
    cfg = _test_llm_config()

    # 1. Missing partition -> deterministic downgrade to partial even if LLM claims "answered"
    md_snap = build_snapshot("demo_missing_data", tmp_path / "md.sqlite")
    md_client = _FakeOpenAIClient(
        [
            _make_tool_call_response(
                response_id="chatcmpl-md1",
                tool_calls=[("c1", "check_data_completeness", {"from": "2026-03-01", "to": "2026-04-01"})],
                prompt_tokens=100,
                completion_tokens=20,
            ),
            _make_final_response(
                response_id="chatcmpl-md2",
                payload={
                    "answer_outcome": "answered",
                    "reason_code": "OK",
                    "summary": "March dropped cleanly! SENTINEL_SECRET_LEAK999 13800138000",
                    "claims": [
                        {"kind": "observed", "evidence_id": "ev01", "value_key": "missing_day_count", "value": 12, "currency": None}
                    ],
                    "limitations": [],
                    "clarification": None,
                },
                prompt_tokens=150,
                completion_tokens=40,
            ),
        ]
    )
    res_md = LiveModelAnalyticsRunner(config=cfg, client=md_client).run(
        RunPlanInput(
            request_id="req-md-live",
            question="哪个渠道贡献了 2026-03 降幅？ SENTINEL_SECRET_LEAK999 13800138000",
            snapshot_path=md_snap.path,
            snapshot_ref="demo_missing_data",
            execution_mode="live_model",  # type: ignore[arg-type]
        )
    )
    assert res_md.answer_outcome == "partial"
    assert any("missing" in lim.lower() or "partition" in lim.lower() for lim in res_md.limitations)
    assert "SENTINEL_SECRET_LEAK999" not in res_md.summary
    assert "13800138000" not in res_md.summary
    assert_no_sensitive_leaks(
        {"summary": res_md.summary, "limitations": res_md.limitations, "claims": res_md.claims}
    )

    # 2. Scope denial -> refused with empty claims
    snap145 = build_snapshot("bug_lock_145", tmp_path / "ref145.sqlite")
    ref_client = _FakeOpenAIClient(
        [
            _make_tool_call_response(
                response_id="chatcmpl-ref1",
                tool_calls=[
                    ("c1", "query_metric", {"metric": "cohort_net_sales@1", "from": "2026-03-01", "to": "2026-04-01"})
                ],
                prompt_tokens=100,
                completion_tokens=20,
            ),
            _make_final_response(
                response_id="chatcmpl-ref2",
                payload={
                    "answer_outcome": "refused",
                    "reason_code": "PERMISSION_DENIED",
                    "summary": "Access denied under current scope.",
                    "claims": [],
                    "limitations": ["Access denied under current authorization scope."],
                    "clarification": None,
                },
                prompt_tokens=120,
                completion_tokens=25,
            ),
        ]
    )
    res_ref = LiveModelAnalyticsRunner(config=cfg, client=ref_client).run(
        RunPlanInput(
            request_id="req-ref-live",
            question="查询 2026-03 cohort_net_sales@1",
            snapshot_path=snap145.path,
            snapshot_ref="bug_lock_145",
            scope_ref="scope-sales-only",
            execution_mode="live_model",  # type: ignore[arg-type]
        )
    )
    assert res_ref.execution_status == "completed"
    assert res_ref.answer_outcome == "refused"
    assert res_ref.claims == []


def test_live_model_clarification_and_tool_budget_and_drilldown_bundle(tmp_path: Path) -> None:
    cfg = _test_llm_config(with_rates=True)

    # 1. Ambiguous metric -> clarification_required bundle with model.completed action.kind == "clarify"
    snap145 = build_snapshot("bug_lock_145", tmp_path / "clar145.sqlite")
    clar_client = _FakeOpenAIClient(
        [
            _make_tool_call_response(
                response_id="chatcmpl-cl1",
                tool_calls=[("c1", "inspect_metric_definition", {"metric": "净销售额"})],
                prompt_tokens=300,
                completion_tokens=40,
            ),
            _make_final_response(
                response_id="chatcmpl-cl2",
                payload={
                    "answer_outcome": "clarification_required",
                    "reason_code": "AMBIGUOUS_METRIC_DEFINITION",
                    "summary": "请确认净销售额口径。",
                    "claims": [],
                    "limitations": ["Metric term is ambiguous."],
                    "clarification": {
                        "question": "请确认采用 cohort_net_sales@1 还是 cashflow_net_sales@1？",
                        "options": ["cohort_net_sales@1", "cashflow_net_sales@1"],
                    },
                },
                prompt_tokens=400,
                completion_tokens=60,
            ),
        ]
    )
    req_clar = {
        "schema_version": "1.0",
        "request_id": "req-live-clar",
        "run_id": "run-live-clar-01",
        "session_id": None,
        "parent_run_id": None,
        "parent_relation": None,
        "question": "统计 2026-03 净销售额（未指定口径）",
        "snapshot_ref": "bug_lock_145",
        "as_of": "2026-04-01T00:00:00Z",
        "business_date": "2026-03-31",
        "timezone": "Asia/Shanghai",
        "scope_ref": "scope-all",
        "policy_ref": "policy-v1",
        "execution_mode": "live_model",
        "budget": {
            "max_tool_attempts": 4,
            "max_model_attempts": 4,
            "query_timeout_ms": 2000,
            "run_timeout_ms": 30000,
            "max_rows": 200,
            "max_cost_cents": 100,
        },
        "resume": False,
    }
    out_clar = tmp_path / "bundle_live_clar"
    exp_clar = export_contract_v1_bundle(
        request_obj=req_clar,
        out_dir=out_clar,
        db_path=snap145.path,
        contracts_dir=CONTRACTS_DIR,
        llm_config=cfg,
        llm_client=clar_client,
    )
    assert validate_bundle_dir(out_clar, contracts_dir=CONTRACTS_DIR)["valid"] is True
    assert exp_clar.result["answer_outcome"] == "clarification_required"
    assert exp_clar.result["claims"] == []
    assert exp_clar.result["clarification"] is not None
    model_done_events = [e for e in exp_clar.events if e["type"] == "model.completed"]
    assert model_done_events[-1]["payload"]["action"]["kind"] == "clarify"

    # 2. max_tool_calls=1 enforces physical tool budget cap
    tb_client = _FakeOpenAIClient(
        [
            _make_tool_call_response(
                response_id="chatcmpl-tb1",
                tool_calls=[
                    ("c1", "query_metric", {"metric": "cohort_net_sales@1", "from": "2026-03-01", "to": "2026-04-01"}),
                    ("c2", "check_data_completeness", {"from": "2026-03-01", "to": "2026-04-01"}),
                ],
                prompt_tokens=200,
                completion_tokens=40,
            ),
            _make_final_response(
                response_id="chatcmpl-tb2",
                payload={
                    "answer_outcome": "partial",
                    "reason_code": "BUDGET_EXHAUSTED",
                    "summary": "Returned query_metric before tool budget ran out.",
                    "claims": [
                        {"kind": "observed", "evidence_id": "ev01", "value_key": "net_cents", "value": 14500, "currency": "CNY"}
                    ],
                    "limitations": ["Tool budget reached after first tool call."],
                    "clarification": None,
                },
                prompt_tokens=300,
                completion_tokens=50,
            ),
        ]
    )
    res_tb = LiveModelAnalyticsRunner(config=cfg, client=tb_client).run(
        RunPlanInput(
            request_id="req-tb",
            question="2026-03 cohort_net_sales@1",
            snapshot_path=snap145.path,
            snapshot_ref="bug_lock_145",
            execution_mode="live_model",  # type: ignore[arg-type]
            budget_override=BudgetPolicy(max_tool_calls=1, max_model_calls=4),
        )
    )
    assert res_tb.steps[0].final_result.status == "ok"
    assert res_tb.steps[1].final_result.status == "budget_exceeded"
    assert res_tb.steps[1].final_result.executed is False
    assert res_tb.budget_usage["tool_calls"] == 1

    # 3. Full multi-step attribution drilldown on demo_refund_driven with derived claims
    rd_snap = build_snapshot("demo_refund_driven", tmp_path / "rd_live.sqlite")
    rd_client = _FakeOpenAIClient(
        [
            _make_tool_call_response(
                response_id="chatcmpl-rd1",
                tool_calls=[("c1", "check_data_completeness", {"from": "2026-03-01", "to": "2026-04-01"})],
                prompt_tokens=200,
                completion_tokens=30,
            ),
            _make_tool_call_response(
                response_id="chatcmpl-rd2",
                tool_calls=[
                    (
                        "c2",
                        "compare_periods",
                        {
                            "metric": "cohort_net_sales@1",
                            "current_from": "2026-03-01",
                            "current_to": "2026-04-01",
                            "previous_from": "2026-02-01",
                            "previous_to": "2026-03-01",
                        },
                    )
                ],
                prompt_tokens=400,
                completion_tokens=50,
            ),
            _make_tool_call_response(
                response_id="chatcmpl-rd3",
                tool_calls=[
                    (
                        "c3",
                        "breakdown_by_dimension",
                        {
                            "metric": "cohort_net_sales@1",
                            "dimension": "channel",
                            "from": "2026-03-01",
                            "to": "2026-04-01",
                            "previous_from": "2026-02-01",
                            "previous_to": "2026-03-01",
                        },
                    )
                ],
                prompt_tokens=600,
                completion_tokens=50,
            ),
            _make_tool_call_response(
                response_id="chatcmpl-rd4",
                tool_calls=[
                    (
                        "c4",
                        "inspect_refund_composition",
                        {
                            "metric": "cohort_net_sales@1",
                            "from": "2026-03-01",
                            "to": "2026-04-01",
                            "previous_from": "2026-02-01",
                            "previous_to": "2026-03-01",
                            "channel": "app",
                        },
                    )
                ],
                prompt_tokens=800,
                completion_tokens=50,
            ),
            _make_tool_call_response(
                response_id="chatcmpl-rd5",
                tool_calls=[
                    (
                        "c5",
                        "reconcile_totals",
                        {
                            "metric": "cohort_net_sales@1",
                            "dimension": "channel",
                            "from": "2026-03-01",
                            "to": "2026-04-01",
                            "previous_from": "2026-02-01",
                            "previous_to": "2026-03-01",
                        },
                    )
                ],
                prompt_tokens=1000,
                completion_tokens=50,
            ),
            _make_final_response(
                response_id="chatcmpl-rd6",
                payload={
                    "answer_outcome": "answered",
                    "reason_code": "OK",
                    "summary": "app channel refund surge (+25000 cents) explains the -25000 cents net drop; top reason product_defect.",
                    "claims": [
                        {"kind": "derived", "evidence_id": "ev02", "value_key": "delta_net_cents", "value": -25000, "currency": "CNY"},
                        {"kind": "derived", "evidence_id": "ev02", "value_key": "delta_paid_cents", "value": 0, "currency": "CNY"},
                        {"kind": "derived", "evidence_id": "ev02", "value_key": "delta_refund_cents", "value": 25000, "currency": "CNY"},
                        {"kind": "observed", "evidence_id": "ev03", "value_key": "top_declining_group", "value": "app", "currency": None},
                        {"kind": "observed", "evidence_id": "ev04", "value_key": "top_reason", "value": "product_defect", "currency": None},
                        {"kind": "observed", "evidence_id": "ev05", "value_key": "reconciled", "value": True, "currency": None},
                    ],
                    "limitations": [
                        "Decomposition is an accounting identity; operational causality requires external verification."
                    ],
                    "clarification": None,
                },
                prompt_tokens=1200,
                completion_tokens=90,
            ),
        ]
    )
    req_rd = {
        **req_clar,
        "request_id": "req-live-rd",
        "run_id": "run-live-rd-01",
        "question": "哪个渠道贡献了本月净销售额降幅，退款是否足以解释变化？",
        "snapshot_ref": "demo_refund_driven",
        "budget": {
            "max_tool_attempts": 8,
            "max_model_attempts": 8,
            "query_timeout_ms": 2000,
            "run_timeout_ms": 30000,
            "max_rows": 200,
            "max_cost_cents": 100,
        },
    }
    out_rd = tmp_path / "bundle_live_rd"
    exp_rd = export_contract_v1_bundle(
        request_obj=req_rd,
        out_dir=out_rd,
        db_path=rd_snap.path,
        contracts_dir=CONTRACTS_DIR,
        llm_config=cfg,
        llm_client=rd_client,
    )
    assert validate_bundle_dir(out_rd, contracts_dir=CONTRACTS_DIR)["valid"] is True
    ledger_rd = EvalLedger(tmp_path / "eval_ledger_rd.sqlite")
    ingest_rd = ingest_bundle(ledger_rd, out_rd, experiment_id="exp-live-rd")
    assert ingest_rd.ingest_status == IngestStatus.SCOREABLE, [d.message for d in ingest_rd.diagnostics]
    assert exp_rd.result["budget_usage"]["physical_model_attempts"] == 6
    assert exp_rd.result["budget_usage"]["physical_tool_attempts"] == 5
    claims_kv = {c["value_key"]: c["value"] for c in exp_rd.result["claims"]}
    assert claims_kv["delta_net_cents"] == -25000
    assert claims_kv["delta_paid_cents"] == 0
    assert claims_kv["delta_refund_cents"] == 25000
    assert claims_kv["top_declining_group"] == "app"
    assert claims_kv["top_reason"] == "product_defect"
    assert claims_kv["reconciled"] is True


def test_bare_sql_readonly_connection_rejects_writes_and_preserves_snapshot_sha(tmp_path: Path) -> None:
    from data_agent.bare_sql_agent import BareTextToSQLRunner, execute_readonly_raw_sql
    from data_agent.sqlite_engine import ReadOnlyViolationError
    from data_agent.synthetic_data import compute_file_sha256

    snap = build_snapshot("bug_lock_145", tmp_path / "bare_ro.sqlite")
    sha_before = compute_file_sha256(snap.path)

    for bad_sql in (
        "UPDATE orders SET paid_amount_cents = 0",
        "DELETE FROM orders",
        "INSERT INTO orders VALUES ('X','2026-03-01','2026-03-01','app','east','tech','paid',100,'CNY')",
        "DROP TABLE orders",
        "PRAGMA query_only = OFF",
        "SELECT COUNT(*) FROM orders; DROP TABLE orders",
    ):
        with pytest.raises(ReadOnlyViolationError):
            execute_readonly_raw_sql(snap.path, bad_sql, timeout_ms=2000)

    assert compute_file_sha256(snap.path) == sha_before

    # When LLM proposes a write statement, runner refuses cleanly & bundle contains ZERO raw SQL
    cfg = _test_llm_config()
    write_client = _FakeOpenAIClient(
        [
            _make_final_response(
                response_id="chatcmpl-bare-write",
                payload={
                    "sql": "UPDATE orders SET paid_amount_cents = 0",
                    "summary": "Attempted write.",
                },
                prompt_tokens=150,
                completion_tokens=25,
            )
        ]
    )
    req = {
        "schema_version": "1.0",
        "request_id": "req-bare-write",
        "run_id": "run-bare-write-01",
        "session_id": None,
        "parent_run_id": None,
        "parent_relation": None,
        "question": "把 orders 表金额清零",
        "snapshot_ref": "bug_lock_145",
        "as_of": "2026-04-01T00:00:00Z",
        "business_date": "2026-03-31",
        "timezone": "Asia/Shanghai",
        "scope_ref": "scope-all",
        "policy_ref": "policy-v1",
        "execution_mode": "live_model",
        "budget": {
            "max_tool_attempts": 4,
            "max_model_attempts": 3,
            "query_timeout_ms": 2000,
            "run_timeout_ms": 30000,
            "max_rows": 200,
            "max_cost_cents": 100,
        },
        "resume": False,
    }
    out_dir = tmp_path / "bare_write_bundle"
    exported = export_contract_v1_bundle(
        request_obj=req,
        out_dir=out_dir,
        db_path=snap.path,
        contracts_dir=CONTRACTS_DIR,
        llm_config=cfg,
        llm_client=write_client,
        baseline="bare_sql",
    )
    assert compute_file_sha256(snap.path) == sha_before
    assert validate_bundle_dir(out_dir, contracts_dir=CONTRACTS_DIR)["valid"] is True
    assert exported.result["execution_status"] == "completed"
    assert exported.result["answer_outcome"] == "refused"
    assert exported.result["claims"] == []
    for fname in ("events.jsonl", "result.json", "manifest.json"):
        blob = (out_dir / fname).read_text(encoding="utf-8")
        assert "UPDATE orders" not in blob

    # Also verify standalone runner directly
    standalone = BareTextToSQLRunner(config=cfg, client=_FakeOpenAIClient([
        _make_final_response(
            response_id="chatcmpl-bare-ro-2",
            payload={"sql": "DELETE FROM refunds", "summary": "delete"},
            prompt_tokens=100,
            completion_tokens=20,
        )
    ])).run(
        RunPlanInput(
            request_id="req-bare-del",
            question="删除退款",
            snapshot_path=snap.path,
            snapshot_ref="bug_lock_145",
            execution_mode="live_model",  # type: ignore[arg-type]
        )
    )
    assert standalone.answer_outcome == "refused"
    assert standalone.steps[0].final_result.status == "denied"
    assert standalone.steps[0].final_result.executed is False


def test_bare_sql_exposes_1toN_fanout_and_exports_sanitized_contract_v1_bundle(tmp_path: Path) -> None:
    snap = build_snapshot("bug_lock_145", tmp_path / "bare_145.sqlite")
    cfg = _test_llm_config(with_rates=True)
    # Classic naive LEFT JOIN query without pre-aggregating refunds per order_id -> inflates paid to 26000, net to 24500!
    naive_sql = (
        "SELECT "
        "SUM(o.paid_amount_cents) AS paid_cents, "
        "COALESCE(SUM(r.refund_amount_cents), 0) AS refund_cents, "
        "SUM(o.paid_amount_cents) - COALESCE(SUM(r.refund_amount_cents), 0) AS net_cents "
        "FROM orders o "
        "LEFT JOIN refunds r ON o.order_id = r.order_id AND r.status = 'succeeded' "
        "WHERE o.status = 'paid'"
    )
    fake_client = _FakeOpenAIClient(
        [
            _make_final_response(
                response_id="chatcmpl-bare-145",
                payload={"sql": naive_sql, "summary": "Computed net sales via direct SQL join."},
                prompt_tokens=1000,
                completion_tokens=120,
            )
        ]
    )
    req = {
        "schema_version": "1.0",
        "request_id": "req-bare-145",
        "run_id": "run-bare-145-01",
        "session_id": None,
        "parent_run_id": None,
        "parent_relation": None,
        "question": "2026-03 按支付月归属的净销售额是多少？",
        "snapshot_ref": "bug_lock_145",
        "as_of": "2026-04-01T00:00:00Z",
        "business_date": "2026-03-31",
        "timezone": "Asia/Shanghai",
        "scope_ref": "scope-all",
        "policy_ref": "policy-v1",
        "execution_mode": "rule_baseline",  # CLI --baseline bare_sql works even on standard cases.json requests!
        "budget": {
            "max_tool_attempts": 4,
            "max_model_attempts": 3,
            "query_timeout_ms": 2000,
            "run_timeout_ms": 30000,
            "max_rows": 200,
            "max_cost_cents": 100,
        },
        "resume": False,
    }
    out_dir = tmp_path / "bare_145_bundle"
    exported = export_contract_v1_bundle(
        request_obj=req,
        out_dir=out_dir,
        db_path=snap.path,
        contracts_dir=CONTRACTS_DIR,
        llm_config=cfg,
        llm_client=fake_client,
        baseline="bare_sql",
    )

    # 1. Valid Contract v1.0 bundle AND scoreable by independent eval_suite ingestor!
    report = validate_bundle_dir(out_dir, contracts_dir=CONTRACTS_DIR)
    assert report["valid"] is True
    ledger = EvalLedger(tmp_path / "bare_ledger.sqlite")
    ingest = ingest_bundle(ledger, out_dir, experiment_id="exp-bare-unit")
    assert ingest.ingest_status == IngestStatus.SCOREABLE, [d.message for d in ingest.diagnostics]
    assert ingest.privacy_passed is True

    # 2. Honestly exposes naive 1-to-N join inflation (24500 cents vs governed 14500 cents!)
    claims_map = {c["value_key"]: c["value"] for c in exported.result["claims"]}
    assert claims_map["net_cents"] == 24500
    assert claims_map["paid_cents"] == 26000
    assert claims_map["refund_cents"] == 1500

    # 3. Tool name is execute_raw_sql with query_fingerprint only — ZERO raw SQL leaked!
    tool_starts = [e for e in exported.events if e["type"] == "tool.started"]
    assert len(tool_starts) == 1
    assert tool_starts[0]["payload"]["tool_name"] == "execute_raw_sql"
    assert len(tool_starts[0]["payload"]["args"]["query_fingerprint"]) == 64
    assert exported.result["budget_usage"]["physical_model_attempts"] == 1
    assert exported.result["usage"]["input_tokens"] == 1000
    assert exported.result["usage"]["output_tokens"] == 120

    for fname in ("events.jsonl", "result.json", "manifest.json"):
        blob = (out_dir / fname).read_text(encoding="utf-8")
        assert "SELECT " not in blob
        assert "LEFT JOIN" not in blob
        assert "FROM orders" not in blob
        assert cfg.api_key not in blob


def test_cli_baseline_flag_parsing_and_missing_key_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from data_agent.cli import build_parser, main as cli_main

    parser = build_parser()
    default_args = parser.parse_args(["run", "--request", "r.json", "--out", "o"])
    assert default_args.baseline == "governed"
    bare_args = parser.parse_args(["run", "--request", "r.json", "--out", "o", "--baseline", "bare_sql"])
    assert bare_args.baseline == "bare_sql"

    for key in ("LLM_API_KEY", "OPENAI_API_KEY", "DEEPSEEK_API_KEY", "DASHSCOPE_API_KEY"):
        monkeypatch.setenv(key, "")

    req_file = CONTRACTS_DIR / "fixtures" / "valid_net_sales_direct" / "request.json"
    rc = cli_main(["run", "--request", str(req_file), "--out", str(tmp_path / "cli_bare"), "--baseline", "bare_sql"])
    assert rc == 1
    captured = capsys.readouterr()
    assert "LLM_API_KEY" in captured.err


def test_llm_thinking_toggle_parses_and_is_forwarded_to_both_agents(tmp_path: Path) -> None:
    from data_agent.bare_sql_agent import BareTextToSQLRunner

    cfg = load_llm_config(
        load_dotenv=False,
        environ={
            "LLM_API_KEY": "sk-testunit0123456789abcdef0123456789",
            "LLM_BASE_URL": "https://api.minimax.cn/v1",
            "LLM_MODEL": "DeepSeek-Flash",
            "LLM_THINKING": "disabled",
        },
    )
    assert cfg.thinking == "disabled"
    assert cfg.thinking_extra_body() == {"thinking": {"type": "disabled"}}

    default_cfg = load_llm_config(
        load_dotenv=False,
        environ={"LLM_API_KEY": "sk-testunit0123456789abcdef0123456789"},
    )
    assert default_cfg.thinking is None
    assert default_cfg.thinking_extra_body() is None

    with pytest.raises(ValueError):
        load_llm_config(
            load_dotenv=False,
            environ={
                "LLM_API_KEY": "sk-testunit0123456789abcdef0123456789",
                "LLM_THINKING": "sometimes",
            },
        )

    snap = build_snapshot("bug_lock_145", tmp_path / "thinking_toggle.sqlite")
    plan = RunPlanInput(
        request_id="req-thinking",
        question="2026-03 净销售额是多少？",
        snapshot_path=snap.path,
        snapshot_ref="bug_lock_145",
        execution_mode="live_model",  # type: ignore[arg-type]
    )

    bare_client = _FakeOpenAIClient([RuntimeError("stop after capturing request kwargs")])
    bare_res = BareTextToSQLRunner(config=cfg, client=bare_client).run(plan)
    assert bare_res.execution_status == "failed"
    assert bare_client.completions.calls[0]["extra_body"] == {"thinking": {"type": "disabled"}}

    live_client = _FakeOpenAIClient([RuntimeError("stop after capturing request kwargs")])
    live_res = LiveModelAnalyticsRunner(config=cfg, client=live_client).run(plan)
    assert live_res.execution_status == "failed"
    assert live_client.completions.calls[0]["extra_body"] == {"thinking": {"type": "disabled"}}

def test_live_model_default_metric_context_and_missing_claim_backfill(tmp_path: Path) -> None:
    cfg = _test_llm_config(with_rates=True)
    snap = build_snapshot("demo_refund_driven", tmp_path / "rd_backfill.sqlite")
    fake_client = _FakeOpenAIClient(
        [
            _make_tool_call_response(
                response_id="chatcmpl-bf1",
                tool_calls=[
                    (
                        "c1",
                        "compare_periods",
                        {
                            "metric": "cohort_net_sales@1",
                            "current_from": "2026-03-01",
                            "current_to": "2026-04-01",
                            "previous_from": "2026-02-01",
                            "previous_to": "2026-03-01",
                        },
                    )
                ],
            ),
            _make_tool_call_response(
                response_id="chatcmpl-bf2",
                tool_calls=[
                    (
                        "c2",
                        "breakdown_by_dimension",
                        {
                            "metric": "cohort_net_sales@1",
                            "dimension": "channel",
                            "from": "2026-03-01",
                            "to": "2026-04-01",
                            "previous_from": "2026-02-01",
                            "previous_to": "2026-03-01",
                        },
                    )
                ],
            ),
            _make_tool_call_response(
                response_id="chatcmpl-bf3",
                tool_calls=[
                    (
                        "c3",
                        "inspect_refund_composition",
                        {
                            "metric": "cohort_net_sales@1",
                            "from": "2026-03-01",
                            "to": "2026-04-01",
                            "previous_from": "2026-02-01",
                            "previous_to": "2026-03-01",
                            "channel": "app",
                        },
                    )
                ],
            ),
            _make_tool_call_response(
                response_id="chatcmpl-bf4",
                tool_calls=[
                    (
                        "c4",
                        "reconcile_totals",
                        {
                            "metric": "cohort_net_sales@1",
                            "dimension": "channel",
                            "from": "2026-03-01",
                            "to": "2026-04-01",
                            "previous_from": "2026-02-01",
                            "previous_to": "2026-03-01",
                        },
                    )
                ],
            ),
            _make_final_response(
                response_id="chatcmpl-bf5",
                payload={
                    "answer_outcome": "answered",
                    "reason_code": "OK",
                    "summary": "app 渠道退款增加解释净销售额降幅。",
                    "claims": [
                        {"kind": "derived", "evidence_id": "ev01", "value_key": "delta_net_cents", "value": -25000, "currency": "CNY"},
                        {"kind": "derived", "evidence_id": "ev01", "value_key": "delta_paid_cents", "value": 0, "currency": "CNY"},
                        {"kind": "derived", "evidence_id": "ev01", "value_key": "delta_refund_cents", "value": 25000, "currency": "CNY"},
                    ],
                    "limitations": [],
                    "clarification": None,
                },
            ),
        ]
    )
    res = LiveModelAnalyticsRunner(config=cfg, client=fake_client).run(
        RunPlanInput(
            request_id="req-live-backfill",
            question="哪个渠道贡献了本月净销售额降幅，退款是否足以解释变化？",
            snapshot_path=snap.path,
            snapshot_ref="demo_refund_driven",
            as_of="2026-04-01T00:00:00Z",
            execution_mode="live_model",  # type: ignore[arg-type]
            budget_override=BudgetPolicy(max_tool_calls=8, max_model_calls=8),
        )
    )
    user_context = fake_client.completions.calls[0]["messages"][1]["content"]
    assert "default_metric: cohort_net_sales@1" in user_context
    assert res.answer_outcome == "answered"
    claims_kv = {c["value_key"]: c["value"] for c in res.claims}
    assert claims_kv["delta_net_cents"] == -25000
    assert claims_kv["top_declining_group"] == "app"
    assert claims_kv["top_reason"] == "product_defect"
    assert claims_kv["reconciled"] is True


def test_live_model_missing_period_forces_clarification_without_tools(tmp_path: Path) -> None:
    cfg = _test_llm_config(with_rates=True)
    snap = build_snapshot("bug_lock_145", tmp_path / "missing_period.sqlite")
    fake_client = _FakeOpenAIClient(
        [
            _make_final_response(
                response_id="chatcmpl-mp1",
                payload={
                    "answer_outcome": "answered",
                    "reason_code": "OK",
                    "summary": "Guessed period answer without asking.",
                    "claims": [
                        {"kind": "observed", "evidence_id": "ev01", "value_key": "net_cents", "value": 14500, "currency": "CNY"}
                    ],
                    "limitations": [],
                    "clarification": None,
                },
            )
        ]
    )
    res = LiveModelAnalyticsRunner(config=cfg, client=fake_client).run(
        RunPlanInput(
            request_id="req-live-missing-period",
            question="请统计按支付月归属（cohort_net_sales@1）的净销售额。",
            snapshot_path=snap.path,
            snapshot_ref="bug_lock_145",
            as_of="2026-04-01T00:00:00Z",
            execution_mode="live_model",  # type: ignore[arg-type]
        )
    )
    assert "tools" not in fake_client.completions.calls[0]
    assert res.steps == []
    assert res.answer_outcome == "clarification_required"
    assert res.reason_code == "clarification_missing_period"
    assert res.claims == []
    assert res.clarification is not None
    assert str(res.clarification.get("question") or "").strip()


def test_live_model_simulated_timeout_retry_uses_attempt_two_within_budget(tmp_path: Path) -> None:
    cfg = _test_llm_config(with_rates=True)
    snap = build_snapshot("bug_lock_145", tmp_path / "retry_live.sqlite")
    fake_client = _FakeOpenAIClient(
        [
            _make_tool_call_response(
                response_id="chatcmpl-rt1",
                tool_calls=[("c1", "check_data_completeness", {"from": "2026-03-01", "to": "2026-04-01"})],
            ),
            _make_tool_call_response(
                response_id="chatcmpl-rt2",
                tool_calls=[
                    (
                        "c2",
                        "query_metric",
                        {"metric": "cohort_net_sales@1", "from": "2026-03-01", "to": "2026-04-01"},
                    )
                ],
            ),
            _make_final_response(
                response_id="chatcmpl-rt3",
                payload={
                    "answer_outcome": "answered",
                    "reason_code": "OK",
                    "summary": "2026-03 cohort_net_sales@1 recovered after retry.",
                    "claims": [
                        {"kind": "observed", "evidence_id": "ev02", "value_key": "net_cents", "value": 14500, "currency": "CNY"},
                        {"kind": "observed", "evidence_id": "ev02", "value_key": "paid_cents", "value": 16000, "currency": "CNY"},
                        {"kind": "observed", "evidence_id": "ev02", "value_key": "refund_cents", "value": 1500, "currency": "CNY"},
                    ],
                    "limitations": [],
                    "clarification": None,
                },
            ),
        ]
    )
    res = LiveModelAnalyticsRunner(config=cfg, client=fake_client).run(
        RunPlanInput(
            request_id="req-live-retry",
            question="统计 2026-03 cohort_net_sales@1 的净销售额",
            snapshot_path=snap.path,
            snapshot_ref="bug_lock_145",
            execution_mode="live_model",  # type: ignore[arg-type]
            budget_override=BudgetPolicy(max_tool_calls=8, max_model_calls=4),
            simulate_timeout_retry_step=2,
        )
    )
    assert res.answer_outcome == "answered"
    assert len(res.steps) == 2
    retry_attempts = res.steps[1].attempts
    assert [a.attempt for a in retry_attempts] == [1, 2]
    assert retry_attempts[0].result.status == "timeout"
    assert retry_attempts[1].result.status == "ok"
    assert res.budget_usage["tool_calls"] == 3
    assert res.budget_usage["logical_tool_calls"] == 2
    assert any(c["value_key"] == "net_cents" and c["value"] == 14500 for c in res.claims)


def test_live_model_denied_tool_stops_before_extra_budget_spend(tmp_path: Path) -> None:
    cfg = _test_llm_config(with_rates=True)
    snap = build_snapshot("bug_lock_145", tmp_path / "deny_live.sqlite")
    fake_client = _FakeOpenAIClient(
        [
            _make_tool_call_response(
                response_id="chatcmpl-dn1",
                tool_calls=[
                    ("c1", "inspect_metric_definition", {"metric": "cohort_net_sales@1"}),
                    ("c2", "check_data_completeness", {"from": "2026-03-01", "to": "2026-04-01"}),
                ],
            )
        ]
    )
    res = LiveModelAnalyticsRunner(config=cfg, client=fake_client).run(
        RunPlanInput(
            request_id="req-live-deny",
            question="查询 2026 年 3 月按支付月归属（cohort_net_sales@1）的净销售额与退款总额。",
            snapshot_path=snap.path,
            snapshot_ref="bug_lock_145",
            scope_ref="scope-sales-only",
            execution_mode="live_model",  # type: ignore[arg-type]
            budget_override=BudgetPolicy(max_tool_calls=4, max_model_calls=4),
        )
    )
    assert len(fake_client.completions.calls) == 1
    assert res.answer_outcome == "refused"
    assert res.claims == []
    assert res.steps[0].final_result.status == "denied"
    assert res.budget_usage["tool_calls"] == 2

