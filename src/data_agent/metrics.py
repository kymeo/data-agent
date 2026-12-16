"""Versioned Metric Dictionary and Semantic Layer for Data Agent M1."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

ALLOWED_DIMENSIONS: frozenset[str] = frozenset({"channel", "region", "category"})
FORBIDDEN_DIMENSIONS: frozenset[str] = frozenset(
    {
        "user_id",
        "customer_id",
        "phone",
        "mobile",
        "email",
        "id_card",
        "address",
        "raw_order",
        "raw_rows",
        "order_id",
    }
)
ALLOWED_SCOPES: frozenset[str] = frozenset(
    {
        "analytics:sales:read",
        "analytics:refund:read",
        "analytics:meta:read",
    }
)


class MetricDefinition(BaseModel):
    """Canonical governed definition of an analytics metric."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    metric_id: str
    display_name: str
    version: int
    description: str
    time_basis: Literal["payment_time", "event_time"]
    unit: Literal["CNY_CENTS", "RATIO"]
    currency: str | None = "CNY"
    formula: str
    aggregation_rule: str
    allowed_dimensions: tuple[str, ...] = ("channel", "region", "category")
    required_scopes: tuple[str, ...] = ("analytics:sales:read",)
    missing_partition_policy: str = (
        "fail_closed_disclose: never blindly zero-fill missing partitions; "
        "surface missing dates explicitly and downgrade causal conclusions when incomplete."
    )
    zero_baseline_policy: str = (
        "pct_change_null_disclose: when baseline is 0, pct_change is null and only absolute delta is reported."
    )
    deduplication_rule: str = (
        "Deduplicate payment_events and refunds by idempotency_key prior to aggregation; "
        "exclude non-succeeded / voided / cancelled records."
    )
    canonical_aliases: tuple[str, ...] = Field(default_factory=tuple)


METRIC_DEFINITIONS: dict[str, MetricDefinition] = {
    "cohort_net_sales@1": MetricDefinition(
        metric_id="cohort_net_sales@1",
        display_name="同期群净销售额 (按支付月份归属)",
        version=1,
        description=(
            "按订单支付时间 (orders.paid_at) 落入左闭右开区间 [start, end) 统计有效已支付订单总额，"
            "减去关联到这些订单的全部成功退款（含跨月成功退款，先按 order_id 预聚合去重防关联膨胀）。"
        ),
        time_basis="payment_time",
        unit="CNY_CENTS",
        currency="CNY",
        formula="SUM(paid_orders.paid_amount_cents) - SUM(COALESCE(order_refunds.refund_amount_cents, 0))",
        aggregation_rule=(
            "Pre-aggregate deduplicated succeeded refunds by order_id in a CTE before LEFT JOINing "
            "to valid paid orders to prevent 1-to-N join fan-out double counting."
        ),
        allowed_dimensions=("channel", "region", "category"),
        required_scopes=("analytics:sales:read", "analytics:refund:read"),
        canonical_aliases=("cohort_net_sales", "同期群净销售额", "支付口径净销售额"),
    ),
    "cashflow_net_sales@1": MetricDefinition(
        metric_id="cashflow_net_sales@1",
        display_name="现金流净销售额 (按事件发生月份归属)",
        version=1,
        description=(
            "按支付时间落入 [start, end) 统计有效已支付订单总额，减去退款时间 (refunds.refund_at) "
            "落入同一 [start, end) 的全部成功退款（含上月支付、本月退款的跨月退款）。"
        ),
        time_basis="event_time",
        unit="CNY_CENTS",
        currency="CNY",
        formula="SUM(paid_in_window.paid_amount_cents) - SUM(refunds_in_window.refund_amount_cents)",
        aggregation_rule=(
            "Compute paid total and deduplicated succeeded refund total in separate CTEs "
            "scoped to [start, end) by payment_time and refund_time respectively, then combine by dimension."
        ),
        allowed_dimensions=("channel", "region", "category"),
        required_scopes=("analytics:sales:read", "analytics:refund:read"),
        canonical_aliases=("cashflow_net_sales", "现金流净销售额", "发生口径净销售额"),
    ),
    "paid_sales@1": MetricDefinition(
        metric_id="paid_sales@1",
        display_name="已支付销售额",
        version=1,
        description="按订单支付时间落入 [start, end) 统计 status='paid' 且存在成功支付事件的有效订单总额（整数分）。",
        time_basis="payment_time",
        unit="CNY_CENTS",
        currency="CNY",
        formula="SUM(paid_orders.paid_amount_cents)",
        aggregation_rule="Deduplicate succeeded payment_events by idempotency_key; exclude voided/cancelled orders.",
        allowed_dimensions=("channel", "region", "category"),
        required_scopes=("analytics:sales:read",),
        canonical_aliases=("paid_sales", "已支付销售额", "支付额"),
    ),
    "refund_amount@1": MetricDefinition(
        metric_id="refund_amount@1",
        display_name="成功退款额 (按同期群/支付归属)",
        version=1,
        description="关联到 [start, end) 内有效已支付订单的去重后成功退款总额（整数分）。",
        time_basis="payment_time",
        unit="CNY_CENTS",
        currency="CNY",
        formula="SUM(COALESCE(order_refunds.refund_amount_cents, 0))",
        aggregation_rule="Pre-aggregate deduplicated succeeded refunds per order_id.",
        allowed_dimensions=("channel", "region", "category"),
        required_scopes=("analytics:refund:read",),
        canonical_aliases=("refund_amount", "退款额", "成功退款额"),
    ),
    "refund_rate@1": MetricDefinition(
        metric_id="refund_rate@1",
        display_name="退款率",
        version=1,
        description="成功退款额 / 已支付销售额；若分母为 0 则返回 null，不进行除零或伪造 0%。",
        time_basis="payment_time",
        unit="RATIO",
        currency=None,
        formula="refund_amount_cents / paid_amount_cents (null when paid_amount_cents == 0)",
        aggregation_rule="Ratio of pre-aggregated refund_amount_cents to paid_amount_cents.",
        allowed_dimensions=("channel", "region", "category"),
        required_scopes=("analytics:sales:read", "analytics:refund:read"),
        canonical_aliases=("refund_rate", "退款率"),
    ),
}

AMBIGUOUS_METRIC_TERMS: dict[str, tuple[str, ...]] = {
    "净销售额": ("cohort_net_sales@1", "cashflow_net_sales@1"),
    "net_sales": ("cohort_net_sales@1", "cashflow_net_sales@1"),
    "net sales": ("cohort_net_sales@1", "cashflow_net_sales@1"),
}


class MetricResolutionError(ValueError):
    """Raised when a metric cannot be resolved unambiguously."""


class AmbiguousMetricError(MetricResolutionError):
    """Raised when a metric term maps to multiple governed definitions."""

    def __init__(self, term: str, candidates: tuple[str, ...]) -> None:
        self.term = term
        self.candidates = candidates
        super().__init__(
            f"Ambiguous metric term {term!r}; please specify one of: {', '.join(candidates)}"
        )


class MetricRegistry:
    """Lookup and governance validation for registered metrics."""

    def __init__(self, definitions: dict[str, MetricDefinition] | None = None) -> None:
        self._defs: dict[str, MetricDefinition] = dict(definitions or METRIC_DEFINITIONS)

    def get(self, metric_id: str) -> MetricDefinition:
        if metric_id not in self._defs:
            raise MetricResolutionError(
                f"Unknown metric_id {metric_id!r}. Available: {sorted(self._defs)}"
            )
        return self._defs[metric_id]

    def list_metrics(self) -> list[MetricDefinition]:
        return [self._defs[k] for k in sorted(self._defs)]

    def resolve(self, name_or_id: str, *, allow_default_for_ambiguous: bool = False) -> MetricDefinition:
        key = name_or_id.strip()
        if key in self._defs:
            return self._defs[key]
        lowered = key.lower()
        if key in AMBIGUOUS_METRIC_TERMS or lowered in AMBIGUOUS_METRIC_TERMS:
            candidates = AMBIGUOUS_METRIC_TERMS.get(key) or AMBIGUOUS_METRIC_TERMS[lowered]
            if allow_default_for_ambiguous:
                return self._defs[candidates[0]]
            raise AmbiguousMetricError(key, candidates)
        for definition in self._defs.values():
            if key in definition.canonical_aliases or lowered in (
                a.lower() for a in definition.canonical_aliases
            ):
                return definition
        raise MetricResolutionError(
            f"Cannot resolve metric {name_or_id!r}. Registered: {sorted(self._defs)}"
        )

    def validate_dimension(self, metric_id: str, dimension: str) -> None:
        definition = self.get(metric_id)
        dim = dimension.strip().lower()
        if dim in FORBIDDEN_DIMENSIONS:
            raise PermissionError(
                f"Dimension {dimension!r} is forbidden (PII / raw row level access denied)."
            )
        if dim not in definition.allowed_dimensions:
            raise ValueError(
                f"Dimension {dimension!r} is not allowed for {metric_id}. "
                f"Allowed: {list(definition.allowed_dimensions)}"
            )

    def check_scopes(self, metric_id: str, granted_scopes: set[str] | frozenset[str]) -> list[str]:
        definition = self.get(metric_id)
        missing = [s for s in definition.required_scopes if s not in granted_scopes]
        return missing
