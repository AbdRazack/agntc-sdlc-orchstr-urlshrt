"""Vetted, parameterized capability packs used by deterministic agents.

Each pack returns real source files. The planner composes packs based on the
normalized requirement and human-approved assumptions; the optional LLM adapter
may propose refinements, but nothing is written without passing policy + gates.
"""

from . import docs, features, service, tests

__all__ = ["docs", "features", "service", "tests"]
