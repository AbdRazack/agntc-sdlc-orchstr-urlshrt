"""Agent provider protocol and shared context."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from ..models import AgentContext, AgentResult


@runtime_checkable
class AgentProvider(Protocol):
    """A role-based agent that proposes files and decisions.

    Implementations never write directly to the orchestrator ledger or bypass
    gates; they return an AgentResult that the engine validates and persists.
    """

    provider_name: str

    def execute(self, ctx: AgentContext) -> AgentResult: ...
