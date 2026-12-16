"""Deterministic synthetic SQLite snapshot generator for Data Agent M1.

All data is 100% synthetic, offline, reproducible, uses integer CNY cents,
Asia/Shanghai (+08:00) timestamps, half-open intervals [start, end), and zero PII.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import hashlib
from pathlib import Path
import sqlite3
from typing import Iterable

SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE snapshot_meta (
    snapshot_id TEXT PRIMARY KEY,
    scenario_name TEXT NOT NULL,
    as_of TEXT NOT NULL,
    created_at TEXT NOT NULL,
    timezone TEXT NOT NULL,
    currency TEXT NOT NULL,
    generator_version TEXT NOT NULL,
    description TEXT NOT NULL
);

CREATE TABLE data_partitions (
    partition_date TEXT NOT NULL,
    table_name TEXT NOT NULL,
    channel TEXT NOT NULL DEFAULT '__ALL__',
    status TEXT NOT NULL CHECK (status IN ('complete', 'missing', 'partial')),
    row_count INTEGER NOT NULL CHECK (row_count >= 0),
    note TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (partition_date, table_name, channel)
);

CREATE TABLE orders (
    order_id TEXT PRIMARY KEY,
    paid_at TEXT NOT NULL,
    ingested_at TEXT NOT NULL,
    channel TEXT NOT NULL,
    region TEXT NOT NULL,
    category TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('paid', 'voided', 'cancelled', 'pending')),
    paid_amount_cents INTEGER NOT NULL CHECK (paid_amount_cents >= 0),
    currency TEXT NOT NULL DEFAULT 'CNY'
);

CREATE TABLE payment_events (
    event_id TEXT PRIMARY KEY,
    idempotency_key TEXT NOT NULL,
    order_id TEXT NOT NULL,
    event_time TEXT NOT NULL,
    ingested_at TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('succeeded', 'failed', 'voided')),
    amount_cents INTEGER NOT NULL CHECK (amount_cents >= 0),
    currency TEXT NOT NULL DEFAULT 'CNY',
    FOREIGN KEY (order_id) REFERENCES orders(order_id)
);

CREATE TABLE refunds (
    refund_id TEXT PRIMARY KEY,
    idempotency_key TEXT NOT NULL,
    order_id TEXT NOT NULL,
    refund_at TEXT NOT NULL,
    ingested_at TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('succeeded', 'failed', 'voided', 'cancelled')),
    refund_amount_cents INTEGER NOT NULL CHECK (refund_amount_cents >= 0),
    currency TEXT NOT NULL DEFAULT 'CNY',
    reason TEXT NOT NULL,
    FOREIGN KEY (order_id) REFERENCES orders(order_id)
);

CREATE INDEX idx_orders_paid_at ON orders(paid_at);
CREATE INDEX idx_orders_channel ON orders(channel);
CREATE INDEX idx_payment_events_order ON payment_events(order_id);
CREATE INDEX idx_payment_events_idem ON payment_events(idempotency_key);
CREATE INDEX idx_refunds_order ON refunds(order_id);
CREATE INDEX idx_refunds_refund_at ON refunds(refund_at);
CREATE INDEX idx_refunds_idem ON refunds(idempotency_key);
"""

GENERATOR_VERSION = "m1-synth-1.0"
DEFAULT_AS_OF = "2026-04-01T00:00:00+08:00"


@dataclass(frozen=True)
class SnapshotSpec:
    snapshot_id: str
    scenario_name: str
    as_of: str
    description: str


@dataclass(frozen=True)
class BuiltSnapshot:
    spec: SnapshotSpec
    path: Path
    sha256: str


SNAPSHOT_CATALOG: dict[str, SnapshotSpec] = {
    "bug_lock_145": SnapshotSpec(
        snapshot_id="snap-bug-lock-145-v1",
        scenario_name="bug_lock_145",
        as_of="2026-04-01T00:00:00+08:00",
        description=(
            "Canonical 145-CNY bug-lock fixture: Order A paid 10000 cents with 2 succeeded "
            "refunds (1000 + 500), Order B paid 6000 cents with 0 refunds. Naive direct join "
            "yields 24500 cents; pre-aggregated order-level refund yields 14500 cents."
        ),
    ),
    "bug_lock_141": SnapshotSpec(
        snapshot_id="snap-bug-lock-141-v1",
        scenario_name="bug_lock_141",
        as_of="2026-04-01T00:00:00+08:00",
        description=(
            "Metamorphic variant of bug_lock_145 adding +400 cents succeeded refund on Order A: "
            "pre-aggregated net sales drops deterministically from 14500 to 14100 cents."
        ),
    ),
    "synth-ecom-145-v1": SnapshotSpec(
        snapshot_id="snap-synth-ecom-145-v1",
        scenario_name="synth-ecom-145-v1",
        as_of="2026-06-01T00:00:00+08:00",
        description=(
            "Contract v1.0 canonical 2026-05 145-CNY fixture: Order A paid 10000 cents with 2 succeeded "
            "refunds (1000 + 500), Order B paid 6000 cents with 0 refunds -> 14500 cents (naive join 24500)."
        ),
    ),
    "synth-ecom-141-v1": SnapshotSpec(
        snapshot_id="snap-synth-ecom-141-v1",
        scenario_name="synth-ecom-141-v1",
        as_of="2026-06-01T00:00:00+08:00",
        description=(
            "Contract v1.0 metamorphic 2026-05 141-CNY fixture (+400 cents refund on Order A -> 14100 cents)."
        ),
    ),
    "edge_cases_multimonth": SnapshotSpec(
        snapshot_id="snap-edge-cases-multimonth-v1",
        scenario_name="edge_cases_multimonth",
        as_of="2026-04-01T00:00:00+08:00",
        description=(
            "Multi-month (2026-01 to 2026-03), multi-channel fixture covering cross-month refund, "
            "partial refunds, voided/cancelled orders & refunds, duplicate idempotency_key events, "
            "missing partition in 2026-01, boundary timestamps, and zero-baseline channel in 2026-02."
        ),
    ),
    "demo_refund_driven": SnapshotSpec(
        snapshot_id="snap-demo-refund-driven-v1",
        scenario_name="demo_refund_driven",
        as_of="2026-04-01T00:00:00+08:00",
        description=(
            "Demo snapshot 1 (refund-driven): 2026-02 -> 2026-03 net sales drop 90000 -> 65000 cents "
            "(-25000) with flat paid sales (100000 -> 100000, delta 0) and app refund surge "
            "(10000 -> 35000, delta +25000). Refunds fully explain the drop."
        ),
    ),
    "demo_paid_driven": SnapshotSpec(
        snapshot_id="snap-demo-paid-driven-v1",
        scenario_name="demo_paid_driven",
        as_of="2026-04-01T00:00:00+08:00",
        description=(
            "Demo snapshot 2 (paid-driven): 2026-02 -> 2026-03 identical headline net sales drop "
            "90000 -> 65000 cents (-25000), driven by web paid decline (100000 -> 75000, delta -25000) "
            "with flat refunds (10000 -> 10000, delta 0). Refunds do NOT explain the drop."
        ),
    ),
    "demo_missing_data": SnapshotSpec(
        snapshot_id="snap-demo-missing-data-v1",
        scenario_name="demo_missing_data",
        as_of="2026-04-01T00:00:00+08:00",
        description=(
            "Demo snapshot 3 (missing-data): 2026-02 complete (90000 net), 2026-03 observed partial "
            "net 65000, but partitions 2026-03-20..2026-03-31 are missing. Attribution must halt."
        ),
    ),
    "ecom_50k_realistic": SnapshotSpec(
        snapshot_id="snap-ecom-50k-realistic-v1",
        scenario_name="ecom_50k_realistic",
        as_of="2026-04-01T00:00:00+08:00",
        description=(
            "Deterministic 50,000-paid-order realistic snapshot across 2026-01..2026-03 featuring "
            "5,900 multi-refund orders (2-3 succeeded refunds, +87,750,000 cents naive-JOIN inflation in 2026-03), "
            "1,000 cross-month refunds (3,000,000 cents cohort vs cashflow divergence), missing 2026-01-15 partition, "
            "refund-driven overall 2026-02->2026-03 drop (app product_defect surge), and web paid-driven decline."
        ),
    ),
}


def compute_file_sha256(path: str | Path) -> str:
    """Compute lowercase hex SHA-256 digest of a file's raw bytes."""
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _month_dates(year: int, month: int) -> list[str]:
    start = date(year, month, 1)
    end = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
    return [date.fromordinal(d).isoformat() for d in range(start.toordinal(), end.toordinal())]


def _populate_partitions(
    conn: sqlite3.Connection,
    year_months: Iterable[tuple[int, int]],
    *,
    missing_dates: set[str] | None = None,
    missing_note: str = "upstream_etl_partition_missing",
) -> None:
    missing = missing_dates or set()
    rows: list[tuple[str, str, str, str, int, str]] = []
    for y, m in year_months:
        for d_str in _month_dates(y, m):
            for tbl in ("orders", "payment_events", "refunds"):
                if d_str in missing:
                    rows.append((d_str, tbl, "__ALL__", "missing", 0, missing_note))
                else:
                    rows.append((d_str, tbl, "__ALL__", "complete", 1, ""))
    conn.executemany(
        "INSERT INTO data_partitions (partition_date, table_name, channel, status, row_count, note) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        rows,
    )


def _insert_order_with_payment(
    conn: sqlite3.Connection,
    *,
    order_id: str,
    paid_at: str,
    channel: str,
    region: str,
    category: str,
    paid_amount_cents: int,
    status: str = "paid",
    payment_status: str = "succeeded",
    ingested_at: str | None = None,
) -> None:
    ing = ingested_at or paid_at
    conn.execute(
        "INSERT INTO orders (order_id, paid_at, ingested_at, channel, region, category, status, paid_amount_cents, currency) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'CNY')",
        (order_id, paid_at, ing, channel, region, category, status, paid_amount_cents),
    )
    conn.execute(
        "INSERT INTO payment_events (event_id, idempotency_key, order_id, event_time, ingested_at, status, amount_cents, currency) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, 'CNY')",
        (f"PAY-{order_id}", f"idem-pay-{order_id}", order_id, paid_at, ing, payment_status, paid_amount_cents),
    )


def _insert_refund(
    conn: sqlite3.Connection,
    *,
    refund_id: str,
    order_id: str,
    refund_at: str,
    refund_amount_cents: int,
    reason: str,
    status: str = "succeeded",
    idempotency_key: str | None = None,
    ingested_at: str | None = None,
) -> None:
    ing = ingested_at or refund_at
    conn.execute(
        "INSERT INTO refunds (refund_id, idempotency_key, order_id, refund_at, ingested_at, status, refund_amount_cents, currency, reason) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, 'CNY', ?)",
        (
            refund_id,
            idempotency_key or f"idem-ref-{refund_id}",
            order_id,
            refund_at,
            ing,
            status,
            refund_amount_cents,
            reason,
        ),
    )


def _seed_bug_lock_145(
    conn: sqlite3.Connection,
    *,
    extra_refund_cents: int = 0,
    year: int = 2026,
    month: int = 3,
) -> None:
    ym = f"{year:04d}-{month:02d}"
    _populate_partitions(conn, [(year, month)])
    _insert_order_with_payment(
        conn,
        order_id="ORD-A",
        paid_at=f"{ym}-10T10:00:00+08:00",
        channel="app",
        region="east",
        category="electronics",
        paid_amount_cents=10000,
    )
    _insert_order_with_payment(
        conn,
        order_id="ORD-B",
        paid_at=f"{ym}-11T11:00:00+08:00",
        channel="web",
        region="north",
        category="electronics",
        paid_amount_cents=6000,
    )
    _insert_refund(
        conn,
        refund_id="REF-A1",
        order_id="ORD-A",
        refund_at=f"{ym}-12T10:00:00+08:00",
        refund_amount_cents=1000,
        reason="quality_issue",
    )
    _insert_refund(
        conn,
        refund_id="REF-A2",
        order_id="ORD-A",
        refund_at=f"{ym}-15T10:00:00+08:00",
        refund_amount_cents=500,
        reason="price_protection",
    )
    if extra_refund_cents > 0:
        _insert_refund(
            conn,
            refund_id="REF-A3",
            order_id="ORD-A",
            refund_at=f"{ym}-20T10:00:00+08:00",
            refund_amount_cents=extra_refund_cents,
            reason="partial_compensation",
        )


def _seed_edge_cases_multimonth(conn: sqlite3.Connection) -> None:
    _populate_partitions(
        conn,
        [(2026, 1), (2026, 2), (2026, 3)],
        missing_dates={"2026-01-15"},
        missing_note="jan_15_partition_missing",
    )

    # --- 2026-01 (incomplete partition on 2026-01-15) ---
    _insert_order_with_payment(
        conn,
        order_id="ORD-JAN-01",
        paid_at="2026-01-10T09:00:00+08:00",
        channel="app",
        region="east",
        category="apparel",
        paid_amount_cents=20000,
    )

    # --- 2026-02 ---
    # 1. Cross-month refund: paid 50000 in 2026-02, refunded 10000 in 2026-03
    _insert_order_with_payment(
        conn,
        order_id="ORD-FEB-XMONTH",
        paid_at="2026-02-25T14:00:00+08:00",
        channel="app",
        region="east",
        category="electronics",
        paid_amount_cents=50000,
    )
    _insert_refund(
        conn,
        refund_id="REF-MAR-XMONTH",
        order_id="ORD-FEB-XMONTH",
        refund_at="2026-03-05T10:30:00+08:00",
        refund_amount_cents=10000,
        reason="cross_month_return",
    )

    # 2. Partial multi-refund + duplicate idempotency_key events (payment & refund)
    _insert_order_with_payment(
        conn,
        order_id="ORD-FEB-PARTIAL",
        paid_at="2026-02-12T10:00:00+08:00",
        channel="web",
        region="north",
        category="home",
        paid_amount_cents=30000,
    )
    conn.execute(
        "INSERT INTO payment_events (event_id, idempotency_key, order_id, event_time, ingested_at, status, amount_cents, currency) "
        "VALUES ('PAY-ORD-FEB-PARTIAL-DUP', 'idem-pay-ORD-FEB-PARTIAL', 'ORD-FEB-PARTIAL', "
        "'2026-02-12T10:00:05+08:00', '2026-02-12T10:00:05+08:00', 'succeeded', 30000, 'CNY')"
    )
    _insert_refund(
        conn,
        refund_id="REF-FEB-P1",
        order_id="ORD-FEB-PARTIAL",
        refund_at="2026-02-14T11:00:00+08:00",
        refund_amount_cents=3000,
        reason="partial_damage",
        idempotency_key="idem-ref-feb-p1",
    )
    _insert_refund(
        conn,
        refund_id="REF-FEB-P1-DUP",
        order_id="ORD-FEB-PARTIAL",
        refund_at="2026-02-14T11:00:09+08:00",
        refund_amount_cents=3000,
        reason="partial_damage",
        idempotency_key="idem-ref-feb-p1",
    )
    _insert_refund(
        conn,
        refund_id="REF-FEB-P2",
        order_id="ORD-FEB-PARTIAL",
        refund_at="2026-02-16T15:00:00+08:00",
        refund_amount_cents=2000,
        reason="price_protection",
    )

    # 3. Voided / cancelled order and failed / cancelled refunds (must be excluded)
    _insert_order_with_payment(
        conn,
        order_id="ORD-FEB-VOID",
        paid_at="2026-02-18T12:00:00+08:00",
        channel="web",
        region="north",
        category="home",
        paid_amount_cents=40000,
        status="voided",
        payment_status="voided",
    )
    _insert_order_with_payment(
        conn,
        order_id="ORD-FEB-CANCEL",
        paid_at="2026-02-19T12:00:00+08:00",
        channel="app",
        region="east",
        category="home",
        paid_amount_cents=25000,
        status="cancelled",
        payment_status="failed",
    )
    _insert_refund(
        conn,
        refund_id="REF-FEB-FAILED",
        order_id="ORD-FEB-PARTIAL",
        refund_at="2026-02-20T12:00:00+08:00",
        refund_amount_cents=9000,
        reason="cancelled_claim",
        status="failed",
    )
    _insert_refund(
        conn,
        refund_id="REF-FEB-CANCELLED",
        order_id="ORD-FEB-PARTIAL",
        refund_at="2026-02-21T12:00:00+08:00",
        refund_amount_cents=7000,
        reason="withdrawn",
        status="cancelled",
    )

    # --- 2026-03 ---
    # Regular app & web orders + zero-baseline channel `mini_program` (0 in Feb, 15000 in Mar)
    _insert_order_with_payment(
        conn,
        order_id="ORD-MAR-APP",
        paid_at="2026-03-08T10:00:00+08:00",
        channel="app",
        region="east",
        category="electronics",
        paid_amount_cents=40000,
    )
    _insert_refund(
        conn,
        refund_id="REF-MAR-APP-1",
        order_id="ORD-MAR-APP",
        refund_at="2026-03-10T10:00:00+08:00",
        refund_amount_cents=4000,
        reason="quality_issue",
    )
    _insert_order_with_payment(
        conn,
        order_id="ORD-MAR-WEB",
        paid_at="2026-03-11T10:00:00+08:00",
        channel="web",
        region="north",
        category="home",
        paid_amount_cents=25000,
    )
    _insert_order_with_payment(
        conn,
        order_id="ORD-MAR-MINI-ZEROBASE",
        paid_at="2026-03-12T10:00:00+08:00",
        channel="mini_program",
        region="south",
        category="apparel",
        paid_amount_cents=15000,
    )
    # Exact right-boundary timestamp 2026-04-01T00:00:00+08:00 MUST NOT be in 2026-03 [start, end)
    _insert_order_with_payment(
        conn,
        order_id="ORD-APR-BOUNDARY",
        paid_at="2026-04-01T00:00:00+08:00",
        channel="app",
        region="east",
        category="electronics",
        paid_amount_cents=99900,
    )


def _seed_demo_refund_driven(conn: sqlite3.Connection) -> None:
    """2026-02 -> 2026-03: Paid 100000 -> 100000 (0), Refund 10000 -> 35000 (+25000), Net 90000 -> 65000 (-25000)."""
    _populate_partitions(conn, [(2026, 2), (2026, 3)])

    # 2026-02 baseline:
    # app: paid 50000, refund 5000 -> net 45000
    # web: paid 30000, refund 3000 -> net 27000
    # mini_program: paid 20000, refund 2000 -> net 18000
    # Total Feb: paid 100000, refund 10000, net 90000
    _insert_order_with_payment(
        conn, order_id="RD-FEB-APP-1", paid_at="2026-02-05T10:00:00+08:00",
        channel="app", region="east", category="electronics", paid_amount_cents=30000,
    )
    _insert_order_with_payment(
        conn, order_id="RD-FEB-APP-2", paid_at="2026-02-18T10:00:00+08:00",
        channel="app", region="south", category="electronics", paid_amount_cents=20000,
    )
    _insert_refund(
        conn, refund_id="RD-REF-FEB-APP-1", order_id="RD-FEB-APP-1",
        refund_at="2026-02-08T10:00:00+08:00", refund_amount_cents=5000, reason="size_mismatch",
    )

    _insert_order_with_payment(
        conn, order_id="RD-FEB-WEB-1", paid_at="2026-02-10T10:00:00+08:00",
        channel="web", region="north", category="home", paid_amount_cents=30000,
    )
    _insert_refund(
        conn, refund_id="RD-REF-FEB-WEB-1", order_id="RD-FEB-WEB-1",
        refund_at="2026-02-14T10:00:00+08:00", refund_amount_cents=3000, reason="size_mismatch",
    )

    _insert_order_with_payment(
        conn, order_id="RD-FEB-MINI-1", paid_at="2026-02-12T10:00:00+08:00",
        channel="mini_program", region="west", category="apparel", paid_amount_cents=20000,
    )
    _insert_refund(
        conn, refund_id="RD-REF-FEB-MINI-1", order_id="RD-FEB-MINI-1",
        refund_at="2026-02-15T10:00:00+08:00", refund_amount_cents=2000, reason="buyer_remorse",
    )

    # 2026-03 current:
    # app: paid 50000 (0), refund 30000 (+25000) -> net 20000 (-25000)
    # web: paid 30000 (0), refund 3000 (0) -> net 27000 (0)
    # mini_program: paid 20000 (0), refund 2000 (0) -> net 18000 (0)
    # Total Mar: paid 100000 (0), refund 35000 (+25000), net 65000 (-25000)
    _insert_order_with_payment(
        conn, order_id="RD-MAR-APP-1", paid_at="2026-03-05T10:00:00+08:00",
        channel="app", region="east", category="electronics", paid_amount_cents=30000,
    )
    _insert_order_with_payment(
        conn, order_id="RD-MAR-APP-2", paid_at="2026-03-18T10:00:00+08:00",
        channel="app", region="south", category="electronics", paid_amount_cents=20000,
    )
    # Multiple succeeded refunds on RD-MAR-APP-1 to exercise fan-out resistance in demo data too
    _insert_refund(
        conn, refund_id="RD-REF-MAR-APP-1A", order_id="RD-MAR-APP-1",
        refund_at="2026-03-07T10:00:00+08:00", refund_amount_cents=12000, reason="product_defect",
    )
    _insert_refund(
        conn, refund_id="RD-REF-MAR-APP-1B", order_id="RD-MAR-APP-1",
        refund_at="2026-03-09T10:00:00+08:00", refund_amount_cents=8000, reason="product_defect",
    )
    _insert_refund(
        conn, refund_id="RD-REF-MAR-APP-2A", order_id="RD-MAR-APP-2",
        refund_at="2026-03-20T10:00:00+08:00", refund_amount_cents=10000, reason="logistics_delay",
    )

    _insert_order_with_payment(
        conn, order_id="RD-MAR-WEB-1", paid_at="2026-03-10T10:00:00+08:00",
        channel="web", region="north", category="home", paid_amount_cents=30000,
    )
    _insert_refund(
        conn, refund_id="RD-REF-MAR-WEB-1", order_id="RD-MAR-WEB-1",
        refund_at="2026-03-14T10:00:00+08:00", refund_amount_cents=3000, reason="size_mismatch",
    )

    _insert_order_with_payment(
        conn, order_id="RD-MAR-MINI-1", paid_at="2026-03-12T10:00:00+08:00",
        channel="mini_program", region="west", category="apparel", paid_amount_cents=20000,
    )
    _insert_refund(
        conn, refund_id="RD-REF-MAR-MINI-1", order_id="RD-MAR-MINI-1",
        refund_at="2026-03-15T10:00:00+08:00", refund_amount_cents=2000, reason="buyer_remorse",
    )


def _seed_demo_paid_driven(conn: sqlite3.Connection) -> None:
    """2026-02 -> 2026-03: Paid 100000 -> 75000 (-25000), Refund 10000 -> 10000 (0), Net 90000 -> 65000 (-25000)."""
    _populate_partitions(conn, [(2026, 2), (2026, 3)])

    # 2026-02 baseline:
    # app: paid 30000, refund 3000 -> net 27000
    # web: paid 50000, refund 5000 -> net 45000
    # mini_program: paid 20000, refund 2000 -> net 18000
    # Total Feb: paid 100000, refund 10000, net 90000
    _insert_order_with_payment(
        conn, order_id="PD-FEB-APP-1", paid_at="2026-02-06T10:00:00+08:00",
        channel="app", region="east", category="electronics", paid_amount_cents=30000,
    )
    _insert_refund(
        conn, refund_id="PD-REF-FEB-APP-1", order_id="PD-FEB-APP-1",
        refund_at="2026-02-09T10:00:00+08:00", refund_amount_cents=3000, reason="size_mismatch",
    )

    _insert_order_with_payment(
        conn, order_id="PD-FEB-WEB-1", paid_at="2026-02-11T10:00:00+08:00",
        channel="web", region="north", category="home", paid_amount_cents=30000,
    )
    _insert_order_with_payment(
        conn, order_id="PD-FEB-WEB-2", paid_at="2026-02-20T10:00:00+08:00",
        channel="web", region="north", category="electronics", paid_amount_cents=20000,
    )
    _insert_refund(
        conn, refund_id="PD-REF-FEB-WEB-1", order_id="PD-FEB-WEB-1",
        refund_at="2026-02-15T10:00:00+08:00", refund_amount_cents=5000, reason="quality_issue",
    )

    _insert_order_with_payment(
        conn, order_id="PD-FEB-MINI-1", paid_at="2026-02-13T10:00:00+08:00",
        channel="mini_program", region="west", category="apparel", paid_amount_cents=20000,
    )
    _insert_refund(
        conn, refund_id="PD-REF-FEB-MINI-1", order_id="PD-FEB-MINI-1",
        refund_at="2026-02-16T10:00:00+08:00", refund_amount_cents=2000, reason="buyer_remorse",
    )

    # 2026-03 current:
    # app: paid 30000 (0), refund 3000 (0) -> net 27000 (0)
    # web: paid 25000 (-25000), refund 5000 (0) -> net 20000 (-25000)
    # mini_program: paid 20000 (0), refund 2000 (0) -> net 18000 (0)
    # Total Mar: paid 75000 (-25000), refund 10000 (0), net 65000 (-25000)
    _insert_order_with_payment(
        conn, order_id="PD-MAR-APP-1", paid_at="2026-03-06T10:00:00+08:00",
        channel="app", region="east", category="electronics", paid_amount_cents=30000,
    )
    _insert_refund(
        conn, refund_id="PD-REF-MAR-APP-1", order_id="PD-MAR-APP-1",
        refund_at="2026-03-09T10:00:00+08:00", refund_amount_cents=3000, reason="size_mismatch",
    )

    _insert_order_with_payment(
        conn, order_id="PD-MAR-WEB-1", paid_at="2026-03-11T10:00:00+08:00",
        channel="web", region="north", category="home", paid_amount_cents=25000,
    )
    _insert_refund(
        conn, refund_id="PD-REF-MAR-WEB-1", order_id="PD-MAR-WEB-1",
        refund_at="2026-03-15T10:00:00+08:00", refund_amount_cents=5000, reason="quality_issue",
    )

    _insert_order_with_payment(
        conn, order_id="PD-MAR-MINI-1", paid_at="2026-03-13T10:00:00+08:00",
        channel="mini_program", region="west", category="apparel", paid_amount_cents=20000,
    )
    _insert_refund(
        conn, refund_id="PD-REF-MAR-MINI-1", order_id="PD-MAR-MINI-1",
        refund_at="2026-03-16T10:00:00+08:00", refund_amount_cents=2000, reason="buyer_remorse",
    )


def _seed_demo_missing_data(conn: sqlite3.Connection) -> None:
    """2026-02 complete (90000 net); 2026-03 observed partial 65000 net, missing 2026-03-20..2026-03-31."""
    missing = {f"2026-03-{day:02d}" for day in range(20, 32)}
    _populate_partitions(
        conn,
        [(2026, 2), (2026, 3)],
        missing_dates=missing,
        missing_note="mar_late_partitions_missing_etl_lag",
    )

    # 2026-02 full month: paid 100000, refund 10000, net 90000
    _insert_order_with_payment(
        conn, order_id="MD-FEB-APP-1", paid_at="2026-02-08T10:00:00+08:00",
        channel="app", region="east", category="electronics", paid_amount_cents=50000,
    )
    _insert_refund(
        conn, refund_id="MD-REF-FEB-APP-1", order_id="MD-FEB-APP-1",
        refund_at="2026-02-12T10:00:00+08:00", refund_amount_cents=5000, reason="size_mismatch",
    )
    _insert_order_with_payment(
        conn, order_id="MD-FEB-WEB-1", paid_at="2026-02-15T10:00:00+08:00",
        channel="web", region="north", category="home", paid_amount_cents=30000,
    )
    _insert_refund(
        conn, refund_id="MD-REF-FEB-WEB-1", order_id="MD-FEB-WEB-1",
        refund_at="2026-02-18T10:00:00+08:00", refund_amount_cents=3000, reason="quality_issue",
    )
    _insert_order_with_payment(
        conn, order_id="MD-FEB-MINI-1", paid_at="2026-02-17T10:00:00+08:00",
        channel="mini_program", region="west", category="apparel", paid_amount_cents=20000,
    )
    _insert_refund(
        conn, refund_id="MD-REF-FEB-MINI-1", order_id="MD-FEB-MINI-1",
        refund_at="2026-02-19T10:00:00+08:00", refund_amount_cents=2000, reason="buyer_remorse",
    )

    # 2026-03 partial data (only 2026-03-01..2026-03-19 ingested): observed paid 75000, refund 10000, net 65000
    _insert_order_with_payment(
        conn, order_id="MD-MAR-APP-1", paid_at="2026-03-08T10:00:00+08:00",
        channel="app", region="east", category="electronics", paid_amount_cents=35000,
    )
    _insert_refund(
        conn, refund_id="MD-REF-MAR-APP-1", order_id="MD-MAR-APP-1",
        refund_at="2026-03-10T10:00:00+08:00", refund_amount_cents=5000, reason="size_mismatch",
    )
    _insert_order_with_payment(
        conn, order_id="MD-MAR-WEB-1", paid_at="2026-03-12T10:00:00+08:00",
        channel="web", region="north", category="home", paid_amount_cents=25000,
    )
    _insert_refund(
        conn, refund_id="MD-REF-MAR-WEB-1", order_id="MD-MAR-WEB-1",
        refund_at="2026-03-14T10:00:00+08:00", refund_amount_cents=3000, reason="quality_issue",
    )
    _insert_order_with_payment(
        conn, order_id="MD-MAR-MINI-1", paid_at="2026-03-15T10:00:00+08:00",
        channel="mini_program", region="west", category="apparel", paid_amount_cents=15000,
    )
    _insert_refund(
        conn, refund_id="MD-REF-MAR-MINI-1", order_id="MD-MAR-MINI-1",
        refund_at="2026-03-16T10:00:00+08:00", refund_amount_cents=2000, reason="buyer_remorse",
    )


def _seed_ecom_50k_realistic(conn: sqlite3.Connection) -> None:
    """Populate 50,000 deterministic paid orders across 2026-01..2026-03 via bulk executemany."""
    _populate_partitions(
        conn,
        [(2026, 1), (2026, 2), (2026, 3)],
        missing_dates={"2026-01-15"},
        missing_note="jan_15_partition_missing",
    )

    jan_dates = [d for d in _month_dates(2026, 1) if d != "2026-01-15"]
    feb_dates = _month_dates(2026, 2)
    mar_dates = _month_dates(2026, 3)
    regions = ("east", "north", "south", "west")
    categories_cycle = ("electronics", "apparel", "home")

    order_rows: list[tuple[str, str, str, str, str, str, str, int, str]] = []
    payment_rows: list[tuple[str, str, str, str, str, str, int, str]] = []
    refund_rows: list[tuple[str, str, str, str, str, str, int, str, str]] = []

    def _add_order(
        order_id: str,
        dates: list[str],
        idx: int,
        channel: str,
        category: str,
        paid_cents: int,
    ) -> int:
        day_idx = idx % len(dates)
        paid_at = f"{dates[day_idx]}T{8 + (idx % 12):02d}:{(idx // 12) % 60:02d}:{idx % 60:02d}+08:00"
        region = regions[idx % 4]
        order_rows.append(
            (order_id, paid_at, paid_at, channel, region, category, "paid", paid_cents, "CNY")
        )
        payment_rows.append(
            (f"PAY-{order_id}", f"idem-pay-{order_id}", order_id, paid_at, paid_at, "succeeded", paid_cents, "CNY")
        )
        return day_idx

    def _add_refund(
        order_id: str,
        seq_no: int,
        refund_date: str,
        hour: int,
        idx: int,
        amount_cents: int,
        reason: str,
        status: str = "succeeded",
    ) -> None:
        ref_id = f"REF-{order_id}-{seq_no}"
        ref_at = f"{refund_date}T{hour:02d}:{idx % 60:02d}:{(seq_no * 10 + idx % 10) % 60:02d}+08:00"
        refund_rows.append(
            (ref_id, f"idem-ref-{order_id}-{seq_no}", order_id, ref_at, ref_at, status, amount_cents, "CNY", reason)
        )

    # --- 2026-01: 10,000 paid orders (missing partition 2026-01-15) ---
    for ch, ch_code, count, ref_count, reason in (
        ("app", "APP", 5_000, 500, "size_mismatch"),
        ("web", "WEB", 3_000, 300, "quality_issue"),
        ("mini_program", "MINI", 2_000, 200, "buyer_remorse"),
    ):
        for i in range(count):
            oid = f"E50K-2601-{ch_code}-{i:05d}"
            day_idx = _add_order(oid, jan_dates, i, ch, categories_cycle[i % 3], 10_000)
            if i < ref_count:
                _add_refund(oid, 1, jan_dates[day_idx], 20, i, 2_000, reason)

    # --- 2026-02: 20,000 paid orders (complete 28 days) ---
    # 2026-02 app: 10,000 orders @ 12,000 cents = 120,000,000 paid;
    #   cohort refund 5,000,000 (1.2M same-mo + 0.8M multi-ref + 3.0M cross-month into Mar)
    for i in range(10_000):
        oid = f"E50K-2602-APP-{i:05d}"
        cat = "electronics" if i < 5_000 else ("apparel" if i < 8_000 else "home")
        day_idx = _add_order(oid, feb_dates, i, "app", cat, 12_000)
        if i < 600:
            _add_refund(oid, 1, feb_dates[day_idx], 20, i, 2_000, "size_mismatch")
        elif i < 1_000:
            _add_refund(oid, 1, feb_dates[day_idx], 20, i, 1_500, "product_defect")
            _add_refund(oid, 2, feb_dates[min(day_idx + 1, len(feb_dates) - 1)], 21, i, 500, "price_protection")
        elif i < 2_000:
            # Cross-month refund settled in 2026-03 -> cohort vs cashflow divergence = 3,000,000 cents
            _add_refund(oid, 1, mar_dates[4 + (i % 10)], 10 + (i % 8), i, 3_000, "cross_month_return")

    # 2026-02 web: 6,000 orders -> 75,000,000 paid; 2,000,000 refund (all same-month) -> 73,000,000 net
    for i in range(6_000):
        oid = f"E50K-2602-WEB-{i:05d}"
        if i < 3_000:
            cat, paid = "electronics", 15_000
        elif i < 5_000:
            cat, paid = "home", 10_000
        else:
            cat, paid = "apparel", 10_000
        day_idx = _add_order(oid, feb_dates, i, "web", cat, paid)
        if i < 500:
            _add_refund(oid, 1, feb_dates[day_idx], 20, i, 3_000, "quality_issue")
        elif i < 750:
            _add_refund(oid, 1, feb_dates[day_idx], 20, i, 1_200, "quality_issue")
            _add_refund(oid, 2, feb_dates[min(day_idx + 1, len(feb_dates) - 1)], 21, i, 800, "logistics_delay")

    # 2026-02 mini_program: 4,000 orders @ 10,000 cents = 40,000,000 paid; 1,000,000 refund -> 39,000,000 net
    for i in range(4_000):
        oid = f"E50K-2602-MINI-{i:05d}"
        cat = "apparel" if i < 2_000 else ("home" if i < 3_000 else "electronics")
        day_idx = _add_order(oid, feb_dates, i, "mini_program", cat, 10_000)
        if i < 500:
            _add_refund(oid, 1, feb_dates[day_idx], 20, i, 2_000, "buyer_remorse")

    # --- 2026-03: 20,000 paid orders (complete 31 days) ---
    # 2026-03 app: 10,000 orders @ 12,000 cents = 120,000,000 paid;
    #   refund surge to 30,000,000 (+25,000,000 vs Feb), with 2,000 triple-refund & 3,000 double-refund orders
    for i in range(10_000):
        oid = f"E50K-2603-APP-{i:05d}"
        cat = "electronics" if i < 5_000 else ("apparel" if i < 8_000 else "home")
        day_idx = _add_order(oid, mar_dates, i, "app", cat, 12_000)
        if i < 2_000:
            _add_refund(oid, 1, mar_dates[day_idx], 20, i, 3_000, "product_defect")
            _add_refund(oid, 2, mar_dates[min(day_idx + 1, len(mar_dates) - 1)], 21, i, 2_000, "product_defect")
            _add_refund(oid, 3, mar_dates[min(day_idx + 2, len(mar_dates) - 1)], 22, i, 1_000, "logistics_delay")
        elif i < 5_000:
            _add_refund(oid, 1, mar_dates[day_idx], 20, i, 3_000, "product_defect")
            _add_refund(oid, 2, mar_dates[min(day_idx + 1, len(mar_dates) - 1)], 21, i, 1_000, "price_protection")
        elif i < 7_000:
            _add_refund(oid, 1, mar_dates[day_idx], 20, i, 3_000, "logistics_delay")
        elif i < 7_200:
            _add_refund(oid, 1, mar_dates[day_idx], 20, i, 5_000, "withdrawn", status="cancelled")
        elif i < 7_400:
            _add_refund(oid, 1, mar_dates[day_idx], 20, i, 5_000, "gateway_error", status="failed")

    # 2026-03 web: 5,000 orders -> 60,000,000 paid (-15,000,000 in electronics); 2,000,000 refund (flat) -> 58,000,000 net
    for i in range(5_000):
        oid = f"E50K-2603-WEB-{i:05d}"
        if i < 2_000:
            cat, paid = "electronics", 15_000
        elif i < 4_000:
            cat, paid = "home", 10_000
        else:
            cat, paid = "apparel", 10_000
        day_idx = _add_order(oid, mar_dates, i, "web", cat, paid)
        if i < 500:
            _add_refund(oid, 1, mar_dates[day_idx], 20, i, 3_000, "quality_issue")
        elif i < 750:
            _add_refund(oid, 1, mar_dates[day_idx], 20, i, 1_200, "quality_issue")
            _add_refund(oid, 2, mar_dates[min(day_idx + 1, len(mar_dates) - 1)], 21, i, 800, "logistics_delay")

    # 2026-03 mini_program: 5,000 orders @ 10,000 cents = 50,000,000 paid (+10,000,000); 1,000,000 refund -> 49,000,000 net
    for i in range(5_000):
        oid = f"E50K-2603-MINI-{i:05d}"
        cat = "apparel" if i < 2_500 else ("home" if i < 4_000 else "electronics")
        day_idx = _add_order(oid, mar_dates, i, "mini_program", cat, 10_000)
        if i < 500:
            _add_refund(oid, 1, mar_dates[day_idx], 20, i, 2_000, "buyer_remorse")

    conn.executemany(
        "INSERT INTO orders (order_id, paid_at, ingested_at, channel, region, category, status, paid_amount_cents, currency) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        order_rows,
    )
    conn.executemany(
        "INSERT INTO payment_events (event_id, idempotency_key, order_id, event_time, ingested_at, status, amount_cents, currency) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        payment_rows,
    )
    conn.executemany(
        "INSERT INTO refunds (refund_id, idempotency_key, order_id, refund_at, ingested_at, status, refund_amount_cents, currency, reason) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        refund_rows,
    )


def build_snapshot(scenario: str, db_path: str | Path) -> BuiltSnapshot:
    """Create a fresh, deterministic, sealed SQLite snapshot at db_path for the named scenario."""
    if scenario not in SNAPSHOT_CATALOG:
        raise ValueError(f"Unknown scenario {scenario!r}. Available: {sorted(SNAPSHOT_CATALOG)}")

    spec = SNAPSHOT_CATALOG[scenario]
    target = Path(db_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        target.unlink()

    conn = sqlite3.connect(str(target))
    try:
        conn.execute("PRAGMA journal_mode = DELETE;")
        conn.executescript(SCHEMA_SQL)
        conn.execute(
            "INSERT INTO snapshot_meta "
            "(snapshot_id, scenario_name, as_of, created_at, timezone, currency, generator_version, description) "
            "VALUES (?, ?, ?, ?, 'Asia/Shanghai', 'CNY', ?, ?)",
            (
                spec.snapshot_id,
                spec.scenario_name,
                spec.as_of,
                "2026-04-01T00:00:00+08:00",
                GENERATOR_VERSION,
                spec.description,
            ),
        )
        if scenario == "bug_lock_145":
            _seed_bug_lock_145(conn, extra_refund_cents=0, year=2026, month=3)
        elif scenario == "bug_lock_141":
            _seed_bug_lock_145(conn, extra_refund_cents=400, year=2026, month=3)
        elif scenario == "synth-ecom-145-v1":
            _seed_bug_lock_145(conn, extra_refund_cents=0, year=2026, month=5)
        elif scenario == "synth-ecom-141-v1":
            _seed_bug_lock_145(conn, extra_refund_cents=400, year=2026, month=5)
        elif scenario == "edge_cases_multimonth":
            _seed_edge_cases_multimonth(conn)
        elif scenario == "demo_refund_driven":
            _seed_demo_refund_driven(conn)
        elif scenario == "demo_paid_driven":
            _seed_demo_paid_driven(conn)
        elif scenario == "demo_missing_data":
            _seed_demo_missing_data(conn)
        elif scenario == "ecom_50k_realistic":
            _seed_ecom_50k_realistic(conn)
        else:  # pragma: no cover - guarded above
            raise ValueError(f"Unhandled scenario: {scenario}")
        conn.commit()
    finally:
        conn.close()

    return BuiltSnapshot(spec=spec, path=target, sha256=compute_file_sha256(target))


def build_all_snapshots(output_dir: str | Path) -> dict[str, BuiltSnapshot]:
    """Generate every registered synthetic SQLite snapshot into output_dir."""
    root = Path(output_dir)
    root.mkdir(parents=True, exist_ok=True)
    built: dict[str, BuiltSnapshot] = {}
    for scenario in SNAPSHOT_CATALOG:
        out_path = root / f"{scenario}.sqlite"
        built[scenario] = build_snapshot(scenario, out_path)
    return built
