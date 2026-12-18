"""Pure-stdlib environment & `.env` configuration loader for OpenAI-compatible LLMs.

Security invariants:
- Loads `.env` without overwriting existing environment variables.
- Never writes secrets to `.k/`, logs, exceptions, `repr()`, `str()`, or telemetry events.
- Never falls back silently to mocks or offline rules when API keys are absent.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
import math
import os
from pathlib import Path
import re
from typing import Any
from urllib.parse import urlparse

DEFAULT_LLM_BASE_URL = "https://api.deepseek.com/v1"
DEFAULT_LLM_MODEL = "deepseek-chat"
DEFAULT_LLM_TIMEOUT_SECONDS = 30.0
DEFAULT_LLM_MAX_RETRIES = 2
MAX_LLM_RETRIES = 5

API_KEY_ENV_PRIORITY: tuple[str, ...] = (
    "LLM_API_KEY",
    "OPENAI_API_KEY",
    "DEEPSEEK_API_KEY",
    "DASHSCOPE_API_KEY",
)
BASE_URL_ENV_PRIORITY: tuple[str, ...] = (
    "LLM_BASE_URL",
    "OPENAI_BASE_URL",
)
MODEL_ENV_PRIORITY: tuple[str, ...] = (
    "LLM_MODEL",
    "OPENAI_MODEL",
)

_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class MissingLLMConfigError(RuntimeError):
    """Raised when live LLM execution is requested without a configured API key."""

    def __init__(self, message: str | None = None) -> None:
        super().__init__(
            message
            or (
                "Live LLM API key is not configured. Set LLM_API_KEY "
                "(or OPENAI_API_KEY / DEEPSEEK_API_KEY / DASHSCOPE_API_KEY) "
                "in environment variables or `.env` (see `.env.example`)."
            )
        )


def _extract_safe_host(base_url: str) -> str:
    """Return host[:port] without userinfo, path, or query string."""
    parsed = urlparse(base_url.strip())
    host = parsed.hostname
    if not host:
        return "unknown"
    if parsed.port is not None:
        return f"{host}:{parsed.port}"
    return host


def _infer_provider(base_url: str) -> str:
    """Derive a Contract v1.0 safe provider identifier from the endpoint host."""
    host = _extract_safe_host(base_url).lower()
    if "deepseek" in host:
        return "deepseek"
    if "dashscope" in host or "aliyuncs" in host:
        return "dashscope"
    if "openai.com" in host:
        return "openai"
    if "anthropic" in host:
        return "anthropic"
    if "googleapis" in host or "gemini" in host:
        return "gemini"
    if "azure" in host:
        return "azure-openai"
    cleaned = re.sub(r"[^a-z0-9._-]", "-", host)[:64].strip("-")
    return cleaned or "openai-compatible"


def _default_dotenv_candidates() -> tuple[Path, ...]:
    here = Path(__file__).resolve()
    repo_root = here.parents[2] if len(here.parents) >= 3 else Path.cwd()
    cwd_env = Path.cwd() / ".env"
    root_env = repo_root / ".env"
    if cwd_env == root_env:
        return (cwd_env,)
    return (cwd_env, root_env)


def parse_dotenv_text(text: str) -> dict[str, str]:
    """Parse `.env` text using pure stdlib without touching `os.environ`."""
    parsed: dict[str, str] = {}
    clean_text = text.lstrip("\ufeff")
    for raw_line in clean_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        raw_key, raw_val = line.split("=", 1)
        key = raw_key.strip()
        if not _ENV_KEY_RE.match(key):
            continue
        val = raw_val.strip()
        if len(val) >= 2 and val[0] in ("'", '"'):
            quote = val[0]
            # Extract quoted string, honoring escaped quotes inside double quotes
            chars: list[str] = []
            escaped = False
            closed = False
            for ch in val[1:]:
                if quote == '"' and escaped:
                    chars.append(ch)
                    escaped = False
                elif quote == '"' and ch == "\\":
                    escaped = True
                elif ch == quote:
                    closed = True
                    break
                else:
                    chars.append(ch)
            val = "".join(chars) if closed else val.strip(quote)
        else:
            # Strip trailing inline comment only when preceded by whitespace
            comment_idx = re.search(r"\s+#", val)
            if comment_idx is not None:
                val = val[: comment_idx.start()].rstrip()
        parsed[key] = val
    return parsed


def load_dotenv_file(
    env_file: str | Path | None = None,
    *,
    populate_os_environ: bool = False,
) -> dict[str, str]:
    """Read key-value pairs from `.env`. Never overwrites existing `os.environ` vars."""
    target: Path | None = None
    if env_file is not None:
        candidate = Path(env_file)
        if candidate.is_file():
            target = candidate
    else:
        for candidate in _default_dotenv_candidates():
            if candidate.is_file():
                target = candidate
                break

    if target is None:
        return {}

    values = parse_dotenv_text(target.read_text(encoding="utf-8"))
    if populate_os_environ:
        for key, value in values.items():
            if key not in os.environ:
                os.environ[key] = value
    return values


def _merged_env(
    *,
    env_file: str | Path | None = None,
    environ: Mapping[str, str] | None = None,
    load_dotenv: bool = True,
) -> dict[str, str]:
    base_env: dict[str, str] = dict(os.environ if environ is None else environ)
    if not load_dotenv:
        return base_env
    dotenv_vals = load_dotenv_file(env_file, populate_os_environ=False)
    merged = dict(dotenv_vals)
    # Existing environment variables ALWAYS win and are never overwritten by `.env`.
    merged.update(base_env)
    return merged


def _first_non_empty(env: Mapping[str, str], keys: tuple[str, ...]) -> str | None:
    for key in keys:
        raw = env.get(key)
        if raw is not None:
            stripped = raw.strip()
            if stripped:
                return stripped
    return None


def _parse_optional_nonneg_int(env: Mapping[str, str], key: str) -> int | None:
    raw = env.get(key)
    if raw is None or not raw.strip():
        return None
    try:
        val = int(raw.strip())
    except ValueError:
        raise ValueError(f"Environment variable {key} must be a non-negative integer.") from None
    if val < 0:
        raise ValueError(f"Environment variable {key} must be >= 0.")
    return val


def _parse_positive_float(env: Mapping[str, str], key: str, default: float) -> float:
    raw = env.get(key)
    if raw is None or not raw.strip():
        return default
    try:
        val = float(raw.strip())
    except ValueError:
        raise ValueError(f"Environment variable {key} must be a positive number.") from None
    if not math.isfinite(val) or val <= 0:
        raise ValueError(f"Environment variable {key} must be a finite positive number.")
    return val


def _parse_int_in_range(
    env: Mapping[str, str],
    key: str,
    default: int,
    *,
    min_value: int,
    max_value: int,
) -> int:
    raw = env.get(key)
    if raw is None or not raw.strip():
        return default
    try:
        val = int(raw.strip())
    except ValueError:
        raise ValueError(
            f"Environment variable {key} must be an integer between {min_value} and {max_value}."
        ) from None
    if val < min_value or val > max_value:
        raise ValueError(
            f"Environment variable {key} must be between {min_value} and {max_value}."
        )
    return val


@dataclass(frozen=True)
class LLMConfig:
    """Resolved OpenAI-compatible LLM configuration with secret-safe representation."""

    api_key: str = field(repr=False)
    base_url: str = DEFAULT_LLM_BASE_URL
    model: str = DEFAULT_LLM_MODEL
    provider: str = "deepseek"
    input_cents_per_1m: int | None = None
    output_cents_per_1m: int | None = None
    timeout_seconds: float = DEFAULT_LLM_TIMEOUT_SECONDS
    thinking: str | None = None
    max_retries: int = 0

    @property
    def base_url_host(self) -> str:
        return _extract_safe_host(self.base_url)

    def to_safe_dict(self) -> dict[str, Any]:
        """Return strictly non-secret metadata safe for HTTP status endpoints and logs."""
        return {
            "live_model_configured": True,
            "provider": self.provider,
            "model": self.model,
            "base_url_host": self.base_url_host,
            "timeout_seconds": self.timeout_seconds,
            "max_retries": self.max_retries,
        }

    def thinking_extra_body(self) -> dict[str, Any] | None:
        """Return OpenAI SDK `extra_body` toggling provider thinking mode when configured."""
        if self.thinking in ("enabled", "disabled"):
            return {"thinking": {"type": self.thinking}}
        return None

    def __repr__(self) -> str:
        return (
            f"LLMConfig(provider={self.provider!r}, model={self.model!r}, "
            f"base_url_host={self.base_url_host!r}, timeout_seconds={self.timeout_seconds!r}, "
            f"max_retries={self.max_retries!r}, credentials_configured=True)"
        )

    def __str__(self) -> str:
        return self.__repr__()


def has_live_llm_config(
    *,
    env_file: str | Path | None = None,
    environ: Mapping[str, str] | None = None,
    load_dotenv: bool = True,
) -> bool:
    """Return True iff a non-empty LLM API key is available from env or `.env`."""
    merged = _merged_env(env_file=env_file, environ=environ, load_dotenv=load_dotenv)
    return _first_non_empty(merged, API_KEY_ENV_PRIORITY) is not None


def load_llm_config(
    *,
    env_file: str | Path | None = None,
    environ: Mapping[str, str] | None = None,
    load_dotenv: bool = True,
) -> LLMConfig:
    """Resolve `LLMConfig` from environment variables (falling back to `.env`).

    Raises `MissingLLMConfigError` when no API key is configured.
    """
    merged = _merged_env(env_file=env_file, environ=environ, load_dotenv=load_dotenv)
    api_key = _first_non_empty(merged, API_KEY_ENV_PRIORITY)
    if not api_key:
        raise MissingLLMConfigError()

    base_url = _first_non_empty(merged, BASE_URL_ENV_PRIORITY) or DEFAULT_LLM_BASE_URL
    model = _first_non_empty(merged, MODEL_ENV_PRIORITY) or DEFAULT_LLM_MODEL
    provider = _infer_provider(base_url)
    input_rate = _parse_optional_nonneg_int(merged, "LLM_INPUT_CENTS_PER_1M")
    output_rate = _parse_optional_nonneg_int(merged, "LLM_OUTPUT_CENTS_PER_1M")
    timeout_s = _parse_positive_float(merged, "LLM_TIMEOUT_SECONDS", DEFAULT_LLM_TIMEOUT_SECONDS)
    max_retries = _parse_int_in_range(
        merged,
        "LLM_MAX_RETRIES",
        DEFAULT_LLM_MAX_RETRIES,
        min_value=0,
        max_value=MAX_LLM_RETRIES,
    )
    raw_thinking = _first_non_empty(merged, ("LLM_THINKING",))
    thinking: str | None = None
    if raw_thinking is not None:
        thinking = raw_thinking.strip().lower()
        if thinking not in ("enabled", "disabled"):
            raise ValueError("Environment variable LLM_THINKING must be 'enabled' or 'disabled'.")

    return LLMConfig(
        api_key=api_key,
        base_url=base_url,
        model=model,
        provider=provider,
        input_cents_per_1m=input_rate,
        output_cents_per_1m=output_rate,
        timeout_seconds=timeout_s,
        thinking=thinking,
        max_retries=max_retries,
    )


def get_safe_llm_status(
    *,
    env_file: str | Path | None = None,
    environ: Mapping[str, str] | None = None,
    load_dotenv: bool = True,
) -> dict[str, Any]:
    """Return non-secret live-model configuration status (safe even when unconfigured)."""
    merged = _merged_env(env_file=env_file, environ=environ, load_dotenv=load_dotenv)
    configured = _first_non_empty(merged, API_KEY_ENV_PRIORITY) is not None
    base_url = _first_non_empty(merged, BASE_URL_ENV_PRIORITY) or DEFAULT_LLM_BASE_URL
    model = _first_non_empty(merged, MODEL_ENV_PRIORITY) or DEFAULT_LLM_MODEL
    provider = _infer_provider(base_url) if configured else None
    try:
        max_retries = _parse_int_in_range(
            merged,
            "LLM_MAX_RETRIES",
            DEFAULT_LLM_MAX_RETRIES,
            min_value=0,
            max_value=MAX_LLM_RETRIES,
        )
    except ValueError:
        max_retries = DEFAULT_LLM_MAX_RETRIES
    return {
        "live_model_configured": configured,
        "provider": provider,
        "model": model,
        "base_url_host": _extract_safe_host(base_url),
        "max_retries": max_retries,
    }
