"""FastAPI control plane and Web UI backend."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .config import load_dotenv
from .engine import Orchestrator, make_provider
from .graph import graph_summary
from .metrics import compute_metrics
from .models import RunStatus
from .scenarios import load_scenarios
from .state import Ledger


class StartRunRequest(BaseModel):
    scenario: str
    llm_mode: str = "off"
    auto_approve: bool = False
    reviewer_script: dict[str, dict[str, Any]] = Field(default_factory=dict)
    run_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,64}$")


class ApprovalDecisionRequest(BaseModel):
    decision: str = "approve"
    reviewer: str = "human_reviewer"
    note: str = ""
    selected_assumptions: list[str] | None = None


def create_app(
    ledger: Ledger | None = None,
    base_dir: str | Path | None = None,
    scenarios_dir: str | Path | None = None,
) -> FastAPI:
    root = Path(base_dir or Path(__file__).resolve().parents[2])
    load_dotenv(root / ".env")
    db = ledger or Ledger(os.environ.get("ORCHESTRATOR_DB", str(root / "data" / "ledger.db")))
    scenarios = load_scenarios(scenarios_dir or root / "scenarios")
    app = FastAPI(title="Governed SDLC Orchestrator", version="0.1.0")
    app.state.ledger = db
    app.state.base_dir = root
    app.state.background_tasks = set()

    def orchestrator(llm_mode: str) -> Orchestrator:
        return Orchestrator(db, root, provider=make_provider(llm_mode))

    @app.get("/api/health")
    def health():
        return {"status": "ok", "scenarios": sorted(scenarios), "runs": len(db.list_runs())}

    @app.get("/api/scenarios")
    def list_scenarios():
        return {
            name: {
                "description": s.description,
                "requirement": s.requirement,
                "nodes": len(s.graph.nodes),
                "faults": [f.id for f in s.faults],
            }
            for name, s in scenarios.items()
        }

    @app.post("/api/runs", status_code=202)
    async def start_run(body: StartRunRequest):
        if body.scenario not in scenarios:
            raise HTTPException(404, f"unknown scenario: {body.scenario}")
        if body.llm_mode not in ("off", "assist", "author"):
            raise HTTPException(400, "llm_mode must be off, assist, or author")
        unattended = os.environ.get("ORCHESTRATOR_ALLOW_UNATTENDED") == "1"
        if (body.auto_approve or body.reviewer_script) and not unattended:
            raise HTTPException(403, "API callers cannot pre-approve gates")
        run_id = body.run_id or f"run_{os.urandom(6).hex()}"
        eng = orchestrator(body.llm_mode)
        task = asyncio.create_task(
            eng.run(
                scenarios[body.scenario],
                run_id=run_id,
                llm_mode=body.llm_mode,
                auto_approve=body.auto_approve,
                reviewer_script=body.reviewer_script,
            )
        )
        app.state.background_tasks.add(task)
        task.add_done_callback(app.state.background_tasks.discard)
        return {"run_id": run_id, "scenario": body.scenario, "status": "STARTED"}

    @app.get("/api/runs")
    def list_runs():
        return [r.model_dump(mode="json") for r in db.list_runs()]

    @app.get("/api/runs/{run_id}")
    def get_run(run_id: str, include_events: int = 0):
        try:
            run = db.get_run(run_id)
            graph = db.get_graph(run_id)
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc
        payload: dict[str, Any] = {
            "run": run.model_dump(mode="json"),
            "graph": graph_summary(graph),
            "node_state": db.node_state(run_id),
            "approvals": [a.model_dump() for a in db.approvals(run_id)],
            "policy_decisions": db.policy_decisions(run_id),
            "artifacts": db.artifacts(run_id),
            "checkpoints": [c.model_dump() for c in db.checkpoints(run_id)],
            "graph_versions": db.graph_versions(run_id),
            "metrics": compute_metrics(db, run_id),
        }
        if include_events:
            ev = db.events(run_id)
            payload["events"] = ev[-include_events:] if include_events > 0 else ev
        return payload

    @app.get("/api/runs/{run_id}/events")
    def get_events(run_id: str, limit: int = 500):
        return db.events(run_id, limit=limit)

    @app.get("/api/runs/{run_id}/artifacts/{path:path}")
    def get_artifact(run_id: str, path: str):
        rec = db.get_artifact(run_id, path)
        if rec is None:
            raise HTTPException(404, "artifact not found in ledger")
        actual = root / "artifacts" / "runs" / run_id / "workspace" / path
        content = actual.read_text(encoding="utf-8") if actual.exists() else rec.preview
        return PlainTextResponse(content, headers={"X-Artifact-SHA256": rec.sha256})

    @app.get("/api/runs/{run_id}/metrics")
    def run_metrics(run_id: str):
        return compute_metrics(db, run_id)

    @app.get("/api/metrics")
    def global_metrics():
        return compute_metrics(db)

    @app.get("/api/approvals")
    def get_approvals(run_id: str | None = None):
        return [a.model_dump() for a in (db.pending_approvals(run_id) if run_id else db.pending_approvals())]

    @app.post("/api/approvals/{approval_id}")
    def decide_approval(approval_id: str, body: ApprovalDecisionRequest):
        if body.decision not in ("approve", "reject"):
            raise HTTPException(400, "decision must be approve or reject")
        note = body.note
        if body.selected_assumptions is not None:
            note = (note + " " + json.dumps({"selected_assumptions": body.selected_assumptions})).strip()
        req = db.resolve_approval(approval_id, body.decision, body.reviewer, note)
        if req is None:
            raise HTTPException(404, "approval not found")
        return req.model_dump()

    @app.post("/api/runs/{run_id}/stop")
    def stop_run(run_id: str):
        try:
            db.get_run(run_id)
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc
        stop = root / "artifacts" / "runs" / run_id / "STOP"
        stop.parent.mkdir(parents=True, exist_ok=True)
        stop.write_text(f"stop requested at {RunStatus.STOPPED.value}\n", encoding="utf-8")
        return {"run_id": run_id, "safe_stop": "requested"}

    web = root / "web"
    if web.exists():
        app.mount("/static", StaticFiles(directory=str(web)), name="static")

        @app.get("/")
        def index():
            return FileResponse(web / "index.html")

    return app


app = create_app()
