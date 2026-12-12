# Coding agent guide

## Invariants

- Keep original source text and assets immutable. Store narration edits separately and link them by stable identifiers.
- Domain, ingestion, editorial, narration, orchestration and packaging code must not import vendor SDKs.
- All model, speech and verification calls go through the provider-neutral protocols in `providers/contracts.py`.
- Never invoke a paid provider in tests or by default. A paid adapter requires both explicit configuration and a positive budget.
- Never commit publications, generated audio, local databases, credentials or the `workspace/` directory.
- Prefer a narrow, demonstrable vertical slice over an abstract generalized extraction framework.

## Quality gate

Run `ruff check .`, `ruff format --check .` and `pytest`. For web changes, also launch `audiobook serve` and exercise import, manuscript editing and audio playback against persisted state.

## Project shape

Python 3.12+, Pydantic v2, FastAPI/Jinja2, SQLite and FFmpeg. Avoid Docker, Redis, background infrastructure and a separate JavaScript build system.
