# Decisions

One line each: decision, why, date.

## Interface contracts (Phase 0)

- **Backend** (`src/ukaidb/backend/base.py`): `open_session/close_session`, `execute(session_id, sql, params) -> ExecResult(table, actual_scan_rows, duration_ms)`, `explain(sql, pool_id) -> Plan(scan_nodes, est_rows, est_bytes, output_columns)`, `interrupt(session_id)`, `snapshot_id(table, pool_id)`, `tables()`, admin `load_table/append`, pools `create_pool/discard_pool/pool_append/pools`. One cursor per session; interrupt is session-scoped. Engine, agents and bench import only this protocol. 2026-11-17
- **Session** (`src/ukaidb/engine/session.py`): `Session(agent_id, session_id, budget: Budget, role: reader|writer, pool_id)`; `Budget(max_scan_rows, max_wall_ms, max_rows_returned)` per session; `AgentQuota(capacity, refill_per_s)` token bucket per agent in scan rows. Default role reader. 2026-11-17
- **Engine** (`src/ukaidb/engine/api.py`): one `AgentEngine`; the 10-step `run()` pipeline order in its docstring is part of the contract. 2026-11-17

## Decisions

- docs/PLAN.md is the old root Plan.md, moved; brief's "build from scratch" overrides the plan's "split the POC files" and `bench.synthetic` H1-H3 done line (no POC exists). 2026-11-17
- UkaiDB is its own git repo (parent ~/Learning/Projects repo has no commits and unrelated projects). 2026-11-17
- DuckDB 2.0.0, PyArrow 26 pinned by uv.lock; hatchling build backend, src layout. 2026-11-17
- Package/CLI names live only in `ukaidb/_name.py`. 2026-11-17
- "Scan rows" = rows emitted by scan operators after pushed-down filters, for both estimate (EXPLAIN JSON "Estimated Cardinality") and actual (profiling); same unit so estimator error is meaningful. It undercounts work in joins (a cross join of two 1M tables estimates 2M); the wall-time watchdog covers that. 2026-11-17
- Snapshot id = random token per write, persisted in a DuckDB metadata table; a fresh database never collides, so a rebuilt cache can't serve another database's results. Writes made outside the engine are not tracked (documented limit). 2026-11-17
- Fingerprints from DuckDB `json_serialize_sql` AST: drop query_location, lowercase identifiers (not string literals), sort AND/OR children and IN lists, rename table aliases to canonical names only when every alias in the query is unique (else leave as is). Output column aliases are kept, since they change the result schema and can be referenced by ORDER BY. Correctness over hit rate. 2026-11-17
- Shape fingerprint: every constant, param and LIMIT value becomes `?`; IN lists collapse to one `?`. 2026-11-17
- Not cacheable: random/now/current_date/uuid-style functions and USING SAMPLE. 2026-11-17
- Safety: only single SELECT statements (json_serialize_sql rejects others); deny file and table functions except range/generate_series/unnest; deny `pool_*` schemas and `__*` tables; DuckDB `enable_external_access=false` after load. Data is loaded into native DuckDB tables, not read from Parquet, in Phase 1. 2026-11-17
- Cache hits, dedup joins and idempotent replays cost zero budget and skip admission; reuse is the product. 2026-11-17
- Wall-time kill: watchdog interrupts at max_wall_ms, and if the deadline passed by the time execute returns, the outcome is still killed_wall_time. Same deadline either way. 2026-11-17
- Single-flight followers whose leader was rejected/killed retry once on their own budget; SQL errors propagate. 2026-11-17
- Idempotency pins only successful results, and a replay returns the original result even after snapshot changes (retry safety beats freshness). Logged as outcome cache_hit with replay_of set; outcome enum stays as specified. 2026-11-17
- Log = JSONL + Arrow IPC result files under the state dir; simple, append-only, readable by DuckDB later. 2026-11-17
- Pools (Phase 1): DuckDB schema `pool_<id>` with views `T = main.T UNION ALL pool_<id>.__delta_T`; pool sessions set search_path on their own cursor. Phase 5 replaces with Iceberg. 2026-11-17
- No pytest-timeout (new dep); tests bound waits with thread joins. 2026-11-17
- `Backend.explain` takes `params` so parameterized queries get a real estimate and admission. 2026-11-17
- `cache_enabled=False` also disables single-flight dedup, so condition A is plain execution with no reuse. 2026-11-17
- Killed runs debit the agent bucket by their estimate (they consumed work); rejected runs debit nothing. 2026-11-17
- Leaders whose snapshots changed mid-execute share no result; followers retry once. 2026-11-17
- Phase 2 data: NYC TLC yellow taxi 2024-01..03 (~9.5M rows) + ClickBench hits_0 (1M rows), checksums in data/raw/SHA256SUMS; loaded into data/real.duckdb as tables `taxi`, `hits`. 2026-11-17
- `anthropic` SDK added for the agent loop only (user-approved); engine stays SDK-free. 2026-11-17
- Agent default model claude-haiku-5-5 ($0.10/$0.50 per M tokens); hard USD cap via a spend meter, default $5. 2026-11-17
- Condition A = AgentEngine(cache_enabled=False), not a separate plain-DuckDB path, so both conditions log identically and duplicate % is measured the same way; reuse is the only difference. 2026-11-17
- Agents of one seed share one engine and run concurrently, so cross-agent reuse can show up in B. 2026-11-17
- Tool results capped at 50 rows and wrapped as untrusted data, never merged into instructions. 2026-11-17
- A scripted, seeded SIMULATED agent exercises the harness offline; its numbers never count toward the go/no-go. 2026-11-17
- User chose build-only for Phase 2: no paid runs until they supply a key and say go. 2026-11-17
- Local agent via Ollama (stdlib HTTP, no new dep), same system prompt/tools/row cap/max_turns as ClaudeAgent; temperature 0, so seeds only reorder tasks. Results labeled REAL (ollama:<model>) and reported apart from Claude. 2026-11-17
- Phase 2 verdict revised to GO, re-scoped: reuse targets parallel-attempt (fan-out) workloads; pools and cost guardrails become co-equal pillars. Evidence: docs/results.md 10-attempt Haiku run. 2026-11-18
- Derivation cache: rename/subset/LIMIT-prefix/reorder rule, verified offline (+10 pts hit rate, +9% rows saved, 0 wrong). Roll-up and filter subsumption deferred until the replay shows them worth the risk. 2026-11-18
- Filter and roll-up derivation measured at 0 hits on the 10-attempt logs, so they are not built into the engine. Engine derivation = project rule only. Revisit (incl. date-aligned range filters) if a drill-down workload shows them. 2026-11-18

## Phase 3 contracts

- **Scorecard** (`engine/scorecard.py`): engine computes it for every successful `run()` in every condition (so warning rates are measurable in B too), logs it, and sets `QueryResult.scorecard`. Keys exactly: served_from (fresh|cache|dedup), rows_scanned, est_rows, budget_used_pct, result_rows, warnings, cost_rank (low <10% of referenced table rows, medium <50%, high). Never a correctness signal. Whether the agent sees it is a ToolBox flag (`scorecard=True`), which adds `truncated` and the tool-level `truncated_result` warning to its copy only. 2026-11-18
- **Lint codes**: full_scan_large_table (raw rows from a table >= 1M rows: no WHERE, no LIMIT, no aggregate; narrowed after the dry run warned on 82% of queries, mostly legitimate whole-table aggregates), cross_join (CROSS_PRODUCT in the plan), select_star (SELECT * without LIMIT on a table >= 1M rows), repeated_query (same fp_exact earlier in this session), truncated_result (tool-level). 2026-11-18
- **Plan** gains `operators: tuple[str, ...]` (physical operator names) so lint stays backend-agnostic; `est_rows` is capped by LIMIT when only streaming operators (projection, filter, scan) sit between the limit and the scan. 2026-11-18
- Two acceptance tests switched count(*) to sum(): DuckDB answers count(*) from metadata, so no scan runs (builder's finding). 2026-11-18
- Phase 3 result: scorecard steering showed no benefit on held-out (accuracy 95 vs 94, more queries and scans). The scorecard stays as logged observability, not a claimed agent-efficiency feature. 2026-11-18
- `cross_join` lint must only fire when both inputs of a CROSS_PRODUCT are estimated above 1 row (held-out showed 27/27 false positives from single-row aggregate combinations). Fix before any further agent runs; any re-evaluation of steering needs a fresh task set, not the held-out split. 2026-11-18

## Phase 4 contracts

- Phase 4 scope (PLAN.md "borrowed OLAP techniques"): (a) derivation cache, "project" rule only, as measured by the replay; (b) layout: sorted copy of the large table, measured by re-running logged SQL; (c) multi-query shared scans DROPPED: they need executor changes inside DuckDB, and cross-task sharing measured under 1%. Recycler-style eviction is deferred until a cache ever evicts on our workloads. 2026-11-18
- **Derivation** (`engine/derive.py`): new pipeline step 5b, after an exact cache miss and before single-flight. It looks for a cached entry with the same derivation core (canonical FROM/CTE/WHERE/GROUP BY/HAVING/DISTINCT), the same snapshot ids and the same pool, where the project rule holds (subset of select exprs with renames, compatible ORDER BY/LIMIT). It computes the result through a new `Backend.derive(source: pa.Table, sql: str)`, which runs SQL over the source registered as `cached`, so the engine still never imports duckdb. Outcome "derived", zero cost (skips admission and quota, like a hit), served_from = source query_id, result stored and cached under Q's own key. `AgentEngine(derive_enabled=True)` applies only when cache_enabled. stats() gains "derived"; scorecard served_from gains "derived". 2026-11-18
- Phase 4 outcome: derivation cache KEPT (engine-replay: reuse 56% to 66%, executed scan rows -20%, 0 wrong of 13). Sorted layout DROPPED (-0.7% wall time; data already 0.956 time-correlated). Shared scans DROPPED (needs executor changes; cross-task sharing under 1%). 2026-11-18

## Phase 5 decisions

- Storage for pinned pools: DuckLake (DuckDB extension), user-approved deviation from PLAN.md's Iceberg. DuckLake snapshots/time travel pin each pool's base; branching (delta + tombstones, diff, merge, compare) stays our layer. 2026-11-18
- `mcp` Python SDK added for server/mcp.py only (user-approved); engine stays SDK-free. 2026-11-18

## Phase 5 contracts

- **DuckLakeBackend** (`backend/ducklake.py`, `DuckLakeBackend(root)`) implements the full Backend protocol over a DuckLake catalog at `<root>/meta.ducklake` with Parquet under `<root>/files/`. Per-table snapshot ids stay our tokens; each token also records the DuckLake snapshot version it corresponds to. DuckDBBackend keeps its Phase 1 overlay pools for the existing tests. 2026-11-18
- **Pools v2** (engine API, backend-agnostic):
  - `create_pool(name, parent=None, ttl_s=None)` pins each base table at its current DuckLake version, or at the parent's state; metadata-only.
  - Pool state = pinned base minus tombstones (base rowids) plus a delta.
  - `pool_write` appends; `pool_delete(session, table, where)` and `pool_update(session, table, set, where)` return affected row counts. Predicates and SET expressions pass the safety checker as part of a SELECT.
  - `diff_pool(pool_id, table)` returns `{added, removed}` Arrow tables.
  - `merge_pool(pool_id)` applies all tables in one transaction, bumps snapshot ids, closes the pool, and returns `{"tables": {t: {"added", "removed"}}}`. If any written table's main version moved since pinning, it raises `merge_conflict` (retryable) and applies nothing.
  - `rebase_pool(pool_id)` re-pins to current main and keeps the delta and tombstones.
  - `compare(session, sql, pools)` runs sql per pool (None = "main") through run() and unions the results with a leading `pool` column.
  - `gc()` discards pools past their TTL and returns their ids. 2026-11-18
- **MCP tool layer** (`server/mcp.py`): `UkaiTools(engine, agent_id)` holds one agent's reader session and its pools, with one method per tool: run_query(sql, pool_id=None), estimate_cost(sql, pool_id=None), get_schema(), create_pool(name, parent=None), pool_write(pool_id, table, op=append|delete|update, rows=None, where=None, set=None), diff_pool, merge_pool, discard_pool, compare(sql, pools). Results carrying data use the agents/tools.py untrusted envelope, and errors are structured dicts. An agent may write, merge or discard only pools it created. `build_server(engine)` registers the tools with the `mcp` SDK; `ukai mcp --db <lake root>` serves over stdio. 2026-11-18
- Pools v2 review (2026-11-18):
  - The `ukai` registry schema is denied to every session; the review found main sessions could read `ukai.pools`.
  - Known limits, documented rather than fixed:
    - Merge and rebase of nested pools are not implemented.
    - An in-place update of a main row keeps its rowid and is not seen as a conflict. The engine itself only appends or replaces main tables, which are detected.
    - TTLs are in memory only.
    - Discarded pools' Parquet files stay until DuckLake snapshot expiry runs.
- MCP review (2026-11-18): pools are private to their creating agent for reads too (run_query, estimate_cost, diff_pool, compare), not only writes; the review found other agents could read them.

## Phase 6 decisions

- User approved about $2 (cap $2.50) for 3-seed A/B/D headline runs on open + heldout; project total about $3.2 of $5. 2026-11-18
- License: MIT (user's choice). 2026-11-18

## Phase 7 contracts

- **Event log** (`<state_dir>/events.jsonl`, append-only, flushed per line like the query log, torn trailing lines ignored).
  - Fields: v, ts, event_id, kind, agent_id, pool_id, table, before_token, after_token, parent_pool, pinned_tokens (JSON table -> token), rows, details.
  - Kinds: load_table, append, create_pool, pool_append, pool_delete, pool_update, merge, rebase, discard_pool, gc.
  - Every engine write call appends events with exactly one new event_id. A merge, or a gc that drops several pools, writes one row per table or pool under that shared id. Queries never write events. `AgentEngine.read_events()` returns the rows. 2026-11-18
- **Provenance** (`engine/provenance.py`, pure Python, rebuilt from query_log.jsonl + events.jsonl).
  - `AgentEngine.provenance()` returns an object with:
    - `lineage(qid)` -> {source, chain, snapshots, events}
    - `impact(event_id)` -> {stale, pinned, by_agent}
    - `why_invalidated(qid)` -> [event_id]
    - `export(dir)` -> {"nodes": path, "edges": path}
    - `node_set()` / `edge_set()`, for equality checks
  - Edge kinds: served_from, read, by, for, in, next (labelled event_id), pinned_at, child_of, merged.
  - Export schema:
    - edges(src, dst, kind, event_id)
    - nodes(id, kind, pool_id, agent_id, task_id, ts)
  - Query-level provenance only, not tuple-level. 2026-11-18

## Phase 8 contracts

- **8A. Row-level merge conflicts** (adapted from PG19 logical-replication conflict detection). 2026-11-20
  - Row identity is the DuckLake rowid. It is stable under in-place UPDATE (checked 2026-11-20). An engine merge rewrites updated rows as delete + insert, so they get new rowids.
  - Tombstones record the op: `__tomb_<t>(layer, rid, op)` with op in {delete, update}. A tombstone table without `op` (older lakes) reads as delete.
  - **Check.** Both `merge_pool` and `rebase_pool` run a row-level check on every layer-0 tombstone. They compare the row at the pool's pinned base version (time travel) with current main, using `hash` of all user columns:

    | Current main | Pool op | Type |
    |---|---|---|
    | identical | any | no conflict |
    | rowid present, content differs | any | `update_differs` |
    | rowid gone | update | `update_deleted` |
    | rowid gone | delete | `delete_missing` |
    | table replaced since pinning (generation changed) | any | `table_replaced` |

    - Merge also keeps its table-level check: a written table whose engine token moved still raises `merge_conflict` and needs a rebase.
    - The row-level check is what catches writers outside the engine, which don't move tokens.
  - **Policy.** `on_conflict` is "abort" (the default) or "skip_delete_missing" on merge_pool, rebase_pool and check_pool.
    - The skip policy drops the affected tombstones. Every other type always aborts.
    - Abort is the default, unlike PG's skip, for two reasons. An agent's cleanup count would otherwise change silently. And a row updated by another pool's merge looks deleted (new rowid), so `delete_missing` can hide an update-versus-delete conflict.
  - **Report.**
    - `MergeConflict(message, report)`: `report = {"moved_tables": [...], "conflicts": {type: n}, "rows": [{"table", "rid", "type", "pool_op"}] (at most 20)}`.
    - `UkaiError` gains an optional `details: dict | None`, set to the report for `merge_conflict`. `to_dict()` includes it.
  - **check_pool.** `AgentEngine.check_pool(pool_id, on_conflict="abort")` returns `{"mergeable": bool, "rebase_ok": bool, **report}` and changes nothing:
    - `rebase_ok`: no row conflicts left after the policy.
    - `mergeable`: `rebase_ok` and no moved tables.
  - **Events.** A failed merge or rebase writes no event. A successful one under the skip policy puts `{"skipped": {"delete_missing": n}}` in each affected table's event `details`.
  - **MCP.** New tools `rebase_pool(pool_id, on_conflict="abort")` and `check_pool(pool_id, on_conflict="abort")`. `merge_pool` gains `on_conflict`. All three are owner-only. The review found the merge_conflict hint told agents to call `rebase_pool`, which MCP didn't expose.
- **8B. explain** (adapted from PG19's EXPLAIN Memoize estimates). 2026-11-20
  - `AgentEngine.explain(session, sql, params=None) -> dict` returns:
    - `safety`: "ok", or the error code
    - `fp_exact`, `fp_shape`, `snapshot_ids`
    - `would_serve`: cache_hit | derived | inflight | execute
    - `source_query_id`: the query whose result would be reused; None for execute
    - `est_scan_rows`, `scan_nodes`
    - `admission`: "admit", or the error code
    - `warnings`: lint codes, excluding repeated_query
  - Explain never raises for safety, budget or quota reasons; it reports them. It does raise UkaiError for unknown_pool.
  - Side effects: none. No query-log row, no cache access that changes LRU or hit stats, no single-flight registration, no quota debit, no repeated_query state.
  - `estimate()` keeps its keys.
  - Interfaces: CLI `ukai explain SQL [--json]`; MCP tool `explain_query(sql, pool_id=None)`. The MCP tool returns `source_query_id` only for the caller's own queries, else `"another agent's result"`.
- **8C. stats** (adapted from pg_stat_statements). 2026-11-20
  - `AgentEngine.query_stats(by="shape"|"agent"|"task", since=None) -> list[dict]` (named so as not to clash with the existing `stats()` counters) is computed from the query log only, sorted by calls descending.
  - Row keys: key, calls, executed, cache_hit, derived, deduped, replay, rejected, killed, error, agents, rows_scanned, rows_saved, p50_ms, p95_ms, example_sql.
  - Definitions:
    - `replay` counts rows with replay_of set; those rows are not also counted under their outcome.
    - `rows_scanned` sums actual_scan_rows.
    - `rows_saved` sums, over reused rows (cache_hit, derived, deduped, replay), the actual_scan_rows of the executed query found by following served_from/replay_of to the root.
  - CLI: `ukai stats [--by ...] [--top N] [--json]`.
- **MCP: `estimate_cost` folded into `explain_query`** (2026-11-21, user approved). `explain_query` returns a superset of what `estimate_cost` did: `would_serve == "cache_hit"` replaces `cached`, and `admission == "admit"` replaces `would_admit`. Two near-identical tools could make an agent pick the wrong one, and removing it saves 262 characters of tool list per request. The MCP server now has 12 tools. `AgentEngine.estimate()` is unchanged. The live demo task now also asks for `check_pool` and `rebase_pool`, which the Phase 8A tool additions had left out of it.

## Phase 9 contracts

- **Metrics layer** (`engine/metrics.py`, pure Python + pyarrow; no duckdb import). 2026-11-21
  - **Definitions.** `MetricDefs(spec: dict)` and `MetricDefs.load(path)`.
    - The spec is `{table: {"metrics": {name: {"sql", "description"}}, "dimensions": {name: {"sql", "description"}}}}`.
    - Real definitions live in `src/ukaidb/bench/metrics.json` (JSON because there is no PyYAML).
    - Signatures: `MetricDefs(spec, columns: dict[str, list[str]] | None = None)` and `MetricDefs.load(path, engine=None)`. With an engine, columns come from the engine's schema; the bench toolbox supplies them the same way.
    - Accessors: `tables()`, `metric_names(table)`, `dimension_names(table)`, all in definition order.
  - **Compile.** `defs.compile(table, metrics, by=(), filters=()) -> Compiled(sql, by, metrics)`.
    - The SQL depends only on `(table, sorted by, canonical filters)`. It always selects every metric of the table, aliased by name, in definition order, after the by-dimensions in sorted order, aliased by name.
    - There is a WHERE clause only when filters exist, a GROUP BY only when by is non-empty, and no ORDER BY or LIMIT.
    - **Filters** are dicts `{field, op, value}`:
      - field: a dimension name (its SQL is used) or a table column, checked against a column list given to MetricDefs or the engine schema
      - op in `=, <>, <, <=, >, >=, in, between, is_null, not_null`
      - value: a JSON scalar (number, string, bool) or a list for in/between; null is allowed only with is_null/not_null
    - Canonical order sorts filters by `(field, op, rendered value)`. Literals: ints/floats via `repr`; strings single-quoted with `'` doubled; bools TRUE/FALSE; `in` lists rendered sorted and de-duplicated.
    - Any violation raises `UkaiError("bad_metric_request", ...)` with a hint naming the valid names.
  - **Query.** `metric_query(engine, session, defs, table, metrics, by=None, filters=None, order_by=None, desc=True, limit=None) -> MetricResult(table, sql, result)`.
    - `result` is the `QueryResult` from `engine.run(session, sql)`, so caching, safety, budgets and logging are unchanged.
    - `table` is the projection to `by + metrics` (in the request's order), sorted by `order_by` (default: the first requested metric), descending unless `desc=False`, then limited. Ties break by the by-columns ascending.
  - Error code `bad_metric_request` (not retryable).
- **ToolBox** (`agents/tools.py`). `ToolBox(..., metrics: MetricDefs | None = None)`.
  - `tool_defs()` returns TOOLS plus a `metric` tool when metrics is set. Its description lists each table's metric and dimension names with descriptions.
  - `metric(**args)` returns the untrusted envelope with `{columns, rows, row_count, truncated, outcome, query_id, sql}` and uses the row cap. Errors are structured like run_query's.
  - Metric calls count as queries for the toolbox's query counter.
  - The agents (claude, ollama) send `toolbox.tool_defs()` instead of the TOOLS constant.
- **Condition M** (`bench/harness.py`).
  - `ConditionSpec.metrics: bool = False`.
  - `CONDITIONS["M"] = ConditionSpec(cache=True, scorecard=False, system_extra=METRIC_PROMPT_LINE, derive=True, metrics=True)`.
  - `METRIC_PROMPT_LINE` (in agents/claude_agent.py) = "If a question can be answered from the metric tool's definitions, prefer it; use run_query otherwise."
  - `run_benchmark(..., metric_defs: MetricDefs | None = None)` defaults to loading bench/metrics.json.
  - Per-seed report rows:
    - `cross_task_reuse_pct`: of the rows served by reuse (cache_hit, derived, deduped), the % whose served_from row has a different task_id
    - `metric_adoption_pct`: % of attempts with at least one metric call
    - `metric_query_pct`: % of logged queries issued through `metric`. The toolbox records the query_ids of its metric calls, and the harness writes them to `<seed_dir>/metric_queries.json`. The query log schema is unchanged.
- **Phase 9 verdict** (2026-11-21): condition M fails the pre-registered rule, with rows scanned +2.0% (open) and +5.6% (held-out) versus D, and held-out accuracy -5 points. It is recorded as a negative result in results.md. The metric tool and condition M stay in the code for reproduction. They are not on by default anywhere, and the MCP server doesn't expose them.
