"""Optional OpenAI-compatible LLM adapter (tested with Gemini).

The LLM is a *proposal engine*, not an authority: its output is schema-checked,
syntax-validated, policy-evaluated, and gated exactly like deterministic output.
Any API failure falls back cleanly to the deterministic provider.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import time
from pathlib import PurePosixPath
from typing import Any

import httpx

from ..models import AgentContext, AgentResult
from .deterministic import DeterministicProvider

_SYSTEM = (
    "You are a disciplined senior software engineer operating inside a governed SDLC "
    "orchestrator. Return ONLY valid JSON with keys: "
    '{"notes": [string], "decisions": [{"key": string, "value": string}], '
    '"proposed_files": {path: content}}. Keep proposed_files empty unless explicitly '
    "required. Never include secrets or credentials. Never propose destructive SQL."
)


def _extract_json(raw: str) -> dict[str, Any]:
    cleaned = raw.strip()
    fence = re.search(r"```(?:json)?\s*([\s\S]*?)```", cleaned)
    if fence:
        cleaned = fence.group(1).strip()
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("no JSON object in LLM response")
    obj = json.loads(cleaned[start : end + 1])
    if not isinstance(obj, dict):
        raise ValueError("LLM response is not a JSON object")
    return obj


def _valid_proposal(path: str, content: str) -> bool:
    """Accept only safe, non-hidden files inside docs/ (code-enforced allowlist)."""
    if not isinstance(path, str) or not path.startswith("docs/") or "\\" in path or ":" in path:
        return False
    parts = PurePosixPath(path).parts
    if len(parts) < 2 or parts[0] != "docs":
        return False
    if ".." in parts or any(part.startswith(".") for part in parts[1:]):
        return False
    if not isinstance(content, str) or len(content) > 100_000:
        return False
    if path.endswith(".py"):
        try:
            ast.parse(content, filename=path)
        except SyntaxError:
            return False
    if path.endswith(".json"):
        try:
            json.loads(content)
        except ValueError:
            return False
    if re.search(r"\bAIza[0-9A-Za-z\-_]{20,}\b|\bgh[pousr]_[0-9A-Za-z]{20,}\b", content):
        return False
    if re.search(r"(?i)\b(DROP|TRUNCATE)\s+(TABLE|DATABASE)\b", content):
        return False
    return True


class LLMProvider:
    """Wraps DeterministicProvider with bounded, validated LLM reasoning."""

    def __init__(
        self,
        *,
        base_url: str | None = None,
        api_key: str | None = None,
        model: str | None = None,
        mode: str | None = None,
        timeout: float = 25.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.base_url = (base_url or os.environ.get("LLM_BASE_URL", "https://generativelanguage.googleapis.com/v1beta/openai/")).rstrip("/")
        self.api_key = api_key or os.environ.get("LLM_API_KEY", "")
        self.model = model or os.environ.get("LLM_MODEL", "gemini-flash-latest")
        self.mode = (mode or os.environ.get("LLM_MODE", "assist")).lower()
        self.timeout = timeout
        self.transport = transport
        self.base = DeterministicProvider()
        self.provider_name = f"llm-assist:{self.model}"

    def _call(self, ctx: AgentContext) -> tuple[dict[str, Any], dict[str, Any]]:
        user_prompt = json.dumps(
            {
                "scenario": ctx.scenario,
                "requirement": ctx.requirement,
                "role": ctx.role,
                "capability": ctx.capability,
                "attempt": ctx.attempt,
                "prior_error": ctx.prior_error,
                "upstream_files": sorted(ctx.upstream_files)[:25],
                "decisions": ctx.decisions[:10],
                "assumptions": ctx.assumptions,
                "instruction": (
                    "Provide concise engineering review notes and decisions for this stage. "
                    "Do not propose files unless they are documentation artifacts under docs/."
                ),
            },
            default=str,
        )
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": _SYSTEM},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": 0,
            "max_tokens": 1200,
        }
        started = time.monotonic()
        with httpx.Client(timeout=self.timeout, transport=self.transport) as client:
            resp = client.post(
                f"{self.base_url}/chat/completions",
                headers={"Authorization": f"Bearer {self.api_key}"},
                json=payload,
            )
            resp.raise_for_status()
            body = resp.json()
        text = body["choices"][0]["message"]["content"]
        parsed = _extract_json(text)
        usage = body.get("usage") or {}
        meta = {
            "provider": "openai-compatible",
            "base_url": self.base_url,
            "model": self.model,
            "mode": self.mode,
            "prompt_sha256": hashlib.sha256(user_prompt.encode()).hexdigest(),
            "response_sha256": hashlib.sha256(text.encode()).hexdigest(),
            "prompt_tokens": usage.get("prompt_tokens"),
            "completion_tokens": usage.get("completion_tokens"),
            "latency_seconds": round(time.monotonic() - started, 3),
            "validation": "accepted",
        }
        return parsed, meta

    def execute(self, ctx: AgentContext) -> AgentResult:
        result = self.base.execute(ctx)
        if not self.api_key or self.mode not in ("assist", "author"):
            result.metadata["llm"] = {"mode": self.mode, "validation": "skipped_no_key"}
            return result
        try:
            proposal, meta = self._call(ctx)
        except (httpx.HTTPError, ValueError, KeyError, IndexError) as exc:
            result.metadata["llm"] = {
                "provider": "openai-compatible",
                "model": self.model,
                "mode": self.mode,
                "validation": "fallback_deterministic",
                "error": type(exc).__name__,
            }
            result.findings.append(f"LLM unavailable; deterministic fallback applied ({type(exc).__name__})")
            return result

        notes = [str(n) for n in proposal.get("notes", [])[:8] if isinstance(n, str)]
        if notes:
            result.files["docs/llm_review.md"] = (
                f"# LLM Stage Review — {ctx.node_id} ({self.model})\n\n"
                + "\n".join(f"- {n}" for n in notes)
                + "\n"
            )
        for d in proposal.get("decisions", [])[:5]:
            if isinstance(d, dict) and "key" in d and "value" in d:
                result.decisions.append(
                    {"key": f"llm:{d['key']}", "value": str(d["value"])[:200], "id": f"dec_llm_{hashlib.sha256(str(d).encode()).hexdigest()[:8]}"}
                )
        if self.mode == "author":
            accepted = 0
            for path, content in (proposal.get("proposed_files") or {}).items():
                if _valid_proposal(path, content):
                    result.files[path] = content
                    accepted += 1
                else:
                    meta["validation"] = "partial_reject"
            meta["accepted_proposals"] = accepted
        result.metadata["llm"] = meta
        return result
