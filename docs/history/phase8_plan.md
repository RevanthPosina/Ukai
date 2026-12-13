# Phase 8 plan: ideas adapted from PostgreSQL 19

Written 2026-11-20, after reading the [PostgreSQL 19 release notes](https://www.postgresql.org/docs/19/release-19.html) (released 2026-11-19). Most of PG19 is OLTP and replication work that doesn't apply to an embedded columnar layer. Four features map onto UkaiDB. No new dependencies and no LLM spend.

| PG19 feature | UkaiDB part | Phase 8 work |
|---|---|---|
| Logical-replication conflict detection (`retain_dead_tuples`, conflict types such as `update_deleted`, conflict counts in `pg_stat_subscription_stats`) | pool rebase / merge | **8A** row-level conflict types |
| EXPLAIN Memoize cache estimates, `EXPLAIN (IO)` | `AgentEngine.estimate()` dry run | **8B** `explain`: what the pipeline would do |
| `pg_stat_statements` (per-query-ID stats, generic vs custom plan counts) | query log | **8C** `stats`: per-shape summary from the log |
| `pg_stash_advice` (advice stored per query ID, applied automatically) | estimator / admission | **8D** stashed estimates per shape (measure first, ship only if better) |

Order: 8A (fixes a correctness gap), then 8B and 8C (observability), then 8D (a measurement that may end in a negative result).

## 8A. Row-level merge conflicts

**The gap.** A pool's delete or update writes a tombstone `(layer, rid)`; an update also writes the new row to the delta. If main changed since the pool was created, `merge_pool` refuses (table-level check) and the agent rebases. Rebase only checks that each tombstoned rowid still exists in main. DuckLake keeps the rowid on an in-place `UPDATE` (checked on 2026-11-20), so a row changed in main keeps its rowid, passes the check, and the pool's tombstone then deletes main's newer version at merge. The change is lost silently. The README lists this as a limit.

**Contract**

1. Tombstones record the operation: `__tomb_<t>(layer, rid, op)`, where `op` is `delete` or `update`. Tombstone tables without the column (older lakes) are read as `delete`.
2. Rebase classifies every layer-0 tombstone by comparing the row at the pool's base version (DuckLake time travel) with the row in current main:

   | Base row vs current main | Pool op | Type | Default action |
   |---|---|---|---|
   | present and identical | any | none | ok |
   | present, content differs | delete or update | `update_differs` | conflict |
   | gone | update | `update_deleted` | conflict |
   | gone | delete | `delete_missing` | conflict, or skip with `on_conflict="skip_delete_missing"` |

   Names follow PG's conflict types where they match. PG treats `delete_missing` as skip by default. We keep abort as the default, because an agent's cleanup count would change silently, and offer the skip policy explicitly.
3. `MergeConflict` carries a structured report: `[{table, rid, type, pool_op}]` with counts per type, capped at 20 listed rows. The engine maps it to `UkaiError("merge_conflict", ..., hint=...)` with the report in the error details. The hint names the policy or says to discard.
4. `check_pool(pool_id)` is a dry run returning the same report without changing anything, for both merge and rebase. Rebase or merge with `skip_delete_missing` drops the skipped tombstones and records their count.
5. Events: the rebase or merge event's `details` includes conflict counts per type (the analogue of PG's per-type counters). A failed rebase or merge writes no event; nothing changed.
6. Row comparison uses all user columns via `hash(row)` on both sides. NULL-safe and tested.
7. Out of scope: `insert_exists` (needs primary keys; tables have none); nested-pool merge (still NotImplementedError).

**Acceptance tests** (`tests/test_merge_conflicts.py`, ducklake marker; tests may change main with the backend's admin connection to simulate an outside writer):

- an in-place UPDATE in main of a row the pool deleted → `update_differs`; main's update survives; nothing merged
- the same with the pool's update instead of a delete → `update_differs`
- main deleted a row the pool updated → `update_deleted`
- main deleted a row the pool deleted → `delete_missing`; with `skip_delete_missing` the rebase succeeds, the merge applies the rest, and the event records the skipped count
- untouched rows plus unrelated main appends → rebase and merge succeed, as today
- NULL in a compared column, unchanged → no conflict
- `check_pool` returns the report and leaves the pool and main unchanged
- MCP: the merge tool returns code `merge_conflict` with the per-type counts and no traceback
- every existing pools test still passes

## 8B. `explain`: what the pipeline would do

Extend the existing `estimate()` dry run into `AgentEngine.explain(session, sql, params=None)`. It returns, without executing and without a log row:

- `safety`: ok, or the code it would be rejected with
- fingerprints (exact, shape) and the snapshot ids it would read
- `would_serve`: `cache_hit` | `derived` | `inflight` | `execute`, plus `source_query_id` for the first three (the derivation check uses the same index and rule as run(); it doesn't compute the derived table)
- the estimate per scan node, the LIMIT-aware total and, for `execute`, the admission decision (`admit`, or the code with budget and quota numbers)
- the lint warnings the scorecard would carry

Rules: explain never writes the query log, never touches the cache, single-flight or quotas, and doesn't count toward `repeated_query`. `estimate()` keeps its current keys (a subset) for compatibility.

Interfaces: `ukai explain "<sql>" [--json]`; MCP tool `explain_query`. With 8A's `rebase_pool` and `check_pool` that made 13 tools; on 2026-11-21 `estimate_cost` was folded into `explain_query`, leaving 12. The MCP tool doesn't reveal other agents' query ids. It returns `source: "another agent's result"` instead, consistent with `explain_result`.

**Acceptance tests** (`tests/test_explain.py`): one case for each `would_serve` value, matched by the following `run()` outcome; a denied statement gives the safety code; an over-budget query gives the admission code and running it gives that code; the log row count is unchanged after explain; derivation agrees with run() on the derive test cases; MCP id hiding.

## 8C. `stats`: per-shape summary

`AgentEngine.query_stats(by="shape", since=None)` (the existing `stats()` stays as the in-memory counters), computed from the query log only (rebuildable, no new state). One row per shape hash:

`calls, executed, cache_hit, derived, deduped, replay, rejected, killed, error, agents, rows_scanned, rows_saved, p50_ms, p95_ms, example_sql`

`rows_saved` adds, for each reused call, the `rows_scanned` of the executed query it was served from. That is the same accounting the bench report uses, so the two must agree. Also supports `by="agent"` and `by="task"`.

Interfaces: `ukai stats [--by shape|agent|task] [--top N] [--json]`. No MCP tool; this is an operator view.

**Acceptance tests** (`tests/test_stats.py`): counts per outcome on a scripted workload; `rows_saved` equals the bench's figure on the same log; identical output after rebuilding from the log; literals differing → same shape row.

## 8D. Stashed estimates per shape (measure first)

Idea: like `pg_stash_advice`, remember what each query shape actually cost (from `rows_scanned` in the log) and use it at admission instead of, or alongside, the planner estimate.

Measurement first, offline and free (`bench/legacy/stash_replay.py`), over the 3-seed headline logs:

- for each executed query after the first of its shape, compare planner-estimate error vs stash error (median of earlier actuals for the shape on the same snapshots), reporting p50 and p90
- count admission decisions that would change under the existing budgets

Decision rule, fixed now: ship only if p90 error improves by at least 2× **and** no query that ran successfully would have been rejected. Otherwise record the negative result and stop. The planner estimate is already within 1× at p90 on real queries, so a negative result is likely and still worth recording.

If shipped: `AgentEngine(stash_estimates=False)` by default; when on, admission uses `max(planner, stash)` for shapes with at least 3 prior executions; the scorecard shows which estimate was used.

## Work breakdown

1. Lead: DECISIONS.md "Phase 8 contracts"; acceptance tests for 8A, 8B and 8C (red).
2. builder (sonnet): 8A, then 8B, then 8C, each its own commit, until the tests pass.
3. Lead: review 8A (tombstone migration, time-travel comparison, policy semantics, event details) and 8B (no side effects; agreement with run()).
4. builder: `bench/legacy/stash_replay.py`; runner (haiku) runs it; lead applies the 8D decision rule and records the result in results.md.
5. Lead: README limits updated (the silent-overwrite limit removed), WRITEUP paragraph, a demo act if one fits.

## Out of scope

- Primary keys and `insert_exists` conflicts
- Merging nested pools
- Last-writer-wins or custom per-column resolution (PG's `apply_remote`-style resolvers). We report and abort, or skip `delete_missing` when asked.
- Plan forcing (`pg_plan_advice` proper). DuckDB has no comparable hint interface.
