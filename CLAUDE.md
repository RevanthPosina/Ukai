# Ukai

Product name Ukai (not a database: a runtime over DuckDB); Python package stays `ukaidb`.

Agent-aware control layer over an embedded columnar engine (DuckDB now; DataFusion later).
CLI `ukai`, package `ukaidb` (names only in `src/ukaidb/_name.py`). Branches are "pools".
Source of truth: `docs/PLAN.md` (phases, done criteria). Decisions: `docs/DECISIONS.md`.

## Commands
- `uv sync`: install (Python 3.11+)
- `uv run pytest`: tests (`uv run pytest tests/test_cache.py -q` for one file)
- `uv run ruff check . && uv run ruff format --check .`: lint
- `uv run ukai run "SELECT ..." --json`: CLI

## Layout
```
src/ukaidb/
  _name.py        names
  backend/        base.py (Backend protocol), duckdb.py
  engine/         api.py (AgentEngine), fingerprint.py, safety.py, cache.py, estimator.py,
                  budget.py, session.py, log.py, scorecard.py, pools.py, errors.py, types.py
  server/         cli.py, mcp.py (Phase 5)
  bench/          harness, commerce (Phase 10+), fixture_replay; legacy/ = earlier cost studies
  agents/         Claude agent loop (Phase 2)
tests/  docs/ (PLAN.md DECISIONS.md results.md; history/ = earlier plans)  data/ (gitignored)
```

## Rules
- Engine, agent and bench code use only `backend/base.py`, never duckdb directly.
- One cursor per session; interrupt must never touch another session.
- Every `run()` appends exactly one query-log row. Cache and idempotency rebuild from the log.
- Errors are `UkaiError(code, message, estimated, budget, hint)`; no raw tracebacks to agents.
- No new dependencies without asking. Never spend more than $5 of LLM API budget without asking.
- Never fabricate or hand-tune benchmark numbers. Record each result in `docs/results.md`
  with the exact command; label simulated vs real workloads.
- Don't edit the lead's acceptance tests without approval; if one looks wrong, say why.
- Small commits, one logical change each.

## Roles
- Lead (Opus): contracts, acceptance tests, review of cache/budget/concurrency diffs.
- `builder` (sonnet): implements specs until tests pass. `runner` (haiku): runs and reports.
- Subagent briefs are self-contained; replies under 15 lines, no file dumps.
