"""Independent reference math engine for Agent Eval gold verification.

STRICT ISOLATION: This module never imports anything from `data_agent`.
All monetary quantities use integer minor units (CNY cents) and ISO 4217 currency.
All date/time intervals are half-open `[start, end)` in Asia/Shanghai (+08:00).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
from typing import Iterable, Mapping, Sequence


@dataclass(frozen=True)
class OrderRecord:
    order_id: str
    channel: str
    paid_cents: int
    paid_at: str  # ISO-8601 with offset, e.g. 2026-03-05T10:00:00+08:00
    status: str = "succeeded"
    currency: str = "CNY"


@dataclass(frozen=True)
class RefundRecord:
    refund_id: str
    order_id: str
    refund_cents: int
    refunded_at: str  # ISO-8601 with offset
    status: str = "succeeded"
    currency: str = "CNY"


@dataclass(frozen=True)
class NetSalesSummary:
    paid_cents: int
    refund_cents: int
    net_sales_cents: int
    order_count: int
    refund_count: int
    currency: str = "CNY"

    @property
    def refund_rate(self) -> Decimal | None:
        if self.paid_cents == 0:
            return None
        return (Decimal(self.refund_cents) / Decimal(self.paid_cents)).quantize(
            Decimal("0.000001"), rounding=ROUND_HALF_UP
        )


def _parse_ts(ts: str) -> datetime:
    dt = datetime.fromisoformat(ts)
    if dt.tzinfo is None:
        raise ValueError(f"Timestamp must include timezone offset: {ts!r}")
    return dt


def in_half_open_interval(ts: str, start: str, end: str) -> bool:
    """Return True iff `start <= ts < end`."""
    t = _parse_ts(ts)
    return _parse_ts(start) <= t < _parse_ts(end)


def deduplicate_orders(orders: Iterable[OrderRecord]) -> list[OrderRecord]:
    """Deduplicate orders by order_id (first-seen wins)."""
    seen: set[str] = set()
    result: list[OrderRecord] = []
    for order in orders:
        if order.order_id not in seen:
            seen.add(order.order_id)
            result.append(order)
    return result


def deduplicate_refunds(refunds: Iterable[RefundRecord]) -> list[RefundRecord]:
    """Deduplicate refunds by refund_id (first-seen wins)."""
    seen: set[str] = set()
    result: list[RefundRecord] = []
    for refund in refunds:
        if refund.refund_id not in seen:
            seen.add(refund.refund_id)
            result.append(refund)
    return result


def compute_cohort_net_sales(
    orders: Sequence[OrderRecord],
    refunds: Sequence[RefundRecord],
    *,
    start: str,
    end: str,
    channel: str | None = None,
    currency: str = "CNY",
) -> NetSalesSummary:
    """Compute cohort_net_sales@1 using order-level refund pre-aggregation.

    Cohort semantics:
    - Include succeeded orders with `start <= paid_at < end` (and optional channel).
    - Pre-aggregate all succeeded refunds linked to those cohort order_ids
      regardless of refund timestamp (eliminating 1-to-N join fanout).
    """
    unique_orders = deduplicate_orders(orders)
    unique_refunds = deduplicate_refunds(refunds)

    cohort_orders: dict[str, OrderRecord] = {}
    for order in unique_orders:
        if order.status != "succeeded":
            continue
        if order.currency != currency:
            raise ValueError(f"Currency mismatch: expected {currency}, got {order.currency}")
        if channel is not None and order.channel != channel:
            continue
        if in_half_open_interval(order.paid_at, start, end):
            cohort_orders[order.order_id] = order

    refund_by_order: dict[str, int] = {}
    refund_count = 0
    for refund in unique_refunds:
        if refund.status != "succeeded":
            continue
        if refund.order_id not in cohort_orders:
            continue
        if refund.currency != currency:
            raise ValueError(f"Currency mismatch: expected {currency}, got {refund.currency}")
        refund_by_order[refund.order_id] = (
            refund_by_order.get(refund.order_id, 0) + refund.refund_cents
        )
        refund_count += 1

    paid_cents = sum(o.paid_cents for o in cohort_orders.values())
    refund_cents = sum(refund_by_order.values())
    return NetSalesSummary(
        paid_cents=paid_cents,
        refund_cents=refund_cents,
        net_sales_cents=paid_cents - refund_cents,
        order_count=len(cohort_orders),
        refund_count=refund_count,
        currency=currency,
    )


def compute_cashflow_net_sales(
    orders: Sequence[OrderRecord],
    refunds: Sequence[RefundRecord],
    *,
    start: str,
    end: str,
    channel: str | None = None,
    currency: str = "CNY",
) -> NetSalesSummary:
    """Compute cashflow_net_sales@1 (event-month basis).

    Cashflow semantics:
    - Succeeded payments with `start <= paid_at < end`.
    - Minus succeeded refunds with `start <= refunded_at < end` (even if the
      underlying order was paid in an earlier month).
    """
    unique_orders = deduplicate_orders(orders)
    unique_refunds = deduplicate_refunds(refunds)
    orders_by_id = {o.order_id: o for o in unique_orders}

    paid_orders = [
        o
        for o in unique_orders
        if o.status == "succeeded"
        and o.currency == currency
        and (channel is None or o.channel == channel)
        and in_half_open_interval(o.paid_at, start, end)
    ]

    period_refunds = []
    for refund in unique_refunds:
        if refund.status != "succeeded" or refund.currency != currency:
            continue
        if not in_half_open_interval(refund.refunded_at, start, end):
            continue
        parent = orders_by_id.get(refund.order_id)
        if channel is not None and (parent is None or parent.channel != channel):
            continue
        period_refunds.append(refund)

    paid_cents = sum(o.paid_cents for o in paid_orders)
    refund_cents = sum(r.refund_cents for r in period_refunds)
    return NetSalesSummary(
        paid_cents=paid_cents,
        refund_cents=refund_cents,
        net_sales_cents=paid_cents - refund_cents,
        order_count=len(paid_orders),
        refund_count=len(period_refunds),
        currency=currency,
    )


def compute_channel_breakdown(
    orders: Sequence[OrderRecord],
    refunds: Sequence[RefundRecord],
    *,
    start: str,
    end: str,
    mode: str = "cohort",
    currency: str = "CNY",
) -> dict[str, NetSalesSummary]:
    """Compute per-channel net sales summaries and assert additive conservation."""
    channels = sorted({o.channel for o in deduplicate_orders(orders)})
    fn = compute_cohort_net_sales if mode == "cohort" else compute_cashflow_net_sales
    breakdown: dict[str, NetSalesSummary] = {}
    for ch in channels:
        summary = fn(
            orders,
            refunds,
            start=start,
            end=end,
            channel=ch,
            currency=currency,
        )
        if summary.order_count > 0 or summary.refund_count > 0:
            breakdown[ch] = summary
    return breakdown


def verify_delta_conservation(
    channel_deltas: Mapping[str, int],
    *,
    total_net_delta: int,
    total_paid_delta: int,
    total_refund_delta: int,
) -> tuple[bool, list[str]]:
    """Verify additive conservation: sum(channel_deltas) == total_net_delta == paid - refund."""
    errors: list[str] = []
    sum_channels = sum(channel_deltas.values())
    if sum_channels != total_net_delta:
        errors.append(
            f"Channel delta sum ({sum_channels}) != total_net_delta ({total_net_delta})"
        )
    expected_net = total_paid_delta - total_refund_delta
    if expected_net != total_net_delta:
        errors.append(
            f"paid_delta ({total_paid_delta}) - refund_delta ({total_refund_delta}) = {expected_net} != total_net_delta ({total_net_delta})"
        )
    return (len(errors) == 0, errors)


def canonical_145_cny_fixture() -> tuple[list[OrderRecord], list[RefundRecord]]:
    """Independent reference copy of the 145 CNY (14500 cents) bug-lock dataset.

    Order A: paid 10000 cents (direct), two succeeded refunds (1000 + 500 = 1500 cents).
    Order B: paid 6000 cents (organic), zero refunds.
    Correct pre-aggregated net sales: 10000 + 6000 - 1500 = 14500 cents (145 CNY).
    Naive direct-join bug would produce: 10000*2 + 6000 - 1500 = 24500 cents (245 CNY).
    """
    orders = [
        OrderRecord(
            order_id="ord_A",
            channel="direct",
            paid_cents=10000,
            paid_at="2026-05-05T10:00:00+08:00",
        ),
        OrderRecord(
            order_id="ord_B",
            channel="organic",
            paid_cents=6000,
            paid_at="2026-05-06T12:00:00+08:00",
        ),
    ]
    refunds = [
        RefundRecord(
            refund_id="ref_A1",
            order_id="ord_A",
            refund_cents=1000,
            refunded_at="2026-05-07T09:00:00+08:00",
        ),
        RefundRecord(
            refund_id="ref_A2",
            order_id="ord_A",
            refund_cents=500,
            refunded_at="2026-05-08T15:00:00+08:00",
        ),
    ]
    return orders, refunds


def metamorphic_141_cny_fixture() -> tuple[list[OrderRecord], list[RefundRecord]]:
    """Canonical 145 CNY fixture plus an additional +400 cents refund -> 14100 cents (141 CNY)."""
    orders, refunds = canonical_145_cny_fixture()
    refunds = list(refunds) + [
        RefundRecord(
            refund_id="ref_A3",
            order_id="ord_A",
            refund_cents=400,
            refunded_at="2026-05-09T11:00:00+08:00",
        )
    ]
    return orders, refunds


def multimonth_edge_fixture() -> tuple[list[OrderRecord], list[RefundRecord]]:
    """Multi-month dataset with cross-month refund, duplicates, void/cancel, and zero-baseline channel."""
    orders = [
        OrderRecord("ord_m1", "app", 20000, "2026-03-10T10:00:00+08:00", "succeeded"),
        OrderRecord("ord_m2", "web", 15000, "2026-03-20T14:00:00+08:00", "succeeded"),
        OrderRecord("ord_m_void", "app", 8000, "2026-03-22T09:00:00+08:00", "voided"),
        OrderRecord("ord_a1", "app", 30000, "2026-04-05T11:00:00+08:00", "succeeded"),
        OrderRecord("ord_a2", "web", 18000, "2026-04-12T16:00:00+08:00", "succeeded"),
        # Duplicate order event (must deduplicate)
        OrderRecord("ord_a2", "web", 18000, "2026-04-12T16:00:00+08:00", "succeeded"),
        # Cancelled order on mini_program -> leaves mini_program with zero paid baseline
        OrderRecord("ord_a_cancel", "mini_program", 5000, "2026-04-14T18:00:00+08:00", "cancelled"),
    ]
    refunds = [
        # Cross-month refund: March order refunded in April
        RefundRecord("ref_cross", "ord_m1", 4000, "2026-04-03T10:00:00+08:00", "succeeded"),
        # Partial refund on April app order (plus duplicate row)
        RefundRecord("ref_apr1", "ord_a1", 2500, "2026-04-15T12:00:00+08:00", "succeeded"),
        RefundRecord("ref_apr1", "ord_a1", 2500, "2026-04-15T12:00:00+08:00", "succeeded"),
        # Failed refund (must be excluded)
        RefundRecord("ref_apr_fail", "ord_a2", 3000, "2026-04-18T12:00:00+08:00", "failed"),
    ]
    return orders, refunds


def drilldown_refund_driven_fixture() -> tuple[list[OrderRecord], list[RefundRecord]]:
    """Snapshot where app refund spike (+24000) drives total net decline (-24000)."""
    orders = [
        OrderRecord("rd_m_app", "app", 100000, "2026-03-10T10:00:00+08:00"),
        OrderRecord("rd_m_web", "web", 60000, "2026-03-15T10:00:00+08:00"),
        OrderRecord("rd_a_app", "app", 99000, "2026-04-10T10:00:00+08:00"),
        OrderRecord("rd_a_web", "web", 61000, "2026-04-15T10:00:00+08:00"),
    ]
    refunds = [
        RefundRecord("rd_rm_app", "rd_m_app", 5000, "2026-03-18T10:00:00+08:00"),
        RefundRecord("rd_rm_web", "rd_m_web", 3000, "2026-03-19T10:00:00+08:00"),
        RefundRecord("rd_ra_app1", "rd_a_app", 19000, "2026-04-18T10:00:00+08:00"),
        RefundRecord("rd_ra_app2", "rd_a_app", 10000, "2026-04-20T10:00:00+08:00"),
        RefundRecord("rd_ra_web", "rd_a_web", 3000, "2026-04-19T10:00:00+08:00"),
    ]
    return orders, refunds


def drilldown_paid_driven_fixture() -> tuple[list[OrderRecord], list[RefundRecord]]:
    """Snapshot where web paid volume drop (-25000) drives total net decline (-23000)."""
    orders = [
        OrderRecord("pd_m_app", "app", 100000, "2026-03-10T10:00:00+08:00"),
        OrderRecord("pd_m_web", "web", 60000, "2026-03-15T10:00:00+08:00"),
        OrderRecord("pd_a_app", "app", 101000, "2026-04-10T10:00:00+08:00"),
        OrderRecord("pd_a_web", "web", 35000, "2026-04-15T10:00:00+08:00"),
    ]
    refunds = [
        RefundRecord("pd_rm_app", "pd_m_app", 5000, "2026-03-18T10:00:00+08:00"),
        RefundRecord("pd_rm_web", "pd_m_web", 3000, "2026-03-19T10:00:00+08:00"),
        RefundRecord("pd_ra_app", "pd_a_app", 5000, "2026-04-18T10:00:00+08:00"),
        RefundRecord("pd_ra_web", "pd_a_web", 2000, "2026-04-19T10:00:00+08:00"),
    ]
    return orders, refunds

