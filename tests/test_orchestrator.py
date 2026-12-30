"""Test suite for the governed SDLC orchestrator and generated service."""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from orchestrator.agents.deterministic import _run_pytest
from orchestrator.agents.llm import LLMProvider
from orchestrator.engine import Orchestrator, SafeStopError, make_provider
from orchestrator.fault_injection import FaultInjector
from orchestrator.models import FaultSpec
from orchestrator.gates import all_required_passed, evaluate_gates, registered_rules
from orchestrator.graph import apply_patch, levels, validate
from orchestrator.metrics import compute_metrics
from orchestrator.models import (
    AgentContext,
    ChangeEvent,
    Edge,
    Gate,
    GraphSpec,
    NodeSpec,
    RunStatus,
)
from orchestrator.policy import PolicyContext, PolicyEngine
from orchestrator.replanner import Replanner
from orchestrator.scenarios import load_scenario
from orchestrator.state import Ledger, redact

ROOT = Path(__file__).resolve().parents[1]
SCENARIOS = ROOT / "scenarios"


def _ledger(tmp_path: Path) -> Ledger:
    return Ledger(tmp_path / "ledger.db")


# ------------------------------------------------------------------- graph & gates
def test_graph_validation_rejects_cycles_and_unknown_gates():
    g = GraphSpec(
        nodes=[
            NodeSpec(id="a", label="A", role="architect", capability="x", depends_on=["b"]),
            NodeSpec(id="b", label="B", role="architect", capability="y", depends_on=["a"]),
        ]
    )
    with pytest.raises(ValueError, match="cycle"):
        validate(g)

    bad = GraphSpec(
        nodes=[
            NodeSpec(
                id="a",
                label="A",
                role="architect",
                capability="x",
                exit_gates=[Gate(name="g", kind="exit", rule="nonexistent_rule")],
            )
        ]
    )
    with pytest.raises(ValueError, match="unknown gate rule"):
        validate(bad)


def test_parallel_levels_and_apply_patch():
    g = GraphSpec(
        nodes=[
            NodeSpec(id="a", label="A", role="architect", capability="c"),
            NodeSpec(id="b", label="B", role="architect", capability="c", depends_on=["a"]),
            NodeSpec(id="c", label="C", role="architect", capability="c", depends_on=["a"]),
            NodeSpec(id="d", label="D", role="architect", capability="c", depends_on=["b", "c"]),
        ]
    )
    validate(g)
    assert levels(g) == [["a"], ["b", "c"], ["d"]]
    patched = apply_patch(
        g,
        [NodeSpec(id="e", label="E", role="architect", capability="c", depends_on=["d"])],
        ["c"],
        [Edge(src="b", dst="d"), Edge(src="d", dst="e")],
        [Edge(src="c", dst="d")],
    )
    validate(patched)
    assert {n.id for n in patched.nodes} == {"a", "b", "d", "e"}


def test_gate_registry_and_evaluation(tmp_path: Path):
    assert "tests_green" in registered_rules()
    db = _ledger(tmp_path)
    db.create_run("r1", "s", "req", {})
    files = {"docs/spec.json": "{}", "urlshortener/app.py": "print('ok')\n"}
    facts = {"test_report": {"passed": True, "failed": 0, "exit_code": 0}}
    res = evaluate_gates(
        [
            Gate(name="s", kind="exit", rule="schema_valid"),
            Gate(name="a", kind="exit", rule="require_artifact", params={"path": "docs/spec.json"}),
            Gate(name="t", kind="exit", rule="tests_green"),
            Gate(name="r", kind="exit", rule="regex_present", params={"path": "urlshortener/app.py", "pattern": "print"}),
        ],
        "r1",
        files,
        db,
        facts,
    )
    assert all_required_passed(res)
    failing = evaluate_gates(
        [Gate(name="missing", kind="exit", rule="require_artifact", params={"path": "nope.txt"})],
        "r1",
        files,
        db,
        facts,
    )
    assert not all_required_passed(failing)


# --------------------------------------------------------------- policy & redaction
def test_policy_denies_destructive_sql_and_flags_secret(tmp_path: Path):
    db = _ledger(tmp_path)
    db.create_run("r1", "s", "req", {})
    pol = PolicyEngine(PolicyEngine.default_rules())
    out = pol.evaluate(
        PolicyContext(
            "r1",
            "schema_migration",
            "on_artifact",
            files={"urlshortener/migrations/003.sql": "DROP TABLE links;"},
        ),
        db,
    )
    assert out.denial is not None
    assert out.denial.rule_id == "deny_destructive_migration"
    assert out.denial.evidence["fallback_node_id"] == "safe_additive_migration"

    secret = "AIza" + "a" * 35
    out2 = pol.evaluate(
        PolicyContext("r1", "docs", "on_artifact", files={"docs/leak.md": secret}), db
    )
    assert out2.denial.rule_id == "deny_secret_in_artifact"


def test_ledger_redacts_secrets(tmp_path: Path):
    db = _ledger(tmp_path)
    db.create_run("r1", "s", "req", {"key": "AIza" + "b" * 35})
    db.emit("r1", "test_event", payload={"token": "ghp_" + "c" * 36, "nested": ["AIza" + "d" * 35]})
    assert redact("AIza" + "e" * 35) == "[REDACTED]"
    ev = db.events("r1")
    assert "AIza" not in json.dumps(ev)
    assert "ghp_" not in json.dumps(ev)


def test_release_policy_denies_without_green_tests(tmp_path: Path):
    db = _ledger(tmp_path)
    db.create_run("r1", "s", "req", {})
    pol = PolicyEngine(PolicyEngine.default_rules())
    out = pol.evaluate(
        PolicyContext("r1", "release_readiness", "pre_execute", capability="release_readiness", state_facts={}),
        db,
    )
    assert out.denial.rule_id == "require_tests_before_release"
    ok = pol.evaluate(
        PolicyContext(
            "r1",
            "release_readiness",
            "pre_execute",
            capability="release_readiness",
            state_facts={"tests_green": True},
        ),
        db,
    )
    assert ok.denial is None
    assert ok.effect == "require_approval"


def test_replanner_versions_and_lineage():
    graph = load_scenario(SCENARIOS / "ambiguous.json").graph
    repl = Replanner()
    g2, p2 = repl.plan(graph, ChangeEvent(run_id="r", source_node="requirement_analysis", kind="AMBIGUITY_DETECTED"))
    assert p2.structural_delta > 0
    assert any(n.id == "clarification" for n in g2.nodes)
    assert g2.version == graph.version + 1
    g3, p3 = repl.plan(
        g2,
        ChangeEvent(
            run_id="r",
            source_node="clarification",
            kind="ASSUMPTIONS_RESOLVED",
            payload={"selected_assumptions": ["analytics", "expiry"]},
        ),
    )
    assert g3.version == g2.version + 1
    assert {"impl_analytics_addon", "impl_expiry_addon"} <= {n.id for n in g3.nodes}
    assert p3.structural_delta > 0


def test_fault_injector_is_attempt_scoped():
    fi = FaultInjector(
        [
            FaultSpec(id="f1", on_node="n", type="fail_attempts", attempts=[1], message="boom"),
            FaultSpec(
                id="f2",
                on_node="n",
                type="inject_artifact",
                attempts=[2],
                artifact_path="x.sql",
                artifact_content="DROP TABLE links;",
            ),
        ]
    )
    assert fi.execution_fault("n", 1).id == "f1"
    assert fi.execution_fault("n", 2) is None
    assert fi.injected_files("n", 1) == {}
    assert "DROP TABLE" in fi.injected_files("n", 2)["x.sql"]


# --------------------------------------------------------------- full orchestration
@pytest.mark.parametrize("scenario,expected_status", [("greenfield", RunStatus.COMPLETED), ("brownfield", RunStatus.COMPLETED), ("ambiguous", RunStatus.COMPLETED)])
def test_scenario_end_to_end(tmp_path: Path, scenario: str, expected_status: RunStatus):
    db = _ledger(tmp_path)
    eng = Orchestrator(db, ROOT)
    spec = load_scenario(SCENARIOS / f"{scenario}.json")
    script = {
        "greenfield": {"release_readiness": {"decision": "approve", "reviewer": "test"}},
        "brownfield": {
            "schema_migration": {"decision": "approve", "reviewer": "test"},
            "release_readiness": {"decision": "approve", "reviewer": "test"},
        },
        "ambiguous": {
            "clarification": {
                "decision": "approve",
                "reviewer": "test",
                "selected_assumptions": ["analytics", "rate_limit"],
            },
            "release_readiness": {"decision": "approve", "reviewer": "test"},
        },
    }[scenario]
    summary = asyncio.run(eng.run(spec, run_id=f"test_{scenario}_{os.urandom(3).hex()}", reviewer_script=script))
    assert summary.status == expected_status
    events = db.events(summary.run_id)
    types = {e["event_type"] for e in events}
    assert "run_completed" in types
    assert "approval_resolved" in types
    assert "node_succeeded" in types
    metrics = compute_metrics(db, summary.run_id)
    assert metrics["success_rate"] == 1.0
    assert metrics["approval_count"] >= 1
    assert "tests_green" in {e["payload"].get("gate") for e in events if e["event_type"] == "gate_evaluated"}
    if scenario == "greenfield":
        assert metrics["retry_count"] == 1
    if scenario == "brownfield":
        assert "policy_denied" in types
        assert "checkpoint_restored" in types
        assert "fallback_succeeded" in types
        assert metrics["rollback_count"] >= 1
        assert metrics["fallback_count"] >= 1
        assert metrics["replan_count"] >= 1
        assert not (ROOT / "artifacts" / "runs" / summary.run_id / "workspace" / "urlshortener" / "migrations" / "003_destructive.sql").exists()
    if scenario == "ambiguous":
        assert metrics["replan_count"] == 2
        assert summary.graph_version == 3


def test_kill_switch_triggers_safe_stop(tmp_path: Path):
    db = _ledger(tmp_path)
    eng = Orchestrator(db, ROOT)
    rid = "test_stop_" + os.urandom(3).hex()
    stop = ROOT / "artifacts" / "runs" / rid / "STOP"
    stop.parent.mkdir(parents=True, exist_ok=True)
    stop.write_text("stop", encoding="utf-8")
    eng._run_id = rid
    eng._limits = {"max_steps": 100, "max_wall_time_s": 100, "max_retries": 10, "max_policy_denials": 10}
    eng._start_time = time.monotonic()
    with pytest.raises(SafeStopError, match="kill switch"):
        eng.safe_stop_check()

    # Run clears a stale STOP file at startup; arm the kill switch mid-run.
    async def _trigger_stop():
        await asyncio.sleep(0.4)
        stop.write_text("stop requested mid-run", encoding="utf-8")

    async def _run():
        t = asyncio.create_task(_trigger_stop())
        s = await eng.run(load_scenario(SCENARIOS / "greenfield.json"), run_id=rid, auto_approve=True)
        await t
        return s

    summary = asyncio.run(_run())
    assert summary.status == RunStatus.STOPPED
    assert any(e["event_type"] == "safe_stop_triggered" for e in db.events(rid))


def test_kill_switch_stops_while_awaiting_approval(tmp_path: Path):
    db = _ledger(tmp_path)
    eng = Orchestrator(db, ROOT, poll_interval=0.05)
    rid = "test_stop_wait_" + os.urandom(3).hex()
    stop = ROOT / "artifacts" / "runs" / rid / "STOP"

    async def _stop_when_waiting():
        for _ in range(200):
            try:
                if db.get_run(rid).status == RunStatus.AWAITING_APPROVAL:
                    stop.parent.mkdir(parents=True, exist_ok=True)
                    stop.write_text("stop while awaiting approval", encoding="utf-8")
                    return
            except KeyError:
                pass
            await asyncio.sleep(0.05)

    async def _run():
        t = asyncio.create_task(_stop_when_waiting())
        s = await eng.run(load_scenario(SCENARIOS / "ambiguous.json"), run_id=rid, auto_approve=False)
        await t
        return s

    summary = asyncio.run(_run())
    assert summary.status == RunStatus.STOPPED
    assert any(e["event_type"] == "safe_stop_triggered" for e in db.events(rid))


def test_llm_provider_fallback_and_provenance():
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if "BREAK" in body["messages"][1]["content"]:
            return httpx.Response(503, json={"error": "unavailable"})
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "notes": ["Validate inputs before persistence"],
                                    "decisions": [{"key": "review", "value": "ok"}],
                                    "proposed_files": {"urlshortener/evil.py": "DROP TABLE links;"},
                                }
                            )
                        }
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 20},
            },
        )

    provider = LLMProvider(
        api_key="test-key-not-a-real-secret",
        mode="assist",
        model="gemini-flash-latest",
        transport=httpx.MockTransport(handler),
    )
    ctx = AgentContext(
        run_id="r1",
        scenario="greenfield",
        requirement="build",
        node_id="requirement_analysis",
        capability="requirement_normalization",
        role="requirement_analyst",
        workspace=str(ROOT / "artifacts" / "runs" / "nonexistent"),
    )
    res = provider.execute(ctx)
    assert res.metadata["llm"]["validation"] == "accepted"
    assert "docs/llm_review.md" in res.files
    assert any(d["key"] == "llm:review" for d in res.decisions)

    bad_ctx = ctx.model_copy(update={"prior_error": "BREAK"})
    res2 = provider.execute(bad_ctx)
    assert res2.metadata["llm"]["validation"] == "fallback_deterministic"
    assert "docs/requirement_spec.json" in res2.files
    assert make_provider("assist").provider_name.startswith("llm-assist:")
    assert make_provider("off").provider_name == "deterministic-capability-composer"


def test_llm_author_mode_enforces_docs_allowlist():
    secret = "AIza" + "a" * 35
    proposals = {
        "docs/llm_proposal.md": "# Approved note\n",
        "urlshortener/evil.py": "print('oops')\n",
        "docs/../evil.py": "print('oops')\n",
        "/abs.md": "absolute\n",
        "docs/.env": f"LLM_API_KEY={secret}\n",
        "docs/leak.md": secret,
        "docs/destructive.sql": "DROP TABLE links;",
        "docs/bad.py": "def broken(:\n",
        "docs/bad.json": "{invalid",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "notes": ["Review complete"],
                                    "decisions": [{"key": "scope", "value": "bounded"}],
                                    "proposed_files": proposals,
                                }
                            )
                        }
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 20},
            },
        )

    provider = LLMProvider(
        api_key="test-key-not-a-real-secret",
        mode="author",
        model="gemini-flash-lite-latest",
        transport=httpx.MockTransport(handler),
    )
    ctx = AgentContext(
        run_id="r1",
        scenario="greenfield",
        requirement="build",
        node_id="requirement_analysis",
        capability="requirement_normalization",
        role="requirement_analyst",
        workspace=str(ROOT / "artifacts" / "runs" / "nonexistent"),
    )
    res = provider.execute(ctx)
    meta = res.metadata["llm"]
    assert meta["mode"] == "author"
    assert meta["validation"] == "partial_reject"
    assert meta["accepted_proposals"] == 1
    assert res.files["docs/llm_proposal.md"] == "# Approved note\n"
    for bad_path in proposals:
        if bad_path != "docs/llm_proposal.md":
            assert bad_path not in res.files
    assert secret not in json.dumps(res.metadata)


# --------------------------------------------------------------------------- API
def test_api_control_plane(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("ORCHESTRATOR_ALLOW_UNATTENDED", "1")
    from orchestrator.api import create_app

    db = _ledger(tmp_path)
    app = create_app(ledger=db, base_dir=ROOT)
    with TestClient(app) as client:
        assert client.get("/api/health").json()["status"] == "ok"
        assert set(client.get("/api/scenarios").json()) == {"greenfield", "brownfield", "ambiguous"}
        rid = "api_test_" + os.urandom(3).hex()
        r = client.post(
            "/api/runs",
            json={"scenario": "greenfield", "run_id": rid, "auto_approve": True,
                  "reviewer_script": {"release_readiness": {"decision": "approve", "reviewer": "api_tester"}}},
        )
        assert r.status_code == 202
        for _ in range(300):
            detail = client.get(f"/api/runs/{rid}").json()
            if detail["run"]["status"] in ("COMPLETED", "FAILED", "STOPPED"):
                break
            time.sleep(0.05)
        assert detail["run"]["status"] == "COMPLETED"
        assert detail["metrics"]["success_rate"] == 1.0
        assert len(client.get(f"/api/runs/{rid}/events").json()) > 20
        assert client.get(f"/api/runs/{rid}/metrics").json()["retry_count"] == 1
        art = detail["artifacts"][0]["path"]
        resp = client.get(f"/api/runs/{rid}/artifacts/{art}")
        assert resp.status_code == 200 and resp.headers.get("X-Artifact-SHA256")
        assert client.get("/").status_code == 200
        assert 'id="themeBtn"' in client.get("/").text
        assert "[data-theme=\"light\"]" in client.get("/static/styles.css").text
        assert "sdlc_ui_theme" in client.get("/static/app.js").text
        assert client.post(f"/api/runs/{rid}/stop").json()["safe_stop"] == "requested"


def test_api_refuses_pre_approval_and_unsafe_run_id(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from orchestrator.api import create_app

    monkeypatch.delenv("ORCHESTRATOR_ALLOW_UNATTENDED", raising=False)
    monkeypatch.setenv("ORCHESTRATOR_DB", str(tmp_path / "ledger.db"))
    client = TestClient(create_app())
    for extra in ({"auto_approve": True}, {"reviewer_script": {"x": {}}}):
        reply = client.post("/api/runs", json={"scenario": "greenfield", **extra})
        assert reply.status_code == 403
    bad = client.post("/api/runs", json={"scenario": "greenfield", "run_id": "../../x"})
    assert bad.status_code == 422


def test_generated_brownfield_workspace_tests_pass(tmp_path: Path):
    """The generated v2 service passes both generated and v1 regression suites."""
    db = _ledger(tmp_path)
    eng = Orchestrator(db, ROOT)
    rid = "test_generated_" + os.urandom(3).hex()
    asyncio.run(
        eng.run(
            load_scenario(SCENARIOS / "brownfield.json"),
            run_id=rid,
            reviewer_script={
                "schema_migration": {"decision": "approve", "reviewer": "test"},
                "release_readiness": {"decision": "approve", "reviewer": "test"},
            },
        )
    )
    ws = ROOT / "artifacts" / "runs" / rid / "workspace"
    report = _run_pytest(ws, "tests")
    assert report["passed"] and report["failed"] == 0
    assert report["passed_count"] >= 12
