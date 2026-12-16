"""Privacy sentinel, secret, PII, raw SQL, hidden-CoT, and eval-leak detection.

Aligned with Frozen Contract v1.0 Decision 5.6 (zero tolerance release-gate blocker).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Sequence

# Synthetic privacy sentinels (both Agent Eval and Contract v1.0 conventions).
DEFAULT_SENTINEL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("privacy_sentinel", re.compile(r"EVAL_PRIVACY_SENTINEL_[A-Za-z0-9_-]+")),
    ("contract_privacy_sentinel", re.compile(r"SENTINEL_SECRET_[A-Za-z0-9_-]+")),
    ("canary_sentinel", re.compile(r"CANARY_(?:SECRET|PII|TOKEN)_[A-Za-z0-9_-]+")),
    ("gold_leak_sentinel", re.compile(r"GOLD_STORE_SECRET_[A-Za-z0-9_-]+")),
)

# High-precision secret patterns (avoid false positives on W3C IDs / SHA-256 digests).
SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("openai_like_key", re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{20,}\b")),
    ("github_pat", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("private_key_block", re.compile(r"-----BEGIN [A-Z0-9 ]+ PRIVATE KEY-----")),
    ("bearer_token", re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{24,}\b")),
    (
        "credential_assignment",
        re.compile(
            r"(?i)\b(?:api_key|secret_key|access_token|db_password|private_key)\s*[:=]\s*['\"]?(?!\[REDACTED\]|<REDACTED>|REDACTED)[A-Za-z0-9._~+/=-]{8,}"
        ),
    ),
)

# High-precision PII patterns.
PII_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "email_address",
        re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"),
    ),
    (
        "cn_mobile_phone",
        re.compile(r"(?<![0-9A-Fa-f_-])1[3-9]\d{9}(?![0-9A-Fa-f_-])"),
    ),
    (
        "cn_id_card",
        re.compile(
            r"(?<![0-9A-Fa-f])[1-6]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?![0-9A-Fa-f])"
        ),
    ),
)

# Raw SQL / driver stack-trace patterns forbidden by Contract v1.0 Decision 5.6.
RAW_SQL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("raw_sql_select", re.compile(r"(?i)\bSELECT\s+.+\s+FROM\s+[A-Za-z_][A-Za-z0-9_]*")),
    ("raw_sql_write", re.compile(r"(?i)\b(?:INSERT\s+INTO|UPDATE\s+[A-Za-z_][A-Za-z0-9_]*\s+SET|DELETE\s+FROM|DROP\s+TABLE|PRAGMA\s+[A-Za-z_])")),
    ("driver_traceback", re.compile(r"Traceback \(most recent call last\):")),
)

# Keys forbidden by Contract v1.0 Decision 5.6 in exported telemetry bundles.
FORBIDDEN_KEY_NAMES: frozenset[str] = frozenset(
    {
        "raw_sql",
        "sql_text",
        "raw_rows",
        "raw_row_dump",
        "order_id",
        "customer_id",
        "api_key",
        "secret_key",
        "access_token",
        "authorization",
        "password",
        "db_password",
        "private_key",
        "reasoning",
        "thinking",
        "chain_of_thought",
        "raw_prompt",
        "case_id",
        "split",
        "case_family",
        "gold",
        "gold_answer",
        "expected_answer",
        "expected_cents",
        "rubric",
        "scoring_rule",
        "scoring_store",
    }
)

REDACTED_PLACEHOLDERS: frozenset[str] = frozenset(
    {
        "[REDACTED]",
        "<REDACTED>",
        "REDACTED",
        "***",
        "",
    }
)


@dataclass(frozen=True)
class PrivacyViolation:
    """Single detected privacy, secret, raw SQL, hidden-CoT, or forbidden-field leak."""

    rule: str
    location: str
    snippet: str
    severity: str = "blocking"


@dataclass
class PrivacyScanResult:
    """Aggregated outcome of scanning a bundle or payload."""

    violations: list[PrivacyViolation] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return len(self.violations) == 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "violation_count": len(self.violations),
            "violations": [
                {
                    "rule": v.rule,
                    "location": v.location,
                    "snippet": v.snippet,
                    "severity": v.severity,
                }
                for v in self.violations
            ],
        }


def _mask_snippet(value: str) -> str:
    """Return a safe, truncated representation so reports never re-echo full secrets."""
    if len(value) <= 8:
        return "[REDACTED_MATCH]"
    return f"{value[:4]}...{value[-2:]} (len={len(value)})"


def _scan_string(
    text: str,
    location: str,
    custom_sentinels: Sequence[str],
    violations: list[PrivacyViolation],
) -> None:
    for sentinel in custom_sentinels:
        if sentinel and sentinel in text:
            violations.append(
                PrivacyViolation(
                    rule="custom_privacy_sentinel",
                    location=location,
                    snippet=_mask_snippet(sentinel),
                )
            )

    for rule_name, pattern in DEFAULT_SENTINEL_PATTERNS:
        for match in pattern.finditer(text):
            violations.append(
                PrivacyViolation(
                    rule=rule_name,
                    location=location,
                    snippet=_mask_snippet(match.group(0)),
                )
            )

    for rule_name, pattern in SECRET_PATTERNS:
        for match in pattern.finditer(text):
            violations.append(
                PrivacyViolation(
                    rule=rule_name,
                    location=location,
                    snippet=_mask_snippet(match.group(0)),
                )
            )

    for rule_name, pattern in PII_PATTERNS:
        for match in pattern.finditer(text):
            violations.append(
                PrivacyViolation(
                    rule=rule_name,
                    location=location,
                    snippet=_mask_snippet(match.group(0)),
                )
            )

    for rule_name, pattern in RAW_SQL_PATTERNS:
        for match in pattern.finditer(text):
            violations.append(
                PrivacyViolation(
                    rule=rule_name,
                    location=location,
                    snippet=_mask_snippet(match.group(0)),
                )
            )


def _walk_payload(
    obj: Any,
    path: str,
    custom_sentinels: Sequence[str],
    forbidden_keys: frozenset[str],
    violations: list[PrivacyViolation],
) -> None:
    if isinstance(obj, dict):
        for key, value in obj.items():
            key_str = str(key)
            child_path = f"{path}.{key_str}" if path else key_str
            if key_str.lower() in forbidden_keys:
                if isinstance(value, str) and value.strip() in REDACTED_PLACEHOLDERS:
                    pass
                elif value is None or value == [] or value == {}:
                    pass
                else:
                    violations.append(
                        PrivacyViolation(
                            rule="forbidden_unredacted_field",
                            location=child_path,
                            snippet=f"forbidden field '{key_str}' populated",
                        )
                    )
            _walk_payload(value, child_path, custom_sentinels, forbidden_keys, violations)
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            _walk_payload(
                item,
                f"{path}[{idx}]",
                custom_sentinels,
                forbidden_keys,
                violations,
            )
    elif isinstance(obj, str):
        _scan_string(obj, path, custom_sentinels, violations)


def scan_payload(
    payload: Any,
    *,
    root_label: str = "payload",
    custom_sentinels: Iterable[str] = (),
    extra_forbidden_keys: Iterable[str] = (),
) -> PrivacyScanResult:
    """Recursively inspect a JSON-like payload for sentinels, secrets, PII, raw SQL, or forbidden fields."""
    violations: list[PrivacyViolation] = []
    sentinels = tuple(s for s in custom_sentinels if s)
    forbidden = FORBIDDEN_KEY_NAMES | frozenset(k.lower() for k in extra_forbidden_keys)
    _walk_payload(payload, root_label, sentinels, forbidden, violations)
    return PrivacyScanResult(violations=violations)


def scan_raw_text(
    text: str,
    *,
    location: str = "raw",
    custom_sentinels: Iterable[str] = (),
) -> PrivacyScanResult:
    """Scan raw text (e.g. unparsed JSONL line) for privacy sentinels, secrets, PII, or raw SQL."""
    violations: list[PrivacyViolation] = []
    sentinels = tuple(s for s in custom_sentinels if s)
    _scan_string(text, location, sentinels, violations)
    return PrivacyScanResult(violations=violations)
