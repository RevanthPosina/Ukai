# Results

Every number here has the command that produced it. Label: SIMULATED or REAL.

> **Path note (2026-12-13):** the earlier study modules moved from `ukaidb.bench.<name>` to `ukaidb.bench.legacy.<name>` (replay, engine_replay, stash_replay, subplans, provenance_scale, layout, overhead, branchbench), and old plans and transcripts moved to `docs/history/`. Commands below were updated to the new paths; no result was re-run or changed. `python -m ukaidb.bench <subcommand>` commands are unchanged.

## Phase 1 (2026-11-17): correctness, not performance

Machine: Apple Silicon Mac laptop, DuckDB 2.0.0, Python 3.12. Data: SIMULATED (`ukaidb.bench.synthetic`).
These are single runs that check behaviour. They are not benchmarks; Phase 2 runs the real workload.

| Check | Command | Result |
| --- | --- | --- |
| Test suite | `uv run pytest -o addopts=""` | 85 passed in 13.93 s; 5 more consecutive runs all green |
| Lint | `uv run ruff check . && uv run ruff format --check .` | clean, 39 files |
| Fresh execution | `ukai run "SELECT city, count(*) AS n FROM trips GROUP BY city ORDER BY city" --json` on `ukai init --synthetic 50000` | executed, est 50000 / actual 50000 scan rows, 15.1 ms |
| Cache hit, new process (cache rebuilt from log) | same command again | cache_hit, 3.0 ms |
| Wall-time kill | `ukai run "SELECT count(*) FROM big a, big b WHERE (a.x+b.x) % 1000003 = -1" --max-wall-ms 500 --json` | exit 2, killed_wall_time at 514 ms; process total 0.86 s; estimate 2,000,000 scan rows for a 1e12-pair join |

Observation: the scan-row estimator is blind to join blow-up (2M estimated rows for 1e12 comparisons). For now the wall-time watchdog is the only defence against this; the estimator needs work in Phase 4.

## Phase 2 harness dry run (2026-11-17): SIMULATED, not evidence

Command: `uv run python -m ukaidb.bench run --agent scripted --condition A,B --seeds 3 --split all --workers 4 --db data/real.duckdb --out data/runs`, then `uv run python -m ukaidb.bench report --run data/runs/20261117-234804-1147`.
Data: REAL (NYC taxi 2024-01..03, 9,554,778 rows; ClickBench hits_0, 1,000,000 rows). Agent: SIMULATED (seeded script that runs the reference SQL plus scripted probes). Wall time 5.5 s.

| metric | A (no reuse) | B (cache + dedup) |
|---|---|---|
| tasks solved | 30 (0) | 30 (0) |
| scan rows (total) | 286,558,229 (42,471,013) | 215,227,260 (4,915,137) |
| scan rows / task | 9,551,941 (1,415,700) | 7,174,242 (163,838) |
| queries / task | 4.111 (0.051) | 4.111 (0.051) |
| duplicate query % | 56.218 (0.298) | 56.218 (0.298) |
| shape-duplicate % | 56.218 (0.298) | 56.218 (0.298) |
| cache hit rate | 0 (0) | 0.562 (0.003) |
| wall time (s) | 0.845 (0.032) | 0.793 (0.232) |
| estimator error median | 2.783 (2.428) | 0.782 (0.006) |
| estimator error p90 | 4,664 (0) | 485.748 (97.205) |

Mean (stdev) over 3 seeds. How to read it:
- The script sets the duplicate rate and the 25% scan reduction by design (it repeats schema probes per task). This proves the harness and the cache work end to end; it says nothing about real agents.
- 30/30 solved only shows that checker and ground truth agree with the reference SQL.
- Real finding about the estimator: p90 error of 4,664x. The scan-node estimate ignores LIMIT early termination (`SELECT * ... LIMIT 5` estimates the full table). A and B estimator rows differ because B executes fewer, mostly non-probe, queries. Fix in Phase 4 (LIMIT-aware estimate, Parquet stats).
- Wall time differences are noise at this scale.

Cost estimate for the real run: `uv run python -m ukaidb.bench estimate --agent claude --seeds 3 --conditions A,B --split all` gives `claude-haiku-5-5 ($0.1/$0.5): 7,488,000 in + 432,000 out tokens = $0.96` (assumes 8 turns/run, no prompt caching).

## Phase 2 first real run (2026-11-18): REAL agent, local open-weight model

Command: `uv run python -m ukaidb.bench run --agent ollama --model gemma4 --condition A,B --seeds 1 --split dev --workers 1 --db data/real.duckdb --out data/runs` (run dir `data/runs/20261117-235849-7f7a`, 25 min 23 s total, $0).
Agent: REAL, `ollama:gemma4` at temperature 0, 1 worker, 1 seed (no variance estimate). Data: REAL. Same prompt, tools, row cap and turn limit as the Claude agent.

| metric | A (no reuse) | B (cache + dedup) |
|---|---|---|
| tasks solved | 18 / 20 | 18 / 20 |
| scan rows / task | 5,222,633 | 5,172,647 |
| queries / task | 1.2 | 1.15 |
| duplicate query % | 0 | 0 |
| shape-duplicate % | 0 | 0 |
| cache hit rate | 0 | 0 |
| LLM input tokens / solved | 6,553 | 6,329 |
| LLM output tokens / solved | 1,010 | 985 |
| LLM turns / solved | 3.56 | 3.5 |
| wall time (s) | 780 | 741 |
| estimator error median / p90 | 0.789 / 9.18 | 0.783 / 9.18 |

Failures (both conditions): T24 submitted a stringified list `"['07', 43652]"` (format error, right numbers); T26 counted the first day as an increase, which the question rules out (logic error).

Reading:
- Redundancy was NOT observed. The agent one-shots almost every task: about 1.2 queries per task, the schema comes from the get_schema tool, and it doesn't explore. Our 30 questions name exact columns, filters and rounding, so they invite one-shot SQL. That is a property of the task set as much as of the agent.
- B vs A: no reuse happened, so B saved nothing. The 1% scan difference is T27 using one fewer query.
- Wall time is dominated by the LLM (~37 s per task); DuckDB time is negligible.

## Phase 2 open-ended run (2026-11-18): REAL agent, local open-weight model, concurrent

Command: `uv run python -m ukaidb.bench run --agent ollama --model gemma4 --condition A,B --seeds 1 --split open --workers 4 --db data/real.duckdb --out data/runs` (run dir `data/runs/20261118-094808-8fd8`, 11 min 17 s total, $0).
Agent: REAL, `ollama:gemma4`, temperature 0, 4 concurrent agents sharing one engine per condition, 1 seed. Tasks: the 10 `open` tasks (O01-O10): goal-style questions in three overlapping themes, graded on one key fact. Data: REAL.

| metric | A (no reuse) | B (cache + dedup) |
|---|---|---|
| tasks solved | 9 / 10 | 9 / 10 |
| scan rows / task | 6,193,270 | 6,193,270 |
| queries / task | 1.3 | 1.4 |
| duplicate query % | 0 | 0 |
| shape-duplicate % | 7.7 | 7.1 |
| cache hit rate | 0 | 0 |
| LLM input tokens / solved | 7,340 | 8,018 |
| LLM turns / solved | 3.67 | 3.78 |
| wall time (s) | 366 | 311 |
| estimator error median / p90 | 0.365 / 1.50 | 0.365 / 1.50 |

Failure (both conditions): O04 submitted the fraction 0.0121 instead of the percentage 1.21 (unit error, right number).

Reading:
- Still no redundancy. 9 of 10 tasks took one query; only O01 (the "what drove March" task) took 3-4, and those were refinements, not repeats. Concurrent agents on overlapping themes issued no identical queries, so the cache had nothing to serve.
- Wall-time difference is Ollama queueing noise (it serializes requests), not reuse.

## Phase 2 open-ended run (2026-11-18): REAL agent, Claude Haiku, concurrent

Command: `uv run python -m ukaidb.bench run --agent claude --model claude-haiku-5-5 --condition A,B --seeds 3 --split open --workers 4 --db data/real.duckdb --out data/runs --max-usd 1` (run dir `data/runs/20261118-102057-f2d8`, 1 min 26 s total). LLM spend: $0.0678 (estimate was $0.32).
Agent: REAL, `claude-haiku-5-5`, 4 concurrent agents per engine, 3 seeds. Tasks: the 10 `open` tasks. Data: REAL. Values are mean (stdev) across seeds.

| metric | A (no reuse) | B (cache + dedup) |
|---|---|---|
| tasks solved | 10 / 10 (0) | 10 / 10 (0) |
| scan rows / task | 6,800,826 (277,984) | 6,183,698 (287,084) |
| queries / task | 1.43 (0.06) | 1.30 (0.10) |
| duplicate query % | 0 | 0 |
| shape-duplicate % | 0 | 0 |
| cache hit rate | 0 | 0 |
| LLM input tokens / solved | 9,365 | 9,033 |
| LLM output tokens / solved | 429 | 410 |
| LLM turns / solved | 3.2 | 3.13 |
| LLM cost USD per seed | 0.012 | 0.011 |
| wall time (s) | 14.9 (1.5) | 13.2 (2.0) |
| estimator error median / p90 | 0.23 / 0.85 | 0.08 / 0.85 |

Reading:
- Still no redundancy: 0 identical and 0 shape-identical queries across 6 runs, 0 cache hits. B's 9% fewer scan rows comes from B's agents happening to issue fewer queries (1.30 vs 1.43), not from reuse.
- Haiku is more accurate than gemma4 (10/10 vs 9/10) and about 25x faster, and it explores no more: about 1.4 queries per task.

## Phase 2 parallel-attempts run (2026-11-18): REAL agent, Claude Haiku, 10 attempts per task

Setup follows the CIDR 2026 "Agent-First" paper: many independent attempts per question, redundancy measured on plan sub-plans as well as whole queries.

Command: `uv run python -m ukaidb.bench run --agent claude --model claude-haiku-5-5 --condition A,B --seeds 1 --attempts 10 --split open --workers 4 --db data/real.duckdb --out data/runs --max-usd 1`, then `uv run python -m ukaidb.bench subplans --run data/runs/20261118-104314-69bb --db data/real.duckdb` (run dir `data/runs/20261118-104314-69bb`). LLM spend: $0.2198. 1 seed, so no variance estimate. Agent REAL (`claude-haiku-5-5`, default temperature), data REAL, 4 concurrent agents per engine, 10 open tasks x 10 attempts = 100 agent runs per condition.

| metric | A (no reuse) | B (cache + dedup) |
|---|---|---|
| attempt success % | 100 | 100 |
| scan rows (total) | 679,714,495 | 374,265,825 |
| queries / attempt | 1.32 | 1.27 |
| duplicate query % | 56.3 | 51.2 |
| shape-duplicate % | 60.9 | 54.3 |
| cache hit rate | 0 | 0.512 |
| LLM input tokens / solved task (all 10 attempts) | 91,074 | 88,708 |
| LLM cost USD | 0.112 | 0.108 |
| wall time (s) | 100.5 | 95.6 |
| sub-plan duplicate % | 66.1 | 60.9 |
| leaf (scan) sub-plan duplicate % | 82.1 | 78.7 |
| size>=2 sub-plan duplicate % | 63.2 | 57.6 |
| cross-attempt shared % (task, sub-plan) pairs | 33.8 | 28.6 |
| cross-task shared % of distinct sub-plans | 0.7 | 0.6 |

Reading:
- Redundancy appears once there are parallel attempts: over half the queries repeat exactly. B served 51% of queries from cache and scanned 45% fewer rows, with no loss of accuracy (100% vs 100%).
- The reuse is almost entirely across attempts at the same question (34% of a task's sub-plans recur in another attempt), not across different questions (under 1%).
- LLM tokens, cost and wall time barely move: the cache saves database work, not agent work. DuckDB time is small at this data size, so the 45% saving matters where scans are expensive (large or cloud-billed data).
- Baseline for comparison: the 1-attempt Haiku run (`data/runs/20261118-102057-f2d8`) had 2.3% sub-plan duplicates and 0% exact duplicates.
- An earlier 10-attempt run (`data/runs/20261118-104017-5487`, $0.2094, 8 workers) lost 18 B attempts to API rate limits (429) before retries were added. It is not used; its reuse figures were similar (48% duplicates, 48% B hit rate).

## Derivation-cache replay study (2026-11-18): offline, no LLM calls

Command: `uv run python -m ukaidb.bench replay --run data/runs/20261118-104314-69bb --condition A,B` (replays the real 10-attempt Haiku logs; $0).
Rule (bench/legacy/replay.py): Q is answered from an earlier cached C when both have the same FROM/WHERE/GROUP BY/HAVING (canonicalized, positional refs resolved, date-part synonyms normalized) and Q's columns are a subset of C's (renames allowed), with a compatible ORDER BY/LIMIT (Q's LIMIT <= C's on the same order). The derived result is computed from C's stored Arrow result and verified against Q's real result.

| replayed stream | queries | exact hits | derived hits (ok / tie / wrong) | miss | rows saved by exact | extra rows saved by derived | total rows |
|---|---|---|---|---|---|---|---|
| A (all queries, no cache) | 128 | 56.2% | 10.2% (13 / 0 / 0) | 33.6% | 359,241,025 (52.9%) | 62,685,858 (9.2%) | 679,714,495 |
| B (only the engine's cache misses) | 62 | 0% | 11.3% (7 / 0 / 0) | 88.7% | 0 | 34,325,298 (9.2%) | 374,265,825 |

Reading:
- Derivation adds about 10 points of hit rate on top of exact caching and saves another 9% of scanned rows. 0 wrong answers out of 20 derivations, every one checked against the real result.
- Typical wins: LIMIT 5 from a cached LIMIT 10 on the same order; renamed output columns; `hour(x)` vs `extract(hour FROM x)`; column subsets.
- Top remaining miss reasons (A): no related earlier query (14), same query except GROUP BY (9), same except WHERE (8), same core but Q needs columns C lacks (7). Roll-up re-aggregation and filter subsumption are the next rules worth measuring; they carry more correctness risk.
- 1 seed, one model, 10 tasks.

## Riskier derivation rules: filter and roll-up (2026-11-18): offline replay, no LLM calls

Command: `uv run python -m ukaidb.bench replay --run data/runs/20261118-104314-69bb --condition A,B`.
Rules added to bench/legacy/replay.py, verified per rule against the real results (rel tol 1e-9 for project/filter, 1e-6 for re-aggregated values):
- filter: Q's WHERE = C's WHERE plus extra conjuncts that touch only C's output columns (group keys if C is aggregated).
- rollup: Q groups by a subset of C's keys; count/sum/min/max re-aggregate, avg = sum/count(x); count(DISTINCT), median and expressions over aggregates are not derivable.
- filter+rollup: both.

| stream | project (from earlier study) | filter | rollup | filter+rollup | wrong |
|---|---|---|---|---|---|
| A (128 queries) | 13 (10.2%) | 0 | 0 | 0 | 0 |
| B (62 engine misses) | 7 (11.3%) | 0 | 0 | 0 | 0 |

Reading:
- On this workload, filter and roll-up add nothing. Queries differing only in GROUP BY group by unrelated things (month vs hour vs payment type), so there is nothing to roll up.
- The commonest filter near-miss: a monthly summary with `WHERE pickup_at >= '2024-01-01' AND pickup_at < '2024-05-01'`, asked after the same summary without WHERE. It is derivable in principle, because the bounds align with the date_trunc('month') groups, but that needs range-alignment reasoning. The conservative rule rejects it, correctly.
- Other blockers: count(DISTINCT ...), median, and ratios like 100*sum(..)/count(*) are not rebuildable from partial results.
- 1 seed, one model, 10 tasks: a different workload (dashboards, drill-downs) could favour roll-up.

## Phase 3 tuning run (2026-11-18): REAL agent, Claude Haiku, open split, B vs S

Command: `uv run python -m ukaidb.bench run --agent claude --model claude-haiku-5-5 --condition B,S --seeds 1 --attempts 10 --split open --workers 4 --db data/real.duckdb --out data/runs --max-usd 1` (run dir `data/runs/20261118-113332-ad61`). LLM spend: $0.2238. B = cache only; S = cache + scorecard shown to the agent + one prompt line. 1 seed.

| metric | B | S |
|---|---|---|
| attempt success % | 100 | 100 |
| scan rows / attempt | 4,120,240 | 4,891,642 |
| queries / attempt | 1.33 | 1.17 |
| duplicate query % | 52.7 | 44.4 |
| cache hit rate | 0.527 | 0.444 |
| LLM input tokens / solved task (10 attempts) | 92,031 | 90,629 |
| LLM output tokens / solved task | 4,289 | 3,936 |
| LLM cost USD | 0.113 | 0.110 |
| queries with any warning % | 0.76 | 0.86 |
| estimator error median / p90 | 0.47 / 0.90 | 0.67 / 0.93 |

Reading:
- Lint warnings almost never fire (under 1% of queries): Haiku already writes filtered, aggregated SQL. The scorecard has little to say on this workload.
- S issued 12% fewer queries per attempt, with -1.5% input and -8% output tokens. With fewer queries there were fewer repeats, so the cache hit rate fell and scan rows rose 19%. Single seed: treat these as noise-level until held out.
- No tuning target, so tuning stops here (0 further rounds). Held-out is run once next.
- Estimator: with LIMIT-aware estimates the real-workload p90 error is 0.9 (target was < 5x).

## Phase 3 held-out evaluation (2026-11-18): REAL agent, Claude Haiku, B vs S, run once

Command: `uv run python -m ukaidb.bench run --agent claude --model claude-haiku-5-5 --condition B,S --seeds 1 --attempts 10 --split heldout --workers 4 --db data/real.duckdb --out data/runs --max-usd 1` (run dir `data/runs/20261118-113731-8469`). LLM spend: $0.2092. Held-out tasks T21-T30 were never used for tuning. 1 seed, 100 attempts per condition.

| metric | B (cache) | S (cache + scorecard) |
|---|---|---|
| tasks solved (any attempt) | 10 / 10 | 10 / 10 |
| attempt success % | 94 | 95 (two-proportion z = 0.31, p = 0.76) |
| scan rows / attempt | 3,477,371 | 4,973,995 |
| queries / attempt | 1.10 | 1.21 |
| cache hit rate | 0.645 | 0.563 |
| LLM input tokens / solved task (10 attempts) | 84,409 | 87,390 |
| LLM output tokens / solved task | 3,762 | 3,727 |
| LLM cost USD | 0.103 | 0.106 |
| queries with any warning % | 11.8 | 11.8 |
| estimator error median / p90 | 0.78 / 1.88 | 0.78 / 0.93 |

Reading (negative result):
- The scorecard did not help. Accuracy is unchanged (95 vs 94, not significant). S issued 10% more queries, used 3.5% more input tokens, and scanned 43% more rows, because fewer repeats meant fewer cache hits.
- Every warning was a false positive. All 27 were `cross_join`, on T28 (CTEs with scalar subqueries) and T30 (several COUNT(DISTINCT) in one SELECT). DuckDB combines those single-row aggregates with a CROSS_PRODUCT operator, so the lint fired on correct, cheap SQL. S agents "fixed" warned queries 100% of the time, i.e. they reworked correct SQL because of a bad warning. That likely explains part of S's extra queries.
- The held-out result stands as measured. The lint fix was found on held-out data, so re-running held-out after it would be tuning on the test set.

### cross_join lint fix check (2026-11-18, offline, $0)
After gating `cross_join` on both CROSS_PRODUCT inputs being estimated above 1 row: of the 21 distinct held-out queries that triggered it (27 log rows), 0 still trigger it; a 10,000 x 10,000 comma join still does. Checked by re-explaining the logged SQL from `data/runs/20261118-113731-8469` against data/real.duckdb. The held-out B vs S result above is not re-run.

## Phase 4 engine-replay: derivation cache in the real engine (2026-11-18, offline, $0, REAL logged workload)

Command: `uv run python -m ukaidb.bench engine-replay --run data/runs/20261118-104314-69bb --condition A --db data/real.duckdb --derive both`. Replays condition A's logged SQL (128 successful rows, 1 seed, ts order, one session per agent) through a fresh AgentEngine on a temp copy of the db, cache on. Every derived result was compared with a fresh execution of its SQL (floats rel 1e-9; order-insensitive unless ORDER BY).

| metric | derive off | derive on |
|---|---|---|
| executed / cache_hit / derived / deduped / error | 56 / 72 / 0 / 0 / 0 | 43 / 72 / 13 / 0 / 0 |
| reuse rate | 56.2% | 66.4% |
| scan rows (actual) | 320,473,470 | 257,787,612 |
| derived ok / tie / wrong | n/a | 13 / 0 / 0 |

Scan rows are summed over executed queries only; derived queries scan nothing. Single seed, small sample: treat as a smoke measurement, not an efficiency claim.

## Phase 4b: sorted layout (2026-11-18, offline, $0, REAL logged SQL)

Command: `uv run python -m ukaidb.bench.legacy.layout --runs data/runs/20261118-104314-69bb data/runs/20261117-235849-7f7a data/runs/20261118-094808-8fd8 data/runs/20261118-102057-f2d8 --repeats 5`. Builds data/layout_sorted.duckdb (taxi ordered by pickup_at, hits by eventtime) and times all 110 distinct successful SQL statements from those runs' condition-A logs on both databases (median of 5 after a warm-up).

| query group | n | original total | sorted total | change | median per-query ratio |
|---|---|---|---|---|---|
| all | 110 | 2,885 ms | 2,865 ms | -0.7% | 0.99 |
| taxi with a pickup_at filter | 60 | 1,970 ms | 1,919 ms | -2.6% | 0.98 |
| other | 50 | 915 ms | 946 ms | +3.4% | 1.00 |

Reading: no meaningful gain. The source table is already nearly time-ordered (corr(rowid, epoch(pickup_at)) = 0.956), because it was loaded one month file at a time, so DuckDB's zonemaps already prune time filters. Dropped as a Phase 4 technique, with that reason. It could matter for data that arrives out of order.

## Phase 4 live check: condition D (derivation cache) with real agents (2026-11-18)

Command: `uv run python -m ukaidb.bench run --agent claude --model claude-haiku-5-5 --condition B,D --seeds 1 --attempts 10 --split open --workers 4 --db data/real.duckdb --out data/runs --max-usd 1` (run dir `data/runs/20261118-115939-f20d`). LLM spend: $0.2240. B = cache only; D = cache + derivation. 1 seed, 100 attempts per condition. Agent REAL, data REAL.

| metric | B | D |
|---|---|---|
| attempt success % | 100 | 100 |
| queries / attempt | 1.34 | 1.35 |
| reuse rate (cache hits + derived) | 51.9% | 60.6% |
| derived rate | 0 | 8.3% |
| scan rows (total) | 340,317,872 | 325,160,715 |
| LLM input tokens / solved task | 91,171 | 91,719 |
| LLM cost USD | 0.112 | 0.112 |
| wall time (s) | 112.8 | 107.5 |

Correctness: all 11 derived results in D's log were re-executed fresh against data/real.duckdb (ad-hoc check, same rules as engine-replay: names must match, floats rel 1e-9, order-insensitive without ORDER BY). 11 match, 0 mismatch.

Reading:
- Live agents confirm the replay: derivation answers about 8% of queries on top of exact caching (replay predicted about 10%), with no wrong answers and no change in accuracy.
- The scan saving here is small (-4.5%) and within run-to-run noise: two B runs of the same setup scanned 412M and 340M rows. The derived queries were mostly cheap re-asks (smaller LIMIT, renamed columns).
- LLM tokens and cost are unchanged, as expected: derivation saves database work only.

## Phase 5: pinned pools on DuckLake, microbenchmark (2026-11-18)

Command: `uv run python -m ukaidb.bench.legacy.branchbench --root data/lake_bench --source data/real.duckdb`. Data REAL (taxi, 9,554,778 rows), timings REAL wall-clock medians on one laptop through the AgentEngine API (cache disabled). Read query: `SELECT pu_location_id, count(*), sum(total_amount) FROM taxi GROUP BY 1`. Each nesting level deletes 1,000 rows and appends 1,000. Each live pool has a 1,000-row delete and a 1,000-row append.

| measurement | result | note |
|---|---|---|
| load taxi into DuckLake | 609.7 ms | 9,554,778 rows |
| create_pool (root, metadata-only) | 57.0 ms | median of 20 |
| discard_pool | 40.4 ms | median of 20 |
| parquet bytes before / after 10 create_pool | 194,245,293 / 194,245,293 | files 1 -> 1 |
| read: main | 28.3 ms | median of 5 |
| read: nested depth 1 | 47.9 ms | median of 5 |
| read: nested depth 2 | 63.8 ms | median of 5 |
| read: nested depth 4 | 112.8 ms | median of 5 |
| read: nested depth 8 | 303.9 ms | median of 5 |
| read: main with 1 / 10 / 100 live pools | 28.7 / 29.6 / 27.9 ms | median of 5 |
| read: pool #1 with 1 / 10 / 100 live pools | 49.0 / 47.3 / 48.3 ms | median of 5 |
| pool_delete of 1,000 rows | 58.1 ms | median of 5 |
| pool_update of 1,000 rows | 145.3 ms | median of 5 |
| pool_append of 1,000 rows | 93.9 ms | median of 5 |
| merge_pool (delete 1,000 + append 1,000) | 186.3 ms | median of 3 |

Reading:
- create_pool adds no Parquet files (bytes and file count unchanged): it writes registry rows and views only.
- Read cost grows with nesting depth (each level adds one more pinned source and anti-join) and is flat in the number of live pools.
- Only one run was made; the first read of each query is a discarded warm-up. No numbers were tuned.

## Phase 5 live MCP session (2026-11-18): REAL model, real data

Command: `uv run python -m ukaidb.agents.mcp_demo --lake data/lake` (claude-haiku-5-5 as an MCP client of `ukai mcp --lake data/lake` over stdio; data/lake built with `ukai lake init --root data/lake --from data/real.duckdb`). The task needs all 9 tools: schema, estimate, query, create a pool, delete negative-fare trips in it, compare main vs the pool, diff, create and discard a scratch pool, merge.

| attempt | turns | $ | tools used | outcome | transcript |
|---|---|---|---|---|---|
| 1 | 11 | 0.0105 | 8 of 9 (no merge_pool) | Agent discarded the cleanup pool instead of the scratch pool, so there was nothing to merge; it reported its own mistake. Main stayed unchanged (115,895 negative trips), so pool isolation contained the error. | docs/history/mcp_session_attempt1.md |
| 2 | 12 | 0.0112 | 9 of 9 | Cleanup merged: main went from 115,895 negative-fare trips to 0; diff showed 115,895 removed, 0 added. | docs/history/mcp_session_9tools.md |

Both attempts are reported; attempt 2 was a plain re-run with no prompt changes.

## Phase 6 headline: A vs B vs D, 3 seeds (2026-11-18): REAL agent, REAL data

Commands (run back to back):
- `uv run python -m ukaidb.bench run --agent claude --model claude-haiku-5-5 --condition A,B,D --seeds 3 --attempts 10 --split open --workers 4 --db data/real.duckdb --out data/runs --max-usd 1.25` (run dir `data/runs/20261118-124041-92b5`, LLM spend $1.0214)
- the same with `--split heldout` (run dir `data/runs/20261118-125630-2ca6`, LLM spend $0.9358)

A = AgentEngine with no reuse; B = exact-result cache + single-flight; D = B + derivation. Claude Haiku, 10 independent attempts per task, 4 concurrent agents per engine, 3 seeds. Values are mean (stdev across seeds); 100 attempts per condition per seed.

| split | metric | A | B | D |
|---|---|---|---|---|
| open | attempt success % | 100 (0) | 100 (0) | 100 (0) |
| open | scan rows / attempt | 6,745,748 (105,192) | 3,963,566 (227,139) | 2,917,752 (406,054) |
| open | reuse rate (hits + derived) | 0 | 50.7% (0.6) | 60.4% (1.3) |
| open | derived rate | 0 | 0 | 7.3% (1.7) |
| open | LLM $ per seed | 0.111 (0.002) | 0.115 (0.003) | 0.114 (0.001) |
| heldout | attempt success % | 94.7 (1.2) | 96.3 (2.1) | 95.7 (1.2) |
| heldout | scan rows / attempt | 7,359,097 (133,938) | 4,296,505 (430,782) | 3,154,919 (765,490) |
| heldout | reuse rate (hits + derived) | 0 | 62.5% (3.2) | 70.0% (4.9) |
| heldout | derived rate | 0 | 0 | 7.4% (3.5) |
| heldout | LLM $ per seed | 0.104 (0.001) | 0.105 (0.001) | 0.104 (0.001) |

Scan rows vs A: open B -41.2%, D -56.7%; heldout B -41.6%, D -57.1%.
Duplicate query % (agent behaviour, all conditions): 51-55% open, 63-65% heldout.

Correctness of derivation: all 54 derived results across the 6 D seed-runs were re-executed fresh against data/real.duckdb (names must match, floats rel 1e-9, order-insensitive without ORDER BY): 54 match, 0 mismatch.

Reading:
- With parallel attempts, reuse removes about 41% of scanned rows, and derivation brings that to about 57%, consistently across both splits and 3 seeds. Accuracy is unchanged within seed noise.
- D's extra saving over B (about 26% fewer rows) is larger than its 7% derived rate suggests: derived results are cached under their own keys and serve later exact hits too. The stdev is wide (D ±0.4-0.8M rows per attempt), so treat the D-vs-B gap as roughly 1.3x, not a precise figure.
- LLM tokens, turns and $ are flat across A/B/D: reuse saves database work, not agent work.
- Scope: one model, 20 tasks, 10-attempt fan-out. With 1 attempt per task (Phase 2) duplicates were 0% and reuse saved nothing.

## Phase 6 engine overhead vs plain DuckDB (2026-11-18, offline, $0, idle machine)

Command: `uv run python -m ukaidb.bench.legacy.overhead --runs data/runs/20261118-124041-92b5 data/runs/20261118-125630-2ca6 --db data/real.duckdb --repeats 5`. Each of the 228 distinct agent SQL statements from the A logs is run through raw DuckDB and through AgentEngine with reuse off (safety check, fingerprint, explain, admission, profiling, logging).

| phase | queries | raw total | engine total | added per query: median / p90 / max | relative |
|---|---|---|---|---|---|
| cold (fresh connection) | 228 | 6,312 ms | 10,121 ms | 16.3 / 20.4 / 51.2 ms | +60.3% |
| warm (median of 5) | 228 | 5,552 ms | 7,260 ms | 7.5 / 9.5 / 10.7 ms | +30.8% |

Reading: the engine adds about 7.5 ms per query warm. That is large relative to these fast DuckDB queries (about 24 ms each), and small next to agent time (each condition's 100 attempts took about 100 s with 4 workers, i.e. about 4 s per attempt; see the headline table's wall time). So "vs plain DuckDB" = condition A's numbers plus this overhead. An earlier measurement taken while paid runs were active (warm +7.3 ms median) agrees.

## Phase 6 demo check (2026-11-18): REAL agents, ~$0.01

`uv run ukai demo --lake data/lake --pace 0 --max-usd 0.10`, run twice with live Haiku agents in act 1:
- Question O02, 4 agents: the agents wrote 4 different queries (date_trunc vs strftime, different filters), so there was 0 reuse ($0.0043).
- Question O10, 6 agents: 2 executed, 2 cache_hit, 2 derived, all 6 answers correct ($0.0057).

The demo's act 1 now uses O10 with 6 agents because its SQL converges and the reuse is visible. The on-screen tally always shows the actual counts. This is an illustration, not a measurement; the headline numbers above are the measurement.

## Phase 7 provenance graph (2026-11-18)

### Scale (offline, $0)
Command: `uv run python -m ukaidb.bench.legacy.provenance_scale --runs data/runs/20261118-124041-92b5 data/runs/20261118-125630-2ca6`. One graph per condition/seed log (18 logs, 2,214 query rows in all, 110-139 rows per log), built from the query log alone, since these runs predate the event log. Worst case across the 18 logs: graph build 0.3-0.4 ms median, lineage 0.0023 ms median (p99 0.013 ms), impact-style traversal 0.047 ms median (p99 0.072 ms). These graphs are small (about 130 queries each); larger logs were not measured.

### Live MCP sessions with explain_result (REAL model, about $0.01 each)
Command: `uv run python -m ukaidb.agents.mcp_demo --lake data/lake` (the task now has a 10th step: explain the step-3 result after the merge).

| run | lake state | tools | outcome | transcript |
|---|---|---|---|---|
| 1 ($0.0093) | already cleaned by the earlier 9-tool session | 10 of 10 | Delete and merge changed 0 rows; explain_result correctly reported the step-3 result still current (why_invalidated empty). | docs/history/mcp_session_clean_lake.md |
| 2 ($0.0097) | rebuilt fresh with `ukai lake init --force` | 10 of 10 | Main went from 115,895 negative trips to 0; explain_result reported the step-3 result stale, invalidated by the merge event, with lineage back to the original load event. | docs/history/mcp_session.md |

## Phase 8D stash replay: per-shape stashed estimates vs the planner (2026-11-20, offline, $0, REAL logged workload)

Command: `uv run python -m ukaidb.bench stash-replay --runs data/runs/20261118-124041-92b5 data/runs/20261118-125630-2ca6 --condition A,B,D` (the 3-seed Phase 6 headline logs, open + held-out; 18 seed streams). Adapted from PG19 `pg_stash_advice`. For each executed row in ts order, the stash estimate is the median actual_scan_rows of at least 3 earlier executed rows with the same fp_shape and snapshot ids. Error = |est - actual| / max(actual, 1). Caps are hypothetical: the headline runs had no scan budget.

| | rows | p50 error | p90 error |
|---|---|---|---|
| planner, all 1,288 executed rows | 1,288 | 0.710 | 1.552 |
| planner, rows the stash covers | 266 | 0.323 | 1.884 |
| stash, rows it covers | 266 | 0.000 | 0.000 |
| covered rows whose exact SQL had not run before: planner | 4 | 0.000 | 0.800 |
| the same 4 rows: stash | 4 | 0.000 | 0.310 |

- All 266 covered rows are in condition A (no cache), and 262 of them repeat SQL that had already executed. With the cache on (B and D), those are cache hits and never reach admission, so coverage is 0 in B and in D.
- With max(planner, stash) at admission, the new rejections were all of queries whose actual scan exceeded the cap: 3 at 1M, 57 at 5M, 2 at 10M rows. 0 queries that fit were rejected. These counts include A's exact repeats.
- **Decision: do not ship.** The rule fixed in the plan (stash p90 at most half the planner's, and 0 wrong rejections) passes literally at 0.000 vs 1.884. That pass is an artefact of exact repeats in a condition with no cache. I refined the rule after seeing this first run: the verdict now uses only covered rows whose exact SQL had not run before, and needs at least 30 of them. There were 4, so the verdict is "insufficient data". The stash idea needs a workload with many distinct literals per shape, which these logs don't have.
- A side finding: the planner's estimate is often below the real scan. At a 5M-row cap it would have admitted 57 executions that scanned more. The Phase 3 figure (p90 under 1×) used a different subset and metric; both figures stand as measured.

## Phase 8A cost of row-level conflict checks (2026-11-20, REAL data, REAL timings)

- Command: `uv run python -m ukaidb.bench.legacy.branchbench --root data/lake_bench --source data/real.duckdb` (same as Phase 5).
  - `merge_pool` (delete 1,000 + append 1,000 rows): 226.4 ms median of 3, vs 186 ms in Phase 5. Merge now also runs the row-level check.
  - The other rows are within noise of Phase 5: create_pool 60.6 ms; reads 31.9 ms on main, 46-48 ms in a pool, 312.0 ms eight levels deep; flat with 100 live pools.
- Large case: an ad-hoc script on the same bench lake (one run, not part of branchbench).
  - The script creates a pool, runs `pool_delete(w, "taxi", "fare_amount < 0")`, then calls `check_pool` 5 times and `merge_pool` once.
  - The bench lake had 136,544 such rows. check_pool took 237.0 ms (median of 5) and found no conflicts. The merge took 332.4 ms and removed 136,544 rows.

## Phase 8 re-check: engine overhead after 8A-8C (2026-11-21, offline, $0)

Command: `uv run python -m ukaidb.bench.legacy.overhead --runs data/runs/20261118-124041-92b5 data/runs/20261118-125630-2ca6 --db data/real.duckdb --repeats 5`. Same 228 statements as Phase 6. Phase 8 changed the run() path only by sharing the derivation-pick code with explain and recording the single-flight leader id.

| phase | raw total ms | engine total ms | added median / p90 / max ms | relative |
|---|---|---|---|---|
| cold | 7,151 | 10,997 | 17.19 / 21.49 / 103.16 | +53.8% |
| warm | 5,992 | 7,856 | 7.95 / 10.65 / 43.56 | +31.1% |

Relative overhead is unchanged: warm was +30.8% in Phase 6, +31.1% now. The raw DuckDB side was also about 8% slower this run (5,992 vs 5,552 ms), so the +0.45 ms change in the median is within machine noise.

MCP tool list size, measured by serialising name + description + input schema from `build_server(...).list_tools()`: 13 tools, 3,655 characters. The 3 new tools account for 992 of them (rebase_pool 349, check_pool 238, explain_query 405). That's roughly 250 more input tokens per request for MCP clients. The benchmark harness uses its own 3 tools and is unaffected.

After folding `estimate_cost` into `explain_query` (2026-11-21), the same measurement gives 12 tools and 3,412 characters, down 243 from 3,655. `explain_query`'s description grew slightly, because it now also says it is the estimate tool.

## Phase 8 live MCP session on the 12-tool server (2026-11-21, REAL model calls)

Command: `uv run python -m ukaidb.agents.mcp_demo --lake data/lake` (claude-haiku-5-5, cap $0.10; data/lake rebuilt with `uv run ukai lake init --root data/lake --from data/real.duckdb --force` before each run). Credentials came from an `ant auth login` profile. Before these runs, the demo accepted only ANTHROPIC_API_KEY; it now uses the bench's credential check (commit 8f04e6f).

- **Run 1** ([transcript](history/mcp_session_12tools_bare_ids.md)): 12 turns, 133,453 input / 1,519 output tokens, $0.0141. All 12 tools used, in task order.
  - `explain_query` estimated 1,910,955 rows; the query scanned 115,895.
  - The count was 115,895 before and 0 after, matching earlier sessions. `check_pool` reported mergeable with no conflicts; rebase and merge succeeded.
  - Gap found: `explain_result`'s `why_invalidated` returned bare event ids. The agent said the result was stale but only inferred that the event was the merge.
- **Fix:** `why_invalidated` entries now include the event's kind, tables and ts, like the lineage `events`. Tested in `tests/test_mcp_tools.py`.
- **Run 2** ([transcript](history/mcp_session.md)): 15 turns, $0.0168. All 12 tools used, same counts. The agent stated that the merge of cleanup into taxi invalidated its step-3 result, and listed the original load_table event as the lineage.
- These two runs cost $0.031, bringing project LLM spend to about $3.21.

## Phase 9: metrics (semantic) layer, condition M vs D (2026-11-21): REAL agent, REAL data, 1 seed

Commands (the estimator said $1.07 per split; it overestimates about 4-5×, so hard caps of $0.45 per split enforced the approved ~$0.90 instead):
- `uv run python -m ukaidb.bench run --agent claude --model claude-haiku-5-5 --condition D,M --seeds 1 --attempts 10 --split open --workers 4 --db data/real.duckdb --out data/runs --max-usd 0.45` (run dir `data/runs/20261121-182344-224f`, LLM spend $0.2381)
- the same with `--split heldout` (run dir `data/runs/20261121-182719-1b30`, LLM spend $0.2291)

M = D + a `metric` tool compiled from `src/ukaidb/bench/metrics.json` + one prompt line. Each request compiles to one canonical SQL statement per (table, grain, filters) that computes every metric of the table. 1 seed, 100 attempts per condition per split, so no variance estimate. A scripted (SIMULATED) dry run beforehand only checked the plumbing.

| | open: D | open: M | held-out: D | held-out: M |
|---|---|---|---|---|
| rows scanned / attempt | 2,289,962 | 2,335,120 (+2.0%) | 3,331,006 | 3,516,444 (+5.6%) |
| attempt accuracy | 100% | 100% | 98% | 93% |
| cache hit rate | 0.626 | 0.701 | 0.711 | 0.703 |
| derived rate | 0.073 | 0.051 | 0.079 | 0.102 |
| **cross-task reuse %** | 0 | 2.44 | 0 | 2.41 |
| metric adoption (% of attempts) | 0 | 59 | 0 | 30 |
| metric queries (% of queries) | 0 | 50.4 | 0 | 24.8 |
| queries / attempt | 1.23 | 1.17 | 1.17 | 1.21 |
| LLM input tokens / solved | 88,059 | 111,368 (+26%) | 85,589 | 105,295 (+23%) |
| LLM cost (USD, condition) | 0.108 | 0.130 | 0.106 | 0.123 |

- **Decision (rule fixed in docs/history/phase9_plan.md): M does not help.** Rows scanned did not fall on either split; it rose 2% and 6%, far from the 20% bar. Held-out accuracy fell 5 points, more than the 2-point bar.
- **Cross-task reuse went from 0% to about 2.4%.** That's real but small. The tasks rarely share a grain and filters.
- **Why scans didn't fall:** queries per attempt were already about 1.2, and D's cache and derivation already captured most within-task reuse. The canonical wide query must still execute once per grain, and it scans the whole filtered table, as the agents' own SQL did.
- **The held-out accuracy drop is all on T12** (top 5 non-empty search phrases): M 3/10 vs D 8/10.
  - All ten M attempts used `metric`, and every call returned the correct rows (one execution, nine cache hits).
  - Six of the seven wrong answers garbled the Cyrillic phrases while copying them into submit_answer (for example `стрdelay` for `страции`). The seventh filtered wrongly and got 0 counts.
  - D's two T12 failures were the same copy errors. So this is mostly model transcription noise, which 1 seed can't separate from the condition. The rule is applied as written anyway.
- **Cost of the tool:** its definition is 2,621 characters, which explains most of the +23-26% in input tokens per solved task.
- Project LLM spend after these runs: about $3.68 of the $5 cap.

## Phase 10 dev run: condition D on Contoso commerce, full catalog (2026-12-12): REAL agent, REAL base data with planted traps, 1 seed

Command: `uv run python -m ukaidb.bench run --agent claude --model claude-haiku-5-5 --condition D --split dev --seeds 1 --attempts 5 --save-transcripts --db data/commerce.duckdb --tasks src/ukaidb/bench/commerce_tasks.json --catalog src/ukaidb/bench/commerce_catalog.json --out data/runs --max-usd 0.15` (run dir `data/runs/20261212-182148-736e`). The estimator said $0.27; actual LLM spend was $0.0956.

Data: Contoso V2 `parquet-100k` (33,644 real orders from Jul 2023 to Jun 2025), with the Phase 10 trap overlay. Built by `python -m ukaidb.bench.commerce --base data/raw/contoso/parquet --db data/commerce.duckdb`. Dev split = 8 trap tasks (one each, T1-T8) + 2 controls, 5 attempts each.

| metric | D |
|---|---|
| attempt success (all tasks) | 50/50 (100%) |
| trap-task accuracy, every trap T1-T8 | 100% |
| control accuracy | 100% |
| queries / attempt | 1.58 |
| LLM turns / solved task | 17.4 |
| LLM input tokens / solved task | 69,474 |

- **Ceiling.** With the full catalog in `get_schema` (7,102 characters), Haiku avoided every planted trap in every attempt.
- **The transcripts confirm it is real, not loose grading.** The final SQL of the trap attempts applies the status filter, USD conversion, store-local dates and (where relevant) the as-of segment join and the fiscal calendar, as the reference does.
- **Why:** the catalog's definitions don't just say what a business term means. They also warn against each SQL pitfall in words, for example "never sum [shipping_fee] after joining order_lines", "sum the refunds per line first" and "the column amount is deprecated". That is the documentation equivalent of the taxi tasks spelling their definitions out in the question.
- **Consequence for the pre-registered rule:** with D at 100%, condition G can't gain the required 15 points on this catalog. The held-out D vs G run was **not** started.
- Project LLM spend after this run: about $3.78 of the $5 cap.

## Phase 10 dev run: condition D on Contoso commerce, lean catalog (2026-12-12): REAL agent, REAL base data with planted traps, 1 seed

This condition was added after the full-catalog run hit its ceiling (see the addendum in `docs/phase10_plan.md`, committed in `fdb4766` before this run).

Command: `uv run python -m ukaidb.bench run --agent claude --model claude-haiku-5-5 --condition D --split dev --seeds 1 --attempts 5 --save-transcripts --db data/commerce.duckdb --tasks src/ukaidb/bench/commerce_tasks.json --catalog src/ukaidb/bench/commerce_catalog_lean.json --out data/runs --max-usd 0.12` (run dir `data/runs/20261212-192054-4d25`). LLM spend was $0.1234; the cap is checked between agent calls, so the last call went slightly over.

**The budget cap cut this run short.** Of 50 planned attempts, 11 never started, and 4 started but were stopped by the cap before submitting. The harness reports the 4 stopped attempts as failures; the 11 never-started ones are excluded. The never-started attempts fall on the later tasks (T4-T7 and the second control).

| | value |
|---|---|
| trap accuracy, as reported (budget stops counted as wrong) | 18/30 = 60% |
| trap accuracy, submitted answers only | 18/26 = 69% |
| trap accuracy, best case (every unrun or stopped trap attempt counted as correct) | 32/40 = 80% |
| control accuracy | 9/9 = 100% |
| queries per attempt | 3.56 (1.58 with the full catalog) |
| LLM input tokens per solved task | 95,310 (69,474 with the full catalog) |

Per trap, correct over submitted: T1 4/4, T2 3/4, T3 4/4, T4 2/2, T5 0/3, T6 1/3, T7 1/2, T8 3/4.

**Wrong submitted answers (8).** Error analysis from `transcripts.jsonl`, with the guards run offline against the lean catalog's rules on each attempt's last query:
- T5 (segment at order time), 3 wrong: 0/3 correct. In 2 of them a guard fired on the final SQL (`deprecated_column` in one, `fanout` in the other).
- T6 (fiscal year), 2 wrong. On one of them `deprecated_column` fired on the final SQL.
- T7 (store-local day), 1 wrong; `deprecated_column` fired on the final SQL.
- T8 (deprecated `amount`), 1 wrong; `deprecated_column` fired on the final SQL.
- T2 (refund fan-out), 1 wrong, off by 0.17%. No guard fired on the final SQL.

So a guard fired on the submitted SQL of 5 of the 8 wrong answers. The wrong answers that read `amount` were partly caused by the lean description ("Line amount."), which is exactly the T8 trap.

**Pre-registered go/no-go: GO.** The rule is "continue only if lean-D dev trap accuracy ≤ 85%". The result is 60% as reported, and still 80% in the best case for D. **Guards on correct answers.** Of 27 correct attempts, a guard fired on the last query of 3:
- **Two are true warnings that didn't change the answer.** `deprecated_column` fired twice on queries that read `amount` but didn't compute the answer from it: one selected it in a CTE, the other was an exploratory `amount/net_amount` comparison.
- **One is a false alarm on correct SQL.** `fanout` fired on a diagnostic column, `sum(CASE WHEN <orders/stores condition> THEN 1 ELSE 0 END)` at line grain, which counts lines on purpose.

The guards are **not** changed: tuning them on dev data would leak into the held-out comparison, and the false-alarm rate is a reported metric. Caveat for this analysis: "last query" is a proxy for "the query the answer came from".

Project LLM spend after this run: about $3.90 of the $5 cap.

## Phase 10 held-out run: D vs G on Contoso commerce, lean catalog (2026-12-12): REAL agent, REAL base data with planted traps, 1 seed

Command: `uv run python -m ukaidb.bench run --agent claude --model claude-haiku-5-5 --condition D,G --split heldout --seeds 1 --attempts 3 --save-transcripts --db data/commerce.duckdb --tasks src/ukaidb/bench/commerce_tasks.json --catalog src/ukaidb/bench/commerce_catalog_lean.json --out data/runs --max-usd 0.45` (run dir `data/runs/20261212-192614-d332`). LLM spend $0.3853, under the cap. All 66 attempts per condition ran and submitted an answer, none skipped. The guards are unchanged since the dev run; the attempt count and budget were amended before the run (`3606d00`).

22 held-out tasks (16 trap tasks, 6 controls) × 3 attempts per condition.

| metric | D | G | pre-registered bar | met? |
|---|---|---|---|---|
| trap accuracy | 37/48 = 77.1% | 44/48 = 91.7% | G − D ≥ +15 points | **no (+14.6)** |
| control accuracy | 18/18 = 100% | 18/18 = 100% | within 2 points | yes |
| guard ms, median | n/a | 0.39 | ≤ 5 | yes |
| LLM input tokens / solved task | 66,434 | 58,274 | ≤ +25% | yes (−12%) |
| queries / attempt | 3.56 | 3.06 | | |
| LLM cost | $0.209 | $0.176 | | |

**Pre-registered decision: NOT MET.** G improved held-out trap accuracy by 14.6 points, against a bar of 15. That is 7 more correct attempts out of 48, from one seed. The other three criteria were met.

Per trap (D → G): T1 100 → 100, T2 100 → 50, T3 67 → 83, T4 50 → 100, T5 83 → 100, T6 83 → 100, T7 50 → 100, T8 83 → 100.

**G's wrong answers (4).** All are explained in the transcripts:
- C-T2-2, all 3 attempts. The agent computed both calendar-2024 and fiscal-2024 revenue and submitted the fiscal-year figure, for a question that asks about "2024 sales". No guard fired on the query it submitted, so this is an interpretation choice, not a guard effect. It is reported as is and **not** excluded after the fact.
- C-T3-3, 1 attempt: a row is missing from the submission.

**Guard warnings.** The guard flagged every one of G's wrong attempts (it fired at least once during each).

The reported false-alarm rate is high: 64.5% of correct G attempts got a warning at some point. Breakdown over the 62 correct attempts:
- Most of these warnings were on exploratory or profiling queries. They read `amount` (deprecated_column in 30 attempts), sum before filtering on status (required_filter in 16), or mix currencies (currency_mix in 12). The warnings are accurate for those queries, but not for the answer.
- On the **last** query, 9 of 62 correct attempts (14.5%) were flagged: 8 `fanout` and 1 `deprecated_column`. The fanout ones include intentional line counts at line grain, such as `count(p.product_key)` after joining `order_lines`. These are real false alarms.

**Reading.** With business-definition-only docs, the guards moved trap accuracy from 77% to 92%, with fewer tokens and queries, but just missed the +15-point bar set in advance. Next steps (not run):
- more seeds or attempts, to tighten the estimate
- making the fanout check silent on counts of the "one" side (a guard change, which needs a fresh dev/held-out cycle)

Project LLM spend after this run: about $4.29 of the $5 cap.

## Phase 11 held-out run: condition L (semantic layer) on Contoso commerce, lean catalog (2026-12-12): REAL agent, REAL base data with planted traps, 1 seed

Command: `uv run python -m ukaidb.bench run --agent claude --model claude-haiku-5-5 --condition L --split heldout --seeds 1 --attempts 3 --save-transcripts --db data/commerce.duckdb --tasks src/ukaidb/bench/commerce_tasks.json --catalog src/ukaidb/bench/commerce_catalog_lean.json --semantic src/ukaidb/bench/commerce_semantic.json --out data/runs --max-usd 0.25` (run dir `data/runs/20261212-201856-0fcc`). LLM spend: $0.1455. All 66 attempts ran; none were skipped.

The rule was pre-registered in `docs/phase11_plan.md` (commit `3521ba3`) before the run. **This is a cross-run comparison:** D and G come from the held-out lean run `20261212-192614-d332`, with the same tasks, model, catalog and attempts, run earlier the same day.

| metric | D | G | L | L's bar | met? |
|---|---|---|---|---|---|
| trap accuracy | 37/48 = 77.1% | 44/48 = 91.7% | **48/48 = 100%** | ≥ 92.1% | yes |
| control accuracy | 18/18 | 18/18 | **18/18** | 18/18 | yes |
| LLM input tokens / solved task | 66,434 | 58,274 | **56,091** | ≤ 83,043 | yes (−16% vs D) |
| LLM output tokens / solved task | 5,698 | 5,150 | 2,013 | | |
| LLM turns / solved task | 15.2 | 13.9 | 10.6 | | |
| queries / attempt | 3.56 | 3.06 | 1.59 | | |
| LLM cost | $0.209 | $0.176 | $0.146 | | |

**Pre-registered decision: PASSED.** Every trap was answered correctly in every attempt (T1-T8 all 100%).

**How agents used the layer** (from `transcripts.jsonl`):
- **Adoption:** 72.7% of all attempts used `query_metrics`. That is all 48 trap attempts (100%) and none of the 18 control attempts.
- **Controls:** all used raw SQL and all were correct. This includes the one control the model covers (C-N-8, order counts by status), which agents answered with raw SQL.
- **Where answers came from:** 13 trap attempts submitted straight from `query_metrics`. In 35, the agent ran raw SQL after its last `query_metrics` call, mostly to sanity-check (status counts, rate coverage). In 30 of those 35 the submitted answer equals the `query_metrics` rows exactly. Every one of the 48 was graded correct.
- The guard false-alarm rate (30.3% of correct attempts warned) comes from those raw verification queries. `query_metrics` output never carries guard checks.

**Caveats:**
- One seed, one model, and a cross-run comparison.
- The model covers every trap task by design, and the 24 expressible tasks were checked offline against the reference SQL before the run. So this measures whether agents *adopt* a governed layer when it fits the question, and whether they fall back correctly when it doesn't. It doesn't measure accuracy on questions the model was not built for.
- The model's `describe()` text (definitions plus grain rules) is part of what L shows the agent.

Project LLM spend after this run: about $4.43 of the $5 cap.

## Phase 12B re-analysis: fixture replay of every saved Phase 10/11 answer (2026-12-12): offline, $0, REAL saved transcripts

This is a re-analysis of runs already paid for. **It doesn't change any pre-registered result above.**

Command (per run dir): `uv run python -m ukaidb.bench.fixture_replay data/runs/<run>`. It writes `regrade.json` in the run dir.

**Method:**
- Every attempt's answer is traced to the query that produced it: the latest successful query whose result, with the columns the agent copied, matches the submitted answer.
- That query is replayed on 5 generated fixture datasets (seeds 1-5, 2,000 orders each), where every trap task's naive SQL is known to fail on at least one of them. On each fixture it is graded against the reference SQL with the same checker and tolerances.
- **correct**: right on the real data and on all 5 fixtures. **lucky**: right on the real data, wrong on at least one fixture. **wrong**: wrong on the real data. **unreplayable**: no source query found.

| run | condition | correct | lucky | wrong | unreplayable |
|---|---|---|---|---|---|
| full catalog, dev (`20261212-182148-736e`) | D | 49 | 0 | 0 | 1 |
| lean catalog, dev (`20261212-192054-4d25`) | D | 27 | 0 | 12 | 0 |
| lean catalog, held-out (`20261212-192614-d332`) | D | 53 | 2 | 11 | 0 |
| lean catalog, held-out (`20261212-192614-d332`) | G | 58 | 4 | 4 | 0 |
| lean catalog, held-out (`20261212-201856-0fcc`) | L | **66** | **0** | 0 | 0 |

**The 6 lucky answers** (D: C-T2-3, C-T7-2; G: C-T1-2, C-T1-3, C-T2-3, C-T7-2):
- Four convert to store-local time without first declaring the stored timestamp UTC, e.g. `timezone(s.tz, o.order_ts)` instead of `timezone(s.tz, timezone('UTC', o.order_ts))`, or by taking the rate date from a converted timestamp. On the real data this happened not to change the answer; on 2-4 of the 5 fixtures it does.
- One (G C-T1-3) fails on 1 of 5 fixtures. The cause is not established.
- One (C-T7-2, single-day windows) is right in total but not on every day of the window across fixtures.

**Unreplayable:** the 1 in the full-catalog run (C-T7-1) had no query whose result matched the submitted answer.

**Reading:**
- On held-out trap tasks, "right for the right reasons" is 53/66 for D and 58/66 for G, against 66/66 for the semantic layer. Lucky answers are rare (2-4 per condition), but they exist only where agents wrote raw SQL.
- The time-zone mistake is the one the Phase 10 isolation rule hid: no order within 14 hours of a month boundary in the real data.

**Correction during this analysis:** the first re-grade used "the agent's last successful query" as the answer source. It graded 44/66 of the semantic-layer attempts "lucky", because agents often finish with a check query. The rule was corrected (see `docs/DECISIONS.md`, Phase 12 contracts) before these numbers were recorded.

## Phase 12A measurement: SQL errors in saved agent transcripts (2026-12-12): offline, $0, REAL saved transcripts

Scope: all 287 attempts in the four Phase 10/11 run dirs above (D, G and L; full and lean catalogs). Each `run_query` call that returned `sql_error` was re-run through the Phase 12A classifier against `data/commerce.duckdb`. The script is a scratch analysis, so its counts are given here.

| error class (new classifier) | count |
|---|---|
| syntax | 32, of which **27** are a stray trailing `"` ("unterminated quoted identifier") |
| ambiguous_column | 5 |
| type_error | 1 |
| unknown_column | 1 |
| unknown_table | 0 |
| **total** | **39 (0.14 per attempt)** |

**Reading:**
- **Binding errors are rare for Haiku on this schema** (6 of 287 attempts), so the planned "turns lost to binding errors" before/after comparison has too few cases to measure. For the one unknown-column error, the new suggestions didn't include the name the agent used next.
- **The dominant agent SQL error is a stray trailing double quote,** an artifact of passing SQL inside a JSON argument. Before 12A it got the generic hint "Fix the SQL syntax." It now gets a specific hint (added after this analysis; see `docs/DECISIONS.md`).
- Whether that hint saves turns in live runs isn't measured; that would need a paid run.
