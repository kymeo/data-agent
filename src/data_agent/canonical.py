"""Contract v1.0 `jcs-utf8-v1` canonical JSON serialization and SHA-256 digest helpers.

Implements RFC 8785 compatible canonicalization per contracts/CONTRACT_v1.md:
- Strict parsing rejecting duplicate object keys and NaN / +/-Infinity
- Exact integer normalization: -0.0 -> 0, exact integer floats -> int
- Object keys sorted lexicographically by Unicode code point
- Compact separators (',' and ':'), literal UTF-8 (ensure_ascii=False), no BOM, no trailing LF
"""

from __future__ import annotations

import hashlib
import json
import math
from typing import Any

SAFE_INT_MAX = 9007199254740991
SAFE_INT_MIN = -9007199254740991


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for k, v in pairs:
        if k in obj:
            raise ValueError(f"Duplicate JSON object key: {k!r}")
        obj[k] = v
    return obj


def _reject_non_finite_constant(val: str) -> Any:
    raise ValueError(f"Non-finite JSON constant rejected: {val!r}")


def strict_json_loads(raw: str | bytes) -> Any:
    """Parse JSON strictly, rejecting duplicate object keys and NaN/Infinity."""
    if isinstance(raw, bytes):
        if raw.startswith(b"\xef\xbb\xbf"):
            raise ValueError("UTF-8 BOM is forbidden in Contract v1.0 JSON artifacts")
        text = raw.decode("utf-8")
    else:
        text = raw
    return json.loads(
        text,
        object_pairs_hook=_reject_duplicate_keys,
        parse_constant=_reject_non_finite_constant,
    )


def _normalize_value(value: Any) -> Any:
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        if value < SAFE_INT_MIN or value > SAFE_INT_MAX:
            raise ValueError(f"Integer out of IEEE-754 safe range: {value}")
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"Non-finite float rejected: {value!r}")
        if value == 0.0:
            return 0  # collapses -0.0 and 0.0 -> 0
        if value.is_integer():
            as_int = int(value)
            if SAFE_INT_MIN <= as_int <= SAFE_INT_MAX:
                return as_int
        return value
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return [_normalize_value(item) for item in value]
    if isinstance(value, tuple):
        return [_normalize_value(item) for item in value]
    if isinstance(value, dict):
        return {str(k): _normalize_value(v) for k, v in value.items()}
    raise TypeError(f"Unsupported type for jcs-utf8-v1 canonicalization: {type(value).__name__}")


def canonical_json_str(value: Any) -> str:
    """Serialize value to `jcs-utf8-v1` canonical JSON string (no trailing LF)."""
    normalized = _normalize_value(value)
    return json.dumps(
        normalized,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def canonical_json_bytes(value: Any) -> bytes:
    """Serialize value to `jcs-utf8-v1` canonical UTF-8 bytes (no BOM, no trailing LF)."""
    return canonical_json_str(value).encode("utf-8")


def canonical_sha256(value: Any) -> str:
    """Compute lowercase 64-hex SHA-256 over `jcs-utf8-v1` canonical UTF-8 bytes."""
    return hashlib.sha256(canonical_json_bytes(value)).hexdigest()


def bytes_sha256(data: bytes) -> str:
    """Compute lowercase 64-hex SHA-256 over raw bytes."""
    return hashlib.sha256(data).hexdigest()
