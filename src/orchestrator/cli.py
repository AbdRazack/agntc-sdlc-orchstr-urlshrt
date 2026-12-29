"""Command-line interface for running, inspecting, and governing the orchestrator."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path

import httpx
import uvicorn

from .config import load_dotenv
from .engine import Orchestrator, make_provider
from .graph import graph_summary
from .metrics import compute_metrics
from .scenarios import load_scenarios
from .state import Ledger

ROOT = Path(__file__).resolve().parents[2]
DB_PATH = Path(os.environ.get("ORCHESTRATOR_DB", str(ROOT / "data" / "ledger.db")))


def _ledger() -> Ledger:
    return Ledger(DB_PATH)


async def _cmd_run(args: argparse.Namespace) -> None:
    scenarios = load_scenarios(ROOT / "scenarios")
    if args.scenario not in scenarios:
        raise SystemExit(f"unknown scenario '{args.scenario}'; available: {', '.join(sorted(scenarios))}")
    script = json.loads(Path(args.reviewer_script).read_text(encoding="utf-8")) if args.reviewer_script else {}
    eng = Orchestrator(_ledger(), ROOT, provider=make_provider(args.llm_mode))
    summary = await eng.run(
        scenarios[args.scenario],
        run_id=args.run_id,
        llm_mode=args.llm_mode,
        auto_approve=args.auto_approve,
        reviewer_script=script,
    )
    if args.json:
        print(json.dumps(summary.model_dump(mode="json"), indent=2))
    else:
        print(
            f"run={summary.run_id} scenario={summary.scenario} status={summary.status.value} "
            f"graph_v{summary.graph_version} success_rate={summary.metrics['success_rate']} "
            f"retries={summary.metrics['retry_count']} rollbacks={summary.metrics['rollback_count']} "
            f"replans={summary.metrics['replan_count']} e2e_p50={summary.metrics['e2e_latency_seconds_p50']}s"
        )


def _cmd_list(args: argparse.Namespace) -> None:
    db = _ledger()
    runs = db.list_runs()
    if args.json:
        print(json.dumps([r.model_dump(mode="json") for r in runs], indent=2))
        return
    for r in runs:
        print(f"{r.run_id}  {r.scenario:<12} {r.status.value:<10} v{r.graph_version}  {r.created_at}")


def _cmd_show(args: argparse.Namespace) -> None:
    db = _ledger()
    payload = {
        "run": db.get_run(args.run_id).model_dump(mode="json"),
        "graph": graph_summary(db.get_graph(args.run_id)),
        "node_state": db.node_state(args.run_id),
        "approvals": [a.model_dump() for a in db.approvals(args.run_id)],
        "policy_decisions": db.policy_decisions(args.run_id),
        "graph_versions": db.graph_versions(args.run_id),
        "artifacts": db.artifacts(args.run_id),
        "metrics": compute_metrics(db, args.run_id),
    }
    if args.events:
        ev = db.events(args.run_id)
        payload["events"] = ev[-args.events :] if args.events > 0 else ev
    print(json.dumps(payload, indent=2, default=str))


def _cmd_approve(args: argparse.Namespace) -> None:
    db = _ledger()
    note = args.note
    if args.assumptions:
        note = (note + " " + json.dumps({"selected_assumptions": args.assumptions.split(",")})).strip()
    req = db.resolve_approval(args.approval_id, args.decision, args.reviewer, note)
    if req is None:
        raise SystemExit("approval not found")
    print(json.dumps(req.model_dump(), indent=2))


def _cmd_metrics(args: argparse.Namespace) -> None:
    print(json.dumps(compute_metrics(_ledger(), args.run_id), indent=2))


def _cmd_doctor(args: argparse.Namespace) -> None:
    key = os.environ.get("LLM_API_KEY", "")
    base = os.environ.get("LLM_BASE_URL", "https://generativelanguage.googleapis.com/v1beta/openai/").rstrip("/")
    model = os.environ.get("LLM_MODEL", "gemini-flash-latest")
    print(f"python=3.13+  db={DB_PATH}  llm_mode={os.environ.get('LLM_MODE', 'off')}")
    if not key:
        print("LLM_API_KEY not set — deterministic mode ready, LLM disabled")
        return
    try:
        with httpx.Client(timeout=10.0) as client:
            r = client.get(f"{base}/models", headers={"Authorization": f"Bearer {key}"})
            r.raise_for_status()
            models = [m["id"] for m in r.json().get("data", [])]
        print(f"LLM connectivity=OK  configured_model={model}  available_models={len(models)}")
        print("available:", ", ".join(models[:8]))
    except httpx.HTTPError as exc:
        print(f"LLM connectivity=FAILED ({type(exc).__name__}); deterministic fallback remains available")


def _cmd_serve(args: argparse.Namespace) -> None:
    from .api import create_app

    application = create_app()
    uvicorn.run(application, host=args.host, port=args.port, log_level="info")


def main() -> None:
    load_dotenv(ROOT / ".env")
    p = argparse.ArgumentParser(prog="orchestrator", description="Governed SDLC orchestrator")
    sub = p.add_subparsers(dest="command", required=True)

    r = sub.add_parser("run", help="Execute a scenario")
    r.add_argument("--scenario", required=True, choices=["greenfield", "brownfield", "ambiguous"])
    r.add_argument("--llm-mode", default="off", choices=["off", "assist", "author"])
    r.add_argument("--auto-approve", action="store_true", help="Auto-approve gates (unattended demos only)")
    r.add_argument("--reviewer-script", help="JSON mapping node/rule -> {decision, reviewer, note, selected_assumptions}")
    r.add_argument("--run-id")
    r.add_argument("--json", action="store_true")
    r.set_defaults(func=lambda a: asyncio.run(_cmd_run(a)))

    ls = sub.add_parser("list", help="List runs")
    ls.add_argument("--json", action="store_true")
    ls.set_defaults(func=_cmd_list)

    sh = sub.add_parser("show", help="Show a run's graph, gates, approvals, and metrics")
    sh.add_argument("run_id")
    sh.add_argument("--events", type=int, default=0, help="Also print last N ledger events (0 = all)")
    sh.set_defaults(func=_cmd_show)

    ap = sub.add_parser("approve", help="Resolve a pending human approval")
    ap.add_argument("approval_id")
    ap.add_argument("--decision", default="approve", choices=["approve", "reject"])
    ap.add_argument("--reviewer", default="human_reviewer")
    ap.add_argument("--note", default="")
    ap.add_argument("--assumptions", help="Comma-separated selected assumptions for ambiguous scenario")
    ap.set_defaults(func=_cmd_approve)

    m = sub.add_parser("metrics", help="Ledger-derived reliability metrics")
    m.add_argument("--run-id")
    m.set_defaults(func=_cmd_metrics)

    d = sub.add_parser("doctor", help="Check environment and optional LLM connectivity")
    d.set_defaults(func=_cmd_doctor)

    s = sub.add_parser("serve", help="Start the API + Web UI")
    s.add_argument("--host", default=os.environ.get("ORCHESTRATOR_HOST", "127.0.0.1"))
    s.add_argument("--port", type=int, default=int(os.environ.get("ORCHESTRATOR_PORT", "8000")))
    s.set_defaults(func=_cmd_serve)

    args = p.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
