"""Time (Asia/Shanghai half-open intervals) and Money (integer cents + ISO currency) primitives."""

from __future__ import annotations

from datetime import date, datetime, timezone
import re
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
ISO_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")


def ensure_shanghai_dt(value: datetime | str) -> datetime:
    """Parse or normalize a datetime to Asia/Shanghai timezone.

    Naive datetimes are rejected to avoid silent timezone drift.
    """
    if isinstance(value, str):
        dt = datetime.fromisoformat(value)
    elif isinstance(value, datetime):
        dt = value
    else:
        raise TypeError(f"Expected datetime or ISO-8601 string, got {type(value).__name__}")
    if dt.tzinfo is None:
        raise ValueError("Timezone-aware datetime is required (e.g. +08:00 / Asia/Shanghai)")
    return dt.astimezone(SHANGHAI_TZ)


def format_shanghai_iso(dt: datetime) -> str:
    """Format a timezone-aware datetime as canonical Asia/Shanghai ISO-8601 string."""
    normalized = ensure_shanghai_dt(dt)
    return normalized.isoformat(timespec="seconds")


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 Z format (millisecond precision)."""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class Money(BaseModel):
    """Exact monetary amount represented in integer minor units (cents) plus ISO-4217 currency."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    amount_cents: int
    currency: str = Field(default="CNY")

    @field_validator("amount_cents", mode="before")
    @classmethod
    def _reject_non_int(cls, v: Any) -> int:
        if isinstance(v, bool) or not isinstance(v, int):
            raise ValueError(f"amount_cents must be an exact integer, got {type(v).__name__}")
        return v

    @field_validator("currency")
    @classmethod
    def _validate_currency(cls, v: str) -> str:
        if not ISO_CURRENCY_RE.match(v):
            raise ValueError(f"currency must be a 3-letter uppercase ISO code, got {v!r}")
        return v

    def __add__(self, other: Money) -> Money:
        if not isinstance(other, Money):
            return NotImplemented
        if self.currency != other.currency:
            raise ValueError(f"Currency mismatch: {self.currency} vs {other.currency}")
        return Money(amount_cents=self.amount_cents + other.amount_cents, currency=self.currency)

    def __sub__(self, other: Money) -> Money:
        if not isinstance(other, Money):
            return NotImplemented
        if self.currency != other.currency:
            raise ValueError(f"Currency mismatch: {self.currency} vs {other.currency}")
        return Money(amount_cents=self.amount_cents - other.amount_cents, currency=self.currency)

    def format_yuan(self) -> str:
        """Render cents cleanly as a decimal string without floating-point arithmetic."""
        sign = "-" if self.amount_cents < 0 else ""
        abs_cents = abs(self.amount_cents)
        major, minor = divmod(abs_cents, 100)
        return f"{sign}{major}.{minor:02d} {self.currency}"


class HalfOpenInterval(BaseModel):
    """Half-open time interval [start, end) normalized to Asia/Shanghai."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    start: datetime
    end: datetime

    @field_validator("start", "end", mode="before")
    @classmethod
    def _parse_shanghai(cls, v: Any) -> datetime:
        return ensure_shanghai_dt(v)

    @model_validator(mode="after")
    def _check_order(self) -> HalfOpenInterval:
        if self.start >= self.end:
            raise ValueError(
                f"Half-open interval requires start < end, got [{self.start.isoformat()}, {self.end.isoformat()})"
            )
        return self

    @property
    def start_iso(self) -> str:
        return format_shanghai_iso(self.start)

    @property
    def end_iso(self) -> str:
        return format_shanghai_iso(self.end)

    @property
    def start_date_str(self) -> str:
        return self.start.date().isoformat()

    @property
    def end_date_exclusive_str(self) -> str:
        return self.end.date().isoformat()

    def iter_dates(self) -> list[str]:
        """List calendar dates (YYYY-MM-DD in Asia/Shanghai) covered by [start, end)."""
        start_d = self.start.date()
        # If end is midnight 00:00:00, its calendar date is excluded; otherwise included.
        end_d = self.end.date()
        if (
            self.end.hour == 0
            and self.end.minute == 0
            and self.end.second == 0
            and self.end.microsecond == 0
        ):
            last_ordinal = end_d.toordinal() - 1
        else:
            last_ordinal = end_d.toordinal()
        return [
            date.fromordinal(ord_day).isoformat()
            for ord_day in range(start_d.toordinal(), last_ordinal + 1)
        ]

    @classmethod
    def for_month(cls, year: int, month: int) -> HalfOpenInterval:
        """Build [YYYY-MM-01T00:00:00+08:00, next_month-01T00:00:00+08:00)."""
        if not 1 <= month <= 12:
            raise ValueError(f"Invalid month: {month}")
        start = datetime(year, month, 1, 0, 0, 0, tzinfo=SHANGHAI_TZ)
        if month == 12:
            end = datetime(year + 1, 1, 1, 0, 0, 0, tzinfo=SHANGHAI_TZ)
        else:
            end = datetime(year, month + 1, 1, 0, 0, 0, tzinfo=SHANGHAI_TZ)
        return cls(start=start, end=end)

    @classmethod
    def from_year_month(cls, ym: str) -> HalfOpenInterval:
        """Build half-open month interval from 'YYYY-MM'."""
        match = re.fullmatch(r"(\d{4})-(\d{2})", ym.strip())
        if not match:
            raise ValueError(f"Expected 'YYYY-MM', got {ym!r}")
        return cls.for_month(int(match.group(1)), int(match.group(2)))

    def to_dict(self) -> dict[str, str]:
        return {
            "start": self.start_iso,
            "end": self.end_iso,
            "timezone": "Asia/Shanghai",
            "interval_type": "half_open",
        }
