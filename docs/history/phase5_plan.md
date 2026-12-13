# Phase 5 plan: real branching (pools) and agent interfaces

Follows docs/PLAN.md Phase 5: "replace view-overlay branches with Iceberg snapshots; MCP server exposing run_query, estimate_cost, create_branch, diff_branch, scorecard; done when an MCP client (Claude) uses every tool and branch create is metadata-only on a large table, measured". It is enriched with the BranchBench gaps from docs/history/RESEARCH.md. Written 2026-11-18.

## What today's pools get wrong

- **No snapshot isolation from main.** A pool's view is `main.T UNION ALL delta`, so a write to main after `create_pool` shows up inside the pool. A branch must be pinned to the base snapshot it was created from (MVCC, DDIA ch. 7). This is the main correctness fix.
- **Append-only.** Agents can't delete or update rows in a pool. BranchBench's workloads (data curation, failure reproduction) need both.
- **No diff, merge, cross-pool compare, nesting or garbage collection.** BranchBench lists all of these as missing or weak across Neon, Dolt, Xata and TigerData. Cross-branch aggregation is supported by none of them.

## Storage choice (needs the user's decision: it changes PLAN.md and adds a dependency)

| option | what pins the base | new dependencies | fit |
|---|---|---|---|
| **A. In-house MVCC on DuckDB tables** | Hidden `_ukai_v` version column on base tables; pool views filter `_ukai_v <= pinned` | none | Most to build; main must stay append-only; teaches MVCC |
| **B. DuckLake (DuckDB extension)** (recommended) | DuckLake snapshots and time travel (`AT (VERSION => v)`), metadata-only | `ducklake` DuckDB extension, downloaded once by DuckDB; data moves to Parquet files plus a catalog db | DuckDB-native; Parquet on disk, as PLAN wanted; snapshot pinning for free; branching stays our layer, since DuckLake has none |
| **C. Iceberg (PLAN.md)** | Iceberg snapshots; native branch refs | `pyiceberg` (+ catalog), DuckDB `iceberg` extension; MinIO optional (local FS works) | Closest to PLAN.md; heaviest; DuckDB reads Iceberg, but branch-ref reads and writes from DuckDB are limited, so the Python write path goes through pyiceberg |

Pools stay "base pinned at a snapshot + private delta + tombstones" in every option. Only the pinning mechanism differs. The Backend protocol keeps the engine unaware of which one is used.

## Pools v2 contract (independent of the storage choice)

- `create_pool(name, parent=None)`: pins every base table at its current snapshot, or at the parent pool's state for nested pools. It must be metadata-only: no data copied.
- Writes in a pool: `pool_append`, plus new `pool_delete(table, predicate)` and `pool_update(table, set, predicate)`. Deletes become tombstones (row ids of base rows); updates are delete + append. This is the merge-on-read pattern from Iceberg v2 position deletes / Delta deletion vectors.
- `diff_pool(pool, table)` returns rows added and rows removed relative to the pinned base.
- `merge_pool(pool)` applies the pool's changes to main in one transaction and bumps snapshot ids. It uses optimistic concurrency: if main changed a table since the pool pinned it, the merge fails with a structured `merge_conflict` error (retryable after rebase). `rebase_pool` re-pins to current main when there is no row-level conflict.
- `compare(table, pools, sql)` runs the same query against N pools (and main) and returns the union with a `pool` column. This is the cross-branch aggregation BranchBench found missing everywhere.
- Garbage collection: pools carry a TTL; `gc()` discards expired ones and their files.
- Cache and log: cache keys already include pool_id and snapshot ids; pinned snapshots make pool cache entries valid until the pool itself is written. merge_pool invalidates main entries via the snapshot bump.

## Benchmarks (offline, $0)

BranchBench-style microbenchmarks, ported to our engine on taxi (9.5M rows):
- create / discard latency (metadata-only check: storage bytes before and after create)
- read latency on a fixed query vs nesting depth (1, 2, 4, 8)
- read latency vs number of live pools (1, 10, 100)
- write cost: append, delete and update of 1k rows; merge latency; storage per pool
- correctness: pool reads equal "copy the table and apply the ops" ground truth; main writes after create are invisible in the pool

We compare with BranchBench's published numbers qualitatively only: different systems and hardware.

## MCP server (needs the `mcp` Python SDK: new dependency)

`ukai mcp` (stdio) exposes:
- `run_query` (with the scorecard inline)
- `estimate_cost`
- `get_schema`
- `create_pool`
- `pool_write` (append, delete, update)
- `diff_pool`
- `merge_pool`
- `discard_pool`
- `compare`

Tool results are wrapped as untrusted data, as in agents/tools.py. Writes need a writer session. Pools are per agent, and `merge_pool` is the only path to main. Done: Claude Code connected as an MCP client uses every tool in a recorded session (transcript in docs/).

## Agent workload for pools (optional, ~$0.25)

Five "what-if" tasks, e.g. "exclude trips with negative fares and recompute O02's growth", "fix zone 264 to 'unknown' and recount". Each agent works in its own pool and submits the answer; main must be unchanged afterwards. Graded like the other tasks.

## Done (from PLAN.md, plus our additions)

- An MCP client (Claude) uses every tool.
- Branch create is metadata-only on the 9.5M-row table, measured.
- Pools v2 correctness tests pass, including isolation from later main writes.
- The microbenchmark table is in docs/results.md.

## Work breakdown

1. Lead: Pools v2 contract and acceptance tests (backend-agnostic), MCP tool contract.
2. builder: storage backend for the chosen option, Pools v2, microbenchmarks.
3. builder: MCP server.
4. runner: tests and benchmarks. Lead: review (concurrency of merge vs readers; cache invalidation).
5. Lead: MCP session with Claude Code, then the gate report.
