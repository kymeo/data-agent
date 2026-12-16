"""Privacy redaction, allowlist projection, and leak-prevention guards for Contract v1.0 bundles."""

from __future__ import annotations

import re
from typing import Any

FORBIDDEN_KEYS: frozenset[str] = frozenset(
    {
        "raw_sql",
        "sql",
        "raw_rows",
        "raw_result",
        "prompt",
        "system_prompt",
        "hidden_reasoning",
        "chain_of_thought",
        "reasoning",
        "thinking",
        "thought",
        "raw_question",
        "api_key",
        "token",
        "access_token",
        "secret",
        "password",
        "authorization",
        "phone",
        "mobile",
        "email",
        "id_card",
        "order_id",
        "customer_id",
        "user_id",
        "case_id",
        "split",
        "case_family",
        "gold",
        "expected_answer",
        "expected_cents",
        "rubric",
        "scoring_rule",
        "scoring_rules",
        "traceback",
        "stacktrace",
    }
)

_SENSITIVE_VALUE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("raw_sql_select", re.compile(r"\bSELECT\b.{1,200}\bFROM\b", re.IGNORECASE | re.DOTALL)),
    (
        "raw_sql_write",
        re.compile(r"\b(UPDATE\s+\w+\s+SET|DELETE\s+FROM|INSERT\s+INTO|DROP\s+TABLE|PRAGMA\s+\w+)\b", re.IGNORECASE),
    ),
    (
        "secret_sentinel",
        re.compile(r"(PRIVACY_SENTINEL|SECRET_SENTINEL|SENTINEL_SECRET_[A-Z0-9_]+|SENTINEL_[A-Z0-9_]+|SECRET_[A-Z0-9_]+)"),
    ),
    ("bearer_token", re.compile(r"\bBearer\s+[A-Za-z0-9._\-]{8,}\b")),
    ("api_key_sk", re.compile(r"\bsk-[A-Za-z0-9]{10,}\b")),
    ("gh_token", re.compile(r"\bghp_[A-Za-z0-9]{10,}\b")),
    ("private_key_pem", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("cn_mobile", re.compile(r"(?<![A-Za-z0-9])1[3-9]\d{9}(?![A-Za-z0-9])")),
    ("email_address", re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")),
)


class PrivacyLeakError(ValueError):
    """Raised when an outgoing artifact violates the allowlist or contains sensitive content."""


def scan_sensitive_leaks(obj: Any, *, path: str = "$") -> list[str]:
    """Recursively scan a JSON-serializable object for forbidden keys or sensitive values."""
    findings: list[str] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            key_str = str(k)
            key_lower = key_str.lower()
            child_path = f"{path}.{key_str}"
            if key_lower in FORBIDDEN_KEYS:
                findings.append(f"Forbidden key at {child_path}")
            # Allow `question` ONLY inside Contract v1.0 `clarification.question`
            if key_lower == "question" and not path.endswith(".clarification"):
                findings.append(f"Forbidden raw question key at {child_path}")
            findings.extend(scan_sensitive_leaks(v, path=child_path))
    elif isinstance(obj, (list, tuple)):
        for idx, item in enumerate(obj):
            findings.extend(scan_sensitive_leaks(item, path=f"{path}[{idx}]"))
    elif isinstance(obj, str):
        for name, pattern in _SENSITIVE_VALUE_PATTERNS:
            if pattern.search(obj):
                findings.append(f"Sensitive pattern '{name}' matched at {path}")
    return findings


def assert_no_sensitive_leaks(obj: Any, *, artifact_name: str = "artifact") -> None:
    """Fail closed if any forbidden key or sensitive pattern is present in an exported artifact."""
    findings = scan_sensitive_leaks(obj)
    if findings:
        raise PrivacyLeakError(
            f"Privacy/allowlist violation in {artifact_name}: {'; '.join(findings[:5])}"
        )


def max_nesting_depth(obj: Any, *, current: int = 0) -> int:
    """Compute maximum JSON container nesting depth."""
    if isinstance(obj, dict):
        if not obj:
            return current + 1
        return max(max_nesting_depth(v, current=current + 1) for v in obj.values())
    if isinstance(obj, (list, tuple)):
        if not obj:
            return current + 1
        return max(max_nesting_depth(v, current=current + 1) for v in obj)
    return current


def project_dict_allowlist(data: dict[str, Any], allowed_keys: frozenset[str]) -> dict[str, Any]:
    """Project a dictionary strictly onto allowed_keys, dropping everything else."""
    return {k: v for k, v in data.items() if k in allowed_keys}
