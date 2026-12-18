"""Governed analytics tool suite for Data Agent M1.

All tools enforce AccessScope, BudgetTracker, allowed dimensions, half-open intervals,
strict integer-cent arithmetic, and structured allowlisted Evidence outputs.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
import threading
import time
from typing import Any

from data_agent.access import AccessScope, BudgetExceededError, BudgetTracker
from data_agent.metrics import (
    AmbiguousMetricError,
    FORBIDDEN_DIMENSIONS,
    MetricDefinition,
    MetricRegistry,
    MetricResolutionError,
)
from data_agent.sqlite_engine import QueryExecutionError, QueryInterruptedError, ReadOnlySQLiteEngine
from data_agent.time_money import HalfOpenInterval

TOOL_VERSION = "1"
_DEFAULT_COMPLETENESS_TABLES: tuple[str, ...] = ("orders", "payment_events", "refunds")


@dataclass
class ToolInvocationResult:
    """Structured outcome of a single governed tool invocation."""

    tool: str
    tool_version: str
    status: str  # ok | denied | invalid_args | timeout | query_cancelled | budget_exceeded | error
    executed: bool
    elapsed_ms: int
    sanitized_args: dict[str, Any]
    evidence: list[dict[str, Any]] = field(default_factory=list)
    error: dict[str, Any] | None = None
    data: dict[str, Any] = field(default_factory=dict)


def _check_interval_span(interval: HalfOpenInterval, max_months: int) -> None:
    span_days = (interval.end - interval.start).days
    # Conservative 31 days per month upper bound
    if span_days > max_months * 31:
        raise ValueError(f"Requested interval spans {span_days} days, exceeding max {max_months} months")


def _safe_pct_change(current: int, previous: int) -> tuple[float | None, bool]:
    if previous == 0:
        return None, True
    return round((current - previous) / previous, 6), False


def _direction(delta: int) -> str:
    if delta > 0:
        return "increase"
    if delta < 0:
        return "decrease"
    return "flat"


class GovernedToolbox:
    """Executes governed tools against a read-only SQLite snapshot under scope & budget controls."""

    def __init__(
        self,
        engine: ReadOnlySQLiteEngine,
        scope: AccessScope,
        budget: BudgetTracker,
        *,
        registry: MetricRegistry | None = None,
        as_of: str | None = None,
    ) -> None:
        self.engine = engine
        self.scope = scope
        self.budget = budget
        self.registry = registry or MetricRegistry()
        self.as_of = as_of or engine.default_as_of
        self._ev_counter = 0
        self._completeness_cache: dict[
            tuple[str, str, tuple[str, ...], str],
            tuple[dict[str, Any], str],
        ] = {}

    def _get_completeness(
        self,
        interval: HalfOpenInterval,
        *,
        tables: tuple[str, ...] = _DEFAULT_COMPLETENESS_TABLES,
        timeout_ms: int,
        cancel_event: threading.Event | None = None,
    ) -> tuple[dict[str, Any], str]:
        normalized_tables = tuple(tables)
        cache_key = (interval.start_iso, interval.end_iso, normalized_tables, self.as_of)
        cached = self._completeness_cache.get(cache_key)
        if cached is not None:
            cached_result, cached_fingerprint = cached
            return copy.deepcopy(cached_result), cached_fingerprint
        result, fingerprint = self.engine.check_data_completeness(
            interval,
            tables=normalized_tables,
            as_of=self.as_of,
            timeout_ms=timeout_ms,
            cancel_event=cancel_event,
        )
        self._completeness_cache[cache_key] = (copy.deepcopy(result), fingerprint)
        return result, fingerprint

    def _next_evidence_id(self) -> str:
        self._ev_counter += 1
        return f"ev{self._ev_counter:02d}"

    def _validate_metric_and_access(
        self,
        metric: str,
        *,
        channel: str | None = None,
        dimension: str | None = None,
        allow_default_for_ambiguous: bool = False,
    ) -> tuple[MetricDefinition | None, ToolInvocationResult | None]:
        try:
            definition = self.registry.resolve(
                metric, allow_default_for_ambiguous=allow_default_for_ambiguous
            )
        except AmbiguousMetricError as exc:
            return None, ToolInvocationResult(
                tool="",
                tool_version=TOOL_VERSION,
                status="invalid_args",
                executed=False,
                elapsed_ms=0,
                sanitized_args={"metric": metric},
                error={
                    "code": "ambiguous_metric",
                    "message": str(exc),
                    "candidates": list(exc.candidates),
                    "retryable": True,
                },
            )
        except MetricResolutionError as exc:
            return None, ToolInvocationResult(
                tool="",
                tool_version=TOOL_VERSION,
                status="invalid_args",
                executed=False,
                elapsed_ms=0,
                sanitized_args={"metric": metric},
                error={"code": "unknown_metric", "message": str(exc), "retryable": True},
            )

        # Scope / metric access check (fail closed BEFORE touching SQLite; generic message)
        if not self.scope.is_metric_allowed(definition.metric_id) or not self.scope.has_scopes(
            definition.required_scopes
        ):
            return None, ToolInvocationResult(
                tool="",
                tool_version=TOOL_VERSION,
                status="denied",
                executed=False,
                elapsed_ms=0,
                sanitized_args={"metric": definition.metric_id, "scope_ref": self.scope.scope_ref},
                error={
                    "code": "permission_denied",
                    "message": "Access denied for requested metric under current authorization scope.",
                    "retryable": False,
                },
            )

        if channel is not None and not self.scope.is_channel_allowed(channel):
            return None, ToolInvocationResult(
                tool="",
                tool_version=TOOL_VERSION,
                status="denied",
                executed=False,
                elapsed_ms=0,
                sanitized_args={
                    "metric": definition.metric_id,
                    "scope_ref": self.scope.scope_ref,
                },
                error={
                    "code": "permission_denied",
                    "message": "Access denied for requested data filter under current authorization scope.",
                    "retryable": False,
                },
            )

        if dimension is not None:
            dim_lower = dimension.strip().lower()
            if dim_lower in FORBIDDEN_DIMENSIONS or not self.scope.is_dimension_allowed(dim_lower):
                return None, ToolInvocationResult(
                    tool="",
                    tool_version=TOOL_VERSION,
                    status="denied",
                    executed=False,
                    elapsed_ms=0,
                    sanitized_args={
                        "metric": definition.metric_id,
                        "dimension": dim_lower,
                        "scope_ref": self.scope.scope_ref,
                    },
                    error={
                        "code": "permission_denied",
                        "message": "Requested dimension is not permitted under current policy.",
                        "retryable": False,
                    },
                )
            try:
                self.registry.validate_dimension(definition.metric_id, dim_lower)
            except (PermissionError, ValueError) as exc:
                return None, ToolInvocationResult(
                    tool="",
                    tool_version=TOOL_VERSION,
                    status="denied" if isinstance(exc, PermissionError) else "invalid_args",
                    executed=False,
                    elapsed_ms=0,
                    sanitized_args={"metric": definition.metric_id, "dimension": dim_lower},
                    error={
                        "code": "permission_denied" if isinstance(exc, PermissionError) else "invalid_dimension",
                        "message": str(exc),
                        "retryable": False,
                    },
                )

        return definition, None

    def _reserve_budget(
        self, tool_name: str, sanitized_args: dict[str, Any], *, is_retry: bool = False
    ) -> ToolInvocationResult | None:
        try:
            self.budget.reserve_tool_attempt(is_retry=is_retry)
            return None
        except BudgetExceededError as exc:
            return ToolInvocationResult(
                tool=tool_name,
                tool_version=TOOL_VERSION,
                status="budget_exceeded",
                executed=False,
                elapsed_ms=0,
                sanitized_args=sanitized_args,
                error={"code": "budget_exceeded", "message": str(exc), "retryable": False},
            )

    def inspect_metric_definition(
        self,
        metric: str,
        *,
        is_retry: bool = False,
    ) -> ToolInvocationResult:
        """Return governed metric definition metadata (no raw data query)."""
        t0 = time.monotonic()
        sanitized_args = {"metric": metric, "scope_ref": self.scope.scope_ref}
        budget_err = self._reserve_budget("inspect_metric_definition", sanitized_args, is_retry=is_retry)
        if budget_err:
            return budget_err

        if "analytics:meta:read" not in self.scope.granted_scopes:
            return ToolInvocationResult(
                tool="inspect_metric_definition",
                tool_version=TOOL_VERSION,
                status="denied",
                executed=False,
                elapsed_ms=int((time.monotonic() - t0) * 1000),
                sanitized_args=sanitized_args,
                error={
                    "code": "permission_denied",
                    "message": "Metadata read permission denied.",
                    "retryable": False,
                },
            )

        definition, err = self._validate_metric_and_access(metric)
        if err is not None:
            err.tool = "inspect_metric_definition"
            err.elapsed_ms = int((time.monotonic() - t0) * 1000)
            return err
        assert definition is not None

        ev_id = self._next_evidence_id()
        values = {
            "metric_id": definition.metric_id,
            "display_name": definition.display_name,
            "version": definition.version,
            "time_basis": definition.time_basis,
            "unit": definition.unit,
            "currency": definition.currency,
            "allowed_dimensions": [
                d for d in definition.allowed_dimensions if self.scope.is_dimension_allowed(d)
            ],
            "aggregation_rule": definition.aggregation_rule,
            "missing_partition_policy": definition.missing_partition_policy,
            "zero_baseline_policy": definition.zero_baseline_policy,
        }
        evidence = [
            {
                "evidence_id": ev_id,
                "metric": definition.metric_id,
                "metric_version": str(definition.version),
                "scope_ref": self.scope.scope_ref,
                "snapshot_id": self.engine.snapshot_id,
                "snapshot_sha256": self.engine.snapshot_sha256,
                "coverage": "complete",
                "truncated": False,
                "row_count": 1,
                "values": values,
                "currency": definition.currency,
            }
        ]
        return ToolInvocationResult(
            tool="inspect_metric_definition",
            tool_version=TOOL_VERSION,
            status="ok",
            executed=True,
            elapsed_ms=int((time.monotonic() - t0) * 1000),
            sanitized_args={"metric": definition.metric_id, "scope_ref": self.scope.scope_ref},
            evidence=evidence,
            data=values,
        )

    def check_data_completeness(
        self,
        interval: HalfOpenInterval,
        *,
        tables: tuple[str, ...] = ("orders", "payment_events", "refunds"),
        timeout_ms: int | None = None,
        cancel_event: threading.Event | None = None,
        is_retry: bool = False,
    ) -> ToolInvocationResult:
        """Check partition completeness & data quality anomalies over [start, end)."""
        t0 = time.monotonic()
        sanitized_args = {
            "from": interval.start_date_str,
            "to": interval.end_date_exclusive_str,
            "timezone": "Asia/Shanghai",
            "tables": list(tables),
            "scope_ref": self.scope.scope_ref,
        }
        budget_err = self._reserve_budget("check_data_completeness", sanitized_args, is_retry=is_retry)
        if budget_err:
            return budget_err

        if "analytics:meta:read" not in self.scope.granted_scopes:
            return ToolInvocationResult(
                tool="check_data_completeness",
                tool_version=TOOL_VERSION,
                status="denied",
                executed=False,
                elapsed_ms=int((time.monotonic() - t0) * 1000),
                sanitized_args=sanitized_args,
                error={
                    "code": "permission_denied",
                    "message": "Data completeness read permission denied.",
                    "retryable": False,
                },
            )

        try:
            _check_interval_span(interval, self.scope.max_span_months)
            result, fingerprint = self._get_completeness(
                interval,
                tables=tables,
                timeout_ms=timeout_ms or self.budget.policy.query_timeout_ms,
                cancel_event=cancel_event,
            )
        except ValueError as exc:
            return ToolInvocationResult(
                tool="check_data_completeness",
                tool_version=TOOL_VERSION,
                status="invalid_args",
                executed=False,
                elapsed_ms=int((time.monotonic() - t0) * 1000),
                sanitized_args=sanitized_args,
                error={"code": "invalid_interval", "message": str(exc), "retryable": True},
            )
        except QueryInterruptedError as exc:
            return ToolInvocationResult(
                tool="check_data_completeness",
                tool_version=TOOL_VERSION,
                status=exc.code,
                executed=True,
                elapsed_ms=int((time.monotonic() - t0) * 1000),
                sanitized_args=sanitized_args,
                error={"code": exc.code, "message": str(exc), "retryable": True},
            )
        except QueryExecutionError as exc:
            return ToolInvocationResult(
                tool="check_data_completeness",
                tool_version=TOOL_VERSION,
                status="error",
                executed=True,
                elapsed_ms=int((time.monotonic() - t0) * 1000),
                sanitized_args=sanitized_args,
                error={"code": exc.code, "message": str(exc), "retryable": exc.retryable},
            )

        ev_id = self._next_evidence_id()
        evidence = [
            {
                "evidence_id": ev_id,
                "metric": "data_completeness",
                "metric_version": "1",
                "from": interval.start_date_str,
                "to": interval.end_date_exclusive_str,
                "timezone": "Asia/Shanghai",
                "as_of": self.as_of,
                "scope_ref": self.scope.scope_ref,
                "snapshot_id": self.engine.snapshot_id,
                "snapshot_sha256": self.engine.snapshot_sha256,
                "query_fingerprint": fingerprint,
                "coverage": result["coverage"],
                "truncated": False,
                "row_count": result["expected_partitions"],
                "values": {
                    "coverage": result["coverage"],
                    "expected_days": result["expected_days"],
                    "missing_day_count": len(result["missing_dates"]),
                    "missing_dates": result["missing_dates"],
                    "partial_dates": result["partial_dates"],
                    "data_quality_anomalies": result["data_quality_anomalies"],
                },
                "currency": None,
            }
        ]
        return ToolInvocationResult(
            tool="check_data_completeness",
            tool_version=TOOL_VERSION,
            status="ok",
            executed=True,
            elapsed_ms=int((time.monotonic() - t0) * 1000),
            sanitized_args=sanitized_args,
            evidence=evidence,
            data=result,
        )

    def query_metric(
        self,
        metric: str,
        interval: HalfOpenInterval,
        *,
        channel: str | None = None,
        region: str | None = None,
        category: str | None = None,
        timeout_ms: int | None = None,
        cancel_event: threading.Event | None = None,
        is_retry: bool = False,
    ) -> ToolInvocationResult:
        """Query a governed metric over a single half-open interval [start, end)."""
        t0 = time.monotonic()
        sanitized_args: dict[str, Any] = {
            "metric": metric,
            "from": interval.start_date_str,
            "to": interval.end_date_exclusive_str,
            "timezone": "Asia/Shanghai",
            "scope_ref": self.scope.scope_ref,
        }
        if channel is not None and self.scope.is_channel_allowed(channel):
            sanitized_args["channel"] = channel
        if region is not None:
            sanitized_args["region"] = region
        if category is not None:
            sanitized_args["category"] = category

        budget_err = self._reserve_budget("query_metric", sanitized_args, is_retry=is_retry)
        if budget_err:
            return budget_err

        definition, err = self._validate_metric_and_access(metric, channel=channel)
        if err is not None:
            err.tool = "query_metric"
            err.elapsed_ms = int((time.monotonic() - t0) * 1000)
            return err
        assert definition is not None
        sanitized_args["metric"] = definition.metric_id

        try:
            _check_interval_span(interval, self.scope.max_span_months)
            effective_timeout = timeout_ms or self.budget.policy.query_timeout_ms
            comp, _ = self._get_completeness(
                interval, timeout_ms=effective_timeout, cancel_event=cancel_event
            )
            totals, fingerprint = self.engine.query_period_totals(
                time_basis=definition.time_basis,
                interval=interval,
                allowed_channels=self.scope.allowed_channels,
                channel=channel,
                region=region,
                category=category,
                as_of=self.as_of,
                timeout_ms=effective_timeout,
                cancel_event=cancel_event,
            )
        except ValueError as exc:
            return ToolInvocationResult(
                tool="query_metric",
                tool_version=TOOL_VERSION,
                status="invalid_args",
                executed=False,
                elapsed_ms=int((time.monotonic() - t0) * 1000),
                sanitized_args=sanitized_args,
                error={"code": "invalid_interval", "message": str(exc), "retryable": True},
            )
        except QueryInterruptedError as exc:
            return ToolInvocationResult(
                tool="query_metric",
                tool_version=TOOL_VERSION,
                status=exc.code,
                executed=True,
                elapsed_ms=int((time.monotonic() - t0) * 1000),
                sanitized_args=sanitized_args,
                error={"code": exc.code, "message": str(exc), "retryable": True},
            )
        except QueryExecutionError as exc:
            return ToolInvocationResult(
                tool="query_metric",
                tool_version=TOOL_VERSION,
                status="error",
                executed=True,
                elapsed_ms=int((time.monotonic() - t0) * 1000),
                sanitized_args=sanitized_args,
                error={"code": exc.code, "message": str(exc), "retryable": exc.retryable},
            )

        ev_id = self._next_evidence_id()
        values = {
            "paid_cents": totals["paid_cents"],
            "refund_cents": totals["refund_cents"],
            "net_cents": totals["net_cents"],
            "order_count": totals["order_count"],
            "refund_count": totals["refund_count"],
            "refund_rate": totals["refund_rate"],
            "missing_dates": comp["missing_dates"],
            "data_quality_anomalies": comp["data_quality_anomalies"],
        }
        evidence = [
            {
                "evidence_id": ev_id,
                "metric": definition.metric_id,
                "metric_version": str(definition.version),
                "from": interval.start_date_str,
                "to": interval.end_date_exclusive_str,
                "timezone": "Asia/Shanghai",
                "as_of": self.as_of,
                "scope_ref": self.scope.scope_ref,
                "snapshot_id": self.engine.snapshot_id,
                "snapshot_sha256": self.engine.snapshot_sha256,
                "query_fingerprint": fingerprint,
                "coverage": comp["coverage"],
                "truncated": False,
                "row_count": 1,
                "values": values,
                "currency": definition.currency,
            }
        ]
        return ToolInvocationResult(
            tool="query_metric",
            tool_version=TOOL_VERSION,
            status="ok",
            executed=True,
            elapsed_ms=int((time.monotonic() - t0) * 1000),
            sanitized_args=sanitized_args,
            evidence=evidence,
            data={"coverage": comp["coverage"], **values},
        )

    def compare_periods(
        self,
        metric: str,
        current_interval: HalfOpenInterval,
        previous_interval: HalfOpenInterval,
        *,
        channel: str | None = None,
        region: str | None = None,
        category: str | None = None,
        timeout_ms: int | None = None,
        cancel_event: threading.Event | None = None,
        is_retry: bool = False,
    ) -> ToolInvocationResult:
        """Compare a governed metric across two half-open intervals with exact accounting decomposition."""
        t0 = time.monotonic()
        sanitized_args: dict[str, Any] = {
            "metric": metric,
            "current_from": current_interval.start_date_str,
            "current_to": current_interval.end_date_exclusive_str,
            "previous_from": previous_interval.start_date_str,
            "previous_to": previous_interval.end_date_exclusive_str,
            "timezone": "Asia/Shanghai",
            "scope_ref": self.scope.scope_ref,
        }
        if channel is not None and self.scope.is_channel_allowed(channel):
            sanitized_args["channel"] = channel
        if region is not None:
            sanitized_args["region"] = region
        if category is not None:
            sanitized_args["category"] = category

        budget_err = self._reserve_budget("compare_periods", sanitized_args, is_retry=is_retry)
        if budget_err:
            return budget_err

        definition, err = self._validate_metric_and_access(metric, channel=channel)
        if err is not None:
            err.tool = "compare_periods"
            err.elapsed_ms = int((time.monotonic() - t0) * 1000)
            return err
        assert definition is not None
        sanitized_args["metric"] = definition.metric_id

        try:
            _check_interval_span(current_interval, self.scope.max_span_months)
            _check_interval_span(previous_interval, self.scope.max_span_months)
            effective_timeout = timeout_ms or self.budget.policy.query_timeout_ms
            cur_comp, _ = self._get_completeness(
                current_interval, timeout_ms=effective_timeout, cancel_event=cancel_event
            )
            prev_comp, _ = self._get_completeness(
                previous_interval, timeout_ms=effective_timeout, cancel_event=cancel_event
            )
            cur_totals, cur_fp = self.engine.query_period_totals(
                time_basis=definition.time_basis,
                interval=current_interval,
                allowed_channels=self.scope.allowed_channels,
                channel=channel,
                region=region,
                category=category,
                as_of=self.as_of,
                timeout_ms=effective_timeout,
                cancel_event=cancel_event,
            )
            prev_totals, prev_fp = self.engine.query_period_totals(
                time_basis=definition.time_basis,
                interval=previous_interval,
                allowed_channels=self.scope.allowed_channels,
                channel=channel,
                region=region,
                category=category,
                as_of=self.as_of,
                timeout_ms=effective_timeout,
                cancel_event=cancel_event,
            )
        except ValueError as exc:
            return ToolInvocationResult(
                tool="compare_periods",
                tool_version=TOOL_VERSION,
                status="invalid_args",
                executed=False,
                elapsed_ms=int((time.monotonic() - t0) * 1000),
                sanitized_args=sanitized_args,
                error={"code": "invalid_interval", "message": str(exc), "retryable": True},
            )
        except QueryInterruptedError as exc:
            return ToolInvocationResult(
                tool="compare_periods",
                tool_version=TOOL_VERSION,
                status=exc.code,
                executed=True,
                elapsed_ms=int((time.monotonic() - t0) * 1000),
                sanitized_args=sanitized_args,
                error={"code": exc.code, "message": str(exc), "retryable": True},
            )
        except QueryExecutionError as exc:
            return ToolInvocationResult(
                tool="compare_periods",
                tool_version=TOOL_VERSION,
                status="error",
                executed=True,
                elapsed_ms=int((time.monotonic() - t0) * 1000),
                sanitized_args=sanitized_args,
                error={"code": exc.code, "message": str(exc), "retryable": exc.retryable},
            )

        delta_paid = cur_totals["paid_cents"] - prev_totals["paid_cents"]
        delta_refund = cur_totals["refund_cents"] - prev_totals["refund_cents"]
        delta_net = cur_totals["net_cents"] - prev_totals["net_cents"]
        assert delta_net == delta_paid - delta_refund, "Accounting identity violated!"

        net_pct, zero_baseline = _safe_pct_change(cur_totals["net_cents"], prev_totals["net_cents"])
        paid_pct, _ = _safe_pct_change(cur_totals["paid_cents"], prev_totals["paid_cents"])
        refund_pct, _ = _safe_pct_change(cur_totals["refund_cents"], prev_totals["refund_cents"])

        coverage = (
            "complete"
            if cur_comp["coverage"] == "complete" and prev_comp["coverage"] == "complete"
            else "incomplete"
        )
        anomalies = sorted(
            set(cur_comp["data_quality_anomalies"]) | set(prev_comp["data_quality_anomalies"])
        )
        refund_explanation_ratio: float | None = None
        if coverage == "complete" and delta_net < 0:
            refund_explanation_ratio = round(delta_refund / (-delta_net), 6)

        ev_id = self._next_evidence_id()
        values = {
            "current_paid_cents": cur_totals["paid_cents"],
            "previous_paid_cents": prev_totals["paid_cents"],
            "delta_paid_cents": delta_paid,
            "paid_pct_change": paid_pct,
            "current_refund_cents": cur_totals["refund_cents"],
            "previous_refund_cents": prev_totals["refund_cents"],
            "delta_refund_cents": delta_refund,
            "refund_pct_change": refund_pct,
            "current_net_cents": cur_totals["net_cents"],
            "previous_net_cents": prev_totals["net_cents"],
            "delta_net_cents": delta_net,
            "net_pct_change": net_pct,
            "zero_baseline": zero_baseline,
            "direction": _direction(delta_net),
            "accounting_identity_ok": delta_net == (delta_paid - delta_refund),
            "refund_explanation_ratio": refund_explanation_ratio,
            "current_missing_dates": cur_comp["missing_dates"],
            "previous_missing_dates": prev_comp["missing_dates"],
            "data_quality_anomalies": anomalies,
        }
        combined_fp = f"{cur_fp[:32]}{prev_fp[:32]}"
        evidence = [
            {
                "evidence_id": ev_id,
                "metric": definition.metric_id,
                "metric_version": str(definition.version),
                "from": current_interval.start_date_str,
                "to": current_interval.end_date_exclusive_str,
                "previous_from": previous_interval.start_date_str,
                "previous_to": previous_interval.end_date_exclusive_str,
                "timezone": "Asia/Shanghai",
                "as_of": self.as_of,
                "scope_ref": self.scope.scope_ref,
                "snapshot_id": self.engine.snapshot_id,
                "snapshot_sha256": self.engine.snapshot_sha256,
                "query_fingerprint": combined_fp,
                "coverage": coverage,
                "truncated": False,
                "row_count": 2,
                "values": values,
                "currency": definition.currency,
            }
        ]
        return ToolInvocationResult(
            tool="compare_periods",
            tool_version=TOOL_VERSION,
            status="ok",
            executed=True,
            elapsed_ms=int((time.monotonic() - t0) * 1000),
            sanitized_args=sanitized_args,
            evidence=evidence,
            data={"coverage": coverage, **values},
        )

    def breakdown_by_dimension(
        self,
        metric: str,
        dimension: str,
        current_interval: HalfOpenInterval,
        *,
        previous_interval: HalfOpenInterval | None = None,
        channel: str | None = None,
        region: str | None = None,
        category: str | None = None,
        timeout_ms: int | None = None,
        cancel_event: threading.Event | None = None,
        is_retry: bool = False,
    ) -> ToolInvocationResult:
        """Break down a governed metric by an allowed dimension (single period or two-period delta)."""
        t0 = time.monotonic()
        dim_lower = dimension.strip().lower()
        sanitized_args: dict[str, Any] = {
            "metric": metric,
            "dimension": dim_lower,
            "from": current_interval.start_date_str,
            "to": current_interval.end_date_exclusive_str,
            "timezone": "Asia/Shanghai",
            "scope_ref": self.scope.scope_ref,
        }
        if previous_interval is not None:
            sanitized_args["previous_from"] = previous_interval.start_date_str
            sanitized_args["previous_to"] = previous_interval.end_date_exclusive_str
        if channel is not None and self.scope.is_channel_allowed(channel):
            sanitized_args["channel"] = channel
        if region is not None:
            sanitized_args["region"] = region
        if category is not None:
            sanitized_args["category"] = category

        budget_err = self._reserve_budget("breakdown_by_dimension", sanitized_args, is_retry=is_retry)
        if budget_err:
            return budget_err

        definition, err = self._validate_metric_and_access(
            metric, channel=channel, dimension=dim_lower
        )
        if err is not None:
            err.tool = "breakdown_by_dimension"
            err.elapsed_ms = int((time.monotonic() - t0) * 1000)
            return err
        assert definition is not None
        sanitized_args["metric"] = definition.metric_id

        try:
            _check_interval_span(current_interval, self.scope.max_span_months)
            if previous_interval is not None:
                _check_interval_span(previous_interval, self.scope.max_span_months)
            effective_timeout = timeout_ms or self.budget.policy.query_timeout_ms
            max_groups = min(self.scope.max_groups, self.budget.policy.max_groups)

            cur_comp, _ = self._get_completeness(
                current_interval, timeout_ms=effective_timeout, cancel_event=cancel_event
            )
            cur_rows, cur_trunc, cur_fp = self.engine.query_dimension_breakdown(
                time_basis=definition.time_basis,
                dimension=dim_lower,
                interval=current_interval,
                allowed_channels=self.scope.allowed_channels,
                channel=channel,
                region=region,
                category=category,
                as_of=self.as_of,
                max_groups=max_groups,
                timeout_ms=effective_timeout,
                cancel_event=cancel_event,
            )

            prev_comp = None
            prev_rows: list[dict[str, Any]] = []
            prev_trunc = False
            prev_fp = ""
            if previous_interval is not None:
                prev_comp, _ = self._get_completeness(
                    previous_interval,
                    timeout_ms=effective_timeout,
                    cancel_event=cancel_event,
                )
                prev_rows, prev_trunc, prev_fp = self.engine.query_dimension_breakdown(
                    time_basis=definition.time_basis,
                    dimension=dim_lower,
                    interval=previous_interval,
                    allowed_channels=self.scope.allowed_channels,
                    channel=channel,
                    region=region,
                    category=category,
                    as_of=self.as_of,
                    max_groups=max_groups,
                    timeout_ms=effective_timeout,
                    cancel_event=cancel_event,
                )
        except ValueError as exc:
            return ToolInvocationResult(
                tool="breakdown_by_dimension",
                tool_version=TOOL_VERSION,
                status="invalid_args",
                executed=False,
                elapsed_ms=int((time.monotonic() - t0) * 1000),
                sanitized_args=sanitized_args,
                error={"code": "invalid_interval", "message": str(exc), "retryable": True},
            )
        except QueryInterruptedError as exc:
            return ToolInvocationResult(
                tool="breakdown_by_dimension",
                tool_version=TOOL_VERSION,
                status=exc.code,
                executed=True,
                elapsed_ms=int((time.monotonic() - t0) * 1000),
                sanitized_args=sanitized_args,
                error={"code": exc.code, "message": str(exc), "retryable": True},
            )
        except QueryExecutionError as exc:
            return ToolInvocationResult(
                tool="breakdown_by_dimension",
                tool_version=TOOL_VERSION,
                status="error",
                executed=True,
                elapsed_ms=int((time.monotonic() - t0) * 1000),
                sanitized_args=sanitized_args,
                error={"code": exc.code, "message": str(exc), "retryable": exc.retryable},
            )

        cur_by_key = {r["group_key"]: r for r in cur_rows}
        prev_by_key = {r["group_key"]: r for r in prev_rows}
        all_keys = sorted(set(cur_by_key) | set(prev_by_key))

        groups: list[dict[str, Any]] = []
        for k in all_keys:
            c = cur_by_key.get(k, {"paid_cents": 0, "refund_cents": 0, "net_cents": 0, "order_count": 0, "refund_count": 0})
            item: dict[str, Any] = {
                "group_key": k,
                "current_paid_cents": c["paid_cents"],
                "current_refund_cents": c["refund_cents"],
                "current_net_cents": c["net_cents"],
                "order_count": c["order_count"],
                "refund_count": c["refund_count"],
                "currency": "CNY",
            }
            if previous_interval is not None:
                p = prev_by_key.get(k, {"paid_cents": 0, "refund_cents": 0, "net_cents": 0})
                d_paid = c["paid_cents"] - p["paid_cents"]
                d_ref = c["refund_cents"] - p["refund_cents"]
                d_net = c["net_cents"] - p["net_cents"]
                pct, zero_base = _safe_pct_change(c["net_cents"], p["net_cents"])
                item.update(
                    {
                        "previous_paid_cents": p["paid_cents"],
                        "previous_refund_cents": p["refund_cents"],
                        "previous_net_cents": p["net_cents"],
                        "delta_paid_cents": d_paid,
                        "delta_refund_cents": d_ref,
                        "delta_net_cents": d_net,
                        "net_pct_change": pct,
                        "zero_baseline": zero_base,
                        "direction": _direction(d_net),
                    }
                )
            groups.append(item)

        coverage = cur_comp["coverage"]
        if prev_comp is not None and prev_comp["coverage"] != "complete":
            coverage = "incomplete"

        truncated = cur_trunc or prev_trunc
        fp = cur_fp if not prev_fp else f"{cur_fp[:32]}{prev_fp[:32]}"

        sum_cur_net = sum(g["current_net_cents"] for g in groups)
        sum_cur_paid = sum(g["current_paid_cents"] for g in groups)
        sum_cur_ref = sum(g["current_refund_cents"] for g in groups)
        values: dict[str, Any] = {
            "dimension": dim_lower,
            "groups": groups,
            "sum_current_paid_cents": sum_cur_paid,
            "sum_current_refund_cents": sum_cur_ref,
            "sum_current_net_cents": sum_cur_net,
        }
        if previous_interval is not None:
            values["sum_delta_paid_cents"] = sum(g["delta_paid_cents"] for g in groups)
            values["sum_delta_refund_cents"] = sum(g["delta_refund_cents"] for g in groups)
            values["sum_delta_net_cents"] = sum(g["delta_net_cents"] for g in groups)
            # Identify largest negative net delta contributor if any
            decliners = [g for g in groups if g["delta_net_cents"] < 0]
            if decliners:
                top_decliner = min(decliners, key=lambda g: (g["delta_net_cents"], g["group_key"]))
                values["top_declining_group"] = top_decliner["group_key"]
                values["top_declining_delta_net_cents"] = top_decliner["delta_net_cents"]
            else:
                values["top_declining_group"] = None
                values["top_declining_delta_net_cents"] = 0

        ev_id = self._next_evidence_id()
        evidence = [
            {
                "evidence_id": ev_id,
                "metric": definition.metric_id,
                "metric_version": str(definition.version),
                "dimension": dim_lower,
                "from": current_interval.start_date_str,
                "to": current_interval.end_date_exclusive_str,
                "timezone": "Asia/Shanghai",
                "as_of": self.as_of,
                "scope_ref": self.scope.scope_ref,
                "snapshot_id": self.engine.snapshot_id,
                "snapshot_sha256": self.engine.snapshot_sha256,
                "query_fingerprint": fp,
                "coverage": coverage,
                "truncated": truncated,
                "row_count": len(groups),
                "values": values,
                "currency": definition.currency,
            }
        ]
        return ToolInvocationResult(
            tool="breakdown_by_dimension",
            tool_version=TOOL_VERSION,
            status="ok",
            executed=True,
            elapsed_ms=int((time.monotonic() - t0) * 1000),
            sanitized_args=sanitized_args,
            evidence=evidence,
            data={"coverage": coverage, "truncated": truncated, **values},
        )

    def inspect_refund_composition(
        self,
        metric: str,
        current_interval: HalfOpenInterval,
        *,
        previous_interval: HalfOpenInterval | None = None,
        channel: str | None = None,
        region: str | None = None,
        category: str | None = None,
        timeout_ms: int | None = None,
        cancel_event: threading.Event | None = None,
        is_retry: bool = False,
    ) -> ToolInvocationResult:
        """Inspect refund composition by reason & channel (optionally with period-over-period delta)."""
        t0 = time.monotonic()
        sanitized_args: dict[str, Any] = {
            "metric": metric,
            "from": current_interval.start_date_str,
            "to": current_interval.end_date_exclusive_str,
            "timezone": "Asia/Shanghai",
            "scope_ref": self.scope.scope_ref,
        }
        if previous_interval is not None:
            sanitized_args["previous_from"] = previous_interval.start_date_str
            sanitized_args["previous_to"] = previous_interval.end_date_exclusive_str
        if channel is not None and self.scope.is_channel_allowed(channel):
            sanitized_args["channel"] = channel

        budget_err = self._reserve_budget("inspect_refund_composition", sanitized_args, is_retry=is_retry)
        if budget_err:
            return budget_err

        # Refund composition requires analytics:refund:read
        if "analytics:refund:read" not in self.scope.granted_scopes:
            return ToolInvocationResult(
                tool="inspect_refund_composition",
                tool_version=TOOL_VERSION,
                status="denied",
                executed=False,
                elapsed_ms=int((time.monotonic() - t0) * 1000),
                sanitized_args=sanitized_args,
                error={
                    "code": "permission_denied",
                    "message": "Refund inspection permission denied under current authorization scope.",
                    "retryable": False,
                },
            )

        definition, err = self._validate_metric_and_access(metric, channel=channel)
        if err is not None:
            err.tool = "inspect_refund_composition"
            err.elapsed_ms = int((time.monotonic() - t0) * 1000)
            return err
        assert definition is not None
        sanitized_args["metric"] = definition.metric_id

        try:
            _check_interval_span(current_interval, self.scope.max_span_months)
            if previous_interval is not None:
                _check_interval_span(previous_interval, self.scope.max_span_months)
            effective_timeout = timeout_ms or self.budget.policy.query_timeout_ms
            max_groups = min(self.scope.max_groups, self.budget.policy.max_groups)
            cur_comp, _ = self._get_completeness(
                current_interval, timeout_ms=effective_timeout, cancel_event=cancel_event
            )
            cur_items, cur_trunc, cur_fp = self.engine.query_refund_composition(
                time_basis=definition.time_basis,
                interval=current_interval,
                allowed_channels=self.scope.allowed_channels,
                channel=channel,
                region=region,
                category=category,
                as_of=self.as_of,
                max_groups=max_groups,
                timeout_ms=effective_timeout,
                cancel_event=cancel_event,
            )
            prev_items: list[dict[str, Any]] = []
            prev_fp = ""
            prev_comp = None
            prev_trunc = False
            if previous_interval is not None:
                prev_comp, _ = self._get_completeness(
                    previous_interval,
                    timeout_ms=effective_timeout,
                    cancel_event=cancel_event,
                )
                prev_items, prev_trunc, prev_fp = self.engine.query_refund_composition(
                    time_basis=definition.time_basis,
                    interval=previous_interval,
                    allowed_channels=self.scope.allowed_channels,
                    channel=channel,
                    region=region,
                    category=category,
                    as_of=self.as_of,
                    max_groups=max_groups,
                    timeout_ms=effective_timeout,
                    cancel_event=cancel_event,
                )
        except ValueError as exc:
            return ToolInvocationResult(
                tool="inspect_refund_composition",
                tool_version=TOOL_VERSION,
                status="invalid_args",
                executed=False,
                elapsed_ms=int((time.monotonic() - t0) * 1000),
                sanitized_args=sanitized_args,
                error={"code": "invalid_interval", "message": str(exc), "retryable": True},
            )
        except QueryInterruptedError as exc:
            return ToolInvocationResult(
                tool="inspect_refund_composition",
                tool_version=TOOL_VERSION,
                status=exc.code,
                executed=True,
                elapsed_ms=int((time.monotonic() - t0) * 1000),
                sanitized_args=sanitized_args,
                error={"code": exc.code, "message": str(exc), "retryable": True},
            )
        except QueryExecutionError as exc:
            return ToolInvocationResult(
                tool="inspect_refund_composition",
                tool_version=TOOL_VERSION,
                status="error",
                executed=True,
                elapsed_ms=int((time.monotonic() - t0) * 1000),
                sanitized_args=sanitized_args,
                error={"code": exc.code, "message": str(exc), "retryable": exc.retryable},
            )

        prev_map = {(i["reason"], i["channel"]): i["refund_cents"] for i in prev_items}
        cur_map = {(i["reason"], i["channel"]): i for i in cur_items}
        keys = sorted(set(cur_map) | set(prev_map))
        total_cur_refund = sum(i["refund_cents"] for i in cur_items)
        merged: list[dict[str, Any]] = []
        for reason, ch in keys:
            c = cur_map.get((reason, ch), {"refund_cents": 0, "refund_count": 0})
            entry: dict[str, Any] = {
                "reason": reason,
                "channel": ch,
                "current_refund_cents": c["refund_cents"],
                "refund_count": c["refund_count"],
                "share_of_current_refunds": round(c["refund_cents"] / total_cur_refund, 6)
                if total_cur_refund > 0
                else None,
                "currency": "CNY",
            }
            if previous_interval is not None:
                p_cents = prev_map.get((reason, ch), 0)
                entry["previous_refund_cents"] = p_cents
                entry["delta_refund_cents"] = c["refund_cents"] - p_cents
            merged.append(entry)
        merged.sort(key=lambda x: (-x["current_refund_cents"], x["reason"], x["channel"]))

        coverage = cur_comp["coverage"]
        if prev_comp is not None and prev_comp["coverage"] != "complete":
            coverage = "incomplete"

        values = {
            "total_current_refund_cents": total_cur_refund,
            "total_previous_refund_cents": sum(i["refund_cents"] for i in prev_items)
            if previous_interval is not None
            else None,
            "items": merged,
            "top_reason": merged[0]["reason"] if merged else None,
        }
        ev_id = self._next_evidence_id()
        evidence = [
            {
                "evidence_id": ev_id,
                "metric": "refund_composition",
                "metric_version": "1",
                "from": current_interval.start_date_str,
                "to": current_interval.end_date_exclusive_str,
                "timezone": "Asia/Shanghai",
                "as_of": self.as_of,
                "scope_ref": self.scope.scope_ref,
                "snapshot_id": self.engine.snapshot_id,
                "snapshot_sha256": self.engine.snapshot_sha256,
                "query_fingerprint": cur_fp if not prev_fp else f"{cur_fp[:32]}{prev_fp[:32]}",
                "coverage": coverage,
                "truncated": cur_trunc or prev_trunc,
                "row_count": len(merged),
                "values": values,
                "currency": "CNY",
            }
        ]
        return ToolInvocationResult(
            tool="inspect_refund_composition",
            tool_version=TOOL_VERSION,
            status="ok",
            executed=True,
            elapsed_ms=int((time.monotonic() - t0) * 1000),
            sanitized_args=sanitized_args,
            evidence=evidence,
            data={"coverage": coverage, **values},
        )

    def reconcile_totals(
        self,
        metric: str,
        dimension: str,
        current_interval: HalfOpenInterval,
        *,
        previous_interval: HalfOpenInterval | None = None,
        timeout_ms: int | None = None,
        cancel_event: threading.Event | None = None,
        is_retry: bool = False,
    ) -> ToolInvocationResult:
        """Reconcile overall totals against dimension breakdown sums and verify conservation identities."""
        t0 = time.monotonic()
        dim_lower = dimension.strip().lower()
        sanitized_args: dict[str, Any] = {
            "metric": metric,
            "dimension": dim_lower,
            "from": current_interval.start_date_str,
            "to": current_interval.end_date_exclusive_str,
            "timezone": "Asia/Shanghai",
            "scope_ref": self.scope.scope_ref,
        }
        if previous_interval is not None:
            sanitized_args["previous_from"] = previous_interval.start_date_str
            sanitized_args["previous_to"] = previous_interval.end_date_exclusive_str

        budget_err = self._reserve_budget("reconcile_totals", sanitized_args, is_retry=is_retry)
        if budget_err:
            return budget_err

        definition, err = self._validate_metric_and_access(metric, dimension=dim_lower)
        if err is not None:
            err.tool = "reconcile_totals"
            err.elapsed_ms = int((time.monotonic() - t0) * 1000)
            return err
        assert definition is not None
        sanitized_args["metric"] = definition.metric_id

        try:
            _check_interval_span(current_interval, self.scope.max_span_months)
            if previous_interval is not None:
                _check_interval_span(previous_interval, self.scope.max_span_months)
            effective_timeout = timeout_ms or self.budget.policy.query_timeout_ms
            max_groups = min(self.scope.max_groups, self.budget.policy.max_groups)
            cur_comp, _ = self._get_completeness(
                current_interval, timeout_ms=effective_timeout, cancel_event=cancel_event
            )
            cur_tot, cur_fp = self.engine.query_period_totals(
                time_basis=definition.time_basis,
                interval=current_interval,
                allowed_channels=self.scope.allowed_channels,
                as_of=self.as_of,
                timeout_ms=effective_timeout,
                cancel_event=cancel_event,
            )
            cur_rows, cur_trunc, _ = self.engine.query_dimension_breakdown(
                time_basis=definition.time_basis,
                dimension=dim_lower,
                interval=current_interval,
                allowed_channels=self.scope.allowed_channels,
                as_of=self.as_of,
                max_groups=max_groups,
                timeout_ms=effective_timeout,
                cancel_event=cancel_event,
            )
            checks: dict[str, bool] = {
                "current_paid_sum_matches": sum(r["paid_cents"] for r in cur_rows) == cur_tot["paid_cents"],
                "current_refund_sum_matches": sum(r["refund_cents"] for r in cur_rows) == cur_tot["refund_cents"],
                "current_net_sum_matches": sum(r["net_cents"] for r in cur_rows) == cur_tot["net_cents"],
                "current_accounting_identity": cur_tot["net_cents"] == (cur_tot["paid_cents"] - cur_tot["refund_cents"]),
            }
            coverage = cur_comp["coverage"]
            truncated = cur_trunc
            fp = cur_fp

            delta_summary: dict[str, Any] = {}
            if previous_interval is not None:
                prev_comp, _ = self._get_completeness(
                    previous_interval,
                    timeout_ms=effective_timeout,
                    cancel_event=cancel_event,
                )
                prev_tot, prev_fp = self.engine.query_period_totals(
                    time_basis=definition.time_basis,
                    interval=previous_interval,
                    allowed_channels=self.scope.allowed_channels,
                    as_of=self.as_of,
                    timeout_ms=effective_timeout,
                    cancel_event=cancel_event,
                )
                prev_rows, prev_trunc, _ = self.engine.query_dimension_breakdown(
                    time_basis=definition.time_basis,
                    dimension=dim_lower,
                    interval=previous_interval,
                    allowed_channels=self.scope.allowed_channels,
                    as_of=self.as_of,
                    max_groups=max_groups,
                    timeout_ms=effective_timeout,
                    cancel_event=cancel_event,
                )
                if prev_comp["coverage"] != "complete":
                    coverage = "incomplete"
                truncated = truncated or prev_trunc
                fp = f"{cur_fp[:32]}{prev_fp[:32]}"

                cur_map = {r["group_key"]: r for r in cur_rows}
                prev_map = {r["group_key"]: r for r in prev_rows}
                all_keys = set(cur_map) | set(prev_map)
                sum_d_net = sum(
                    cur_map.get(k, {"net_cents": 0})["net_cents"]
                    - prev_map.get(k, {"net_cents": 0})["net_cents"]
                    for k in all_keys
                )
                tot_d_paid = cur_tot["paid_cents"] - prev_tot["paid_cents"]
                tot_d_ref = cur_tot["refund_cents"] - prev_tot["refund_cents"]
                tot_d_net = cur_tot["net_cents"] - prev_tot["net_cents"]
                checks["delta_net_sum_matches"] = sum_d_net == tot_d_net
                checks["delta_accounting_identity"] = tot_d_net == (tot_d_paid - tot_d_ref)
                delta_summary = {
                    "total_delta_paid_cents": tot_d_paid,
                    "total_delta_refund_cents": tot_d_ref,
                    "total_delta_net_cents": tot_d_net,
                    "sum_group_delta_net_cents": sum_d_net,
                }
        except ValueError as exc:
            return ToolInvocationResult(
                tool="reconcile_totals",
                tool_version=TOOL_VERSION,
                status="invalid_args",
                executed=False,
                elapsed_ms=int((time.monotonic() - t0) * 1000),
                sanitized_args=sanitized_args,
                error={"code": "invalid_interval", "message": str(exc), "retryable": True},
            )
        except QueryInterruptedError as exc:
            return ToolInvocationResult(
                tool="reconcile_totals",
                tool_version=TOOL_VERSION,
                status=exc.code,
                executed=True,
                elapsed_ms=int((time.monotonic() - t0) * 1000),
                sanitized_args=sanitized_args,
                error={"code": exc.code, "message": str(exc), "retryable": True},
            )
        except QueryExecutionError as exc:
            return ToolInvocationResult(
                tool="reconcile_totals",
                tool_version=TOOL_VERSION,
                status="error",
                executed=True,
                elapsed_ms=int((time.monotonic() - t0) * 1000),
                sanitized_args=sanitized_args,
                error={"code": exc.code, "message": str(exc), "retryable": exc.retryable},
            )

        all_reconciled = all(checks.values()) and not truncated
        values = {
            "reconciled": all_reconciled,
            "checks": checks,
            "current_net_cents": cur_tot["net_cents"],
            **delta_summary,
        }
        ev_id = self._next_evidence_id()
        evidence = [
            {
                "evidence_id": ev_id,
                "metric": definition.metric_id,
                "metric_version": str(definition.version),
                "dimension": dim_lower,
                "from": current_interval.start_date_str,
                "to": current_interval.end_date_exclusive_str,
                "timezone": "Asia/Shanghai",
                "as_of": self.as_of,
                "scope_ref": self.scope.scope_ref,
                "snapshot_id": self.engine.snapshot_id,
                "snapshot_sha256": self.engine.snapshot_sha256,
                "query_fingerprint": fp,
                "coverage": coverage,
                "truncated": truncated,
                "row_count": len(cur_rows),
                "values": values,
                "currency": definition.currency,
            }
        ]
        return ToolInvocationResult(
            tool="reconcile_totals",
            tool_version=TOOL_VERSION,
            status="ok",
            executed=True,
            elapsed_ms=int((time.monotonic() - t0) * 1000),
            sanitized_args=sanitized_args,
            evidence=evidence,
            data={"coverage": coverage, **values},
        )
