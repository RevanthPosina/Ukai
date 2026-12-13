# What happens when LLM agents share a database: building and measuring UkaiDB

*Draft post. Every number below is traceable to [docs/results.md](results.md), which lists the command that produced it.*

## The question

LLM agents are becoming a database workload. A CIDR 2026 paper from Berkeley, ["Supporting Our AI Overlords"](https://arxiv.org/abs/2509.00997), calls their behaviour *agentic speculation*: high-volume, redundant, heterogeneous, steerable probing. If that's right, a layer between agents and the engine should be able to save a lot of work: reuse what other agents already computed, stop runaway queries, and let agents experiment without touching shared data.

I wanted to know how much of that holds up when you measure it with real agents on real data. So I built UkaiDB: a Python control layer over DuckDB (and DuckLake for branching), plus a benchmark harness, and ran Claude agents through it.

UkaiDB doesn't invent new techniques. It combines published ones (result caching, single-flight dedup, semantic-cache-style derivation, budgets, copy-on-write branching) behind one agent-facing API, and it measures each one, including the ones that didn't pay off.

## Setup

- **Data:** NYC TLC yellow taxi, Jan-Mar 2024 (9,554,778 rows), and ClickBench `hits` (1M rows).
- **Tasks:** 40 analytics questions with ground-truth answers. 20 are dev tasks, 10 are held out (never used for tuning), and 10 are open-ended ("what drove March's revenue growth?").
- **Agent:** Claude Haiku with three tools (schema, query, submit). Tool results are wrapped as untrusted data. A local Gemma model was used for free early runs.
- **Conditions:** A = no reuse. B = exact-result cache + single-flight dedup. D = B + derivation. A, B and D run the same engine code with features switched on or off, so they log identically.

## Finding 1: single agents don't repeat themselves

My first real runs were a let-down. With one attempt per question, gemma4 and Claude Haiku both answered almost every task in one or two queries, and **0% of queries were duplicates**. That held for precise questions, for open-ended ones, and with four agents running concurrently on overlapping questions. A cache had nothing to do.

Going back to the paper explained the mismatch. Its redundancy comes from *many parallel attempts at the same question*: it used 50 attempts per task, as in best-of-k sampling, and it measured redundancy at the level of query sub-plans rather than identical SQL.

## Finding 2: fan-out workloads are highly redundant

With 10 attempts per question, the picture flips. Over half of all queries are exact repeats (51-65% depending on the task split), and 66% of plan sub-trees repeat. Almost all of that sharing is *across attempts at the same question*; sharing across different questions was under 1%.

On that workload, with 3 seeds:

| | A: no reuse | B: cache + dedup | D: + derivation |
|---|---|---|---|
| rows scanned per attempt, open tasks | 6.75M | 3.96M (-41%) | 2.92M (-57%) |
| rows scanned per attempt, held-out | 7.36M | 4.30M (-42%) | 3.15M (-57%) |
| accuracy (open / held-out) | 100% / 94.7% | 100% / 96.3% | 100% / 95.7% |

What this does **not** save: LLM tokens, turns and dollars are flat across A, B and D. Reuse saves database work, and on a laptop DuckDB is fast, so this matters most where scans are expensive, as with cloud warehouses that bill by bytes scanned.

## Finding 3: derivation is worth it, but only the simple rule

An exact cache misses queries that ask for the same thing slightly differently. I built an offline replay tool that walks the real query logs and asks, for each cache miss, whether an earlier cached result could have answered it. Every proposed derivation is checked against the real result.

The simplest rule, which I call "project", covers renamed columns, a column subset, a smaller LIMIT on the same order, re-sorting, and synonyms like `hour(x)` vs `extract(hour FROM x)`. It answered about 10% more queries, with 0 wrong. The riskier rules, re-aggregating a finer GROUP BY and filtering a broader cached result, found **zero** opportunities on this workload, so they aren't in the engine.

In the engine, derivation added about 7% more reuse and cut rows scanned a further 26% versus B. All 54 derived answers in the headline runs match a fresh execution.

## Finding 4: telling the agent about cost didn't help

The CIDR paper reports that hints make agents issue fewer queries. I tried the simplest version: after every query the agent gets a scorecard (rows scanned, estimate, budget used, cost rank, warnings such as unfiltered scans of a large table or cross joins). The system prompt says correctness comes first and cost breaks ties.

On held-out tasks it made no difference: 95% vs 94% accuracy (p = 0.76) and slightly *more* queries. Haiku already writes filtered, aggregated SQL, so there was little to warn about. Worse, every warning it did get (27 of 27) was a false positive: DuckDB combines several `COUNT(DISTINCT)` aggregates with a single-row cross product, and my lint flagged it. The agents dutifully "fixed" correct SQL. The lint is fixed now; the held-out result stands as measured, since I found the bug on the test set.

## Finding 5: branches for agents, on an embedded engine

[BranchBench (2026)](https://arxiv.org/abs/2604.17180) found that branchable databases trade branch-creation speed against read speed, and that none supports aggregating across branches. It also only covers transactional systems (Postgres- and MySQL-compatible), not embedded analytical engines. UkaiDB's pools run on DuckLake:

- Each pool is pinned to its base snapshot via time travel. Deletes are tombstones and appends go to a delta, so creating a pool writes **0 bytes** of data. It took 57 ms on the 9.55M-row table.
- Reads cost 28 ms on main, 48 ms in a pool and 304 ms eight levels deep, and are flat with 100 live pools.
- Merge is all-or-nothing with optimistic conflict detection, plus rebase. `compare` runs one query across several pools and main.

Through the MCP server, Claude Haiku cleaned 115,895 negative-fare trips in a pool, checked the diff and merged it, using all nine tools. In its first attempt it discarded the wrong pool and reported its own mistake. Main stayed untouched, which is exactly the property pools are for.

## Finding 6: answers that can explain themselves

Once agents share caches and branches, "is this answer still true?" becomes a real question. UkaiDB keeps a second append-only log of every write: loads, appends, and every pool create, write, merge, rebase and discard, with snapshot tokens before and after. Together with the query log, which records which result was served from which source and which snapshots it read, that forms a provenance graph (query-level, not tuple-level):

- `lineage` follows a cached or derived answer back to the query that actually ran and the writes behind its data.
- `impact` lists every answer a merge made stale, including answers served from a stale cache entry. Pool queries are marked "pinned", stale by design.
- `why` names the write that invalidated a cached result.

It is all rebuilt from the two logs. An independent recursive SQL query over the exported Parquet graph gives the same answers. In a live MCP session, after merging its cleanup, Claude asked why its earlier count was out of date, and the tool named the merge event.

## Finding 7: borrowing from PostgreSQL 19

PostgreSQL 19 came out on 2026-11-19. Most of the release is transactional and replication work, but four ideas carried over:

- **Row-level conflicts, from logical replication's conflict types.** Merge and rebase now compare each row a pool deleted or updated, at the pool's pinned version, with current main.
  - The comparison is by rowid and a hash of the row. Conflicts are classified as `update_differs`, `update_deleted`, `delete_missing` or `table_replaced`.
  - This closed a real gap. DuckLake keeps the rowid on an in-place update, so a row changed by a writer outside the engine used to pass the old check, and the pool's merge then silently overwrote it.
  - Abort is the default, unlike PG's skip for `delete_missing`. Without primary keys, a row that another pool's merge updated looks deleted.
  - Cost: +40 ms on a 1,000-row merge. Checking 136,544 tombstones on 9.55M rows takes 237 ms.
- **`explain`, from EXPLAIN's cache estimates.** A dry run reports what the pipeline would do (cache hit, derive, join an in-flight query, or execute) and whether admission would pass, with no side effects.
- **`stats`, from `pg_stat_statements`.** A per-shape summary of the query log.
- **Stashed estimates, from `pg_stash_advice`: not shipped.** The plan's own ship rule passed at first. On inspection, 262 of the 266 queries it covered were exact repeats in the no-cache condition. With the cache on, nothing was covered.

## Finding 8: a semantic layer didn't create cross-question reuse

Reuse across *different* questions had been under 1%. The idea was that a metrics layer, like dbt MetricFlow or Cube, would make agents ask for named metrics instead of writing their own SQL. Each request compiled to one canonical query per (table, grain, filters) computing every metric, so different questions at the same grain would share a cache entry.

With 10 attempts per question and 1 seed:
- Haiku used the tool in 59% of open-task attempts and 30% of held-out attempts.
- Cross-task reuse rose from 0% to 2.4%.
- Rows scanned *rose* 2-6% versus derivation alone, and input tokens rose about 25%, mostly from the tool's definition.
- Held-out accuracy fell 5 points. Almost all of that was on one task where the tool returned the correct rows and Haiku garbled Cyrillic strings copying them out; the baseline made the same kind of error.

The questions rarely share a grain, and within a question, caching had already captured the repeats. A semantic layer may still help accuracy or governance, but it didn't add reuse here.

## Things that didn't work, briefly

- Sorting the taxi table by time: -0.7% wall time. The data was already 0.956 time-correlated, so DuckDB's zonemaps were doing the job.
- Shared scans across different concurrent queries: not attempted. They need changes inside DuckDB's executor, and cross-question sharing was under 1% anyway.

## Costs and honesty

- **Engine overhead:** +7.5 ms per query warm (median) over raw DuckDB. That's +31% on these fast queries, and small next to agent time: each condition's 100 attempts took about 100 s of wall time with 4 workers, about 4 s per attempt.
- **LLM spend for the whole project:** about $3.7, on Claude Haiku.
- **Labelling:** every result is labelled simulated or real, and negative results are kept.

## Limits

- One model, 40 tasks, one laptop, 3 seeds at most.
- The headline savings depend on fan-out: with one attempt per question they disappear.
- Pools can't merge nested pools yet, and in-place updates to main made outside the engine aren't detected as conflicts.

## Credits and prior art

- Liu et al., *Supporting Our AI Overlords* (CIDR 2026)
- Ang et al., *BranchBench* (2026)
- Semantic caching for OLAP aggregates (DOLAP 2026)
- Ivanova et al., the MonetDB Recycler (TODS 2010)
- *Cost trade-offs of LLM-generated SQL* (arXiv 2512.22364)
- DuckDB and DuckLake
- DDIA (Kleppmann & Riccomini) for the log-as-source-of-truth and MVCC framing

The full list with how each was used is in [RESEARCH.md](history/RESEARCH.md).
