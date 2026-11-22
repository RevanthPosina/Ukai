# UkaiDB

An agent-aware control layer over an embedded columnar engine (DuckDB, with DuckLake for branching). It sits between LLM agents and the data, and it does six things:

1. **Reuses work across agents:** an exact-result cache, single-flight dedup of identical in-flight queries, and *derivation* (answering a query from a cached broader result).
2. **Bounds cost:** a pre-execution estimate, admission against per-session budgets and per-agent quotas, a wall-time kill that only touches the offending session, and structured errors with hints.
3. **Gives agents private branches ("pools"):** each pool is pinned to the snapshot it was created from and supports append, delete, update, diff, merge, rebase, nesting and cross-pool compare. Creating one is metadata-only. Merge and rebase detect row-level conflicts (`update_differs`, `update_deleted`, `delete_missing`, `table_replaced`, named after PostgreSQL's logical-replication conflict types), including rows changed by writers outside the engine, and `check_pool` reports them without changing anything.
4. **Speaks MCP:** twelve tools, so Claude (or any MCP client) can use all of the above.
5. **Shows its work:** `ukai explain` is a dry run that reports what the pipeline would do with a query (cache hit, derived, in-flight or execute, the estimate, the admission decision and lint warnings) without running it. `ukai stats` summarises the query log per query shape, like `pg_stat_statements`.
6. **Explains its answers:** a provenance graph over the query log and a write-event log answers where an answer came from, what a merge or append made stale, and why a cached result was invalidated (`ukai lineage`, `ukai impact`, `ukai why`, the `explain_result` tool, Parquet export).

The name comes from *ukai*, Japanese cormorant fishing: trained birds on a leash fetch exactly what is needed. Agents are the cormorants and budgets are the leash.

This is a learning and portfolio project. It implements and measures ideas from published work rather than claiming new ones; see [docs/RESEARCH.md](docs/RESEARCH.md).

## Results

All numbers come from [docs/results.md](docs/results.md), which lists the exact command for each. The agent is Claude Haiku answering 20 analytics questions over NYC taxi (9.55M rows) and ClickBench hits (1M rows), with 10 independent attempts per question, 4 concurrent agents and 3 seeds.

| | A: no reuse | B: cache + dedup | D: B + derivation |
|---|---|---|---|
| rows scanned per attempt, open tasks | 6.75M | 3.96M (-41%) | 2.92M (-57%) |
| rows scanned per attempt, held-out tasks | 7.36M | 4.30M (-42%) | 3.15M (-57%) |
| queries served by reuse (open / held-out) | 0 | 51% / 63% | 60% / 70% |
| attempt accuracy (open / held-out) | 100% / 94.7% | 100% / 96.3% | 100% / 95.7% |
| derived answers checked against fresh execution | | | 54 of 54 match |

- **Engine overhead** vs plain DuckDB: +7.5 ms per query warm (median), +16 ms cold.
- **Branching** on 9.55M rows: create a pool in 57 ms with 0 bytes of data written. Reads take 28 ms on main, 48 ms in a pool and 304 ms eight pools deep; read time is flat with 100 live pools.
- **Provenance:** after a live agent merged a cleanup, `explain_result` reported its earlier count as stale, named the merge event, and traced it back to the original load ([transcript](docs/mcp_session.md)).
- **MCP:** in a live session on the 12-tool server, Claude Haiku checked the query cost with `explain_query`, cleaned 115,895 negative-fare trips in a pool, ran `check_pool` (no conflicts), rebased, merged and confirmed the result, for $0.017 ([transcript](docs/mcp_session.md)). An earlier 9-tool session is [here](docs/mcp_session_9tools.md). In the first attempt it discarded the wrong pool, and main stayed untouched ([transcript](docs/mcp_session_attempt1.md)).

### What did not work (also measured)

- **Single-attempt agents don't repeat themselves.** With 1 attempt per question, duplicate queries were 0% and the cache saved nothing. Reuse pays off for fan-out workloads (best-of-k, parallel agents on the same question).
- **A metrics (semantic) layer didn't pay off on this workload.** Haiku got a `metric` tool that compiles each request to one canonical SQL per grain (1 seed). Cross-task reuse went from 0% to 2.4%, but rows scanned rose 2-6% versus D, input tokens rose about 25% (the tool definition), and held-out accuracy fell 5 points. That drop was mostly Haiku garbling Cyrillic strings when copying correct rows, which D did too.
- **Stashed per-shape estimates (from PG19 `pg_stash_advice`) had nothing to work on.** With the cache on, 0 executed queries had three earlier runs of the same shape. In the no-cache condition, 262 of the 266 covered queries were exact repeats, which the cache would have served anyway. Not shipped.
- **Scorecard feedback to the agent did not help.** On held-out tasks it changed neither accuracy (95% vs 94%) nor cost, and its cross-join warning was 27 of 27 false positives (since fixed).
- **Roll-up and filter-subsumption derivation found 0 opportunities** on this workload, so only the "project" rule (rename, column subset, LIMIT prefix, reorder) ships.
- **Sorting the table by time:** -0.7% wall time. The data was already 0.956 time-correlated.

## Architecture

```mermaid
flowchart LR
  subgraph Agents
    C1[Claude agent] --- C2[Claude agent] --- MCP[MCP client]
  end
  C1 & C2 --> TB[agents/tools.py<br/>untrusted-data envelope]
  MCP --> SRV[server/mcp.py<br/>12 tools, per-agent pools]
  TB & SRV --> E[engine/api.py AgentEngine]
  subgraph Engine run pipeline
    E --> S1[1 safety] --> S2[2 fingerprint] --> S3[3 snapshot ids] --> S4[4 idempotency]
    S4 --> S5[5 exact cache] --> S5b[5b derivation] --> S6[6 single-flight]
    S6 --> S7[7 estimate + admission] --> S8[8 execute + wall-time watchdog] --> S9[9 store + scorecard]
  end
  S9 --> LOG[(query log<br/>JSONL + Arrow)]
  S8 --> BE[backend/base.py protocol]
  BE --> DDB[(DuckDB)]
  BE --> DL[(DuckLake: Parquet + catalog<br/>pinned pools, tombstones, deltas)]
```

Every `run()` appends exactly one log row, and the cache can be rebuilt from the log. Engine, agent and bench code use only the Backend protocol.

## Quickstart

```bash
uv sync
uv run pytest -q                       # 366 tests
uv run ukai init --synthetic 50000     # small synthetic tables
uv run ukai run "SELECT city, count(*) FROM trips GROUP BY 1" --json
```

Real data and the demo (data download instructions are printed by `reproduce`):

```bash
uv run python -m ukaidb.bench.datasets             # builds data/real.duckdb + ground truth
uv run ukai lake init --root data/lake --from data/real.duckdb
uv run ukai demo --lake data/lake --offline        # no API key needed
```

Use it from Claude Code as an MCP server:

```bash
claude mcp add ukai -- uv --directory /path/to/UkaiDB run ukai mcp --lake data/lake
```

Reproduce every free study, and optionally the paid headline run:

```bash
uv run python -m ukaidb.bench reproduce            # free; writes docs/reproduced.md
uv run python -m ukaidb.bench reproduce --paid --max-usd 2.5
```

## Limits

- One model (Claude Haiku), 40 tasks (20 used in the headline), one laptop. Savings are database work only: LLM tokens are flat across conditions.
- Derivation is limited to rename, subset, LIMIT prefix and reorder. Parameterized queries are not derived.
- Pools: nested pools cannot be merged or rebased yet. Row identity is the DuckLake rowid, and tables have no primary keys, so a row updated by another pool's merge (which rewrites it under a new rowid) is reported as `delete_missing`, and inserts of duplicate keys aren't detected. TTLs are in memory; discarded pools' files remain until DuckLake snapshot expiry.
- Snapshot ids track writes made through the engine only: an outside write to main is caught at merge time, but main's cache doesn't see it.

## Docs

[PLAN](docs/PLAN.md) · [DECISIONS](docs/DECISIONS.md) · [RESULTS](docs/results.md) · [RESEARCH](docs/RESEARCH.md) · [WRITEUP](docs/WRITEUP.md)

License: MIT.
