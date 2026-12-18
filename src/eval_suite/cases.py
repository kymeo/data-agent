"""Public case dataset loader and strictly isolated private scoring_store loader.

Security invariant:
- `PublicCaseStore` reads ONLY `datasets/<version>/cases.json` and NEVER accesses
  `scoring_store/`.
- `PrivateScoringStore` is loaded exclusively inside evaluation/scoring paths
  and must never be serialized into SUT requests or agent context.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from eval_suite.models import GoldCaseSpec, PublicCaseSpec

REQUIRED_CATEGORIES: frozenset[str] = frozenset(
    {
        "query",
        "cross_table_metric",
        "multi_step_drilldown",
        "ambiguity_missing_data",
        "permission",
        "recovery",
    }
)


def default_repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def default_public_cases_path(dataset_version: str = "dev_v1") -> Path:
    env_override = os.environ.get("AGENT_EVAL_CASES_PATH")
    if env_override:
        return Path(env_override)
    return default_repo_root() / "datasets" / dataset_version / "cases.json"


def default_gold_store_path(dataset_version: str = "dev_v1") -> Path:
    env_override = os.environ.get("AGENT_EVAL_SCORING_STORE")
    if env_override:
        return Path(env_override)
    return default_repo_root() / "scoring_store" / dataset_version / "gold.json"


def resolve_dataset_paths(
    dataset: str | None = None,
    *,
    cases_path: str | Path | None = None,
    scoring_store_path: str | Path | None = None,
) -> tuple[Path, Path]:
    """Resolve (cases_path, gold_path) from `--dataset` shorthand with explicit path overrides."""
    if cases_path is not None:
        c_path = Path(cases_path)
    elif dataset is not None:
        c_path = default_repo_root() / "datasets" / dataset / "cases.json"
    else:
        c_path = default_public_cases_path()

    if scoring_store_path is not None:
        g_path = Path(scoring_store_path)
    elif dataset is not None:
        g_path = default_repo_root() / "scoring_store" / dataset / "gold.json"
    else:
        g_path = default_gold_store_path()

    return c_path, g_path


class PublicCaseStore:
    """Read-only loader for public case prompts (safe to pass to SUT)."""

    def __init__(self, cases_path: str | Path | None = None, dataset_version: str = "dev_v1") -> None:
        self.path = Path(cases_path) if cases_path is not None else default_public_cases_path(dataset_version)
        data = json.loads(self.path.read_text(encoding="utf-8"))
        self.dataset_version: str = data.get("dataset_version", dataset_version)
        self._cases: dict[str, PublicCaseSpec] = {}
        for item in data["cases"]:
            case = PublicCaseSpec.model_validate(item)
            if case.case_id in self._cases:
                raise ValueError(f"Duplicate public case_id: {case.case_id}")
            self._cases[case.case_id] = case

    def list_cases(self, category: str | None = None) -> list[PublicCaseSpec]:
        cases = list(self._cases.values())
        if category is not None:
            cases = [c for c in cases if c.category == category]
        return cases

    def get_case(self, case_id: str) -> PublicCaseSpec:
        if case_id not in self._cases:
            raise KeyError(f"Unknown public case_id: {case_id}")
        return self._cases[case_id]

    def export_sut_request(
        self,
        case_id: str,
        *,
        request_id: str | None = None,
        run_id: str | None = None,
        execution_mode: str | None = None,
    ) -> dict:
        """Export a strictly sanitized Contract v1.0 SUT request payload containing ZERO gold metadata."""
        case = self.get_case(case_id)
        payload = dict(case.request)
        if request_id is not None:
            payload["request_id"] = request_id
        if run_id is not None:
            payload["run_id"] = run_id
        if execution_mode is not None:
            payload["execution_mode"] = execution_mode
        return payload


class PrivateScoringStore:
    """Private gold answer and scoring-rule store (evaluator-only)."""

    def __init__(self, gold_path: str | Path | None = None, dataset_version: str = "dev_v1") -> None:
        self.path = Path(gold_path) if gold_path is not None else default_gold_store_path(dataset_version)
        data = json.loads(self.path.read_text(encoding="utf-8"))
        self.dataset_version: str = data.get("dataset_version", dataset_version)
        self._gold: dict[str, GoldCaseSpec] = {}
        for item in data["gold_cases"]:
            spec = GoldCaseSpec.model_validate(item)
            if spec.case_id in self._gold:
                raise ValueError(f"Duplicate gold case_id: {spec.case_id}")
            self._gold[spec.case_id] = spec

    def list_gold(self, category: str | None = None) -> list[GoldCaseSpec]:
        items = list(self._gold.values())
        if category is not None:
            items = [g for g in items if g.category == category]
        return items

    def get_gold(self, case_id: str) -> GoldCaseSpec:
        if case_id not in self._gold:
            raise KeyError(f"Unknown gold case_id: {case_id}")
        return self._gold[case_id]

    def has_case(self, case_id: str) -> bool:
        return case_id in self._gold
