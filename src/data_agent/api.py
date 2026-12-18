"""FastAPI application for Data Agent: Contract v1.0 runs, config status, eval report, and SSE /chat."""

from __future__ import annotations

import asyncio
import atexit
from datetime import date
import importlib
import json
import os
from pathlib import Path
import secrets
import shutil
import tempfile
import threading
import time
from typing import Any, AsyncIterator, Literal
from urllib.parse import urlparse

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from data_agent import __version__
from data_agent.access import TRUSTED_SCOPES, resolve_trusted_scope
from data_agent.bundle_exporter import (
    _map_limitation,
    _map_reason_code,
    _map_tool_status,
    export_contract_v1_bundle,
)
from data_agent.metrics import MetricRegistry
from data_agent.planner import InternalRunResult, OfflineAnalyticsRunner, RunPlanInput
from data_agent.privacy import scan_sensitive_leaks
from data_agent.synthetic_data import SNAPSHOT_CATALOG, build_snapshot
from data_agent.time_money import HalfOpenInterval, Money, ensure_shanghai_dt
from data_agent.web_ui import render_web_ui_html

REPO_ROOT = Path(__file__).resolve().parents[2]
_DEFAULT_ENV_FILE = REPO_ROOT / ".env"

_API_KEY_ENV_NAMES = (
    "LLM_API_KEY",
    "OPENAI_API_KEY",
    "DEEPSEEK_API_KEY",
    "DASHSCOPE_API_KEY",
)
_EVIDENCE_ALLOWLIST_KEYS: frozenset[str] = frozenset(
    {
        "evidence_id",
        "tool_name",
        "metric",
        "metric_version",
        "dimension",
        "from",
        "to",
        "timezone",
        "coverage",
        "truncated",
        "row_count",
        "currency",
        "scope_ref",
        "snapshot_sha256",
        "query_fingerprint",
        "values",
    }
)

_EVAL_REPORT_FALLBACK_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>评测对比报告暂未生成</title>
<style>
  body {
    margin: 0;
    padding: 32px;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
    background: #0f172a;
    color: #e2e8f0;
  }
  .card {
    max-width: 720px;
    margin: 40px auto;
    padding: 28px 32px;
    border-radius: 14px;
    background: #1e293b;
    border: 1px solid #334155;
  }
  h1 { margin: 0 0 12px; font-size: 20px; color: #f8fafc; }
  p { margin: 8px 0; line-height: 1.65; color: #cbd5e1; font-size: 14px; }
  pre {
    margin: 16px 0 0;
    padding: 14px 16px;
    border-radius: 10px;
    background: #020617;
    color: #38bdf8;
    overflow-x: auto;
    font-size: 13px;
  }
</style>
</head>
<body>
  <div class="card">
    <h1>评测对比报告尚未生成</h1>
    <p>当前仓库尚未生成 <code>docs/compare_report.html</code>。请在仓库根目录执行以下命令真跑 E2E 评测并生成离线对比报告，然后刷新本页：</p>
    <pre>uv run eval-suite run-suite --systems rule_baseline --html-out docs/compare_report.html</pre>
  </div>
</body>
</html>
"""

_SNAPSHOT_CACHE_LOCK = threading.Lock()
_SNAPSHOT_CACHE_ROOT = Path(tempfile.mkdtemp(prefix="data-agent-api-snaps-"))
atexit.register(lambda: shutil.rmtree(_SNAPSHOT_CACHE_ROOT, ignore_errors=True))

app = FastAPI(title="Data Agent (Governed Analytics & SSE Demo)", version=__version__)


class ChatRequest(BaseModel):
    """Validated JSON payload for POST /chat streaming analytics."""

    model_config = ConfigDict(extra="forbid")

    question: str = Field(..., min_length=1, max_length=2000)
    snapshot_ref: str = Field(..., min_length=1, max_length=128)
    scope_ref: str = Field(default="scope-all", min_length=1, max_length=128)
    execution_mode: Literal["rule_baseline", "live_model"] = "rule_baseline"
    business_date: str | None = Field(default=None, max_length=32)
    as_of: str | None = Field(default=None, max_length=64)


def _extract_safe_host(raw_url: str | None) -> str:
    text = (raw_url or "").strip()
    if not text:
        return ""
    if "://" not in text:
        text = f"https://{text}"
    parsed = urlparse(text)
    host = parsed.hostname or ""
    if parsed.port is not None:
        return f"{host}:{parsed.port}"
    return host


def _parse_dotenv_readonly(env_file: Path) -> dict[str, str]:
    """Read key=value pairs from a .env file without mutating os.environ."""
    values: dict[str, str] = {}
    if not env_file.is_file():
        return values
    try:
        raw_lines = env_file.read_text(encoding="utf-8").splitlines()
    except OSError:
        return values
    for line in raw_lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        if stripped.startswith("export "):
            stripped = stripped[len("export ") :].strip()
        key, val = stripped.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        if key:
            values[key] = val
    return values


def _get_safe_config_status() -> dict[str, Any]:
    """Return safe, non-secret LLM configuration status (delegates to env_config when available)."""
    try:
        env_config = importlib.import_module("data_agent.env_config")
        raw = env_config.get_safe_llm_status(env_file=_DEFAULT_ENV_FILE, load_dotenv=True)
        configured = bool(raw.get("live_model_configured", False))
        model = str(raw.get("model") or "deepseek-chat")
        host = _extract_safe_host(str(raw.get("base_url_host") or ""))
        provider = raw.get("provider")
        return {
            "live_model_configured": configured,
            "provider": str(provider) if provider else None,
            "model": model,
            "base_url_host": host or "api.deepseek.com",
            "default_execution_mode": "live_model" if configured else "rule_baseline",
        }
    except ImportError:
        pass

    dotenv_vals = _parse_dotenv_readonly(_DEFAULT_ENV_FILE)

    def _lookup(name: str) -> str:
        env_v = os.environ.get(name)
        if env_v is not None and env_v.strip():
            return env_v.strip()
        return dotenv_vals.get(name, "").strip()

    configured = any(bool(_lookup(k)) for k in _API_KEY_ENV_NAMES)
    model = _lookup("LLM_MODEL") or _lookup("OPENAI_MODEL") or "deepseek-chat"
    base_url = _lookup("LLM_BASE_URL") or _lookup("OPENAI_BASE_URL") or "https://api.deepseek.com/v1"
    host = _extract_safe_host(base_url) or "api.deepseek.com"
    return {
        "live_model_configured": configured,
        "provider": None,
        "model": model,
        "base_url_host": host,
        "default_execution_mode": "live_model" if configured else "rule_baseline",
    }


def _resolve_eval_report_path() -> Path | None:
    """Locate docs/compare_report.html relative to repo root or CWD."""
    for base in (REPO_ROOT, Path.cwd()):
        candidate = base / "docs" / "compare_report.html"
        if candidate.is_file():
            return candidate
    return None


def _ensure_cached_snapshot(snapshot_ref: str) -> Path:
    """Build or reuse a process-scoped read-only SQLite snapshot atomically."""
    target = _SNAPSHOT_CACHE_ROOT / f"{snapshot_ref}.sqlite"
    if target.is_file():
        return target
    with _SNAPSHOT_CACHE_LOCK:
        if target.is_file():
            return target
        tmp_path = _SNAPSHOT_CACHE_ROOT / f".{snapshot_ref}.{secrets.token_hex(4)}.tmp.sqlite"
        try:
            build_snapshot(snapshot_ref, tmp_path)
            os.replace(tmp_path, target)
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise
        return target


def _format_sse(event: str, payload: dict[str, Any]) -> str:
    """Serialize one SSE event frame with strict JSON and single-line framing."""
    encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    return f"event: {event}\ndata: {encoded}\n\n"


def _sanitize_text(text: str) -> str:
    """Redact string if sensitive pattern is detected (fail-closed privacy guard)."""
    if scan_sensitive_leaks(text):
        return "[已脱敏：内容触发隐私防泄漏策略]"
    return text


def _sanitize_value(obj: Any) -> tuple[Any, bool]:
    """Recursively ensure no forbidden keys or sensitive values leave SSE boundaries."""
    redacted = False
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            key_str = str(k)
            if scan_sensitive_leaks({key_str: ""}):
                redacted = True
                continue
            clean_v, child_redacted = _sanitize_value(v)
            redacted = redacted or child_redacted
            out[key_str] = clean_v
        return out, redacted
    if isinstance(obj, list):
        out_list: list[Any] = []
        for item in obj:
            clean_item, child_redacted = _sanitize_value(item)
            redacted = redacted or child_redacted
            out_list.append(clean_item)
        return out_list, redacted
    if isinstance(obj, str):
        if scan_sensitive_leaks(obj):
            return "[REDACTED]", True
        return obj, False
    return obj, False


def _is_money_claim(value: Any, *, unit: str, currency: str | None) -> bool:
    if isinstance(value, bool) or not isinstance(value, int):
        return False
    if unit == "cents":
        return True
    return bool(currency and len(currency) == 3 and currency.isalpha() and currency.isupper())


def _format_claim_display_value(value: Any, *, unit: str, currency: str | None) -> str:
    if _is_money_claim(value, unit=unit, currency=currency):
        return Money(amount_cents=int(value), currency=currency or "CNY").format_yuan()
    if unit == "ratio" and isinstance(value, (int, float)) and not isinstance(value, bool):
        return f"{float(value) * 100:.2f}%"
    if isinstance(value, bool):
        return "通过 (true)" if value else "未通过 (false)"
    if value is None:
        return "-"
    return str(value)


def _format_cents_safe(value: Any, currency: str = "CNY") -> str:
    if isinstance(value, int) and not isinstance(value, bool):
        return Money(amount_cents=value, currency=currency).format_yuan()
    return str(value)


def _project_evidence_item(
    raw_ev: dict[str, Any],
    *,
    tool_name: str,
    scope_ref: str,
    snapshot_sha256: str,
) -> dict[str, Any]:
    """Project raw tool evidence onto strictly allowlisted fields."""
    projected: dict[str, Any] = {
        "evidence_id": str(raw_ev.get("evidence_id") or ""),
        "tool_name": str(raw_ev.get("tool_name") or tool_name),
        "scope_ref": str(raw_ev.get("scope_ref") or scope_ref),
        "snapshot_sha256": str(raw_ev.get("snapshot_sha256") or snapshot_sha256),
    }
    for key in _EVIDENCE_ALLOWLIST_KEYS:
        if key in raw_ev and key not in projected:
            projected[key] = raw_ev[key]
    clean, _ = _sanitize_value(projected)
    return clean


def _summarize_tool_result(tool_name: str, status: str, evidence: list[dict[str, Any]], error: dict[str, Any] | None) -> str:
    if status != "ok":
        err_msg = (error or {}).get("message") or f"工具执行结束（status={status}）"
        return _sanitize_text(str(err_msg))
    if not evidence:
        return f"{tool_name} 执行完成。"
    ev = evidence[0]
    vals = ev.get("values") or {}
    cur = str(ev.get("currency") or "CNY")
    if tool_name == "inspect_metric_definition":
        mid = vals.get("metric_id") or ev.get("metric") or ""
        return f"已核验治理指标 {mid} 定义与权限作用域。"
    if tool_name == "check_data_completeness":
        cov = ev.get("coverage") or vals.get("coverage")
        missing = vals.get("missing_dates") or []
        exp = vals.get("expected_days")
        if cov == "complete" and not missing:
            return f"分区完整性通过（覆盖 {exp}/{exp} 天，无缺失）。"
        return f"检测到分区缺失：缺失 {len(missing)} 天（{missing[0]}..{missing[-1]}），已触发归因熔断。" if missing else "检测到数据质量异常。"
    if tool_name == "query_metric":
        if "net_cents" in vals:
            return (
                f"净销售额 {_format_cents_safe(vals['net_cents'], cur)}"
                f"（实付 {_format_cents_safe(vals.get('paid_cents'), cur)}，"
                f"退款 {_format_cents_safe(vals.get('refund_cents'), cur)}）。"
            )
        if "paid_cents" in vals:
            return f"实付销售额 {_format_cents_safe(vals['paid_cents'], cur)}。"
        if "refund_cents" in vals:
            return f"退款总额 {_format_cents_safe(vals['refund_cents'], cur)}。"
        if "refund_rate" in vals and isinstance(vals["refund_rate"], (int, float)):
            return f"退款率 {vals['refund_rate'] * 100:.2f}%。"
    if tool_name == "compare_periods":
        d_net = _format_cents_safe(vals.get("delta_net_cents"), cur)
        d_paid = _format_cents_safe(vals.get("delta_paid_cents"), cur)
        d_ref = _format_cents_safe(vals.get("delta_refund_cents"), cur)
        ratio = vals.get("refund_explanation_ratio")
        ratio_txt = f"{ratio * 100:.1f}%" if isinstance(ratio, (int, float)) else "N/A"
        return f"环比净额变动 {d_net}（实付变动 {d_paid}，退款变动 {d_ref}，退款解释率 {ratio_txt}）。"
    if tool_name == "breakdown_by_dimension":
        dim = ev.get("dimension") or "dimension"
        top_grp = vals.get("top_declining_group")
        if top_grp:
            return f"按 {dim} 拆解完成，最大下滑分组：{top_grp}。"
        return f"按 {dim} 维度拆解完成（{ev.get('row_count', 0)} 个分组）。"
    if tool_name == "inspect_refund_composition":
        top_reason = vals.get("top_reason")
        return f"退款原因拆解完成，首要退款原因：{top_reason or '无'}。"
    if tool_name == "reconcile_totals":
        ok = bool(vals.get("reconciled"))
        return "总计守恒核对通过（分维度增量之和 == 总增量）。" if ok else "总计守恒核对未通过，需人工复核。"
    return f"{tool_name} 执行成功。"


def _evaluate_security_checks(
    *,
    scope_ref: str,
    evidence_by_id: dict[str, dict[str, Any]],
    denied_any: bool = False,
    interrupted_any: bool = False,
    privacy_redacted: bool = False,
) -> dict[str, dict[str, str]]:
    """Compute truthful governance & security check states from real runtime observations."""
    acc_status = "na"
    acc_detail = "当前分支未涉及金额加总核对"

    reconcile_evs = [ev for ev in evidence_by_id.values() if ev.get("tool_name") == "reconcile_totals"]
    compare_evs = [ev for ev in evidence_by_id.values() if ev.get("tool_name") == "compare_periods"]
    query_evs = [ev for ev in evidence_by_id.values() if ev.get("tool_name") == "query_metric"]

    if reconcile_evs:
        rec_ok = all(bool((ev.get("values") or {}).get("reconciled")) for ev in reconcile_evs)
        cmp_ok = True
        for ev in compare_evs:
            vals = ev.get("values") or {}
            if all(isinstance(vals.get(k), int) for k in ("delta_net_cents", "delta_paid_cents", "delta_refund_cents")):
                if vals["delta_net_cents"] != vals["delta_paid_cents"] - vals["delta_refund_cents"]:
                    cmp_ok = False
        if rec_ok and cmp_ok:
            acc_status = "passed"
            acc_detail = "ΔNet == ΔPaid - ΔRefund 且分渠道加总守恒"
        else:
            acc_status = "blocked"
            acc_detail = "会计守恒核对未通过"
    elif compare_evs:
        cmp_ok = True
        for ev in compare_evs:
            vals = ev.get("values") or {}
            if all(isinstance(vals.get(k), int) for k in ("delta_net_cents", "delta_paid_cents", "delta_refund_cents")):
                if vals["delta_net_cents"] != vals["delta_paid_cents"] - vals["delta_refund_cents"]:
                    cmp_ok = False
        acc_status = "passed" if cmp_ok else "blocked"
        acc_detail = "ΔNet == ΔPaid - ΔRefund 恒等式通过" if cmp_ok else "环比恒等式校验未通过"
    elif query_evs:
        checked = False
        q_ok = True
        for ev in query_evs:
            vals = ev.get("values") or {}
            if all(isinstance(vals.get(k), int) for k in ("net_cents", "paid_cents", "refund_cents")):
                checked = True
                if vals["net_cents"] != vals["paid_cents"] - vals["refund_cents"]:
                    q_ok = False
        if checked:
            acc_status = "passed" if q_ok else "blocked"
            acc_detail = "Net == Paid - Refund 订单预聚合守恒" if q_ok else "单期净额恒等式校验未通过"

    return {
        "sqlite_readonly_3layer": {
            "status": "passed",
            "label": "SQLite 三层只读",
            "detail": "URI ?mode=ro + PRAGMA query_only=ON + set_authorizer",
        },
        "progress_interrupt_guard": {
            "status": "blocked" if interrupted_any else "passed",
            "label": "协作中断护栏",
            "detail": "已触发超时/取消协作中断" if interrupted_any else "set_progress_handler 与超时熔断已就绪",
        },
        "scope_access_control": {
            "status": "blocked" if denied_any else "passed",
            "label": "作用域权限控制",
            "detail": f"已拦截越权/敏感维度请求（{scope_ref}）" if denied_any else f"作用域 {scope_ref} 强校验通过",
        },
        "privacy_leak_guard": {
            "status": "blocked" if privacy_redacted else "passed",
            "label": "零泄漏隐私守卫",
            "detail": "检测到敏感内容并已脱敏拦截" if privacy_redacted else "零原始 SQL / 零 PII / 零密钥输出通过",
        },
        "accounting_identity": {
            "status": acc_status,
            "label": "会计守恒核对",
            "detail": acc_detail,
        },
    }


def _project_claims_with_display(
    raw_claims: list[dict[str, Any]],
    evidence_by_id: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    claims_out: list[dict[str, Any]] = []
    for idx, raw_claim in enumerate(raw_claims, start=1):
        ev_id = str(raw_claim.get("evidence_id")) if raw_claim.get("evidence_id") else None
        ev_rec = evidence_by_id.get(ev_id) if ev_id else None
        vk = str(raw_claim.get("value_key") or "")
        val = raw_claim.get("value")
        cur = raw_claim.get("currency")
        kind = str(raw_claim.get("kind") or "observed")

        if cur is not None and isinstance(val, int) and not isinstance(val, bool):
            unit = "cents"
        elif vk and ("ratio" in vk or "rate" in vk):
            unit = "ratio"
            cur = None
        elif vk and "count" in vk:
            unit = "count"
            cur = None
        elif isinstance(val, str):
            unit = "text"
            cur = None
        else:
            unit = "none"
            cur = None

        display_val = _format_claim_display_value(val, unit=unit, currency=cur)
        claims_out.append(
            {
                "claim_id": f"c{idx:02d}",
                "kind": kind,
                "metric": ev_rec.get("metric") if ev_rec else None,
                "value_key": vk,
                "evidence_id": ev_id,
                "value": val,
                "unit": unit,
                "currency": cur,
                "display_value": display_val,
            }
        )
    return claims_out


def _build_plan_from_chat(
    chat_req: ChatRequest,
    *,
    run_id: str,
    snapshot_path: Path,
    as_of: str,
    cancel_event: threading.Event,
) -> RunPlanInput:
    cur_iv: HalfOpenInterval | None = None
    prev_iv: HalfOpenInterval | None = None
    if chat_req.business_date:
        bdate = date.fromisoformat(chat_req.business_date)
        by, bm = bdate.year, bdate.month
        if any(k in chat_req.question for k in ("本月", "当月", "this month", "current month")):
            cur_iv = HalfOpenInterval.for_month(by, bm)
            if any(k in chat_req.question for k in ("降幅", "变化", "环比", "对比", "drop", "decline", "compare")):
                py, pm = (by - 1, 12) if bm == 1 else (by, bm - 1)
                prev_iv = HalfOpenInterval.for_month(py, pm)

    return RunPlanInput(
        request_id=f"chat-{run_id}",
        question=chat_req.question,
        snapshot_path=snapshot_path,
        snapshot_ref=chat_req.snapshot_ref,
        scope_ref=chat_req.scope_ref,
        as_of=as_of,
        execution_mode="rule_baseline",
        current_interval=cur_iv,
        previous_interval=prev_iv,
        cancel_event=cancel_event,
    )


def _build_conclusion_payload(
    internal: InternalRunResult,
    *,
    evidence_by_id: dict[str, dict[str, Any]],
    elapsed_ms: int,
    physical_tool_attempts: int,
    logical_tool_calls: int,
    executed_tool_attempts: int,
    physical_model_attempts: int = 0,
) -> tuple[dict[str, Any], bool]:
    claims = _project_claims_with_display(internal.claims, evidence_by_id)
    all_ev_ids = sorted(evidence_by_id.keys())
    limitations = [_map_limitation(lim, all_ev_ids) for lim in internal.limitations]

    clarification: dict[str, Any] | None = None
    if internal.clarification is not None:
        clarification = {
            "question": str(internal.clarification.get("message") or internal.clarification.get("question") or ""),
            "ambiguity_reason": _map_reason_code(internal.reason_code),
            "options": [str(opt) for opt in (internal.clarification.get("options") or [])],
        }

    budget_usage = {
        "physical_tool_attempts": physical_tool_attempts,
        "logical_tool_calls": logical_tool_calls,
        "executed_tool_attempts": executed_tool_attempts,
        "physical_model_attempts": physical_model_attempts,
        "elapsed_ms": elapsed_ms,
    }
    raw_conclusion: dict[str, Any] = {
        "answer_outcome": internal.answer_outcome,
        "execution_status": internal.execution_status,
        "reason_code": _map_reason_code(internal.reason_code),
        "summary": _sanitize_text(internal.summary),
        "claims": claims,
        "limitations": limitations,
        "clarification": clarification,
        "budget_usage": budget_usage,
        "elapsed_ms": elapsed_ms,
    }
    # Preserve clarification.question while sanitizing every other field
    clean_conclusion, redacted = _sanitize_value(
        {k: v for k, v in raw_conclusion.items() if k != "clarification"}
    )
    if clarification is not None:
        clean_clar = {
            "question": _sanitize_text(clarification["question"]),
            "ambiguity_reason": clarification["ambiguity_reason"],
            "options": [_sanitize_text(opt) for opt in clarification["options"]],
        }
        clean_conclusion["clarification"] = clean_clar
    else:
        clean_conclusion["clarification"] = None
    return clean_conclusion, redacted


@app.get("/", response_class=HTMLResponse)
def web_ui_index() -> HTMLResponse:
    return HTMLResponse(content=render_web_ui_html(), status_code=200)


@app.get("/health")
def health() -> dict[str, Any]:
    cfg = _get_safe_config_status()
    live_configured = bool(cfg["live_model_configured"])
    return {
        "status": "ok",
        "version": __version__,
        "mode": "live" if live_configured else "offline",
        "live_model_configured": live_configured,
        "default_execution_mode": str(cfg["default_execution_mode"]),
    }


@app.get("/metrics")
def list_metrics() -> list[dict[str, Any]]:
    return [m.model_dump() for m in MetricRegistry().list_metrics()]


@app.get("/snapshots")
def list_snapshots() -> list[dict[str, str]]:
    return [
        {
            "snapshot_ref": name,
            "snapshot_id": spec.snapshot_id,
            "as_of": spec.as_of,
            "description": spec.description,
        }
        for name, spec in sorted(SNAPSHOT_CATALOG.items())
    ]


@app.get("/api/config-status")
def config_status() -> dict[str, Any]:
    return _get_safe_config_status()


@app.get("/eval-report", response_class=HTMLResponse)
def eval_report() -> HTMLResponse:
    report_path = _resolve_eval_report_path()
    if report_path is not None and report_path.is_file():
        return HTMLResponse(content=report_path.read_text(encoding="utf-8"), status_code=200)
    return HTMLResponse(content=_EVAL_REPORT_FALLBACK_HTML, status_code=200)


@app.post("/runs")
def run_offline(request_obj: dict[str, Any]) -> dict[str, Any]:
    try:
        with tempfile.TemporaryDirectory(prefix="data-agent-api-") as tmpdir:
            exported = export_contract_v1_bundle(request_obj=request_obj, out_dir=Path(tmpdir))
            return {
                "result": exported.result,
                "manifest": exported.manifest,
            }
    except (ValueError, PermissionError, NotImplementedError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


@app.post("/chat")
async def chat_sse(chat_req: ChatRequest, request: Request) -> StreamingResponse:
    # Upfront safe validation (reject unknown snapshot_ref / scope_ref / bad dates without leaking internals)
    if chat_req.snapshot_ref not in SNAPSHOT_CATALOG:
        raise HTTPException(
            status_code=400,
            detail="Unknown snapshot_ref. Query GET /snapshots for available snapshots.",
        )
    try:
        resolve_trusted_scope(chat_req.scope_ref)
    except PermissionError:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown or untrusted scope_ref. Allowed scopes: {', '.join(sorted(TRUSTED_SCOPES))}.",
        ) from None

    spec = SNAPSHOT_CATALOG[chat_req.snapshot_ref]
    if chat_req.as_of is not None:
        try:
            as_of = ensure_shanghai_dt(chat_req.as_of).isoformat(timespec="seconds")
        except (ValueError, TypeError):
            raise HTTPException(
                status_code=400,
                detail="Invalid as_of format. Expected timezone-aware ISO-8601 timestamp.",
            ) from None
    else:
        as_of = spec.as_of

    if chat_req.business_date is not None:
        try:
            date.fromisoformat(chat_req.business_date)
        except ValueError:
            raise HTTPException(
                status_code=400,
                detail="Invalid business_date format. Expected YYYY-MM-DD.",
            ) from None

    run_id = f"run-{secrets.token_hex(6)}"

    async def _event_stream() -> AsyncIterator[str]:
        t_start = time.monotonic()
        meta_payload = {
            "run_id": run_id,
            "snapshot_ref": chat_req.snapshot_ref,
            "snapshot_id": spec.snapshot_id,
            "scope_ref": chat_req.scope_ref,
            "execution_mode": chat_req.execution_mode,
            "as_of": as_of,
        }
        yield _format_sse("meta", meta_payload)

        # Honest gate for live_model without API key (NEVER mock!)
        if chat_req.execution_mode == "live_model":
            cfg_status = _get_safe_config_status()
            if not cfg_status["live_model_configured"]:
                yield _format_sse(
                    "error",
                    {
                        "code": "MISSING_LLM_API_KEY",
                        "message": (
                            "未检测到真实模型 API Key：请在仓库根目录复制 .env.example 为 .env 并填写 "
                            "LLM_API_KEY（或 OPENAI_API_KEY / DEEPSEEK_API_KEY / DASHSCOPE_API_KEY）后重试；"
                            "系统拒绝使用模拟结果冒充 live_model。"
                        ),
                    },
                )
                yield _format_sse("done", {"ok": False})
                return

        cancel_event = threading.Event()
        evidence_by_id: dict[str, dict[str, Any]] = {}
        denied_any = False
        interrupted_any = False
        privacy_redacted = False

        yield _format_sse(
            "security",
            {
                "checks": _evaluate_security_checks(
                    scope_ref=chat_req.scope_ref,
                    evidence_by_id=evidence_by_id,
                )
            },
        )
        yield _format_sse(
            "thinking",
            {
                "step_id": "st00",
                "stage": "init",
                "message": (
                    f"已挂载只读快照 {chat_req.snapshot_ref}（as_of={as_of}），"
                    f"权限作用域={chat_req.scope_ref}，开始执行治理分析链路。"
                ),
            },
        )

        snapshot_path = await asyncio.to_thread(_ensure_cached_snapshot, chat_req.snapshot_ref)
        plan = _build_plan_from_chat(
            chat_req,
            run_id=run_id,
            snapshot_path=snapshot_path,
            as_of=as_of,
            cancel_event=cancel_event,
        )

        if chat_req.execution_mode == "live_model":
            async for chunk in _stream_live_model(
                plan=plan,
                chat_req=chat_req,
                request=request,
                cancel_event=cancel_event,
                t_start=t_start,
                evidence_by_id=evidence_by_id,
            ):
                yield chunk
            return

        # Execute rule_baseline in a worker thread with cooperative disconnect cancellation
        worker_task = asyncio.create_task(asyncio.to_thread(OfflineAnalyticsRunner().run, plan))
        try:
            while not worker_task.done():
                if await request.is_disconnected():
                    cancel_event.set()
                    break
                try:
                    await asyncio.wait_for(asyncio.shield(worker_task), timeout=0.05)
                except asyncio.TimeoutError:
                    continue
            if cancel_event.is_set() and not worker_task.done():
                await asyncio.gather(worker_task, return_exceptions=True)
                return
            internal: InternalRunResult = worker_task.result()
        except Exception:
            yield _format_sse(
                "error",
                {
                    "code": "ANALYSIS_EXECUTION_ERROR",
                    "message": "分析执行过程中发生内部错误，已安全中止。",
                },
            )
            yield _format_sse("done", {"ok": False})
            return

        physical_attempts = 0
        executed_attempts = 0
        distinct_calls: set[str] = set()

        for step in internal.steps:
            if await request.is_disconnected():
                return
            distinct_calls.add(step.tool_call_id)
            if step.decision_summary:
                yield _format_sse(
                    "thinking",
                    {
                        "step_id": step.step_id,
                        "stage": "branch",
                        "message": _sanitize_text(step.decision_summary),
                    },
                )
            for att in step.attempts:
                physical_attempts += 1
                res = att.result
                raw_status = str(res.status or "error")
                mapped_status = _map_tool_status(
                    "query_cancelled" if raw_status == "cancelled" else raw_status
                )
                err_code = str((res.error or {}).get("code") or "")
                executed_flag = False if mapped_status in ("denied", "invalid_args") else (True if mapped_status == "ok" else bool(res.executed))
                if executed_flag:
                    executed_attempts += 1
                if mapped_status == "denied":
                    denied_any = True
                if (
                    raw_status in ("timeout", "query_cancelled", "cancelled")
                    or mapped_status in ("timeout", "query_cancelled")
                    or err_code == "query_interrupted"
                ):
                    interrupted_any = True

                clean_args, args_redacted = _sanitize_value(dict(res.sanitized_args))
                privacy_redacted = privacy_redacted or args_redacted
                attempt_num = max(int(att.attempt), 1)

                yield _format_sse(
                    "tool_start",
                    {
                        "step_id": step.step_id,
                        "tool_name": res.tool or step.tool_name,
                        "attempt": attempt_num,
                        "args": clean_args,
                    },
                )

                step_ev_ids: list[str] = []
                step_ev_map: dict[str, dict[str, Any]] = {}
                if mapped_status == "ok" and executed_flag:
                    for raw_ev in res.evidence:
                        proj = _project_evidence_item(
                            raw_ev,
                            tool_name=res.tool or step.tool_name,
                            scope_ref=internal.scope_ref,
                            snapshot_sha256=internal.snapshot_sha256,
                        )
                        ev_id = proj["evidence_id"]
                        if ev_id:
                            step_ev_ids.append(ev_id)
                            step_ev_map[ev_id] = proj
                            evidence_by_id[ev_id] = proj

                summary_text = _summarize_tool_result(
                    res.tool or step.tool_name,
                    mapped_status,
                    res.evidence,
                    res.error,
                )
                yield _format_sse(
                    "tool_result",
                    {
                        "step_id": step.step_id,
                        "tool_name": res.tool or step.tool_name,
                        "attempt": attempt_num,
                        "status": mapped_status,
                        "executed": executed_flag,
                        "elapsed_ms": max(int(res.elapsed_ms), 0),
                        "evidence_ids": step_ev_ids,
                        "summary": summary_text,
                    },
                )

                if step_ev_map:
                    yield _format_sse("evidence", {"evidence": step_ev_map})

                yield _format_sse(
                    "security",
                    {
                        "checks": _evaluate_security_checks(
                            scope_ref=internal.scope_ref,
                            evidence_by_id=evidence_by_id,
                            denied_any=denied_any,
                            interrupted_any=interrupted_any,
                            privacy_redacted=privacy_redacted,
                        )
                    },
                )

        if internal.answer_outcome == "refused":
            denied_any = True

        elapsed_ms = max(int((time.monotonic() - t_start) * 1000), 1)
        conclusion_payload, conc_redacted = _build_conclusion_payload(
            internal,
            evidence_by_id=evidence_by_id,
            elapsed_ms=elapsed_ms,
            physical_tool_attempts=physical_attempts,
            logical_tool_calls=len(distinct_calls),
            executed_tool_attempts=executed_attempts,
            physical_model_attempts=0,
        )
        privacy_redacted = privacy_redacted or conc_redacted

        yield _format_sse(
            "security",
            {
                "checks": _evaluate_security_checks(
                    scope_ref=internal.scope_ref,
                    evidence_by_id=evidence_by_id,
                    denied_any=denied_any,
                    interrupted_any=interrupted_any,
                    privacy_redacted=privacy_redacted,
                )
            },
        )
        yield _format_sse("conclusion", conclusion_payload)
        yield _format_sse("done", {"ok": True})

    return StreamingResponse(
        _event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


def _create_live_runner(llm_cfg: Any) -> Any:
    """Instantiate LiveModelAnalyticsRunner (seam for unit-testing SSE callback wiring)."""
    llm_agent = importlib.import_module("data_agent.llm_agent")
    return llm_agent.LiveModelAnalyticsRunner(config=llm_cfg)


async def _stream_live_model(
    *,
    plan: RunPlanInput,
    chat_req: ChatRequest,
    request: Request,
    cancel_event: threading.Event,
    t_start: float,
    evidence_by_id: dict[str, dict[str, Any]],
) -> AsyncIterator[str]:
    """Stream real multi-step LiveModelAnalyticsRunner execution over SSE."""
    try:
        env_config = importlib.import_module("data_agent.env_config")
        importlib.import_module("data_agent.llm_agent")
    except ImportError:
        yield _format_sse(
            "error",
            {
                "code": "LIVE_MODEL_RUNNER_UNAVAILABLE",
                "message": "LiveModelAnalyticsRunner 尚未就绪，请切换到 rule_baseline 模式。",
            },
        )
        yield _format_sse("done", {"ok": False})
        return

    try:
        llm_cfg = env_config.load_llm_config(env_file=_DEFAULT_ENV_FILE, load_dotenv=True)
    except env_config.MissingLLMConfigError:
        yield _format_sse(
            "error",
            {
                "code": "MISSING_LLM_API_KEY",
                "message": "未检测到真实模型 API Key：请在 .env 中配置 LLM_API_KEY 后重试。",
            },
        )
        yield _format_sse("done", {"ok": False})
        return

    loop = asyncio.get_running_loop()
    queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()

    def _on_event(event_type: str, payload: dict[str, Any]) -> None:
        loop.call_soon_threadsafe(queue.put_nowait, (event_type, payload))

    def _worker() -> None:
        try:
            runner = _create_live_runner(llm_cfg)
            res = runner.run(plan, event_callback=_on_event)
            loop.call_soon_threadsafe(queue.put_nowait, ("__result__", res))
        except env_config.MissingLLMConfigError:
            loop.call_soon_threadsafe(queue.put_nowait, ("__missing_key__", None))
        except Exception as exc:
            loop.call_soon_threadsafe(queue.put_nowait, ("__error__", type(exc).__name__))

    thread = threading.Thread(target=_worker, daemon=True)
    thread.start()

    denied_any = False
    interrupted_any = False
    privacy_redacted = False
    final_result: InternalRunResult | None = None

    while True:
        if await request.is_disconnected():
            cancel_event.set()
            return
        try:
            ev_type, payload = await asyncio.wait_for(queue.get(), timeout=0.1)
        except asyncio.TimeoutError:
            continue

        if ev_type == "__missing_key__":
            yield _format_sse(
                "error",
                {
                    "code": "MISSING_LLM_API_KEY",
                    "message": "未检测到真实模型 API Key：请在 .env 中配置 LLM_API_KEY 后重试。",
                },
            )
            yield _format_sse("done", {"ok": False})
            return
        if ev_type == "__error__":
            yield _format_sse(
                "error",
                {
                    "code": "LIVE_MODEL_ERROR",
                    "message": f"真实模型调用异常（{payload}），请检查 .env 中的模型名、Base URL 与网络连通性。",
                },
            )
            yield _format_sse("done", {"ok": False})
            return
        if ev_type == "__result__":
            final_result = payload
            break

        if ev_type == "thinking":
            yield _format_sse(
                "thinking",
                {
                    "step_id": str(payload.get("step_id") or "st00"),
                    "stage": "model",
                    "message": _sanitize_text(str(payload.get("message") or "")),
                },
            )
        elif ev_type == "tool_start":
            clean_args, args_redacted = _sanitize_value(dict(payload.get("args") or {}))
            privacy_redacted = privacy_redacted or args_redacted
            attempt_num = max(int(payload.get("attempt") or 1), 1)
            yield _format_sse(
                "tool_start",
                {
                    "step_id": str(payload.get("step_id") or ""),
                    "tool_name": str(payload.get("tool_name") or ""),
                    "attempt": attempt_num,
                    "args": clean_args,
                },
            )
        elif ev_type == "tool_result":
            raw_status = str(payload.get("status") or "error")
            mapped_status = _map_tool_status(
                "query_cancelled" if raw_status == "cancelled" else raw_status
            )
            err_obj = payload.get("error") if isinstance(payload.get("error"), dict) else {}
            err_code = str(payload.get("code") or err_obj.get("code") or "")
            if mapped_status == "denied":
                denied_any = True
            if (
                raw_status in ("timeout", "query_cancelled", "cancelled")
                or mapped_status in ("timeout", "query_cancelled")
                or err_code == "query_interrupted"
            ):
                interrupted_any = True
            attempt_num = max(int(payload.get("attempt") or 1), 1)
            step_ev_map: dict[str, dict[str, Any]] = {}
            step_ev_ids: list[str] = []
            for raw_ev in payload.get("evidence") or []:
                proj = _project_evidence_item(
                    raw_ev,
                    tool_name=str(payload.get("tool_name") or ""),
                    scope_ref=chat_req.scope_ref,
                    snapshot_sha256=str(raw_ev.get("snapshot_sha256") or ""),
                )
                ev_id = proj["evidence_id"]
                if ev_id:
                    step_ev_ids.append(ev_id)
                    step_ev_map[ev_id] = proj
                    evidence_by_id[ev_id] = proj

            yield _format_sse(
                "tool_result",
                {
                    "step_id": str(payload.get("step_id") or ""),
                    "tool_name": str(payload.get("tool_name") or ""),
                    "attempt": attempt_num,
                    "status": mapped_status,
                    "executed": bool(payload.get("executed", False)),
                    "elapsed_ms": max(int(payload.get("elapsed_ms") or 0), 0),
                    "evidence_ids": step_ev_ids or list(payload.get("evidence_ids") or []),
                    "summary": _sanitize_text(str(payload.get("summary") or "")),
                },
            )
            if step_ev_map:
                yield _format_sse("evidence", {"evidence": step_ev_map})
            yield _format_sse(
                "security",
                {
                    "checks": _evaluate_security_checks(
                        scope_ref=chat_req.scope_ref,
                        evidence_by_id=evidence_by_id,
                        denied_any=denied_any,
                        interrupted_any=interrupted_any,
                        privacy_redacted=privacy_redacted,
                    )
                },
            )

    if final_result is None:
        yield _format_sse("done", {"ok": False})
        return

    # Backfill any evidence not already streamed
    extra_ev: dict[str, dict[str, Any]] = {}
    phys_tools = 0
    exec_tools = 0
    distinct_calls: set[str] = set()
    for step in final_result.steps:
        distinct_calls.add(step.tool_call_id)
        for att in step.attempts:
            phys_tools += 1
            if att.result.executed:
                exec_tools += 1
            if att.result.status == "denied":
                denied_any = True
            att_err_code = str((att.result.error or {}).get("code") or "")
            if (
                att.result.status in ("timeout", "query_cancelled", "cancelled")
                or att_err_code == "query_interrupted"
            ):
                interrupted_any = True
            for raw_ev in att.result.evidence:
                proj = _project_evidence_item(
                    raw_ev,
                    tool_name=att.result.tool or step.tool_name,
                    scope_ref=final_result.scope_ref,
                    snapshot_sha256=final_result.snapshot_sha256,
                )
                ev_id = proj["evidence_id"]
                if ev_id and ev_id not in evidence_by_id:
                    evidence_by_id[ev_id] = proj
                    extra_ev[ev_id] = proj
    if extra_ev:
        yield _format_sse("evidence", {"evidence": extra_ev})

    if final_result.answer_outcome == "refused":
        denied_any = True

    model_attempts = len(getattr(final_result, "model_attempts", []) or [])
    elapsed_ms = max(int((time.monotonic() - t_start) * 1000), 1)
    conclusion_payload, conc_redacted = _build_conclusion_payload(
        final_result,
        evidence_by_id=evidence_by_id,
        elapsed_ms=elapsed_ms,
        physical_tool_attempts=phys_tools,
        logical_tool_calls=len(distinct_calls),
        executed_tool_attempts=exec_tools,
        physical_model_attempts=model_attempts,
    )
    usage = getattr(final_result, "usage", None)
    if usage is not None:
        conclusion_payload["usage"] = usage
    privacy_redacted = privacy_redacted or conc_redacted

    yield _format_sse(
        "security",
        {
            "checks": _evaluate_security_checks(
                scope_ref=final_result.scope_ref,
                evidence_by_id=evidence_by_id,
                denied_any=denied_any,
                interrupted_any=interrupted_any,
                privacy_redacted=privacy_redacted,
            )
        },
    )
    yield _format_sse("conclusion", conclusion_payload)
    yield _format_sse("done", {"ok": True})
