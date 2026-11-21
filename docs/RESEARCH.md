# Research map: techniques to adapt

UkaiDB doesn't claim new techniques. It combines published ones behind one agent-facing layer and measures each with our bench. Each row names the source, what we'd build, and how we'd know it worked. Written 2026-11-18, after Phase 2.

## What Phase 2 told us (the constraints)

- Exact-SQL reuse only appears with fan-out (many attempts at one question): 51% cache hits and 45% fewer scan rows at 10 attempts, versus 0 hits at 1 attempt.
- 34% of a task's sub-plans recur in another attempt even when the SQL differs. Exact-SQL caching misses that.
- Cross-task sharing is under 1%. Don't build for it.
- The savings are database work, not LLM tokens. Agent-side features (hints, memory) are the only lever on tokens.

## Shortlist (ordered by evidence x effort)

| # | Technique | Source | What we'd build | Measure | LLM cost |
|---|---|---|---|---|---|
| 1 | Derivation (semantic) cache: answer a query from a cached broader result | Semantic caching for OLAP aggregates ([arXiv 2602.19811](https://arxiv.org/abs/2602.19811), DOLAP 2026); predicate subsumption ([Stoolap](https://stoolap.io/docs/performance/semantic-cache/)); partial-result reuse ([Amza et al.](https://www.eecg.utoronto.ca/~amza/papers/deec.pdf)) | On a miss, find a cached result over the same tables with weaker filters and/or finer GROUP BY with re-aggregable aggregates (sum, count, min, max; avg via sum/count), then re-filter/re-aggregate the Arrow table in DuckDB. Correctness first: equivalence tests against fresh execution. | Offline first: replay existing logs and count misses that were derivable. Then hit rate and scan rows vs exact-only cache. | $0 (replay), ~$0.2 confirm run |
| 2 | Intermediate-result recycling | MonetDB Recycler (Ivanova et al., TODS 2010); recycling with subsumption in pipelined engines (Nagel, Boncz, Viglas, ICDE 2013) | Admission/eviction scored by recomputation cost x reuse frequency (also [arXiv 2607.20495](https://arxiv.org/abs/2607.20495)). Applied to our result cache and to #1's base entries, not inside DuckDB's executor. | Hit rate at a fixed cache size vs LRU. | $0 (replay) |
| 3 | Cost guardrails | Cost of LLM-generated SQL ([arXiv 2512.22364](https://arxiv.org/abs/2512.22364)): 3.4x spread in bytes scanned, missing filters, outliers > 36 GB; [Both Ends Count](https://arxiv.org/pdf/2602.21480) | LIMIT-aware estimate; lint warnings (no filter on a large table, accidental cross join, SELECT *) returned as structured hints; reject-before-run above budget (already have) with a cheaper suggested rewrite. | Estimator error p90; a runaway-task suite (deliberately expensive questions): blocked or killed, never served wrong. | $0 tests, ~$0.2 agent run |
| 4 | Branch-native pools on an embedded analytical engine | [BranchBench](https://arxiv.org/abs/2604.17180) (no DuckDB-like system covered; no cross-branch aggregation anywhere); [Git4Data](https://arxiv.org/pdf/2609.02106) (branch/merge as SQL); DuckLake snapshots ([docs](https://www.ducklake.select/docs/stable/duckdb/usage/time_travel)) | Cross-pool queries (`compare` N pools' versions of a table in one query), diff and merge into main, nested pools, garbage collection of short-lived pools. | Port BranchBench's microbenchmarks (create, switch, read latency vs branch depth and count) to our overlay pools. | $0 |
| 5 | Grounding side-channel and shared memory | CIDR 2026 "Agent-First" ([arXiv 2509.00997](https://arxiv.org/abs/2509.00997)): hints cut queries ~18%, "sleeper agent" feedback; semantic-layer benchmark ([arXiv 2604.25149](https://www.emergentmind.com/papers/2604.25149)); Snowflake ontology hints (vendor, -39% tool calls) | Tool results carry side info: cost estimate, "an earlier attempt already ran an equivalent query", table grain/join-key notes. Optional shared notes store across attempts of one task. | Queries and LLM tokens per attempt, accuracy, at 10 attempts. | ~$0.3 |
| 6 | Approximate answers while exploring | CIDR 2026 phase tags and early termination; Sample+Seek (SIGMOD 2016); PilotDB ([arXiv 2503.21087](https://arxiv.org/pdf/2503.21087)) | `run_query(approx=True)`: DuckDB TABLESAMPLE with a confidence interval, clearly labelled approximate; exact on submit. | Scan rows during exploration; accuracy unchanged. | ~$0.2 |

## PostgreSQL 19 (added 2026-11-20, Phase 8)

Source: the [PostgreSQL 19 release notes](https://www.postgresql.org/docs/19/release-19.html) (released 2026-11-19). Each item below names what we adapted and where.

- Logical-replication conflict detection (`retain_dead_tuples`, conflict types such as `update_deleted`, per-type counts in `pg_stat_subscription_stats`) → 8A row-level merge conflicts. The type names follow PG's; per-type counts go in the event log.
- EXPLAIN's Memoize cache estimates and `EXPLAIN (IO)` → 8B `explain`, a dry run of the reuse and admission pipeline.
- `pg_stat_statements` → 8C `query_stats` per query shape.
- `pg_stash_advice` (advice stored per query ID) → 8D stashed estimates per shape. Measured and not shipped (results.md).
- Analogues we already had, used for comparison only: `INSERT ... ON CONFLICT DO SELECT ... RETURNING` (our idempotency replay); `WAIT FOR LSN` read-your-writes (our snapshot tokens in cache keys).

## Deliberately out of scope

- Shared/cooperative scans across different concurrent queries (Cooperative Scans, VLDB 2007; SharedDB, VLDB 2012): needs executor changes inside DuckDB. Cite as related work only.
- Embedding-similarity caches: unsafe for analytics (similar text, different aggregate), as 2602.19811 also argues.
- Learned cardinality estimation: big effort, little payoff at our scale.

## Proposed order

1. Offline replay study for #1 and #2 on the existing 10-attempt logs (free). It tells us how much reuse exact-SQL caching is leaving on the table before we build anything.
2. #3 guardrails and #4 pools (deterministic, no API cost).
3. #5 agent side-channel (one paid run).
4. #6 if time allows.

Every result goes in docs/results.md with its command, as before.
