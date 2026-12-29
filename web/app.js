/* Zero-build control plane UI for the governed SDLC orchestrator. */
const state = {
  scenarios: {},
  runs: [],
  runId: null,
  detail: null,
  events: [],
  globalMetrics: {},
  activeTab: "graph",
  selectedNode: null,
  selectedArtifact: null,
  approvalSignature: null,
  approvalDrafts: {},
  stopRequestedRunId: null,
};

const STOPPABLE_STATUSES = new Set([
  "CREATED",
  "PLANNING",
  "AWAITING_APPROVAL",
  "RUNNING",
  "PAUSED",
  "REPLANNING",
  "ROLLING_BACK",
]);

const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({
  "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
}[c]));

function toast(msg) {
  const el = $("toast");
  el.textContent = msg;
  el.style.display = "block";
  clearTimeout(toast._t);
  toast._t = setTimeout(() => (el.style.display = "none"), 3200);
}

async function api(path, opts = {}) {
  const r = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...opts,
  });
  if (!r.ok) {
    let detail = r.statusText;
    try { detail = (await r.json()).detail || detail; } catch (_) {}
    throw new Error(detail);
  }
  return r.json();
}

async function bootstrap() {
  state.scenarios = await api("/api/scenarios");
  const sel = $("scenario");
  for (const [name, s] of Object.entries(state.scenarios)) {
    const opt = document.createElement("option");
    opt.value = name;
    opt.textContent = `${name} — ${s.nodes} nodes`;
    opt.title = s.description;
    sel.appendChild(opt);
  }
  await refreshAll();
  setInterval(refreshAll, 2500);
}

async function refreshAll() {
  try {
    state.runs = await api("/api/runs");
    state.globalMetrics = await api("/api/metrics");
    if (!state.runId && state.runs.length) state.runId = state.runs[0].run_id;
    renderRuns();
    renderGlobalMetrics();
    if (state.runId) {
      state.detail = await api(`/api/runs/${encodeURIComponent(state.runId)}?include_events=400`);
      state.events = state.detail.events || [];
      renderAll();
    }
  } catch (e) {
    toast(`Refresh failed: ${e.message}`);
  }
}

function renderRuns() {
  const list = $("runList");
  list.innerHTML = state.runs.length
    ? state.runs.map((r) => `
      <div class="run-item ${r.run_id === state.runId ? "active" : ""}" data-run="${esc(r.run_id)}">
        <div class="top"><span>${esc(r.scenario)}</span><span class="status-pill status-${esc(r.status)}">${esc(r.status)}</span></div>
        <div class="meta">${esc(r.run_id)} · v${r.graph_version} · ${esc(r.created_at.slice(11, 19))}</div>
      </div>`).join("")
    : `<div class="meta">No runs yet. Choose a scenario and click Run.</div>`;
  list.querySelectorAll(".run-item").forEach((el) => el.onclick = () => {
    state.runId = el.dataset.run;
    state.selectedNode = null;
    state.selectedArtifact = null;
    refreshAll();
  });
}

function renderGlobalMetrics() {
  const m = state.globalMetrics;
  $("globalMetrics").innerHTML = [
    ["Runs", m.runs_total ?? 0],
    ["Success rate", m.success_rate == null ? "-" : `${Math.round(m.success_rate * 100)}%`],
    ["Retries", m.retry_count ?? 0],
    ["Rollbacks", m.rollback_count ?? 0],
    ["Replans", m.replan_count ?? 0],
    ["Policy denials", m.policy_denial_count ?? 0],
    ["MTTR p50", m.mttr_seconds_p50 == null ? "-" : `${m.mttr_seconds_p50}s`],
  ].map(([k, v]) => `<div><span>${esc(k)}</span><b>${esc(v)}</b></div>`).join("");
}

function updateStopButton() {
  const btn = $("stopBtn");
  if (!btn) return;
  const status = state.detail?.run?.status;
  const isActive = Boolean(state.runId && status && STOPPABLE_STATUSES.has(status));
  const alreadyRequested = Boolean(state.runId && state.stopRequestedRunId === state.runId);
  btn.disabled = !isActive || alreadyRequested;
  if (alreadyRequested && isActive) {
    btn.title = "Safe-stop requested";
  } else if (isActive) {
    btn.title = "Request safe-stop for the active run";
  } else {
    btn.title = "Active only while the DAG is running or waiting";
  }
}

function renderAll() {
  const d = state.detail;
  if (!d) {
    updateStopButton();
    return;
  }
  const run = d.run;
  if (!STOPPABLE_STATUSES.has(run.status) && state.stopRequestedRunId === run.run_id) {
    state.stopRequestedRunId = null;
  }
  updateStopButton();
  $("runHeader").innerHTML = `
    <div>
      <h2>${esc(run.scenario)} <span class="status-pill status-${esc(run.status)}">${esc(run.status)}</span></h2>
      <div class="req">${esc(run.requirement)}</div>
      <div class="meta" style="margin-top:6px;color:var(--muted)">${esc(run.run_id)} · graph v${run.graph_version} · provider: ${esc(run.metadata.provider || "deterministic")}</div>
    </div>
    <div style="text-align:right;color:var(--muted);font-size:11px">
      <div>e2e p50: ${d.metrics.e2e_latency_seconds_p50 ?? "-"}s</div>
      <div>retries: ${d.metrics.retry_count} · rollbacks: ${d.metrics.rollback_count}</div>
      <div>replans: ${d.metrics.replan_count} · denials: ${d.metrics.policy_denial_count}</div>
    </div>`;
  const pending = d.approvals.filter((a) => a.status === "PENDING").length;
  $("approvalBadge").textContent = pending;
  renderGraph();
  renderApprovals();
  renderLedger();
  renderArtifacts();
  renderMetrics();
  if (state.selectedArtifact) loadPreview(state.selectedArtifact);
}

function statusOf(nodeId) {
  return (state.detail?.node_state?.[nodeId] || {}).status || "PENDING";
}

function renderGraph() {
  const g = state.detail.graph;
  const levels = new Map();
  for (const n of g.nodes) {
    if (!levels.has(n.level)) levels.set(n.level, []);
    levels.get(n.level).push(n);
  }
  $("graphMeta").textContent = `graph v${state.detail.run.graph_version} · ${g.nodes.length} nodes · ${g.edges.length} edges · ${[...levels.keys()].length} levels`;
  $("graphLevels").innerHTML = [...levels.keys()].sort((a, b) => a - b).map((lvl) => `
    <div class="level">
      <div class="level-label">Level ${lvl}</div>
      ${levels.get(lvl).map((n) => {
        const st = statusOf(n.id);
        return `<div class="node-card ${st}" data-node="${esc(n.id)}">
          <div class="n-title">${esc(n.label)}</div>
          <div class="n-role">${esc(n.role)} · ${esc(n.capability)}</div>
          <div class="n-tags">
            <span class="tag">${esc(st)}</span>
            ${n.entry_gates.length ? `<span class="tag gate">${n.entry_gates.length} entry</span>` : ""}
            ${n.exit_gates.length ? `<span class="tag gate">${n.exit_gates.length} exit</span>` : ""}
            ${n.approval_required ? `<span class="tag approval">approval</span>` : ""}
            ${n.fallback_node_id ? `<span class="tag approval">fallback</span>` : ""}
          </div>
        </div>`;
      }).join("")}
    </div>`).join("");
  $("graphLevels").querySelectorAll(".node-card").forEach((el) => el.onclick = () => {
    state.selectedNode = el.dataset.node;
    renderNodeDetail();
  });
  requestAnimationFrame(drawEdges);
  renderNodeDetail();
}

function drawEdges() {
  const svg = $("edgeLayer");
  const canvas = $("graphCanvas");
  const base = canvas.getBoundingClientRect();
  svg.setAttribute("viewBox", `0 0 ${canvas.scrollWidth} ${canvas.scrollHeight}`);
  const paths = [];
  for (const n of state.detail.graph.nodes) {
    for (const dep of n.depends_on) {
      const a = canvas.querySelector(`[data-node="${CSS.escape(dep)}"]`);
      const b = canvas.querySelector(`[data-node="${CSS.escape(n.id)}"]`);
      if (!a || !b) continue;
      const ra = a.getBoundingClientRect(), rb = b.getBoundingClientRect();
      const x1 = ra.right - base.left + canvas.scrollLeft, y1 = ra.top + ra.height / 2 - base.top + canvas.scrollTop;
      const x2 = rb.left - base.left + canvas.scrollLeft, y2 = rb.top + rb.height / 2 - base.top + canvas.scrollTop;
      const mx = (x1 + x2) / 2;
      const css = getComputedStyle(document.documentElement);
      const ok = css.getPropertyValue("--green").trim() || "#3ddc97";
      const idle = css.getPropertyValue("--edge").trim() || "#405470";
      const color = statusOf(dep) === "SUCCEEDED" ? ok : idle;
      paths.push(`<path d="M ${x1} ${y1} C ${mx} ${y1}, ${mx} ${y2}, ${x2} ${y2}" fill="none" stroke="${color}" stroke-width="1.5" opacity="0.8" />`);
    }
  }
  svg.innerHTML = paths.join("");
}

function renderNodeDetail() {
  const el = $("nodeDetail");
  const nid = state.selectedNode;
  if (!nid) { el.innerHTML = `<span style="color:var(--muted)">Click a node to inspect its gate evaluations, policy decisions, and ledger events.</span>`; return; }
  const node = state.detail.graph.nodes.find((n) => n.id === nid);
  const ev = state.events.filter((e) => e.node_id === nid);
  el.innerHTML = `
    <div style="display:flex;justify-content:space-between;align-items:center">
      <b>${esc(node?.label || nid)}</b>
      <span class="status-pill status-${esc(statusOf(nid))}">${esc(statusOf(nid))}</span>
    </div>
    <div style="color:var(--muted);margin:4px 0 8px">role: ${esc(node?.role)} · capability: ${esc(node?.capability)} · deps: ${esc((node?.depends_on || []).join(", ") || "none")}</div>
    ${ev.slice(-12).map((e) => `<div style="font-size:11px;border-top:1px solid var(--line);padding:3px 0">
      <span style="color:var(--muted)">#${e.seq} v${e.graph_version}</span>
      <span class="ev-type ${esc(e.event_type)}"> ${esc(e.event_type)}</span>
      <span style="color:var(--muted)"> — ${esc(JSON.stringify(e.payload).slice(0, 180))}</span>
    </div>`).join("")}`;
}

function renderApprovals() {
  const all = state.detail.approvals || [];
  const sig = `${state.runId}|${all.map((a) => `${a.id}:${a.status}`).join(",")}`;
  if (state.approvalSignature === sig) return;
  state.approvalSignature = sig;

  const active = document.activeElement;
  const activeCard = active?.closest?.(".approval-card");
  const focusInfo = activeCard
    ? {
        id: activeCard.dataset.approvalId,
        cls: active.classList.contains("rev") ? "rev" : active.classList.contains("note") ? "note" : null,
        start: active.selectionStart,
        end: active.selectionEnd,
      }
    : null;

  $("approvals").innerHTML = all.length ? all.slice().reverse().map((a) => {
    const isAssumption = /assumption|scope|clarif/i.test(a.title + a.rationale + a.node_id);
    const assumptionChoices = ["analytics", "expiry", "rate_limit", "custom_alias"];
    const draft = state.approvalDrafts[a.id] || {};
    const revVal = draft.rev ?? "human_reviewer";
    const noteVal = draft.note ?? "";
    const checkedAssumps = draft.assumptions || assumptionChoices;
    return `<div class="approval-card ${esc(a.status)}" data-approval-id="${esc(a.id)}">
      <div class="approval-head">
        <h3>${esc(a.title)}</h3>
        <span class="status-pill status-${a.status === "APPROVED" ? "COMPLETED" : a.status === "REJECTED" ? "FAILED" : "AWAITING_APPROVAL"}">${esc(a.status)}</span>
      </div>
      <div class="rationale">${esc(a.rationale)} · node: <code>${esc(a.node_id)}</code> · decision: <code>${esc(a.decision_id)}</code></div>
      ${a.status === "PENDING" ? `
        ${isAssumption ? `<div class="assumption-box">
          <b style="width:100%">Select assumptions to approve (dynamically re-plans capability branches):</b>
          ${assumptionChoices.map((c) => `<label class="check"><input type="checkbox" class="assump" value="${c}" ${checkedAssumps.includes(c) ? "checked" : ""} /> ${c}</label>`).join("")}
        </div>` : `<details style="margin:6px 0"><summary style="cursor:pointer;color:var(--accent)">Evidence</summary><pre style="font-size:11px;color:var(--muted)">${esc(JSON.stringify(a.evidence, null, 2))}</pre></details>`}
        <div class="approval-form">
          <input class="rev" placeholder="reviewer" value="${esc(revVal)}" style="width:150px" />
          <input class="note" placeholder="review note" value="${esc(noteVal)}" style="flex:1;min-width:180px" />
          <button class="primary approve">Approve</button>
          <button class="danger reject">Reject</button>
        </div>` : `<div style="color:var(--muted);font-size:11px">Resolved by ${esc(a.reviewer || "-")} at ${esc(a.resolved_at || "-")} · note: ${esc(a.note || "-")}</div>`}
    </div>`;
  }).join("") : `<div style="color:var(--muted)">No approval checkpoints in this run yet.</div>`;

  document.querySelectorAll(".approval-card.PENDING").forEach((card) => {
    const id = card.dataset.approvalId;
    if (!id) return;
    const revInput = card.querySelector(".rev");
    const noteInput = card.querySelector(".note");
    const saveDraft = () => {
      state.approvalDrafts[id] = {
        rev: revInput.value,
        note: noteInput.value,
        assumptions: [...card.querySelectorAll(".assump:checked")].map((el) => el.value),
      };
    };
    revInput.oninput = saveDraft;
    noteInput.oninput = saveDraft;
    card.querySelectorAll(".assump").forEach((cb) => (cb.onchange = saveDraft));

    const submit = async (decision) => {
      const selected = [...card.querySelectorAll(".assump:checked")].map((el) => el.value);
      try {
        await api(`/api/approvals/${encodeURIComponent(id)}`, {
          method: "POST",
          body: JSON.stringify({
            decision,
            reviewer: revInput.value || "human_reviewer",
            note: noteInput.value,
            selected_assumptions: selected.length ? selected : null,
          }),
        });
        delete state.approvalDrafts[id];
        toast(`Approval ${decision}ed`);
        await refreshAll();
      } catch (e) { toast(`Approval failed: ${e.message}`); }
    };
    card.querySelector(".approve").onclick = () => submit("approve");
    card.querySelector(".reject").onclick = () => submit("reject");
  });

  if (focusInfo?.id && focusInfo.cls) {
    const el = document.querySelector(`.approval-card[data-approval-id="${CSS.escape(focusInfo.id)}"] .${focusInfo.cls}`);
    if (el) {
      el.focus();
      if (focusInfo.start != null && focusInfo.end != null) {
        el.setSelectionRange(focusInfo.start, focusInfo.end);
      }
    }
  }
}

function renderLedger() {
  const q = ($("eventFilter").value || "").toLowerCase();
  const filtered = state.events.filter((e) =>
    !q || [e.event_type, e.node_id, e.actor, JSON.stringify(e.payload)].join(" ").toLowerCase().includes(q));
  $("eventCount").textContent = `${filtered.length} events`;
  $("eventsTable").innerHTML = `
    <thead><tr><th>#</th><th>Time</th><th>Node</th><th>Event</th><th>Actor</th><th>Decision</th><th>Payload</th></tr></thead>
    <tbody>${filtered.map((e) => `<tr>
      <td>${e.seq}</td><td>${esc(e.ts.slice(11, 23))}</td><td><code>${esc(e.node_id || "-")}</code></td>
      <td class="ev-type ${esc(e.event_type)}">${esc(e.event_type)}</td><td>${esc(e.actor)}</td>
      <td><code>${esc(e.decision_id || "-")}</code></td>
      <td><details><summary style="cursor:pointer;color:var(--accent)">${esc(JSON.stringify(e.payload).slice(0, 90))}</summary>
        <pre style="font-size:11px;white-space:pre-wrap">${esc(JSON.stringify(e.payload, null, 2))}</pre></details></td>
    </tr>`).join("")}</tbody>`;
}

function renderArtifacts() {
  const arts = state.detail.artifacts || [];
  $("artifactsTable").innerHTML = `
    <thead><tr><th>Path</th><th>Producer</th><th>Size</th><th>SHA-256 (prefix)</th></tr></thead>
    <tbody>${arts.map((a) => `<tr class="art-row" data-path="${esc(a.path)}" style="cursor:pointer">
      <td><code>${esc(a.path)}</code></td><td>${esc(a.produced_by)}</td><td>${a.size_bytes}B</td>
      <td><code>${esc(a.sha256.slice(0, 16))}</code></td></tr>`).join("")}</tbody>`;
  document.querySelectorAll(".art-row").forEach((row) => row.onclick = () => {
    state.selectedArtifact = row.dataset.path;
    loadPreview(state.selectedArtifact);
  });
}

async function loadPreview(path) {
  $("previewHead").textContent = path;
  try {
    const text = await (await fetch(`/api/runs/${encodeURIComponent(state.runId)}/artifacts/${path}`)).text();
    $("previewBody").textContent = text.slice(0, 30000);
  } catch (e) { $("previewBody").textContent = `Preview failed: ${e.message}`; }
}

function renderMetrics() {
  const m = state.detail.metrics || {};
  const cards = [
    ["Success rate", m.success_rate == null ? "-" : `${Math.round(m.success_rate * 100)}%`],
    ["E2E latency p50", m.e2e_latency_seconds_p50 == null ? "-" : `${m.e2e_latency_seconds_p50}s`],
    ["E2E latency p95", m.e2e_latency_seconds_p95 == null ? "-" : `${m.e2e_latency_seconds_p95}s`],
    ["Retries", m.retry_count],
    ["Retry rate", `${Math.round((m.retry_rate || 0) * 100)}%`],
    ["Rollbacks", m.rollback_count],
    ["MTTR p50", m.mttr_seconds_p50 == null ? "-" : `${m.mttr_seconds_p50}s`],
    ["Replans", m.replan_count],
    ["Policy denials", m.policy_denial_count],
    ["Human approvals", m.approval_count],
    ["Safe stops", m.safe_stop_count],
    ["Approval wait p50", m.approval_wait_seconds_p50 == null ? "-" : `${m.approval_wait_seconds_p50}s`],
  ];
  $("metricsCards").innerHTML = cards.map(([k, v]) =>
    `<div class="metric-card"><div class="label">${esc(k)}</div><div class="value">${esc(v)}</div></div>`).join("");
  const versions = state.detail.graph_versions || [];
  $("graphVersions").innerHTML = `<b>Graph version lineage</b>` + versions.map((v) => `
    <div style="border-top:1px solid var(--line);padding:6px 0;font-size:12px">
      <code>v${v.version}</code> ${v.supersedes ? `(supersedes v${v.supersedes})` : "(initial)"}
      — ${esc(v.change_reason || "initial plan")} · ${esc(v.created_at.slice(11, 19))}
    </div>`).join("");
}

// Theme toggle (persisted locally; default light)
function applyTheme(theme) {
  document.documentElement.dataset.theme = theme;
  $("themeBtn").textContent = theme === "light" ? "☾" : "☀";
  $("themeBtn").title = theme === "light" ? "Switch to dark theme" : "Switch to light theme";
}
function initTheme() {
  let saved = null;
  try { saved = localStorage.getItem("sdlc_ui_theme"); } catch (_) {}
  applyTheme(saved === "dark" ? "dark" : "light");
  $("themeBtn").onclick = () => {
    const next = document.documentElement.dataset.theme === "light" ? "dark" : "light";
    applyTheme(next);
    try { localStorage.setItem("sdlc_ui_theme", next); } catch (_) {}
    if (state.activeTab === "graph") requestAnimationFrame(drawEdges);
  };
}
initTheme();

// Wiring
document.querySelectorAll(".tab").forEach((btn) => btn.onclick = () => {
  document.querySelectorAll(".tab").forEach((b) => b.classList.remove("active"));
  document.querySelectorAll(".tab-panel").forEach((p) => p.classList.remove("active"));
  btn.classList.add("active");
  state.activeTab = btn.dataset.tab;
  $(`tab-${state.activeTab}`).classList.add("active");
  if (state.activeTab === "graph") requestAnimationFrame(drawEdges);
});

$("launchBtn").onclick = async () => {
  try {
    const res = await api("/api/runs", {
      method: "POST",
      body: JSON.stringify({
        scenario: $("scenario").value,
        llm_mode: $("llmMode").value,
        auto_approve: $("autoApprove").checked,
      }),
    });
    state.runId = res.run_id;
    toast(`Started ${res.scenario} (${res.run_id})`);
    await refreshAll();
  } catch (e) { toast(`Launch failed: ${e.message}`); }
};
$("refreshBtn").onclick = refreshAll;
$("eventFilter").oninput = renderLedger;
$("stopBtn").onclick = async () => {
  const btn = $("stopBtn");
  if (!state.runId || btn.disabled) return;
  const targetRunId = state.runId;
  state.stopRequestedRunId = targetRunId;
  updateStopButton();
  try {
    await api(`/api/runs/${encodeURIComponent(targetRunId)}/stop`, { method: "POST" });
    toast("Safe-stop requested");
    await refreshAll();
  } catch (e) {
    if (state.stopRequestedRunId === targetRunId) state.stopRequestedRunId = null;
    updateStopButton();
    toast(e.message);
  }
};
window.addEventListener("resize", () => state.activeTab === "graph" && drawEdges());
bootstrap();
