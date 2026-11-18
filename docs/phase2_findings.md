# Phase 2 findings (go/no-go)

Status 2026-11-18: **undecided, leaning no for redundancy on this task set.** One real run so far: local `ollama:gemma4`, 1 seed, 20 dev tasks (see docs/results.md). No Claude runs (no API key).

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

## First real evidence (2026-11-18, ollama:gemma4, 1 seed, dev split)
- Duplicate query % = 0 in both conditions; 1.2 queries per task; 18/20 solved. Criterion 1 (>= 20% duplicates) fails here.
- Main confound: the tasks are precise, single-answer questions with the schema handed over by a tool, so there is nothing to explore. The CIDR paper's "agentic speculation" arises in open-ended, multi-step analysis, not in Q&A.
- What this suggests: (a) add open-ended tasks ("find the driver of the March revenue change", "which locations look anomalous") before trusting a no-go; (b) concurrent agents on overlapping questions (the realistic multi-agent case) were not tested, since tasks ran one at a time with distinct questions; (c) one Claude Haiku run (~$0.96) would show whether a stronger agent explores more or less.

## Open-ended, concurrent evidence (2026-11-18, ollama:gemma4, 1 seed, open split, 4 workers)
- Added 10 goal-style tasks in three overlapping themes and ran 4 agents at once on one engine. Duplicate query % = 0 again; 1.35 queries per task; 9/10 solved. Criterion 1 fails on both task sets.
- Explanations (a) and (b) above are now tested for this agent and don't rescue the reuse thesis. Remaining open: (c) a stronger agent. Claude Haiku on the open split, 3 seeds x A,B, estimates $0.32 (`bench estimate --split open --model claude-haiku-5-5`).
- Status: leaning no-go for result reuse as the headline. Budgets (admission, wall-time kill) and pools remain untested as a value proposition, not disproven.

## Claude Haiku evidence (2026-11-18, open split, 3 seeds, 4 workers, $0.07)
- 10/10 solved, 0% duplicate and 0% shape-duplicate queries, 0 cache hits in B. Explanation (c), a stronger agent, is now tested and doesn't rescue the reuse thesis either.
- Conclusion on the evidence so far: on single-question analytical tasks (precise or goal-style, sequential or concurrent, weak or strong agent), agents don't repeat queries. Result reuse doesn't earn its place as the headline. Recommendation: no-go for reuse as the thesis. If continuing, re-scope around budgets/admission and pools, which need their own benchmark (runaway queries, cost caps, isolated writes).
