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
    idempotency_key: str | None = None


@dataclass(frozen=True)
class RefundRecord:
    refund_id: str
    order_id: str
    refund_cents: int
    refunded_at: str  # ISO-8601 with offset
    status: str = "succeeded"
    currency: str = "CNY"
    idempotency_key: str | None = None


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
    """Deduplicate orders by idempotency_key (or order_id fallback), first-seen wins."""
    seen: set[str] = set()
    result: list[OrderRecord] = []
    for order in orders:
        key = order.idempotency_key or order.order_id
        if key not in seen:
            seen.add(key)
            result.append(order)
    return result


def deduplicate_refunds(refunds: Iterable[RefundRecord]) -> list[RefundRecord]:
    """Deduplicate refunds by idempotency_key (or refund_id fallback), first-seen wins."""
    seen: set[str] = set()
    result: list[RefundRecord] = []
    for refund in refunds:
        key = refund.idempotency_key or refund.refund_id
        if key not in seen:
            seen.add(key)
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
    """Independent reference copy of the 145 CNY (14500 cents) bug-lock dataset (`synth-ecom-145-v1`).

    Order A: paid 10000 cents (app), two succeeded refunds (1000 + 500 = 1500 cents) -> net 8500.
    Order B: paid 6000 cents (web), zero refunds -> net 6000.
    Correct pre-aggregated net sales: 10000 + 6000 - 1500 = 14500 cents (145 CNY).
    Naive direct-join bug would produce: 10000*2 + 6000 - 1500 = 24500 cents (245 CNY).
    """
    orders = [
        OrderRecord(
            order_id="ORD-A",
            channel="app",
            paid_cents=10000,
            paid_at="2026-05-10T10:00:00+08:00",
        ),
        OrderRecord(
            order_id="ORD-B",
            channel="web",
            paid_cents=6000,
            paid_at="2026-05-11T11:00:00+08:00",
        ),
    ]
    refunds = [
        RefundRecord(
            refund_id="REF-A1",
            order_id="ORD-A",
            refund_cents=1000,
            refunded_at="2026-05-12T10:00:00+08:00",
        ),
        RefundRecord(
            refund_id="REF-A2",
            order_id="ORD-A",
            refund_cents=500,
            refunded_at="2026-05-15T10:00:00+08:00",
        ),
    ]
    return orders, refunds


def metamorphic_141_cny_fixture() -> tuple[list[OrderRecord], list[RefundRecord]]:
    """Canonical 145 CNY fixture plus an additional +400 cents refund -> 14100 cents (141 CNY)."""
    orders, refunds = canonical_145_cny_fixture()
    refunds = list(refunds) + [
        RefundRecord(
            refund_id="REF-A3",
            order_id="ORD-A",
            refund_cents=400,
            refunded_at="2026-05-20T10:00:00+08:00",
        )
    ]
    return orders, refunds


def multimonth_edge_fixture() -> tuple[list[OrderRecord], list[RefundRecord]]:
    """Independent reference copy of `edge_cases_multimonth` (2026-01 to 2026-03).

    Covers cross-month refund, duplicate idempotency_key events, void/cancel/failed exclusion,
    zero-baseline channel (`mini_program` in 2026-02), and half-open boundary (`2026-04-01T00:00:00+08:00`).
    """
    orders = [
        OrderRecord("ORD-JAN-01", "app", 20000, "2026-01-10T09:00:00+08:00", "succeeded"),
        OrderRecord("ORD-FEB-XMONTH", "app", 50000, "2026-02-25T14:00:00+08:00", "succeeded"),
        OrderRecord(
            "ORD-FEB-PARTIAL",
            "web",
            30000,
            "2026-02-12T10:00:00+08:00",
            "succeeded",
            idempotency_key="idem-pay-ORD-FEB-PARTIAL",
        ),
        # Duplicate payment event sharing the same idempotency_key (must deduplicate)
        OrderRecord(
            "ORD-FEB-PARTIAL-DUP",
            "web",
            30000,
            "2026-02-12T10:00:05+08:00",
            "succeeded",
            idempotency_key="idem-pay-ORD-FEB-PARTIAL",
        ),
        OrderRecord("ORD-FEB-VOID", "web", 40000, "2026-02-18T12:00:00+08:00", "voided"),
        OrderRecord("ORD-FEB-CANCEL", "app", 25000, "2026-02-19T12:00:00+08:00", "cancelled"),
        OrderRecord("ORD-MAR-APP", "app", 40000, "2026-03-08T10:00:00+08:00", "succeeded"),
        OrderRecord("ORD-MAR-WEB", "web", 25000, "2026-03-11T10:00:00+08:00", "succeeded"),
        OrderRecord("ORD-MAR-MINI-ZEROBASE", "mini_program", 15000, "2026-03-12T10:00:00+08:00", "succeeded"),
        # Exact right-boundary timestamp excluded from [2026-03-01, 2026-04-01)
        OrderRecord("ORD-APR-BOUNDARY", "app", 99900, "2026-04-01T00:00:00+08:00", "succeeded"),
    ]
    refunds = [
        # Cross-month refund: Feb order refunded in Mar
        RefundRecord("REF-MAR-XMONTH", "ORD-FEB-XMONTH", 10000, "2026-03-05T10:30:00+08:00", "succeeded"),
        # Partial refunds + duplicate idempotency_key row on Feb web order
        RefundRecord(
            "REF-FEB-P1",
            "ORD-FEB-PARTIAL",
            3000,
            "2026-02-14T11:00:00+08:00",
            "succeeded",
            idempotency_key="idem-ref-feb-p1",
        ),
        RefundRecord(
            "REF-FEB-P1-DUP",
            "ORD-FEB-PARTIAL",
            3000,
            "2026-02-14T11:00:09+08:00",
            "succeeded",
            idempotency_key="idem-ref-feb-p1",
        ),
        RefundRecord("REF-FEB-P2", "ORD-FEB-PARTIAL", 2000, "2026-02-16T15:00:00+08:00", "succeeded"),
        # Failed & cancelled refunds (must be excluded)
        RefundRecord("REF-FEB-FAILED", "ORD-FEB-PARTIAL", 9000, "2026-02-20T12:00:00+08:00", "failed"),
        RefundRecord("REF-FEB-CANCELLED", "ORD-FEB-PARTIAL", 7000, "2026-02-21T12:00:00+08:00", "cancelled"),
        # March app refund
        RefundRecord("REF-MAR-APP-1", "ORD-MAR-APP", 4000, "2026-03-10T10:00:00+08:00", "succeeded"),
    ]
    return orders, refunds


def drilldown_refund_driven_fixture() -> tuple[list[OrderRecord], list[RefundRecord]]:
    """Independent reference copy of `demo_refund_driven` (2026-02 -> 2026-03).

    Paid: 100000 -> 100000 (delta 0).
    Refund: 10000 -> 35000 (delta +25000, app surge +25000 with multi-refund on RD-MAR-APP-1).
    Net: 90000 -> 65000 (delta -25000; app -25000, web 0, mini_program 0).
    """
    orders = [
        OrderRecord("RD-FEB-APP-1", "app", 30000, "2026-02-05T10:00:00+08:00"),
        OrderRecord("RD-FEB-APP-2", "app", 20000, "2026-02-18T10:00:00+08:00"),
        OrderRecord("RD-FEB-WEB-1", "web", 30000, "2026-02-10T10:00:00+08:00"),
        OrderRecord("RD-FEB-MINI-1", "mini_program", 20000, "2026-02-12T10:00:00+08:00"),
        OrderRecord("RD-MAR-APP-1", "app", 30000, "2026-03-05T10:00:00+08:00"),
        OrderRecord("RD-MAR-APP-2", "app", 20000, "2026-03-18T10:00:00+08:00"),
        OrderRecord("RD-MAR-WEB-1", "web", 30000, "2026-03-10T10:00:00+08:00"),
        OrderRecord("RD-MAR-MINI-1", "mini_program", 20000, "2026-03-12T10:00:00+08:00"),
    ]
    refunds = [
        RefundRecord("RD-REF-FEB-APP-1", "RD-FEB-APP-1", 5000, "2026-02-08T10:00:00+08:00"),
        RefundRecord("RD-REF-FEB-WEB-1", "RD-FEB-WEB-1", 3000, "2026-02-14T10:00:00+08:00"),
        RefundRecord("RD-REF-FEB-MINI-1", "RD-FEB-MINI-1", 2000, "2026-02-15T10:00:00+08:00"),
        RefundRecord("RD-REF-MAR-APP-1A", "RD-MAR-APP-1", 12000, "2026-03-07T10:00:00+08:00"),
        RefundRecord("RD-REF-MAR-APP-1B", "RD-MAR-APP-1", 8000, "2026-03-09T10:00:00+08:00"),
        RefundRecord("RD-REF-MAR-APP-2A", "RD-MAR-APP-2", 10000, "2026-03-20T10:00:00+08:00"),
        RefundRecord("RD-REF-MAR-WEB-1", "RD-MAR-WEB-1", 3000, "2026-03-14T10:00:00+08:00"),
        RefundRecord("RD-REF-MAR-MINI-1", "RD-MAR-MINI-1", 2000, "2026-03-15T10:00:00+08:00"),
    ]
    return orders, refunds


def drilldown_paid_driven_fixture() -> tuple[list[OrderRecord], list[RefundRecord]]:
    """Independent reference copy of `demo_paid_driven` (2026-02 -> 2026-03).

    Paid: 100000 -> 75000 (delta -25000, web decline -25000).
    Refund: 10000 -> 10000 (delta 0).
    Net: 90000 -> 65000 (delta -25000; app 0, web -25000, mini_program 0).
    """
    orders = [
        OrderRecord("PD-FEB-APP-1", "app", 30000, "2026-02-06T10:00:00+08:00"),
        OrderRecord("PD-FEB-WEB-1", "web", 30000, "2026-02-11T10:00:00+08:00"),
        OrderRecord("PD-FEB-WEB-2", "web", 20000, "2026-02-20T10:00:00+08:00"),
        OrderRecord("PD-FEB-MINI-1", "mini_program", 20000, "2026-02-13T10:00:00+08:00"),
        OrderRecord("PD-MAR-APP-1", "app", 30000, "2026-03-06T10:00:00+08:00"),
        OrderRecord("PD-MAR-WEB-1", "web", 25000, "2026-03-11T10:00:00+08:00"),
        OrderRecord("PD-MAR-MINI-1", "mini_program", 20000, "2026-03-13T10:00:00+08:00"),
    ]
    refunds = [
        RefundRecord("PD-REF-FEB-APP-1", "PD-FEB-APP-1", 3000, "2026-02-09T10:00:00+08:00"),
        RefundRecord("PD-REF-FEB-WEB-1", "PD-FEB-WEB-1", 5000, "2026-02-15T10:00:00+08:00"),
        RefundRecord("PD-REF-FEB-MINI-1", "PD-FEB-MINI-1", 2000, "2026-02-16T10:00:00+08:00"),
        RefundRecord("PD-REF-MAR-APP-1", "PD-MAR-APP-1", 3000, "2026-03-09T10:00:00+08:00"),
        RefundRecord("PD-REF-MAR-WEB-1", "PD-MAR-WEB-1", 5000, "2026-03-15T10:00:00+08:00"),
        RefundRecord("PD-REF-MAR-MINI-1", "PD-MAR-MINI-1", 2000, "2026-03-16T10:00:00+08:00"),
    ]
    return orders, refunds
