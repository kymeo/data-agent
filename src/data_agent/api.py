"""Thin local read-only FastAPI application wrapping Data Agent M1."""

from __future__ import annotations

from pathlib import Path
import tempfile
from typing import Any

from fastapi import FastAPI, HTTPException

from data_agent import __version__
from data_agent.bundle_exporter import export_contract_v1_bundle
from data_agent.metrics import MetricRegistry
from data_agent.synthetic_data import SNAPSHOT_CATALOG

app = FastAPI(title="Data Agent M1 (Offline Read-Only)", version=__version__)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "version": __version__, "mode": "offline"}


@app.get("/metrics")
def list_metrics() -> list[dict[str, Any]]:
    return [m.model_dump() for m in MetricRegistry().list_metrics()]


@app.get("/snapshots")
def list_snapshots() -> list[dict[str, str]]:
    return [
        {
            "snapshot_ref": name,
            "snapshot_id": spec.snapshot_id,
            "as_of": spec.as_of,
            "description": spec.description,
        }
        for name, spec in sorted(SNAPSHOT_CATALOG.items())
    ]


@app.post("/runs")
def run_offline(request_obj: dict[str, Any]) -> dict[str, Any]:
    try:
        with tempfile.TemporaryDirectory(prefix="data-agent-api-") as tmpdir:
            exported = export_contract_v1_bundle(request_obj=request_obj, out_dir=Path(tmpdir))
            return {
                "result": exported.result,
                "manifest": exported.manifest,
            }
    except (ValueError, PermissionError, NotImplementedError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
