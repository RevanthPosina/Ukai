# Phase 3 plan: scorecard feedback loop (steerability)

Follows docs/PLAN.md Phase 3 ("return the scorecard to the agent after every query; correctness dominates, cost is a tiebreaker; A/B on held-out tasks; guard against reward hacking"). It is enriched with what Phase 2 and docs/history/RESEARCH.md taught us. Written 2026-11-18.

## Why this phase

- Phase 2: the cache saves database work (45% fewer rows at 10 attempts) but not LLM tokens. Steering the agent is the only lever on tokens and on wasteful SQL.
- Prior art: CIDR 2026 "Agent-First" (hints cut queries ~18%; "sleeper agent" side-channel feedback); cost of LLM SQL ([arXiv 2512.22364](https://arxiv.org/abs/2512.22364): missing filters, 3.4x spread in bytes scanned); the semantic-layer benchmark ([arXiv 2604.25149](https://www.emergentmind.com/papers/2604.25149)).

## Contract: the scorecard

Computed by the engine for every `run()`, stored in the query log's `scorecard` column, and returned to the agent inside the tool envelope (still marked untrusted data). Pure function of facts the engine already has. It never contains ground truth.

```
scorecard = {
  "served_from": "fresh" | "cache" | "dedup",
  "rows_scanned": int,            # actual (fresh) or 0 (reused)
  "est_rows": int | None,         # LIMIT-aware estimate (see below)
  "budget_used_pct": float,       # rows_scanned / session max_scan_rows, if set
  "result_rows": int, "truncated": bool,   # truncated = tool row cap hit
  "warnings": [code, ...],        # lint, see below; empty list if clean
  "cost_rank": "low" | "medium" | "high",  # rows_scanned vs table size
}
```

Lint warnings (deterministic, from the AST and the plan; each has a one-line fix hint):
- `full_scan_large_table`: no WHERE on a table above 1M rows when the question names a time range or a filter column. v1 is simply "no WHERE on a table above 1M rows".
- `cross_join`: a join with no join condition.
- `select_star`: `SELECT *` without a LIMIT on a large table.
- `truncated_result`: the row cap was hit, so don't infer totals from the visible rows. This is the reward-hacking guard from PLAN.md.
- `repeated_query`: same fp_exact already run in this session (the agent is re-asking itself).

Estimator fix (needed so cost numbers shown to agents are credible): cap `est_rows` by `LIMIT` when the plan has no blocking operator below the limit (no aggregate, sort, join or distinct). Target: estimator p90 error below 5x on the Phase 2 logs, from about 4,664x on the simulated workload.

## Agent side

- System prompt gains one rule: "Correctness matters most; among correct approaches prefer cheaper ones. Each tool result includes a scorecard; use its warnings." It is identical across conditions except that this line and the scorecard field are absent in the control.
- No correctness signal before submit; the agent is never told whether an answer is right.

## Experiment

- Conditions: **B** = cache on, no scorecard (the Phase 2 B). **S** = cache on + scorecard.
- Tuning: the prompt wording and the warning thresholds may be tuned on `dev` and `open` only.
- Final evaluation: on `heldout` (10 tasks) once, with no tuning after seeing it. Haiku, `--attempts 10`, 1 seed, 4 workers. Also report `open` for comparability with Phase 2.
- Metrics: attempt success %, rows scanned / attempt, queries / attempt, LLM input+output tokens / attempt, LLM $ / solved task, warning rate (per query), share of warned queries the agent fixes on its next query, estimator error median/p90.
- Reward-hacking check: compare success % between S and B with a two-proportion test. Any drop in success is reported as a loss even if cost falls.

**Done** (from PLAN.md): held-out table of tasks solved and rows scanned, S vs B, including a negative result if that's what happens. Recorded in docs/results.md with commands.

## Budget

| run | agent runs | expected $ (from Phase 2 actuals, ~$0.0011/run) |
|---|---|---|
| dev+open tuning, up to 3 rounds | up to 3 x 300 | up to ~$1.00 |
| held-out final, B and S | 200 | ~$0.25 |
| open, B and S | 200 | ~$0.25 |
| **total** | | **~$1.50 cap, well under the $5 rule** |

## Work breakdown

1. Lead (Opus): scorecard and lint contracts, plus acceptance tests (tests/test_scorecard.py, estimator LIMIT tests).
2. builder (sonnet): `engine/scorecard.py`, LIMIT-aware estimator, envelope change in agents/tools.py, condition S in the harness (`--condition B,S`), report metrics.
3. runner (haiku): test suite and free scripted dry run.
4. Lead: review cache/budget-adjacent diffs, then paid runs (tuning, then held-out once).
5. Gate report.

## Deferred to Phase 4 / 5 (noted so nothing is lost)

- Phase 4: derivation cache in the engine (the "project" rule only, as measured); cost-and-reuse eviction (Recycler-style). Multi-query shared scans are dropped: they need DuckDB executor changes. Recorded in DECISIONS.md when Phase 4 starts.
- Phase 5: pools with cross-pool queries, diff/merge, and BranchBench-style microbenchmarks. PLAN.md says Iceberg (pyiceberg, MinIO): that is new dependencies, so ask first.
