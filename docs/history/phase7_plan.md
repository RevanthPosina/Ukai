# Phase 7 plan: provenance graph

A small phase after the PLAN.md roadmap. Turn the query log, plus a new write-event log, into a provenance graph, so UkaiDB can answer: *where did this answer come from, what did this merge affect, and why was this cache entry invalidated?* Written 2026-11-18. No new dependencies and no LLM spend.

Prior art: the log as the source of truth (DDIA ch. 11-12); the recycler graph (Nagel, Boncz, Viglas, ICDE 2013); data provenance, i.e. why/where-provenance (Buneman, Khanna, Tan, ICDT 2001). We use coarse, query-level provenance, not tuple-level, and say so.

## What exists and what's missing

- **Already logged, one row per `run()`:**
  - query → source query (`served_from` for cache hits, derived and deduped answers, replays)
  - query → table snapshots read (`snapshot_ids`)
  - query → agent, session, task and pool
- **Missing:** writes. load_table, append, and pool create/write/delete/update/merge/rebase/discard/gc leave no record, so a snapshot token can't be connected to the token before it or to the event that replaced it.

## Contract

1. **Event log** (`<state_dir>/events.jsonl`, append-only and fsynced like the query log)
   - Every engine write appends exactly one row: `{v, ts, event_id, kind, agent_id, pool_id, table, before_token, after_token, parent_pool, pinned_tokens, rows, details}`.
   - A merge writes one row per table it changes, sharing one `event_id`.
   - Every admin and pool method is covered.
   - Queries never write events, and writes never write query rows. The "one log row per run()" rule is unchanged.
2. **Graph model** (`engine/provenance.py`, pure Python; the engine still imports no duckdb). It is built from the two logs and can always be rebuilt.
   - **Nodes:** query, snapshot (`table@token`), pool, event, agent, task.
   - **Edges:**
     - query –served_from→ query
     - query –read→ snapshot
     - query –by→ agent
     - query –for→ task
     - query –in→ pool
     - snapshot –next→ snapshot (labelled with the event)
     - pool –pinned_at→ snapshot
     - pool –child_of→ pool
     - event –merged→ pool
3. **API** (`AgentEngine.provenance()` returns a `Provenance` object)
   - `lineage(query_id)`: the upstream chain down to the executed query that produced the result, with the snapshots it read and the write events behind each snapshot.
   - `impact(event_id)`: every query whose answer read a snapshot this event superseded, directly or through `served_from` chains. Grouped by agent and task, each marked:
     - `stale`: a main-branch query that read the old version
     - `pinned`: a pool query on its own pinned base, stale by design
     - `unaffected`
   - `why_invalidated(query_id)`: the events that made this query's cache entry stop matching current snapshots.
   - `export(dir)`: `nodes.parquet` and `edges.parquet` for DuckDB, DuckPGQ or any graph tool.
4. **Interfaces**
   - CLI: `ukai lineage <query_id>`, `ukai impact <event_id>`, `ukai why <query_id>`, `ukai graph export <dir>`.
   - MCP: one new tool, `explain_result(query_id)`. It returns lineage and staleness for queries the calling agent ran; agents can't see other agents' query ids.
   - Demo: act 6, "what did this merge affect?", after the existing act 4 merge.

## Acceptance tests (lead writes them first)

- One event row per write method. Before/after tokens chain correctly. A merge writes one shared `event_id` across its tables.
- lineage:
  - a cache hit resolves to its executed source and the snapshot read
  - a derived result resolves through derivation to its source
  - a replay resolves to the original
- impact:
  - after an `append`, earlier main queries on that table are stale; queries on other tables are unaffected; a hit served from a stale source is also stale
  - after a merge, main queries before the merge are stale, and other pools' queries are marked pinned
- why_invalidated names the exact event(s).
- Rebuild: deleting in-memory state and rebuilding from the two logs gives an identical graph.
- Cross-check (bench test, duckdb allowed): a recursive-CTE query over the exported Parquet returns the same impact set as the Python API.
- Scale: on the largest real run logs (the 3-seed headline, about 2.5k query rows), building the graph takes under 1 s and lineage/impact under 50 ms each, measured and recorded.

## Out of scope

- Tuple-level provenance (which input rows produced which output cell).
- Graph query languages inside the engine. DuckPGQ remains an option on the exported files, documented and not depended on.
- Automatic re-running of stale answers. We report them; a future phase could re-run them.

## Work breakdown

1. Lead: event-log contract in DECISIONS.md; acceptance tests in tests/test_provenance.py (red).
2. builder: events.jsonl in every write path; engine/provenance.py; CLI; MCP tool; export; demo act 6; CTE cross-check; scale measurement.
3. Lead: review (event coverage, especially merge/rebase/gc; cross-agent visibility in the MCP tool); record the scale numbers in docs/results.md; README/WRITEUP paragraph.
