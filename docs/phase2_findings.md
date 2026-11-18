# Phase 2 findings (go/no-go)

Status 2026-11-17: **undecided. No real agent runs yet** (build-only by the user's choice; no API key on this machine).

What is ready: real data (taxi 9.55M rows, hits 1M rows), 30 tasks with ground truth (20 dev / 10 held-out), checker, Claude agent loop (claude-haiku-5-5, $5 hard cap), harness for conditions A and B, and a report with duplicate %, scan rows, cache hit rate, tokens and turns per solved task, and estimator error.

What the simulated dry run shows: the measurement pipeline works. It cannot show whether agents are redundant, because the script sets that number by design.

Questions the real run must answer (go if any of these holds with a margin above seed variance):
1. Redundancy: exact- or shape-duplicate query % in condition A logs for real agents (go if >= 20%).
2. Cost overrun: share of queries scanning > 10x the rows of the reference SQL for that task, and scan rows per solved task, A vs B.
3. Reuse value: B vs A scan rows per solved task with the same tasks solved (no accuracy loss).
If none holds, pivot per docs/PLAN.md (e.g. focus on budgets or pools instead of reuse).

To run (about $0.96 estimated, capped at $5):
`export ANTHROPIC_API_KEY=...` then
`uv run python -m ukaidb.bench run --agent claude --condition A,B --seeds 3 --split all --workers 4 --db data/real.duckdb --out data/runs --max-usd 5`
then `uv run python -m ukaidb.bench report --run data/runs/<run_id>`.
