# URL Shortener v1 (legacy seed)

This is the intentionally flawed v1 codebase used by the **brownfield** scenario.
It works for basic create/redirect but has real defects that the agent must
discover via impact analysis and repair without breaking v1 clients:

- `links.slug` has **no UNIQUE constraint**; `create_link` uses check-then-insert → TOCTOU race.
- No click analytics or `/stats/{slug}`.
- No `/health`, `/metrics`, URL/alias validation, expiration, idempotency, or rate limiting.

Regression tests in `tests/test_v1.py` fail against v1 and pass after the enhancement.
