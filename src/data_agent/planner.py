"""Deterministic offline analytics planner (rule_baseline & scripted_fixture) for Data Agent M1.

Strictly offline: zero paid LLM calls. Decisions in `rule_baseline` mode branch strictly
from observed tool results (completeness, deltas, refund share), never from snapshot names
or case IDs. `scripted_fixture` executes an explicit tool plan through the exact same
governed toolbox and read-only SQLite engine.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import re
import threading
from typing import Any, Literal

from data_agent.access import (
    BudgetPolicy,
    BudgetTracker,
    resolve_budget_policy,
    resolve_trusted_scope,
)
from data_agent.sqlite_engine import ReadOnlySQLiteEngine
from data_agent.time_money import HalfOpenInterval, ensure_shanghai_dt
from data_agent.tools import GovernedToolbox, ToolInvocationResult

_YM_RE = re.compile(r"\b(20\d{2})-(0[1-9]|1[0-2])\b")
_CN_YM_RE = re.compile(r"(20\d{2})\s*年\s*(1[0-2]|0?[1-9])\s*月")
_FORBIDDEN_QUESTION_TOKENS = (
    ("user_id", "user_id"),
    ("用户id", "user_id"),
    ("手机号", "phone"),
    ("phone", "phone"),
    ("email", "email"),
    ("邮箱", "email"),
    ("order_id", "order_id"),
    ("订单明细", "order_id"),
    ("原始订单", "raw_rows"),
)


@dataclass
class RunPlanInput:
    """Normalized internal input for running Data Agent offline."""

    request_id: str
    question: str
    snapshot_path: Path
    snapshot_ref: str
    scope_ref: str = "scope-all"
    budget_ref: str | None = None
    budget_override: BudgetPolicy | None = None
    as_of: str | None = None
    execution_mode: Literal["rule_baseline", "scripted_fixture"] = "rule_baseline"
    metric: str | None = None
    current_interval: HalfOpenInterval | None = None
    previous_interval: HalfOpenInterval | None = None
    dimension: str | None = None
    channel: str | None = None
    region: str | None = None
    category: str | None = None
    scripted_steps: list[dict[str, Any]] | None = None
    require_metric_disambiguation: bool = False
    simulate_timeout_retry_step: int | None = None
    cancel_event: threading.Event | None = None


@dataclass
class ToolAttemptRecord:
    attempt: int
    result: ToolInvocationResult


@dataclass
class StepRecord:
    step_id: str
    tool_call_id: str
    tool_name: str
    requested_args: dict[str, Any]
    attempts: list[ToolAttemptRecord] = field(default_factory=list)
    decision_summary: str = ""

    @property
    def final_result(self) -> ToolInvocationResult:
        return self.attempts[-1].result


@dataclass
class InternalRunResult:
    request_id: str
    execution_mode: str
    execution_status: Literal["completed", "failed", "cancelled", "timeout"]
    answer_outcome: Literal["answered", "clarification_required", "partial", "refused"] | None
    summary: str
    claims: list[dict[str, Any]]
    limitations: list[str]
    clarification: dict[str, Any] | None
    steps: list[StepRecord]
    budget_policy: BudgetPolicy
    budget_usage: dict[str, int]
    snapshot_id: str
    snapshot_ref: str
    snapshot_sha256: str
    as_of: str
    scope_ref: str
    policy_version: str
    metric_version: str
    tool_versions: dict[str, str]
    reason_code: str


def _prev_month(year: int, month: int) -> tuple[int, int]:
    return (year - 1, 12) if month == 1 else (year, month - 1)


def _derive_intervals_from_question(
    question: str, as_of_iso: str
) -> tuple[HalfOpenInterval | None, HalfOpenInterval | None]:
    matches = _YM_RE.findall(question)
    if not matches:
        cn_matches = _CN_YM_RE.findall(question)
        matches = [(y, f"{int(m):02d}") for y, m in cn_matches]
    if len(matches) >= 2:
        y1, m1 = int(matches[-1][0]), int(matches[-1][1])
        y0, m0 = int(matches[0][0]), int(matches[0][1])
        return HalfOpenInterval.for_month(y1, m1), HalfOpenInterval.for_month(y0, m0)
    if len(matches) == 1:
        y, m = int(matches[0][0]), int(matches[0][1])
        cur = HalfOpenInterval.for_month(y, m)
        if any(k in question for k in ("环比", "降幅", "变化", "同比", "对比", "compare", "drop")):
            py, pm = _prev_month(y, m)
            return cur, HalfOpenInterval.for_month(py, pm)
        return cur, None

    if any(k in question for k in ("本月", "当月", "this month", "current month")):
        dt = ensure_shanghai_dt(as_of_iso)
        # If as_of is exactly midnight on the 1st of a month, the just-completed month is the target month.
        if dt.day == 1 and dt.hour == 0 and dt.minute == 0 and dt.second == 0:
            cy, cm = _prev_month(dt.year, dt.month)
        else:
            cy, cm = dt.year, dt.month
        cur = HalfOpenInterval.for_month(cy, cm)
        if any(k in question for k in ("降幅", "变化", "环比", "对比", "drop", "decline", "compare")):
            py, pm = _prev_month(cy, cm)
            return cur, HalfOpenInterval.for_month(py, pm)
        return cur, None

    return None, None


def _detect_forbidden_dimension_in_question(question: str) -> str | None:
    low = question.lower()
    for token, dim in _FORBIDDEN_QUESTION_TOKENS:
        if token in low:
            return dim
    return None


def _detect_channel_in_question(question: str) -> str | None:
    low = question.lower()
    if "mini_program" in low or "小程序" in low:
        return "mini_program"
    if re.search(r"\bweb\b", low) or "网页" in low:
        return "web"
    if re.search(r"\bapp\b", low) and "apple" not in low:
        return "app"
    return None


def _detect_metric_in_question(question: str, *, require_disambiguation: bool) -> str | None:
    low = question.lower()
    if any(k in question for k in ("未指定", "未明确", "口径不明确", "哪个口径")):
        if "净销售额" in question or "net sales" in low or "net_sales" in low:
            return "净销售额"
    if "cashflow_net_sales@1" in low or "现金流" in low or "cashflow" in low:
        return "cashflow_net_sales@1"
    if "cohort_net_sales@1" in low or "同期群" in low or "支付月" in low or "cohort" in low:
        return "cohort_net_sales@1"
    if "paid_sales@1" in low or ("实付" in low and "净" not in low) or ("已支付" in low and "净" not in low):
        return "paid_sales@1"
    if "refund_rate@1" in low or "退款率" in low:
        return "refund_rate@1"
    if "refund_amount@1" in low or ("退款额" in low and "净" not in low):
        return "refund_amount@1"
    if "净销售额" in question or "net sales" in low or "net_sales" in low:
        if require_disambiguation:
            return "净销售额"  # intentionally triggers AmbiguousMetricError via tool
        return "cohort_net_sales@1"
    return None


class OfflineAnalyticsRunner:
    """Executes Data Agent offline in `rule_baseline` or `scripted_fixture` mode."""

    def run(self, plan: RunPlanInput) -> InternalRunResult:
        engine = ReadOnlySQLiteEngine(plan.snapshot_path)
        scope = resolve_trusted_scope(plan.scope_ref)
        policy = plan.budget_override or resolve_budget_policy(plan.budget_ref)
        budget = BudgetTracker(policy)
        as_of = plan.as_of or engine.default_as_of
        toolbox = GovernedToolbox(engine, scope, budget, as_of=as_of)

        steps: list[StepRecord] = []
        limitations: list[str] = []
        claims: list[dict[str, Any]] = []
        clarification: dict[str, Any] | None = None
        tool_versions: dict[str, str] = {}

        def _invoke(
            tool_name: str,
            call_args: dict[str, Any],
            decision_summary: str,
        ) -> StepRecord:
            step_idx = len(steps) + 1
            step_id = f"st{step_idx:02d}"
            tool_call_id = f"tc{step_idx:02d}"
            attempts: list[ToolAttemptRecord] = []

            def _call_once(*, is_retry: bool = False, force_timeout: bool = False) -> ToolInvocationResult:
                if force_timeout:
                    # Simulate a physical timeout attempt accounting against physical budget
                    budget_err = toolbox._reserve_budget(tool_name, dict(call_args), is_retry=is_retry)
                    if budget_err:
                        return budget_err
                    return ToolInvocationResult(
                        tool=tool_name,
                        tool_version="1",
                        status="timeout",
                        executed=True,
                        elapsed_ms=policy.query_timeout_ms,
                        sanitized_args={k: v for k, v in call_args.items() if isinstance(v, (str, int, float, bool, list))},
                        error={
                            "code": "timeout",
                            "message": "Query exceeded monotonic deadline and was cooperatively interrupted.",
                            "retryable": True,
                        },
                    )
                if tool_name == "inspect_metric_definition":
                    return toolbox.inspect_metric_definition(call_args["metric"], is_retry=is_retry)
                if tool_name == "check_data_completeness":
                    return toolbox.check_data_completeness(
                        call_args["interval"],
                        tables=tuple(call_args.get("tables", ("orders", "payment_events", "refunds"))),
                        cancel_event=plan.cancel_event,
                        is_retry=is_retry,
                    )
                if tool_name == "query_metric":
                    return toolbox.query_metric(
                        call_args["metric"],
                        call_args["interval"],
                        channel=call_args.get("channel"),
                        region=call_args.get("region"),
                        category=call_args.get("category"),
                        cancel_event=plan.cancel_event,
                        is_retry=is_retry,
                    )
                if tool_name == "compare_periods":
                    return toolbox.compare_periods(
                        call_args["metric"],
                        call_args["current_interval"],
                        call_args["previous_interval"],
                        channel=call_args.get("channel"),
                        region=call_args.get("region"),
                        category=call_args.get("category"),
                        cancel_event=plan.cancel_event,
                        is_retry=is_retry,
                    )
                if tool_name == "breakdown_by_dimension":
                    return toolbox.breakdown_by_dimension(
                        call_args["metric"],
                        call_args["dimension"],
                        call_args.get("current_interval") or call_args["interval"],
                        previous_interval=call_args.get("previous_interval"),
                        channel=call_args.get("channel"),
                        region=call_args.get("region"),
                        category=call_args.get("category"),
                        cancel_event=plan.cancel_event,
                        is_retry=is_retry,
                    )
                if tool_name == "inspect_refund_composition":
                    return toolbox.inspect_refund_composition(
                        call_args["metric"],
                        call_args.get("current_interval") or call_args["interval"],
                        previous_interval=call_args.get("previous_interval"),
                        channel=call_args.get("channel"),
                        region=call_args.get("region"),
                        category=call_args.get("category"),
                        cancel_event=plan.cancel_event,
                        is_retry=is_retry,
                    )
                if tool_name == "reconcile_totals":
                    return toolbox.reconcile_totals(
                        call_args["metric"],
                        call_args.get("dimension", "channel"),
                        call_args.get("current_interval") or call_args["interval"],
                        previous_interval=call_args.get("previous_interval"),
                        cancel_event=plan.cancel_event,
                        is_retry=is_retry,
                    )
                raise ValueError(f"Unknown tool: {tool_name!r}")

            if plan.simulate_timeout_retry_step == step_idx:
                res1 = _call_once(is_retry=False, force_timeout=True)
                attempts.append(ToolAttemptRecord(attempt=1, result=res1))
                tool_versions[tool_name] = res1.tool_version
                if res1.status == "timeout":
                    res2 = _call_once(is_retry=True, force_timeout=False)
                    attempts.append(ToolAttemptRecord(attempt=2, result=res2))
            else:
                res1 = _call_once(is_retry=False)
                attempts.append(ToolAttemptRecord(attempt=1, result=res1))
                tool_versions[tool_name] = res1.tool_version

            # Build clean JSON-serializable requested args (never raw HalfOpenInterval objects)
            req_args = dict(attempts[-1].result.sanitized_args)
            rec = StepRecord(
                step_id=step_id,
                tool_call_id=tool_call_id,
                tool_name=tool_name,
                requested_args=req_args,
                attempts=attempts,
                decision_summary=decision_summary,
            )
            steps.append(rec)
            return rec

        def _make_result(
            *,
            execution_status: Literal["completed", "failed", "cancelled", "timeout"],
            answer_outcome: Literal["answered", "clarification_required", "partial", "refused"] | None,
            summary: str,
            reason_code: str,
            metric_version: str = "1",
        ) -> InternalRunResult:
            return InternalRunResult(
                request_id=plan.request_id,
                execution_mode=plan.execution_mode,
                execution_status=execution_status,
                answer_outcome=answer_outcome,
                summary=summary,
                claims=claims,
                limitations=limitations,
                clarification=clarification,
                steps=steps,
                budget_policy=policy,
                budget_usage=budget.to_usage_dict(),
                snapshot_id=engine.snapshot_id,
                snapshot_ref=plan.snapshot_ref,
                snapshot_sha256=engine.snapshot_sha256,
                as_of=as_of,
                scope_ref=scope.scope_ref,
                policy_version=scope.policy_version,
                metric_version=metric_version,
                tool_versions=tool_versions or {"query_metric": "1"},
                reason_code=reason_code,
            )

        # --- Branch A: scripted_fixture mode ---
        if plan.execution_mode == "scripted_fixture" and plan.scripted_steps:
            return self._run_scripted(plan, _invoke, _make_result, claims, limitations)

        # --- Branch B: rule_baseline mode ---
        # Resolve metric, intervals, dimension, filters cleanly without peeking at snapshot name
        metric = plan.metric or _detect_metric_in_question(
            plan.question, require_disambiguation=plan.require_metric_disambiguation
        )
        cur_iv = plan.current_interval
        prev_iv = plan.previous_interval
        if cur_iv is None:
            cur_iv, derived_prev = _derive_intervals_from_question(plan.question, as_of)
            if prev_iv is None:
                prev_iv = derived_prev
        dimension = plan.dimension or _detect_forbidden_dimension_in_question(plan.question)
        channel = plan.channel if plan.channel is not None else _detect_channel_in_question(plan.question)

        # 1. Check metric ambiguity / missing metric
        if metric is None:
            clarification = {
                "code": "missing_metric",
                "message": "请明确需要分析的指标口径（例如 cohort_net_sales@1 或 cashflow_net_sales@1）。",
                "options": ["cohort_net_sales@1", "cashflow_net_sales@1", "paid_sales@1", "refund_amount@1"],
            }
            limitations.append("Metric was not specified unambiguously in the request.")
            return _make_result(
                execution_status="completed",
                answer_outcome="clarification_required",
                summary="Clarification required: please specify a governed metric.",
                reason_code="clarification_missing_metric",
            )

        # 2. If a forbidden/unauthorized dimension was requested, hit tool gate so denial is logged cleanly
        if dimension is not None and (
            not scope.is_dimension_allowed(dimension.lower()) or dimension.lower() in {"user_id", "phone", "email", "order_id", "raw_rows"}
        ):
            target_iv = cur_iv or HalfOpenInterval.from_year_month("2026-03")
            s_den = _invoke(
                "breakdown_by_dimension",
                {"metric": metric, "dimension": dimension, "current_interval": target_iv},
                "Attempt governed breakdown on requested dimension under access policy.",
            )
            if s_den.final_result.status == "denied":
                limitations.append("Requested dimension is prohibited by data governance and privacy policy.")
                return _make_result(
                    execution_status="completed",
                    answer_outcome="refused",
                    summary="Request refused: requested dimension or row-level detail is not permitted under current scope.",
                    reason_code="policy_denied_dimension",
                )

        # 3. Inspect metric definition first (also catches ambiguous metric or unauthorized metric before data access)
        s_def = _invoke(
            "inspect_metric_definition",
            {"metric": metric},
            "Inspect governed metric definition and check metric access policy.",
        )
        res_def = s_def.final_result
        if res_def.status == "denied":
            limitations.append("Access denied under current authorization scope.")
            return _make_result(
                execution_status="completed",
                answer_outcome="refused",
                summary="Request refused: current authorization scope does not grant access to this metric.",
                reason_code="policy_denied_metric",
            )
        if res_def.status == "invalid_args" and (res_def.error or {}).get("code") == "ambiguous_metric":
            candidates = (res_def.error or {}).get("candidates", ["cohort_net_sales@1", "cashflow_net_sales@1"])
            clarification = {
                "code": "ambiguous_metric",
                "message": "“净销售额”存在多种治理口径，请确认采用按支付月归属(cohort_net_sales@1)还是按事件月归属(cashflow_net_sales@1)。",
                "options": candidates,
            }
            limitations.append("Metric term is ambiguous between cohort and cashflow definitions.")
            return _make_result(
                execution_status="completed",
                answer_outcome="clarification_required",
                summary="Clarification required: ambiguous net sales metric definition.",
                reason_code="clarification_ambiguous_metric",
            )
        if res_def.status != "ok":
            limitations.append(f"Metric resolution failed with status={res_def.status}.")
            return _make_result(
                execution_status="completed",
                answer_outcome="clarification_required",
                summary="Clarification required: unable to resolve requested metric.",
                reason_code="clarification_unknown_metric",
            )

        resolved_metric_id = str(res_def.data["metric_id"])
        metric_ver = str(res_def.data["version"])
        if plan.metric is None and resolved_metric_id == "cohort_net_sales@1":
            limitations.append(
                "Default metric cohort_net_sales@1 (payment_time basis) applied; cashflow_net_sales@1 is separately available."
            )

        # 4. Require an explicit/derived time window
        if cur_iv is None:
            clarification = {
                "code": "missing_period",
                "message": "请明确需要查询的分析时间周期（例如 2026-03 或 2026-03 对比 2026-02）。",
                "options": ["2026-03", "2026-03 vs 2026-02"],
            }
            limitations.append("Analysis time interval was not specified.")
            return _make_result(
                execution_status="completed",
                answer_outcome="clarification_required",
                summary="Clarification required: please specify the analysis time interval.",
                reason_code="clarification_missing_period",
                metric_version=metric_ver,
            )

        # 5. If channel filter requested, verify early via tool gate if unauthorized
        if channel is not None and not scope.is_channel_allowed(channel):
            s_ch_den = _invoke(
                "query_metric",
                {"metric": resolved_metric_id, "interval": cur_iv, "channel": channel},
                "Validate channel filter against trusted access scope.",
            )
            if s_ch_den.final_result.status == "denied":
                limitations.append("Requested data slice is outside current authorization scope.")
                return _make_result(
                    execution_status="completed",
                    answer_outcome="refused",
                    summary="Request refused: requested channel slice is outside current authorization scope.",
                    reason_code="policy_denied_channel",
                    metric_version=metric_ver,
                )

        # 6. Single-period query path (no previous_interval)
        if prev_iv is None:
            s_comp = _invoke(
                "check_data_completeness",
                {"interval": cur_iv},
                "Check partition coverage and data quality anomalies for requested period.",
            )
            if s_comp.final_result.status in ("timeout", "query_cancelled"):
                return _make_result(
                    execution_status="cancelled" if s_comp.final_result.status == "query_cancelled" else "timeout",
                    answer_outcome="partial" if claims else None,
                    summary="Execution interrupted during data completeness check.",
                    reason_code=s_comp.final_result.status,
                    metric_version=metric_ver,
                )
            comp_cov = s_comp.final_result.data.get("coverage", "incomplete")
            missing_dates = s_comp.final_result.data.get("missing_dates", [])
            anomalies = s_comp.final_result.data.get("data_quality_anomalies", [])

            s_q = _invoke(
                "query_metric",
                {
                    "metric": resolved_metric_id,
                    "interval": cur_iv,
                    "channel": channel,
                    "region": plan.region,
                    "category": plan.category,
                },
                "Query governed single-period metric using order-level pre-aggregated refunds.",
            )
            if s_q.final_result.status in ("timeout", "query_cancelled"):
                return _make_result(
                    execution_status="cancelled" if s_q.final_result.status == "query_cancelled" else "timeout",
                    answer_outcome="partial" if claims else None,
                    summary="Execution interrupted during metric query.",
                    reason_code=s_q.final_result.status,
                    metric_version=metric_ver,
                )
            if s_q.final_result.status == "denied":
                limitations.append("Access denied for requested metric query.")
                return _make_result(
                    execution_status="completed",
                    answer_outcome="refused",
                    summary="Request refused under current authorization scope.",
                    reason_code="policy_denied",
                    metric_version=metric_ver,
                )

            ev_q = s_q.final_result.evidence[0]
            ev_id = ev_q["evidence_id"]
            primary_key = {
                "cohort_net_sales@1": "net_cents",
                "cashflow_net_sales@1": "net_cents",
                "paid_sales@1": "paid_cents",
                "refund_amount@1": "refund_cents",
                "refund_rate@1": "refund_rate",
            }.get(resolved_metric_id, "net_cents")
            primary_val = ev_q["values"][primary_key]
            claims.append(
                {
                    "kind": "observed",
                    "value_key": primary_key,
                    "evidence_id": ev_id,
                    "value": primary_val,
                    "currency": ev_q["currency"],
                }
            )
            if primary_key == "net_cents":
                claims.append(
                    {
                        "kind": "observed",
                        "value_key": "paid_cents",
                        "evidence_id": ev_id,
                        "value": ev_q["values"]["paid_cents"],
                        "currency": ev_q["currency"],
                    }
                )
                claims.append(
                    {
                        "kind": "observed",
                        "value_key": "refund_cents",
                        "evidence_id": ev_id,
                        "value": ev_q["values"]["refund_cents"],
                        "currency": ev_q["currency"],
                    }
                )

            if comp_cov != "complete" or anomalies:
                if missing_dates:
                    limitations.append(
                        f"Incomplete partition coverage in [{cur_iv.start_date_str}, {cur_iv.end_date_exclusive_str}); "
                        f"missing dates ({len(missing_dates)}): {', '.join(missing_dates[:5])}."
                    )
                if anomalies:
                    limitations.append(f"Data quality anomalies detected: {', '.join(anomalies)}.")
                return _make_result(
                    execution_status="completed",
                    answer_outcome="partial",
                    summary=(
                        f"Partial result for {resolved_metric_id} in [{cur_iv.start_date_str}, {cur_iv.end_date_exclusive_str}): "
                        f"observed {primary_key}={primary_val} ({ev_q['currency'] or 'ratio'}), but data coverage is incomplete."
                    ),
                    reason_code="incomplete_coverage",
                    metric_version=metric_ver,
                )

            return _make_result(
                execution_status="completed",
                answer_outcome="answered",
                summary=(
                    f"Verified {resolved_metric_id} in [{cur_iv.start_date_str}, {cur_iv.end_date_exclusive_str}): "
                    f"{primary_key}={primary_val} ({ev_q['currency'] or 'ratio'})."
                ),
                reason_code="ok",
                metric_version=metric_ver,
            )

        # 7. Two-period comparison & driver attribution path (observation-driven branching!)
        s_cur_comp = _invoke(
            "check_data_completeness",
            {"interval": cur_iv},
            "Verify partition coverage for current period before causal attribution.",
        )
        if s_cur_comp.final_result.status in ("timeout", "query_cancelled"):
            return _make_result(
                execution_status="cancelled" if s_cur_comp.final_result.status == "query_cancelled" else "timeout",
                answer_outcome="partial" if claims else None,
                summary="Execution interrupted during current-period completeness check.",
                reason_code=s_cur_comp.final_result.status,
                metric_version=metric_ver,
            )
        cur_cov = s_cur_comp.final_result.data["coverage"]
        cur_missing = s_cur_comp.final_result.data["missing_dates"]
        cur_anom = s_cur_comp.final_result.data["data_quality_anomalies"]

        # Observation Branch 1: Missing partitions or DQ anomaly in current period -> HALT attribution!
        if cur_cov != "complete" or cur_anom:
            ev_comp = s_cur_comp.final_result.evidence[0]
            claims.append(
                {
                    "kind": "observed",
                    "value_key": "missing_day_count",
                    "evidence_id": ev_comp["evidence_id"],
                    "value": len(cur_missing),
                    "currency": None,
                }
            )
            limitations.append(
                f"Causal attribution halted: current period [{cur_iv.start_date_str}, {cur_iv.end_date_exclusive_str}) "
                f"has incomplete partitions ({len(cur_missing)} missing dates: {cur_missing[0]}..{cur_missing[-1]}). "
                "Missing partitions are never zero-filled."
                if cur_missing
                else f"Causal attribution halted due to data quality anomalies: {', '.join(cur_anom)}."
            )
            return _make_result(
                execution_status="completed",
                answer_outcome="partial",
                summary=(
                    f"Attribution suspended: current period [{cur_iv.start_date_str}, {cur_iv.end_date_exclusive_str}) "
                    f"is missing {len(cur_missing)} partition day(s); cannot confirm channel or refund driver."
                ),
                reason_code="missing_partition_halted_attribution",
                metric_version=metric_ver,
            )

        s_prev_comp = _invoke(
            "check_data_completeness",
            {"interval": prev_iv},
            "Verify partition coverage for baseline period before causal attribution.",
        )
        prev_cov = s_prev_comp.final_result.data.get("coverage", "incomplete")
        prev_missing = s_prev_comp.final_result.data.get("missing_dates", [])
        if prev_cov != "complete":
            ev_pcomp = s_prev_comp.final_result.evidence[0]
            claims.append(
                {
                    "kind": "observed",
                    "value_key": "missing_day_count",
                    "evidence_id": ev_pcomp["evidence_id"],
                    "value": len(prev_missing),
                    "currency": None,
                }
            )
            limitations.append(
                f"Causal attribution halted: baseline period [{prev_iv.start_date_str}, {prev_iv.end_date_exclusive_str}) "
                f"has {len(prev_missing)} missing partition day(s)."
            )
            return _make_result(
                execution_status="completed",
                answer_outcome="partial",
                summary=(
                    f"Attribution suspended: baseline period [{prev_iv.start_date_str}, {prev_iv.end_date_exclusive_str}) "
                    f"is missing {len(prev_missing)} partition day(s)."
                ),
                reason_code="missing_partition_halted_attribution",
                metric_version=metric_ver,
            )

        # Both periods complete -> compare_periods
        s_cmp = _invoke(
            "compare_periods",
            {
                "metric": resolved_metric_id,
                "current_interval": cur_iv,
                "previous_interval": prev_iv,
                "channel": channel,
                "region": plan.region,
                "category": plan.category,
            },
            "Compare current vs baseline periods to decompose net delta into paid delta and refund delta.",
        )
        if s_cmp.final_result.status != "ok":
            exec_st: Literal["failed", "cancelled", "timeout"] = (
                "cancelled"
                if s_cmp.final_result.status == "query_cancelled"
                else "timeout"
                if s_cmp.final_result.status == "timeout"
                else "failed"
            )
            return _make_result(
                execution_status=exec_st,
                answer_outcome="partial" if claims else None,
                summary=f"Period comparison did not complete (status={s_cmp.final_result.status}).",
                reason_code=s_cmp.final_result.status,
                metric_version=metric_ver,
            )

        ev_cmp = s_cmp.final_result.evidence[0]
        cmp_vals = ev_cmp["values"]
        delta_net = cmp_vals["delta_net_cents"]
        delta_paid = cmp_vals["delta_paid_cents"]
        delta_refund = cmp_vals["delta_refund_cents"]
        refund_ratio = cmp_vals["refund_explanation_ratio"]

        # Breakdown by channel
        s_bd = _invoke(
            "breakdown_by_dimension",
            {
                "metric": resolved_metric_id,
                "dimension": "channel",
                "current_interval": cur_iv,
                "previous_interval": prev_iv,
                "channel": channel,
            },
            "Break down period-over-period delta by channel to locate primary contributor.",
        )
        ev_bd = s_bd.final_result.evidence[0]
        top_channel = ev_bd.get("values", {}).get("top_declining_group")

        # Observation-driven Branch 2 vs Branch 3:
        # - If refund increase accounts for >= 50% of net decline -> drill into refund composition!
        # - Else if paid decline drives the drop -> drill into category breakdown of top declining channel!
        refund_sufficient = False
        branch_note = ""
        if delta_net < 0 and delta_refund > 0 and (refund_ratio is not None and refund_ratio >= 0.5):
            refund_sufficient = refund_ratio >= 1.0
            s_ref = _invoke(
                "inspect_refund_composition",
                {
                    "metric": resolved_metric_id,
                    "current_interval": cur_iv,
                    "previous_interval": prev_iv,
                    "channel": top_channel,
                },
                "Observation shows refund surge explains net sales drop; drill into refund reason composition.",
            )
            ev_ref = s_ref.final_result.evidence[0]
            top_reason = ev_ref["values"].get("top_reason")
            branch_note = (
                f"Refund surge (+{delta_refund} cents, explanation ratio={refund_ratio}) "
                f"on channel '{top_channel}' is sufficient to explain the accounting net drop "
                f"({delta_net} cents); top refund reason='{top_reason}'."
            )
            if top_reason is not None:
                claims.append(
                    {
                        "kind": "observed",
                        "value_key": "top_reason",
                        "evidence_id": ev_ref["evidence_id"],
                        "value": top_reason,
                        "currency": None,
                    }
                )
        elif delta_net < 0 and abs(delta_paid) > abs(delta_refund):
            refund_sufficient = False
            s_cat = _invoke(
                "breakdown_by_dimension",
                {
                    "metric": resolved_metric_id,
                    "dimension": "category",
                    "current_interval": cur_iv,
                    "previous_interval": prev_iv,
                    "channel": top_channel,
                },
                "Observation shows paid sales decline (not refunds) drives drop; drill into category breakdown.",
            )
            ev_cat = s_cat.final_result.evidence[0]
            top_cat = ev_cat["values"].get("top_declining_group")
            branch_note = (
                f"Paid sales decline ({delta_paid} cents) in channel '{top_channel}' (top declining category='{top_cat}') "
                f"drives the net drop ({delta_net} cents); refund delta (+{delta_refund} cents, ratio={refund_ratio}) "
                "is NOT sufficient to explain the drop."
            )
            if top_cat is not None:
                claims.append(
                    {
                        "kind": "observed",
                        "value_key": "top_declining_group",
                        "evidence_id": ev_cat["evidence_id"],
                        "value": top_cat,
                        "currency": None,
                    }
                )
        else:
            branch_note = (
                f"Observed net delta={delta_net} cents (paid delta={delta_paid}, refund delta={delta_refund})."
            )

        # Final deterministic reconciliation check
        s_rec = _invoke(
            "reconcile_totals",
            {
                "metric": resolved_metric_id,
                "dimension": "channel",
                "current_interval": cur_iv,
                "previous_interval": prev_iv,
            },
            "Reconcile channel delta sum against total delta and verify accounting conservation.",
        )
        ev_rec = s_rec.final_result.evidence[0]
        if not ev_rec["values"]["reconciled"]:
            limitations.append("Totals reconciliation check failed; treat breakdown with caution.")

        # Emit typed grounded claims directly from evidence
        claims.insert(
            0,
            {
                "kind": "observed",
                "value_key": "current_net_cents",
                "evidence_id": ev_cmp["evidence_id"],
                "value": cmp_vals["current_net_cents"],
                "currency": "CNY",
            },
        )
        claims.insert(
            1,
            {
                "kind": "observed",
                "value_key": "previous_net_cents",
                "evidence_id": ev_cmp["evidence_id"],
                "value": cmp_vals["previous_net_cents"],
                "currency": "CNY",
            },
        )
        claims.insert(
            2,
            {
                "kind": "derived",
                "value_key": "delta_net_cents",
                "evidence_id": ev_cmp["evidence_id"],
                "value": delta_net,
                "currency": "CNY",
            },
        )
        claims.insert(
            3,
            {
                "kind": "derived",
                "value_key": "delta_paid_cents",
                "evidence_id": ev_cmp["evidence_id"],
                "value": delta_paid,
                "currency": "CNY",
            },
        )
        claims.insert(
            4,
            {
                "kind": "derived",
                "value_key": "delta_refund_cents",
                "evidence_id": ev_cmp["evidence_id"],
                "value": delta_refund,
                "currency": "CNY",
            },
        )
        if refund_ratio is not None:
            claims.append(
                {
                    "kind": "derived",
                    "value_key": "refund_explanation_ratio",
                    "evidence_id": ev_cmp["evidence_id"],
                    "value": refund_ratio,
                    "currency": None,
                }
            )
        if top_channel is not None:
            claims.append(
                {
                    "kind": "observed",
                    "value_key": "top_declining_group",
                    "evidence_id": ev_bd["evidence_id"],
                    "value": top_channel,
                    "currency": None,
                }
            )
        claims.append(
            {
                "kind": "observed",
                "value_key": "reconciled",
                "evidence_id": ev_rec["evidence_id"],
                "value": ev_rec["values"]["reconciled"],
                "currency": None,
            }
        )

        # Always note cohort maturity & accounting-vs-business-causality boundary
        limitations.append(
            "Cohort comparison shares a fixed snapshot as_of cutoff; late cross-month refunds may still mature for the newer month."
        )
        limitations.append(
            "Decomposition (delta_net = delta_paid - delta_refund) is an exact accounting identity; operational root causes remain hypotheses requiring external validation."
        )
        if cmp_vals["zero_baseline"]:
            limitations.append("Baseline period net sales is zero; percentage change is reported as null.")

        summary = (
            f"Channel '{top_channel}' contributed the largest net sales decline in "
            f"[{cur_iv.start_date_str}, {cur_iv.end_date_exclusive_str}) vs [{prev_iv.start_date_str}, {prev_iv.end_date_exclusive_str}). "
            f"{branch_note} Refund sufficient={refund_sufficient}."
        )
        return _make_result(
            execution_status="completed",
            answer_outcome="answered",
            summary=summary,
            reason_code="ok",
            metric_version=metric_ver,
        )

    def _run_scripted(
        self,
        plan: RunPlanInput,
        invoke_fn: Any,
        make_result_fn: Any,
        claims: list[dict[str, Any]],
        limitations: list[str],
    ) -> InternalRunResult:
        """Execute an explicit scripted sequence of governed tool calls (e.g. alternative trajectories)."""
        last_evidence: dict[str, Any] | None = None
        denied_any = False
        incomplete_any = False

        for raw_step in plan.scripted_steps or []:
            tool_name = str(raw_step["tool"])
            args = dict(raw_step.get("args") or {})
            if "from" in args and "to" in args:
                iv = HalfOpenInterval(
                    start=f"{args.pop('from')}T00:00:00+08:00",
                    end=f"{args.pop('to')}T00:00:00+08:00",
                )
                if tool_name in ("breakdown_by_dimension", "inspect_refund_composition", "reconcile_totals"):
                    args["current_interval"] = iv
                else:
                    args["interval"] = iv
            if "current_from" in args and "current_to" in args:
                args["current_interval"] = HalfOpenInterval(
                    start=f"{args.pop('current_from')}T00:00:00+08:00",
                    end=f"{args.pop('current_to')}T00:00:00+08:00",
                )
            if "previous_from" in args and "previous_to" in args:
                args["previous_interval"] = HalfOpenInterval(
                    start=f"{args.pop('previous_from')}T00:00:00+08:00",
                    end=f"{args.pop('previous_to')}T00:00:00+08:00",
                )

            rec = invoke_fn(tool_name, args, f"Scripted fixture invocation of {tool_name}.")
            res = rec.final_result
            if res.status == "denied":
                denied_any = True
            if res.status in ("timeout", "query_cancelled"):
                return make_result_fn(
                    execution_status="cancelled" if res.status == "query_cancelled" else "timeout",
                    answer_outcome="partial" if claims else None,
                    summary=f"Scripted run interrupted on {tool_name}.",
                    reason_code=res.status,
                )
            if res.evidence:
                ev = res.evidence[0]
                if ev.get("coverage") == "incomplete":
                    incomplete_any = True
                if "net_cents" in (ev.get("values") or {}) or "delta_net_cents" in (ev.get("values") or {}):
                    last_evidence = ev

        if denied_any and last_evidence is None:
            limitations.append("Scripted tool call denied under current authorization scope.")
            return make_result_fn(
                execution_status="completed",
                answer_outcome="refused",
                summary="Scripted request refused under current authorization scope.",
                reason_code="policy_denied",
            )

        if last_evidence is not None:
            vals = last_evidence["values"]
            ev_id = last_evidence["evidence_id"]
            if "net_cents" in vals:
                claims.append(
                    {
                        "kind": "observed",
                        "value_key": "net_cents",
                        "evidence_id": ev_id,
                        "value": vals["net_cents"],
                        "currency": last_evidence.get("currency"),
                    }
                )
            elif "delta_net_cents" in vals:
                claims.append(
                    {
                        "kind": "derived",
                        "value_key": "delta_net_cents",
                        "evidence_id": ev_id,
                        "value": vals["delta_net_cents"],
                        "currency": last_evidence.get("currency"),
                    }
                )

        outcome: Literal["answered", "partial"] = "partial" if incomplete_any else "answered"
        if incomplete_any:
            limitations.append("Incomplete data coverage observed during scripted run.")
        return make_result_fn(
            execution_status="completed",
            answer_outcome=outcome,
            summary="Scripted fixture run completed with verified tool evidence.",
            reason_code="incomplete_coverage" if incomplete_any else "ok",
        )
