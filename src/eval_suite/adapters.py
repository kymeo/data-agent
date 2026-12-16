"""Subprocess CLI adapter boundary for live SUT execution.

STRICT ISOLATION:
- Agent Eval NEVER imports any Python package or calculation logic from `data_agent`
  or any other evaluated agent.
- Live runs pass ONLY a sanitized public request JSON file across an OS subprocess
  boundary with `AGENT_EVAL_SCORING_STORE` stripped from the child environment.
- Offline `rescore` NEVER touches this module (`adapter_invocations == 0`).
"""

from __future__ import annotations

import json
import os
import subprocess
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

from eval_suite.cases import PrivateScoringStore, PublicCaseStore
from eval_suite.ingestor import ingest_bundle
from eval_suite.ledger import EvalLedger
from eval_suite.models import IngestOutcome, RunScoreReport, ScoringMode
from eval_suite.scorer import score_run


@dataclass(frozen=True)
class LiveAdapterResult:
    run_dir: Path
    request_path: Path
    returncode: int
    stdout: str
    stderr: str
    ingest_outcome: IngestOutcome
    score_report: RunScoreReport | None


def _sanitized_child_env() -> dict[str, str]:
    """Strip evaluator-private environment variables before spawning a SUT subprocess."""
    env = dict(os.environ)
    for secret_var in (
        "AGENT_EVAL_SCORING_STORE",
        "AGENT_EVAL_GOLD_PATH",
        "AGENT_EVAL_PRIVATE_KEY",
    ):
        env.pop(secret_var, None)
    return env


def run_cli_adapter(
    *,
    ledger: EvalLedger,
    public_store: PublicCaseStore,
    scoring_store: PrivateScoringStore,
    case_id: str,
    experiment_id: str,
    command_template: Sequence[str],
    work_dir: str | Path,
    timeout_seconds: int = 60,
    repetition: int = 1,
    cwd: str | Path | None = None,
    execution_mode: str | None = None,
    db_path: str | Path | None = None,
) -> LiveAdapterResult:
    """Invoke an external SUT CLI via subprocess, ingest its output bundle, and score as LIVE_RUN.

    `command_template` may contain `{request}` and `{out}` placeholders that are
    replaced with the sanitized request JSON path and dedicated bundle output dir.
    """
    wdir = Path(work_dir)
    invocation_id = f"live_{uuid.uuid4().hex[:12]}"
    req_dir = wdir / "requests"
    out_dir = wdir / "bundles" / invocation_id
    req_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)

    # Export strictly public Contract v1.0 request (ZERO gold fields, authoritative caller run_id)
    public_case = public_store.get_case(case_id)
    ledger.register_public_case(public_case)
    sanitized_req = public_store.export_sut_request(
        case_id,
        request_id=f"req_{invocation_id}",
        run_id=f"run_{invocation_id}",
        execution_mode=execution_mode,
    )
    req_path = req_dir / f"{invocation_id}.request.json"
    req_path.write_text(json.dumps(sanitized_req, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")

    db_str = str(db_path) if db_path is not None else ""
    cmd = [
        part.replace("{request}", str(req_path))
        .replace("{out}", str(out_dir))
        .replace("{db}", db_str)
        for part in command_template
    ]
    proc = subprocess.run(
        cmd,
        cwd=str(cwd) if cwd is not None else None,
        env=_sanitized_child_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_seconds,
        check=False,
    )

    gold = scoring_store.get_gold(case_id) if scoring_store.has_case(case_id) else None
    ingest_outcome = ingest_bundle(
        ledger,
        out_dir,
        experiment_id=experiment_id,
        case_id=case_id,
        case_revision=public_case.case_revision,
        repetition=repetition,
        custom_sentinels=gold.privacy_sentinels if gold is not None else (),
    )

    score_report: RunScoreReport | None = None
    if gold is not None and ingest_outcome.run_id is not None:
        score_report = score_run(
            ledger,
            gold,
            run_id=ingest_outcome.run_id,
            producer_id=ingest_outcome.producer_id,
            scoring_mode=ScoringMode.LIVE_RUN,
            adapter_invocations=1,
            persist=True,
        )

    return LiveAdapterResult(
        run_dir=out_dir,
        request_path=req_path,
        returncode=proc.returncode,
        stdout=proc.stdout,
        stderr=proc.stderr,
        ingest_outcome=ingest_outcome,
        score_report=score_report,
    )
