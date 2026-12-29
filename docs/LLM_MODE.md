## Overview

By default, this project builds the URL shortener offline using a safe, predictable builder—no AI API key required. When you enable an LLM, it works like a supervised assistant rather than taking over:

- **In `assist` mode**, the LLM reviews each step and writes helpful notes (`docs/llm_review.md`) and decisions, while the deterministic builder still writes all code and tests.
- **In `author` mode**, the LLM can also propose documentation files under `docs/` (code-enforced path allowlist), which are only accepted if they pass every syntax, security, and quality check.
- **Safe by design:** If the AI is unavailable, returns an error, or proposes anything unsafe, the system automatically falls back to the deterministic builder—so rules, tests, and human approvals always stay in charge.

---

# Optional LLM Assist (Gemini)

The orchestrator runs offline and deterministically by default
(`LLM_MODE=off`). An OpenAI-compatible LLM adapter is available for assisted
review and decision proposals.

## Configuration

```powershell
copy .env.example .env
# edit .env: set LLM_API_KEY=<your key>; default LLM_MODEL=gemini-flash-lite-latest
.venv\Scripts\python.exe -m orchestrator.cli doctor
.venv\Scripts\python.exe -m orchestrator.cli run --scenario greenfield --llm-mode assist
```

`.env` is gitignored and `.env.example` is the only committed template.
`LLM_BASE_URL` defaults to
`https://generativelanguage.googleapis.com/v1beta/openai/` (and works with any
OpenAI-compatible `/chat/completions` provider, such as OpenRouter or other
Gemini models like `gemini-flash-latest`).

> **Note:** `orchestrator doctor` checks `GET /models` connectivity. If
> `LLM_API_KEY` is missing during `orchestrator run --llm-mode assist|author`,
> the run still completes deterministically (`validation: skipped_no_key`).

## Modes

| Mode | Behavior |
| --- | --- |
| `off` | Deterministic capability composer only (default) |
| `assist` | Deterministic baseline + LLM review notes (`docs/llm_review.md`) and `llm:`-prefixed decisions |
| `author` | Deterministic baseline + review notes/decisions + validated `proposed_files` restricted to `docs/` by a code-enforced allowlist, under the same gates/policy |

## Why the LLM is an untrusted proposal engine

- Every response must be valid JSON matching the expected schema.
- Proposed paths are restricted to `docs/` by a code-enforced allowlist (no
  traversal, absolute paths, or hidden files); Python files must parse with
  `ast.parse`; JSON files must parse with `json.loads`.
- Secret-like strings and destructive SQL (`DROP`/`TRUNCATE`) are rejected.
- The LLM cannot bypass entry/exit gates, policy verdicts, or human approvals.
- `llm_provenance` ledger events record model, mode, prompt/response SHA-256,
  token usage, latency, and validation result (`accepted`, `partial_reject`,
  `fallback_deterministic`, `skipped_no_key`).
- Network errors, HTTP errors (`429`/`503`), rate limits, or invalid JSON
  trigger automatic **per-node** deterministic fallback (`fallback_deterministic`)
  with an explicit `llm_provenance` ledger event—so transient API errors do not
  fail the run.

### Fallback terminology

`validation: fallback_deterministic` in `llm_provenance` is an **agent-level**
degradation: the deterministic result for that node is used and the node still
succeeds, with no checkpoint rollback. It is distinct from `fallback_count` in
`metrics.json`, which counts **orchestrator-level** recovery (`fallback_invoked`
→ `safe_additive_migration`) after a gate or policy failure.

## Committed assisted evidence

`evidence/ev_gemini_assisted/` is a committed Gemini-assisted greenfield run
(`gemini-flash-lite-latest`, `assist` mode) containing 9 `llm_provenance` events:
8 `accepted` and 1 `fallback_deterministic` from a transient `HTTPStatusError`
on `core_api`. Gates, policy, retry, and human release approval were unchanged
from the deterministic run.

To regenerate it (requires `LLM_API_KEY` in `.env`):

```powershell
.venv\Scripts\python.exe scripts/generate_evidence.py --llm-mode assist
```
