"""Lightweight read-only FastAPI inspection interface over the Agent Eval SQLite ledger.

CLI + static HTML/JSON reports remain the primary M1 offline delivery path.
This read-only API exposes ledger inspection endpoints without exposing private
gold answers or scoring_store secrets.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException

from eval_suite.ledger import EvalLedger
from eval_suite.scorer import SCORER_VERSION


def create_app(db_path: str | Path) -> FastAPI:
    ledger = EvalLedger(db_path)
    app = FastAPI(title="Agent Eval Ledger API (Read-Only M1)", version="0.1.0")

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "scorer_version": SCORER_VERSION,
            "sqlite_version": ledger.sqlite_version,
            "total_events": ledger.count_all_events(),
        }

    @app.get("/runs")
    def list_runs(experiment_id: str | None = None) -> dict[str, Any]:
        runs = ledger.list_runs(experiment_id=experiment_id)
        return {"count": len(runs), "runs": runs}

    @app.get("/runs/{run_id}")
    def get_run(run_id: str) -> dict[str, Any]:
        run_row = ledger.get_run(run_id)
        if run_row is None:
            raise HTTPException(status_code=404, detail=f"Run not found: {run_id}")
        events = ledger.get_events(run_id, producer_id=run_row["producer_id"])
        scores = ledger.list_scores(run_id=run_id)
        return {
            "run": run_row,
            "event_count": len(events),
            "scores": [s.model_dump(mode="json") for s in scores],
        }

    @app.get("/quarantine")
    def list_quarantine(run_id: str | None = None) -> dict[str, Any]:
        rows = ledger.list_quarantine(run_id=run_id)
        return {"count": len(rows), "items": rows}

    return app
