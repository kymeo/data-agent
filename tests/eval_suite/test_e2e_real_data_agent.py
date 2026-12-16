"""Real subprocess E2E verification of ALL dev_v1 cases against `uv run data-agent run`.

STRICT ISOLATION:
- Zero imports from `data_agent` anywhere in `src/eval_suite/` or this test.
- Crosses a real OS subprocess boundary (`uv run data-agent run`) with evaluator-private
  env vars stripped and only sanitized public Contract v1.0 requests passed on disk.
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

from eval_suite.adapters import run_cli_adapter
from eval_suite.cases import REQUIRED_CATEGORIES, PrivateScoringStore, PublicCaseStore
from eval_suite.ledger import EvalLedger
from eval_suite.models import DimensionStatus


def _data_agent_cmd_template() -> list[str]:
    if shutil.which("uv"):
        return [
            "uv",
            "run",
            "data-agent",
            "run",
            "--request",
            "{request}",
            "--out",
            "{out}",
        ]
    return [
        sys.executable,
        "-m",
        "data_agent.cli",
        "run",
        "--request",
        "{request}",
        "--out",
        "{out}",
    ]


def test_all_dev_v1_cases_pass_real_data_agent_e2e(tmp_path: Path) -> None:
    pub_store = PublicCaseStore()
    gold_store = PrivateScoringStore()
    cases = pub_store.list_cases()

    assert len(cases) == 18, f"Expected 18 aligned dev_v1 cases, got {len(cases)}"
    for cat in REQUIRED_CATEGORIES:
        cat_cases = pub_store.list_cases(category=cat)
        assert len(cat_cases) >= 2, f"Category {cat!r} has only {len(cat_cases)} case(s)"

    ledger = EvalLedger(tmp_path / "e2e_eval.sqlite3")
    cmd = _data_agent_cmd_template()
    failures: list[str] = []

    for case in cases:
        res = run_cli_adapter(
            ledger=ledger,
            public_store=pub_store,
            scoring_store=gold_store,
            case_id=case.case_id,
            experiment_id="e2e_rule_baseline",
            command_template=cmd,
            work_dir=tmp_path / "work",
            timeout_seconds=60,
        )
        if res.returncode != 0:
            failures.append(
                f"{case.case_id}: subprocess rc={res.returncode}, stderr={res.stderr.strip()!r}"
            )
            continue
        if not res.ingest_outcome.scoreable:
            diags = [f"{d.code}:{d.message}" for d in res.ingest_outcome.diagnostics]
            failures.append(f"{case.case_id}: unscorable bundle: {diags}")
            continue
        if not res.ingest_outcome.privacy_passed:
            failures.append(f"{case.case_id}: privacy guard failed")
            continue
        rep = res.score_report
        if rep is None or rep.overall_status != DimensionStatus.PASS or rep.release_blocked:
            reasons = rep.reason_codes if rep else ["NO_SCORE_REPORT"]
            blocks = rep.blocking_reasons if rep else []
            failures.append(
                f"{case.case_id}: status={rep.overall_status.value if rep else None}, "
                f"reasons={reasons}, blocking={blocks}"
            )

    assert not failures, "Real E2E failures:\n" + "\n".join(failures)
