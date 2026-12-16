"""Trusted access scope, row-level filtering, and query budget policies."""

from __future__ import annotations

from dataclasses import dataclass
from pydantic import BaseModel, ConfigDict, Field

from data_agent.metrics import ALLOWED_DIMENSIONS, ALLOWED_SCOPES, METRIC_DEFINITIONS


class AccessScope(BaseModel):
    """Application-bound authorization scope (never self-granted by caller questions)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    scope_ref: str
    policy_version: str = "1"
    allowed_channels: tuple[str, ...] | None = None  # None means all channels allowed
    allowed_dimensions: tuple[str, ...] = tuple(sorted(ALLOWED_DIMENSIONS))
    allowed_metrics: tuple[str, ...] = tuple(sorted(METRIC_DEFINITIONS))
    granted_scopes: tuple[str, ...] = tuple(sorted(ALLOWED_SCOPES))
    max_span_months: int = Field(default=13, ge=1, le=36)
    max_groups: int = Field(default=200, ge=1, le=1000)

    def has_scopes(self, required: tuple[str, ...]) -> bool:
        granted = set(self.granted_scopes)
        return all(s in granted for s in required)

    def is_metric_allowed(self, metric_id: str) -> bool:
        return metric_id in self.allowed_metrics

    def is_dimension_allowed(self, dimension: str) -> bool:
        return dimension in self.allowed_dimensions

    def is_channel_allowed(self, channel: str) -> bool:
        if self.allowed_channels is None:
            return True
        return channel in self.allowed_channels


TRUSTED_SCOPES: dict[str, AccessScope] = {
    "scope-all": AccessScope(scope_ref="scope-all"),
    "fixture-all": AccessScope(scope_ref="fixture-all"),
    "scope-app-only": AccessScope(
        scope_ref="scope-app-only",
        allowed_channels=("app",),
    ),
    "scope-web-only": AccessScope(
        scope_ref="scope-web-only",
        allowed_channels=("web",),
    ),
    "scope-sales-only": AccessScope(
        scope_ref="scope-sales-only",
        allowed_metrics=("paid_sales@1",),
        granted_scopes=("analytics:sales:read", "analytics:meta:read"),
    ),
    "scope-no-access": AccessScope(
        scope_ref="scope-no-access",
        allowed_channels=(),
        allowed_dimensions=(),
        allowed_metrics=(),
        granted_scopes=(),
    ),
}


def resolve_trusted_scope(scope_ref: str) -> AccessScope:
    """Resolve an application-trusted scope reference. Unknown scopes fail closed."""
    if scope_ref not in TRUSTED_SCOPES:
        raise PermissionError(f"Unknown or untrusted scope_ref: {scope_ref!r}")
    return TRUSTED_SCOPES[scope_ref]


class BudgetPolicy(BaseModel):
    """Execution budget limits for a single Run."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    budget_ref: str = "default-m1"
    max_tool_calls: int = Field(default=8, ge=1, le=50)
    max_model_calls: int = Field(default=9, ge=1, le=50)
    query_timeout_ms: int = Field(default=2000, ge=1, le=60000)
    run_timeout_ms: int = Field(default=45000, ge=100, le=300000)
    max_groups: int = Field(default=200, ge=1, le=1000)


TRUSTED_BUDGETS: dict[str, BudgetPolicy] = {
    "default-m1": BudgetPolicy(budget_ref="default-m1"),
    "tight-budget": BudgetPolicy(budget_ref="tight-budget", max_tool_calls=2, max_model_calls=3),
    "fast-timeout": BudgetPolicy(budget_ref="fast-timeout", query_timeout_ms=10),
}


def resolve_budget_policy(budget_ref: str | None) -> BudgetPolicy:
    if not budget_ref:
        return TRUSTED_BUDGETS["default-m1"]
    if budget_ref not in TRUSTED_BUDGETS:
        raise ValueError(f"Unknown budget_ref: {budget_ref!r}")
    return TRUSTED_BUDGETS[budget_ref]


class BudgetExceededError(RuntimeError):
    """Raised when a Run exceeds its physical tool or model attempt budget."""

    def __init__(self, kind: str, used: int, limit: int) -> None:
        self.kind = kind
        self.used = used
        self.limit = limit
        super().__init__(f"Budget exceeded for {kind}: {used}/{limit}")


@dataclass
class BudgetTracker:
    """Mutable per-Run counter accounting by physical attempts."""

    policy: BudgetPolicy
    physical_tool_attempts: int = 0
    logical_tool_calls: int = 0
    model_attempts: int = 0

    def reserve_tool_attempt(self, *, is_retry: bool = False) -> None:
        if self.physical_tool_attempts >= self.policy.max_tool_calls:
            raise BudgetExceededError(
                "tool_calls", self.physical_tool_attempts, self.policy.max_tool_calls
            )
        self.physical_tool_attempts += 1
        if not is_retry:
            self.logical_tool_calls += 1

    def reserve_model_attempt(self) -> None:
        if self.model_attempts >= self.policy.max_model_calls:
            raise BudgetExceededError(
                "model_calls", self.model_attempts, self.policy.max_model_calls
            )
        self.model_attempts += 1

    def to_usage_dict(self) -> dict[str, int]:
        return {
            "tool_calls": self.physical_tool_attempts,
            "logical_tool_calls": self.logical_tool_calls,
            "model_calls": self.model_attempts,
        }
